"""Who is in the paper's Overleaf project, where their cursors are, and what they change,
read from the session Overleaf's own editor keeps open, signed in with the reviewer's cookie.

Overleaf's editor talks to its real-time service over socket.io 0.9: a handshake names the
project, the service answers with the project's files, and from then on it tells the editor
who moved where (clientTracking.*) and every edit applied to any file (otUpdateApplied).
This reads that and sends no edit to the text. It asks once who is connected, and opens the
main file (joinDoc) to learn what kind of file it is. The reviewer's cursor in the others'
editors is where the cursor is in the page's editor, in the file open there, which the page
tells: the session opens that file and keeps it open while the cursor is in it, as Overleaf's
editor does, and sends the place (clientTracking.updatePosition). An editor that sees another's
cursor sends its own twice a second, and one that sees none every five minutes. A file that is
not on Overleaf shows nothing. Only a session's end takes a cursor from the others' editors, so
hiding the cursor joins the project anew. So does the server when the place last sent is
nobody's any more (stranded): the page that told it went, or its cursor is in a file that is
not on Overleaf.
The service also says when a comment changes, and when an edit made with track changes on
comes or a suggested edit is accepted, which is passed on for the server to read.
When the reviewer sends a new thread, the session puts it on its words with an edit that
changes no text, as the editor does for a comment. When the reviewer rejects suggested edits,
the session makes the edit that takes them back, as the editor does. With a sync attached,
the session also carries the files' edits both ways (overleaf_sync); a file added, renamed or
deleted on Overleaf joins the project again, to read its files anew. Without one, the session
takes a file or folder added or deleted on Overleaf into its tree, as the editor does, and
stays in the project; a rename or a move joins it again.

The protocol is the service's own (services/real-time in overleaf/overleaf), not a public
API; a change on Overleaf's side ends in an error here, never in a change there.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from typing import Any, Awaitable, Callable, Collection

import aiohttp

from . import __version__
from . import overleaf_ot as ot
from .overleaf import change_seed, project_of
from .overleaf_sync import _decode, _suggestions

logger = logging.getLogger(__name__)

_FRAME = re.compile(r"^(\d):(\d*)(\+?):([^:]*):?(.*)$", re.S)
_ASK_USERS = 1
_OPEN_MAIN = 2
# What the editor is told when comments change. edit-message is left out: a reworded message
# stays as it came in.
COMMENT_NEWS = ("new-comment", "new-comment-threads", "delete-message", "resolve-thread", "reopen-thread",
                "delete-thread")
# What the server is told, as a comment's news, when suggested edits may have changed.
TRACKED = "tracked"
# What the server is told, as a comment's news, when the project's files changed on Overleaf.
FILES = "files"


def _paths(folder: dict, prefix: str = "") -> dict[str, str]:
    """{doc id: path} under one folder of the project's tree."""
    found = {}
    for doc in folder.get("docs") or []:
        if isinstance(doc, dict) and doc.get("_id"):
            found[str(doc["_id"])] = prefix + str(doc.get("name", ""))
    for child in folder.get("folders") or []:
        if isinstance(child, dict):
            found.update(_paths(child, f"{prefix}{child.get('name', '')}/"))
    return found


def _uploads(folder: dict, prefix: str = "") -> tuple[dict[str, dict[str, str]], dict[str, str]]:
    """The uploaded files under one folder of the project's tree, {path: {id, hash}}, and its
    folders, {path: id}, the folder itself as *prefix* ("" at the top)."""
    files: dict[str, dict[str, str]] = {}
    folders = {prefix.rstrip("/"): str(folder.get("_id", ""))}
    for ref in folder.get("fileRefs") or []:
        if isinstance(ref, dict) and ref.get("_id"):
            files[prefix + str(ref.get("name", ""))] = {"id": str(ref["_id"]), "hash": str(ref.get("hash", ""))}
    for child in folder.get("folders") or []:
        if isinstance(child, dict):
            more, inner = _uploads(child, f"{prefix}{child.get('name', '')}/")
            files.update(more)
            folders.update(inner)
    return files, folders


def _name(person: Any) -> str:
    if not isinstance(person, dict):
        return ""
    return str(person.get("name") or " ".join(
        str(person[key]) for key in ("first_name", "last_name") if person.get(key)) or "").strip()


class SessionRefused(Exception):
    """Overleaf refused the session cookie."""


class _JoinAgain(Exception):
    """Nothing went wrong, and the session joins the project again: Overleaf asked it to, or
    the project's files changed in a way that only a new join reads."""


class _TooSoon(Exception):
    """Overleaf refused the join because this account joined the project too often lately."""


# What Overleaf says when the project's files change: the session is begun again.
_STRUCTURE = ("reciveNewDoc", "reciveNewFile", "reciveNewFolder", "reciveEntityRename", "reciveEntityMove",
              "removeEntity")


class _Session:
    """Asking Overleaf over one open connection, and waiting for its answer."""

    def __init__(self, ws: aiohttp.ClientWebSocketResponse, public_id: str) -> None:
        self.ws = ws
        self.public_id = public_id
        self.waiting: dict[int, asyncio.Future] = {}
        self._next = 10

    async def emit(self, name: str, args: list) -> None:
        await self.ws.send_str("5:::" + json.dumps({"name": name, "args": args}))

    async def call(self, name: str, args: list, timeout: float = 30) -> list:
        self._next += 1
        number, answer = self._next, asyncio.get_running_loop().create_future()
        self.waiting[number] = answer
        try:
            await self.ws.send_str(f"5:{number}+::" + json.dumps({"name": name, "args": args}))
            return await asyncio.wait_for(answer, timeout)
        finally:
            self.waiting.pop(number, None)

    def answered(self, number: int, reply: list) -> bool:
        answer = self.waiting.get(number)
        if answer is None:
            return False
        if not answer.done():
            answer.set_result(reply)
        return True

    def closed(self) -> None:
        for answer in self.waiting.values():
            if not answer.done():
                answer.set_exception(ConnectionError("the connection to Overleaf closed"))


class LivePresence:
    """One connection to the project's editor session, kept up until stopped, which changes
    no text unless a sync is attached."""

    # Seconds before each try to connect again after a lost connection, the last for every
    # try after it. A join that gets in starts them over.
    RETRY_DELAYS: tuple[float, ...] = (2, 5, 15, 30, 60)
    # How long the session waits before it joins again when nothing went wrong.
    REJOIN_PAUSE: float = 1.0
    # How long the session waits after Overleaf refused a join because this account joined the
    # project too often lately, as long as Overleaf's own editor waits then.
    TOO_SOON_WAIT: float = 15.0

    def __init__(self, link: str, cookie: Callable[[], tuple[str, str] | None], changed: Callable[[], Any], *,
                 comments: Callable[[str, list], Any] = lambda name, args: None, sync: Any = None) -> None:
        self.server, self.project = project_of(link)
        self.link = link
        self._cookie = cookie
        self._changed = changed
        self._comments = comments
        self.sync = sync
        # The files brought together by hand (overleaf_sync.HandSync), when they do not follow live.
        self.files: Any = None
        self._session_api: _Session | None = None
        self.comments_trouble = ""
        self.doc_type = ""
        self._task: asyncio.Task | None = None
        self.status = "off"
        self.message = ""
        # The project's name on Overleaf, which a downloaded PDF is named after.
        self.project_name = ""
        # The reviewer's own name on Overleaf, read with who is in the project, which tells
        # the threads the reviewer answered last from those someone else did.
        self.me = ""
        self._me = ""
        self._main_doc = ""
        # Whether the session got into the project since it last connected.
        self._joined = False
        self._docs: dict[str, str] = {}
        self._uploads: dict[str, dict[str, str]] = {}
        self._folders: dict[str, str] = {}
        self._people: dict[str, str] = {}
        self._users: dict[str, dict] = {}
        self._changes: dict[str, dict] = {}
        # Whom Overleaf tracks the edits of, the reviewer's place in the project, and the
        # reviewer's account, read with who is in the project.
        self._track_state: Any = None
        self._permission = ""
        self._user_id = ""
        # The reviewer's cursor: the place the page tells (path, row, column), the one this
        # session sent, the file opened for it besides the main one, and the sending under way.
        # Places wait until the main file is open.
        self._place: tuple[str, int, int] | None = None
        self._shown: tuple[str, int, int] | None = None
        self._cursor_doc = ""
        self._placing: asyncio.Task | None = None
        self._main_open = False

    # ----- What the page shows -----

    def snapshot(self) -> dict:
        users = [
            {"id": client, "user_id": user.get("user_id", ""), "name": user.get("name", ""),
             "file": self._docs.get(str(user.get("doc_id")), None), "row": user.get("row"),
             "column": user.get("column")}
            for client, user in self._users.items()
        ]
        changes = sorted(self._changes.values(), key=lambda change: change["at"], reverse=True)
        return {"status": self.status, "message": self.message, "project": self.link,
                "users": sorted(users, key=lambda user: user["name"]), "changes": changes,
                "comments_trouble": self.comments_trouble, "doc_type": self.doc_type, "me": self.me,
                "tracking": self.tracking() if self.status == "live" else None,
                "files": (self.sync.snapshot() if self.sync is not None
                          else self.files.snapshot() if self.files is not None else []),
                "by_hand": self.files.state() if self.files is not None else None}

    def tracking(self) -> bool | None:
        """Whether an edit sent from here goes to Overleaf as a suggested edit, as Overleaf's
        editor sends the reviewer's: always when the reviewer may only suggest, and otherwise
        while the project's track changes is on for the reviewer's account. None while the
        session does not know whose account it is."""
        if self._permission == "review":
            return True
        state = self._track_state
        if not isinstance(state, dict) or not any(state.values()):
            return False
        if not self._user_id:
            return None
        return bool(state.get(self._user_id))

    def _set(self, status: str, message: str = "") -> None:
        self.status, self.message = status, message
        self._notify()

    def _notify(self) -> None:
        try:
            self._changed()
        except Exception:  # the page's trouble is not the connection's
            logger.exception("Overleaf presence listener failed")

    def _comment_news(self, name: str, args: list) -> None:
        try:
            self._comments(name, args)
        except Exception:  # the server's trouble is not the connection's
            logger.exception("Overleaf comment listener failed")

    # ----- Running -----

    async def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        if self._placing is not None:
            self._placing.cancel()
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        self._users.clear()
        self.status, self.message = "off", ""

    async def _run(self) -> None:
        attempt = 0
        while True:
            cookie = self._cookie()
            if cookie is None:
                self._set("signed_out", "No Overleaf cookie is saved.")
                return
            self._set("connecting")
            self._joined = False
            wait = None
            try:
                await self._session(cookie)
                message = "The connection to Overleaf closed."
            except _JoinAgain:
                # Nothing went wrong, so the page is told of no trouble and the wait is not the
                # one a lost connection takes.
                attempt = 0
                self._set("connecting")
                await asyncio.sleep(self.REJOIN_PAUSE)
                continue
            except _TooSoon:
                wait = self.TOO_SOON_WAIT
                message = (f"Overleaf takes only so many joins a minute from one account to one project; "
                           f"the page joins again in {wait:g} seconds.")
            except SessionRefused as error:
                self._users.clear()
                self._set("signed_out", f"Overleaf did not accept the cookie ({error}); paste a new one.")
                return
            except asyncio.CancelledError:
                raise
            except Exception as error:  # network, protocol: try again later
                logger.info("Overleaf presence: %s", error)
                message = f"Could not stay connected to Overleaf: {error}"
            self._users.clear()
            if self._joined:
                attempt = 0
            if wait is None:
                wait = self.RETRY_DELAYS[min(attempt, len(self.RETRY_DELAYS) - 1)]
                attempt += 1
            self._set("reconnecting", message)
            await asyncio.sleep(wait)

    async def _session(self, cookie: tuple[str, str]) -> None:
        query = f"projectId={self.project}&t={int(time.time() * 1000)}"
        headers = {"Origin": self.server, "User-Agent": f"tex-mcp-web/{__version__} (Mozilla/5.0 compatible)"}
        timeout = aiohttp.ClientTimeout(total=None, connect=20, sock_read=None)
        async with aiohttp.ClientSession(headers=headers, timeout=timeout,
                                         cookie_jar=aiohttp.DummyCookieJar()) as session:
            jar = {cookie[0]: cookie[1]}
            async with session.get(f"{self.server}/socket.io/1/?{query}", allow_redirects=False,
                                   headers={"Cookie": f"{cookie[0]}={cookie[1]}"}) as response:
                # Overleaf takes any cookie here, and refuses a wrong one once the socket is open.
                # Being sent to sign in says the same; any other refusal is tried again.
                if response.status in (301, 302, 303, 307, 308, 401):
                    raise SessionRefused(f"HTTP {response.status}")
                if response.status != 200:
                    raise RuntimeError(f"Overleaf answered the connection with HTTP {response.status}")
                handshake = await response.text()
                # The load balancer's own cookie keeps the socket on the server that knows the sid.
                for name, morsel in response.cookies.items():
                    if name != cookie[0]:
                        jar[name] = morsel.value
            parts = handshake.strip().split(":")
            if len(parts) < 4 or "websocket" not in parts[3].split(","):
                raise RuntimeError(f"unexpected handshake {handshake[:60]!r}")
            sid, heartbeat = parts[0], int(parts[1] or 60)
            socket_url = self.server.replace("https://", "wss://", 1).replace("http://", "ws://", 1)
            cookies = "; ".join(f"{name}={value}" for name, value in jar.items())
            async with session.ws_connect(f"{socket_url}/socket.io/1/websocket/{sid}?{query}",
                                          headers={"Cookie": cookies}, autoping=True) as ws:
                try:
                    await self._listen(ws, heartbeat)
                finally:
                    api, self._session_api = self._session_api, None
                    self._shown = None
                    if api is not None:
                        api.closed()
                        if self.sync is not None:
                            self.sync.session_closed()

    async def _listen(self, ws: aiohttp.ClientWebSocketResponse, heartbeat: int) -> None:
        while True:
            message = await ws.receive(timeout=heartbeat * 2 + 10)
            if message.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.CLOSING):
                return
            if message.type == aiohttp.WSMsgType.ERROR:
                raise RuntimeError(str(ws.exception()))
            if message.type != aiohttp.WSMsgType.TEXT:
                continue
            frame = _FRAME.match(message.data)
            if frame is None:
                continue
            kind, data = frame.group(1), frame.group(5)
            if kind == "2":
                await ws.send_str("2::")
            elif kind == "0":
                return
            elif kind == "7":
                raise RuntimeError(f"socket.io error {data}")
            elif kind == "5":
                payload = json.loads(data)
                await self._event(ws, str(payload.get("name")), payload.get("args") or [])
            elif kind == "6":
                acked = re.match(r"(\d+)\+?(.*)$", data, re.S)
                if acked and self._session_api is not None and self._session_api.answered(
                        int(acked.group(1)), json.loads(acked.group(2) or "[]")):
                    continue
                if acked and int(acked.group(1)) == _ASK_USERS and acked.group(2):
                    self._connected_users(json.loads(acked.group(2)))
                elif acked and int(acked.group(1)) == _OPEN_MAIN:
                    reply = json.loads(acked.group(2) or "[null]")
                    if reply and reply[0] is None:
                        self.doc_type = str(reply[5]) if len(reply) > 5 else ""
                    else:
                        logger.info("Overleaf presence: could not open the main file: %s", reply[0] if reply else "")
                    self._main_open = True
                    self._show()

    async def _event(self, ws: aiohttp.ClientWebSocketResponse, name: str, args: list) -> None:
        first = args[0] if args else None
        if name == "connectionRejected":
            # What each refusal means, as Overleaf's own editor takes it.
            reason = str((first or {}).get("message", "")) if isinstance(first, dict) else str(first)
            if reason in ("invalid session", "not authorized"):
                raise SessionRefused(reason)
            if reason == "retry":        # the server it reached is shutting down
                raise _JoinAgain
            if reason == "rate-limit hit when joining project":
                raise _TooSoon
            raise RuntimeError(f"Overleaf refused the connection: {reason}")
        if name == "reconnectGracefully":
            raise _JoinAgain
        if name == "forceDisconnect":
            raise RuntimeError(f"Overleaf asked to reconnect ({name})")
        if name in _STRUCTURE:
            # The files brought together by hand follow the change in the tree, as Overleaf's
            # own editor does, so the session stays in the project. Live sync learns the
            # documents it keeps the same when a session opens, so it joins again.
            if self.sync is not None or not self._apply(name, args):
                raise _JoinAgain
            self._comment_news(FILES, [])
            self._notify()
            return
        if name == "joinProjectResponse" and isinstance(first, dict):
            self._joined = True
            project = first.get("project") or {}
            self.project_name = str(project.get("name") or "")
            self._me = str(first.get("publicId", ""))
            self._track_state = project.get("trackChangesState")
            self._permission = str(first.get("permissionsLevel") or "")
            self._user_id = ""
            self._cursor_doc, self._main_open = "", False
            self._docs = {}
            self._uploads, self._folders = {}, {}
            for root in project.get("rootFolder") or []:
                if isinstance(root, dict):
                    files, folders = _uploads(root)
                    self._uploads.update(files)
                    self._folders.update(folders)
            for root in project.get("rootFolder") or []:
                if isinstance(root, dict):
                    self._docs.update(_paths(root))
            people = [project.get("owner")] + list(project.get("members") or [])
            self._people = {str(person["_id"]): _name(person) for person in people
                            if isinstance(person, dict) and person.get("_id")}
            self._set("live")
            self._comment_news("joined", [])
            await ws.send_str(f"5:{_ASK_USERS}+::" + json.dumps(
                {"name": "clientTracking.getConnectedUsers", "args": []}))
            self._session_api = _Session(ws, self._me)
            if self.sync is not None:
                self.sync.session_opened(self._session_api, dict(self._docs))
            root = str(project.get("rootDoc_id") or "")
            self._main_doc = root if root in self._docs else next(iter(self._docs), "")
            if self._main_doc:
                # Read-only: the text that comes back is not used.
                await ws.send_str(f"5:{_OPEN_MAIN}+::" + json.dumps(
                    {"name": "joinDoc", "args": [self._main_doc, -1, {"encodeRanges": True, "supportsHistoryOT": True}]}))
        elif name in COMMENT_NEWS:
            self._comment_news(name, args)
        elif name == "toggle-track-changes":
            self._track_state = first
            self._notify()
        elif name == "accept-changes":
            self._comment_news(TRACKED, args)
        elif name == "clientTracking.clientUpdated" and isinstance(first, dict):
            if str(first.get("id")) != self._me:
                self._users[str(first.get("id"))] = {
                    "user_id": str(first.get("user_id", "")), "name": _name(first),
                    "doc_id": first.get("doc_id"), "row": first.get("row"), "column": first.get("column")}
                self._notify()
        elif name == "clientTracking.clientDisconnected":
            if self._users.pop(str(first), None) is not None:
                self._notify()
        elif name == "otUpdateError" and self.sync is not None:
            detail = args[1] if len(args) > 1 and isinstance(args[1], dict) else {}
            self.sync.failed(str(detail.get("doc_id", "")), str(first))
        elif name == "otUpdateApplied" and isinstance(first, dict) and not first.get("op"):
            # One's own edit, applied: a suggestion when sent as one.
            if self.sync is not None:
                self.sync.remote(first)
            if self.tracking():
                self._comment_news(TRACKED, [])
        elif name == "otUpdateApplied" and isinstance(first, dict) and first.get("op"):
            # A collaborator's edit; one's own comes back without its op.
            if self.sync is not None:
                self.sync.remote(first)
            if (first.get("meta") or {}).get("tc") or any(
                    isinstance(step, dict) and step.get("u") for step in first["op"]):
                self._comment_news(TRACKED, [])
            path = self._docs.get(str(first.get("doc")))
            # The files kept the same live take the edit in by themselves.
            doc = self.sync.docs.get(str(first.get("doc"))) if self.sync is not None else None
            if path is None or doc is not None and doc.status in ("joining", "synced", "sending"):
                return
            meta = first.get("meta") or {}
            by = self._people.get(str(meta.get("user_id")), "") or next(
                (user["name"] for user in self._users.values() if user["user_id"] == str(meta.get("user_id"))), "someone")
            change = self._changes.setdefault(path, {"file": path, "by": by, "at": 0.0, "count": 0})
            change.update(by=by, at=time.time(), count=change["count"] + 1)
            self._notify()

    def _apply(self, name: str, args: list) -> bool:
        """Change the project's tree as one of Overleaf's events says: a document, file or
        folder made, or one deleted. False when the event is one of the others, or names
        what the tree does not hold, or deletes the main document: a new join reads those."""
        folders = {key: path for path, key in self._folders.items()}
        if name in ("reciveNewDoc", "reciveNewFile", "reciveNewFolder"):
            parent = folders.get(str(args[0])) if args else None
            made = args[1] if len(args) > 1 and isinstance(args[1], dict) else {}
            if parent is None or not made.get("_id") or not made.get("name"):
                return False
            path = f"{parent}/{made['name']}" if parent else str(made["name"])
            if name == "reciveNewDoc":
                self._docs[str(made["_id"])] = path
            elif name == "reciveNewFile":
                self._uploads[path] = {"id": str(made["_id"]), "hash": str(made.get("hash", ""))}
            else:
                files, inner = _uploads(made, path + "/")
                self._uploads.update(files)
                self._folders.update(inner)
                self._docs.update(_paths(made, path + "/"))
            return True
        if name != "removeEntity" or not args:
            return False
        gone = str(args[0])
        if gone in self._docs:
            if gone == self._main_doc:
                return False
            del self._docs[gone]
            return True
        upload = next((path for path, ref in self._uploads.items() if ref["id"] == gone), None)
        if upload is not None:
            del self._uploads[upload]
            return True
        folder = folders.get(gone)
        if not folder:
            return False
        under = (lambda path: path == folder or path.startswith(folder + "/"))
        if under(self._docs.get(self._main_doc, "")):
            return False
        self._docs = {key: path for key, path in self._docs.items() if not under(path)}
        self._uploads = {path: ref for path, ref in self._uploads.items() if not under(path)}
        self._folders = {path: key for path, key in self._folders.items() if not under(path)}
        return True

    def brought_in(self, incoming: Collection[str], since: float) -> None:
        """Let go of the edits made on Overleaf before *since* to files the folder now holds
        as Overleaf does, read from then on: all but the *incoming* ones, which Overleaf
        changed and the folder lacks."""
        here = [path for path, change in self._changes.items() if change["at"] < since and path not in incoming]
        for path in here:
            del self._changes[path]
        if here:
            self._notify()

    def editor(self) -> tuple[_Session | None, dict[str, str], set[str]]:
        """The open session, the project's documents by path, and those the session keeps
        open. No session while the page is not in the project."""
        if self.status != "live" or self._session_api is None:
            return None, {}, set()
        return self._session_api, dict(self._docs), self._kept()

    def main_path(self) -> str | None:
        """The path of the project's main document on Overleaf, once the session knows it."""
        return self._docs.get(self._main_doc)

    def _kept(self) -> set[str]:
        """The documents the session keeps open: the main one, and the one the reviewer's cursor is in."""
        return {doc for doc in (self._main_doc, self._cursor_doc) if doc}

    def place(self, place: tuple[str, int, int] | None) -> None:
        """Where the cursor is in the page's editor, (path, row, column) in the file open there,
        shown to the others as the reviewer's cursor on Overleaf. None while no page tells one:
        the place last sent stays until hide() or the session's end."""
        self._place = place
        self._show()

    def stranded(self) -> bool:
        """Whether the place last sent is nobody's now: no page tells a place, or the one told
        is in a file that is not on Overleaf."""
        return self._shown is not None and (self._place is None or self._place[0] not in self._docs.values())

    async def hide(self) -> None:
        """Take the reviewer's cursor off Overleaf: a session that sent one joins the project
        anew, as only a session's end takes a cursor from the others' editors."""
        self._place = None
        if self._placing is not None:
            self._placing.cancel()
        if self._shown is not None:
            await self.stop()
            await self.start()

    def _show(self) -> None:
        if self._place is not None and self._main_open and (self._placing is None or self._placing.done()):
            self._placing = asyncio.create_task(self._send_place())

    async def _send_place(self) -> None:
        """Send the latest place until it is sent. Its file is opened first unless the session
        or the files following Overleaf live hold it open, and the file opened for the place
        before is let go."""
        api = self._session_api
        try:
            while api is not None and api is self._session_api and self._place not in (None, self._shown):
                place = self._place
                path, row, column = place
                doc = next((doc for doc, name in self._docs.items() if name == path), None)
                if doc is None:
                    return
                held = doc in self._kept() or self.sync is not None and doc in self.sync.docs
                if not held:
                    reply = await api.call("joinDoc", [doc, -1, {"encodeRanges": True, "supportsHistoryOT": True}])
                    if not reply or reply[0] is not None:
                        logger.info("Overleaf presence: could not open %s for the cursor: %s", path,
                                    reply[0] if reply else "no answer")
                        return
                    before, self._cursor_doc = self._cursor_doc, doc
                    if before:
                        await self._leave(api, before)
                    continue    # the place may have moved meanwhile
                self._shown = place
                await api.emit("clientTracking.updatePosition", [{"row": row, "column": column, "doc_id": doc}])
                if self._cursor_doc and self._cursor_doc != doc:
                    before, self._cursor_doc = self._cursor_doc, ""
                    await self._leave(api, before)
        except (ConnectionError, asyncio.TimeoutError):
            pass

    def tree(self) -> tuple[dict[str, dict[str, str]], dict[str, str]]:
        """The project's uploaded files by path, each with its id and the hash of its bytes, and
        its folders by path, as the session last joined it. A file added, replaced, renamed or
        deleted on Overleaf joins the project again, so this is current while the page is in it."""
        return dict(self._uploads), dict(self._folders)

    async def comment(self, path: str, words: str, line: int, thread: str,
                      opened: Callable[[], Awaitable[None]]) -> str | None:
        """Put a new thread on *words* in the file at *path* on Overleaf, the occurrence nearest
        *line*, as Overleaf's editor does: once the words are found there, *opened* starts the
        thread with its message, and an edit that changes no text puts it on them. With the
        files following Overleaf live, the sync sends that edit in turn with its own. Says why
        not, or None."""
        if self.sync is not None:
            return await self.sync.comment(path, words, line, thread, opened)
        api = self._session_api
        if api is None or self.status != "live":
            return "The page is not connected to Overleaf right now. Send again in a moment."
        doc = next((doc for doc, name in self._docs.items() if name == path), None)
        if doc is None:
            return f"Overleaf's project has no file {path}."
        reply = await api.call("joinDoc", [doc, -1, {"encodeRanges": True, "supportsHistoryOT": True}])
        try:
            if not reply or reply[0] is not None:
                return f"Overleaf did not open {path}: {reply[0] if reply else 'no answer'}."
            if len(reply) > 5 and reply[5] != "sharejs-text-ot":
                return f"Overleaf stores {path} in a format ({reply[5]}) that this page cannot add threads to."
            at = ot.nearest("\n".join(_decode(str(row)) for row in reply[1]), words, line)
            if at is None:
                return f"The lines this thread is on are not in {path} on Overleaf yet."
            await opened()
            answer = await api.call("applyOtUpdate", [doc, {"doc": doc, "op": [{"c": words, "p": at, "t": thread}],
                                                            "v": reply[2]}])
            if answer and answer[0] is not None:
                return f"Overleaf saved the thread's message but could not attach it to the text ({answer[0]}). Send again."
            return None
        finally:
            await self._leave(api, doc)

    async def reviewable(self, doc: str) -> str | None:
        """Why suggested edits in the document *doc* cannot be accepted or rejected from here,
        or None: Overleaf's newer kind of document takes them otherwise, on Overleaf."""
        if self.sync is not None and doc in self.sync.docs:
            followed = self.sync.docs[doc]
            return followed.message if followed.status == "unsupported" else None
        api = self._session_api
        if api is None or self.status != "live":
            return "The page is not connected to Overleaf right now. Try again in a moment."
        path = self._docs.get(doc)
        if path is None:
            return "Overleaf's project no longer has this file."
        reply = await api.call("joinDoc", [doc, -1, {"encodeRanges": True, "supportsHistoryOT": True}])
        try:
            if not reply or reply[0] is not None:
                return f"Overleaf did not open {path}: {reply[0] if reply else 'no answer'}."
            if len(reply) > 5 and reply[5] != "sharejs-text-ot":
                return f"Overleaf stores {path} in a format ({reply[5]}) that this page cannot edit. Do this on Overleaf."
            return None
        finally:
            await self._leave(api, doc)

    async def reject(self, doc: str, changes: list[str]) -> str | None:
        """Reject the suggested edits *changes* in the document *doc* on Overleaf, as Overleaf's
        editor does: one edit takes their words back, itself a suggestion while Overleaf tracks
        the reviewer's edits. With the files following Overleaf live, the sync makes that edit in
        turn with the file's own and the file here takes it at once. Otherwise the file takes it
        as it takes any edit made on Overleaf. Says why not, or None."""
        if self.sync is not None and doc in self.sync.docs:
            return await self.sync.reject(doc, changes)
        api = self._session_api
        if api is None or self.status != "live":
            return "The page is not connected to Overleaf right now. Try again in a moment."
        path = self._docs.get(doc)
        if path is None:
            return "Overleaf's project no longer has this file."
        tracked = self.tracking()
        if tracked is None:
            return "The page does not know yet whether Overleaf tracks your edits. Try again in a moment."
        reply = await api.call("joinDoc", [doc, -1, {"encodeRanges": True, "supportsHistoryOT": True}])
        try:
            if not reply or reply[0] is not None:
                return f"Overleaf did not open {path}: {reply[0] if reply else 'no answer'}."
            if len(reply) > 5 and reply[5] != "sharejs-text-ot":
                return f"Overleaf stores {path} in a format ({reply[5]}) that this page cannot edit. Do this on Overleaf."
            chosen = _suggestions((reply[4] if len(reply) > 4 else None) or {}, changes)
            if not chosen:
                return "Overleaf no longer has these suggested edits."
            try:
                op = ot.undo("\n".join(_decode(str(row)) for row in reply[1]), chosen)
            except ot.Mismatch:
                return f"Overleaf's {path} changed while it was read. Try again."
            update: dict[str, Any] = {"doc": doc, "op": op, "v": reply[2]}
            if tracked:
                update["meta"] = {"tc": change_seed()}
            answer = await api.call("applyOtUpdate", [doc, update])
            if answer and answer[0] is not None:
                return f"Overleaf rejected it ({answer[0]}), so nothing was changed there."
            return None
        finally:
            await self._leave(api, doc)

    async def _leave(self, api: _Session, doc: str) -> None:
        """Let a document go again, unless the presence keeps it open."""
        if doc not in self._kept():
            try:
                await api.call("leaveDoc", [doc], timeout=5)
            except (ConnectionError, asyncio.TimeoutError):
                pass

    def _connected_users(self, reply: list) -> None:
        users = reply[1] if len(reply) > 1 and isinstance(reply[1], list) else []
        mine = next((user for user in users if isinstance(user, dict) and str(user.get("client_id")) == self._me), None)
        if mine is not None:
            self.me = _name(mine)
            self._user_id = str(mine.get("user_id") or "")
        self._users = {
            str(user["client_id"]): {
                "user_id": str(user.get("user_id", "")), "name": _name(user),
                "doc_id": (user.get("cursorData") or {}).get("doc_id"),
                "row": (user.get("cursorData") or {}).get("row"),
                "column": (user.get("cursorData") or {}).get("column")}
            for user in users if isinstance(user, dict) and user.get("client_id") and str(user["client_id"]) != self._me
        }
        self._notify()
