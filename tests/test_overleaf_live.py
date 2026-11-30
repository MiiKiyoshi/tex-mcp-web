"""Who is in the Overleaf project, where their cursors are, and what they changed, read from
Overleaf's editor session, which is sent no edit: a question about who is there, and the
reviewer's cursor where the page's editor has it."""

import asyncio
import json
import re
from pathlib import Path

import pytest
from aiohttp import WSMsgType, web
from aiohttp.test_utils import TestClient, TestServer

from tex_mcp_web import overleaf, overleaf_git
from tex_mcp_web import overleaf_ot as ot
from tex_mcp_web.config import load_config
from tex_mcp_web.overleaf_live import LivePresence
from tex_mcp_web.overleaf_sync import blob_sha
from tex_mcp_web.server import TexMcpWebServer

PROJECT_ID = "0123456789abcdef01234567"
# An uploaded file of the project, which the folder here holds too.
FIGURE = b"\x89PNG a figure"
ME = {"_id": "u-me", "first_name": "Me", "last_name": "Myself", "email": "me@example.org"}
CO = {"_id": "u-co", "first_name": "Co", "last_name": "Author", "email": "co@example.org"}
PROJECT = {
    "_id": PROJECT_ID, "name": "Paper", "owner": ME, "rootDoc_id": "d-main", "members": [dict(CO, privileges="readAndWrite")],
    "rootFolder": [{"_id": "f0", "name": "rootFolder", "docs": [{"_id": "d-main", "name": "main.tex"}],
                    "fileRefs": [{"_id": "x1", "name": "a.png", "hash": blob_sha(FIGURE)}],
                    "folders": [{"_id": "f1", "name": "tex", "docs": [{"_id": "d-body", "name": "body.tex"}],
                                 "fileRefs": [], "folders": []}]}],
}


MAIN = "\\documentclass{article}\n\\begin{document}\nHi there.\n\\end{document}\n"
BODY = "Body text.\n"


def event(name, *args):
    return "5:::" + json.dumps({"name": name, "args": list(args)})


class FakeRealtime:
    """Overleaf's real-time service, as far as socket.io 0.9 and the editor's events go."""

    def __init__(self) -> None:
        self.cookie = "s%3Agood"
        self.sent: list[str] = []          # every frame the client sent
        self.handshakes: list[dict] = []
        self.sockets: list[web.WebSocketResponse] = []
        self.connected = asyncio.Event()
        self.reject_with: str | None = None
        self.handshake_status = 200
        self.threads: dict = {}
        self.ranges: list = []             # what /ranges gives, the words each thread is on
        self.ranges_read = 0
        self.pages_read = 0                # the editor's page, which gives the token to write with
        self.ranges_after_first_read: list = []
        self.hold_next_reading: asyncio.Event | None = None
        self.reading_held = asyncio.Event()
        app = web.Application()
        app.router.add_get("/socket.io/1/", self._handshake)
        app.router.add_get("/socket.io/1/websocket/{sid}", self._websocket)
        app.router.add_get(f"/project/{PROJECT_ID}/threads", self._threads)
        app.router.add_get(f"/project/{PROJECT_ID}/ranges", self._ranges)
        app.router.add_get(f"/project/{PROJECT_ID}/entities", self._entities)
        app.router.add_get(f"/Project/{PROJECT_ID}/doc/d-main/download", self._download)
        app.router.add_get(f"/project/{PROJECT_ID}", self._editor_page)
        app.router.add_post(f"/project/{PROJECT_ID}/thread/{{thread}}/messages", self._post_message)
        app.router.add_post(f"/project/{PROJECT_ID}/doc/{{doc}}/thread/{{thread}}/{{what:resolve|reopen}}", self._close)
        app.router.add_post(f"/project/{PROJECT_ID}/thread/{{thread}}/messages/{{message}}/edit", self._edit_message)
        app.router.add_delete(f"/project/{PROJECT_ID}/thread/{{thread}}/own-messages/{{message}}", self._delete_message)
        app.router.add_delete(f"/project/{PROJECT_ID}/doc/{{doc}}/thread/{{thread}}", self._delete_thread)
        app.router.add_post(f"/project/{PROJECT_ID}/doc/{{doc}}/changes/accept", self._accept)
        app.router.add_get(f"/project/{PROJECT_ID}/changes/users", self._change_users)
        self.written: list = []            # every write Overleaf took
        self.refuse_writes = False
        # The documents' text and version, which an editor opens and edits by its own calls.
        self.texts = {"d-main": MAIN, "d-body": BODY}
        self.versions = {"d-main": 1, "d-body": 1}
        self.applied: list = []            # (doc, op) of every edit taken
        self.updates: list = []            # every edit as sent, with what it carries besides
        # Suggested edits by document, made with track changes on, and whom Overleaf tracks.
        self.changes: dict[str, list] = {}
        self.track_state: dict | None = None
        self.app = app

    async def _editor_page(self, request: web.Request) -> web.Response:
        self._refuse(request)
        self.pages_read += 1
        return web.Response(text='<html><head><meta name="ol-csrfToken" content="token-1"></head></html>',
                            content_type="text/html")

    def _check_write(self, request: web.Request) -> None:
        self._refuse(request)
        if request.headers.get("X-Csrf-Token") != "token-1":
            raise web.HTTPForbidden(text="invalid csrf token")
        if self.refuse_writes:
            raise web.HTTPInternalServerError()

    async def _post_message(self, request: web.Request) -> web.Response:
        self._check_write(request)
        body = await request.json()
        self.written.append(("reply", request.match_info["thread"], body["content"]))
        thread = self.threads[request.match_info["thread"]]
        thread["messages"].append({"id": f"m-{len(self.written)}", "user": {"first_name": "Me"}, "content": body["content"]})
        return web.Response(status=204)

    def _message(self, request: web.Request) -> dict:
        found = next((message for message in self.threads[request.match_info["thread"]]["messages"]
                      if message.get("id") == request.match_info["message"]), None)
        if found is None:
            raise web.HTTPNotFound()
        return found

    async def _edit_message(self, request: web.Request) -> web.Response:
        self._check_write(request)
        message, content = self._message(request), (await request.json())["content"]
        self.written.append(("edit", request.match_info["thread"], message["id"], content))
        message["content"] = content
        return web.Response(status=204)

    async def _delete_message(self, request: web.Request) -> web.Response:
        self._check_write(request)
        message = self._message(request)
        self.written.append(("delete", request.match_info["thread"], message["id"]))
        self.threads[request.match_info["thread"]]["messages"].remove(message)
        return web.Response(status=204)

    async def _delete_thread(self, request: web.Request) -> web.Response:
        self._check_write(request)
        thread = request.match_info["thread"]
        self.written.append(("delete-thread", thread, request.match_info["doc"]))
        del self.threads[thread]
        self.ranges = [comment for comment in self.ranges if comment["op"]["t"] != thread]
        return web.Response(status=204)

    async def _accept(self, request: web.Request) -> web.Response:
        self._check_write(request)
        doc, accepted = request.match_info["doc"], (await request.json())["change_ids"]
        self.written.append(("accept", doc, accepted))
        self.changes[doc] = [change for change in self.changes.get(doc, []) if change["id"] not in accepted]
        return web.Response(status=204)

    async def _change_users(self, request: web.Request) -> web.Response:
        self._refuse(request)
        return web.json_response([{"id": "u-co", "first_name": "Co", "last_name": "Author", "email": "co@example.org"}])

    async def _close(self, request: web.Request) -> web.Response:
        self._check_write(request)
        what, thread = request.match_info["what"], request.match_info["thread"]
        self.written.append((what, thread, request.match_info["doc"]))
        self.threads[thread]["resolved"] = what == "resolve"
        return web.Response(status=204)

    def _refuse(self, request: web.Request) -> None:
        if request.cookies.get("overleaf_session2") != self.cookie:
            raise web.HTTPFound("/login")

    async def _threads(self, request: web.Request) -> web.Response:
        self._refuse(request)
        return web.json_response(self.threads)

    async def _ranges(self, request: web.Request) -> web.Response:
        self._refuse(request)
        if self.hold_next_reading is not None:     # a reading caught halfway, once
            gate, self.hold_next_reading = self.hold_next_reading, None
            self.reading_held.set()
            await gate.wait()
        comments, self.ranges_read = list(self.ranges), self.ranges_read + 1
        self.ranges += self.ranges_after_first_read
        self.ranges_after_first_read = []
        return web.json_response([{"id": "d-main", "ranges": {"comments": comments, "changes": self.changes.get("d-main", [])}}])

    async def _entities(self, request: web.Request) -> web.Response:
        self._refuse(request)
        return web.json_response({"entities": [{"path": "/main.tex", "type": "doc"}]})

    async def _download(self, request: web.Request) -> web.Response:
        self._refuse(request)
        return web.Response(text=self.texts["d-main"], content_type="text/plain",
                            headers={"Content-Disposition": 'attachment; filename="main.tex"'})

    async def _handshake(self, request: web.Request) -> web.Response:
        self.handshakes.append({"cookie": request.headers.get("Cookie", ""), "origin": request.headers.get("Origin"),
                                "project": request.query.get("projectId")})
        if self.handshake_status != 200:
            return web.Response(status=self.handshake_status)
        response = web.Response(text="sid-1:60:60:websocket,xhr-polling")
        response.set_cookie("GCLB", "sticky")   # the load balancer's, wanted back on the socket
        return response

    async def _websocket(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        self.sockets.append(ws)
        await ws.send_str("1::")
        cookie = request.headers.get("Cookie", "")
        if self.reject_with or f"overleaf_session2={self.cookie}" not in cookie or "GCLB=sticky" not in cookie:
            await ws.send_str(event("connectionRejected", {"message": self.reject_with or "invalid session"}))
            await ws.close()
            return ws
        project = PROJECT if self.track_state is None else {**PROJECT, "trackChangesState": self.track_state}
        await ws.send_str(event("joinProjectResponse", {"publicId": "me-1", "project": project,
                                                        "permissionsLevel": "owner", "protocolVersion": 2}))
        self.connected.set()
        async for message in ws:
            if message.type != WSMsgType.TEXT:
                continue
            self.sent.append(message.data)
            if message.data.startswith("5:1+::"):
                users = [
                    {"client_id": "me-1", "user_id": "u-me", "first_name": "Me", "last_name": "Myself",
                     "email": "me@example.org", "cursorData": {"row": 0, "column": 0, "doc_id": "d-main"}},
                    {"client_id": "co-1", "user_id": "u-co", "first_name": "Co", "last_name": "Author",
                     "email": "co@example.org", "cursorData": {"row": 1, "column": 4, "doc_id": "d-body"}},
                ]
                await ws.send_str("6:::1+" + json.dumps([None, users]))
            elif message.data.startswith("5:2+::"):
                lines = ["\\documentclass{article}", "Hello."]
                await ws.send_str("6:::2+" + json.dumps([None, lines, 4, [], {}, "sharejs-text-ot", {}]))
            elif (call := re.match(r"^5:(\d+)\+::(.*)$", message.data, re.S)) is not None:
                payload = json.loads(call.group(2))
                await ws.send_str(f"6:::{call.group(1)}+" + json.dumps(self._answer(payload["name"], payload["args"])))
        return ws

    def _answer(self, name: str, args: list) -> list:
        doc = str(args[0]) if args else ""
        if name == "joinDoc":
            ranges = {"comments": self.ranges} if doc == "d-main" else {}
            if self.changes.get(doc):
                ranges["changes"] = self.changes[doc]
            return [None, self.texts[doc].split("\n"), self.versions[doc], [], ranges, "sharejs-text-ot", {}]
        if name == "applyOtUpdate":
            self.updates.append(args[1])
            op = args[1]["op"]
            # Overleaf drops a suggested edit that an undo takes back: an insertion of the
            # words a suggested deletion holds, or a deletion of those a suggested insertion
            # added, where it was.
            undone = {(part["p"], part.get("i", part.get("d"))) for part in op if part.get("u")}
            self.changes[doc] = [change for change in self.changes.get(doc, [])
                                 if (change["op"]["p"], change["op"].get("d", change["op"].get("i"))) not in undone]
            self.texts[doc] = ot.apply(self.texts[doc], ot.text_only(op))
            self.versions[doc] += 1
            self.applied.append((doc, op))
        return [None]

    async def push(self, frame: str) -> None:
        await self.sockets[-1].send_str(frame)


@pytest.fixture
async def realtime():
    fake = FakeRealtime()
    server = TestServer(fake.app)
    await server.start_server()
    try:
        yield fake, f"http://127.0.0.1:{server.port}/project/{PROJECT_ID}"
    finally:
        await server.close()


async def wait_for(check, timeout=5.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while not check():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("timed out")
        await asyncio.sleep(0.02)


async def test_the_project_shows_who_is_there_where_they_are_and_what_they_changed(realtime) -> None:
    fake, link = realtime
    changes = []
    live = LivePresence(link, lambda: ("overleaf_session2", fake.cookie), lambda: changes.append(1))
    live.place(("main.tex", 2, 5))     # the page's editor, before the session is up
    await live.start()
    try:
        await wait_for(lambda: live.snapshot()["users"])
        await wait_for(lambda: live.snapshot()["doc_type"])
        snapshot = live.snapshot()
        assert snapshot["status"] == "live" and snapshot["doc_type"] == "sharejs-text-ot"
        assert live.project_name == "Paper"
        assert fake.handshakes[0] == {"cookie": "overleaf_session2=s%3Agood", "origin": f"{link.split('/project')[0]}",
                                      "project": PROJECT_ID}
        # Others only, by name and file; no e-mail addresses. The reviewer is known by name.
        assert snapshot["users"] == [{"id": "co-1", "user_id": "u-co", "name": "Co Author",
                                      "file": "tex/body.tex", "row": 1, "column": 4}]
        assert snapshot["me"] == "Me Myself"

        await fake.push(event("clientTracking.clientUpdated", {"id": "co-1", "user_id": "u-co", "name": "Co Author",
                                                               "email": "co@example.org", "doc_id": "d-main",
                                                               "row": 3, "column": 0}))
        await fake.push(event("clientTracking.clientUpdated", {"id": "me-1", "user_id": "u-me", "name": "Me Myself",
                                                               "doc_id": "d-main", "row": 9, "column": 9}))
        await wait_for(lambda: live.snapshot()["users"][0]["file"] == "main.tex")
        assert live.snapshot()["users"][0]["row"] == 3 and len(live.snapshot()["users"]) == 1

        await fake.push(event("otUpdateApplied", {"doc": "d-body", "op": [{"p": 3, "i": "x"}], "v": 7,
                                                  "meta": {"source": "co-1", "user_id": "u-co", "ts": 1}}))
        await fake.push(event("otUpdateApplied", {"doc": "d-body", "op": [{"p": 4, "i": "y"}], "v": 8,
                                                  "meta": {"source": "co-1", "user_id": "u-co", "ts": 2}}))
        await fake.push(event("otUpdateApplied", {"doc": "d-main", "v": 9}))  # an echo of one's own: no op
        await wait_for(lambda: live.snapshot()["changes"])
        await wait_for(lambda: live.snapshot()["changes"][0]["count"] == 2)
        change = live.snapshot()["changes"][0]
        assert (change["file"], change["by"], change["count"]) == ("tex/body.tex", "Co Author", 2)

        await fake.push("2::")
        await wait_for(lambda: "2::" in fake.sent)
        await fake.push(event("clientTracking.clientDisconnected", "co-1"))
        await wait_for(lambda: not live.snapshot()["users"])
        assert changes
    finally:
        await live.stop()
    # No edit: a question about who is there, the main file opened, the reviewer's cursor in it
    # once it is open, and heartbeats.
    events = [json.loads(re.match(r"^5:\d*\+?:[^:]*:(.*)$", frame, re.S).group(1))
              for frame in fake.sent if frame != "2::"]
    assert [e["name"] for e in events] == ["clientTracking.getConnectedUsers", "joinDoc",
                                           "clientTracking.updatePosition"]
    assert events[1]["args"][0] == "d-main" and events[1]["args"][2]["supportsHistoryOT"] is True
    assert events[2]["args"] == [{"row": 2, "column": 5, "doc_id": "d-main"}]
    assert live.snapshot()["status"] == "off"


async def test_news_of_comments_is_passed_on_with_the_session_opening_first(realtime) -> None:
    fake, link = realtime
    news = []
    live = LivePresence(link, lambda: ("overleaf_session2", fake.cookie), lambda: None,
                        comments=lambda name, args: news.append((name, args)))
    await live.start()
    try:
        await wait_for(lambda: news)
        assert news == [("joined", [])]     # what was said while no page was open
        for name in ("new-comment", "new-comment-threads", "delete-message", "resolve-thread", "reopen-thread",
                     "delete-thread"):
            await fake.push(event(name, "t1"))
        await fake.push(event("edit-message", "t1", "m1", "reworded"))  # not mirrored here
        await wait_for(lambda: len(news) == 7)
        assert [item[0] for item in news[1:]] == ["new-comment", "new-comment-threads", "delete-message",
                                                  "resolve-thread", "reopen-thread", "delete-thread"]
        assert news[-1][1] == ["t1"]
    finally:
        await live.stop()


async def test_a_session_overleaf_turns_away_stops_and_says_so(realtime) -> None:
    fake, link = realtime
    live = LivePresence(link, lambda: ("overleaf_session2", "s%3Aexpired"), lambda: None)
    await live.start()
    try:
        await wait_for(lambda: live.snapshot()["status"] == "signed_out")
        await asyncio.sleep(0.3)
        assert len(fake.handshakes) == 1   # not tried again with the same cookie
    finally:
        await live.stop()


async def test_a_dropped_connection_comes_back(realtime) -> None:
    fake, link = realtime
    live = LivePresence(link, lambda: ("overleaf_session2", fake.cookie), lambda: None)
    await live.start()
    try:
        await wait_for(lambda: live.snapshot()["status"] == "live")
        live.place(("tex/body.tex", 0, 2))
        await wait_for(lambda: positions(fake))
        before = len(fake.sent)
        await fake.sockets[-1].close()
        await wait_for(lambda: len(fake.handshakes) == 2)
        await wait_for(lambda: live.snapshot()["status"] == "live")
        # The cursor that had not moved is where it was, its file opened again.
        await wait_for(lambda: positions(fake, before) == [{"row": 0, "column": 2, "doc_id": "d-body"}])
        assert ("joinDoc", ["d-body", -1, {"encodeRanges": True, "supportsHistoryOT": True}]) in told(fake, before)
    finally:
        await live.stop()


async def test_each_refusal_overleaf_sends_is_taken_as_overleafs_editor_takes_it(realtime, monkeypatch) -> None:
    """A server shutting down asks the session to join again at once, with no trouble shown.
    Joins refused for coming too often wait as long as Overleaf's editor waits, and say why.
    An account that may not open the project is signed out. A handshake refused with 403 is
    no word on the cookie, which Overleaf takes there whatever it is: it is tried again."""
    monkeypatch.setattr(LivePresence, "RETRY_DELAYS", (0.05, 30))
    monkeypatch.setattr(LivePresence, "TOO_SOON_WAIT", 0.3)
    fake, link = realtime
    told: list[tuple[str, str]] = []
    live = LivePresence(link, lambda: ("overleaf_session2", fake.cookie), lambda: told.append((live.status, live.message)))
    try:
        fake.reject_with = "retry"
        await live.start()
        await wait_for(lambda: len(fake.handshakes) >= 3)
        fake.reject_with = None
        await wait_for(lambda: live.status == "live")
        assert {status for status, _ in told} == {"connecting", "live"} and not any(message for _, message in told)

        told.clear()
        fake.reject_with = "rate-limit hit when joining project"
        await fake.sockets[-1].close()
        await wait_for(lambda: live.status == "reconnecting" and "joins a minute" in live.message)
        fake.reject_with = None
        await wait_for(lambda: live.status == "live", timeout=2)

        fake.handshake_status = 403
        await fake.sockets[-1].close()
        await wait_for(lambda: live.status == "reconnecting" and "HTTP 403" in live.message)
        await live.stop()
        fake.handshake_status = 200
        fake.reject_with = "not authorized"
        await live.start()
        await wait_for(lambda: live.status == "signed_out")
    finally:
        await live.stop()


async def test_the_wait_before_joining_again_starts_over_once_a_join_gets_in(realtime, monkeypatch) -> None:
    """The waits grow only while joins keep failing. A connection lost now and then, each time
    after the session got in, is tried again after the first wait, not a longer one each time."""
    monkeypatch.setattr(LivePresence, "RETRY_DELAYS", (0.05, 30))
    fake, link = realtime
    live = LivePresence(link, lambda: ("overleaf_session2", fake.cookie), lambda: None)
    await live.start()
    try:
        for joins in (1, 2, 3):
            await wait_for(lambda: live.status == "live" and len(fake.handshakes) == joins)
            await fake.sockets[-1].send_str("7:::1+0")      # a socket.io error: the connection is lost
        await wait_for(lambda: live.status == "live" and len(fake.handshakes) == 4)
    finally:
        await live.stop()


def told(fake, start=0):
    """What the session sent the fake from frame *start* on, heartbeats left out: (name, args)."""
    events = [json.loads(re.match(r"^5:\d*\+?:[^:]*:(.*)$", frame, re.S).group(1))
              for frame in fake.sent[start:] if frame != "2::"]
    return [(e["name"], e["args"]) for e in events]


def positions(fake, start=0):
    """The places sent as the reviewer's cursor from frame *start* on."""
    return [args[0] for name, args in told(fake, start) if name == "clientTracking.updatePosition"]


async def test_the_reviewers_cursor_goes_where_the_page_has_it_in_the_file_it_is_in(realtime) -> None:
    fake, link = realtime
    live = LivePresence(link, lambda: ("overleaf_session2", fake.cookie), lambda: None)
    await live.start()
    try:
        await wait_for(lambda: live.snapshot()["doc_type"])
        # A file besides the main one is opened first, once, and kept open while the cursor is in it.
        live.place(("tex/body.tex", 0, 3))
        await wait_for(lambda: positions(fake))
        live.place(("tex/body.tex", 0, 4))
        await wait_for(lambda: len(positions(fake)) == 2)
        assert positions(fake) == [{"row": 0, "column": 3, "doc_id": "d-body"}, {"row": 0, "column": 4, "doc_id": "d-body"}]
        names = [name if name != "joinDoc" else (name, args[0]) for name, args in told(fake)]
        assert names.count(("joinDoc", "d-body")) == 1
        assert names.index(("joinDoc", "d-body")) < names.index("clientTracking.updatePosition")
        # A read of that file leaves it open for the cursor.
        assert await live.reviewable("d-body") is None
        assert ("leaveDoc", ["d-body"]) not in told(fake)
        # A file that is not on Overleaf shows nothing.
        before = len(fake.sent)
        live.place(("notes/draft.txt", 1, 1))
        await asyncio.sleep(0.2)
        assert told(fake, before) == []
        # In the main file, which the session keeps open, nothing is joined, and the other file is let go.
        live.place(("main.tex", 1, 0))
        await wait_for(lambda: ("leaveDoc", ["d-body"]) in told(fake, before))
        assert [name for name, _ in told(fake, before)] == ["clientTracking.updatePosition", "leaveDoc"]
        assert positions(fake, before) == [{"row": 1, "column": 0, "doc_id": "d-main"}]
    finally:
        await live.stop()


async def test_the_cursor_hidden_goes_with_the_session_which_joins_again_without_it(realtime) -> None:
    fake, link = realtime
    live = LivePresence(link, lambda: ("overleaf_session2", fake.cookie), lambda: None)
    await live.start()
    try:
        await wait_for(lambda: live.snapshot()["doc_type"])
        # Hidden before any place was sent: the session stays.
        await live.hide()
        assert len(fake.handshakes) == 1 and positions(fake) == []
        live.place(("tex/body.tex", 0, 3))
        await wait_for(lambda: positions(fake))
        # Hidden once sent: the session that sent it ends, and the one that joins sends none.
        before = len(fake.sent)
        await live.hide()
        await wait_for(lambda: len(fake.handshakes) == 2 and ("joinDoc", [
            "d-main", -1, {"encodeRanges": True, "supportsHistoryOT": True}]) in told(fake, before))
        assert fake.sockets[0].closed
        await asyncio.sleep(0.2)
        assert positions(fake, before) == []
        # Shown again, the place goes to the new session.
        live.place(("main.tex", 2, 0))
        await wait_for(lambda: positions(fake, before) == [{"row": 2, "column": 0, "doc_id": "d-main"}])
    finally:
        await live.stop()


# ----- The review page -----

@pytest.fixture
async def review(tmp_path: Path, monkeypatch, realtime):
    fake, link = realtime
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config-home"))
    monkeypatch.delenv(overleaf.COOKIE_ENV, raising=False)
    (tmp_path / "main.tex").write_text(MAIN, encoding="utf-8", newline="")
    (tmp_path / "tex").mkdir()
    (tmp_path / "tex" / "body.tex").write_text(BODY, encoding="utf-8", newline="")
    (tmp_path / "a.png").write_bytes(FIGURE)
    (tmp_path / ".tex-mcp-web.yaml").write_text(f"main: main.tex\noverleaf: {link}\n", encoding="utf-8", newline="")
    server = TexMcpWebServer(load_config(tmp_path / ".tex-mcp-web.yaml"))
    server.OVERLEAF_LIVE_GRACE = 0
    server.OVERLEAF_COMMENT_SETTLE = 0.01
    client = TestClient(TestServer(server.app))
    await client.start_server()
    try:
        yield client, server, fake
    finally:
        await client.close()


async def test_an_open_page_is_live_on_overleaf_and_a_closed_one_is_not(review) -> None:
    client, server, fake = review
    # No cookie yet: an open page does not connect.
    page = await client.ws_connect("/ws")
    await page.receive_json(timeout=5)
    assert (await (await client.get("/overleaf/live")).json())["status"] == "off"
    await page.close()

    await client.post("/overleaf/cookie", json={"cookie": fake.cookie})
    page = await client.ws_connect("/ws")
    seen = []
    while not any(m.get("type") == "overleaf_live" and m["users"] for m in seen):
        seen.append(await page.receive_json(timeout=5))
    live = [m for m in seen if m.get("type") == "overleaf_live"][-1]
    assert live["users"][0]["name"] == "Co Author" and live["status"] == "live"
    assert (await (await client.get("/overleaf/live")).json())["users"][0]["file"] == "tex/body.tex"

    await page.close()
    await wait_for(lambda: server.overleaf_live is None)
    assert (await (await client.get("/overleaf/live")).json())["status"] == "off"


async def test_the_page_whose_cursor_moved_last_puts_the_reviewers_cursor_on_overleaf(review) -> None:
    client, server, fake = review
    first = await opened(client, fake)
    await wait_for(lambda: server.overleaf_live is not None and server.overleaf_live.snapshot()["doc_type"])
    await first.send_json({"type": "cursor", "path": "tex/body.tex", "row": 1, "column": 2})
    await wait_for(lambda: positions(fake) == [{"row": 1, "column": 2, "doc_id": "d-body"}])
    second = await client.ws_connect("/ws")
    await second.send_json({"type": "cursor", "path": "main.tex", "row": 0, "column": 1})
    await wait_for(lambda: len(positions(fake)) == 2)
    assert positions(fake)[-1] == {"row": 0, "column": 1, "doc_id": "d-main"}
    # The page that did not tell last goes, and the place stays the other page's.
    await first.close()
    await asyncio.sleep(0.1)
    assert server._cursor == ("main.tex", 0, 1)
    # Hidden takes the cursor off Overleaf: the session joins again and sends no place.
    before = len(fake.sent)
    await second.send_json({"type": "cursor", "hidden": True})
    await wait_for(lambda: len(fake.handshakes) == 2 and any(name == "joinDoc" for name, _ in told(fake, before)))
    await asyncio.sleep(0.1)
    assert positions(fake, before) == [] and server._cursor is None
    # Shown again, the page's place goes to the new session.
    await second.send_json({"type": "cursor", "path": "main.tex", "row": 3, "column": 0})
    await wait_for(lambda: positions(fake, before) == [{"row": 3, "column": 0, "doc_id": "d-main"}])
    # The page that told last goes while another stays: its place is nobody's, and after a short
    # wait the session joins anew without it.
    server.OVERLEAF_CURSOR_GONE = 0.3
    third = await client.ws_connect("/ws")
    before = len(fake.sent)
    await second.close()
    await wait_for(lambda: server._cursor is None)
    assert len(fake.handshakes) == 2 and server.overleaf_live._place is None
    await wait_for(lambda: len(fake.handshakes) == 3 and any(name == "joinDoc" for name, _ in told(fake, before)))
    await asyncio.sleep(0.1)
    assert positions(fake, before) == []
    await third.close()


async def test_a_place_nobody_is_at_leaves_overleaf_after_a_short_wait(review) -> None:
    """The reviewer's cursor leaves Overleaf, the session joining anew, once its place is
    nobody's: the editor is in a file that is not on Overleaf, or the page that told it went.
    A page back at a place on Overleaf within the wait, as a reload is, keeps the session, and
    moving about a file that is not on Overleaf does not put the leaving off."""
    client, server, fake = review
    server.OVERLEAF_CURSOR_GONE = 1.0
    first = await opened(client, fake)
    await wait_for(lambda: server.overleaf_live is not None and server.overleaf_live.snapshot()["doc_type"])
    stays = await client.ws_connect("/ws")
    await first.send_json({"type": "cursor", "path": "main.tex", "row": 1, "column": 0})
    await wait_for(lambda: positions(fake) == [{"row": 1, "column": 0, "doc_id": "d-main"}])
    # A reload: the page goes, and the page that comes back tells a place on Overleaf in time.
    await first.close()
    await wait_for(lambda: server._cursor is None)
    again = await client.ws_connect("/ws")
    await again.send_json({"type": "cursor", "path": "main.tex", "row": 2, "column": 0})
    await wait_for(lambda: len(positions(fake)) == 2)
    await asyncio.sleep(1.5)
    assert len(fake.handshakes) == 1
    # A file that is not on Overleaf: the cursor moving in it does not put the leaving off.
    before = len(fake.sent)
    for column in range(6):
        await again.send_json({"type": "cursor", "path": "notes/draft.txt", "row": 0, "column": column})
        await asyncio.sleep(0.3)
    await wait_for(lambda: len(fake.handshakes) == 2, timeout=0.5)
    await wait_for(lambda: any(name == "joinDoc" for name, _ in told(fake, before)))
    await asyncio.sleep(0.1)
    assert positions(fake, before) == []
    # Back in a file on Overleaf, the place goes to the new session.
    await again.send_json({"type": "cursor", "path": "tex/body.tex", "row": 0, "column": 1})
    await wait_for(lambda: positions(fake, before) == [{"row": 0, "column": 1, "doc_id": "d-body"}])
    await again.close()
    await stays.close()


# ----- Comments coming in by themselves -----

def said(name, content):
    return {"user": {"first_name": name}, "content": content}


def on_the_words(thread, words="there"):
    return {"id": f"c-{thread}", "op": {"c": words, "p": MAIN.index(words), "t": thread}}


async def opened(client, fake):
    """A page open, with the cookie kept, so the session is up."""
    await client.post("/overleaf/cookie", json={"cookie": fake.cookie})
    page = await client.ws_connect("/ws")
    await page.receive_json(timeout=5)
    await wait_for(lambda: fake.sockets and fake.connected.is_set())
    return page


def texts(comment):
    """Who wrote each entry, as Overleaf names them, and what they said."""
    return [(entry.name, entry.text) for entry in comment.thread]


async def downloaded(client, server, count):
    """The reviewer presses Sync comments, and *count* comments are here."""
    assert (await client.post("/overleaf/comments")).status == 200
    await wait_for(lambda: len(server.comments.list()) == count)


async def test_what_was_said_while_no_page_was_open_waits_on_opening_to_be_synced(review) -> None:
    client, server, fake = review
    fake.threads["t1"] = {"messages": [said("Ann", "Earlier.")]}
    fake.ranges.append(on_the_words("t1"))
    page = await opened(client, fake)
    await wait_for(lambda: server._overleaf_waiting == 1)
    assert not server.comments.list()
    assert (await (await client.get("/overleaf")).json())["waiting"] == 1
    await downloaded(client, server, 1)
    assert texts(server.comments.list()[0]) == [("Ann", "Earlier.")]
    assert (await (await client.get("/overleaf")).json())["waiting"] == 0
    await page.close()


async def test_a_new_thread_waits_and_its_replies_come_in_by_themselves_and_close_and_open_with_overleaf(
        review) -> None:
    client, server, fake = review
    page = await opened(client, fake)
    await wait_for(lambda: fake.ranges_read)

    fake.threads["t1"] = {"messages": [said("Ann", "Which words?")]}
    fake.ranges.append(on_the_words("t1"))
    await fake.push(event("new-comment", "t1", {}))
    told = []
    while {"type": "overleaf_waiting", "count": 1} not in told:
        told.append(await page.receive_json(timeout=5))
    assert not server.comments.list()
    await downloaded(client, server, 1)
    comment = server.comments.list()[0]
    assert texts(comment) == [("Ann", "Which words?")]
    assert comment.anchor.to_dict()["file"] == "main.tex" and comment.anchor.to_dict()["line_start"] == 3
    seen = []
    while not any(m.get("type") == "comment_added" for m in seen):
        seen.append(await page.receive_json(timeout=5))

    fake.threads["t1"]["messages"].append(said("Bo", "These."))
    await fake.push(event("new-comment", "t1", {}))
    await wait_for(lambda: len(server.comments.get(comment.id).thread) == 2)
    assert texts(server.comments.get(comment.id))[1] == ("Bo", "These.")

    # A reply taken back goes here too, and the next one still comes in.
    fake.threads["t1"]["messages"].pop()
    await fake.push(event("delete-message", "t1", "m2"))
    await wait_for(lambda: len(server.comments.get(comment.id).thread) == 1)
    fake.threads["t1"]["messages"].append(said("Bo", "Those."))
    await fake.push(event("new-comment", "t1", {}))
    await wait_for(lambda: len(server.comments.get(comment.id).thread) == 2)
    assert texts(server.comments.get(comment.id))[1] == ("Bo", "Those.")

    fake.threads["t1"]["resolved"] = True
    await fake.push(event("resolve-thread", "t1", {}))
    await wait_for(lambda: server.comments.get(comment.id).status == "resolved")
    fake.threads["t1"]["resolved"] = False
    await fake.push(event("reopen-thread", "t1"))
    await wait_for(lambda: server.comments.get(comment.id).status == "open")
    await page.close()


async def test_a_thread_from_overleaf_is_as_overleaf_has_it_whatever_was_done_here(review) -> None:
    client, server, fake = review
    fake.threads = {"t1": {"messages": [said("Ann", "One.")]}, "t2": {"messages": [said("Ann", "Two.")]}}
    fake.ranges += [on_the_words("t1"), on_the_words("t2", "Hi")]
    page = await opened(client, fake)
    await wait_for(lambda: server._overleaf_waiting == 2)
    await downloaded(client, server, 2)
    one, two = sorted(server.comments.list(), key=lambda comment: texts(comment)[0])

    # The page does not archive or delete it: Overleaf has no archive and deletes it there.
    assert (await client.post(f"/comments/{one.id}/archive", json={})).status == 409
    assert (await client.delete(f"/comments/{one.id}")).status == 409
    # Closed or deleted here all the same, by another hand: the next reading puts it back.
    server.comments.resolve(one.id, summary="", author="human")
    server.comments.delete(two.id)
    read = fake.ranges_read
    await fake.push(event("new-comment", "t9", {}))
    await wait_for(lambda: fake.ranges_read >= read + 2)
    assert server.comments.get(one.id).status == "open"
    await downloaded(client, server, 2)
    await page.close()


async def test_a_thread_deleted_on_overleaf_is_deleted_here(review) -> None:
    client, server, fake = review
    fake.threads["t1"] = {"messages": [said("Ann", "Mistake.")]}
    fake.ranges.append(on_the_words("t1"))
    page = await opened(client, fake)
    await downloaded(client, server, 1)
    comment = server.comments.list()[0]

    fake.threads.clear()
    fake.ranges.clear()
    await fake.push(event("delete-thread", "t1"))
    await wait_for(lambda: server.comments.get(comment.id) is None)
    assert "t1" not in overleaf.ledger(server.watch_dir)
    await page.close()


async def test_a_comment_announced_before_its_words_are_stored_is_still_counted(review) -> None:
    client, server, fake = review
    page = await opened(client, fake)
    await wait_for(lambda: fake.ranges_read)
    fake.threads["t1"] = {"messages": [said("Ann", "Late words.")]}
    fake.ranges_after_first_read = [on_the_words("t1")]
    await fake.push(event("new-comment", "t1", {}))
    await wait_for(lambda: server._overleaf_waiting == 1)
    await page.close()


async def test_comments_that_cannot_be_read_say_so_on_the_page_and_recover(review) -> None:
    client, server, fake = review
    page = await opened(client, fake)
    await wait_for(lambda: fake.ranges_read)
    good, fake.cookie = fake.cookie, "s%3Arotated"
    await fake.push(event("new-comment", "t1", {}))
    await wait_for(lambda: server.overleaf_live.snapshot()["comments_trouble"])
    assert "cookie" in server.overleaf_live.snapshot()["comments_trouble"]
    fake.cookie = good
    await fake.push(event("new-comment", "t1", {}))
    await wait_for(lambda: not server.overleaf_live.snapshot()["comments_trouble"])
    await page.close()


async def test_two_readings_at_once_do_not_bring_a_comment_in_twice(review, monkeypatch) -> None:
    client, server, fake = review
    broadcast = server.broadcast

    async def slowly(message):     # a page on a slow link: readings overlap while it is told
        await asyncio.sleep(0.02)
        await broadcast(message)

    monkeypatch.setattr(server, "broadcast", slowly)
    fake.threads = {f"t{n}": {"messages": [said("Ann", f"Note {n}.")]} for n in range(6)}
    fake.ranges += [on_the_words(f"t{n}") for n in range(6)]
    await client.post("/overleaf/cookie", json={"cookie": fake.cookie})
    page = await client.ws_connect("/ws")
    await asyncio.gather(client.post("/overleaf/comments"), client.post("/overleaf/comments"), client.post("/overleaf/comments"))
    await wait_for(lambda: len(server.comments.list()) >= 6)
    await asyncio.sleep(0.2)
    assert len(server.comments.list()) == 6
    await page.close()


async def test_closing_the_session_while_comments_come_in_does_not_bring_them_in_twice(review, monkeypatch) -> None:
    client, server, fake = review
    fake.threads = {f"t{n}": {"messages": [said("Ann", f"Note {n}.")]} for n in range(3)}
    fake.ranges += [on_the_words(f"t{n}") for n in range(3)]
    await client.post("/overleaf/cookie", json={"cookie": fake.cookie})
    broadcast = server.broadcast

    async def cut_short(message):
        if message.get("type") == "comment_added":
            raise asyncio.CancelledError
        await broadcast(message)

    monkeypatch.setattr(server, "broadcast", cut_short)
    with pytest.raises(asyncio.CancelledError):
        await server._bring_in_overleaf(await overleaf.fetch_export(server.config.overleaf, overleaf.read_cookie()), new=True)
    monkeypatch.setattr(server, "broadcast", broadcast)
    await client.post("/overleaf/comments")
    assert len(server.comments.list()) == 3


# ----- What the reviewer sends to Overleaf -----

async def on_overleaf(client, server, fake):
    """A thread brought in from Overleaf."""
    fake.threads["t1"] = {"messages": [{"id": "m-0", **said("Ann", "Which words?")}]}
    fake.ranges.append(on_the_words("t1"))
    page = await opened(client, fake)
    await downloaded(client, server, 1)
    return page, server.comments.list()[0]


async def test_only_what_is_asked_to_goes_to_overleaf(review) -> None:
    """A reply on the page may be an instruction to the agent, so it stays here by default."""
    client, server, fake = review
    page, comment = await on_overleaf(client, server, fake)
    assert (await (await client.get("/overleaf")).json())["imported"] == [comment.id]
    await client.post(f"/comments/{comment.id}/reply", json={"text": "Claude, fix this."})
    server.comments.reply(comment.id, "Done.", "agent")
    assert fake.written == []
    await page.close()


async def test_resolve_and_reopen_go_to_overleaf_first(review) -> None:
    """The reviewer resolves a thread from Overleaf there, for everyone in the project, on the
    file it is on, and then here. What Overleaf refuses stays open on both."""
    client, server, fake = review
    page, comment = await on_overleaf(client, server, fake)
    assert (await client.post(f"/comments/{comment.id}/resolve", json={"summary": "ignored"})).status == 200
    assert fake.written == [("resolve", "t1", "d-main")]
    resolved = server.comments.get(comment.id)
    assert resolved.status == "resolved" and texts(resolved) == [("Ann", "Which words?")]
    assert (await client.post(f"/comments/{comment.id}/reopen", json={})).status == 200
    assert fake.written[-1] == ("reopen", "t1", "d-main") and server.comments.get(comment.id).status == "open"
    fake.refuse_writes = True
    refused = await client.post(f"/comments/{comment.id}/resolve", json={"summary": ""})
    assert refused.status == 502 and "nothing was changed there" in (await refused.json())["error"]
    assert server.comments.get(comment.id).status == "open"
    # A reading afterwards finds Overleaf as the page left it, and changes nothing.
    fake.refuse_writes = False
    await client.post(f"/comments/{comment.id}/resolve", json={"summary": ""})
    await downloaded(client, server, 1)
    assert server.comments.get(comment.id).status == "resolved"
    await page.close()


async def test_picked_threads_go_to_overleaf_on_one_token(review) -> None:
    """Threads resolved together write with the token Overleaf gave once, and so do the writes
    after them. What Overleaf refuses stays open on both, and none is archived."""
    client, server, fake = review
    fake.threads = {"t1": {"messages": [said("Ann", "One.")]}, "t2": {"messages": [said("Ann", "Two.")]}}
    fake.ranges += [on_the_words("t1"), on_the_words("t2", "Hi")]
    page = await opened(client, fake)
    await downloaded(client, server, 2)
    ids = [comment.id for comment in server.comments.list()]
    fake.refuse_writes = True
    refused = await client.post("/comments/status", json={"ids": ids, "status": "resolved"})
    assert refused.status == 502 and [comment.status for comment in server.comments.list()] == ["open", "open"]
    fake.refuse_writes = False
    assert fake.pages_read == 1
    assert (await client.post("/comments/status", json={"ids": ids, "status": "resolved"})).status == 200
    assert sorted(fake.written) == [("resolve", "t1", "d-main"), ("resolve", "t2", "d-main")]
    assert fake.pages_read == 1
    assert [comment.status for comment in server.comments.list()] == ["resolved", "resolved"]
    assert (await client.post("/comments/status", json={"ids": ids, "status": "archived"})).status == 409
    await page.close()


async def test_a_reply_goes_to_overleaf_once_and_does_not_come_back_as_another(review) -> None:
    client, server, fake = review
    page, comment = await on_overleaf(client, server, fake)
    response = await client.post(f"/comments/{comment.id}/reply", json={"text": "  Mine.  ", "overleaf": True})
    assert response.status == 200
    assert fake.written == [("reply", "t1", "Mine.")]
    assert texts(server.comments.get(comment.id)) == [("Ann", "Which words?"), (None, "Mine.")]
    # Marked as sent; this folder does not follow Overleaf by git, so no commit is named.
    assert server.comments.get(comment.id).thread[-1].overleaf == ""

    read = fake.ranges_read
    await fake.push(event("new-comment", "t1", {}))      # Overleaf tells everyone, the sender too
    await wait_for(lambda: fake.ranges_read >= read + 2)
    # It comes back once, and only then is it known by the name Overleaf gives the sender.
    assert texts(server.comments.get(comment.id)) == [("Ann", "Which words?"), ("Me", "Mine.")]

    # What others say afterwards still comes in.
    fake.threads["t1"]["messages"].append({"id": "m-next", **said("Bo", "Good.")})
    await fake.push(event("new-comment", "t1", {}))
    await wait_for(lambda: len(server.comments.get(comment.id).thread) == 3)
    assert texts(server.comments.get(comment.id))[2] == ("Bo", "Good.")
    await page.close()


async def test_a_draft_the_agent_writes_while_a_reply_goes_stays_for_the_reviewer(review, tmp_path, monkeypatch) -> None:
    """The agent may draft again while the reviewer's reply is on its way to Overleaf. The
    reply is recorded with the draft it came from, and the newer draft stays on the thread."""
    from tex_mcp_web.comments import DraftRange, OverleafDraft, ResolvedSource, capture_source_selector

    client, server, fake = review
    page, comment = await on_overleaf(client, server, fake)
    first = server.comments.draft_overleaf(comment.id, comment.updated, OverleafDraft("Reworded it.", [DraftRange(
        "Hi there.", ResolvedSource("main.tex", 3, 3), capture_source_selector(tmp_path / "main.tex", 3, 3))]),
        {"main.tex": MAIN}).overleaf_draft
    posting = overleaf.post_reply

    async def drafted_meanwhile(*args):
        await posting(*args)
        server.comments.draft_overleaf(comment.id, server.comments.get(comment.id).updated,
                                       OverleafDraft("One more thing."), {})

    monkeypatch.setattr(overleaf, "post_reply", drafted_meanwhile)
    response = await client.post(f"/comments/{comment.id}/reply",
                                 json={"text": "Reworded it, see L3.", "overleaf": True, "anyway": True})
    assert response.status == 200 and fake.written == [("reply", "t1", "Reworded it, see L3.")]
    sent = server.comments.get(comment.id)
    assert sent.overleaf_draft is not None and sent.overleaf_draft.text == "One more thing."
    assert (sent.thread[-1].text, sent.thread[-1].edits, sent.thread[-1].draft_at) == (
        "Reworded it, see L3.", ["main.tex:3-3"], first.at)
    await page.close()


async def test_the_reviewer_rewords_and_deletes_their_own_messages_on_overleaf(review) -> None:
    """A message the reviewer sent to Overleaf, or wrote there, is reworded and deleted from
    the page: on Overleaf first, for everyone in the project, then here. One sent a moment
    ago is found by reading Overleaf. Someone else's is left alone, what Overleaf refuses
    changes nothing here, and a thread's first message goes with its thread."""
    client, server, fake = review
    page, comment = await on_overleaf(client, server, fake)
    theirs = await client.post(f"/comments/{comment.id}/edit", json={"index": 0, "text": "Not mine."})
    assert theirs.status == 409 and "your own messages" in (await theirs.json())["error"]
    assert (await client.post(f"/comments/{comment.id}/delete-entry", json={"index": 0})).status == 409
    assert fake.written == []

    assert (await client.post(f"/comments/{comment.id}/reply", json={"text": "Mine.", "overleaf": True})).status == 200
    await client.post(f"/comments/{comment.id}/reply", json={"text": "For the agent."})
    # Sent a moment ago, the message is not yet known by its id here: Overleaf is read first.
    reworded = await client.post(f"/comments/{comment.id}/edit", json={"index": 1, "text": " Mine, reworded. "})
    assert reworded.status == 200
    assert fake.written[-1] == ("edit", "t1", "m-1", "Mine, reworded.")
    assert texts(server.comments.get(comment.id)) == [("Ann", "Which words?"), ("Me", "Mine, reworded."),
                                                      (None, "For the agent.")]
    assert server.comments.get(comment.id).thread[1].overleaf == ""
    # What stays here is edited and deleted here, and Overleaf hears of neither.
    assert (await client.post(f"/comments/{comment.id}/edit", json={"index": 2, "text": "For you."})).status == 200
    await client.post(f"/comments/{comment.id}/reply", json={"text": "Never mind."})
    assert (await client.post(f"/comments/{comment.id}/delete-entry", json={"index": 3})).status == 200
    assert texts(server.comments.get(comment.id))[2:] == [(None, "For you.")]
    assert fake.written[-1][0] == "edit" and len(fake.written) == 2

    fake.refuse_writes = True
    refused = await client.post(f"/comments/{comment.id}/delete-entry", json={"index": 1})
    assert refused.status == 502 and len(server.comments.get(comment.id).thread) == 3
    fake.refuse_writes = False
    assert (await client.post(f"/comments/{comment.id}/delete-entry", json={"index": 1})).status == 200
    assert fake.written[-1] == ("delete", "t1", "m-1")
    assert texts(server.comments.get(comment.id)) == [("Ann", "Which words?"), (None, "For you.")]
    # A reading afterwards finds Overleaf as the page left it.
    await downloaded(client, server, 1)
    assert texts(server.comments.get(comment.id)) == [("Ann", "Which words?"), (None, "For you.")]

    # A thread whose first message the reviewer wrote on Overleaf goes whole, there and here.
    fake.threads["t2"] = {"messages": [{"id": "m-mine", "user": {"first_name": "Me", "last_name": "Myself"},
                                        "content": "My own thread."}, {"id": "m-ann", **said("Ann", "Agreed.")}]}
    fake.ranges.append(on_the_words("t2", "Hi"))
    await downloaded(client, server, 2)
    mine = next(c for c in server.comments.list() if c.id != comment.id)
    assert (await client.post(f"/comments/{mine.id}/delete-entry", json={"index": 1})).status == 409
    gone = await client.post(f"/comments/{mine.id}/delete-entry", json={"index": 0})
    assert gone.status == 200 and fake.written[-1] == ("delete-thread", "t2", "d-main")
    assert [c.id for c in server.comments.list()] == [comment.id] and "t2" not in fake.threads
    await downloaded(client, server, 1)
    await page.close()


async def test_a_reply_someone_else_wrote_in_the_same_moment_is_not_lost(review) -> None:
    client, server, fake = review
    page, comment = await on_overleaf(client, server, fake)
    # Theirs reaches Overleaf first; the page has read neither when ours is sent.
    fake.threads["t1"]["messages"].append({"id": "m-theirs", **said("Bo", "Theirs.")})
    await client.post(f"/comments/{comment.id}/reply", json={"text": "Mine.", "overleaf": True})
    await fake.push(event("new-comment", "t1", {}))
    await wait_for(lambda: len(server.comments.get(comment.id).thread) == 3)
    # One more reading, begun once both are here: ours does not come back as another.
    read = fake.ranges_read
    await fake.push(event("new-comment", "t1", {}))
    await wait_for(lambda: fake.ranges_read >= read + 1)
    # The reading names the writer of ours once it has matched it with Overleaf's.
    await wait_for(lambda: all(name for name, _ in texts(server.comments.get(comment.id))[1:]))
    assert sorted(texts(server.comments.get(comment.id))[1:]) == [("Bo", "Theirs."), ("Me", "Mine.")]
    await page.close()


async def test_what_overleaf_does_not_take_is_not_done_here_and_can_be_sent_again(review) -> None:
    client, server, fake = review
    page, comment = await on_overleaf(client, server, fake)
    fake.refuse_writes = True
    response = await client.post(f"/comments/{comment.id}/reply", json={"text": "Mine.", "overleaf": True})
    assert response.status == 502 and "error" in await response.json()
    assert len(server.comments.get(comment.id).thread) == 1

    fake.refuse_writes = False
    good, fake.cookie = fake.cookie, "s%3Arotated"
    response = await client.post(f"/comments/{comment.id}/reply", json={"text": "Mine.", "overleaf": True})
    assert response.status == 401 and "cookie" in (await response.json())["error"]
    assert len(server.comments.get(comment.id).thread) == 1

    fake.cookie = good
    assert (await client.post(f"/comments/{comment.id}/reply", json={"text": "Mine.", "overleaf": True})).status == 200
    assert fake.written == [("reply", "t1", "Mine.")]
    assert len(server.comments.get(comment.id).thread) == 2
    await page.close()


async def test_a_comment_that_did_not_come_from_overleaf_cannot_be_sent_there(review) -> None:
    client, server, fake = review
    page, _ = await on_overleaf(client, server, fake)
    from tex_mcp_web.comments import PaperAnchor
    own = server.comments.add(anchor=PaperAnchor(), text="A note of mine.", author="human")
    response = await client.post(f"/comments/{own.id}/reply", json={"text": "More.", "overleaf": True})
    assert response.status == 409
    assert fake.written == [] and len(server.comments.get(own.id).thread) == 1
    await page.close()


async def test_a_reply_whose_files_are_not_the_same_on_overleaf_goes_only_when_sent_anyway(review, tmp_path) -> None:
    """The agent drafts; the reviewer edits and sends. A reply whose draft names files that
    are not the same here as on Overleaf may describe an edit Overleaf does not have yet:
    here the folder is a git clone of the project, so a change not committed or not pushed
    is one. Such a reply goes only when the reviewer sends it anyway, and with the files
    the same it goes at once."""
    import subprocess

    from tex_mcp_web.comments import DraftRange, OverleafDraft, ResolvedSource, capture_source_selector

    client, server, fake = review
    remote = tmp_path.parent / f"{tmp_path.name}-git" / PROJECT_ID
    run = lambda *args: subprocess.run(["git", "-C", str(tmp_path), "-c", "user.name=Someone",
                                        "-c", "user.email=someone@example.com", *args],
                                       check=True, capture_output=True, text=True).stdout
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
    run("init", "-q", "-b", "main")
    run("add", "main.tex")
    run("commit", "-q", "-m", "first")
    run("remote", "add", "overleaf", str(remote))
    run("push", "-q", "-u", "overleaf", "main")
    page, comment = await on_overleaf(client, server, fake)
    send = lambda text, **more: client.post(f"/comments/{comment.id}/reply", json={"text": text, "overleaf": True, **more})
    draft = lambda text: server.comments.draft_overleaf(comment.id, server.comments.get(comment.id).updated, OverleafDraft(
        text, [DraftRange("Hello there.", ResolvedSource("main.tex", 3, 3), capture_source_selector(tmp_path / "main.tex", 3, 3))]),
        {"main.tex": (tmp_path / "main.tex").read_text(encoding="utf-8")})

    (tmp_path / "main.tex").write_text(MAIN.replace("Hi there.", "Hello there."), encoding="utf-8", newline="")
    draft("Reworded it.")
    for then in (("commit", "-q", "-am", "reworded"), ("push", "-q", "overleaf", "main")):
        response = await send("Reworded it, see L3.")
        assert response.status == 409 and await response.json() == {
            "error": "main.tex is not the same here as on Overleaf, so this reply may describe an edit "
                     "Overleaf does not have yet.", "apart": ["main.tex"]}
        run(*then)
    assert fake.written == []
    response = await send("Reworded it, see L3.")
    assert response.status == 200
    assert fake.written == [("reply", "t1", "Reworded it, see L3.")]
    sent = server.comments.get(comment.id)
    assert sent.overleaf_draft is None
    assert (sent.thread[-1].text, sent.thread[-1].edits) == ("Reworded it, see L3.", ["main.tex:3-3"])
    assert sent.thread[-1].overleaf == run("rev-parse", "--short", "HEAD").strip()

    # The lines changed again after the draft, in a way that keeps the reply true: it goes
    # when sent anyway.
    draft("Thanks!")
    (tmp_path / "main.tex").write_text(MAIN.replace("Hi there.", "\\red{Hello there.}"), encoding="utf-8", newline="")
    assert (await send("Thanks!")).status == 409
    response = await send("Thanks!", anyway=True)
    assert response.status == 200 and fake.written[-1] == ("reply", "t1", "Thanks!")
    await page.close()


async def test_by_hand_a_reply_is_held_for_files_overleaf_has_otherwise_until_send_makes_them_the_same(review) -> None:
    """In a folder that is no git clone, by hand, each file a draft names is read from
    Overleaf's own text and compared with the file here."""
    from tex_mcp_web.comments import DraftRange, OverleafDraft, ResolvedSource, capture_source_selector

    client, server, fake = review
    page, comment = await on_overleaf(client, server, fake)
    main = server.watch_dir / "main.tex"
    main.write_text(MAIN.replace("Hi there.", "Hello there."), encoding="utf-8", newline="")
    server.comments.draft_overleaf(comment.id, server.comments.get(comment.id).updated, OverleafDraft(
        "Reworded it.", [DraftRange("Hello there.", ResolvedSource("main.tex", 3, 3), capture_source_selector(main, 3, 3))]),
        {"main.tex": main.read_text(encoding="utf-8")})
    response = await client.post(f"/comments/{comment.id}/reply", json={"text": "Reworded it.", "overleaf": True})
    assert response.status == 409 and (await response.json())["apart"] == ["main.tex"]
    assert fake.written == [] and server.comments.get(comment.id).overleaf_draft is not None
    assert (await (await client.post("/overleaf/files/send")).json())["send"] == []
    assert fake.texts["d-main"] == MAIN.replace("Hi there.", "Hello there.")
    response = await client.post(f"/comments/{comment.id}/reply", json={"text": "Reworded it.", "overleaf": True})
    assert response.status == 200 and fake.written == [("reply", "t1", "Reworded it.")]
    await page.close()


async def test_a_draft_names_the_lines_it_describes_where_they_are_now(review) -> None:
    """The lines a draft describes move with the edits made after it was written, as a
    comment does. Lines put in above them move them, here lines that start as they do, so
    the page names where they are now, and the reply sent names where they are as it goes.
    Lines whose words were edited say so, and lines not found any more name no line and
    keep the reply here."""
    from tex_mcp_web.comments import OverleafDraft
    from tex_mcp_web.mcp_server import _draft_ranges

    client, server, fake = review
    page, comment = await on_overleaf(client, server, fake)
    folder, main = server.watch_dir, server.watch_dir / "main.tex"

    def draft(text: str, *specs: str) -> None:
        ranges, texts = _draft_ranges(folder, list(specs))   # as write_comments(action="overleaf") does
        server.comments.draft_overleaf(comment.id, server.comments.get(comment.id).updated,
                                       OverleafDraft(text, ranges), texts)

    async def shown() -> list[dict]:
        listed = (await (await client.get("/comments")).json())["comments"]
        return next(c for c in listed if c["id"] == comment.id)["overleaf_draft"]["ranges"]

    draft("Opened it.", "main.tex:2-2")
    assert await shown() == [{"range": "main.tex:2-2"}]
    main.write_text(MAIN.replace("\\begin", "\\usepackage{a}\n\\usepackage{b}\n\\begin"), encoding="utf-8", newline="")
    server.comments.refresh_source_anchors(folder)
    assert await shown() == [{"range": "main.tex:4-4"}]
    main.write_text(MAIN.replace("\\begin", "\\usepackage{a}\n\\usepackage{b}\n\\usepackage{c}\n\\begin"), encoding="utf-8", newline="")
    assert (await client.post(f"/comments/{comment.id}/reply",
                              json={"text": "Opened it.", "overleaf": True, "anyway": True})).status == 200
    assert fake.written[-1] == ("reply", "t1", "Opened it.")
    assert server.comments.get(comment.id).thread[-1].edits == ["main.tex:5-5"]

    draft("Greeted.", "main.tex:6-6")
    main.write_text(main.read_text(encoding="utf-8").replace("Hi there.", "Hello there."), encoding="utf-8", newline="")
    server.comments.refresh_source_anchors(folder)
    assert await shown() == [{"range": "main.tex:6-6", "edited": True}]

    (folder / "extra.tex").write_text("An extra line.\n", encoding="utf-8", newline="")
    draft("Added a line.", "extra.tex:1-1")
    (folder / "extra.tex").unlink()
    server.comments.refresh_source_anchors(folder)
    assert await shown() == [{"range": "extra.tex", "stale": True}]
    response = await client.post(f"/comments/{comment.id}/reply",
                                 json={"text": "Added a line.", "overleaf": True, "anyway": True})
    assert response.status == 409 and (await response.json())["error"] == (
        "The lines of extra.tex this reply describes are not found here any more. Ask the agent to draft it again.")
    assert fake.written[-1] == ("reply", "t1", "Opened it.")
    assert server.comments.get(comment.id).overleaf_draft is not None
    await page.close()


async def test_a_ledger_from_before_messages_had_ids_adds_nothing_again(review) -> None:
    client, server, fake = review
    page, comment = await on_overleaf(client, server, fake)
    ledger = server.watch_dir / ".tex-mcp-web" / "overleaf-imported.json"
    await wait_for(lambda: ledger.exists())
    ledger.write_text(json.dumps({"t1": {"comment": comment.id, "messages": 1, "resolved": False}}), encoding="utf-8", newline="")
    read = fake.ranges_read
    await fake.push(event("new-comment", "t1", {}))
    await wait_for(lambda: fake.ranges_read >= read + 2)
    assert len(server.comments.get(comment.id).thread) == 1
    await page.close()


# ----- Suggested edits -----

def suggested_change():
    """A co-author's change of "folks" to "there" in the main file, made with track changes on:
    Overleaf's text holds "there", and "folks" only as a suggested deletion."""
    at = MAIN.index("there")
    return [{"id": "s1", "op": {"p": at, "i": "there"}, "metadata": {"user_id": "u-co", "ts": "2026-11-13T00:49:00.000Z"}},
            {"id": "s2", "op": {"p": at + 5, "d": "folks"}, "metadata": {"user_id": "u-co", "ts": "2026-11-13T00:49:00.000Z"}}]


async def suggested(client) -> list:
    return (await (await client.get("/overleaf")).json())["suggested"]


async def test_suggested_edits_show_where_they_are_and_go_when_accepted_or_rejected(review) -> None:
    client, server, fake = review
    fake.changes["d-main"] = suggested_change()
    page = await opened(client, fake)
    await wait_for(lambda: server._overleaf_tracked)
    (edit,) = await suggested(client)
    line = MAIN.count("\n", 0, MAIN.index("there")) + 1
    assert {key: edit[key] for key in ("doc", "ids", "file", "line", "inserted", "deleted", "name", "here")} == {
        "doc": "d-main", "ids": ["s1", "s2"], "file": "main.tex", "line": line, "inserted": "there",
        "deleted": "folks", "name": "Co Author",
        "here": {"line_start": line, "column_start": 3, "line_end": line, "column_end": 8}}
    # The agent reads them too, where they are in the file here.
    assert (await (await client.get("/overleaf/upstream")).json())["suggested"] == [
        f"main.tex:{line} Co Author changed 'folks' to 'there'"]

    # Accepted, on Overleaf by its route, and gone from the page at once.
    response = await client.post("/overleaf/changes/accept", json={"doc": "d-main", "ids": ["s1", "s2"]})
    assert response.status == 200, await response.text()
    assert fake.written[-1] == ("accept", "d-main", ["s1", "s2"]) and await suggested(client) == []

    # Rejected, by an edit that takes the words back, marked as an undo, from the end back.
    fake.changes["d-main"] = suggested_change()
    assert (await client.post("/overleaf/comments")).status == 200
    assert len(await suggested(client)) == 1
    response = await client.post("/overleaf/changes/reject", json={"doc": "d-main", "ids": ["s1", "s2"]})
    assert response.status == 200, await response.text()
    at = MAIN.index("there")
    assert fake.updates[-1] == {"doc": "d-main", "v": 1, "op": [{"p": at + 5, "i": "folks", "u": True},
                                                                {"p": at, "d": "there", "u": True}]}
    assert fake.texts["d-main"] == MAIN.replace("there", "folks") and await suggested(client) == []
    # Overleaf drops the edits an undo takes back, so a reading after finds none.
    assert (await client.post("/overleaf/changes/read")).status == 200
    await wait_for(lambda: server._overleaf_reader.done())
    assert await suggested(client) == []
    # The file here takes it as any edit made on Overleaf: by Get.
    await wait_for(lambda: server.overleaf_hand.state()["get"] == ["main.tex"])
    await page.close()


async def test_a_suggested_edit_is_placed_only_where_the_file_holds_the_text_around_it(review) -> None:
    client, server, fake = review
    fake.changes["d-main"] = suggested_change()
    (Path(server.watch_dir) / "main.tex").write_text("% a line added here\n" + MAIN, encoding="utf-8", newline="")
    page = await opened(client, fake)
    await wait_for(lambda: server._overleaf_tracked)
    (edit,) = await suggested(client)
    assert edit["here"]["line_start"] == edit["line"] + 1
    (Path(server.watch_dir) / "main.tex").write_text(MAIN.replace("there", "folks"), encoding="utf-8", newline="")
    (edit,) = await suggested(client)
    assert edit["here"] is None
    await page.close()


async def test_edits_sent_by_hand_go_as_suggestions_while_overleaf_tracks_the_reviewers(review) -> None:
    client, server, fake = review
    fake.track_state = {"u-me": True}
    page = await opened(client, fake)
    await wait_for(lambda: server.overleaf_live.tracking() is True)
    assert (await (await client.get("/overleaf/live")).json())["tracking"] is True
    # Until the files are first read against Overleaf's, which side changed one is unknown, and
    # Send asks to choose rather than send it. The page shows Send only once they are read.
    await wait_for(lambda: server.overleaf_hand.read_once)
    (Path(server.watch_dir) / "main.tex").write_text(MAIN.replace("Hi", "Hello"), encoding="utf-8", newline="")
    response = await client.post("/overleaf/files/send")
    assert response.status == 200, await response.text()
    assert re.fullmatch(r"[0-9a-f]{18}", fake.updates[-1]["meta"]["tc"])
    assert fake.texts["d-main"] == MAIN.replace("Hi", "Hello")
    await fake.push(event("toggle-track-changes", {}))
    await wait_for(lambda: server.overleaf_live.tracking() is False)
    await page.close()


async def test_an_edit_made_as_a_suggestion_on_overleaf_is_read_once_the_typing_settles(review) -> None:
    client, server, fake = review
    server.OVERLEAF_TRACKED_SETTLE = 0.5
    page = await opened(client, fake)
    await wait_for(lambda: fake.ranges_read >= 1)
    await asyncio.sleep(0.1)
    before = fake.ranges_read
    typed = {"doc": "d-main", "op": [{"p": 0, "i": "%"}], "v": 1, "meta": {"user_id": "u-co", "tc": "0" * 18}}
    for _ in range(3):
        await fake.push(event("otUpdateApplied", typed))
        await asyncio.sleep(0.05)
    assert fake.ranges_read == before
    await wait_for(lambda: fake.ranges_read > before)
    await page.close()


async def test_suggested_edits_in_a_git_repository_of_its_own_leave_the_repository_to_its_owner(
        tmp_path: Path, monkeypatch, realtime) -> None:
    """A paper kept in a git repository of the reviewer's own, which pushes elsewhere and
    follows Overleaf by hand: the edits show, a rejection reaches the file by Get, and the page
    adds nothing to what git sees."""
    import subprocess

    fake, link = realtime
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config-home"))
    monkeypatch.delenv(overleaf.COOKIE_ENV, raising=False)
    paper = tmp_path / "paper"
    (paper / "tex").mkdir(parents=True)
    (paper / "main.tex").write_text(MAIN, encoding="utf-8", newline="")
    (paper / "tex" / "body.tex").write_text(BODY, encoding="utf-8", newline="")
    (paper / "a.png").write_bytes(FIGURE)
    (paper / ".tex-mcp-web.yaml").write_text(f"main: main.tex\noverleaf: {link}\n", encoding="utf-8", newline="")
    git = lambda *args: subprocess.run(["git", "-C", str(paper), *args], check=True, capture_output=True,
                                       text=True).stdout
    git("init", "-q")
    git("remote", "add", "origin", "https://example.org/me/paper.git")
    git("add", ".")
    git("-c", "user.name=Me", "-c", "user.email=me@example.org", "commit", "-q", "-m", "paper")
    fake.changes["d-main"] = suggested_change()
    server = TexMcpWebServer(load_config(paper / ".tex-mcp-web.yaml"))
    server.OVERLEAF_LIVE_GRACE = 0
    server.OVERLEAF_COMMENT_SETTLE = 0.01
    # As the server does when it starts.
    await overleaf_git.keep_records_out(paper)
    client = TestClient(TestServer(server.app))
    await client.start_server()
    try:
        page = await opened(client, fake)
        await wait_for(lambda: server._overleaf_tracked)
        status = await (await client.get("/overleaf")).json()
        assert status["git"] is None and len(status["suggested"]) == 1
        # Read first against Overleaf's files, so a change there after it is one to Get.
        await wait_for(lambda: server.overleaf_hand.read_once)
        response = await client.post("/overleaf/changes/reject", json={"doc": "d-main", "ids": ["s1", "s2"]})
        assert response.status == 200, await response.text()
        await wait_for(lambda: server.overleaf_hand.state()["get"] == ["main.tex"])
        assert git("status", "--porcelain") == ""
        assert (await client.post("/overleaf/files/get")).status == 200
        assert (paper / "main.tex").read_text(encoding="utf-8") == MAIN.replace("there", "folks")
        assert git("status", "--porcelain") == " M main.tex\n"
        await page.close()
    finally:
        await client.close()



async def test_the_page_reads_suggested_edits_again_when_the_reviewer_comes_back(review) -> None:
    """Overleaf tells the session of an edit only in a file it has open, so an edit suggested in
    another file is read when the page asks, as it does when the reviewer comes back to it."""
    client, server, fake = review
    assert (await client.post("/overleaf/changes/read")).status == 409
    page = await opened(client, fake)
    await wait_for(lambda: fake.ranges_read >= 1)
    fake.changes["d-main"] = suggested_change()
    assert (await client.post("/overleaf/changes/read")).status == 200
    await wait_for(lambda: server._overleaf_tracked)
    assert len(await suggested(client)) == 1
    await page.close()
