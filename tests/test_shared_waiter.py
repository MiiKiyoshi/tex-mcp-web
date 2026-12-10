import os
import urllib.request
from pathlib import Path

import pytest

from tex_mcp_web.shared import waiter
from tex_mcp_web.shared.tool import Tool


class Asked(BaseException):
    """Stops the waiter at its first request, which the test reads."""


# The words a sample tool tells its agent about listening with (shared/listening.py).
WORDS = {"plugin": "sample-mcp", "page": "review page", "person": "reviewer", "work": "review", "press": "[review]"}


@pytest.mark.parametrize("base", ["", "/reader"])
def test_the_waiter_asks_under_the_path_its_tool_keeps_its_calls(monkeypatch, base) -> None:
    """A tool whose call routes sit under a path, as a page mounted at /reader, has its waiter
    ask there; one at the server's root asks at the root."""
    asked = []

    def opened(request, timeout=None):
        asked.append(request.full_url)
        raise Asked

    monkeypatch.setattr(urllib.request, "urlopen", opened)
    tool = Tool(name="sample-mcp-web", package="sample", server="review server", event="[sample]", **WORDS, base=base)
    with pytest.raises(Asked):
        waiter.wait(tool, 8765, "one", agent="second", once=True)
    assert asked == [f"http://127.0.0.1:8765{base}/wait-review?listener=one&pid={os.getpid()}&agent=second"]


@pytest.mark.parametrize("place", ["codex", "bin"])
def test_on_windows_a_line_goes_to_codex_whole_through_the_program_npm_carries(monkeypatch, tmp_path, place) -> None:
    """npm installs codex on Windows as codex.cmd, and cmd.exe would cut the line at its first
    newline: the waiter runs the codex.exe the package carries instead, wherever the package's
    version puts it, and hands it the line whole as one argument."""
    import subprocess
    import sys

    npm = tmp_path / "npm"
    package = npm / "node_modules" / "@openai" / "codex"
    program = (package / "node_modules" / "@openai" / "codex-win32-x64" / "vendor" / "x86_64-pc-windows-msvc"
               / place / "codex.exe")
    program.parent.mkdir(parents=True)
    program.write_bytes(b"")
    (program.parent / "codex-command-runner.exe").write_bytes(b"")
    (npm / "codex.CMD").write_text("@ECHO off\n", encoding="utf-8")
    ran = []
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(waiter.shutil, "which", lambda name: str(npm / "codex.CMD") if name == "codex" else None)
    monkeypatch.setattr(subprocess, "run", lambda argv, **_: ran.append(argv) or subprocess.CompletedProcess(argv, 0))
    tool = Tool(name="sample-mcp-web", package="sample", server="review server", event="[sample]", **WORDS)
    waiter._deliver(tool, 'Two lines & | % ^ "quoted"', "thread-1")
    assert ran == [[str(program), "queue", "--thread", "thread-1", "--message", '[sample]\nTwo lines & | % ^ "quoted"']]


def test_a_line_goes_into_the_antigravity_conversation_through_the_program_antigravity_names(monkeypatch) -> None:
    """Antigravity names, in the environment of the commands its agent runs, the program whose
    agentapi sends into a conversation: the line goes to it whole, after the event's label, and
    is sent again until it is taken."""
    import subprocess

    answers = iter([1, 0])
    ran = []
    monkeypatch.setenv("ANTIGRAVITY_AGENTAPI_EXE", "/opt/agy")
    monkeypatch.setattr(subprocess, "run", lambda argv, **_: ran.append(argv) or subprocess.CompletedProcess(argv, next(answers)))
    monkeypatch.setattr(waiter.time, "sleep", lambda seconds: None)
    tool = Tool(name="sample-mcp-web", package="sample", server="review server", event="[sample]", **WORDS)
    waiter._deliver(tool, "-Two lines\nquoted", None, "conversation-1")
    sent = ["/opt/agy", "agentapi", "send-message", "--", "conversation-1", "[sample]\n-Two lines\nquoted"]
    assert ran == [sent, sent]


def test_a_waiter_for_an_antigravity_conversation_needs_the_program_antigravity_names(monkeypatch) -> None:
    monkeypatch.delenv("ANTIGRAVITY_AGENTAPI_EXE", raising=False)
    tool = Tool(name="sample-mcp-web", package="sample", server="review server", event="[sample]", **WORDS)
    with pytest.raises(SystemExit, match="ANTIGRAVITY_AGENTAPI_EXE is not set"):
        waiter.main(tool, ["8765", "one", "--antigravity", "conversation-1"])
    with pytest.raises(SystemExit, match="usage"):
        waiter.main(tool, ["8765", "one", "--antigravity", "conversation-1", "--codex", "thread-1"])


def test_a_codex_exe_on_path_is_run_as_it_is_and_elsewhere_codex_by_name(monkeypatch, tmp_path) -> None:
    import sys

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(waiter.shutil, "which", lambda name: str(tmp_path / "codex.exe"))
    assert waiter._codex() == str(tmp_path / "codex.exe")
    monkeypatch.setattr(sys, "platform", "linux")
    assert waiter._codex() == "codex"


def test_the_waiter_writes_utf8_whatever_the_system_writes_a_pipe_in(tmp_path) -> None:
    """On Windows a pipe takes the system's code page, cp949 on a Korean one, and the [gone]
    line holds Windows' own words for a refused connection: the waiter writes UTF-8, which its
    readers read."""
    import subprocess
    import sys

    script = ("import sys; from tex_mcp_web.shared import waiter; from tex_mcp_web.shared.tool import Tool\n"
              "tool = Tool(name='sample-mcp-web', package='sample', server='review server', event='[sample]',\n"
              "            plugin='sample-mcp', page='review page', person='reviewer', work='review', press='[review]')\n"
              "waiter.wait = lambda *args: waiter._deliver(tool, '[gone] 대상 컴퓨터에서 연결을 거부했으므로', None)\n"
              "waiter.main(tool, ['8765', 'one'])\n")
    done = subprocess.run([sys.executable, "-c", script], capture_output=True,
                          env={**os.environ, "PYTHONIOENCODING": "cp949"}, cwd=Path(waiter.__file__).parents[2])
    assert done.returncode == 0, done.stderr
    assert done.stdout.decode("utf-8").splitlines() == ["[gone] 대상 컴퓨터에서 연결을 거부했으므로"]


@pytest.mark.parametrize("seconds, told", [
    (5, ["[moved] another waiter took over"]),
    (60, ["[gone] review server unreachable (refused); waiting for it", "[back] review server reachable again",
          "[moved] another waiter took over"]),
])
def test_a_server_is_counted_gone_only_once_it_stays_unreachable(monkeypatch, seconds, told) -> None:
    """A server that starts again, as after an update, is back within moments, and its waiter
    says nothing of it; one that stays away is said to be gone, and back once it answers."""
    import urllib.error

    clock = [0.0]
    delivered = []

    class Answer:
        headers = {"X-Moved": "1"}

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return b"[moved] another waiter took over"

    def opened(request, timeout=None):
        if clock[0] < seconds:
            raise urllib.error.URLError("refused")
        return Answer()

    monkeypatch.setattr(urllib.request, "urlopen", opened)
    monkeypatch.setattr(waiter.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(waiter.time, "sleep", lambda wait: clock.__setitem__(0, clock[0] + wait))
    monkeypatch.setattr(waiter, "_deliver", lambda tool, line, *rest: delivered.append(line))
    tool = Tool(name="sample-mcp-web", package="sample", server="review server", event="[sample]", **WORDS)
    waiter.wait(tool, 8765, "one")
    assert delivered == told
