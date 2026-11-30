"""The page's file panel: the paper's folder as a tree, and the files in it added, renamed,
moved and deleted from the page.

Every path is relative to the paper's folder and stays inside it. The folders the page and
git keep for themselves are neither listed nor touched. A deleted file or folder goes to
``.tex-mcp-web/trash/<time>/`` in the paper, so a delete by mistake can be undone by hand, and
what has been there for TRASH_DAYS is emptied out: when the server starts, and whenever the
panel lists or deletes. A delete with ``permanent`` skips the trash. A link is moved or
removed itself, never what it points to.
"""

from __future__ import annotations

import mimetypes
import shutil
import time
from pathlib import Path, PurePosixPath

from aiohttp import web

TRASH_DAYS = 7
HIDDEN = {".git", ".tex-mcp-web", "__pycache__", ".DS_Store"}
MAX_UPLOAD = 200 * 1024 * 1024
# What the page shows itself rather than downloads.
VIEWABLE = {".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".pdf", ".txt", ".log", ".csv"}


class FilesPanel:
    def __init__(self, watch_dir: Path, broadcast=None):
        self.root = watch_dir.resolve()
        self.trash = self.root / ".tex-mcp-web" / "trash"
        self.broadcast = broadcast
        self._empty_trash()

    def add_routes(self, app: web.Application) -> None:
        app.router.add_get("/files", self._list)
        app.router.add_get("/files/raw", self._raw)
        app.router.add_post("/files/upload", self._upload)
        app.router.add_post("/files/new", self._new)
        app.router.add_post("/files/rename", self._rename)
        app.router.add_post("/files/delete", self._delete)

    # ----- paths -----

    def _path(self, raw: object, *, exists: bool | None = True, allow_root: bool = False,
              link_itself: bool = False) -> Path:
        """*raw* as a path inside the paper. *exists* True wants it there, False wants it
        free, None either. With *link_itself*, a link is the link and not what it points to,
        for a delete or a rename that never reads or writes through it."""
        if not isinstance(raw, str):
            raise web.HTTPBadRequest(text="path is required")
        relative = PurePosixPath(raw.strip().rstrip("/"))
        if relative.is_absolute() or ".." in relative.parts or "\\" in raw:
            raise web.HTTPBadRequest(text="path must be relative to the paper")
        if not relative.parts:
            if allow_root:
                return self.root
            raise web.HTTPBadRequest(text="path is required")
        if any(part in HIDDEN for part in relative.parts):
            raise web.HTTPForbidden(text="that folder is kept by the page or git")
        path = self.root / relative
        try:
            (path.parent.resolve() / path.name if link_itself else path.resolve()).relative_to(self.root)
        except ValueError:
            raise web.HTTPForbidden(text="path must stay inside the paper") from None
        if exists is True and not (path.exists() or path.is_symlink()):
            raise web.HTTPNotFound(text=f"not found: {raw}")
        if exists is False and (path.exists() or path.is_symlink()):
            raise web.HTTPConflict(text=f"already exists: {raw}")
        return path

    def _relative(self, path: Path) -> str:
        return path.relative_to(self.root).as_posix()

    async def _changed(self) -> None:
        if self.broadcast is not None:
            await self.broadcast({"type": "files_changed"})

    # ----- handlers -----

    async def _list(self, request: web.Request) -> web.Response:
        self._empty_trash()
        entries = []

        def walk(folder: Path) -> None:
            try:
                children = sorted(folder.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
            except OSError:
                return
            for child in children:
                if child.name in HIDDEN:
                    continue
                is_dir = child.is_dir() and not child.is_symlink()
                entry = {"path": self._relative(child), "dir": is_dir, "link": child.is_symlink()}
                if not is_dir:
                    try:
                        entry["size"] = child.stat().st_size
                    except OSError:
                        entry["size"] = None
                entries.append(entry)
                if is_dir:
                    walk(child)

        walk(self.root)
        return web.json_response({"root": self.root.name, "entries": entries})

    async def _raw(self, request: web.Request) -> web.StreamResponse:
        path = self._path(request.query.get("path"))
        if not path.is_file():
            raise web.HTTPNotFound(text="not a file")
        kind = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        inline = path.suffix.lower() in VIEWABLE
        name = path.name.replace('"', "")
        headers = {"Cache-Control": "no-cache",
                   "Content-Disposition": f'{"inline" if inline else "attachment"}; filename="{name}"',
                   "X-Content-Type-Options": "nosniff"}
        if path.suffix.lower() == ".svg":
            headers["Content-Security-Policy"] = "default-src 'none'; style-src 'unsafe-inline'"
        return web.FileResponse(path, headers={**headers, "Content-Type": kind})

    async def _upload(self, request: web.Request) -> web.Response:
        """multipart: ``dir`` first, then for each file a ``path`` part, its path inside a
        dropped folder or its name, and its ``file`` part. A name already there is replaced
        only with ``replace`` set to 1 before the files."""
        reader = await request.multipart()
        folder = self.root
        replace = False
        named = None
        saved = []
        total = 0
        while (part := await reader.next()) is not None:
            if part.name == "dir":
                folder = self._path(await part.text(), allow_root=True)
                if not folder.is_dir():
                    raise web.HTTPBadRequest(text="dir is not a folder")
            elif part.name == "replace":
                replace = (await part.text()) == "1"
            elif part.name == "path":
                named = await part.text()
            elif part.name == "file" and (named or part.filename):
                relative = PurePosixPath((named or part.filename).replace("\\", "/"))
                named = None
                if relative.is_absolute() or ".." in relative.parts:
                    raise web.HTTPBadRequest(text="a file's path must stay inside the folder")
                # A dropped folder sends its files with their paths inside it.
                target = self._path(self._relative(folder / Path(*relative.parts)) if relative.parts else "",
                                    exists=None)
                if target.exists() and (not replace or target.is_dir()):
                    raise web.HTTPConflict(text=f"already exists: {self._relative(target)}")
                target.parent.mkdir(parents=True, exist_ok=True)
                temp = target.with_name(f".{target.name}.upload")
                with temp.open("wb") as out:
                    while chunk := await part.read_chunk(1 << 16):
                        total += len(chunk)
                        if total > MAX_UPLOAD:
                            out.close()
                            temp.unlink(missing_ok=True)
                            raise web.HTTPRequestEntityTooLarge(max_size=MAX_UPLOAD, actual_size=total)
                        out.write(chunk)
                temp.replace(target)
                saved.append(self._relative(target))
        await self._changed()
        return web.json_response({"saved": saved})

    async def _new(self, request: web.Request) -> web.Response:
        body = await request.json()
        path = self._path(body.get("path"), exists=False)
        if body.get("dir"):
            path.mkdir(parents=True)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        await self._changed()
        return web.json_response({"path": self._relative(path)})

    async def _rename(self, request: web.Request) -> web.Response:
        """``{from, to}``: a new name, or a move into another folder."""
        body = await request.json()
        source = self._path(body.get("from"), link_itself=True)
        target = self._path(body.get("to"), exists=False)
        if source.is_dir() and target.resolve().is_relative_to(source.resolve()):
            raise web.HTTPBadRequest(text="a folder cannot go inside itself")
        target.parent.mkdir(parents=True, exist_ok=True)
        source.rename(target)
        await self._changed()
        return web.json_response({"path": self._relative(target)})

    async def _delete(self, request: web.Request) -> web.Response:
        body = await request.json()
        path = self._path(body.get("path"), link_itself=True)
        if body.get("permanent"):
            deleted = self._relative(path)
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            else:
                path.unlink()
            await self._changed()
            return web.json_response({"deleted": deleted})
        trash = self.trash / time.strftime("%Y%m%d-%H%M%S")
        kept = trash / self._relative(path)
        kept.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(path), str(kept))
        self._empty_trash()
        await self._changed()
        return web.json_response({"trash": kept.relative_to(self.root).as_posix()})

    def _empty_trash(self, now: float | None = None) -> None:
        """Remove what was deleted more than TRASH_DAYS ago, by the time each delete's
        folder was made."""
        limit = (time.time() if now is None else now) - TRASH_DAYS * 86400
        try:
            folders = list(self.trash.iterdir())
        except OSError:
            return
        for folder in folders:
            try:
                if folder.is_dir() and not folder.is_symlink() and folder.stat().st_mtime < limit:
                    shutil.rmtree(folder)
            except OSError:
                continue
