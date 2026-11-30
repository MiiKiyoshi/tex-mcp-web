"""The page's file panel: the paper's folder listed, and files added, renamed, moved and
deleted, never outside the paper or in the folders the page and git keep."""

from pathlib import Path

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from tex_mcp_web.files_panel import FilesPanel


@pytest.fixture
async def files(tmp_path: Path):
    paper = tmp_path / "paper"
    (paper / "fig").mkdir(parents=True)
    (paper / "main.tex").write_text("x", encoding="utf-8")
    (paper / "fig" / "a.png").write_bytes(b"png")
    (paper / ".git").mkdir()
    (tmp_path / "secret.txt").write_text("no", encoding="utf-8")
    app = web.Application()
    FilesPanel(paper).add_routes(app)
    client = TestClient(TestServer(app))
    await client.start_server()
    yield client, paper
    await client.close()


async def test_the_folder_is_listed_without_the_folders_kept_by_git(files):
    client, _ = files
    data = await (await client.get("/files")).json()
    assert data["root"] == "paper"
    assert [entry["path"] for entry in data["entries"]] == ["fig", "fig/a.png", "main.tex"]


@pytest.mark.parametrize("path", ["../secret.txt", "/etc/passwd", ".git/config", "fig/../../secret.txt"])
async def test_no_path_leaves_the_paper(files, path):
    client, _ = files
    assert (await client.get("/files/raw", params={"path": path})).status in (400, 403)
    response = await client.post("/files/rename", json={"from": "main.tex", "to": path})
    assert response.status in (400, 403)


async def test_files_are_made_renamed_moved_and_deleted_into_the_trash(files):
    client, paper = files
    assert (await client.post("/files/new", json={"path": "sec/intro.tex"})).status == 200
    assert (await client.post("/files/new", json={"path": "sec/intro.tex"})).status == 409
    assert (await client.post("/files/rename", json={"from": "sec/intro.tex", "to": "intro.tex"})).status == 200
    assert (paper / "intro.tex").is_file()
    assert (await client.post("/files/rename", json={"from": "fig", "to": "fig/inner"})).status == 400
    deleted = await (await client.post("/files/delete", json={"path": "fig"})).json()
    assert not (paper / "fig").exists() and (paper / deleted["trash"] / "a.png").is_file()


async def test_an_upload_keeps_a_dropped_folder_and_replaces_only_when_asked(files):
    client, paper = files
    form = aiohttp.FormData()
    form.add_field("dir", "")
    form.add_field("path", "figs/b.png")
    form.add_field("file", b"one", filename="b.png")
    assert (await client.post("/files/upload", data=form)).status == 200
    assert (paper / "figs" / "b.png").read_bytes() == b"one"
    again = aiohttp.FormData()
    again.add_field("dir", "figs")
    again.add_field("file", b"two", filename="b.png")
    assert (await client.post("/files/upload", data=again)).status == 409
    replace = aiohttp.FormData()
    replace.add_field("dir", "figs")
    replace.add_field("replace", "1")
    replace.add_field("file", b"two", filename="b.png")
    assert (await client.post("/files/upload", data=replace)).status == 200
    assert (paper / "figs" / "b.png").read_bytes() == b"two"
