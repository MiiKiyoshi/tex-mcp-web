"""The page's file panel: the paper's own files listed, and added, renamed, moved and deleted
into the trash, never anything else in the paper's folder or outside it."""

import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiohttp
import pytest
import yaml
from aiohttp.test_utils import TestClient, TestServer

from tex_mcp_web.shared import files_panel, shared_file
from tex_mcp_web.config import load_config
from tex_mcp_web.server import TexMcpWebServer, _set_config_keys
from tests.links import symlink

# Files in the paper's folder that are none of the paper's: its settings, what latexmk and make
# run, git's folder in either case, secrets, and what a build leaves, the paper's PDF among them.
NOT_THE_PAPERS = [".tex-mcp-web.yaml", ".latexmkrc", "latexmkrc", "Makefile", ".git/config", ".GIT/config",
                  ".env", "a.aux", "paper.log", "paper.fls", "paper.fdb_latexmk", "paper.synctex.gz", "paper.pdf",
                  "Paper.pdf", "__pycache__/x.tex"]


@pytest.fixture
async def files(tmp_path: Path):
    paper = tmp_path / "paper"
    (paper / "fig").mkdir(parents=True)
    (paper / "paper.tex").write_text("x", encoding="utf-8")
    (paper / "style.sty").write_text("x", encoding="utf-8")
    (paper / "fig" / "a.png").write_bytes(b"png")
    (paper / "fig" / "notes.txt").write_text("x", encoding="utf-8")
    (paper / "empty").mkdir()
    (paper / "build").mkdir()
    (paper / "build" / "paper.aux").write_text("x", encoding="utf-8")
    for name in NOT_THE_PAPERS[1:]:
        (paper / name).parent.mkdir(parents=True, exist_ok=True)
        (paper / name).write_text("x", encoding="utf-8")
    (paper / ".tex-mcp-web.yaml").write_text("main: paper.tex\n", encoding="utf-8")
    (tmp_path / "secret.txt").write_text("no", encoding="utf-8")
    server = TexMcpWebServer(load_config(paper / ".tex-mcp-web.yaml"))
    # A paper named by a new main file is built again, which these tests leave out.
    server.do_compile = AsyncMock()
    told = []
    server.broadcast = AsyncMock(side_effect=told.append)
    client = TestClient(TestServer(server.app))
    await client.start_server()
    yield SimpleNamespace(client=client, paper=paper, server=server, told=told)
    await client.close()


def upload(folder: str, *files: tuple[str, bytes], replace: bool = False) -> aiohttp.FormData:
    """An upload into *folder* of each (path, data), as the page sends it."""
    form = aiohttp.FormData()
    form.add_field("dir", folder)
    if replace:
        form.add_field("replace", "1")
    for path, data in files:
        form.add_field("path", path)
        form.add_field("file", data, filename="upload")
    return form


def main_in_folder(files) -> None:
    """The paper's main file moved into tex/, and the settings naming it there."""
    (files.paper / "tex").mkdir()
    (files.paper / "paper.tex").rename(files.paper / "tex" / "paper.tex")
    (files.paper / ".tex-mcp-web.yaml").write_text("main: tex/paper.tex\n", encoding="utf-8")
    files.server.config = load_config(files.paper / ".tex-mcp-web.yaml")


async def test_the_list_holds_the_papers_files_and_folders_and_marks_those_the_editor_opens(files):
    """The list holds the paper's sources and figures and every folder whose name has no dot in
    front, and marks the files the Source tab opens. The paper's settings, what latexmk or make
    would run, git's folder, secrets and what the build leaves are not in it. It says how many
    days the trash keeps what is deleted, for the page's question before a delete."""
    from tex_mcp_web.shared.files_panel import TRASH_DAYS

    data = await (await files.client.get("/files")).json()
    assert data["root"] == "paper" and data["rename_off"] is None and data["trash_days"] == TRASH_DAYS
    assert [(entry["path"], entry.get("source")) for entry in data["entries"]] == [
        ("build", None), ("empty", None), ("fig", None), ("paper.tex", True), ("style.sty", False)]
    inside = await (await files.client.get("/files", params={"dir": "fig"})).json()
    assert [(entry["path"], entry["source"]) for entry in inside["entries"]] == [("fig/a.png", False)]
    # A folder the page kept open that is gone is no error, and one that is not the paper's is refused.
    assert (await (await files.client.get("/files", params={"dir": "gone"})).json())["entries"] is None
    assert (await files.client.get("/files", params={"dir": ".git"})).status == 403


async def test_a_folder_is_read_only_when_it_is_asked_for_and_only_its_first_thousand_are_listed(files, monkeypatch):
    """A project may hold its data beside what is reviewed, hundreds of thousands of files on a slow
    disk. The list walked them all at every change."""
    for folder in ("data/run1", "data/run2/plots"):
        (files.paper / folder).mkdir(parents=True)
    for index in range(1003):
        (files.paper / "data" / f"{index:04}.png").write_bytes(b"x")
    read, scandir = [], files_panel.os.scandir
    monkeypatch.setattr(files_panel.os, "scandir", lambda folder: read.append(Path(folder).name) or scandir(folder))
    top = await (await files.client.get("/files")).json()
    assert "data" in [entry["path"] for entry in top["entries"]] and top["more"] == 0
    assert [name for name in read if name != "trash"] == ["paper"]
    held = await (await files.client.get("/files", params={"dir": "data"})).json()
    assert [entry["path"] for entry in held["entries"][:3]] == ["data/run1", "data/run2", "data/0000.png"]
    assert len(held["entries"]) == 1000 and held["more"] == 5
    assert read[-1] == "data" and "plots" not in read


async def test_a_search_finds_files_and_folders_by_name_wherever_they_are(files, monkeypatch):
    (files.paper / "loaves" / "Rye").mkdir(parents=True)
    (files.paper / "loaves" / "Rye" / "rye-crust.png").write_bytes(b"x")
    (files.paper / "loaves" / "Rye" / "rye.log").write_bytes(b"x")
    found = await (await files.client.get("/files", params={"find": "RYE"})).json()
    assert [(entry["path"], entry["dir"]) for entry in found["entries"]] == [
        ("loaves/Rye", True), ("loaves/Rye/rye-crust.png", False)]
    assert found["more"] is False
    monkeypatch.setattr(files_panel, "FOUND_MOST", 1)
    found = await (await files.client.get("/files", params={"find": "rye"})).json()
    assert [entry["path"] for entry in found["entries"]] == ["loaves/Rye"] and found["more"] is True


async def test_searches_run_one_at_a_time_and_end_with_the_page_that_asked(files, monkeypatch):
    """Each search walks the whole folder. Those a reader typed past are given up."""
    import asyncio
    import threading

    for index in range(5):
        (files.paper / f"tray{index}").mkdir()
    walking, release, read = threading.Event(), threading.Event(), []
    shown = files_panel.FilesPanel._shown

    def held(panel, folder, inside):
        read.append(inside)
        walking.set()
        release.wait(5)
        return shown(panel, folder, inside)

    monkeypatch.setattr(files_panel.FilesPanel, "_shown", held)
    first = asyncio.ensure_future(files.client.get("/files", params={"find": "tr"}))
    while not walking.is_set():
        await asyncio.sleep(0.01)
    others = [asyncio.ensure_future(files.client.get("/files", params={"find": f"tray{index}"})) for index in range(3)]
    await asyncio.sleep(0.2)
    assert read == [""]
    for asked in (first, *others[:2]):
        asked.cancel()
    await asyncio.sleep(0.2)
    release.set()
    found = await (await others[2]).json()
    assert [entry["path"] for entry in found["entries"]] == ["tray2"]
    # The first ended at the folder it was in, and the two that waited behind it never began.
    assert read[1] == "" and read.count("") == 2


@pytest.mark.parametrize("name", NOT_THE_PAPERS + ["LATEXMKRC", "A.AUX", "notes.txt"])
async def test_no_route_reaches_a_file_that_is_not_the_papers(files, name):
    """A file that is not the paper's cannot be read, deleted or renamed, nor made, uploaded or
    produced by a rename, whatever the case of its letters. An upload of it is left out."""
    client, paper = files.client, files.paper
    there = paper / name
    there.parent.mkdir(parents=True, exist_ok=True)
    there.write_text("before", encoding="utf-8")
    assert (await client.get("/files/raw", params={"path": name})).status == 403
    assert (await client.post("/files/delete", json={"path": name})).status == 403
    assert (await client.post("/files/rename", json={"from": name, "to": "taken.tex"})).status == 403
    there.unlink()
    assert (await client.post("/files/new", json={"path": name})).status == 403
    assert (await client.post("/files/rename", json={"from": "style.sty", "to": name})).status == 403
    answer = await client.post("/files/upload", data=upload("", (name, b"run me")))
    assert answer.status == 200 and await answer.json() == {"saved": [], "skipped": [name]}
    assert not there.exists() and (paper / "style.sty").is_file()


@pytest.mark.parametrize("path", ["../secret.txt", "/etc/passwd", "fig/../../secret.txt"])
async def test_no_path_leaves_the_paper(files, path):
    """A path outside the paper is turned away by the routes that take one."""
    client = files.client
    assert (await client.get("/files/raw", params={"path": path})).status in (400, 403)
    response = await client.post("/files/rename", json={"from": "paper.tex", "to": path})
    assert response.status in (400, 403)


async def test_a_link_is_handled_where_it_lies_and_read_only_when_it_points_to_one_of_the_papers_files(files):
    """A link named like one of the paper's files is listed and can be deleted, which removes the
    link and not what it points to. It is read or written through only when what it points to is
    the paper's too, so a link opens no latexmkrc and no file outside the paper."""
    client, paper = files.client, files.paper
    symlink(paper / "inner.tex", paper / "latexmkrc")
    symlink(paper / "outer.tex", paper.parent / "secret.txt")
    symlink(paper / "same.tex", paper / "paper.tex")
    listed = [entry["path"] for entry in (await (await client.get("/files")).json())["entries"]]
    assert {"inner.tex", "outer.tex", "same.tex"} <= set(listed)
    assert (await client.get("/files/raw", params={"path": "inner.tex"})).status == 403
    assert (await client.get("/files/raw", params={"path": "outer.tex"})).status == 403
    assert await (await client.get("/files/raw", params={"path": "same.tex"})).text() == "x"
    answer = await client.post("/files/upload", data=upload("", ("inner.tex", b"run me"), replace=True))
    assert (await answer.json())["skipped"] == ["inner.tex"]
    assert (paper / "latexmkrc").read_text(encoding="utf-8") == "x"
    assert (await client.post("/files/delete", json={"path": "outer.tex"})).status == 200
    assert not (paper / "outer.tex").is_symlink() and (paper.parent / "secret.txt").is_file()


async def test_a_folder_takes_a_name_without_a_dot_in_front_and_a_file_keeps_a_name_of_the_papers(files):
    """A folder is made, renamed and moved under any name without a dot in front of a part. A
    file renamed keeps a name the paper's files have, so it cannot take a folder's name like
    build."""
    client, paper = files.client, files.paper
    assert (await client.post("/files/new", json={"path": "figs", "dir": True})).status == 200
    assert (await client.post("/files/new", json={"path": ".figs", "dir": True})).status == 403
    assert (await client.post("/files/new", json={"path": "figs/.inner", "dir": True})).status == 403
    assert (await client.post("/files/rename", json={"from": "figs", "to": ".figs"})).status == 403
    assert (await client.post("/files/rename", json={"from": "figs", "to": "fig/plots"})).status == 200
    assert (paper / "fig" / "plots").is_dir()
    assert (await client.post("/files/rename", json={"from": "fig", "to": "fig/inner"})).status == 400
    assert (await client.post("/files/rename", json={"from": "style.sty", "to": "style"})).status == 403
    assert (paper / "style.sty").is_file()


async def test_files_are_made_renamed_moved_and_deleted_into_the_trash_and_never_for_good(files):
    """Files are made, renamed and moved, and a delete always goes to the trash, also one that
    asks to skip it."""
    client, paper = files.client, files.paper
    assert (await client.post("/files/new", json={"path": "sec/intro.tex"})).status == 200
    assert (await client.post("/files/new", json={"path": "sec/intro.tex"})).status == 409
    assert (await client.post("/files/rename", json={"from": "sec/intro.tex", "to": "intro.tex"})).status == 200
    assert (paper / "intro.tex").is_file()
    deleted = await (await client.post("/files/delete", json={"path": "fig"})).json()
    assert not (paper / "fig").exists() and (paper / deleted["trash"] / "a.png").is_file()
    deleted = await (await client.post("/files/delete", json={"path": "intro.tex", "permanent": True})).json()
    assert not (paper / "intro.tex").exists() and (paper / deleted["trash"]).is_file()


async def test_an_upload_a_scanner_holds_for_a_moment_is_put_in_place(files, monkeypatch):
    """Windows refuses to move a file another program has open, and a virus scanner opens each one
    just written. The upload is moved into place once it lets go."""
    held, move = [2], os.replace

    def refused(source, target):
        if held[0] > 0:
            held[0] -= 1
            raise PermissionError(13, "The process cannot access the file", str(source), None, str(target))
        move(source, target)

    monkeypatch.setattr(shared_file, "WINDOWS", True)
    monkeypatch.setattr(os, "replace", refused)
    answer = await files.client.post("/files/upload", data=upload("fig", ("loaf.png", b"crust")))
    assert (answer.status, held) == (200, [0])


async def test_an_upload_keeps_a_dropped_folder_and_replaces_only_when_asked(files):
    """A dropped folder's files keep their paths in it, and a name already there is replaced only
    when the upload asks to."""
    client, paper = files.client, files.paper
    assert (await client.post("/files/upload", data=upload("", ("figs/b.png", b"one")))).status == 200
    assert (paper / "figs" / "b.png").read_bytes() == b"one"
    assert (await client.post("/files/upload", data=upload("figs", ("b.png", b"two")))).status == 409
    assert (await client.post("/files/upload", data=upload("figs", ("b.png", b"two"), replace=True))).status == 200
    assert (paper / "figs" / "b.png").read_bytes() == b"two"


async def test_a_dropped_folder_saves_the_papers_files_and_names_those_it_leaves_out(files):
    """A folder dragged from a Mac carries a .DS_Store in each folder, and notes of other kinds.
    Those are left out and named in the answer, the paper's files in it are saved, no folder is
    made for what is left out, and the other pages hear of the change."""
    client, paper = files.client, files.paper
    answer = await client.post("/files/upload", data=upload(
        "", ("plots/.DS_Store", b"mac"), ("plots/a.png", b"a"), ("plots/raw/.DS_Store", b"mac"),
        ("plots/raw/notes.md", b"n"), ("plots/b.pdf", b"b")))
    assert answer.status == 200
    assert await answer.json() == {"saved": ["plots/a.png", "plots/b.pdf"],
                                   "skipped": ["plots/.DS_Store", "plots/raw/.DS_Store", "plots/raw/notes.md"]}
    assert sorted(path.name for path in (paper / "plots").iterdir()) == ["a.png", "b.pdf"]
    assert {"type": "files_changed"} in files.told


async def test_an_upload_that_fails_halfway_keeps_what_it_saved_and_says_so(files, monkeypatch):
    """A file too large ends the upload. What was saved before it stays and the other pages hear
    of it, and the part of the large file already written leaves nothing behind."""
    client, paper = files.client, files.paper
    monkeypatch.setattr(files_panel, "MAX_UPLOAD", 10)
    answer = await client.post("/files/upload", data=upload("", ("a.png", b"small"), ("b.png", b"far too large")))
    assert answer.status == 413
    assert (paper / "a.png").read_bytes() == b"small" and not (paper / "b.png").exists()
    assert not [path.name for path in paper.iterdir() if path.name.endswith(".upload")]
    assert {"type": "files_changed"} in files.told


async def test_an_upload_writes_nothing_through_a_link_left_where_it_stages_its_file(files):
    """An upload is first written to a new file of its own beside its target. A link left in
    the folder under the name such a file used to take, pointing out of the paper, is not
    written through, and the uploaded file arrives."""
    client, paper = files.client, files.paper
    symlink(paper / ".a.tex.upload", paper.parent / "secret.txt")
    answer = await client.post("/files/upload", data=upload("", ("a.tex", b"uploaded")))
    assert answer.status == 200 and (paper / "a.tex").read_bytes() == b"uploaded"
    assert (paper.parent / "secret.txt").read_text(encoding="utf-8") == "no"
    assert (paper / ".a.tex.upload").is_symlink()


async def test_two_deletes_of_one_name_in_the_same_second_both_stay_in_the_trash(files, monkeypatch):
    """A file deleted, made again and deleted again within one second is in the trash twice,
    each delete in a folder of its own."""
    client, paper = files.client, files.paper
    monkeypatch.setattr(files_panel.time, "strftime", lambda *args: "20260101-000000")
    (paper / "note.tex").write_text("first", encoding="utf-8")
    first = (await (await client.post("/files/delete", json={"path": "note.tex"})).json())["trash"]
    (paper / "note.tex").write_text("second", encoding="utf-8")
    second = (await (await client.post("/files/delete", json={"path": "note.tex"})).json())["trash"]
    assert first != second
    assert [(paper / kept).read_text(encoding="utf-8") for kept in (first, second)] == ["first", "second"]


@pytest.mark.parametrize("way", ["overleaf_hand", "overleaf_sync"])
async def test_a_folder_synced_with_overleaf_by_hand_or_live_keeps_its_names(files, way):
    """While the files sync with Overleaf by hand or live, the list says that rename and move are
    off and why, and a rename is refused with that sentence: Overleaf would take it for a delete
    and a new file. Upload, new and delete go on."""
    client, paper = files.client, files.paper
    setattr(files.server, way, SimpleNamespace(stop=AsyncMock()))
    data = await (await client.get("/files")).json()
    assert "Overleaf" in data["rename_off"]
    refused = await client.post("/files/rename", json={"from": "style.sty", "to": "fig/style.sty"})
    assert refused.status == 409 and await refused.text() == data["rename_off"]
    assert (paper / "style.sty").is_file()
    assert (await client.post("/files/new", json={"path": "new.tex"})).status == 200
    assert (await client.post("/files/upload", data=upload("", ("b.png", b"b")))).status == 200
    assert (await client.post("/files/delete", json={"path": "new.tex"})).status == 200


@pytest.mark.parametrize("name", ["main.tex", "tex/paper.tex", "a #b.tex", "[a].tex", "&a.tex"])
async def test_the_main_file_renamed_or_moved_is_named_in_the_settings_and_built(files, name):
    """Renaming or moving the main file writes its new name into the paper's settings, exactly as
    it is, whatever marks it holds, keeps the rest of the settings as they were, and builds the
    paper from it."""
    client, paper = files.client, files.paper
    (paper / ".tex-mcp-web.yaml").write_text("# Kept as it was.\nmain: paper.tex\n", encoding="utf-8")
    assert (await client.post("/files/rename", json={"from": "paper.tex", "to": name})).status == 200
    assert (paper / name).is_file()
    assert load_config(paper / ".tex-mcp-web.yaml").main == name
    assert (paper / ".tex-mcp-web.yaml").read_text(encoding="utf-8").startswith("# Kept as it was.\n")
    assert files.server.config.main == name
    files.server.do_compile.assert_awaited()


async def test_a_folder_renamed_with_the_main_file_in_it_names_its_new_place(files):
    """The main file in a folder that is renamed is named at the folder's new place."""
    main_in_folder(files)
    assert (await files.client.post("/files/rename", json={"from": "tex", "to": "src"})).status == 200
    assert yaml.safe_load((files.paper / ".tex-mcp-web.yaml").read_text(encoding="utf-8")) == {"main": "src/paper.tex"}
    assert files.server.config.main == "src/paper.tex"


@pytest.mark.parametrize("name", ["paper.tex\nport: 1.tex", "paper .tex", "paper\t.tex"])
async def test_a_name_with_a_line_break_or_a_control_character_is_none_of_the_papers(files, name):
    """A name holding a line break or another control character cannot be made, uploaded or given
    by a rename, so it never reaches the settings as lines of its own."""
    client, paper = files.client, files.paper
    assert (await client.post("/files/rename", json={"from": "paper.tex", "to": name})).status == 403
    assert (await client.post("/files/new", json={"path": name})).status == 403
    assert (await (await client.post("/files/upload", data=upload("", (name, b"x")))).json())["skipped"] == [name]
    assert (paper / ".tex-mcp-web.yaml").read_text(encoding="utf-8") == "main: paper.tex\n"


@pytest.mark.parametrize("holder", ["the file", "its folder"])
async def test_the_main_file_is_not_deleted(files, holder):
    """The main file, or a folder holding it, is not deleted, and the answer says why."""
    path = "paper.tex"
    if holder == "its folder":
        main_in_folder(files)
        path = "tex"
    refused = await files.client.post("/files/delete", json={"path": path})
    assert refused.status == 409 and "main file" in await refused.text()
    assert (files.paper / files.server.config.main).is_file()


def test_the_trash_is_emptied_of_what_is_older_than_a_week(tmp_path):
    """What was deleted more than seven days ago leaves the trash when the server starts."""
    import os
    import time

    paper = tmp_path / "paper"
    trash = paper / ".tex-mcp-web" / "trash"
    old, recent = trash / "20200101-000000", trash / "20200108-000000"
    for folder in (old, recent):
        folder.mkdir(parents=True)
        (folder / "a.tex").write_text("x", encoding="utf-8")
    now = time.time()
    os.utime(old, (now - 8 * 86400, now - 8 * 86400))
    os.utime(recent, (now - 6 * 86400, now - 6 * 86400))
    (paper / ".tex-mcp-web.yaml").write_text("main: paper.tex\n", encoding="utf-8")
    TexMcpWebServer(load_config(paper / ".tex-mcp-web.yaml"))
    assert not old.exists() and (recent / "a.tex").is_file()


def test_the_settings_read_back_a_value_set_in_them_as_it_was_given(tmp_path):
    """A value with # or : in it, or one YAML would read as a list, an alias or true, is written
    quoted, so the settings read back what was set. A plain one stays plain."""
    path = tmp_path / ".tex-mcp-web.yaml"
    path.write_text("main: paper.tex\n", encoding="utf-8")
    for value in ["a #b.tex", "a: b.tex", "[a].tex", "*a.tex", "'a'.tex", "true", "논문.tex"]:
        _set_config_keys(path, {"main": value})
        assert yaml.safe_load(path.read_text(encoding="utf-8")) == {"main": value}
    _set_config_keys(path, {"main": "paper.tex"})
    assert path.read_text(encoding="utf-8") == "main: paper.tex\n"


def test_the_settings_keep_their_line_endings_when_a_value_is_set(tmp_path):
    """Settings written on Windows end their lines with CRLF and those written elsewhere with
    LF. Setting, adding or removing a key keeps each line's ending, and a line added ends as
    the others do, on any system."""
    path = tmp_path / ".tex-mcp-web.yaml"
    for ending in ("\r\n", "\n"):
        path.write_bytes(f"# my paper{ending}main: paper.tex{ending}port: 8800".encode("utf-8"))
        _set_config_keys(path, {"main": "thesis.tex", "overleaf": "https://www.overleaf.com/project/0", "port": None})
        assert path.read_bytes().decode("utf-8") == (
            f"# my paper{ending}main: thesis.tex{ending}overleaf: https://www.overleaf.com/project/0{ending}")


async def test_the_page_answers_while_the_list_is_walked(tmp_path: Path):
    """A folder of a few hundred thousand files takes seconds to list, and the page's other
    requests are answered meanwhile."""
    import asyncio
    import threading

    from aiohttp import web

    (tmp_path / "a.tex").write_text("x", encoding="utf-8")
    walking, release = threading.Event(), threading.Event()

    def listed(path: str) -> bool:
        walking.set()
        release.wait(3)
        return True

    app = web.Application()
    files_panel.FilesPanel(tmp_path, AsyncMock(), noun="paper", trash=Path(".tex-mcp-web") / "trash",
                           listed=listed, source=lambda: lambda path: False, named=dict, rename_off=lambda: None,
                           named_moving=AsyncMock()).add_routes(app)
    async def ping(request: web.Request) -> web.Response:
        return web.Response(text="pong")

    app.router.add_get("/ping", ping)
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        listing = asyncio.ensure_future(client.get("/files"))
        while not walking.is_set():
            await asyncio.sleep(0.01)
        answer = await asyncio.wait_for(client.get("/ping"), 1)
        assert await answer.text() == "pong" and not listing.done()
        release.set()
        assert [entry["path"] for entry in (await (await listing).json())["entries"]] == ["a.tex"]
    finally:
        release.set()
        await client.close()
