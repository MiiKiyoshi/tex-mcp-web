"""The page's file panel: the paper's files as a tree, added, renamed, moved and deleted from
the page.

The panel handles the paper's own files and folders and nothing else in its folder, by one rule
(FilesPanel.handles). No part of the path starts with a dot, is ``__pycache__`` or holds a
control character or a line break, and a file's name also matches a pattern of the ``watch`` or
``overleaf_add`` settings and is not one of the compiled PDF and SyncTeX record the server names
for Send (its ``_overleaf_adding``). So the paper's settings, a ``latexmkrc``, git's folder and
what the build leaves are not listed, and no route reads, writes, makes, renames or deletes one
of them by its name: the page answers whoever is on this machine, latexmk runs what a latexmkrc
says, and the settings name commands the page runs. A folder renamed, moved or deleted takes
everything in it along, such files too. Every path stays inside the paper's folder.
A link is listed and moved or removed where it lies, never what it points to, and is read or
written through only when what it points to is one of the paper's files too.

A deleted file or folder goes to ``.tex-mcp-web/trash/<time>/`` in the paper, so a delete by
mistake can be undone by hand, and what has been there for TRASH_DAYS is emptied out: when the
server starts, and whenever the panel lists or deletes.

While the files sync with Overleaf by hand or live, rename and move are off, since Overleaf
would take a renamed file for a deleted one and a new one. The main file renamed or moved is
named in the paper's settings, and it is not deleted.
"""

from __future__ import annotations

import mimetypes
import os
import shutil
import tempfile
import time
import unicodedata
from collections.abc import Awaitable, Callable
from pathlib import Path, PurePosixPath

import yaml
from aiohttp import web

from .config import Config
from .watcher import is_watched_source, matches_patterns

TRASH_DAYS = 7
MAX_UPLOAD = 200 * 1024 * 1024
# What the page shows itself rather than downloads.
VIEWABLE = {".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".pdf", ".txt", ".log", ".csv"}
RENAME_OFF = ("Rename and move are off while this folder syncs with Overleaf by hand or live, since Overleaf "
              "would take a renamed file for a deleted one and a new one.")


class NotHandled(web.HTTPForbidden):
    """A path that is none of the paper's files or folders."""


class FilesPanel:
    """The panel's routes. *config* gives the paper's settings as they are now, *adding* the
    patterns of the files Send adds to Overleaf and the names of the paper's compiled output,
    *synced* whether the files sync with Overleaf by hand or live, and *main_moved(path)* names
    the main file at *path* in the settings and takes them up."""

    def __init__(self, watch_dir: Path, broadcast: Callable[[dict], Awaitable[None]], *,
                 config: Callable[[], Config], adding: Callable[[], tuple[list[str], set[str]]],
                 synced: Callable[[], bool], main_moved: Callable[[str], Awaitable[None]]):
        self.root = watch_dir.resolve()
        self.trash = self.root / ".tex-mcp-web" / "trash"
        self.broadcast = broadcast
        self.config = config
        self.adding = adding
        self.synced = synced
        self.main_moved = main_moved
        self._empty_trash()

    def add_routes(self, app: web.Application) -> None:
        app.router.add_get("/files", self._list)
        app.router.add_get("/files/raw", self._raw)
        app.router.add_post("/files/upload", self._upload)
        app.router.add_post("/files/new", self._new)
        app.router.add_post("/files/rename", self._rename)
        app.router.add_post("/files/delete", self._delete)

    # ----- paths -----

    def handles(self, relative: PurePosixPath, folder: bool) -> bool:
        """Whether *relative*, a path in the paper, is one of the paper's folders, with *folder*,
        or one of its files, as the module says. The compiled output is told whatever the case
        of its letters, since a disk that ignores case takes Paper.pdf for paper.pdf."""
        if not relative.parts or any(
                part.startswith(".") or part == "__pycache__"
                or any(unicodedata.category(char) in ("Cc", "Zl", "Zp") for char in part)
                for part in relative.parts):
            return False
        if folder:
            return True
        patterns, built = self.adding()
        name = relative.as_posix()
        if name.casefold() in {path.casefold() for path in built}:
            return False
        return matches_patterns(name, self.root, [*self.config().watch, *patterns])

    def _path(self, raw: object, *, exists: bool | None = True, folder: bool = False,
              allow_root: bool = False, link_itself: bool = False) -> Path:
        """*raw* as a path inside the paper that the panel handles. *exists* True wants it
        there, False wants it free, None either. A path that is there is a folder or a file as
        it is, and one that is not is a folder when *folder* says so. With *link_itself*, a
        link is the link, for a delete or a rename, which never read or write through it.
        Otherwise what it points to must be one of the paper's files too."""
        if not isinstance(raw, str):
            raise web.HTTPBadRequest(text="path is required")
        relative = PurePosixPath(raw.strip().rstrip("/"))
        if relative.is_absolute() or ".." in relative.parts or "\\" in raw:
            raise web.HTTPBadRequest(text="path must be relative to the paper")
        if not relative.parts:
            if allow_root:
                return self.root
            raise web.HTTPBadRequest(text="path is required")
        path = self.root / relative
        there = path.exists() or path.is_symlink()
        if there:
            folder = path.is_dir() and not path.is_symlink()
        real = path.parent.resolve() / path.name if link_itself else path.resolve()
        try:
            real_relative = PurePosixPath(real.relative_to(self.root).as_posix())
        except ValueError:
            raise NotHandled(text="path must stay inside the paper") from None
        if not (self.handles(relative, folder) and self.handles(real_relative, folder)):
            raise NotHandled(text=f"{relative} is none of the paper's {'folders' if folder else 'files'}")
        if exists is True and not there:
            raise web.HTTPNotFound(text=f"not found: {raw}")
        if exists is False and there:
            raise web.HTTPConflict(text=f"already exists: {raw}")
        return path

    def _relative(self, path: Path) -> str:
        return path.relative_to(self.root).as_posix()

    def _main_in(self, path: Path) -> PurePosixPath | None:
        """Where the main file lies under *path*: "." when it is *path*, its path inside when
        *path* is a folder holding it, and None otherwise."""
        main, here = PurePosixPath(self.config().main), PurePosixPath(self._relative(path))
        if main == here:
            return PurePosixPath(".")
        return main.relative_to(here) if here in main.parents else None

    async def _changed(self) -> None:
        await self.broadcast({"type": "files_changed"})

    # ----- handlers -----

    async def _list(self, request: web.Request) -> web.Response:
        """The paper's folders and files, each file marked with whether the Source tab opens
        it, why rename and move are off, or None while they are on, and how many days the
        trash keeps what is deleted."""
        self._empty_trash()
        config = self.config()
        entries = []

        def walk(folder: Path) -> None:
            try:
                children = sorted(folder.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
            except OSError:
                return
            for child in children:
                is_dir = child.is_dir() and not child.is_symlink()
                relative = PurePosixPath(self._relative(child))
                if not self.handles(relative, is_dir):
                    continue
                entry = {"path": relative.as_posix(), "dir": is_dir, "link": child.is_symlink()}
                if not is_dir:
                    entry["source"] = is_watched_source(relative.as_posix(), self.root, config.watch, config.ignore)
                    try:
                        entry["size"] = child.stat().st_size
                    except OSError:
                        entry["size"] = None
                entries.append(entry)
                if is_dir:
                    walk(child)

        walk(self.root)
        return web.json_response({"root": self.root.name, "entries": entries,
                                  "rename_off": RENAME_OFF if self.synced() else None, "trash_days": TRASH_DAYS})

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
        only with ``replace`` set to 1 before the files. A file that is none of the paper's, as
        the .DS_Store in a folder from a Mac, is left out, and the answer names the files left
        out beside those saved. The other pages hear of what was saved, also when a later file
        ends the upload with an error."""
        reader = await request.multipart()
        folder = self.root
        replace = False
        named = None
        saved: list[str] = []
        skipped: list[str] = []
        total = 0
        try:
            while (part := await reader.next()) is not None:
                if part.name == "dir":
                    folder = self._path(await part.text(), folder=True, allow_root=True)
                    if not folder.is_dir():
                        raise web.HTTPBadRequest(text="dir is not a folder")
                elif part.name == "replace":
                    replace = (await part.text()) == "1"
                elif part.name == "path":
                    named = await part.text()
                elif part.name == "file" and (named or part.filename):
                    relative = PurePosixPath((named or part.filename).replace("\\", "/"))
                    named = None
                    if relative.is_absolute() or ".." in relative.parts or not relative.parts:
                        raise web.HTTPBadRequest(text="a file's path must stay inside the folder")
                    # A dropped folder sends its files with their paths inside it.
                    wanted = (PurePosixPath(self._relative(folder)) / relative).as_posix()
                    try:
                        target = self._path(wanted, exists=None)
                    except NotHandled:
                        skipped.append(wanted)
                        continue
                    if target.exists() and (not replace or target.is_dir()):
                        raise web.HTTPConflict(text=f"already exists: {self._relative(target)}")
                    target.parent.mkdir(parents=True, exist_ok=True)
                    # A new file of its own beside the target: a name known beforehand could be
                    # a link someone left there, and the upload would be written through it.
                    handle, staged = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.", suffix=".upload")
                    temp = Path(staged)
                    try:
                        with os.fdopen(handle, "wb") as out:
                            while chunk := await part.read_chunk(1 << 16):
                                total += len(chunk)
                                if total > MAX_UPLOAD:
                                    raise web.HTTPRequestEntityTooLarge(max_size=MAX_UPLOAD, actual_size=total)
                                out.write(chunk)
                        temp.replace(target)
                    finally:
                        temp.unlink(missing_ok=True)
                    saved.append(self._relative(target))
        finally:
            if saved:
                await self._changed()
        return web.json_response({"saved": saved, "skipped": skipped})

    async def _new(self, request: web.Request) -> web.Response:
        body = await request.json()
        path = self._path(body.get("path"), exists=False, folder=bool(body.get("dir")))
        if body.get("dir"):
            path.mkdir(parents=True)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        await self._changed()
        return web.json_response({"path": self._relative(path)})

    async def _rename(self, request: web.Request) -> web.Response:
        """``{from, to}``: a new name, or a move into another folder, under which a file stays
        one of the paper's. The main file renamed, or moved with its folder, is named at its new
        place in the paper's settings."""
        if self.synced():
            raise web.HTTPConflict(text=RENAME_OFF)
        body = await request.json()
        source = self._path(body.get("from"), link_itself=True)
        folder = source.is_dir() and not source.is_symlink()
        target = self._path(body.get("to"), exists=False, folder=folder)
        if folder and target.resolve().is_relative_to(source.resolve()):
            raise web.HTTPBadRequest(text="a folder cannot go inside itself")
        main = self._main_in(source)
        if main is not None and self.config().config_path is None:
            raise web.HTTPConflict(text=f"{self.config().main} is the paper's main file, and the paper has no "
                                        "settings file to name it in once it moves")
        target.parent.mkdir(parents=True, exist_ok=True)
        source.rename(target)
        if main is not None:
            moved = (PurePosixPath(self._relative(target)) / main).as_posix()
            try:
                await self.main_moved(moved)
            except (OSError, ValueError, yaml.YAMLError) as error:
                target.rename(source)
                raise web.HTTPInternalServerError(text=f"could not name {moved} as the main file: {error}") from None
        await self._changed()
        return web.json_response({"path": self._relative(target)})

    async def _delete(self, request: web.Request) -> web.Response:
        """Move a file or a folder into the trash. The main file, and a folder holding it, stay."""
        body = await request.json()
        path = self._path(body.get("path"), link_itself=True)
        main = self._main_in(path)
        if main is not None:
            what = (f"{self.config().main} is the main file" if main == PurePosixPath(".")
                    else f"{self._relative(path)} holds {self.config().main}, the main file")
            raise web.HTTPConflict(text=f"{what} the paper is built from, so it is not deleted")
        # A folder of its own for each delete, named by the time: two deletes of one name in
        # the same second must not land on each other, or the first would be lost.
        self.trash.mkdir(parents=True, exist_ok=True)
        trash = Path(tempfile.mkdtemp(dir=self.trash, prefix=time.strftime("%Y%m%d-%H%M%S-")))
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
