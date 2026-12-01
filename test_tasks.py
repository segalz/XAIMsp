"""Contract tests for the background task tools: grok_start / grok_status /
grok_result / grok_cancel. They run grok with --output-format streaming-json
under subprocess.Popen, so a caller can poll progress instead of blocking."""

import json
import subprocess
import threading
import time
from pathlib import Path

import pytest

import server


@pytest.fixture(autouse=True)
def isolate_bridge_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(server.ENV_GROK_WSL_DISTRO, "Ubuntu")
    monkeypatch.setenv(server.ENV_GROK_CLI_PATH, "/home/segal/.grok/bin/grok")


def ev(**kw) -> str:
    return json.dumps(kw) + "\n"


FINISHED_STREAM = [
    ev(type="thought", data="thinking"),
    ev(type="text", data="Counting "),
    ev(type="tool_call", toolCallId="c1", title="run_terminal_command",
       toolName="run_terminal_command", status="pending",
       rawInput={"command": "ls"}),
    ev(type="tool_call_update", toolCallId="c1", status="completed"),
    ev(type="text", data="files: 3"),
    ev(type="end", stopReason="end_turn", sessionId="SID",
       usage={"input_tokens": 10, "output_tokens": 2}),
]


class BlockingStream:
    """A stdout that yields some lines, then blocks until released."""

    def __init__(self, lines, release: threading.Event):
        self._lines = list(lines)
        self._release = release

    def readline(self):
        if self._lines:
            return self._lines.pop(0)
        self._release.wait(30)
        return ""

    def __iter__(self):
        while True:
            line = self.readline()
            if not line:
                return
            yield line

    def read(self):
        return ""

    def close(self):
        pass


class FakePopen:
    instances: list["FakePopen"] = []

    def __init__(self, args, lines=None, block=False, returncode=0, stderr_text=""):
        self.args = args
        self.release = threading.Event()
        stream_lines = FINISHED_STREAM if lines is None else lines
        if not block:
            self.release.set()
        self.stdout = BlockingStream(stream_lines, self.release)
        self.stderr = BlockingStream([stderr_text] if stderr_text else [], self.release)
        self._final_rc = returncode
        self.returncode = None
        self.killed = False
        FakePopen.instances.append(self)

    def poll(self):
        if self.release.is_set() and not self.stdout._lines:
            self.returncode = self._final_rc if not self.killed else -9
        return self.returncode

    def wait(self, timeout=None):
        if not self.release.wait(timeout if timeout is not None else 30):
            raise subprocess.TimeoutExpired(self.args, timeout)
        self.returncode = self._final_rc if not self.killed else -9
        return self.returncode

    def kill(self):
        self.killed = True
        self.release.set()

    terminate = kill


def install_popen(monkeypatch, **kw):
    FakePopen.instances = []
    monkeypatch.setattr(server.subprocess, "Popen", lambda args, **_: FakePopen(args, **kw))
    runs = []
    monkeypatch.setattr(
        server.subprocess, "run",
        lambda args, **_: runs.append(args) or subprocess.CompletedProcess(args, 0, "", ""),
    )
    return runs


def wait_state(task_id, states, limit=10.0):
    deadline = time.time() + limit
    while time.time() < deadline:
        st = server.grok_status(task_id)
        if st["state"] in states:
            return st
        time.sleep(0.05)
    pytest.fail(f"task never reached {states}: {server.grok_status(task_id)}")


def test_start_returns_task_and_builds_streaming_command(monkeypatch, tmp_path: Path):
    install_popen(monkeypatch)
    started = server.grok_start("count files", workspace=str(tmp_path), permission_mode="readOnly")
    assert set(started) >= {"task_id", "session_id", "state"}
    assert started["session_id"]
    wait_state(started["task_id"], {"done"})
    args = FakePopen.instances[0].args
    assert args[:5] == ["wsl.exe", "-d", "Ubuntu", "--", "/home/segal/.grok/bin/grok"]
    assert args[args.index("--output-format") + 1] == "streaming-json"
    assert args[args.index("--session-id") + 1] == started["session_id"]
    # readOnly sends no approval flag, exactly as grok_ask does.
    assert "--permission-mode" not in args
    assert "--always-approve" not in args
    assert args[args.index("--max-turns") + 1] == str(server.DEFAULT_MAX_TURNS)
    import uuid
    assert str(uuid.UUID(started["session_id"])) == started["session_id"]


def test_status_reports_progress_and_result_joins_text(monkeypatch, tmp_path: Path):
    install_popen(monkeypatch)
    task_id = server.grok_start("count files", workspace=str(tmp_path))["task_id"]
    st = wait_state(task_id, {"done"})
    assert st["tool_calls"] == 1
    assert st["last_tool"] == "run_terminal_command"
    assert "files: 3" in st["text_tail"]
    assert st["elapsed_s"] >= 0
    assert server.grok_result(task_id) == "Counting files: 3"
    raw = server.grok_result(task_id, raw_output=True)
    assert raw["text"] == "Counting files: 3"
    assert raw["stop_reason"] == "end_turn"
    assert raw["usage"]["input_tokens"] == 10


def test_resume_passes_resume_not_session_id(monkeypatch, tmp_path: Path):
    install_popen(monkeypatch)
    task_id = server.grok_start("go on", workspace=str(tmp_path), resume="OLD-SID")["task_id"]
    wait_state(task_id, {"done"})
    args = FakePopen.instances[0].args
    assert args[args.index("--resume") + 1] == "OLD-SID"
    assert "--session-id" not in args


def test_incomplete_stop_reason_is_flagged(monkeypatch, tmp_path: Path):
    lines = [ev(type="text", data="I'll read the files"),
             ev(type="end", stopReason="cancelled", sessionId="S")]
    install_popen(monkeypatch, lines=lines)
    task_id = server.grok_start("x", workspace=str(tmp_path))["task_id"]
    wait_state(task_id, {"done"})
    assert server.grok_result(task_id).startswith("[INCOMPLETE")


def test_nonzero_exit_fails_with_stderr(monkeypatch, tmp_path: Path):
    install_popen(monkeypatch, lines=[], returncode=2, stderr_text="boom happened\n")
    task_id = server.grok_start("x", workspace=str(tmp_path))["task_id"]
    wait_state(task_id, {"failed"})
    with pytest.raises(RuntimeError, match="boom happened"):
        server.grok_result(task_id)


def test_result_while_running_raises_and_cancel_kills(monkeypatch, tmp_path: Path):
    runs = install_popen(monkeypatch, lines=[ev(type="text", data="working")], block=True)
    started = server.grok_start("long job", workspace=str(tmp_path))
    task_id = started["task_id"]
    wait_state(task_id, {"running"})
    with pytest.raises(RuntimeError, match="still running"):
        server.grok_result(task_id)
    out = server.grok_cancel(task_id)
    assert out["state"] == "cancelled"
    assert FakePopen.instances[0].killed
    # The Linux-side grok must be stopped too: killing wsl.exe alone may leave it running.
    assert any(started["session_id"] in " ".join(a) for a in runs)
    assert wait_state(task_id, {"cancelled"})["state"] == "cancelled"


def test_timeout_kills_task(monkeypatch, tmp_path: Path):
    install_popen(monkeypatch, lines=[], block=True)
    task_id = server.grok_start("slow", workspace=str(tmp_path), timeout_s=1)["task_id"]
    st = wait_state(task_id, {"timeout"}, limit=10)
    assert st["state"] == "timeout"
    assert FakePopen.instances[0].killed


def test_status_long_poll_returns_on_finish(monkeypatch, tmp_path: Path):
    install_popen(monkeypatch)
    task_id = server.grok_start("x", workspace=str(tmp_path))["task_id"]
    t0 = time.time()
    st = server.grok_status(task_id, wait_s=10)
    assert st["state"] == "done"
    assert time.time() - t0 < 5


def test_unknown_task_id_raises():
    with pytest.raises(ValueError, match="unknown task"):
        server.grok_status("nope")


def test_task_timeout_cap():
    with pytest.raises(ValueError, match="must not exceed"):
        server.grok_start("x", timeout_s=server.TASK_MAX_TIMEOUT_S + 1)


def test_prompt_file_is_removed_after_finish(monkeypatch, tmp_path: Path):
    install_popen(monkeypatch)
    task_id = server.grok_start("secret prompt", workspace=str(tmp_path))["task_id"]
    wait_state(task_id, {"done"})
    args = FakePopen.instances[0].args
    value = args[args.index("--prompt-file") + 1]
    host = Path(value[5].upper() + ":/" + value[7:]) if value.startswith("/mnt/") else Path(value)
    time.sleep(0.2)
    assert not host.exists()


def test_task_tools_do_not_expose_always_approve():
    import inspect
    for fn in (server.grok_start, server.grok_status, server.grok_result, server.grok_cancel):
        assert "always_approve" not in inspect.signature(fn).parameters
