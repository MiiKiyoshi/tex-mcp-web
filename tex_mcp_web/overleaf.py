"""Overleaf comments and suggested edits the server fetches itself, signed in as the reviewer.

Overleaf has no public route for comments. Its editor reads them from routes of its own:
``/project/<id>/threads`` for what was said, ``/project/<id>/ranges`` for the words each thread is on
and for the edits made with track changes on, ``/project/<id>/changes/users`` for who made those, and
a document's download for its name and text. They answer to the editor's session cookie, so the
server sends the reviewer's own. A reply, and accepting a suggested edit, go by the editor's
routes too, with the token its page carries.

That cookie signs in as the reviewer, so it is kept like a password: in the reviewer's
own config folder, readable by them alone, never in the paper's folder and never sent
back to the page. It goes only to the server the paper's config names, and over plain
HTTP only to this machine. ``TEX_MCP_WEB_OVERLEAF_COOKIE`` names one in place of the
file, for a machine set up by script.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import secrets
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from html import unescape
from pathlib import Path
from typing import Any, TypeVar
from urllib.parse import unquote, urlsplit

import aiohttp

from . import __version__
from . import overleaf_ot as ot
from .shared import shared_file

COOKIE_ENV = "TEX_MCP_WEB_OVERLEAF_COOKIE"
# overleaf.com's own, a self-hosted Overleaf's, and an older self-hosted ShareLaTeX's.
COOKIE_NAMES = ("overleaf_session2", "overleaf.sid", "sharelatex.sid")
_PROJECT = re.compile(r"^/project/([0-9a-f]{24})/?$")
_LOCAL = {"localhost", "127.0.0.1", "::1"}


class OverleafError(Exception):
    """Overleaf could not be read; the message says what to do."""


class SignedOut(OverleafError):
    """Overleaf turned the cookie away: it has expired or was never right."""


class _Forbidden(OverleafError):
    """Overleaf answered a write 403, as it answers one whose token it does not know."""


def _refused(status: int, message: str) -> OverleafError:
    return (_Forbidden if status == 403 else OverleafError)(message)


# ----- The cookie -----

def ledger_path(watch_dir: Path) -> Path:
    """What came in from Overleaf, by thread: the comment here and what it has been told."""
    return watch_dir / ".tex-mcp-web" / "overleaf-imported.json"


def ledger(watch_dir: Path) -> dict[str, dict[str, Any]]:
    try:
        return json.loads(shared_file.read_text(ledger_path(watch_dir)))
    except (OSError, ValueError):
        return {}


def picked_path(watch_dir: Path) -> Path:
    """The threads from Overleaf the reviewer picked at a Call agent press, not yet carried."""
    return watch_dir / ".tex-mcp-web" / "overleaf-picked.json"


def picked(watch_dir: Path) -> set[str]:
    try:
        return {str(one) for one in json.loads(shared_file.read_text(picked_path(watch_dir)))}
    except (OSError, ValueError, TypeError):
        return set()


def _save_picked(watch_dir: Path, ids: set[str]) -> None:
    path = picked_path(watch_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    staging = path.with_name(path.name + ".new")
    staging.write_text(json.dumps(sorted(ids)), encoding="utf-8", newline="")
    shared_file.replace(staging, path)


def pick(watch_dir: Path, ids: Any) -> set[str]:
    """Note which of the comments picked at a press came from Overleaf: those threads are
    carried whole at the agent's next read, once."""
    brought = {known.get("comment") for known in ledger(watch_dir).values()}
    chosen = {str(one) for one in ids or [] if str(one) in brought}
    if chosen:
        _save_picked(watch_dir, picked(watch_dir) | chosen)
    return chosen


def carried(watch_dir: Path, ids: set[str]) -> None:
    """The agent has been told these picked threads: a pick carries a thread once."""
    left = picked(watch_dir)
    if left & ids:
        _save_picked(watch_dir, left - ids)


def cookie_path() -> Path:
    """Where the reviewer's cookie is kept: their config folder, one for every paper."""
    from .config import user_config_dir

    return user_config_dir() / "overleaf-cookie"


def parse_cookie(pasted: str) -> tuple[str, str]:
    """(name, value) from a cookie as a browser shows it: the value alone, ``name=value``,
    or a whole Cookie header, from which the session cookie is picked."""
    text = pasted.strip()
    if not text:
        raise ValueError("the cookie is empty")
    if "=" not in text:
        if re.search(r"[\s;,]", text):
            raise ValueError("paste the value of the overleaf_session2 cookie")
        return COOKIE_NAMES[0], text
    pairs = {}
    for part in text.split(";"):
        name, _, value = part.strip().partition("=")
        if name and value:
            pairs[name.strip()] = value.strip()
    for name in COOKIE_NAMES:
        if pairs.get(name) and not re.search(r"[\s,]", pairs[name]):
            return name, pairs[name]
    raise ValueError("no overleaf_session2 cookie in what was pasted")


def save_cookie(pasted: str) -> None:
    """Keep the cookie in the reviewer's config folder, readable by them alone."""
    name, value = parse_cookie(pasted)
    path = cookie_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    temporary = path.with_name(path.name + ".new")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        # Windows has this call only from Python 3.13 on, and no such modes: a file in the
        # user's own folder there is the user's alone as it is.
        if hasattr(os, "fchmod"):
            os.fchmod(descriptor, 0o600)
        os.write(descriptor, f"{name}={value}\n".encode())
    finally:
        os.close(descriptor)
    # Every paper's server and agent reads the one cookie.
    shared_file.replace(temporary, path)


def forget_cookie() -> None:
    cookie_path().unlink(missing_ok=True)


def cookie_source() -> str | None:
    """Where the cookie comes from: "environment", "file", or None when there is none."""
    if os.environ.get(COOKIE_ENV, "").strip():
        return "environment"
    return "file" if cookie_path().is_file() else None


def read_cookie() -> tuple[str, str] | None:
    """(name, value) of the reviewer's cookie, the environment's before the file's."""
    try:
        pasted = os.environ.get(COOKIE_ENV, "").strip() or shared_file.read_text(cookie_path())
        return parse_cookie(pasted)
    except (OSError, ValueError):
        return None


# ----- The project -----

def project_of(link: str) -> tuple[str, str]:
    """(server, project id) from a project's link as the browser shows it. HTTPS, or
    plain HTTP to this machine: the cookie goes with every request."""
    parts = urlsplit(str(link).strip())
    match = _PROJECT.match(parts.path)
    if parts.scheme not in ("https", "http") or not parts.hostname or match is None:
        raise ValueError(f"overleaf must be a project's link such as https://www.overleaf.com/project/<id>, not {link!r}")
    if parts.scheme == "http" and parts.hostname not in _LOCAL:
        raise ValueError(f"overleaf must be an https:// link, not {link!r}")
    return f"{parts.scheme}://{parts.netloc}", match.group(1)


def _own_host(host: str | None) -> bool:
    """overleaf.com or one of its own names, such as the ko. and ja. the site serves by language."""
    return host == "overleaf.com" or bool(host) and host.endswith(".overleaf.com")


def config_link(raw: Any) -> str:
    """A project's link given on the page or to the command, as the config keeps it. Only
    overleaf.com, or plain http to this machine, since the reviewer's cookie goes wherever it
    points."""
    server, project = project_of(str(raw))
    host = urlsplit(server).hostname
    if not _own_host(host) and not server.startswith("http://"):
        raise ValueError("use a project link on overleaf.com; for another server, set the link in "
                         ".tex-mcp-web.yaml")
    if _own_host(host):
        server = "https://www.overleaf.com"
    return f"{server}/project/{project}"


# ----- Reading Overleaf -----

def _disposition_name(header: str | None) -> str | None:
    """The file name a Content-Disposition gives, its exact UTF-8 form before the plain."""
    value = header or ""
    encoded = re.search(r"filename\*\s*=\s*([\w-]*)''([^;]+)", value, re.I)
    if encoded:
        return unquote(encoded.group(2), encoding=encoded.group(1) or "utf-8")
    quoted = re.search(r'filename\s*=\s*"((?:[^"\\]|\\.)*)"', value, re.I)
    if quoted:
        return re.sub(r"\\(.)", r"\1", quoted.group(1)) or None
    bare = re.search(r"filename\s*=\s*([^;\s]+)", value, re.I)
    return bare.group(1) if bare else None


def _user_name(user: Any) -> str:
    if not isinstance(user, dict):
        return ""
    return str(user.get("name") or " ".join(
        str(user[key]) for key in ("first_name", "last_name") if user.get(key)) or "").strip()


class _Reader:
    def __init__(self, session: aiohttp.ClientSession, server: str) -> None:
        self.session = session
        self.server = server

    async def get(self, path: str, *, json: bool = True, missing_ok: bool = False) -> Any:
        try:
            async with self.session.get(self.server + path, allow_redirects=False) as response:
                if response.status in (301, 302, 303, 307, 308, 401, 403):
                    raise SignedOut("Overleaf did not accept the cookie; paste a new one")
                if response.status == 404:
                    if missing_ok:
                        return None
                    raise OverleafError("Overleaf has no such project for this account; check the overleaf: link")
                if response.status == 429:
                    raise OverleafError("Overleaf is taking no more requests from this account for now (429); "
                                        "wait a minute and try again")
                if response.status >= 400:
                    raise OverleafError(f"Overleaf answered {response.status}")
                if not json:
                    return await response.text(), _disposition_name(response.headers.get("Content-Disposition"))
                if "json" not in response.headers.get("Content-Type", ""):
                    raise SignedOut("Overleaf sent a page, not data; paste a new cookie")
                return await response.json()
        except (aiohttp.ClientError, asyncio.TimeoutError) as error:
            raise OverleafError(f"could not reach Overleaf: {error or 'no answer'}") from error

    async def post(self, path: str, token: str, body: dict[str, Any]) -> None:
        headers = {"X-Csrf-Token": token, "Origin": self.server, "Content-Type": "application/json"}
        try:
            async with self.session.post(self.server + path, json=body, headers=headers,
                                         allow_redirects=False) as response:
                if response.status in (301, 302, 303, 307, 308, 401):
                    raise SignedOut("Overleaf did not accept the cookie; paste a new one")
                if response.status >= 300:
                    raise _refused(response.status, f"Overleaf refused it ({response.status}); nothing was changed there")
        except (aiohttp.ClientError, asyncio.TimeoutError) as error:
            raise OverleafError(f"could not reach Overleaf, so it may or may not have arrived: "
                                f"{error or 'no answer'}") from error

    async def delete(self, path: str, token: str) -> None:
        headers = {"X-Csrf-Token": token, "Origin": self.server}
        try:
            async with self.session.delete(self.server + path, headers=headers, allow_redirects=False) as response:
                if response.status in (301, 302, 303, 307, 308, 401):
                    raise SignedOut("Overleaf did not accept the cookie; paste a new one")
                if response.status >= 300:
                    raise _refused(response.status, f"Overleaf refused it ({response.status}); nothing was changed there")
        except (aiohttp.ClientError, asyncio.TimeoutError) as error:
            raise OverleafError(f"could not reach Overleaf, so it may or may not have gone: "
                                f"{error or 'no answer'}") from error


def _place(names: dict[str, str | None], paths: list[str]) -> dict[str, str]:
    """Each document's path: the one path its file name ends, else the bare name."""
    placed = {}
    for doc, name in names.items():
        if not name:
            continue
        ending = [path for path in paths if path.rsplit("/", 1)[-1] == name]
        placed[doc] = ending[0] if len(ending) == 1 else name
    return placed


def _session(server: str, cookie: tuple[str, str], timeout: float) -> aiohttp.ClientSession:
    headers = {
        "Cookie": f"{cookie[0]}={cookie[1]}",
        "Accept": "application/json, text/plain, */*",
        "Referer": f"{server}/",
        "User-Agent": f"tex-mcp-web/{__version__} (Mozilla/5.0 compatible)",
    }
    return aiohttp.ClientSession(headers=headers, timeout=aiohttp.ClientTimeout(total=timeout),
                                 cookie_jar=aiohttp.DummyCookieJar())


# The token Overleaf wants on a write, for each server and cookie. It belongs to the reviewer's
# session, so the editor reads it from its page once and sends it with every write. Overleaf
# opens that page for an account at most fifteen times a minute, so a write that read the page
# each time was refused in the middle of a Send of many files.
_tokens: dict[tuple[str, str], str] = {}


def _token_key(read: _Reader) -> tuple[str, str]:
    return read.server, read.session.headers.get("Cookie", "")


async def _write_token(read: _Reader, project: str) -> str:
    """The token Overleaf wants on a write, which it gives in the editor's page."""
    key = _token_key(read)
    if key in _tokens:
        return _tokens[key]
    page, _ = await read.get(f"/project/{project}", json=False)
    for tag in re.findall(r"<meta\b[^>]*>", page):
        if re.search(r"""name=["']ol-csrfToken["']""", tag):
            found = re.search(r"""content=["']([^"']+)["']""", tag)
            if found:
                _tokens[key] = unescape(found.group(1))
                return _tokens[key]
    raise OverleafError("Overleaf's page no longer provides a write token; nothing was changed there")


_T = TypeVar("_T")


async def _write(read: _Reader, project: str, send: Callable[[str], Awaitable[_T]]) -> _T:
    """Make a write, *send*, with the token Overleaf wants on it. When Overleaf answers 403 to
    a token read earlier, as it does once the session the token came with is gone, the token
    is read from the page again, which says so when the cookie no longer signs in, and the
    write is made once more."""
    key = _token_key(read)
    held = key in _tokens
    try:
        return await send(await _write_token(read, project))
    except _Forbidden:
        if not held:
            raise
        _tokens.pop(key, None)
        return await send(await _write_token(read, project))


async def post_reply(link: str, cookie: tuple[str, str], thread: str, content: str, *, timeout: float = 30) -> None:
    """Add a reply to a thread on Overleaf, as the reviewer."""
    server, project = project_of(link)
    async with _session(server, cookie, timeout) as session:
        read = _Reader(session, server)
        await _write(read, project, lambda token: read.post(
            f"/project/{project}/thread/{thread}/messages", token, {"content": content}))


async def edit_message(link: str, cookie: tuple[str, str], thread: str, message: str, content: str, *,
                       timeout: float = 30) -> None:
    """Reword a message the reviewer wrote in a thread on Overleaf, as Overleaf's editor does."""
    server, project = project_of(link)
    async with _session(server, cookie, timeout) as session:
        read = _Reader(session, server)
        await _write(read, project, lambda token: read.post(
            f"/project/{project}/thread/{thread}/messages/{message}/edit", token, {"content": content}))


async def delete_message(link: str, cookie: tuple[str, str], thread: str, message: str, *, timeout: float = 30) -> None:
    """Delete a message the reviewer wrote in a thread on Overleaf, by the route Overleaf
    keeps for one's own messages."""
    server, project = project_of(link)
    async with _session(server, cookie, timeout) as session:
        read = _Reader(session, server)
        await _write(read, project, lambda token: read.delete(
            f"/project/{project}/thread/{thread}/own-messages/{message}", token))


async def delete_thread(link: str, cookie: tuple[str, str], thread: str, *, timeout: float = 30) -> None:
    """Delete a thread on Overleaf with every message in it. Overleaf files the change under
    the file the thread is on, which its ranges say."""
    server, project = project_of(link)
    async with _session(server, cookie, timeout) as session:
        read = _Reader(session, server)
        ranges = await read.get(f"/project/{project}/ranges")
        docs = ranges.get("docs", []) if isinstance(ranges, dict) else ranges or []
        doc = next((str(doc.get("id") or doc.get("_id")) for doc in docs if isinstance(doc, dict)
                    for comment in (doc.get("ranges") or {}).get("comments") or []
                    if str(((comment or {}).get("op") or {}).get("t")) == thread), None)
        if doc is None:
            raise OverleafError("Overleaf has not attached this thread to any file, so nothing was changed there")
        await _write(read, project, lambda token: read.delete(f"/project/{project}/doc/{doc}/thread/{thread}", token))


async def open_thread(link: str, cookie: tuple[str, str], thread: str, content: str, *, timeout: float = 30) -> None:
    """Start a thread on Overleaf with its first message, as the reviewer, the way Overleaf's
    editor does before it puts the thread on words. A thread Overleaf already has, from a send
    that stopped before its words, is left as it is."""
    server, project = project_of(link)
    async with _session(server, cookie, timeout) as session:
        read = _Reader(session, server)
        threads = await read.get(f"/project/{project}/threads")
        if isinstance(threads, dict) and thread in threads:
            return
        await _write(read, project, lambda token: read.post(
            f"/project/{project}/thread/{thread}/messages", token, {"content": content}))


async def download_file(link: str, cookie: tuple[str, str], file_id: str, *, timeout: float = 120) -> bytes:
    """An uploaded file's bytes, as Overleaf's editor downloads them."""
    server, project = project_of(link)
    async with _session(server, cookie, timeout) as session:
        try:
            async with session.get(f"{server}/project/{project}/file/{file_id}", allow_redirects=False) as response:
                if response.status in (301, 302, 303, 307, 308, 401, 403):
                    raise SignedOut("Overleaf did not accept the cookie; paste a new one")
                if response.status >= 400:
                    raise OverleafError(f"Overleaf answered {response.status} for a file")
                return await response.read()
        except (aiohttp.ClientError, asyncio.TimeoutError) as error:
            raise OverleafError(f"could not reach Overleaf: {error or 'no answer'}") from error


async def upload_file(link: str, cookie: tuple[str, str], folder_id: str, name: str, data: bytes, *,
                      timeout: float = 120) -> dict[str, Any]:
    """Upload a file into a folder of the project, as the reviewer, the way Overleaf's editor
    uploads one: a file of that name there is replaced. Overleaf's answer, with the entity it
    made and the hash of its bytes."""
    server, project = project_of(link)
    async with _session(server, cookie, timeout) as session:
        read = _Reader(session, server)

        async def send(token: str) -> dict[str, Any]:
            form = aiohttp.FormData()
            form.add_field("relativePath", "null")
            form.add_field("name", name)
            form.add_field("type", "application/octet-stream")
            form.add_field("qqfile", data, filename=name, content_type="application/octet-stream")
            try:
                async with session.post(f"{server}/project/{project}/upload?folder_id={folder_id}", data=form,
                                        headers={"X-Csrf-Token": token, "Origin": server},
                                        allow_redirects=False) as response:
                    if response.status in (301, 302, 303, 307, 308, 401):
                        raise SignedOut("Overleaf did not accept the cookie; paste a new one")
                    answer = await response.json(content_type=None) if response.status < 300 else {}
                    if response.status >= 300 or not answer.get("success"):
                        raise _refused(response.status, f"Overleaf refused the upload of {name} ({response.status}); "
                                                        "nothing was changed there")
                    return answer
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as error:
                raise OverleafError(f"could not reach Overleaf, so {name} may or may not have arrived: "
                                    f"{error or 'no answer'}") from error

        return await _write(read, project, send)


async def create_folder(link: str, cookie: tuple[str, str], parent_id: str, name: str, *,
                        timeout: float = 30) -> str:
    """Make a folder in the project, as Overleaf's editor does: its id."""
    server, project = project_of(link)
    async with _session(server, cookie, timeout) as session:
        read = _Reader(session, server)

        async def send(token: str) -> str:
            headers = {"X-Csrf-Token": token, "Origin": server, "Content-Type": "application/json"}
            try:
                async with session.post(f"{server}/project/{project}/folder",
                                        json={"name": name, "parent_folder_id": parent_id},
                                        headers=headers, allow_redirects=False) as response:
                    if response.status in (301, 302, 303, 307, 308, 401):
                        raise SignedOut("Overleaf did not accept the cookie; paste a new one")
                    answer = await response.json(content_type=None) if response.status < 300 else {}
                    if response.status >= 300 or not answer.get("_id"):
                        raise _refused(response.status, f"Overleaf refused the folder {name} ({response.status}); "
                                                        "nothing was changed there")
                    return str(answer["_id"])
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as error:
                raise OverleafError(f"could not reach Overleaf, so the folder {name} may or may not exist: "
                                    f"{error or 'no answer'}") from error

        return await _write(read, project, send)


async def delete_entity(link: str, cookie: tuple[str, str], kind: str, entity_id: str, *, timeout: float = 30) -> None:
    """Delete a document, file or folder of the project, as Overleaf's editor does. Overleaf
    keeps it in the project's history."""
    server, project = project_of(link)
    async with _session(server, cookie, timeout) as session:
        read = _Reader(session, server)

        async def send(token: str) -> None:
            try:
                async with session.delete(f"{server}/project/{project}/{kind}/{entity_id}",
                                          headers={"X-Csrf-Token": token, "Origin": server},
                                          allow_redirects=False) as response:
                    if response.status in (301, 302, 303, 307, 308, 401):
                        raise SignedOut("Overleaf did not accept the cookie; paste a new one")
                    if response.status >= 300:
                        raise _refused(response.status, f"Overleaf refused to delete it ({response.status}); "
                                                        "nothing was changed there")
            except (aiohttp.ClientError, asyncio.TimeoutError) as error:
                raise OverleafError(f"could not reach Overleaf, so it may or may not be deleted: "
                                    f"{error or 'no answer'}") from error

        await _write(read, project, send)


def new_thread_id() -> str:
    """An id for a new thread, shaped as Overleaf's editor makes them: the time in seconds and
    random digits, 24 hexadecimal digits in all."""
    return f"{int(time.time()):08x}{secrets.token_hex(8)}"


def change_seed() -> str:
    """What an edit sent as a suggestion carries, from which Overleaf numbers the changes it
    makes, shaped as Overleaf's editor makes it: the time in seconds and random digits, 18
    hexadecimal digits in all."""
    return f"{int(time.time()):08x}{secrets.token_hex(5)}"


async def accept_changes(link: str, cookie: tuple[str, str], doc: str, changes: list[str], *,
                         timeout: float = 30) -> None:
    """Accept suggested edits in a document on Overleaf, as the reviewer: their words stay as
    they are and stop being suggestions, for everyone in the project."""
    server, project = project_of(link)
    async with _session(server, cookie, timeout) as session:
        read = _Reader(session, server)
        await _write(read, project, lambda token: read.post(
            f"/project/{project}/doc/{doc}/changes/accept", token, {"change_ids": changes}))


async def set_resolved(link: str, cookie: tuple[str, str], threads: list[str], resolved: bool, *,
                       timeout: float = 30) -> AsyncIterator[str]:
    """Resolve threads on Overleaf, or reopen them, as the reviewer, one after another on one
    connection, giving each thread once Overleaf has taken it. Overleaf files the change
    under the file the thread is on, which its ranges say. The first thread Overleaf refuses
    raises, and it and the threads after it stay as they were there."""
    server, project = project_of(link)
    async with _session(server, cookie, timeout) as session:
        read = _Reader(session, server)
        ranges = await read.get(f"/project/{project}/ranges")
        docs = ranges.get("docs", []) if isinstance(ranges, dict) else ranges or []
        doc_of: dict[str, str] = {}
        for doc in docs:
            for comment in ((doc.get("ranges") or {}).get("comments") or []) if isinstance(doc, dict) else []:
                doc_of.setdefault(str(((comment or {}).get("op") or {}).get("t")), str(doc.get("id") or doc.get("_id")))
        for thread in threads:
            if thread not in doc_of:
                raise OverleafError("Overleaf has not attached this thread to any file, so nothing was changed there")
            path = f"/project/{project}/doc/{doc_of[thread]}/thread/{thread}/{'resolve' if resolved else 'reopen'}"
            await _write(read, project, lambda token, path=path: read.post(path, token, {}))
            yield thread


async def fetch_export(link: str, cookie: tuple[str, str], *, timeout: float = 30) -> dict[str, Any]:
    """The project's threads and the words each is on: ``threads`` by id, with their
    messages and whether each is resolved, and ``comments``, one per place a thread is on,
    with its file, line and words. ``tracked`` holds, by document, the edits made with track
    changes on that wait to be accepted or rejected, with the document's text they are in."""
    server, project = project_of(link)
    async with _session(server, cookie, timeout) as session:
        read = _Reader(session, server)
        raw_threads = await read.get(f"/project/{project}/threads")
        resolved = await read.get(f"/project/{project}/resolved-thread-ids", missing_ok=True)
        ranges = await read.get(f"/project/{project}/ranges")
        if not isinstance(raw_threads, dict):
            raise OverleafError("Overleaf's thread list is in an unexpected format")
        resolved_ids = set(resolved.get("resolvedThreadIds", []) if isinstance(resolved, dict) else resolved or [])
        docs = ranges.get("docs", []) if isinstance(ranges, dict) else ranges or []
        commented, changed = {}, {}
        for doc in docs:
            doc_ranges = ((doc or {}).get("ranges") or {}) if isinstance(doc, dict) else {}
            doc_id = str(doc.get("id") or doc.get("_id") or "") if isinstance(doc, dict) else ""
            if doc_id and doc_ranges.get("comments"):
                commented[doc_id] = doc_ranges["comments"]
            if doc_id and doc_ranges.get("changes"):
                changed[doc_id] = doc_ranges["changes"]
        texts, names = {}, {}
        for doc in {**commented, **changed}:
            texts[doc], names[doc] = await read.get(f"/Project/{project}/doc/{doc}/download", json=False)
        entities = await read.get(f"/project/{project}/entities", missing_ok=True) if texts else None
        authors = await read.get(f"/project/{project}/changes/users", missing_ok=True) if changed else None
    paths = [str(entity.get("path", "")).lstrip("/") for entity in (entities or {}).get("entities", [])
             if isinstance(entity, dict) and entity.get("type") == "doc"]
    placed = _place(names, paths)
    who = {str(user.get("id") or user.get("_id")): _user_name(user) or str(user.get("email") or "")
           for user in authors or [] if isinstance(user, dict)}

    threads = {}
    for thread_id, thread in raw_threads.items():
        if not isinstance(thread, dict):
            continue
        threads[str(thread_id)] = {
            "resolved": bool(thread.get("resolved")) or thread_id in resolved_ids,
            "messages": [{"user": {"name": _user_name(message.get("user"))}, "content": str(message.get("content", "")),
                          **({"id": str(message["id"])} if message.get("id") else {})}
                         for message in thread.get("messages") or [] if isinstance(message, dict)],
        }
    entries = []
    for doc, comments in commented.items():
        text = texts[doc]
        # The file's text as Overleaf has it, by hash: a file here with the same hash holds the
        # same text, and there a comment's offset is exact.
        text_sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
        for comment in comments:
            op = (comment or {}).get("op") or {}
            if not op.get("t"):
                continue
            # Overleaf counts positions as JavaScript does, in UTF-16 units.
            offset = ot.py_index(text, min(max(int(op.get("p") or 0), 0), ot.js_len(text)))
            before = text[:offset]
            entries.append({
                "thread_id": str(op["t"]),
                "pathname": "/" + placed.get(doc, f"unknown-{doc}.tex"),
                "line": before.count("\n") + 1,
                "col": len(before.rsplit("\n", 1)[-1]),
                "anchored_text": str(op.get("c") or ""),
                "offset": offset,
                "text_sha": text_sha,
            })
    tracked = {}
    for doc, changes in changed.items():
        text, found = texts[doc], []
        for change in changes:
            op = (change.get("op") or {}) if isinstance(change, dict) else {}
            words = op.get("i") if isinstance(op.get("i"), str) else op.get("d")
            if not op or not change.get("id") or not isinstance(words, str) or not isinstance(op.get("p"), int):
                continue
            at = ot.py_index(text, min(max(op["p"], 0), ot.js_len(text)))
            # A suggested insertion's words are in the text; one read between the ranges
            # and the text that does not hold them is left for the next reading.
            if "i" in op and text[at:at + len(words)] != words:
                continue
            metadata = change.get("metadata") or {}
            user = str(metadata.get("user_id") or "")
            found.append({"id": str(change["id"]), "at": at, "kind": "insert" if "i" in op else "delete",
                          "text": words, "user_id": user, "name": who.get(user, ""),
                          "ts": str(metadata.get("ts") or "")})
        if found:
            tracked[doc] = {"pathname": "/" + placed.get(doc, f"unknown-{doc}.tex"), "text": text, "changes": found}
    return {"threads": threads, "comments": entries, "tracked": tracked}
