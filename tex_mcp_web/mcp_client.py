"""Shared ownership of the review server, bound to the MCP process."""

import asyncio
import concurrent.futures
import json
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

import yaml

from . import page_token
from .shared import filelock
from .config import DEFAULT_CONFIG_NAME, Config, find_config, get_watch_dir, load_config

# How a folder is set up for review, read only when it is: an agent follows it with its shell.
INIT_GUIDE = Path(__file__).resolve().parent / "agent" / "init.md"
CLI = Path(sys.executable).parent / "tex-mcp-web"


class ProjectSetupError(RuntimeError):
    def __init__(self, config_path: Path, error: Exception):
        super().__init__(f"{config_path}: {error}")
        self.config_path = config_path


class SharedProjectServer:
    """One MCP process serves; peers using the same project share its listener."""

    # The start reads the paper's sources; against a cold filesystem that is seconds,
    # and nothing waits on it any more except the tool call that asked for it.
    START_TIMEOUT = 30

    def __init__(self, config: Config):
        if config.config_path is None:
            raise ValueError("configuration has no file path")
        self.config_path = config.config_path.resolve()
        self.watch_dir = get_watch_dir(config).resolve()
        self.port = config.port
        self.lock_handle = None
        self.lock_guard = threading.Lock()
        self.thread: threading.Thread | None = None
        self.ready = threading.Event()
        self.start_error: BaseException | None = None
        self.start_task: asyncio.Task | None = None
        self.loop: asyncio.AbstractEventLoop | None = None
        self.server: Any = None

    def _remote_identity(self) -> str | None:
        """The config file the server on this port runs from, or None when nothing answers.

        A server is shared only by the same config file: two configs can serve one folder
        with different settings, and a tool must see the project the page serves."""
        try:
            request = urllib.request.Request(f"http://127.0.0.1:{self.port}/paper", headers=page_token.headers())
            with urllib.request.urlopen(request, timeout=0.5) as response:
                data = json.loads(response.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError):
            return None
        if data.get("config_path") is None:
            raise RuntimeError(
                f"port {self.port} is served without a config file, by another project or an "
                "older tex-mcp-web. Restart the MCP server that is using it, or change this port")
        return str(data["config_path"])

    def _serve(self) -> None:
        from .server import TexMcpWebServer

        loop = asyncio.new_event_loop()
        self.loop = loop
        asyncio.set_event_loop(loop)

        async def start() -> None:
            try:
                self.server = TexMcpWebServer(load_config(self.config_path))
                await self.server.setup(self.port)
            except BaseException as error:
                # A cancelled start lands here too, once the synchronous setup returns.
                self.start_error = error
                if self.server is not None:
                    # Whatever setup started (the watcher, the listener) is released
                    # here, or a failed start leaks its watches and its port.
                    await self.server.cleanup()
                    self.server = None
            finally:
                self.ready.set()

        try:
            self.start_task = loop.create_task(start())
            loop.run_until_complete(self.start_task)
            if self.start_error is None:
                loop.run_forever()
                loop.run_until_complete(self.server.cleanup())
        finally:
            loop.close()
            # The lock is tied to this thread's life: a start that was given up on still
            # frees it when its cleanup is done.
            self._release_lock()

    def busy(self) -> bool:
        """Whether the server this process runs has work under way that a restart would cut
        (TexMcpWebServer.busy). A loop that does not answer within a few seconds is taken to be
        at work."""
        server, loop = self.server, self.loop
        if server is None or loop is None or not loop.is_running():
            return False

        async def ask() -> bool:
            return server.busy()

        try:
            return asyncio.run_coroutine_threadsafe(ask(), loop).result(timeout=5)
        except concurrent.futures.TimeoutError:
            return True
        except RuntimeError:
            # The loop closed meanwhile.
            return False

    def vacant(self) -> bool:
        """Whether no process serves the paper: this one does not, and no other holds the
        server's lock, which the process serving it holds for as long as it does. Asks the
        lock alone, so that a look leaves nothing in the server's log."""
        if self.thread is not None and self.thread.is_alive():
            return False
        try:
            with (self.watch_dir / ".tex-mcp-web" / "server.lock").open("a") as handle:
                filelock.lock(handle, wait=False)
                filelock.unlock(handle)
        except BlockingIOError:
            return False
        except OSError:
            # No lock to ask: a start here says what is wrong.
            return True
        return True

    def ensure(self) -> bool:
        """Serve the paper here unless a process serves it already. True when this call
        started it here."""
        if self.thread is not None and self.thread.is_alive():
            if self.ready.is_set() and self.start_error is None:
                return False
            # A start given up on earlier is still winding down; a second thread on top
            # of it would take another set of watches.
            if not self.ready.wait(timeout=self.START_TIMEOUT):
                raise RuntimeError(
                    "review server is still starting; its earlier start was cancelled and "
                    "is cleaning up, try again")
            self.thread.join(timeout=self.START_TIMEOUT)
            if self.thread.is_alive():
                raise RuntimeError("review server is still cleaning up a cancelled start; try again")
            self.thread = None
        identity = self._remote_identity()
        if identity is not None:
            if Path(identity).resolve() != self.config_path:
                raise RuntimeError(
                    f"port {self.port} serves {identity}, not {self.config_path}. Change one project's port")
            return False
        lock_path = self.watch_dir / ".tex-mcp-web" / "server.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        handle = lock_path.open("a")
        # Another process holds the lock while it starts the server, which may take as long as
        # a start here may, or while it stops serving, after which the lock is free to take.
        deadline = time.monotonic() + self.START_TIMEOUT
        while True:
            try:
                filelock.lock(handle, wait=False)
                break
            except BlockingIOError:
                pass
            identity = self._remote_identity()
            if identity is not None:
                handle.close()
                if Path(identity).resolve() != self.config_path:
                    raise RuntimeError(f"port {self.port} serves another config: {identity}")
                return False
            if time.monotonic() > deadline:
                handle.close()
                raise RuntimeError(f"review server lock is held but port {self.port} is not reachable")
            time.sleep(0.1)
        self.lock_handle = handle
        self.ready.clear()
        self.start_error = None
        self.start_task = None
        self.thread = threading.Thread(target=self._serve, name="tex-mcp-web", daemon=True)
        self.thread.start()
        if not self.ready.wait(timeout=self.START_TIMEOUT):
            # Setup runs synchronously on the loop, so the cancel takes effect only once
            # it returns; the thread then cleans up what it started and frees the lock.
            if self.loop is not None and self.start_task is not None:
                self.loop.call_soon_threadsafe(self.start_task.cancel)
            raise RuntimeError(
                f"review server did not start within {self.START_TIMEOUT} seconds; "
                "the start is cancelled and cleans up in the background, try again")
        if self.start_error is not None:
            error = self.start_error
            self.stop()
            raise RuntimeError(f"review server failed to start: {error}")
        return True

    def stop(self) -> None:
        if self.loop is not None and self.loop.is_running():
            self.loop.call_soon_threadsafe(self.loop.stop)
        if self.thread is not None:
            self.thread.join(timeout=10)
        self.thread = None
        self.loop = None
        self.server = None
        self._release_lock()

    def _release_lock(self) -> None:
        with self.lock_guard:
            if self.lock_handle is not None:
                filelock.unlock(self.lock_handle)
                self.lock_handle.close()
                self.lock_handle = None


class ProjectBinding:
    """Bind one MCP process to the project discovered from its startup directory.

    *on_serve* runs with the server each time this process comes to it afresh: at the first
    connection, whether it starts the server or finds it running, and whenever it starts the
    server again because the process that served the paper went away."""

    # How often keep() looks whether the server of a bound project still runs, in seconds.
    KEEP_EVERY = 5.0

    def __init__(self, start_dir: Path, on_serve: Callable[[SharedProjectServer], None] | None = None):
        self.start_dir = start_dir.resolve()
        self.on_serve = on_serve
        self._lock = threading.Lock()
        self._shared: SharedProjectServer | None = None

    def describe(self) -> Path | None:
        """Read the project's configuration without starting anything.

        Enough to say at startup that a paper is misconfigured, and no more: the server
        it would serve is started by the first tool call that needs one.
        """
        config_path = find_config(self.start_dir)
        if config_path is None:
            return None
        try:
            load_config(config_path)
        except (OSError, TypeError, ValueError, yaml.YAMLError) as error:
            raise ProjectSetupError(config_path, error) from error
        return config_path

    def bound_config_path(self) -> Path | None:
        """The config a successful connection bound to, or None, without connecting."""
        with self._lock:
            return None if self._shared is None else self._shared.config_path

    def bound_dir(self) -> Path | None:
        """The paper's folder a successful connection serves, or None, without connecting."""
        with self._lock:
            return None if self._shared is None else self._shared.watch_dir

    def connect(self) -> SharedProjectServer | None:
        with self._lock:
            if self._shared is not None:
                shared = self._shared
                afresh = shared.ensure()
            else:
                config_path = find_config(self.start_dir)
                if config_path is None:
                    return None
                try:
                    shared = SharedProjectServer(load_config(config_path))
                    shared.ensure()
                except (OSError, RuntimeError, TypeError, ValueError, yaml.YAMLError) as error:
                    raise ProjectSetupError(config_path, error) from error
                self._shared = shared
                afresh = True
        if afresh and self.on_serve is not None:
            self.on_serve(shared)
        return shared

    def busy(self) -> bool:
        """Whether the server this process runs has work under way that a restart would cut."""
        shared = self._shared
        return shared is not None and shared.busy()

    def keep(self) -> None:
        """Look every KEEP_EVERY seconds, once this process is bound to a project, whether
        the project's server still runs, and serve it here when the process that served it has
        gone: its session ended, or an update replaced it (shared/relay.py). Runs in a thread
        of its own and never returns; a failure is said once on stderr until it changes."""
        said = None
        while True:
            time.sleep(self.KEEP_EVERY)
            shared = self._shared
            if shared is None or not shared.vacant():
                continue
            try:
                self.connect()
                said = None
            except (OSError, RuntimeError) as error:
                if str(error) != said:
                    print(f"tex-mcp-web could not serve the paper again: {error}", file=sys.stderr)
                    said = str(error)

    def require_shared(self) -> SharedProjectServer:
        shared = self.connect()
        if shared is None:
            raise RuntimeError(
                f"this folder is not set up for review: no {DEFAULT_CONFIG_NAME} was found in "
                f"{self.start_dir} or its parents. A config written here can point to the paper's folder "
                f"anywhere with dir. Ask the user whether to set it up now; if they agree, "
                f"follow {INIT_GUIDE}, using {CLI} as the tex-mcp-web command."
            )
        return shared

    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.require_shared().port}"

    def stop(self) -> None:
        with self._lock:
            if self._shared is not None:
                self._shared.stop()
            self._shared = None
