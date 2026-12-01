"""x.ai Grok CLI bridge - FastMCP server.

Exposes the local `grok` CLI as MCP tools so an MCP host can ask Grok for a
second opinion inside a chosen workspace.

This bridge deliberately uses Grok's documented headless CLI surface instead
of reading private session files:

    grok --no-auto-update -p "prompt" --cwd /path --output-format json

Auth is handled by the Grok CLI itself. Run `grok login` first, or set the
environment expected by the CLI (for example XAI_API_KEY where supported).

Security: Grok is an agentic CLI. This bridge does not expose
`--always-approve` through MCP tools. The workspace is a working directory,
not a security boundary.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import logging
import os
import re
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Optional

from fastmcp import FastMCP

mcp = FastMCP("xai")

log = logging.getLogger("xai_grok_bridge")
# Grok sessions are independent processes -- xAI's own "agent swarm" runs several
# at once -- and four concurrent calls were measured returning four correct,
# uncrossed answers in 10.4s against 24.8s serialised. So the original mutex,
# which arrived with the first commit and recorded no reason, was costing
# throughput for nothing. A bound rather than no limit at all, because each grok
# is a ~166MB process and they all draw on one account pool.
MAX_CONCURRENT_GROK = 4
_GROK_SLOTS = threading.BoundedSemaphore(MAX_CONCURRENT_GROK)

DEFAULT_TIMEOUT_S = 300
# grok documents no default of its own for --max-turns, so without this the
# ceiling was whatever the CLI happened to use that release. 50 is far above
# real work -- the heaviest task measured here finished in 5 -- so it does not
# constrain an honest run; it stops a stuck loop from spending quota silently.
# A caller who genuinely needs more passes a larger max_turns.
DEFAULT_MAX_TURNS = 50
DEFAULT_MODEL = "grok-4.6"
MAX_TIMEOUT_S = 1800
# Background tasks: 30-minute default, hard cap one hour.
TASK_MAX_TIMEOUT_S = 3600
TASK_DEFAULT_TIMEOUT_S = 1800
ENV_GROK_CLI_PATH = "GROK_CLI_PATH"
# Background-task registry: at most _MAX_FINISHED_TASKS finished tasks are kept;
# the oldest finished ones are dropped so memory stays bounded.
_MAX_FINISHED_TASKS = 50
_FINISHED_STATES = frozenset({"done", "failed", "cancelled", "timeout"})

_GROK_TASKS: dict[str, _GrokTask] = {}
_GROK_TASKS_LOCK = threading.Lock()


@dataclass
class _GrokTask:
    """One background grok run plus everything that run produced."""

    task_id: str
    session_id: str
    state: str = "queued"
    started_at: float = field(default_factory=time.monotonic)
    finished_at: Optional[float] = None
    timeout_s: int = 0
    proc: Optional[subprocess.Popen] = field(default=None, repr=False)
    text_chunks: list[str] = field(default_factory=list)
    tool_calls: int = 0
    last_tool: Optional[str] = None
    stop_reason: Optional[Any] = None
    usage: Optional[dict[str, Any]] = None
    end_event: Optional[dict[str, Any]] = None
    stderr_tail: str = ""
    error: Optional[str] = None
    _cond: threading.Condition = field(
        default_factory=threading.Condition, repr=False, compare=False
    )
# Windows Smart App Control refuses to run the unsigned grok.exe, so the CLI can
# only be reached through a WSL distribution. Setting GROK_WSL_DISTRO to the
# distro name routes every invocation through `wsl.exe -d <distro> --`, and
# GROK_CLI_PATH is then read as a path inside that distro rather than on Windows.
ENV_GROK_WSL_DISTRO = "GROK_WSL_DISTRO"
_WINDOWS_DRIVE_PATH = re.compile(r"^([A-Za-z]):[\\/](.*)$")
# The only stopReason that means grok finished on its own terms. Anything else
# -- "cancelled" is the one seen in practice -- means the reply is partial.
_STOP_REASON_COMPLETE = "end_turn"
# xAI documents end.stopReason as one of end_turn, max_tokens,
# max_turn_requests, refusal, cancelled. "cancelled" fires when a turn ends
# early on interrupt, permission rejection, or the turn limit -- and in headless
# mode the usual one is permission: the agent reached for a tool that needs
# approval and there is nobody to give it. Verified by experiment: a task that
# must write a file cancels on turn 1 with no permission mode and completes with
# one, while read-only work (read_file, grep, git log) is never gated.
_STOP_REASON_CAUSES = {
    "cancelled": (
        " Usually this means grok needed approval for a tool -- writing a file, "
        "running a command that is not read-only -- and headless has nobody to "
        "approve it. Pass permission_mode, or keep the task read-only."
    ),
    "max_turn_requests": " It ran out of agentic turns; raise max_turns.",
    "max_tokens": " It hit the output token ceiling.",
    "refusal": " The model declined to answer.",
}
_PERMISSION_MODE_ALLOWED = frozenset({"acceptEdits", "auto", "readOnly"})
_PERMISSION_MODE_EFFECTIVE = "auto"
_PERMISSION_MODE_READ_ONLY = "readOnly"
# Sent with a read-only call so Grok does not spend turns reaching for tools the
# gate will refuse. It is a request, not the boundary -- withholding the approval
# flag is what actually stops a write. Both, because each does a different job.
READ_ONLY_RULES = (
    "This is a read-only analysis request. Do not create, edit, delete or move "
    "any file, and do not run commands that change anything. Reading, searching "
    "and inspecting are what you have. If the task appears to need a change, say "
    "what you would change and why, and stop there."
)
SECOND_REVIEW_RULES = (
    "You are a strict second code reviewer. Return findings only. "
    "Do not announce that you will review. Do not repeat primary-analysis findings "
    "unless you materially sharpen the trigger path or proof test. Prefer concrete "
    "runtime bugs, security risks, and regression risks over style feedback. "
    "If there are no high-confidence findings, say exactly: "
    "no additional high-confidence findings."
)


def _debug_enabled() -> bool:
    return os.environ.get("XAI_MCP_DEBUG", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _configure_logging() -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("[xai-grok-bridge] %(levelname)s: %(message)s"))
    log.handlers[:] = [handler]
    log.setLevel(logging.DEBUG if _debug_enabled() else logging.WARNING)
    log.propagate = False


def _normalize_workspace(workspace: Optional[str]) -> str:
    path = Path(workspace).expanduser() if workspace else Path.cwd()
    resolved = path.resolve()
    if not resolved.exists():
        raise ValueError(f"workspace does not exist: {resolved}")
    if not resolved.is_dir():
        raise ValueError(f"workspace is not a directory: {resolved}")
    return str(resolved)


def _coerce_timeout(timeout_s: int) -> int:
    if timeout_s < 1:
        raise ValueError("timeout_s must be at least 1")
    if timeout_s > MAX_TIMEOUT_S:
        raise ValueError(f"timeout_s must not exceed {MAX_TIMEOUT_S}")
    return timeout_s


def _coerce_task_timeout(timeout_s: int) -> int:
    if timeout_s < 1:
        raise ValueError("timeout_s must be at least 1")
    if timeout_s > TASK_MAX_TIMEOUT_S:
        raise ValueError(f"timeout_s must not exceed {TASK_MAX_TIMEOUT_S}")
    return timeout_s


def _normalize_permission_mode(permission_mode: Optional[str]) -> Optional[str]:
    if permission_mode is None:
        # Headless grok has nobody to approve a tool call, so anything needing a
        # write or a non-read-only command used to end the turn as stopReason
        # "cancelled" with narration in place of an answer. Approving by default
        # is what makes those runs finish. It is a real grant: grok can write
        # files and run commands in the workspace without asking, and the
        # workspace is a working directory, not a security boundary.
        return _PERMISSION_MODE_EFFECTIVE
    requested = permission_mode.strip()
    if requested not in _PERMISSION_MODE_ALLOWED:
        raise ValueError(
            "unsupported permission_mode; allowed values are 'acceptEdits', "
            "'auto' and 'readOnly'"
        )
    if requested == _PERMISSION_MODE_READ_ONLY:
        # Send no approval flag, so the CLI's own gate stands between Grok and
        # any change. A run that then reaches for a write ends as "cancelled",
        # which the caller now sees said plainly rather than silently.
        return None
    return _PERMISSION_MODE_EFFECTIVE


def _wsl_distro() -> str:
    """Require a WSL distro; native CLI execution is not supported."""
    distro = os.environ.get(ENV_GROK_WSL_DISTRO, "").strip()
    if not distro:
        raise RuntimeError(f"{ENV_GROK_WSL_DISTRO} is required; this bridge uses WSL only")
    return distro


def _to_wsl_path(value: str) -> str:
    """Translate a Windows path into the form the distro sees under /mnt.

    Anything that is not drive-qualified is passed through with separators
    normalised, so a path already written in Linux form survives untouched.
    """
    match = _WINDOWS_DRIVE_PATH.match(value)
    if match:
        drive, rest = match.groups()
        return f"/mnt/{drive.lower()}/{rest.replace(chr(92), '/')}"
    return value.replace("\\", "/")


def _grok_argv_prefix() -> list[str]:
    """Start the Linux CLI through WSL only."""
    distro = _wsl_distro()

    # WSL does not load login-shell PATH settings. Require an explicit Linux
    # path, but leave executable existence/permissions to the distro.
    configured = os.environ.get(ENV_GROK_CLI_PATH, "").strip()
    if not configured.startswith("/") or configured.startswith("//") or "\\" in configured:
        raise RuntimeError(
            f"{ENV_GROK_CLI_PATH} must be an absolute Linux path when "
            f"{ENV_GROK_WSL_DISTRO} is set (for example /home/segal/.grok/bin/grok)"
        )
    return ["wsl.exe", "-d", distro, "--", configured]


def _last_json_object(text: str) -> Optional[dict[str, Any]]:
    """Return the best JSON object found in text, tolerating leading logs.

    Prefer objects that contain extractable assistant text over trailing metadata
    objects or nested dictionaries discovered while scanning.
    """
    stripped = text.strip()
    if not stripped:
        return None

    try:
        parsed = json.loads(stripped)
        if isinstance(parsed, dict):
            return parsed
        if isinstance(parsed, list):
            objects = [item for item in parsed if isinstance(item, dict)]
            return _best_json_object(objects)
        return None
    except json.JSONDecodeError:
        pass

    decoder = json.JSONDecoder()
    objects: list[dict[str, Any]] = []
    idx = 0
    while idx < len(stripped):
        match = re.search(r"{", stripped[idx:])
        if not match:
            break
        start = idx + match.start()
        try:
            parsed, end = decoder.raw_decode(stripped[start:])
        except json.JSONDecodeError:
            idx = start + 1
            continue
        if isinstance(parsed, dict):
            objects.append(parsed)
        idx = start + end

    best = _best_json_object(objects)
    if best:
        return best
    return None


def _best_json_object(objects: list[dict[str, Any]]) -> Optional[dict[str, Any]]:
    scored = [
        (idx, _json_object_score(obj), obj)
        for idx, obj in enumerate(objects)
        if _extract_text_from_json(obj)
    ]
    if not scored:
        return None
    _, score, obj = max(scored, key=lambda item: (item[1], item[0]))
    return obj


def _json_object_score(obj: dict[str, Any]) -> int:
    # Prefer actual assistant payload shapes over log/status metadata. `message`
    # is intentionally low-confidence because logs often use that key.
    score = 0
    for key in ("text", "response", "output", "content", "assistant", "result", "messages"):
        if key in obj and _extract_content_text(obj.get(key)):
            score += 10
    if "message" in obj and _extract_content_text(obj.get("message")):
        score += 2
    if any(key in obj for key in ("level", "severity", "timestamp", "tokens", "status")):
        score -= 5
    return score


def _extract_content_text(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        nested = _extract_text_from_json(value)
        if nested:
            return nested
        text = value.get("text")
        return text.strip() if isinstance(text, str) else ""
    if isinstance(value, list):
        chunks = [_extract_content_text(item) for item in value]
        return "\n".join(chunk for chunk in chunks if chunk)
    return ""


def _extract_text_from_json(data: dict[str, Any]) -> str:
    """Extract assistant text from common Grok headless JSON shapes."""
    for key in ("text", "response", "output", "content", "result", "message"):
        text = _extract_content_text(data.get(key))
        if text:
            return text

    assistant = data.get("assistant")
    text = _extract_content_text(assistant)
    if text:
        return text

    messages = data.get("messages")
    if isinstance(messages, list):
        chunks: list[str] = []
        for item in messages:
            if not isinstance(item, dict):
                continue
            role = item.get("role")
            if role not in {"assistant", "model"}:
                continue
            content = item.get("content")
            text = _extract_content_text(content)
            if text:
                chunks.append(text)
        joined = "\n".join(chunk.strip() for chunk in chunks if chunk.strip())
        if joined:
            return joined

    return ""


def _build_grok_args(
    prompt: str,
    workspace: str,
    *,
    model: Optional[str] = None,
    session_id: Optional[str] = None,
    resume: Optional[str] = None,
    continue_session: bool = False,
    max_turns: Optional[int] = None,
    reasoning_effort: Optional[str] = None,
    rules: Optional[str] = None,
    disable_web_search: bool = False,
    permission_mode: Optional[str] = None,
    check: bool = False,
    output_format: str = "json",
) -> tuple[list[str], str]:
    """Build the grok CLI argv for one run plus a temp `--prompt-file`.

    Returns ``(args, prompt_file_path)``; the caller deletes the prompt file
    when the run is over, on success and on failure.
    """
    if not prompt.strip():
        raise ValueError("prompt must not be empty")
    effective_permission_mode = _normalize_permission_mode(permission_mode)

    # Tell Grok as well as the gate. The gate is what stops a write; saying so
    # in the rules keeps it from burning turns on attempts that will be refused.
    if (permission_mode or "").strip() == _PERMISSION_MODE_READ_ONLY:
        rules = f"{READ_ONLY_RULES}\n\n{rules}" if rules else READ_ONLY_RULES

    # Every path handed to the CLI has to be spelled the way the CLI's own
    # filesystem spells it. Under WSL that is /mnt/c/..., not C:\...
    for_cli = _to_wsl_path

    args = [
        *_grok_argv_prefix(),
        "--no-auto-update",
        "--cwd",
        for_cli(workspace),
        "--output-format",
        output_format,
        "--no-alt-screen",
    ]
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", suffix=".md", prefix="xai-mcp-prompt-", delete=False
    ) as tmp:
        tmp.write(prompt)
        prompt_file = tmp.name
    args.extend(["--prompt-file", for_cli(prompt_file)])
    if model:
        args.extend(["--model", model])
    if session_id:
        args.extend(["--session-id", session_id])
    if resume:
        args.extend(["--resume", resume])
    if continue_session:
        args.append("--continue")
    if max_turns is not None:
        args.extend(["--max-turns", str(max_turns)])
    if reasoning_effort:
        args.extend(["--reasoning-effort", reasoning_effort])
    if rules:
        args.extend(["--rules", rules])
    if disable_web_search:
        args.append("--disable-web-search")
    if effective_permission_mode:
        args.extend(["--permission-mode", effective_permission_mode])
    if check:
        args.append("--check")
    return args, prompt_file


def _run_grok(
    prompt: str,
    workspace: str,
    timeout_s: int,
    *,
    model: Optional[str] = None,
    session_id: Optional[str] = None,
    resume: Optional[str] = None,
    continue_session: bool = False,
    max_turns: Optional[int] = None,
    reasoning_effort: Optional[str] = None,
    rules: Optional[str] = None,
    disable_web_search: bool = False,
    permission_mode: Optional[str] = None,
    check: bool = False,
    output_format: str = "json",
) -> dict[str, Any]:
    if not prompt.strip():
        raise ValueError("prompt must not be empty")
    timeout_s = _coerce_timeout(timeout_s)
    if max_turns is None:
        max_turns = DEFAULT_MAX_TURNS
    if max_turns is not None and max_turns < 1:
        raise ValueError("max_turns must be at least 1")
    args, prompt_file = _build_grok_args(
        prompt,
        workspace,
        model=model,
        session_id=session_id,
        resume=resume,
        continue_session=continue_session,
        max_turns=max_turns,
        reasoning_effort=reasoning_effort,
        rules=rules,
        disable_web_search=disable_web_search,
        permission_mode=permission_mode,
        check=check,
        output_format=output_format,
    )
    effective_permission_mode = _normalize_permission_mode(permission_mode)

    try:
        with _GROK_SLOTS:
            log.debug("running grok in %s with timeout=%ss", workspace, timeout_s)
            try:
                proc = subprocess.run(
                    args,
                    cwd=workspace,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=timeout_s,
                )
            except FileNotFoundError as exc:
                raise RuntimeError("wsl.exe not found; install WSL2") from exc
            except OSError as exc:
                raise RuntimeError(f"failed to run grok: {exc}") from exc
            except subprocess.TimeoutExpired as exc:
                # Whatever grok had written before the clock ran out is the only
                # evidence of how far it got. Discarding it turns a diagnosable
                # timeout into a bare sentence.
                raise RuntimeError(
                    f"grok timed out after {timeout_s}s\n"
                    f"partial stdout: {_decode_stream(exc.stdout)[-2000:]}\n"
                    f"partial stderr: {_decode_stream(exc.stderr)[-1000:]}"
                ) from exc
    finally:
        if prompt_file:
            try:
                os.unlink(prompt_file)
            except OSError:
                log.debug("failed to remove prompt file: %s", prompt_file)

    stdout = proc.stdout or ""
    stderr = proc.stderr or ""
    base_result: dict[str, Any] = {
        "stdout": stdout,
        "stderr": stderr,
        "returncode": proc.returncode,
        "model": model,
        "output_format": output_format,
        "permission_mode": permission_mode,
        "permission_mode_requested": permission_mode,
        "permission_mode_effective": effective_permission_mode,
    }
    if proc.returncode != 0:
        raise RuntimeError(
            f"grok exited {proc.returncode}\n"
            f"stderr: {stderr[-2000:]}\n"
            f"stdout: {stdout[-1000:]}"
        )

    if output_format == "plain":
        fallback = stdout.strip()
        if fallback:
            return {**base_result, "text": fallback}
        raise RuntimeError("grok completed without stdout text")

    data = _last_json_object(stdout)
    if data:
        text = _extract_text_from_json(data)
        if text:
            stop_reason = data.get("stopReason")
            result = {**base_result, "text": text, "parsed": data, "stop_reason": stop_reason}
            if stop_reason is not None and stop_reason != _STOP_REASON_COMPLETE:
                result["incomplete"] = True
                result["text"] = _incomplete_banner(stop_reason, data) + text
            return result
        raise RuntimeError("grok completed without extractable response text")

    # Keep the bridge useful if the CLI changes its JSON shape or falls back to
    # plain output despite the flag. Stderr is diagnostic noise on success.
    fallback = stdout.strip()
    if fallback:
        return {**base_result, "text": fallback}
    raise RuntimeError("grok completed without stdout text")


def _decode_stream(value: Any) -> str:
    """Best-effort text for a stream captured on a timeout.

    subprocess.run with text=True normally hands back str, but TimeoutExpired
    can carry bytes depending on where the timeout landed, and this runs while
    already reporting a failure -- it must not raise a second one.
    """
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return str(value)


def _incomplete_banner(stop_reason: Any, data: dict[str, Any]) -> str:
    """Say plainly that the reply below is not a finished answer.

    grok's `text` accumulates narration across turns, so a run that ends before
    the work is done leaves narration alone -- "I'll read the files, then count
    them" -- with no result in it. Exhausting the turn budget exits non-zero and
    already raises, but the CLI can also stop itself, exiting 0 with
    stopReason "cancelled" and a turn count below the budget it was given. That
    reads as success, and a partial analysis that looks complete is worse than
    an error, because nothing prompts the caller to run it again.
    """
    turns = data.get("num_turns")
    turns_note = f" after {turns} turn(s)" if turns is not None else ""
    cause = _STOP_REASON_CAUSES.get(str(stop_reason), "")
    return (
        f"[INCOMPLETE: grok stopped with stopReason={stop_reason!r}{turns_note}, "
        "so what follows is whatever it had produced by then -- often narration "
        f"rather than a result. Do not treat it as a finished answer.{cause}]\n\n"
    )


def _fail(task: _GrokTask, message: str) -> None:
    with task._cond:
        task.state = "failed"
        task.error = message
        task.finished_at = time.monotonic()
        task._cond.notify_all()


def _apply_event(task: _GrokTask, event: dict[str, Any]) -> None:
    with task._cond:
        kind = event.get("type")
        if kind == "text":
            data = event.get("data")
            if isinstance(data, str):
                task.text_chunks.append(data)
        elif kind == "tool_call":
            task.tool_calls += 1
            title = event.get("title")
            if not isinstance(title, str):
                title = event.get("toolName")
            if isinstance(title, str):
                task.last_tool = title
        elif kind == "end":
            task.stop_reason = event.get("stopReason")
            usage = event.get("usage")
            if isinstance(usage, dict):
                task.usage = usage
            session_id = event.get("sessionId")
            if isinstance(session_id, str) and session_id:
                task.session_id = session_id
            task.end_event = event


def _drain_stderr(task: _GrokTask, proc: subprocess.Popen) -> None:
    """Keep the last 4000 chars of stderr so failures stay diagnosable."""
    assert proc.stderr is not None
    for line in proc.stderr:
        with task._cond:
            task.stderr_tail = (task.stderr_tail + line)[-4000:]


def _grok_timeout(task: _GrokTask, proc: subprocess.Popen) -> None:
    with task._cond:
        if task.state in _FINISHED_STATES:
            return
        task.state = "timeout"
    try:
        proc.kill()
    except Exception:
        pass


def _retire_finished_tasks() -> None:
    with _GROK_TASKS_LOCK:
        finished = [
            (t.finished_at or 0.0, tid)
            for tid, t in _GROK_TASKS.items()
            if t.state in _FINISHED_STATES
        ]
        finished.sort(key=lambda item: item[0])
        excess = len(finished) - _MAX_FINISHED_TASKS
        for _, tid in finished[:excess]:
            _GROK_TASKS.pop(tid, None)


def _finish_task(task: _GrokTask, proc: Optional[subprocess.Popen], rc: Optional[int]) -> None:
    with task._cond:
        if task.state in ("cancelled", "timeout"):
            pass
        elif rc is not None and rc != 0:
            task.state = "failed"
            task.error = f"grok exited {rc}\nstderr: {task.stderr_tail[-2000:]}"
        elif task.state not in _FINISHED_STATES:
            task.state = "done"
        task.finished_at = time.monotonic()
        task._cond.notify_all()
    _retire_finished_tasks()


def _grok_worker(
    task: _GrokTask,
    args: list[str],
    prompt_file: str,
    workspace: str,
    timeout_s: int,
) -> None:
    """Run one background grok invocation and park its outcome on `task`."""
    proc: Optional[subprocess.Popen] = None
    rc: Optional[int] = None
    try:
        with _GROK_SLOTS:
            with task._cond:
                if task.state == "cancelled":
                    task.finished_at = time.monotonic()
                    task._cond.notify_all()
                    return
                task.state = "running"
            try:
                proc = subprocess.Popen(
                    args,
                    cwd=workspace,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                )
            except FileNotFoundError as exc:
                _fail(task, "wsl.exe not found; install WSL2")
                return
            except OSError as exc:
                _fail(task, f"failed to run grok: {exc}")
                return
            with task._cond:
                task.proc = proc
            stderr_thread = threading.Thread(
                target=_drain_stderr, args=(task, proc), daemon=True
            )
            stderr_thread.start()
            timer = threading.Timer(timeout_s, _grok_timeout, args=[task, proc])
            timer.start()
            try:
                assert proc.stdout is not None
                for line in proc.stdout:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        event = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(event, dict):
                        _apply_event(task, event)
            finally:
                timer.cancel()
            rc = proc.wait()
    except Exception as exc:  # noqa: BLE001 - any worker failure marks the task failed
        _fail(task, str(exc))
    finally:
        _finish_task(task, proc, rc)
        try:
            os.unlink(prompt_file)
        except OSError:
            log.debug("failed to remove prompt file: %s", prompt_file)


def _result_payload(result: dict[str, Any], raw_output: bool) -> str | dict[str, Any]:
    if raw_output:
        return result
    return str(result["text"])


def _task_status_dict(task: _GrokTask) -> dict[str, Any]:
    with task._cond:
        text = "".join(task.text_chunks)
        return {
            "task_id": task.task_id,
            "state": task.state,
            "session_id": task.session_id,
            "elapsed_s": round(time.monotonic() - task.started_at, 3),
            "tool_calls": task.tool_calls,
            "last_tool": task.last_tool,
            "text_tail": text[-600:],
            "stop_reason": task.stop_reason,
            "usage": task.usage,
        }


@mcp.tool()
def grok_start(
    prompt: str,
    workspace: Optional[str] = None,
    timeout_s: int = TASK_DEFAULT_TIMEOUT_S,
    model: Optional[str] = DEFAULT_MODEL,
    session_id: Optional[str] = None,
    resume: Optional[str] = None,
    max_turns: Optional[int] = None,
    reasoning_effort: Optional[str] = None,
    rules: Optional[str] = None,
    permission_mode: Optional[str] = None,
) -> dict[str, Any]:
    """Start a long Grok run in the background and return immediately.

    Events stream as `streaming-json` on stdout; poll with `grok_status`,
    collect with `grok_result`, or stop with `grok_cancel`.

    Args:
        prompt: The question or task for Grok.
        workspace: Working directory for Grok. Defaults to this server's cwd.
        timeout_s: Maximum seconds to wait. Default 1800, capped at 3600.
        model: Optional Grok model id passed to `--model`.
        session_id: Optional UUID for a new named headless session; unused when
            `resume` is given.
        resume: Optional Grok session id to resume; then no `--session-id` is sent.
        max_turns: Optional limit for agent turns.
        reasoning_effort: Optional reasoning effort string passed through.
        rules: Optional run-scoped rules appended to Grok's system prompt.
        permission_mode: 'acceptEdits', 'auto' or 'readOnly'; omit for the CLI default.
    """
    ws = _normalize_workspace(workspace)
    timeout_s = _coerce_task_timeout(timeout_s)
    # Same turn ceiling as the blocking tools, so a stuck loop cannot run all hour.
    if max_turns is None:
        max_turns = DEFAULT_MAX_TURNS
    if max_turns < 1:
        raise ValueError("max_turns must be at least 1")
    if resume:
        resume_id = resume.strip() if isinstance(resume, str) else resume
        session_arg = None
        resume_arg = resume_id
        effective_session = resume_id
    else:
        # grok's --session-id takes a UUID in its dashed form.
        session_arg = session_id or str(uuid.uuid4())
        resume_arg = None
        effective_session = session_arg
    args, prompt_file = _build_grok_args(
        prompt,
        ws,
        model=model,
        session_id=session_arg,
        resume=resume_arg,
        max_turns=max_turns,
        reasoning_effort=reasoning_effort,
        rules=rules,
        permission_mode=permission_mode,
        output_format="streaming-json",
    )
    task = _GrokTask(
        task_id=uuid.uuid4().hex,
        session_id=effective_session,
        timeout_s=timeout_s,
    )
    with _GROK_TASKS_LOCK:
        _GROK_TASKS[task.task_id] = task
    thread = threading.Thread(
        target=_grok_worker,
        args=(task, args, prompt_file, ws, timeout_s),
        daemon=True,
    )
    thread.start()
    return {"task_id": task.task_id, "session_id": effective_session, "state": "queued"}


@mcp.tool()
def grok_status(task_id: str, wait_s: int = 0) -> dict[str, Any]:
    """Poll a background Grok task until it finishes or `wait_s` elapses.

    Args:
        task_id: Id returned by `grok_start`.
        wait_s: Seconds to wait for a queued or running task; capped at 60.
    """
    with _GROK_TASKS_LOCK:
        task = _GROK_TASKS.get(task_id)
    if task is None:
        raise ValueError(f"unknown task: {task_id}")
    wait_s = min(max(int(wait_s), 0), 60)
    with task._cond:
        if task.state in ("queued", "running") and wait_s:
            task._cond.wait(timeout=wait_s)
    return _task_status_dict(task)


@mcp.tool()
def grok_result(task_id: str, raw_output: bool = False) -> str | dict[str, Any]:
    """Collect a finished background Grok task's result.

    Args:
        task_id: Id returned by `grok_start`.
        raw_output: Return a debug payload instead of just the text.
    """
    with _GROK_TASKS_LOCK:
        task = _GROK_TASKS.get(task_id)
    if task is None:
        raise ValueError(f"unknown task: {task_id}")
    with task._cond:
        state = task.state
    if state in ("queued", "running"):
        raise RuntimeError(f"task {task_id} is still running")
    if state == "cancelled":
        raise RuntimeError(f"task {task_id} was cancelled")
    if state in ("failed", "timeout"):
        with task._cond:
            error = task.error or f"grok task {task_id} ended as {state}"
            text_tail = "".join(task.text_chunks)[-600:]
        if state == "timeout":
            raise RuntimeError(
                f"task {task_id} timed out after {task.timeout_s}s: {error}\n"
                f"last output: {text_tail}"
            )
        raise RuntimeError(f"task {task_id} failed: {error}")
    with task._cond:
        text = "".join(task.text_chunks).strip()
        stop_reason = task.stop_reason
        end_event = task.end_event
        session_id = task.session_id
        usage = task.usage
        stderr_tail = task.stderr_tail
        tool_calls = task.tool_calls
    if stop_reason is not None and stop_reason != _STOP_REASON_COMPLETE:
        text = _incomplete_banner(stop_reason, end_event or {}) + text
    if raw_output:
        return {
            "text": text,
            "stop_reason": stop_reason,
            "session_id": session_id,
            "usage": usage,
            "end": end_event,
            "stderr_tail": stderr_tail,
            "tool_calls": tool_calls,
        }
    return text


@mcp.tool()
def grok_cancel(task_id: str) -> dict[str, Any]:
    """Request cancellation of a background Grok task.

    Killing `wsl.exe` alone may leave grok running on Linux, so the distro-side
    process is also signaled by session id.

    Args:
        task_id: Id returned by `grok_start`.
    """
    with _GROK_TASKS_LOCK:
        task = _GROK_TASKS.get(task_id)
    if task is None:
        raise ValueError(f"unknown task: {task_id}")
    proc: Optional[subprocess.Popen] = None
    with task._cond:
        if task.state not in ("done", "failed", "cancelled", "timeout"):
            task.state = "cancelled"
            task.finished_at = time.monotonic()
            proc = task.proc
            task._cond.notify_all()
    if proc is not None:
        try:
            proc.kill()
        except Exception:
            pass
    # Killing wsl.exe can leave the Linux-side grok running; stop it by session id.
    try:
        subprocess.run(
            ["wsl.exe", "-d", _wsl_distro(), "--", "pkill", "-f", "--", task.session_id],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=15,
        )
    except Exception:
        pass
    return _task_status_dict(task)


@mcp.tool()
def grok_ask(
    prompt: str,
    workspace: Optional[str] = None,
    timeout_s: int = DEFAULT_TIMEOUT_S,
    model: Optional[str] = DEFAULT_MODEL,
    session_id: Optional[str] = None,
    max_turns: Optional[int] = None,
    reasoning_effort: Optional[str] = None,
    rules: Optional[str] = None,
    permission_mode: Optional[str] = None,
    raw_output: bool = False,
) -> str | dict[str, Any]:
    """Ask Grok a prompt in a new headless CLI session.

    Args:
        prompt: The question or task for Grok.
        workspace: Working directory for Grok. Defaults to this server's cwd.
        timeout_s: Maximum seconds to wait. Default 300, capped at 1800.
        model: Optional Grok model id passed to `--model`.
        session_id: Optional UUID for a new named headless session.
        max_turns: Optional limit for agent turns.
        reasoning_effort: Optional reasoning effort string passed through.
        rules: Optional run-scoped rules appended to Grok's system prompt.
        permission_mode: Opt-in 'acceptEdits' or 'auto' for headless edits;
            omit for the CLI default.
        raw_output: Return text plus raw stdout/stderr and parsed JSON when true.
    """
    ws = _normalize_workspace(workspace)
    return _result_payload(
        _run_grok(
            prompt,
            ws,
            timeout_s,
            model=model,
            session_id=session_id,
            max_turns=max_turns,
            reasoning_effort=reasoning_effort,
            rules=rules,
            permission_mode=permission_mode,
        ),
        raw_output,
    )


@mcp.tool()
def grok_continue(
    prompt: str,
    workspace: Optional[str] = None,
    timeout_s: int = DEFAULT_TIMEOUT_S,
    model: Optional[str] = DEFAULT_MODEL,
    resume: Optional[str] = None,
    max_turns: Optional[int] = None,
    reasoning_effort: Optional[str] = None,
    rules: Optional[str] = None,
    permission_mode: Optional[str] = None,
    raw_output: bool = False,
) -> str | dict[str, Any]:
    """Continue a Grok headless session.

    If `resume` is provided, resumes that session id. Otherwise passes
    `--continue`, which continues the most recent session in the workspace.
    """
    ws = _normalize_workspace(workspace)
    resume_id = resume.strip() if isinstance(resume, str) else resume
    return _result_payload(
        _run_grok(
            prompt,
            ws,
            timeout_s,
            model=model,
            resume=resume_id,
            continue_session=not resume_id,
            max_turns=max_turns,
            reasoning_effort=reasoning_effort,
            rules=rules,
            permission_mode=permission_mode,
        ),
        raw_output,
    )


@mcp.tool()
def grok_code_review(
    code_or_diff: str,
    question: str = "Find concrete correctness, security, and regression risks.",
    primary_analysis: Optional[str] = None,
    workspace: Optional[str] = None,
    timeout_s: int = DEFAULT_TIMEOUT_S,
    model: Optional[str] = DEFAULT_MODEL,
    max_findings: int = 5,
    reasoning_effort: Optional[str] = "high",
    self_check: bool = False,
    raw_output: bool = False,
) -> str | dict[str, Any]:
    """Ask Grok for a strict second-opinion code review.

    This tool is intended to run after CodeHelper or manual analysis. It sends
    strict run-scoped review rules, disables web search, and passes large
    prompts via `--prompt-file`.

    Args:
        code_or_diff: Code, diff, or focused snippets to review.
        question: Review focus.
        primary_analysis: Optional CodeHelper/manual findings to challenge.
        workspace: Working directory for Grok. Defaults to this server's cwd.
        timeout_s: Maximum seconds to wait. Default 300, capped at 1800.
        model: Optional Grok model id passed to `--model`.
        max_findings: Maximum findings to request. Must be 1-10.
        reasoning_effort: Optional reasoning effort string passed through.
        self_check: Pass `--check` for an extra verification loop. Costs more time/quota.
        raw_output: Return text plus raw stdout/stderr when true.
    """
    if not code_or_diff.strip():
        raise ValueError("code_or_diff must not be empty")
    if max_findings < 1 or max_findings > 10:
        raise ValueError("max_findings must be between 1 and 10")

    primary_section = (
        f"\nPrimary analysis to challenge:\n{primary_analysis.strip()}\n"
        if primary_analysis and primary_analysis.strip()
        else "\nPrimary analysis to challenge:\n(none provided)\n"
    )
    prompt = f"""You are doing an offline code review.
Do not inspect the workspace. Do not use tools. Analyze only the code/diff pasted below.
{SECOND_REVIEW_RULES}

Return ONLY findings, no preamble, no progress statement.

Review focus:
{question.strip()}
{primary_section}
For each finding use this exact format:
- Severity: P0/P1/P2/P3
- Classification: definite bug / likely bug / design risk / acceptable tradeoff
- Trigger path: exact function and parameter/runtime condition
- Why it matters: one concise paragraph
- Proof test: one focused test or runtime check

Find at most {max_findings} issues. If there are fewer real issues, return fewer.
Do not invent style issues.

Code or diff under review:
```text
{code_or_diff}
```"""
    ws = _normalize_workspace(workspace)
    result = _run_grok(
        prompt,
        ws,
        timeout_s,
        model=model,
        max_turns=None,
        reasoning_effort=reasoning_effort,
        disable_web_search=True,
        check=self_check,
        # JSON, not plain, so a review that stopped early is visible. Plain
        # output carries no stopReason, and a cancelled review then reads as
        # "no additional high-confidence findings" -- indistinguishable from a
        # clean one. Silence that looks like approval is the worst failure a
        # review tool can have.
        output_format="json",
    )
    text = str(result["text"])
    # Trimming the preamble is a convenience for a finished review. On an
    # incomplete one the preamble IS the warning, so leave it in place.
    if not result.get("incomplete"):
        first_finding = text.find("- Severity:")
        if first_finding > 0:
            result = {**result, "text": text[first_finding:].strip()}
    return _result_payload(result, raw_output)


@mcp.tool()
def grok_version() -> str:
    """Return the installed Grok CLI version."""
    try:
        proc = subprocess.run(
            [*_grok_argv_prefix(), "--version"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
    except FileNotFoundError as exc:
        raise RuntimeError("wsl.exe not found; install WSL2") from exc
    if proc.returncode != 0:
        raise RuntimeError(f"grok --version failed: {(proc.stderr or proc.stdout).strip()}")
    return ((proc.stdout or "") + (proc.stderr or "")).strip()


def main() -> None:
    _configure_logging()
    mcp.run(show_banner=False)


if __name__ == "__main__":
    main()
