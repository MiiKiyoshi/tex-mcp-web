"""The plugin's monitor (shared/monitor.py) ended outright, as Claude Code may end it on a reload
or a crash, leaves no waiter running: one left would keep taking presses that reach no one."""

import contextlib
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path

import psutil
import pytest

from tex_mcp_web.shared import plugin_monitor
from tex_mcp_web.tool import TOOL

# A waiter that prints once every process of it has started and then waits. Given 2, it runs as
# two processes, as a waiter does on Windows from an environment's python.exe, a launcher that
# runs the real Python under it.
WAITER = """import subprocess, sys, time
if sys.argv[1] == "2":
    subprocess.run([sys.executable, sys.argv[0], "1"])
else:
    print("waiting", flush=True)
    time.sleep(120)
"""


@pytest.mark.skipif(sys.platform == "darwin", reason="macOS has no way to end a process with the one that started it")
@pytest.mark.parametrize("processes", [1, 2])
def test_a_monitor_ended_outright_takes_its_waiter_with_it(tmp_path: Path, monkeypatch, processes: int) -> None:
    if processes == 2 and os.name != "nt":
        pytest.skip("on Linux the kernel ends only the process the monitor starts, and a waiter is one process there")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    monkeypatch.setattr(TOOL, "monitors", tmp_path / "tex-mcp-web" / "monitor")
    # A process of the test's stands for the session, and lives on while its monitor is ended.
    session = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    monkeypatch.setattr(plugin_monitor, "claude_pid", lambda: session.pid)
    monitor = subprocess.Popen([sys.executable, "-m", "tex_mcp_web.monitor", str(session.pid)],
                               stdout=subprocess.PIPE, text=True)
    below: list[psutil.Process] = []
    try:
        deadline = time.monotonic() + 10
        while plugin_monitor.monitored_session(TOOL) != session.pid:
            assert time.monotonic() < deadline, "the monitor did not record itself"
            time.sleep(0.05)
        waiter = tmp_path / "waiter.py"
        waiter.write_text(WAITER, encoding="utf-8")
        python = shlex.quote(Path(sys.executable).as_posix())
        assert plugin_monitor.hand_over(TOOL, f"{python} {shlex.quote(waiter.as_posix())} {processes}")
        assert monitor.stdout.readline().strip() == "waiting"
        below = psutil.Process(monitor.pid).children(recursive=True)
        assert len(below) >= processes
        # SIGKILL, or TerminateProcess on Windows: the monitor's own cleanup never runs.
        monitor.kill()
        monitor.wait()
        assert psutil.wait_procs(below, timeout=10)[1] == []
    finally:
        for process in below:
            with contextlib.suppress(psutil.Error):
                process.kill()
        for process in (monitor, session):
            if process.poll() is None:
                process.kill()
            process.wait()


@contextlib.contextmanager
def claude_on_a_mac(tmp_path: Path, script: str):
    """A process that runs *script* and that the system names as macOS names Claude Code: by its
    file, versions/2.1.358, which the claude it was started as is a link to."""
    version = tmp_path / "2.1.358"
    version.symlink_to("/bin/bash")
    session = subprocess.Popen(["claude", "-c", script + "\n:"], executable=version)
    try:
        yield psutil.Process(session.pid)
    finally:
        for process in [*psutil.Process(session.pid).children(recursive=True), session]:
            with contextlib.suppress(psutil.Error):
                process.kill()
        session.wait()


@pytest.mark.skipif(os.name == "nt", reason="Windows names a process by the file it was started as")
def test_a_monitor_stays_with_a_claude_the_system_names_by_its_version(tmp_path: Path, monkeypatch) -> None:
    """On a Mac every monitor ended as its session started, and Claude Code said so each time."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    monkeypatch.setattr(TOOL, "monitors", tmp_path / "tex-mcp-web" / "monitor")
    with claude_on_a_mac(tmp_path, f"{shlex.quote(sys.executable)} -m tex_mcp_web.monitor") as session:
        assert session.name() != "claude"
        record = TOOL.monitors / f"{session.pid}.monitor"
        deadline = time.monotonic() + 20
        while not (record.exists() and record.read_text()):
            assert time.monotonic() < deadline, "the monitor did not record itself"
            time.sleep(0.05)
        monitor = psutil.Process(int(record.read_text()))
        time.sleep(1.5)     # it looks for its session once a second
        assert monitor.is_running() and monitor.status() != psutil.STATUS_ZOMBIE


@pytest.mark.skipif(os.name == "nt", reason="Windows names a process by the file it was started as")
def test_a_codex_the_system_names_by_its_build_is_still_a_codex(tmp_path: Path) -> None:
    """A Codex under a Claude Code shell answers for its own servers, whatever file it is a link to."""
    build = tmp_path / "codex-aarch64-apple-darwin"
    build.symlink_to("/bin/bash")
    with claude_on_a_mac(tmp_path, f"(exec -a codex {shlex.quote(str(build))} -c 'sleep 60; :') & wait") as session:
        deadline = time.monotonic() + 20
        while not (below := [each for each in session.children(recursive=True) if each.name() == "sleep"]):
            assert time.monotonic() < deadline, "the codex did not start"
            time.sleep(0.05)
        assert plugin_monitor.session_of(below[0].pid) is None
        assert plugin_monitor.session_of(session.pid) == session.pid
