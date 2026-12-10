"""The relay (shared/relay.py): the agent's connection to the MCP server stays open while an
update of the package is started in a new server, between the agent's calls."""

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from tex_mcp_web.shared import relay

# A server that answers as an MCP server does, one JSON line each, and says which code it
# loaded: the text of code.py in its package when it started. With --check it fails when that
# text says broken.
SERVER = r'''
import json, os, signal, sys, time
from tex_mcp_web.shared import filelock
package, log = sys.argv[1], sys.argv[2]
code = open(os.path.join(package, "code.py"), encoding="utf-8").read().strip()
if sys.argv[-1] == "--check":
    sys.exit(1 if code == "broken" else 0)

def note(*words):
    with open(log, "a", encoding="utf-8") as file:
        file.write(" ".join(map(str, words)) + "\n")

def answer(message, result):
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result}) + "\n")
    sys.stdout.flush()

def terminated(signum, frame):
    note("terminated", code)
    sys.exit(0)

signal.signal(signal.SIGTERM, terminated)
note("started", code)
for line in sys.stdin:
    message = json.loads(line)
    method = message.get("method")
    note("heard", method, message.get("id"))
    if method == "initialize":
        answer(message, {"capabilities": {"tools": {}}, "serverInfo": {"name": "server", "version": code}})
    elif method == "tools/call":
        name = message["params"]["name"]
        if name == "slow":
            time.sleep(message["params"]["arguments"]["seconds"])
        if name == "end":
            sys.exit(3)
        if name == "silent":
            continue
        if name == "work":
            # Work under way until the call done, which the relay hears of through the lock
            # BUSY_ENV names.
            held = open(os.environ["MCP_RELAY_BUSY"], "a")
            filelock.lock(held)
        if name == "done":
            filelock.unlock(held)
            held.close()
        answer(message, {"code": code, "pid": os.getpid(), "session": os.environ.get("MCP_RELAY_SESSION")})
note("ended", code)
'''


class Agent:
    """The relay in a process of its own, with the agent's side of its connection."""

    def __init__(self, tmp_path: Path, code: str = "one"):
        self.package = tmp_path / "package"
        self.package.mkdir()
        self.log = tmp_path / "server.log"
        self.lock = tmp_path / "update.lock"
        self.write(code)
        server = tmp_path / "server.py"
        server.write_text(SERVER, encoding="utf-8")
        runner = (
            "import sys\nfrom pathlib import Path\nfrom tex_mcp_web.shared import relay\n"
            "relay.LOOK_EVERY = 0.1\nrelay.END_TIMEOUT = 0.5\n"
            f"relay.update_lock = lambda: Path({str(self.lock)!r})\n"
            f"command = [sys.executable, {str(server)!r}, {str(self.package)!r}, {str(self.log)!r}]\n"
            f"relay.run(Path({str(self.package)!r}), command)\n")
        self.process = subprocess.Popen([sys.executable, "-c", runner], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        # The answers by the id they answer, and every other line in the order it came.
        self.answers: dict = {}
        self.others: list = []
        self.heard = threading.Condition()
        threading.Thread(target=self._listen, daemon=True).start()
        self.next_id = 0

    def write(self, code: str) -> None:
        path = self.package / "code.py"
        path.write_text(code, encoding="utf-8")
        # The file system's clock may step more coarsely than two writes of the same size.
        stamp = time.time_ns()
        os.utime(path, ns=(stamp, stamp))

    def _listen(self) -> None:
        for line in iter(self.process.stdout.readline, b""):
            message = json.loads(line)
            with self.heard:
                if "id" in message and "method" not in message:
                    self.answers[message["id"]] = message
                else:
                    self.others.append(message)
                self.heard.notify_all()

    def send(self, message: dict) -> None:
        self.process.stdin.write(json.dumps({"jsonrpc": "2.0", **message}).encode("utf-8") + b"\n")
        self.process.stdin.flush()

    def ask(self, method: str, params: dict | None = None) -> int:
        self.next_id += 1
        self.send({"id": self.next_id, "method": method, "params": params or {}})
        return self.next_id

    def answer(self, asked, timeout: float = 10) -> dict:
        """The answer to the request *asked*."""
        with self.heard:
            assert self.heard.wait_for(lambda: asked in self.answers, timeout), f"no answer to {asked}"
            return self.answers[asked]

    def start(self) -> dict:
        result = self.answer(self.ask("initialize", {"clientInfo": {"name": "agent"}}))["result"]
        self.send({"method": "notifications/initialized"})
        return result

    def call(self, name: str, **arguments) -> dict:
        return self.answer(self.ask("tools/call", {"name": name, "arguments": arguments}), timeout=20)["result"]

    def runs(self, code: str, timeout: float = 15) -> dict:
        """Calls until the server runs *code*, and the last answer."""
        deadline = time.monotonic() + timeout
        while (said := self.call("code"))["code"] != code:
            assert time.monotonic() < deadline, f"still {said['code']}"
            time.sleep(0.1)
        return said

    def end(self) -> int:
        self.process.stdin.close()
        return self.process.wait(timeout=30)


@pytest.fixture
def agent(tmp_path):
    started = Agent(tmp_path)
    yield started
    if started.process.poll() is None:
        started.process.kill()
        started.process.wait()


def test_changed_code_starts_in_a_new_server_on_the_same_connection(agent):
    result = agent.start()
    # The relay says the tools may change, which a server alone does not.
    assert result["capabilities"]["tools"]["listChanged"] is True
    first = agent.call("code")
    assert first["code"] == "one"
    agent.write("two")
    second = agent.runs("two")
    assert second["pid"] != first["pid"]
    # Both servers are told the same session, by which the page knows them as one.
    assert first["session"] == second["session"] and first["session"]
    assert relay.SESSION_ENV == "MCP_RELAY_SESSION"
    assert {"jsonrpc": "2.0", "method": "notifications/tools/list_changed"} in agent.others
    # The new server was given the agent's initialize, under the relay's own id, and its
    # initialized; the answer to that initialize stayed with the relay.
    log = agent.log.read_text(encoding="utf-8").splitlines()
    assert log[log.index("started two"):][:3] == ["started two", f"heard initialize {relay.OWN_ID}",
                                                  "heard notifications/initialized None"]
    assert "ended one" in log
    assert relay.OWN_ID not in agent.answers
    assert agent.end() == 0
    assert agent.log.read_text(encoding="utf-8").splitlines()[-1] == "ended two"


def test_a_call_running_when_the_code_changes_is_answered_by_the_server_it_went_to(agent):
    agent.start()
    # Longer than a server is given to end once its input is closed.
    slow = agent.ask("tools/call", {"name": "slow", "arguments": {"seconds": 2}})
    time.sleep(0.2)
    agent.write("two")
    # Calls made meanwhile go to the server that runs, until the slow one is answered.
    assert agent.call("code")["code"] == "one"
    assert agent.answer(slow)["result"]["code"] == "one"
    agent.runs("two")


def test_new_code_waits_for_the_work_the_server_has_under_way(agent):
    """Work the server runs between the agent's calls, as a build or a translation, is not
    cut: the new code starts once the server says it is done."""
    agent.start()
    agent.call("work")
    agent.write("two")
    # Long enough for the relay to have seen the new code and checked it.
    time.sleep(2)
    assert agent.call("code")["code"] == "one"
    agent.call("done")
    agent.runs("two")


def test_a_server_holds_the_busy_lock_while_it_says_it_is_at_work(tmp_path, monkeypatch):
    busy = tmp_path / "busy"
    monkeypatch.setenv(relay.BUSY_ENV, str(busy))
    monkeypatch.setattr(relay, "BUSY_EVERY", 0.05)
    working = [False]
    relay.hold_while(lambda: working[0])

    def held(expected):
        deadline = time.monotonic() + 3
        while relay._held(busy) != expected:
            assert time.monotonic() < deadline, f"held is not {expected}"
            time.sleep(0.02)

    working[0] = True
    held(True)
    working[0] = False
    held(False)


def test_a_request_the_agent_cancelled_does_not_hold_the_new_code_back(agent):
    agent.start()
    silent = agent.ask("tools/call", {"name": "silent", "arguments": {}})
    agent.send({"method": "notifications/cancelled", "params": {"requestId": silent}})
    agent.write("two")
    agent.runs("two")


def test_code_that_does_not_build_leaves_the_running_server(agent):
    agent.start()
    agent.write("broken")
    time.sleep(1.5)
    assert agent.call("code")["code"] == "one"
    agent.write("three")
    agent.runs("three")


def test_an_update_of_the_install_is_waited_for(agent):
    from tex_mcp_web.shared import filelock

    agent.start()
    with agent.lock.open("a") as handle:
        filelock.lock(handle)
        agent.write("two")
        time.sleep(1.5)
        assert agent.call("code")["code"] == "one"
        filelock.unlock(handle)
    agent.runs("two")


def test_the_agent_ending_the_relay_ends_the_server_as_it_would_end_it(agent):
    """An agent that ends its server with SIGTERM ends the relay so, and the relay gives the
    server the same signal, whose handler cleans up as it would without the relay. Windows
    ends a process outright, with nothing to catch, and the server ends with the relay
    (tied.py)."""
    import psutil

    agent.start()
    server = psutil.Process(agent.call("code")["pid"])
    agent.process.terminate()
    if os.name == "nt":
        agent.process.wait(timeout=10)
        server.wait(timeout=10)
        return
    assert agent.process.wait(timeout=10) == 0
    assert agent.log.read_text(encoding="utf-8").splitlines()[-1] == "terminated one"


def test_a_server_that_ends_by_itself_ends_the_relay_with_its_code(agent):
    agent.start()
    agent.ask("tools/call", {"name": "end", "arguments": {}})
    assert agent.process.wait(timeout=10) == 3



@pytest.mark.parametrize("started", ["program", "module", "code"])
def test_the_child_is_started_as_this_process_was(tmp_path, monkeypatch, started):
    """An installed program starts its child by itself, which keeps its name; Python run with
    -m or -c starts it with the same arguments."""
    entry = tmp_path / "tex-mcp"
    entry.write_text("", encoding="utf-8")
    argv, orig, expected = {
        "program": ([str(entry), "mcp"], ["python", str(entry), "mcp"], [str(entry), "mcp"]),
        "module": ([str(tmp_path / "cli.py"), "mcp"], ["python", "-m", "tool.cli", "mcp"],
                   [sys.executable, "-m", "tool.cli", "mcp"]),
        "code": (["-c"], ["python", "-c", "run()"], [sys.executable, "-c", "run()"]),
    }[started]
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setattr(sys, "orig_argv", orig)
    assert relay.program() == expected

def test_tex_mcp_relays_by_itself_and_keeps_its_process_name(tmp_path):
    """The program the agent starts runs the server as its child, the same program, which tools
    that list running servers know by its name."""
    program = Path(sys.executable).parent / "tex-mcp"
    if not program.exists():
        pytest.skip("tex-mcp is not installed beside this Python")
    process = subprocess.Popen([str(program)], cwd=tmp_path, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    try:
        process.stdin.write(b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18",'
                            b'"capabilities":{},"clientInfo":{"name":"agent","version":"1"}}}\n')
        process.stdin.flush()
        answer = json.loads(process.stdout.readline())
        assert answer["result"]["capabilities"]["tools"]["listChanged"] is True
        import psutil

        children = psutil.Process(process.pid).children()
        assert [child.cmdline()[-1] for child in children] == ["--child"]
        assert children[0].cmdline()[:-1] == psutil.Process(process.pid).cmdline()
    finally:
        process.stdin.close()
        assert process.wait(timeout=30) == 0
