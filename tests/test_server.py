"""Smoke tests for the web server.

We don't run latexmk here; instead we instantiate the server, drive the
HTTP API directly, and check that comments + paper state plumbing works.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import os
import re
import shlex
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pymupdf
import pytest
import yaml
from aiohttp.test_utils import TestClient, TestServer

from tex_mcp_web.comments import (
    STORE_VERSION,
    ResolvedSource,
    SourceRangeAnchor,
    SourceSelector,
    SuggestedEdit,
    pdf_digest,
)
from tex_mcp_web.config import Config, load_config
from tex_mcp_web.compiler import CompileResult
from tex_mcp_web.server import TexMcpWebServer
from tex_mcp_web.shared.calls import Calls
from tex_mcp_web.tool import TOOL
from tests.links import symlink


# The plugin's monitor finds its session with POSIX ps and signals; on Windows there is
# none, and the agent runs the waiter itself.
needs_posix_monitor = pytest.mark.skipif(os.name == "nt", reason="the plugin monitor needs POSIX ps and signals")


@pytest.fixture
def project(tmp_path: Path) -> Path:
    main = tmp_path / "paper.tex"
    main.write_text(
        "\\documentclass{article}\n"
        "\\begin{document}\n"
        "\\section{Introduction}\n"
        "\\label{sec:intro}\n"
        "Some prose with \\cite{ref1}.\n"
        "\\section{Methods}\n"
        "\\label{sec:methods}\n"
        "Some methods.\n"
        "\\end{document}\n"
    , encoding="utf-8", newline="")
    (tmp_path / ".tex-mcp-web.yaml").write_text(
        "main: paper.tex\n"
    , encoding="utf-8", newline="")
    return tmp_path


@pytest.fixture
async def client(project: Path):
    cfg = Config(main="paper.tex", config_path=project / ".tex-mcp-web.yaml")
    server = TexMcpWebServer(cfg)
    # Trigger a structure parse without compiling
    from tex_mcp_web.structure import parse_structure
    server.structure = parse_structure(project)
    test_server = TestServer(server.app)
    test_client = TestClient(test_server)
    await test_client.start_server()
    try:
        yield test_client, server
    finally:
        await test_client.close()


async def test_the_page_is_told_of_a_newer_release_and_updates_the_install(client, monkeypatch):
    """GET /update names the version running, the one on disk and the newest release, which
    is not asked for when the config says so. POST /update runs the update once, and its
    failure comes back in words."""
    from tex_mcp_web import __version__
    from tex_mcp_web.shared.update import UpdateError

    test_client, server = client
    update = server.update
    asked = []

    async def newest():
        asked.append(True)
        return "99.0.0", None

    monkeypatch.setattr(update, "news", newest)
    monkeypatch.setattr(update, "way", lambda: "checkout")
    told = await (await test_client.get("/update")).json()
    assert told == {"version": __version__, "on_disk": __version__, "latest": "99.0.0", "ahead": None, "self_update": True,
                    "restarts": False}
    server.config.update_check = False
    monkeypatch.setattr(update, "way", lambda: None)
    told = await (await test_client.get("/update")).json()
    assert (told["latest"], told["self_update"], len(asked)) == (None, False, 1)

    async def updated():
        return "99.0.0"

    monkeypatch.setattr(update, "run", updated)
    done = await test_client.post("/update")
    assert done.status == 200 and await done.json() == {"on_disk": "99.0.0"}

    async def failed():
        raise UpdateError("fatal: Not possible to fast-forward")

    monkeypatch.setattr(update, "run", failed)
    done = await test_client.post("/update")
    assert done.status == 500 and (await done.json())["error"] == "fatal: Not possible to fast-forward"


def test_loading_the_package_writes_nothing_to_stdout():
    """The MCP server speaks to the agent over stdout, so loading the package must print
    nothing there. PyMuPDF from 1.28.2 prints a warning there when loaded by its old name."""
    import subprocess
    import sys

    modules = ("tex_mcp_web.server", "tex_mcp_web.mcp_server", "tex_mcp_web.imaging", "tex_mcp_web.compiler")
    loaded = subprocess.run([sys.executable, "-c", "import " + ", ".join(modules)], capture_output=True,
                            text=True, cwd=Path(__file__).parents[1], check=True)
    assert loaded.stdout == ""


@pytest.mark.asyncio
async def test_paper_endpoint_returns_structure(client):
    tc, _ = client
    resp = await tc.get("/paper")
    assert resp.status == 200
    data = await resp.json()
    titles = {s["title"] for s in data["sections"]}
    assert {"Introduction", "Methods"} <= titles
    # v0.5.0: labels/citations/inputs are no longer exposed; the agent
    # greps for them. Only sections come back.
    assert "labels" not in data
    assert "citations" not in data
    assert "inputs" not in data
    # Sections carry the label they're attached to.
    methods = next(s for s in data["sections"] if s["title"] == "Methods")
    assert methods["label"] == "sec:methods"


@pytest.mark.asyncio
async def test_file_change_broadcasts_without_compiling(project):
    server = TexMcpWebServer(
        Config(main="paper.tex", config_path=project / ".tex-mcp-web.yaml")
    )
    server.do_compile = AsyncMock()
    server.broadcast = AsyncMock()

    await server.on_file_change(str(project / "paper.tex"))
    server.do_compile.assert_not_awaited()
    change = server.broadcast.await_args.args[0]
    assert change["type"] == "source_changed"
    assert change["path"] == "paper.tex"
    assert len(change["revision"]) == 64


@pytest.mark.asyncio
async def test_a_changed_source_is_ahead_of_the_pdf_unless_the_last_build_read_it_as_it_is(project):
    """The top bar says a source changed when the PDF lacks the change. The watcher says a
    file changed once its changes settle, which may be after the build that read the change
    began, or ended: a file the last build to begin read as it is now is no change for the PDF.
    A new file is one. While a build runs, the build says as it ends."""
    server = TexMcpWebServer(Config(main="paper.tex", config_path=project / ".tex-mcp-web.yaml"))
    server.broadcast = AsyncMock()
    paper = project / "paper.tex"

    async def ahead(path: Path) -> bool:
        await server.on_file_change(str(path))
        return next(call.args[0]["ahead"] for call in reversed(server.broadcast.await_args_list)
                    if call.args[0]["type"] == "source_changed")

    assert await ahead(paper) is True
    server._compile_marks = server._source_marks()
    assert await ahead(paper) is False
    paper.write_text(paper.read_text(encoding="utf-8") + "% more\n", encoding="utf-8")
    assert await ahead(paper) is True
    (project / "extra.tex").write_text("Extra.\n", encoding="utf-8")
    assert await ahead(project / "extra.tex") is True
    server.compiling = True
    assert await ahead(paper) is False


@pytest.mark.asyncio
async def test_config_edit_applies_without_restart(project):
    from tex_mcp_web.watcher import Watcher

    config_path = project / ".tex-mcp-web.yaml"
    server = TexMcpWebServer(Config(main="paper.tex", config_path=config_path))
    server.watcher = Watcher(project, ["*.tex"], [], AsyncMock(), roots=[])
    server.do_compile = AsyncMock()
    server.broadcast = AsyncMock()

    config_path.write_text("main: paper.tex\nwatch:\n- '*.tex'\n- 'notes/*.md'\n", encoding="utf-8", newline="")
    await server.on_file_change(str(config_path))

    assert server.config.watch == ["*.tex", "notes/*.md"]
    assert server.watcher.watch_patterns == ["*.tex", "notes/*.md"]
    assert server.broadcast.await_args.args[0] == {"type": "config_reloaded"}
    server.do_compile.assert_not_awaited()


@pytest.mark.asyncio
async def test_config_edit_to_main_compiles_the_new_paper(project):
    config_path = project / ".tex-mcp-web.yaml"
    server = TexMcpWebServer(Config(main="paper.tex", config_path=config_path))
    server.do_compile = AsyncMock()
    server.broadcast = AsyncMock()

    (project / "other.tex").write_text("\\documentclass{article}\n\\begin{document}x\\end{document}\n", encoding="utf-8", newline="")
    config_path.write_text("main: other.tex\n", encoding="utf-8", newline="")
    await server.on_file_change(str(config_path))

    assert server.main_file == project / "other.tex"
    server.do_compile.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["main: paper.tex\nport: 9000\n", "main: paper.tex\ndir: sub\n", "main: [\n"])
async def test_config_edit_the_server_cannot_take_is_reported(project, text):
    (project / "sub").mkdir()
    config_path = project / ".tex-mcp-web.yaml"
    server = TexMcpWebServer(Config(main="paper.tex", config_path=config_path))
    server.do_compile = AsyncMock()
    server.broadcast = AsyncMock()

    config_path.write_text(text, encoding="utf-8", newline="")
    await server.on_file_change(str(config_path))

    assert server.broadcast.await_args.args[0]["type"] == "config_error"
    assert (server.config.port, server.config.dir) == (8765, None)
    server.do_compile.assert_not_awaited()


@pytest.mark.asyncio
async def test_manual_compile_runs(client):
    tc, server = client
    result = CompileResult(success=False)
    server.do_compile = AsyncMock(return_value=result)

    resp = await tc.post("/compile")

    assert resp.status == 200
    server.do_compile.assert_awaited_once()


@pytest.mark.asyncio
async def test_root_serves_the_viewer(client):
    tc, server = client
    html = await (await tc.get("/")).text()
    assert [f'data-view="{view}"' in html for view in ("pdf", "source", "split")] == [True] * 3
    # The page names its files under the tag of their newest change, so a browser that
    # cached the old ones fetches the new ones, and the files under any tag are the same.
    tag = server.static_tag()
    assert f'"static/{tag}/style.css"' in html and f'"static/{tag}/viewer.js"' in html
    assert f'"static/{tag}/ace/ace.js?v=1.44.0"' in html
    tagged = await tc.get(f"/static/{tag}/style.css")
    assert tagged.status == 200 and "immutable" in tagged.headers["Cache-Control"]
    assert await tagged.text() == await (await tc.get("/static/style.css")).text()
    assert (await tc.get(f"/static/{tag}/../server.py")).status == 404
    # The files the review pages share are named and served under the same tag.
    assert f'"static/{tag}/shared/look.css"' in html and f'"static/{tag}/shared/look-early.js"' in html
    shared = await tc.get(f"/static/{tag}/shared/settings.js")
    assert shared.status == 200 and "export function createSettings" in await shared.text()


def test_any_change_to_a_file_the_page_loads_moves_the_static_tag(tmp_path, monkeypatch):
    """A browser keeps for good what it got under a tag, so the tag moves with every change: in a
    folder below too, within one second, to an older time, and as a file comes or goes."""
    from tex_mcp_web import server as server_module

    for name in ("viewer.js", "shared/look.css", "page/places.js", "katex/fonts/a.woff2"):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text("", encoding="utf-8")
        os.utime(tmp_path / name, (3000, 3000))
    monkeypatch.setattr(server_module, "STATIC_DIR", tmp_path)
    tags = [TexMcpWebServer.static_tag()]
    assert TexMcpWebServer.static_tag() == tags[0] and re.fullmatch(r"v\d+", tags[0])
    for change in (lambda: os.utime(tmp_path / "shared" / "look.css", ns=(3000 * 10**9, 3000 * 10**9 + 1000)),
                   lambda: os.utime(tmp_path / "page" / "places.js", (2000, 2000)),
                   lambda: os.utime(tmp_path / "katex" / "fonts" / "a.woff2", (4000, 4000)),
                   lambda: (tmp_path / "page" / "new.js").write_text("", encoding="utf-8"),
                   lambda: (tmp_path / "viewer.js").unlink()):
        change()
        tags.append(TexMcpWebServer.static_tag())
    assert len(set(tags)) == len(tags)


@pytest.mark.asyncio
async def test_a_browser_keeps_a_file_only_under_the_tag_of_the_files_as_they_are(client, tmp_path, monkeypatch):
    """A page loaded before an update asks for files under the old tag and gets the new ones,
    which it must not keep under it."""
    from tex_mcp_web import server as server_module

    static = tmp_path / "static"
    static.mkdir()
    (static / "a.js").write_text("one", encoding="utf-8")
    monkeypatch.setattr(server_module, "STATIC_DIR", static)
    tc, server = client
    tag = server.static_tag()
    kept = await tc.get(f"/static/{tag}/a.js")
    assert "immutable" in kept.headers["Cache-Control"] and await kept.text() == "one"
    (static / "a.js").write_text("three", encoding="utf-8")
    for encoding in ("gzip", "identity"):
        for path in (f"{tag}/a.js", "a.js"):
            late = await tc.get(f"/static/{path}", headers={"Accept-Encoding": encoding})
            assert late.headers["Cache-Control"] == "no-cache" and await late.text() == "three"
            assert late.headers.get("Content-Encoding") == ("gzip" if encoding == "gzip" else None)
            # Asked again with what it was given, the server says nothing changed.
            again = await tc.get(f"/static/{path}", headers={"Accept-Encoding": encoding,
                                                             "If-None-Match": late.headers["ETag"]})
            assert again.status == 304 and await again.read() == b""


@pytest.mark.asyncio
async def test_a_long_answer_is_sent_compressed_to_a_client_that_takes_it(client):
    from tex_mcp_web.comments import PaperAnchor

    tc, server = client
    for index in range(30):
        server.comments.add(PaperAnchor(), f"Comment {index}: " + "say it more plainly. " * 10)
    packed = await tc.get("/comments", headers={"Accept-Encoding": "gzip"})
    plain = await tc.get("/comments", headers={"Accept-Encoding": "identity"})
    assert packed.headers["Content-Encoding"] == "gzip" and "Content-Encoding" not in plain.headers
    assert await packed.json() == await plain.json()
    assert int(packed.headers["Content-Length"]) * 4 < int(plain.headers["Content-Length"])


@pytest.mark.asyncio
async def test_the_page_has_the_project_logo_as_its_icon(client):
    """The page names its icon, so a browser asks for no /favicon.ico that is not there."""
    tc, server = client
    html = await (await tc.get("/")).text()
    assert f'<link rel="icon" type="image/png" href="static/{server.static_tag()}/favicon.png">' in html
    icon = await tc.get(f"/static/{server.static_tag()}/favicon.png")
    assert icon.status == 200 and icon.content_type == "image/png"
    assert (await icon.read()).startswith(b"\x89PNG\r\n\x1a\n")


@pytest.mark.asyncio
async def test_source_api_lists_and_reads_watched_files(client, project):
    tc, server = client
    (project / "references.bib").write_text("@book{x}\n", encoding="utf-8", newline="")
    (project / "notes.tmp").write_text("not watched\n", encoding="utf-8", newline="")
    (project / "ignored.tex").write_text("private draft\n", encoding="utf-8", newline="")
    server.config.ignore = ["ignored.tex"]

    listed = await (await tc.get("/sources")).json()
    assert listed == {"main_file": "paper.tex", "files": ["paper.tex", "references.bib"]}

    response = await tc.get("/source", params={"path": "paper.tex"})
    assert response.status == 200
    source = await response.json()
    assert source["path"] == "paper.tex"
    assert source["text"] == (project / "paper.tex").read_text(encoding="utf-8")
    assert len(source["revision"]) == 64
    assert response.headers["Cache-Control"] == "no-store"


@pytest.mark.asyncio
async def test_source_save_requires_current_revision(client, project):
    tc, _ = client
    path = project / "paper.tex"
    path.chmod(0o640)
    opened = await (await tc.get("/source", params={"path": "paper.tex"})).json()
    edited = opened["text"].replace("Some methods.", "Revised methods.")

    response = await tc.put(
        "/source",
        params={"path": "paper.tex"},
        json={"text": edited, "revision": opened["revision"]},
    )
    assert response.status == 200
    saved = await response.json()
    assert path.read_text(encoding="utf-8") == edited
    assert saved["revision"] != opened["revision"]
    assert os.name == "nt" or path.stat().st_mode & 0o777 == 0o640  # Windows keeps no mode bits

    path.write_text("external edit\n", encoding="utf-8", newline="")
    stale = await tc.put(
        "/source",
        params={"path": "paper.tex"},
        json={"text": "browser overwrite\n", "revision": saved["revision"]},
    )
    assert stale.status == 409
    assert (await stale.json())["error"] == "source changed after it was opened"
    assert path.read_text(encoding="utf-8") == "external edit\n"


@pytest.mark.asyncio
async def test_source_api_rejects_outside_ignored_and_non_utf8_files(client, project):
    tc, server = client
    outside = project.parent / "outside.tex"
    outside.write_text("outside\n", encoding="utf-8", newline="")
    symlink(project / "outside-link.tex", outside)
    (project / "ignored.tex").write_text("ignored\n", encoding="utf-8", newline="")
    (project / "binary.tex").write_bytes(b"\xff")
    server.config.ignore = ["ignored.tex"]

    assert (await tc.get("/source", params={"path": "../outside.tex"})).status == 400
    assert (await tc.get("/source", params={"path": "outside-link.tex"})).status == 403
    assert (await tc.get("/source", params={"path": "ignored.tex"})).status == 403
    assert (await tc.get("/source", params={"path": "missing.tex"})).status == 404
    assert (await tc.get("/source", params={"path": "binary.tex"})).status == 415


@pytest.mark.asyncio
async def test_overlapping_compile_requests_share_one_build(project, monkeypatch):
    cfg = Config(main="paper.tex", config_path=project / ".tex-mcp-web.yaml")
    server = TexMcpWebServer(cfg)
    release = asyncio.Event()
    calls = 0

    async def fake_compile_tex(*args, **kwargs):
        nonlocal calls
        calls += 1
        await release.wait()
        return CompileResult(success=False)

    monkeypatch.setattr("tex_mcp_web.server.compile_tex", fake_compile_tex)
    first = asyncio.create_task(server.do_compile())
    await asyncio.sleep(0)
    second = asyncio.create_task(server.do_compile())
    await asyncio.sleep(0)
    release.set()
    first_result, second_result = await asyncio.gather(first, second)

    assert calls == 1
    assert first_result is second_result


@pytest.mark.asyncio
async def test_a_request_after_a_source_changed_gets_the_build_that_follows(project, monkeypatch):
    """A build reads the sources as it goes, so one that began before a source changed may
    have read the old words. A request made after the change is answered by one build that
    follows, which the requests after it share; one made while the sources are as the build
    found them is answered by that build. The page hears which, and, as a build ends,
    whether a source changed meanwhile that no build follows to take."""
    server = TexMcpWebServer(Config(main="paper.tex", config_path=project / ".tex-mcp-web.yaml"))
    gates: list[asyncio.Event] = []
    said: list[dict] = []

    async def fake_compile_tex(*args, **kwargs):
        gate = asyncio.Event()
        gates.append(gate)
        await gate.wait()
        return CompileResult(success=True, duration_seconds=float(len(gates)))

    async def broadcast(message: dict) -> None:
        said.append(message)

    async def settle() -> None:
        for _ in range(5):
            await asyncio.sleep(0)

    monkeypatch.setattr("tex_mcp_web.server.compile_tex", fake_compile_tex)
    server.broadcast = broadcast
    paper = project / "paper.tex"
    first = asyncio.create_task(server.do_compile())
    await settle()
    unchanged = asyncio.create_task(server.do_compile())
    await settle()
    paper.write_text(paper.read_text(encoding="utf-8") + "More.\n", encoding="utf-8", newline="")
    changed = [asyncio.create_task(server.do_compile()) for _ in range(2)]
    await settle()
    gates[0].set()
    first_result = await first
    assert await unchanged is first_result
    await settle()
    assert len(gates) == 2
    gates[1].set()
    followed = await asyncio.gather(*changed)

    assert followed[0] is followed[1] is not first_result and followed[0].duration_seconds == 2.0
    assert [m["follows"] for m in said if m["type"] == "compile_requested"] == [False, True, True]
    assert [m["sources_ahead"] for m in said if m["type"] == "compiled"] == [False, False]

    # A source saved while a build runs, with no request after it, is named as the build ends.
    said.clear()
    third = asyncio.create_task(server.do_compile())
    await settle()
    paper.write_text(paper.read_text(encoding="utf-8") + "Even more.\n", encoding="utf-8", newline="")
    gates[2].set()
    await third
    assert len(gates) == 3
    assert [m["sources_ahead"] for m in said if m["type"] == "compiled"] == [True]


@pytest.mark.asyncio
async def test_a_section_comment_keeps_to_the_heading_it_was_made_on(client_with_pdf, project):
    """Headings can share a title. The Sections tab names the heading pressed, the
    comment keeps to it through lines added above, and the title alone is refused."""
    from tex_mcp_web.server import resolve_section_to_source
    from tex_mcp_web.structure import parse_structure

    tc, server = client_with_pdf
    body = ("\\section{Methods}\n\\subsection{Setup}\nFirst.\n"
            "\\section{Experiments}\n\\subsection{Setup}\nSecond.\n")
    (project / "paper.tex").write_text(body, encoding="utf-8", newline="")
    server.structure = parse_structure(project)

    def where(comment):
        return {key: comment["resolved_source"][key] for key in ("file", "line_start", "line_end")}

    resp = await tc.post("/comments", json={"anchor": {"kind": "section", "title": "Setup", "label": None},
                                            "text": "which setup", "heading": {"file": "paper.tex", "line": 5}})
    assert resp.status == 201
    made = await resp.json()
    assert where(made) == {"file": "paper.tex", "line_start": 5, "line_end": 6}

    (project / "paper.tex").write_text("% one\n% two\n" + body, encoding="utf-8", newline="")
    server.structure = parse_structure(project)
    server.comments.refresh_anchors(
        project, server.last_result.output_file,
        sections_resolver=lambda title, label, near: resolve_section_to_source(
            server.structure, project, title, label, near))
    assert where((await (await tc.get(f"/comments/{made['id']}")).json())) == {
        "file": "paper.tex", "line_start": 7, "line_end": 8}

    resp = await tc.post("/comments", json={"anchor": {"kind": "section", "title": "Setup"}, "text": "which"})
    assert resp.status == 409
    assert "2 headings are titled 'Setup'" in (await resp.json())["error"]
    resp = await tc.post("/goto", json={"section": "Setup"})
    assert resp.status == 409


@pytest.mark.asyncio
async def test_the_pdf_downloads_named_as_overleaf_names_it(client_with_pdf, project):
    """Download PDF names the file after the Overleaf project, every character but a
    letter or a digit turned to _, and keeps the PDF's own name without a project."""
    from types import SimpleNamespace

    tc, server = client_with_pdf
    resp = await tc.get("/pdf/download")
    assert resp.status == 200
    assert resp.headers["Content-Disposition"] == "attachment; filename=\"paper.pdf\"; filename*=UTF-8''paper.pdf"
    assert await resp.read() == (project / "paper.pdf").read_bytes()

    server.overleaf_live = SimpleNamespace(project_name="논문 v2: Final")
    try:
        resp = await tc.get("/pdf/download")
    finally:
        server.overleaf_live = None
    assert resp.headers["Content-Disposition"] == (
        "attachment; filename=\"___v2__Final.pdf\"; "
        "filename*=UTF-8''%EB%85%BC%EB%AC%B8_v2__Final.pdf")


@pytest.mark.asyncio
async def test_the_pdf_is_sent_again_only_when_the_file_changed(client_with_pdf, project):
    """The browser keeps the PDF and asks each time, since a build writes over the file."""
    tc, server = client_with_pdf
    server.pdf_digest = pdf_digest(project / "paper.pdf")
    first = await tc.get("/pdf", params={"v": server.pdf_digest})
    assert first.status == 200 and first.headers["Cache-Control"] == "private, no-cache"
    known = {"If-None-Match": first.headers["ETag"]}
    assert (await tc.get("/pdf", params={"v": server.pdf_digest}, headers=known)).status == 304
    # Written over in place, at the same size, it is another PDF under the same address.
    (project / "paper.pdf").write_bytes((await first.read())[::-1])
    again = await tc.get("/pdf", params={"v": server.pdf_digest}, headers=known)
    assert again.status == 200 and await again.read() == (await first.read())[::-1]


@pytest.mark.asyncio
async def test_the_page_names_the_pdf_ahead_only_to_a_browser_that_uses_it(client_with_pdf, project):
    """The PDF and the viewer's engine come while the scripts load, in Chrome. Safari would fetch
    both a second time, and so would Chrome on an iPad, which is Safari's engine."""
    tc, server = client_with_pdf
    server.pdf_digest = pdf_digest(project / "paper.pdf")
    webkit = "Mozilla/5.0 ({}) AppleWebKit/{} (KHTML, like Gecko) {} Safari/{}"
    chrome = webkit.format("X11; Linux x86_64", "537.36", "Chrome/143.0.0.0", "537.36")
    others = [webkit.format("Macintosh; Intel Mac OS X 10_15_7", "605.1.15", "Version/26.0", "605.1.15"),
              webkit.format("iPad; CPU OS 26_0 like Mac OS X", "605.1.15", "CriOS/143.0.0.0 Mobile/15E148", "604.1")]

    async def ahead(agent):
        page = await (await tc.get("/", headers={"User-Agent": agent})).text()
        return re.findall(r"""<link rel="preload" as="fetch" crossorigin href='([^']+)'>""", page)

    engine = f"static/{server.static_tag()}/embedpdf/pdfium.wasm"
    assert await ahead(chrome) == [engine, f"pdf?v={server.pdf_digest}"]
    assert [await ahead(agent) for agent in others] == [[], []]
    server.pdf_digest = None
    assert await ahead(chrome) == [engine]


@pytest.mark.asyncio
async def test_the_server_answers_while_a_builds_synctex_record_is_read(client_with_pdf, project, monkeypatch):
    from tex_mcp_web import server as server_module

    tc, server = client_with_pdf
    (project / "paper.synctex.gz").write_bytes(b"")
    reading, read = threading.Event(), threading.Event()

    def parse(path):
        reading.set()
        assert read.wait(10), "the server answered nothing while the record was read"
        return None

    async def build(main_file, compiler, work_dir):
        return CompileResult(success=True, output_file=project / "paper.pdf")

    monkeypatch.setattr(server_module, "parse_synctex", parse)
    monkeypatch.setattr(server_module, "compile_tex", build)
    building = asyncio.create_task(server.do_compile())
    while not reading.is_set():
        await asyncio.sleep(0.01)
    assert (await tc.get("/paper")).status == 200
    read.set()
    assert (await building).success


@pytest.mark.asyncio
async def test_a_page_hears_of_a_builds_pdf_before_the_server_has_read_it(client_with_pdf, project, monkeypatch):
    """What the server reads from a new PDF takes about as long as a page takes to fetch it. A
    build that failed made none."""
    from tex_mcp_web import server as server_module

    tc, server = client_with_pdf
    said = []
    digest = pdf_digest(project / "paper.pdf")
    # The PDF of an earlier session's build shows until the server has read the new one.
    server._earlier_pdf, server.pdf_digest = b"earlier", "0" * 64

    async def broadcast(message):
        said.append((message["type"], message.get("pdf_digest"), server.compiling))
        if message["type"] == "built":
            assert await (await tc.get("/pdf", params={"v": digest})).read() == (project / "paper.pdf").read_bytes()
            assert await (await tc.get("/pdf", params={"v": server.pdf_digest})).read() == b"earlier"

    server.broadcast = broadcast
    result = CompileResult(success=True, output_file=project / "paper.pdf")

    async def build(main_file, compiler, work_dir):
        return result

    monkeypatch.setattr(server_module, "compile_tex", build)
    await server.do_compile()
    assert said == [("compiling", None, True), ("built", digest, True), ("compiling", None, False), ("compiled", digest, False)]
    said.clear()
    result = CompileResult(success=False)
    await server.do_compile()
    assert [kind for kind, *_ in said] == ["compiling", "compiling", "compiled"]
    # Had the server failed to read the PDF built before, the earlier one would still be shown.
    server._earlier_pdf = b"earlier"
    assert await (await tc.get("/pdf", params={"v": digest})).read() == b"earlier"


async def _source_suggestion(
    tc,
    server,
    project,
    *,
    old: str = "Some prose with \\cite{ref1}.",
    new: str = "Clear prose with \\cite{ref1}.",
    anchor: dict | None = None,
) -> dict:
    """A reviewer's comment with the wording the agent proposed for it."""
    from tex_mcp_web.server import derive_suggestion

    response = await tc.post(
        "/comments",
        json={
            "anchor": anchor or {
                "kind": "source_range",
                "file": "paper.tex",
                "line_start": 5,
                "line_end": 5,
            },
            "text": "Use the suggested wording.",
        },
    )
    assert response.status == 201
    asked = await response.json()
    server.comments.suggest(
        asked["id"], asked["updated"], "Reworded.",
        lambda current: derive_suggestion(project, current.resolved_source, [(old, new)]))
    return await (await tc.get(f"/comments/{asked['id']}")).json()


@pytest.mark.asyncio
async def test_apply_source_suggestion_replaces_only_anchor_and_keeps_comment_open(
    client, project
):
    tc, server = client
    path = project / "paper.tex"
    path.chmod(0o640)
    before = path.read_text(encoding="utf-8")
    comment = await _source_suggestion(tc, server, project)
    server.do_compile = AsyncMock()

    response = await tc.post(
        f"/comments/{comment['id']}/apply-suggestion",
        json={"updated": comment["updated"]},
    )

    assert response.status == 200
    applied = await response.json()
    assert path.read_text(encoding="utf-8") == before.replace(
        "Some prose with \\cite{ref1}.", "Clear prose with \\cite{ref1}.", 1
    )
    assert os.name == "nt" or path.stat().st_mode & 0o777 == 0o640  # Windows keeps no mode bits
    assert applied["status"] == "open"
    # Applying takes the proposal off the thread: it is in the file now, and the entry
    # it leaves says where.
    assert "suggestion" not in applied
    assert applied["thread"][-1]["author"] == "human"
    assert applied["thread"][-1]["edits"] == ["paper.tex:5-5"]
    assert applied["resolved_source"] == {
        "file": "paper.tex",
        "line_start": 5,
        "line_end": 5,
        "column_start": 0,
        "column_end": 29,
    }
    server.comments.refresh_source_anchors(project)
    stored = server.comments.get(comment["id"])
    assert stored is not None
    assert stored.status == "open"
    assert not stored.stale
    server.do_compile.assert_not_awaited()


@pytest.mark.asyncio
async def test_apply_source_suggestion_rejects_stale_thread(client, project):
    tc, server = client
    path = project / "paper.tex"
    before = path.read_text(encoding="utf-8")
    comment = await _source_suggestion(tc, server, project)
    server.comments.reply(comment["id"], "The thread moved on.", author="human")

    response = await tc.post(
        f"/comments/{comment['id']}/apply-suggestion",
        json={"updated": comment["updated"]},
    )

    assert response.status == 409
    assert "stale thread" in (await response.json())["error"]
    assert path.read_text(encoding="utf-8") == before


@pytest.mark.asyncio
async def test_apply_source_suggestion_rechecks_changed_source(client, project):
    tc, server = client
    path = project / "paper.tex"
    comment = await _source_suggestion(tc, server, project)
    changed = path.read_text(encoding="utf-8").replace("Some prose", "Other prose", 1)
    path.write_text(changed, encoding="utf-8", newline="")

    response = await tc.post(
        f"/comments/{comment['id']}/apply-suggestion",
        json={"updated": comment["updated"]},
    )

    assert response.status == 409
    # What guards the apply is the text the proposal names, not a flag about the anchor.
    assert "not found in the source" in (await response.json())["error"]
    assert path.read_text(encoding="utf-8") == changed


@pytest.mark.asyncio
async def test_apply_refuses_a_comment_with_nothing_to_apply(client, project):
    tc, _ = client
    path = project / "paper.tex"
    before = path.read_text(encoding="utf-8")
    plain = await (await tc.post("/comments", json={
        "anchor": {"kind": "source_range", "file": "paper.tex",
                   "line_start": 5, "line_end": 5},
        "text": "just a remark"})).json()

    response = await tc.post(
        f"/comments/{plain['id']}/apply-suggestion",
        json={"updated": plain["updated"]},
    )

    assert response.status == 409
    assert "has no suggestion" in (await response.json())["error"]
    assert path.read_text(encoding="utf-8") == before


@pytest.mark.asyncio
async def test_apply_source_suggestion_refuses_an_ambiguous_piece(client, project):
    """A piece that appears twice is refused with the lines it was found on, so the quote
    can be extended on purpose."""
    tc, server = client
    path = project / "paper.tex"
    comment = await _source_suggestion(tc, server, project, old="Some prose with \\cite{ref1}.",
                                       new="Replacement.")
    path.write_text(path.read_text(encoding="utf-8") + "Some prose with \\cite{ref1}.\n",
                    encoding="utf-8", newline="")
    before = path.read_text(encoding="utf-8")

    response = await tc.post(
        f"/comments/{comment['id']}/apply-suggestion",
        json={"updated": comment["updated"]},
    )

    assert response.status == 409
    error = (await response.json())["error"]
    assert "occurs 2 times, on lines 5, 10" in error
    assert path.read_text(encoding="utf-8") == before


@pytest.mark.asyncio
async def test_a_proposal_may_reach_past_what_the_reviewer_underlined(client, project):
    """A reviewer underlines a phrase to point at something, and what they ask for is
    regularly wider than the phrase. The proposal stays on their thread and edits what it
    has to; the thread is the only place it can live."""
    tc, server = client
    path = project / "paper.tex"
    pointed = await (await tc.post("/comments", json={
        "anchor": {"kind": "source_range", "file": "paper.tex", "line_start": 3,
                   "line_end": 3, "column_start": 9, "column_end": 21},
        "text": "split this section up"})).json()
    assert pointed["resolved_source"]["column_end"] - pointed["resolved_source"]["column_start"] == 12

    from tex_mcp_web.server import derive_suggestion
    proposed = server.comments.suggest(
        pointed["id"], pointed["updated"], "rewrote the section and the prose under it",
        lambda current: derive_suggestion(project, current.resolved_source, [
            ("\\section{Introduction}", "\\section{Overview}"),
            ("Some prose with", "Rewritten prose with"),   # outside the underline
        ]),
    )
    assert proposed.suggestion.file == "paper.tex" and len(proposed.suggestion.changes) == 2

    response = await tc.post(
        f"/comments/{pointed['id']}/apply-suggestion", json={"updated": proposed.updated})
    assert response.status == 200
    rewritten = path.read_text(encoding="utf-8")
    assert "\\section{Overview}" in rewritten and "Rewritten prose with" in rewritten
    # The reviewer's own comment is still attached to what they underlined.
    kept = server.comments.get(pointed["id"])
    assert not kept.stale and kept.suggestion is None
    assert kept.source_selector.exact == "\\section{Overview}"


@pytest.mark.asyncio
async def test_an_agent_may_propose_removing_text(client, project):
    """Deleting a sentence on purpose is what a reviewer sometimes asks for, and the agent
    says so in the reply beside it."""
    tc, server = client
    from tex_mcp_web.server import derive_suggestion
    asked = await (await tc.post("/comments", json={
        "anchor": {"kind": "source_range", "file": "paper.tex", "line_start": 5, "line_end": 5},
        "text": "이 인용은 빼주세요"})).json()
    proposed = server.comments.suggest(
        asked["id"], asked["updated"], "인용을 지웠습니다",
        lambda current: derive_suggestion(project, current.resolved_source, [(" with \\cite{ref1}", "")]))
    response = await tc.post(f"/comments/{asked['id']}/apply-suggestion",
                             json={"updated": proposed.updated})
    assert response.status == 200
    assert "Some prose." in (project / "paper.tex").read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_two_pieces_touching_one_anchor_carry_it_across_together(client, project):
    """One piece swallows what the reviewer underlined and another sits inside it. The
    anchor has to come out pointing at the text that replaced both."""
    tc, server = client
    from tex_mcp_web.server import derive_suggestion

    pointed = await (await tc.post("/comments", json={
        "anchor": {"kind": "source_range", "file": "paper.tex", "line_start": 5,
                   "line_end": 5, "column_start": 5, "column_end": 10},
        "text": "이 부분"})).json()
    assert pointed["source_selector"]["exact"] == "prose"

    proposed = server.comments.suggest(
        pointed["id"], pointed["updated"], "두 군데를 한 번에",
        lambda current: derive_suggestion(project, current.resolved_source, [
            ("Some prose with", "Clearer prose citing"),   # swallows the underline
            ("\\section{Methods}", "\\section{Approach}"),  # further down the file
        ]))
    assert len(proposed.suggestion.changes) == 2

    response = await tc.post(f"/comments/{pointed['id']}/apply-suggestion",
                             json={"updated": proposed.updated})
    assert response.status == 200
    kept = server.comments.get(pointed["id"])
    assert not kept.stale
    assert kept.source_selector.exact == "Clearer prose citing"


@pytest.mark.asyncio
async def test_a_thread_whose_anchor_came_loose_can_still_be_proposed_on(client, project):
    """A comment whose words are not found goes stale, which is when a proposal is most
    needed, so a loose anchor cannot bar one: the pieces are found in the file, not in the
    range the comment was written against."""
    import shutil

    tc, server = client
    from tex_mcp_web.server import derive_suggestion

    pointed = await (await tc.post("/comments", json={
        "anchor": {"kind": "source_range", "file": "paper.tex", "line_start": 5,
                   "line_end": 5, "column_start": 0, "column_end": 10},
        "text": "이 표현 손봐줘"})).json()
    # Without the text it was made in, the comment is looked for by its words.
    shutil.rmtree(project / ".tex-mcp-web" / "anchor-texts")
    (project / "paper.tex").write_text(
        (project / "paper.tex").read_text(encoding="utf-8").replace("Some prose with", "Rewritten using"),
        encoding="utf-8", newline="")
    server.comments.refresh_source_anchors(project)
    loose = server.comments.get(pointed["id"])
    # The words after the selection changed too, so no unchanged text around it
    # can reattach it.
    assert loose.stale

    proposed = server.comments.suggest(
        loose.id, loose.updated, "현재 문구 기준으로 다시 제안합니다",
        lambda current: derive_suggestion(project, current.resolved_source, [("Rewritten", "Clearer")]))
    assert proposed.suggestion.changes == [("Rewritten", "Clearer")]

    response = await tc.post(f"/comments/{loose.id}/apply-suggestion",
                             json={"updated": proposed.updated})
    assert response.status == 200
    assert "Clearer using \\cite{ref1}." in (project / "paper.tex").read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_a_suggestion_needs_a_thread_the_reviewer_wrote_in(client, project):
    """The agent opening its own card and proposing on it is what put proposals beside
    the reviewer's threads instead of in them."""
    tc, server = client
    from tex_mcp_web.comments import SourceRangeAnchor
    from tex_mcp_web.server import derive_suggestion

    own = server.comments.add(
        SourceRangeAnchor(file="paper.tex", line_start=5, line_end=5),
        "I noticed this myself", author="agent",
        resolved_source=ResolvedSource(file="paper.tex", line_start=5, line_end=5))

    with pytest.raises(ValueError, match="the reviewer has written in"):
        server.comments.suggest(
            own.id, own.updated, "here is a fix",
            lambda current: derive_suggestion(project, current.resolved_source,
                                              [("Some prose", "Clear prose")]))

    server.comments.reply(own.id, "그래 고쳐줘", author="human")
    reread = server.comments.get(own.id)
    proposed = server.comments.suggest(
        reread.id, reread.updated, "here is a fix",
        lambda current: derive_suggestion(project, current.resolved_source, [("Some prose", "Clear prose")]))
    assert proposed.suggestion.changes == [("Some prose", "Clear prose")]


@pytest.mark.asyncio
@pytest.mark.parametrize("outside_path", ["../outside.tex", "outside-link.tex"])
async def test_apply_source_suggestion_rejects_source_outside_project(
    client, project, outside_path
):
    tc, server = client
    outside = project.parent / "outside.tex"
    outside.write_text("outside text\n", encoding="utf-8", newline="")
    if outside_path == "outside-link.tex":
        symlink(project / outside_path, outside)
    comment = server.comments.add(
        SourceRangeAnchor(file=outside_path, line_start=1, line_end=1),
        "Do not escape the project.",
        resolved_source=ResolvedSource(file=outside_path, line_start=1, line_end=1),
        source_selector=SourceSelector(exact="outside text", prefix="", suffix=""),
        suggestion=SuggestedEdit(file=outside_path,
                                 changes=[("outside text", "changed outside text")]),
    )

    response = await tc.post(
        f"/comments/{comment.id}/apply-suggestion",
        json={"updated": comment.updated},
    )

    assert response.status in {400, 403}
    assert outside.read_text(encoding="utf-8") == "outside text\n"


@pytest.mark.asyncio
async def test_apply_source_suggestion_is_single_use_under_concurrency(client, project):
    tc, server = client
    path = project / "paper.tex"
    comment = await _source_suggestion(tc, server, project)

    first, second = await asyncio.gather(
        tc.post(
            f"/comments/{comment['id']}/apply-suggestion",
            json={"updated": comment["updated"]},
        ),
        tc.post(
            f"/comments/{comment['id']}/apply-suggestion",
            json={"updated": comment["updated"]},
        ),
    )
    responses = [(first.status, await first.json()), (second.status, await second.json())]

    assert sorted(status for status, _ in responses) == [200, 409]
    rejected = next(body for status, body in responses if status == 409)
    # The thread moved when the winner wrote its entry, so the loser is refused by the
    # stamp it quoted rather than by a flag.
    assert "stale thread" in rejected["error"]
    assert path.read_text(encoding="utf-8").count("Clear prose with \\cite{ref1}.") == 1
    stored = await (await tc.get(f"/comments/{comment['id']}")).json()
    assert stored["status"] == "open"
    assert len(stored["thread"]) == 3

    duplicate = await tc.post(
        f"/comments/{comment['id']}/apply-suggestion",
        json={"updated": stored["updated"]},
    )
    assert duplicate.status == 409
    assert "has no suggestion" in (await duplicate.json())["error"]


@pytest.mark.asyncio
async def test_apply_source_suggestion_preserves_unicode_multiline_range(client, project):
    tc, server = client
    path = project / "paper.tex"
    text = (
        "\\documentclass{article}\n"
        "\\begin{document}\n"
        "앞 문장.\n"
        "첫 줄 😀 α\n"
        "둘째 줄 β\n"
        "뒤 문장.\n"
        "\\end{document}\n"
    )
    path.write_text(text, encoding="utf-8", newline="")
    old = "첫 줄 😀 α\n둘째 줄 β"
    new = "새 첫 줄 😀 γ\n새 둘째 줄 δ"
    comment = await _source_suggestion(
        tc,
        server,
        project,
        old=old,
        new=new,
        anchor={
            "kind": "source_range",
            "file": "paper.tex",
            "line_start": 4,
            "line_end": 5,
            "column_start": 0,
            "column_end": 6,
        },
    )

    response = await tc.post(
        f"/comments/{comment['id']}/apply-suggestion",
        json={"updated": comment["updated"]},
    )

    assert response.status == 200
    applied = await response.json()
    assert path.read_text(encoding="utf-8") == text.replace(old, new, 1)
    assert applied["status"] == "open"
    assert applied["resolved_source"] == {
        "file": "paper.tex",
        "line_start": 4,
        "line_end": 5,
        "column_start": 0,
        "column_end": 8,
    }


@pytest.mark.asyncio
async def test_create_paper_anchor_comment(client):
    tc, _ = client
    resp = await tc.post(
        "/comments",
        json={"anchor": {"kind": "paper"}, "text": "abstract is too long"},
    )
    assert resp.status == 201
    data = await resp.json()
    assert data["status"] == "open"
    assert data["anchor"] == {"kind": "paper"}
    assert data["thread"][0]["author"] == "human"
    assert data["thread"][0]["text"] == "abstract is too long"
    cid = data["id"]

    resp = await tc.get("/comments")
    listed = await resp.json()
    assert len(listed["comments"]) == 1
    assert listed["comments"][0]["id"] == cid


@pytest.mark.asyncio
async def test_create_section_anchor_resolves_to_source(client):
    tc, _ = client
    resp = await tc.post(
        "/comments",
        json={
            "anchor": {"kind": "section", "title": "Methods"},
            "text": "expand the methods section",
        },
    )
    assert resp.status == 201
    data = await resp.json()
    assert data["resolved_source"]["file"] == "paper.tex"
    assert data["resolved_source"]["line_start"] == 6  # \section{Methods} line


@pytest.mark.asyncio
async def test_create_source_range_anchor_captures_exact_selector(client):
    tc, _ = client
    resp = await tc.post(
        "/comments",
        json={
            "anchor": {"kind": "source_range", "file": "paper.tex", "line_start": 5, "line_end": 5},
            "text": "rephrase this citation",
        },
    )
    assert resp.status == 201
    data = await resp.json()
    assert data["source_selector"]["exact"] == "Some prose with \\cite{ref1}."
    assert "ref1" not in data["source_selector"]["prefix"]
    assert "ref1" not in data["source_selector"]["suffix"]


@pytest.mark.asyncio
async def test_resolving_stamps_the_comment_and_reopening_clears_it(client):
    tc, _ = client
    first = (await (await tc.post("/comments", json={"anchor": {"kind": "paper"}, "text": "a"})).json())["id"]
    second = (await (await tc.post("/comments", json={"anchor": {"kind": "paper"}, "text": "b"})).json())["id"]
    assert "resolved" not in await (await tc.get(f"/comments/{first}")).json()
    await tc.post(f"/comments/{first}/resolve", json={})
    await tc.post(f"/comments/{second}/resolve", json={})
    stamps = {c["id"]: c["resolved"] for c in (await (await tc.get("/comments?status=resolved")).json())["comments"]}
    assert stamps[first] <= stamps[second]
    await tc.post(f"/comments/{second}/reopen", json={})
    assert "resolved" not in await (await tc.get(f"/comments/{second}")).json()


@pytest.mark.asyncio
async def test_reopen_comment(client):
    tc, _ = client
    resp = await tc.post("/comments", json={"anchor": {"kind": "paper"}, "text": "x"})
    cid = (await resp.json())["id"]
    await tc.post(f"/comments/{cid}/resolve", json={})
    resp = await tc.post(f"/comments/{cid}/reopen", json={})
    assert resp.status == 200
    assert await resp.json() == {"id": cid, "status": "open"}
    stored = await (await tc.get(f"/comments/{cid}")).json()
    assert stored["status"] == "open"
    assert len(stored["thread"]) == 1  # reopening adds no entry
    assert (await tc.post("/comments/c-00000000/reopen", json={})).status == 404


@pytest.mark.asyncio
async def test_picked_comments_change_status_in_one_call(client):
    tc, _ = client
    ids = [(await (await tc.post("/comments", json={"anchor": {"kind": "paper"}, "text": t})).json())["id"]
           for t in ("a", "b", "c")]
    for status in ("resolved", "archived", "open"):
        resp = await tc.post("/comments/status", json={"ids": ids[:2], "status": status})
        assert resp.status == 200 and await resp.json() == {"ids": ids[:2], "status": status}
        stored = {c["id"]: c for c in (await (await tc.get("/comments")).json())["comments"]}
        assert [stored[cid]["status"] for cid in ids] == [status, status, "open"]
        assert [len(stored[cid]["thread"]) for cid in ids] == [1, 1, 1]  # a status change adds no entry
    resp = await tc.post("/comments/status", json={"ids": [ids[0], "c-00000000"], "status": "resolved"})
    assert resp.status == 404 and (await (await tc.get(f"/comments/{ids[0]}")).json())["status"] == "open"
    assert (await tc.post("/comments/status", json={"ids": ids, "status": "done"})).status == 400
    # An undo resolves a comment again at the moment it was resolved at before.
    earlier = "2026-11-13T09:49:00+00:00"
    resp = await tc.post("/comments/status", json={"ids": ids[:1], "status": "resolved", "resolved": {ids[0]: earlier}})
    assert resp.status == 200 and (await (await tc.get(f"/comments/{ids[0]}")).json())["resolved"] == earlier
    for wrong in ({ids[1]: earlier}, {ids[0]: "yesterday"}, [earlier]):
        resp = await tc.post("/comments/status", json={"ids": ids[:1], "status": "resolved", "resolved": wrong})
        assert resp.status == 400
    resp = await tc.post("/comments/status", json={"ids": ids[:1], "status": "open", "resolved": {ids[0]: earlier}})
    assert resp.status == 400


@pytest.mark.asyncio
async def test_resolve_comment(client):
    tc, _ = client
    # Create
    resp = await tc.post("/comments", json={"anchor": {"kind": "paper"}, "text": "x"})
    cid = (await resp.json())["id"]

    # Resolve
    resp = await tc.post(
        f"/comments/{cid}/resolve",
        json={"summary": "rewrote the abstract", "edits": ["paper.tex:1-10"]},
    )
    assert resp.status == 200
    data = await resp.json()
    assert data == {"id": cid, "status": "resolved"}
    stored = await (await tc.get(f"/comments/{cid}")).json()
    assert stored["thread"][-1]["author"] == "human"
    assert stored["thread"][-1]["edits"] == ["paper.tex:1-10"]


@pytest.mark.asyncio
async def test_editing_a_thread_entry_rewrites_it_in_place(client):
    tc, _ = client
    resp = await tc.post("/comments", json={"anchor": {"kind": "paper"}, "text": "chek this"})
    created = await resp.json()
    cid = created["id"]
    await tc.post(f"/comments/{cid}/reply", json={"text": "mine too"})

    resp = await tc.post(f"/comments/{cid}/edit", json={"index": 0, "text": "check this"})
    assert resp.status == 200
    saved = await resp.json()
    assert [entry["text"] for entry in saved["thread"]] == ["check this", "mine too"]
    assert saved["thread"][0]["at"] == created["thread"][0]["at"]

    assert (await tc.post(f"/comments/{cid}/edit", json={"index": 9, "text": "x"})).status == 400
    assert (await tc.post(f"/comments/{cid}/edit", json={"index": 0, "text": " "})).status == 400
    assert (await tc.post(f"/comments/{cid}/edit", json={"text": "x"})).status == 400


@pytest.mark.asyncio
async def test_agent_entries_are_not_editable_from_the_browser(client):
    tc, server = client
    resp = await tc.post("/comments", json={"anchor": {"kind": "paper"}, "text": "look"})
    cid = (await resp.json())["id"]
    server.comments.reply(cid, text="agent answer", author="agent")

    resp = await tc.post(f"/comments/{cid}/edit", json={"index": 1, "text": "rewritten"})
    assert resp.status == 400
    stored = await (await tc.get(f"/comments/{cid}")).json()
    assert stored["thread"][1]["text"] == "agent answer"


@pytest.mark.asyncio
async def test_closing_without_a_message_leaves_the_thread_alone(client):
    tc, _ = client
    resp = await tc.post("/comments", json={"anchor": {"kind": "paper"}, "text": "x"})
    cid = (await resp.json())["id"]

    resp = await tc.post(f"/comments/{cid}/resolve", json={})
    assert resp.status == 200
    stored = await (await tc.get(f"/comments/{cid}")).json()
    assert stored["status"] == "resolved"
    assert len(stored["thread"]) == 1



@pytest.mark.asyncio
async def test_list_comments_filters(client):
    tc, _ = client
    a = (await (await tc.post("/comments", json={"anchor": {"kind": "paper"}, "text": "open"})).json())["id"]
    b = (await (await tc.post("/comments", json={"anchor": {"kind": "paper"}, "text": "to resolve"})).json())["id"]
    await tc.post(f"/comments/{b}/resolve", json={"summary": "done"})

    resp = await tc.get("/comments?status=open")
    open_ids = {c["id"] for c in (await resp.json())["comments"]}
    assert open_ids == {a}

    resp = await tc.get("/comments?status=resolved")
    resolved_ids = {c["id"] for c in (await resp.json())["comments"]}
    assert resolved_ids == {b}


@pytest.mark.asyncio
async def test_invalid_anchor_returns_400(client):
    tc, _ = client
    resp = await tc.post("/comments", json={"anchor": {"kind": "bogus"}, "text": "x"})
    assert resp.status == 400


@pytest.mark.asyncio
async def test_missing_text_returns_400(client):
    tc, _ = client
    resp = await tc.post("/comments", json={"anchor": {"kind": "paper"}})
    assert resp.status == 400


@pytest.mark.asyncio
async def test_get_unknown_comment_returns_404(client):
    tc, _ = client
    resp = await tc.get("/comments/c-doesntexist")
    assert resp.status == 404


# ---------------------------------------------------------------------------
# /goto disambiguates section vs label and returns matched-but-no-page
# when SyncTeX is unavailable.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_goto_section_match_without_synctex(client):
    """No PDF compiled yet, so synctex_data is None.  /goto should still
    resolve a section title to a source location and return 200 with
    page=null instead of 404."""
    tc, _ = client
    resp = await tc.post("/goto", json={"section": "Methods"})
    assert resp.status == 200
    data = await resp.json()
    assert data["page"] is None
    assert data["file"] == "paper.tex"
    assert data["line"] == 6  # \section{Methods}


@pytest.mark.asyncio
async def test_goto_label_distinct_from_section_title(client):
    """Passing label='sec:methods' must match by label, not by title."""
    tc, _ = client
    resp = await tc.post("/goto", json={"label": "sec:methods"})
    assert resp.status == 200
    data = await resp.json()
    assert data["file"] == "paper.tex"
    assert data["line"] == 6


@pytest.mark.asyncio
async def test_goto_unknown_section_returns_404(client):
    tc, _ = client
    resp = await tc.post("/goto", json={"section": "Nonexistent"})
    assert resp.status == 404


@pytest.mark.asyncio
async def test_goto_page_passthrough(client):
    tc, _ = client
    resp = await tc.post("/goto", json={"page": 3})
    assert resp.status == 200
    assert (await resp.json())["page"] == 3


@pytest.mark.asyncio
async def test_goto_source_line_returns_highlight_bbox(client):
    from tex_mcp_web.synctex import PDFPosition, SyncTeXData

    tc, server = client
    server.synctex_data = SyncTeXData(
        pdf_to_source={},
        source_to_pdf={
            ("paper.tex", 5): [
                PDFPosition(page=1, x=72.0, y=144.0, width=180.0, height=10.0)
            ]
        },
        input_files={},
    )
    resp = await tc.post(
        "/goto", json={"file": "paper.tex", "line": 5}
    )
    assert resp.status == 200
    data = await resp.json()
    assert data["page"] == 1
    assert data["bbox"] == [72.0, 144.0, 252.0, 156.0]


# ---------------------------------------------------------------------------
# /image endpoint — page / bbox / source / comment modes.
# ---------------------------------------------------------------------------


pytest.importorskip("pymupdf")


@pytest.fixture
async def client_with_pdf(project: Path):
    """Like *client*, but also produces a real PDF + CompileResult so /image works."""
    from datetime import datetime, timezone

    import pymupdf
    from tex_mcp_web.compiler import CompileResult
    from tex_mcp_web.config import Config
    from tex_mcp_web.server import TexMcpWebServer
    from tex_mcp_web.structure import parse_structure
    from aiohttp.test_utils import TestClient, TestServer

    cfg = Config(main="paper.tex", config_path=project / ".tex-mcp-web.yaml")
    server = TexMcpWebServer(cfg)
    server.structure = parse_structure(project)

    # Build a tiny real PDF the server can render.
    pdf_path = project / "paper.pdf"
    doc = pymupdf.open()
    page_one = doc.new_page()
    page_one.insert_text((72, 72), "Page 1 cites [1]")
    page_two = doc.new_page()
    page_two.insert_text((72, 72), "Page 2")
    page_two.insert_text((72, 110), "[1] First reference entry")
    page_two.insert_text((72, 134), "[2] Second reference entry")
    page_one = doc[0]
    page_one.insert_link(
        {
            "kind": pymupdf.LINK_GOTO,
            "from": page_one.search_for("[1]")[0],
            "page": 1,
            "to": pymupdf.Point(72, 110),
        }
    )
    doc.save(pdf_path)
    doc.close()
    server.last_result = CompileResult(
        success=True,
        output_file=pdf_path,
        timestamp=datetime.now(timezone.utc),
    )
    from tex_mcp_web.comments import pdf_digest
    server.pdf_digest = pdf_digest(pdf_path)

    test_server = TestServer(server.app)
    test_client = TestClient(test_server)
    await test_client.start_server()
    try:
        yield test_client, server
    finally:
        await test_client.close()


@pytest.mark.asyncio
async def test_goto_exact_pdf_quote_returns_rectangles(client_with_pdf):
    tc, _ = client_with_pdf
    resp = await tc.post("/goto", json={"quote": "Page 1"})
    assert resp.status == 200
    data = await resp.json()
    assert data["page"] == 1
    assert data["quote"] == "Page 1"
    assert len(data["bbox"]) == 4
    assert data["rects"]


@pytest.mark.asyncio
async def test_goto_unmatched_section_falls_back_to_pdf_quote(client_with_pdf):
    tc, _ = client_with_pdf
    resp = await tc.post("/goto", json={"section": "Page 2"})
    assert resp.status == 200
    data = await resp.json()
    assert data["page"] == 2
    assert data["quote"] == "Page 2"


@pytest.mark.asyncio
async def test_reference_preview_returns_cited_entry_text(client_with_pdf):
    tc, server = client_with_pdf
    pdf_path = server.last_result.output_file
    doc = pymupdf.open(pdf_path)
    source_rect = doc[0].get_links()[0]["from"]
    doc.close()
    bbox = ",".join(str(value) for value in source_rect)

    resp = await tc.get(f"/reference-preview?page=1&bbox={bbox}")

    assert resp.status == 200
    assert resp.content_type == "application/json"
    result = await resp.json()
    assert "[1] First reference entry" in result["text"]
    assert "[2] Second reference entry" not in result["text"]


@pytest.mark.asyncio
async def test_mcp_contract_is_typed_and_nonduplicative(tmp_path: Path):
    pytest.importorskip("mcp")
    from tex_mcp_web.mcp_client import ProjectBinding
    from tex_mcp_web.mcp_server import create_server

    mcp = create_server(ProjectBinding(tmp_path))
    tools = {tool.name: tool for tool in await mcp.list_tools()}

    assert set(tools) == {
        "guide", "read_comments", "write_comments", "compile", "image", "listen", "setup_info", "overleaf",
    }
    # A structured answer repeats the content as JSON beside it, an image as base64 text,
    # and wraps a text answer in {"result": ...}, which the plugin's hook cannot read.
    assert all(tool.outputSchema is None for tool in tools.values())
    assert "call guide() and read every file in its read list in full" in mcp.instructions
    assert "read_comments(new=True)" in mcp.instructions
    assert "read_comments(ids=[...])" in mcp.instructions
    assert "compile() once" in mcp.instructions
    assert "Within the user's editing scope" in mcp.instructions
    assert "Respect read-only or discussion-only requests" in mcp.instructions
    assert "with a reply in its thread, with or without an edit, including on a thread from Overleaf" in mcp.instructions
    assert "its dir can point to the paper's folder anywhere" in mcp.instructions
    assert "write in chat only what no thread carries" in mcp.instructions
    assert "do not repeat the replies or the edits they report" in mcp.instructions
    for needed in ("asks you to listen", "follow its how", "Do not poll", "stay queued", "init.md"):
        assert needed in mcp.instructions, needed
    assert "state()" not in mcp.instructions

    descriptions = "\n".join(tool.description or "" for tool in tools.values())
    assert "source-search key" not in descriptions
    assert "only for rendered evidence" not in descriptions
    assert "100-200" not in descriptions

    # Source is read with the agent's own file tools, so no tool ships the paper's text.
    assert "section" not in tools
    assert all(mcp.instructions not in (tool.description or "") for tool in tools.values())
    read_schema = tools["read_comments"].inputSchema["properties"]
    assert read_schema["status"]["enum"] == ["open", "resolved", "archived", "hidden", "all"]
    assert set(read_schema) == {"ids", "new", "status", "unanswered", "since", "until", "find", "on_overleaf", "file", "limit", "save"}

    comment_schema = tools["write_comments"].inputSchema
    assert comment_schema["properties"]["action"]["enum"] == [
        "add", "reply", "suggest", "withdraw", "overleaf", "edit", "delete"
    ]
    # A suggestion names the text it replaces by quoting it, so nothing in its schema
    # asks the agent for a line or a column.
    fragment = comment_schema["$defs"]["FragmentInput"]["properties"]
    assert set(fragment) == {"old", "new"} and fragment["old"]["minLength"] == 1
    anchor_schema = comment_schema["properties"]["anchor"]["anyOf"][0]
    # No area: an agent has no way to arrive at PDF coordinates that mean anything.
    assert set(anchor_schema["discriminator"]["mapping"]) == {
        "paper", "section", "source_range"
    }
    assert "author" not in comment_schema["properties"]

    image_schema = tools["image"].inputSchema["properties"]
    assert image_schema["page"]["anyOf"][0]["minimum"] == 1
    assert image_schema["bbox"]["anyOf"][0]["minItems"] == 4
    assert image_schema["bbox"]["anyOf"][0]["maxItems"] == 4
    assert image_schema["margin"]["minimum"] == 0

def _free_port() -> int:
    import socket

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


@pytest.fixture
def bound_project(project: Path, monkeypatch):
    """A project bound to an MCP process, served on a port of its own."""
    from tex_mcp_web.mcp_client import ProjectBinding

    (project / ".tex-mcp-web.yaml").write_text(
        f"main: paper.tex\nport: {_free_port()}\n"
    , encoding="utf-8", newline="")
    monkeypatch.chdir(project)
    binding = ProjectBinding(project)
    yield binding
    binding.stop()


_TINY_PAPER = "\\documentclass{article}\n\\begin{document}x\\end{document}\n"


@pytest.mark.skipif(shutil.which("latexmk") is None or shutil.which("synctex") is None,
                    reason="latexmk and synctex are required")
@pytest.mark.asyncio
async def test_compile_tells_the_agent_where_the_body_ends(bound_project, project) -> None:
    """compile() carries where the body ends and the paragraphs ending in a short line, as
    the page's Problems tab shows them, with the source line of each."""
    pytest.importorskip("mcp")
    from tex_mcp_web.mcp_server import create_server

    (project / "paper.tex").write_text(
        "\\documentclass{article}\n\\begin{document}\n"
        + "The keeper wrote the height of every tide in the ledger by the lamp. " * 3 + "\\linebreak Tides\n\n"
        "The last body sentence closes the paper.\n"
        "\\end{document}\n", encoding="utf-8", newline="")
    mcp = create_server(bound_project)
    told = json.loads((await mcp.call_tool("compile", {}))[0].text)
    assert told["success"] is True
    assert told["body_end"] == {"page": 1, "column": 1, "columns": 1, "source": "paper.tex:5"}
    (short,) = told["short_lines"]
    assert (short["page"], short["column"], short["text"], short["source"]) == (1, 1, "Tides", "paper.tex:3")


def test_tools_keep_the_bound_project_when_a_closer_config_appears(tmp_path, monkeypatch):
    from tex_mcp_web.mcp_client import ProjectBinding
    from tex_mcp_web.mcp_server import _load_project

    parent = tmp_path / "parent"
    child = parent / "child"
    child.mkdir(parents=True)
    (parent / "paper.tex").write_text(_TINY_PAPER, encoding="utf-8", newline="")
    (parent / ".tex-mcp-web.yaml").write_text(f"main: paper.tex\nport: {_free_port()}\n", encoding="utf-8", newline="")
    monkeypatch.chdir(child)
    binding = ProjectBinding(child)
    try:
        bound = binding.require_shared()
        (child / ".tex-mcp-web.yaml").write_text(f"main: other.tex\nport: {_free_port()}\n", encoding="utf-8", newline="")
        # Comments, image and the compile log come from here, so they must stay with the
        # project the review page serves, not the config that appeared later.
        cfg, watch_dir, store = _load_project(binding)
        assert cfg.config_path.resolve() == bound.config_path
        assert watch_dir == bound.watch_dir == parent.resolve()
        assert store.path == parent.resolve() / ".tex-mcp-web" / "comments.json"
    finally:
        binding.stop()


@pytest.mark.asyncio
async def test_setup_info_reports_paths_without_connecting(tmp_path, monkeypatch):
    pytest.importorskip("mcp")
    import threading

    from tex_mcp_web.config import user_config_file
    from tex_mcp_web.mcp_client import ProjectBinding
    from tex_mcp_web.mcp_server import create_server

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "home"))
    parent = tmp_path / "parent"
    child = parent / "child"
    child.mkdir(parents=True)
    (parent / "paper.tex").write_text(_TINY_PAPER, encoding="utf-8", newline="")
    config = parent / ".tex-mcp-web.yaml"
    config.write_text(f"main: paper.tex\nport: {_free_port()}\n", encoding="utf-8", newline="")
    binding = ProjectBinding(child)
    mcp = create_server(binding)

    async def setup_info():
        return json.loads((await mcp.call_tool("setup_info", {}))[0].text)

    files = sorted(tmp_path.rglob("*"))
    # A server an earlier test stopped may still be ending its thread in this process.
    servers = lambda: {thread for thread in threading.enumerate() if thread.name == "tex-mcp-web"}
    before = servers()
    try:
        told = await setup_info()
        assert told.pop("guidelines")["entries"] is None
        assert told == {
            "startup_dir": str(child.resolve()),
            "discovered_config_path": str(config.resolve()),
            "bound_config_path": None,
            "bound_dir": None,
            "cli": str(Path(sys.executable).parent / "tex-mcp-web"),
            "translation": {"language": None, "command": None, "models": [], "model": None,
                            "user_config": str(user_config_file())},
            "overleaf_cookie": None,
        }
        from tex_mcp_web import overleaf

        monkeypatch.delenv(overleaf.COOKIE_ENV, raising=False)
        overleaf.save_cookie("overleaf_session2=s%3Aabc")
        assert (await setup_info())["overleaf_cookie"] == "file"
        files = sorted(tmp_path.rglob("*"))
        # A report only: no server, no binding, no file.
        assert binding.bound_config_path() is None
        assert servers() <= before
        assert sorted(tmp_path.rglob("*")) == files
        binding.require_shared()
        told = await setup_info()
        assert told["bound_config_path"] == str(config.resolve()) and told["bound_dir"] == str(parent.resolve())
        # The models the user's own file lists, each with its command, and the one in use.
        user_config_file().parent.mkdir(parents=True)
        user_config_file().write_text(
            "translation:\n  model: small\n  models:\n    - name: mid\n      command: llm-tool --model mid\n"
            "    - name: small\n      command: [llm-tool, --model, small]\n", encoding="utf-8")
        assert (await setup_info())["translation"] == {
            "language": None, "command": "llm-tool --model small", "model": "small",
            "models": [{"name": "mid", "command": "llm-tool --model mid"},
                       {"name": "small", "command": "llm-tool --model small"}],
            "user_config": str(user_config_file())}
    finally:
        binding.stop()


def test_a_server_started_for_another_config_file_is_not_shared(tmp_path):
    from tex_mcp_web.mcp_client import ProjectBinding, ProjectSetupError

    root = tmp_path / "root"
    paper = root / "paper"
    paper.mkdir(parents=True)
    (paper / "paper.tex").write_text(_TINY_PAPER, encoding="utf-8", newline="")
    port = _free_port()
    # Two config files that serve the same folder on the same port.
    (root / ".tex-mcp-web.yaml").write_text(f"main: paper.tex\ndir: paper\nport: {port}\n", encoding="utf-8", newline="")
    (paper / ".tex-mcp-web.yaml").write_text(f"main: paper.tex\nport: {port}\n", encoding="utf-8", newline="")
    first, second = ProjectBinding(root), ProjectBinding(paper)
    try:
        first.require_shared()
        with pytest.raises(ProjectSetupError, match="serves"):
            second.require_shared()
    finally:
        first.stop()
        second.stop()



def test_a_bound_session_serves_the_paper_again_once_the_one_serving_it_has_gone(tmp_path, monkeypatch):
    """Two sessions on one paper share the server one of them runs. When that one goes, as its
    session ends or an update replaces it, the other serves the paper by itself, with no tool
    call to bring it back. While it runs, the other only looks at its lock, and asks the
    server nothing."""
    from tex_mcp_web.mcp_client import ProjectBinding

    (tmp_path / "paper.tex").write_text(_TINY_PAPER, encoding="utf-8", newline="")
    port = _free_port()
    (tmp_path / ".tex-mcp-web.yaml").write_text(f"main: paper.tex\nport: {port}\n", encoding="utf-8", newline="")
    monkeypatch.setattr(ProjectBinding, "KEEP_EVERY", 0.2)
    first, second = ProjectBinding(tmp_path), ProjectBinding(tmp_path)
    try:
        first.require_shared()
        second.require_shared()
        assert first._shared.thread is not None and second._shared.thread is None
        asked = []
        identity = second._shared._remote_identity
        monkeypatch.setattr(second._shared, "_remote_identity", lambda: asked.append(1) or identity())
        threading.Thread(target=second.keep, daemon=True).start()
        time.sleep(1)
        assert asked == []
        first.stop()
        deadline = time.monotonic() + 30
        while not (second._shared.thread is not None and second._shared.ready.is_set()):
            assert time.monotonic() < deadline, "the paper was not served again"
            time.sleep(0.1)
        assert second._shared._remote_identity() == str((tmp_path / ".tex-mcp-web.yaml").resolve())
    finally:
        first.stop()
        second.stop()



def test_a_server_stops_at_once_while_a_page_is_open(tmp_path):
    """An open page holds its socket until one side closes it. The server closes it as it
    stops, so that the next server, as an update starts it, serves the page at once."""
    import aiohttp

    from tex_mcp_web.mcp_client import SharedProjectServer

    (tmp_path / "paper.tex").write_text(_TINY_PAPER, encoding="utf-8", newline="")
    port = _free_port()
    (tmp_path / ".tex-mcp-web.yaml").write_text(f"main: paper.tex\nport: {port}\n", encoding="utf-8", newline="")
    shared = SharedProjectServer(load_config(tmp_path / ".tex-mcp-web.yaml"))
    opened, closed = threading.Event(), threading.Event()

    async def page():
        async with aiohttp.ClientSession() as session:
            async with session.ws_connect(f"http://127.0.0.1:{port}/ws") as socket:
                opened.set()
                async for _ in socket:
                    pass
        closed.set()

    try:
        shared.ensure()
        threading.Thread(target=lambda: asyncio.run(page()), daemon=True).start()
        assert opened.wait(10)
        started = time.monotonic()
        shared.stop()
        assert time.monotonic() - started < 3
        assert closed.wait(3)
    finally:
        shared.stop()


def test_the_server_says_when_it_has_work_a_restart_would_cut(tmp_path):
    """A build, a translation job, or an exchange with Overleaf by git, by hand or live, is
    work an update must not cut; the process serving the paper is asked it from its own
    thread, as the relay's lock is kept (relay.hold_while)."""
    from tex_mcp_web.mcp_client import SharedProjectServer

    (tmp_path / "paper.tex").write_text(_TINY_PAPER, encoding="utf-8", newline="")
    port = _free_port()
    (tmp_path / ".tex-mcp-web.yaml").write_text(f"main: paper.tex\nport: {port}\n", encoding="utf-8", newline="")
    shared = SharedProjectServer(load_config(tmp_path / ".tex-mcp-web.yaml"))
    try:
        assert shared.busy() is False
        shared.ensure()
        deadline = time.monotonic() + 30
        while shared.busy():
            assert time.monotonic() < deadline, "the first build did not end"
            time.sleep(0.1)
        server = shared.server
        at_work = SimpleNamespace(busy=lambda: True)
        for name, value in (("_compile_task", SimpleNamespace(done=lambda: False)),
                            ("translator", at_work), ("overleaf_hand", at_work), ("overleaf_sync", at_work),
                            ("_overleaf_git", SimpleNamespace(locked=lambda: True))):
            kept = getattr(server, name)
            setattr(server, name, value)
            assert shared.busy() is True, name
            setattr(server, name, kept)
        assert shared.busy() is False
    finally:
        shared.stop()

def test_a_start_waits_for_the_lock_its_holder_lets_go(tmp_path):
    """The process that holds the server's lock may be stopping, as one an update replaces: a
    start here waits and takes the lock once it is free, rather than giving up."""
    from tex_mcp_web.mcp_client import SharedProjectServer
    from tex_mcp_web.shared import filelock

    (tmp_path / "paper.tex").write_text(_TINY_PAPER, encoding="utf-8", newline="")
    port = _free_port()
    (tmp_path / ".tex-mcp-web.yaml").write_text(f"main: paper.tex\nport: {port}\n", encoding="utf-8", newline="")
    shared = SharedProjectServer(load_config(tmp_path / ".tex-mcp-web.yaml"))
    lock = tmp_path / ".tex-mcp-web" / "server.lock"
    lock.parent.mkdir()
    held = lock.open("a")
    filelock.lock(held)
    threading.Timer(1.0, lambda: (filelock.unlock(held), held.close())).start()
    try:
        assert shared.ensure() is True
    finally:
        shared.stop()

@pytest.mark.asyncio
async def test_binding_serves_the_viewer(bound_project, project):
    import aiohttp

    async with aiohttp.ClientSession() as session:
        async with session.get(f"{bound_project.base_url()}/paper") as response:
            assert response.status == 200
            served = await response.json()
    assert Path(served["watch_dir"]).resolve() == project.resolve()


@pytest.mark.asyncio
async def test_mcp_drafts_an_overleaf_reply_only_on_a_thread_from_overleaf(bound_project, project):
    """The agent drafts the reply the reviewer may send to Overleaf. A thread holds one draft,
    which a second replaces; nothing is said in the thread until the reviewer sends it. The
    draft keeps what the ranges it names held, words Overleaf must have before it goes."""
    pytest.importorskip("mcp")
    from tex_mcp_web import overleaf
    from tex_mcp_web.comments import CommentStore, PaperAnchor
    from tex_mcp_web.mcp_server import create_server, revision_of

    mcp = create_server(bound_project)

    async def call(tool_name, **arguments):
        return json.loads((await mcp.call_tool(tool_name, arguments))[0].text)

    store = CommentStore(project / ".tex-mcp-web" / "comments.json")
    brought = store.add(PaperAnchor(), "Which words?", name="Ann")
    own = store.add(PaperAnchor(), "A note of mine.")
    overleaf.ledger_path(project).write_text(json.dumps({"t1": {"comment": brought.id, "messages": 1}}), encoding="utf-8", newline="")

    refused = await call("write_comments", action="overleaf", id=own.id, text="Fixed.", rev=revision_of(own.updated))
    assert "did not come from Overleaf" in refused["error"]
    receipt = await call("write_comments", action="overleaf", id=brought.id, text="Fixed it.",
                         edits=["paper.tex:5-5"], rev=revision_of(brought.updated))
    draft = store.get(brought.id).overleaf_draft
    assert (draft.text, [r.label for r in draft.ranges], draft.checks) == (
        "Fixed it.", ["paper.tex:5-5"], [{"file": "paper.tex", "text": "Some prose with \\cite{ref1}."}])
    assert len(store.get(brought.id).thread) == 1
    told = (await call("read_comments", ids=[brought.id]))["comments"][0]
    assert told["on_overleaf"] is True and told["overleaf_draft"] == "Fixed it."
    assert "on_overleaf" not in (await call("read_comments", ids=[own.id]))["comments"][0]

    receipt = await call("write_comments", action="overleaf", id=brought.id, text="Fixed it better.", rev=receipt["rev"])
    assert store.get(brought.id).overleaf_draft.text == "Fixed it better."
    outside = await call("write_comments", action="overleaf", id=brought.id, text="Again.",
                         edits=["paper.tex:99-99"], rev=receipt["rev"])
    assert "outside paper.tex" in outside["error"]

    # Words on Overleaf that are not in the file here yet: the thread says where they are,
    # and a suggestion on it says why it has to wait.
    overleaf.ledger_path(project).write_text(json.dumps({"t1": {
        "comment": brought.id, "messages": 1,
        "place": {"pathname": "/paper.tex", "line": 3, "anchored_text": "words written on Overleaf"}}}), encoding="utf-8", newline="")
    told = (await call("read_comments", ids=[brought.id]))["comments"][0]
    assert told["overleaf_place"] == "paper.tex:3, not found here"
    refused = await call("write_comments", action="suggest", id=brought.id, text="Shorter.",
                         changes=[{"old": "Some methods.", "new": "Methods."}], rev=receipt["rev"])
    assert "on Overleaf at paper.tex:3" in refused["error"]

    # What the reviewer asks after the draft is answered with a reply, which stays here and
    # leaves the draft for the people on Overleaf.
    store.reply(brought.id, text="Explain it to me, not in the draft.", author="human")
    asked = next(c for c in (await call("read_comments", new=True))["comments"] if c["id"] == brought.id)
    assert asked["on_overleaf"] is True
    assert [e["text"] for e in asked["entries"]] == ["Explain it to me, not in the draft."]
    await call("write_comments", action="reply", id=brought.id, text="It names the cited words.")
    store.reply(own.id, text="And this?", author="human")
    assert [c["id"] for c in (await call("read_comments", new=True))["comments"]] == [own.id]
    assert store.get(brought.id).overleaf_draft.text == "Fixed it better."
    # An entry is public when it carries name, written on Overleaf, or overleaf, sent there,
    # with or without a commit to name. Every other entry is private, the agent's own too.
    store.sent_to_overleaf(brought.id, "Sent with no commit.", "", store.get(brought.id).overleaf_draft)
    whole = (await call("read_comments", ids=[brought.id]))["comments"][0]
    public = lambda entry: "name" in entry or "overleaf" in entry
    assert (whole["on_overleaf"], whole["comment"]) == (True, "Which words?")
    assert [(entry["text"], public(entry)) for entry in whole["replies"]] == [
        ("Explain it to me, not in the draft.", False), ("It names the cited words.", False),
        ("Sent with no commit.", True)]
    mine = (await call("read_comments", ids=[own.id]))["comments"][0]
    assert "on_overleaf" not in mine and not any(public(entry) for entry in mine.get("replies", []))


@pytest.mark.asyncio
async def test_guide_lists_the_papers_guideline_base_first(bound_project, project, tmp_path, monkeypatch):
    """guide() names the guideline the config chooses and every one it extends, base first."""
    pytest.importorskip("mcp")
    from tex_mcp_web.mcp_server import create_server

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "home"))
    base = tmp_path / "home" / "tex-mcp-web" / "guidelines" / "plain-writing"
    base.mkdir(parents=True)
    (base / "GUIDELINE.md").write_text("# Plain writing\n", encoding="utf-8", newline="")
    mine = base.parent / "my-field"
    mine.mkdir()
    (mine / "GUIDELINE.md").write_text("---\nextends: plain-writing\n---\n# My field\n", encoding="utf-8", newline="")
    mcp = create_server(bound_project)

    async def guide():
        return json.loads((await mcp.call_tool("guide", {}))[0].text)

    config = project / ".tex-mcp-web.yaml"
    assert (await guide())["read"] == []
    config.write_text(config.read_text(encoding="utf-8") + "guideline: my-field\n", encoding="utf-8", newline="")
    read = (await guide())["read"]
    assert [Path(path).parent.name for path in read] == ["plain-writing", "my-field"]
    config.write_text(config.read_text(encoding="utf-8").replace("my-field", "nowhere"), encoding="utf-8", newline="")
    assert "guideline not found" in (await guide())["error"]


@pytest.mark.asyncio
async def test_mcp_drafts_a_new_overleaf_thread_on_source_lines(bound_project, project):
    """With an anchor instead of an id, the agent drafts a new thread for Overleaf: a comment
    with no entries holding the draft, on whole source lines with words on them. It redrafts
    it by id, and nothing is said in it until the reviewer sends it."""
    pytest.importorskip("mcp")
    from tex_mcp_web.comments import CommentStore
    from tex_mcp_web.mcp_server import create_server

    mcp = create_server(bound_project)

    async def call(tool_name, **arguments):
        return json.loads((await mcp.call_tool(tool_name, arguments))[0].text)

    store = CommentStore(project / ".tex-mcp-web" / "comments.json")
    lines = {"kind": "source_range", "file": "paper.tex", "start": 5, "end": 5}
    receipt = await call("write_comments", action="overleaf", text="Feedback: which prose? Answer: this.",
                         anchor=lines)
    drafted = store.get(receipt["id"])
    assert drafted.thread == [] and drafted.overleaf_draft.text == "Feedback: which prose? Answer: this."
    assert (drafted.resolved_source.file, drafted.resolved_source.line_start) == ("paper.tex", 5)
    told = (await call("read_comments", ids=[drafted.id]))["comments"][0]
    assert "comment" not in told and told["overleaf_draft"] == "Feedback: which prose? Answer: this."
    assert "on_overleaf" not in told
    assert any(item["id"] == drafted.id for item in (await call("read_comments"))["comments"])
    receipt = await call("write_comments", action="overleaf", id=drafted.id, text="Answer: this, shorter.",
                         rev=receipt["rev"])
    assert store.get(drafted.id).overleaf_draft.text == "Answer: this, shorter."
    assert store.get(drafted.id).thread == []

    blank = await call("write_comments", action="overleaf", text="On nothing.",
                       anchor={"kind": "source_range", "file": "paper.tex", "start": 10, "end": 10})
    assert "blank" in blank["error"]
    paper_wide = await call("write_comments", action="overleaf", text="Everywhere.", anchor={"kind": "paper"})
    assert "source_range" in paper_wide["error"]
    both = await call("write_comments", action="overleaf", id=drafted.id, text="Both.", anchor=lines)
    assert "no id or rev" in both["error"]
    # The agent may take back its own draft: nobody has said anything in it.
    assert (await call("write_comments", action="delete", id=drafted.id))["ok"] is True


@pytest.mark.asyncio
async def test_the_reviewer_talks_a_drafted_thread_over_with_the_agent_before_sending_it(bound_project, project):
    """A thread drafted for Overleaf takes the reviewer's replies here, which the agent reads with
    the draft they are about and answers by redrafting it. The thread stays a draft for Overleaf."""
    pytest.importorskip("mcp")
    from tex_mcp_web.comments import CommentStore
    from tex_mcp_web.mcp_server import create_server

    mcp = create_server(bound_project)

    async def call(tool_name, **arguments):
        return json.loads((await mcp.call_tool(tool_name, arguments))[0].text)

    store = CommentStore(project / ".tex-mcp-web" / "comments.json")
    await call("read_comments", new=True)
    receipt = await call("write_comments", action="overleaf", text="Which prose do you mean?",
                         anchor={"kind": "source_range", "file": "paper.tex", "start": 5, "end": 5})
    store.reply(receipt["id"], "Ask about the methods instead.", author="human")
    [told] = (await call("read_comments", new=True))["comments"]
    assert told["id"] == receipt["id"] and [entry["text"] for entry in told["entries"]] == ["Ask about the methods instead."]
    assert told["overleaf_draft"] == "Which prose do you mean?" and "on_overleaf" not in told
    redrafted = await call("write_comments", action="overleaf", id=receipt["id"], text="Which method do you mean?",
                           rev=told["rev"])
    assert "error" not in redrafted
    kept = store.get(receipt["id"])
    assert kept.overleaf_draft.text == "Which method do you mean?"
    assert [entry.text for entry in kept.thread] == ["Ask about the methods instead."]
    # The reviewer has written in it, so the agent no longer takes it back.
    assert "error" in await call("write_comments", action="delete", id=receipt["id"])


@pytest.mark.asyncio
async def test_a_search_finds_threads_by_what_was_said_in_them_and_when(bound_project, project, monkeypatch):
    """find and until search entry by entry: a thread opened long ago is found by a reply sent
    to Overleaf yesterday, and by the words its draft holds, with where it is."""
    pytest.importorskip("mcp")
    from tex_mcp_web.comments import CommentStore, OverleafDraft, PaperAnchor, ResolvedSource, SectionAnchor
    from tex_mcp_web.mcp_server import create_server, short_time

    mcp = create_server(bound_project)

    async def call(tool_name, **arguments):
        return json.loads((await mcp.call_tool(tool_name, arguments))[0].text)

    store = CommentStore(project / ".tex-mcp-web" / "comments.json")
    clock = {"now": "2026-01-01T09:00:00+09:00"}
    monkeypatch.setattr("tex_mcp_web.comments._now", lambda: clock["now"])
    old = store.add(SectionAnchor("Methods"), "Say where the table goes.",
                    resolved_source=ResolvedSource("paper.tex", 6, 8))
    other = store.add(PaperAnchor(), "Check the units.")
    clock["now"] = "2026-01-03T10:00:00+09:00"
    store.sent_to_overleaf(old.id, "Moved the table to Section 3.", "", None)
    store.reply(other.id, "The table stays where it is.", author="agent")
    clock["now"] = "2026-01-03T11:00:00+09:00"
    store.draft_overleaf(other.id, store.get(other.id).updated, OverleafDraft("Units are SI now."), {})
    store.resolve(other.id, "")

    # Words alone, in what was said or sent: the sent reply carries overleaf.
    [hit] = (await call("read_comments", find="table to section"))["comments"]
    assert hit["id"] == old.id and hit["source"] == "paper.tex:6-8"
    assert [(m["text"], "overleaf" in m) for m in hit["matches"]] == [("Moved the table to Section 3.", True)]
    # Closed threads too when asked, and a draft's words.
    hits = (await call("read_comments", find="table", status="all"))["comments"]
    assert [h["id"] for h in hits] == [old.id, other.id]
    assert [m["draft"] for m in (await call("read_comments", find="si now", status="all"))["comments"][0]["matches"]] \
        == ["Units are SI now."]
    # A long entry comes as the words around what was found, and a thread with many
    # entries holding them as its newest few and a count, so a common word in a long
    # review does not pour the review out. The thread read by its id is whole.
    long = "Filler words go on here. " * 40 + "The needle sits in the middle. " + "More filler follows it. " * 40
    clock["now"] = "2026-01-04T09:00:00+09:00"
    busy = store.add(PaperAnchor(), "A busy thread.")
    store.reply(busy.id, long, author="agent")
    for n in range(7):
        store.reply(busy.id, f"Needle again, reply {n}.", author="human")
    [hit] = (await call("read_comments", find="needle"))["comments"]
    assert hit["id"] == busy.id and hit["more_matches"] == 5
    assert [m["text"] for m in hit["matches"]] == [f"Needle again, reply {n}." for n in range(4, 7)]
    [hit] = (await call("read_comments", find="needle sits"))["comments"]
    (cut,) = hit["matches"]
    assert cut["cut"] is True and "The needle sits in the middle." in cut["text"] and len(cut["text"]) < 260
    assert cut["text"].startswith("…") and cut["text"].endswith("…")
    whole = (await call("read_comments", ids=[busy.id]))["comments"][0]
    assert whole["replies"][0]["text"] == long
    # on_overleaf keeps a search or a listing to Overleaf's threads or to the page's own.
    from tex_mcp_web import overleaf as overleaf_module
    overleaf_module.ledger_path(project).write_text(json.dumps({"t1": {"comment": old.id, "entries": {}}}), encoding="utf-8", newline="")
    there = (await call("read_comments", find="table", status="all", on_overleaf=True))["comments"]
    here = (await call("read_comments", find="table", status="all", on_overleaf=False))["comments"]
    # The other thread holds a draft for Overleaf, which puts it on Overleaf's side, as the
    # page's leaf tab lists it. The busy thread is the page's own.
    assert [h["id"] for h in there] == [old.id, other.id] and here == []
    assert [h["id"] for h in (await call("read_comments", find="needle", on_overleaf=False))["comments"]] == [busy.id]
    assert [c["id"] for c in (await call("read_comments", on_overleaf=True))["comments"]] == [old.id]
    assert old.id not in [c["id"] for c in (await call("read_comments", on_overleaf=False))["comments"]]
    # A thread the agent drafted for Overleaf, not yet sent, is on Overleaf's side too.
    from tex_mcp_web.comments import SourceRangeAnchor
    drafted = store.add_overleaf_thread(SourceRangeAnchor(file="paper.tex", line_start=5, line_end=5),
                                        OverleafDraft("A table of units, perhaps?"), ResolvedSource("paper.tex", 5, 5),
                                        None, {})
    assert drafted.id in [h["id"] for h in (await call("read_comments", find="table", on_overleaf=True))["comments"]]
    assert drafted.id not in [h["id"] for h in (await call("read_comments", find="table", on_overleaf=False))["comments"]]
    store.delete(drafted.id)
    overleaf_module.ledger_path(project).unlink()
    store.delete(busy.id)
    # file keeps a listing or a search to the threads on one source file, named whole or
    # by its name alone, and a listing then says which lines each is on.
    deep = store.add(SectionAnchor("Prior work"), "Name the table here too.",
                     resolved_source=ResolvedSource("tex/prior.tex", 2, 4))
    for name in ("prior.tex", "tex/prior.tex", "./tex/prior.tex"):
        assert [(c["id"], c["source"]) for c in (await call("read_comments", file=name))["comments"]] \
            == [(deep.id, "tex/prior.tex:2-4")]
    assert [c["id"] for c in (await call("read_comments", file="paper.tex", status="all"))["comments"]] == [old.id]
    assert (await call("read_comments", file="rior.tex"))["comments"] == []
    assert [h["id"] for h in (await call("read_comments", find="table", file="prior.tex", status="all"))["comments"]] \
        == [deep.id]
    assert "source" not in (await call("read_comments"))["comments"][0]
    assert "file narrows" in (await call("read_comments", file="paper.tex", new=True))["error"]
    store.delete(deep.id)
    # A window alone, entry by entry: what came between two times, the old thread by its new reply.
    at = lambda stamp: short_time(f"2026-01-{stamp}:00+09:00")
    window = (await call("read_comments", since=at("03T09:59"), until=at("03T10:00"), status="all"))["comments"]
    assert {h["id"]: [m.get("text") for m in h["matches"]] for h in window} == {
        old.id: ["Moved the table to Section 3."], other.id: ["The table stays where it is."]}
    assert (await call("read_comments", until=at("01T08:59")))["comments"] == []
    # Both, and the bounds and words are each checked.
    assert [h["id"] for h in (await call("read_comments", find="table", since=at("03T10:00"), status="all"))["comments"]] == []
    assert "find needs" in (await call("read_comments", find="  "))["error"]
    assert "cannot be combined with new" in (await call("read_comments", find="table", new=True))["error"]


@pytest.mark.asyncio
async def test_the_reviewer_starts_a_thread_for_overleaf_and_the_agent_drafts_its_message(project):
    """A comment on source lines can start a thread for Overleaf: what the reviewer writes is
    for the agent, which reads it as a new thread and drafts the message to send there. It
    needs the paper's Overleaf project and source lines, and carries no suggestion."""
    pytest.importorskip("mcp")
    from tex_mcp_web.comments import CommentStore
    from tex_mcp_web.mcp_client import ProjectBinding
    from tex_mcp_web.mcp_server import create_server

    lines = {"kind": "source_range", "file": "paper.tex", "line_start": 5, "line_end": 5,
             "column_start": 0, "column_end": 10}
    config = project / ".tex-mcp-web.yaml"
    config.write_text(f"main: paper.tex\nport: {_free_port()}\n", encoding="utf-8", newline="")
    server = TexMcpWebServer(load_config(config))
    client = TestClient(TestServer(server.app))
    await client.start_server()
    try:
        refused = await client.post("/comments", json={"anchor": lines, "text": "Ask her nicely.", "overleaf": True})
        assert refused.status == 400 and "Overleaf project" in (await refused.json())["error"]
        config.write_text(config.read_text(encoding="utf-8") + "overleaf: https://www.overleaf.com/project/0123456789abcdef01234567\n", encoding="utf-8", newline="")
        server.config = load_config(config)
        refused = await client.post("/comments", json={"anchor": {"kind": "paper"}, "text": "Everywhere.", "overleaf": True})
        assert refused.status == 400
        # A first message for Overleaf starts a thread for Overleaf only.
        refused = await client.post("/comments", json={"anchor": lines, "draft": "Is this the right cite?"})
        assert refused.status == 400 and "thread for Overleaf" in (await refused.json())["error"]
        made = await client.post("/comments", json={"anchor": lines, "text": "ask whether this cite is the right one, politely",
                                                    "overleaf": True})
        assert made.status == 201, await made.text()
        started = await made.json()
        assert started["for_overleaf"] is True and "suggestion" not in started
        # Both boxes filled: the first message is the reviewer's own, kept as the thread's draft
        # until it is sent, and the note waits for the agent.
        made = await client.post("/comments", json={"anchor": lines, "draft": "Is this the right cite?",
                                                    "text": "make my question politer", "overleaf": True})
        own = await made.json()
        assert own["overleaf_draft"]["mine"] is True
    finally:
        await client.close()

    binding = ProjectBinding(project)
    mcp = create_server(binding)

    async def call(tool_name, **arguments):
        return json.loads((await mcp.call_tool(tool_name, arguments))[0].text)

    told, mine = (await call("read_comments", new=True))["comments"]
    assert told["id"] == started["id"] and told["new_thread"] is True and "on_overleaf" not in told
    assert "overleaf_draft_by" not in told
    # The agent's wording for the reviewer's own message comes as its private reply, and the
    # message stays as the reviewer wrote it.
    assert (mine["id"], mine["overleaf_draft"], mine["overleaf_draft_by"]) == (
        own["id"], "Is this the right cite?", "reviewer")
    suggested = await call("write_comments", action="overleaf", id=own["id"], rev=mine["rev"],
                           text="Could you check whether this is the right citation?")
    assert "stays as they wrote it" in suggested["note"]
    kept = CommentStore(project / ".tex-mcp-web" / "comments.json").get(own["id"])
    assert kept.overleaf_draft.text == "Is this the right cite?"
    assert [(entry.author, entry.text) for entry in kept.thread] == [
        ("human", "make my question politer"),
        ("agent", "Suggested wording for the message on Overleaf:\nCould you check whether this is the right citation?")]
    assert kept.waiting() == []
    assert [entry["text"] for entry in told["entries"]] == ["ask whether this cite is the right one, politely"]
    drafted = await call("write_comments", action="overleaf", id=started["id"], rev=told["rev"],
                         text="Could you check whether this is the right citation here?")
    assert "error" not in drafted
    store = CommentStore(project / ".tex-mcp-web" / "comments.json")
    kept = store.get(started["id"])
    assert kept.overleaf_draft.text == "Could you check whether this is the right citation here?"
    assert [entry.text for entry in kept.thread] == ["ask whether this cite is the right one, politely"]
    assert (await call("read_comments", ids=[started["id"]]))["comments"][0]["new_thread"] is True


@pytest.mark.asyncio
async def test_a_reply_sent_to_overleaf_waits_for_the_people_there_not_the_agent(bound_project, project):
    pytest.importorskip("mcp")
    from tex_mcp_web.comments import CommentStore, PaperAnchor
    from tex_mcp_web.mcp_server import create_server

    mcp = create_server(bound_project)

    async def call(tool_name, **arguments):
        return json.loads((await mcp.call_tool(tool_name, arguments))[0].text)

    store = CommentStore(project / ".tex-mcp-web" / "comments.json")
    thread = store.add(PaperAnchor(), "Say hello properly.", name="A. Reviewer")
    store.sent_to_overleaf(thread.id, "Thanks, fixed!", "", None)
    # The reply answers what the thread said before it, so neither lists the thread.
    assert (await call("read_comments", unanswered=True))["comments"] == []
    assert (await call("read_comments", new=True))["comments"] == []


@pytest.mark.asyncio
async def test_mcp_comment_discovery_reads_only_selected_history(bound_project, project, monkeypatch):
    pytest.importorskip("mcp")
    from tex_mcp_web.comments import CommentStore, PaperAnchor, ResolvedSource, SectionAnchor
    from tex_mcp_web.mcp_server import create_server, revision_of, short_time

    mcp = create_server(bound_project)

    async def call(tool_name, **arguments):
        return json.loads((await mcp.call_tool(tool_name, arguments))[0].text)

    moment = "2026-01-01T00:00:00+00:00"
    monkeypatch.setattr("tex_mcp_web.comments._now", lambda: moment)
    store = CommentStore(project / ".tex-mcp-web" / "comments.json")
    first = store.add(SectionAnchor("Methods"), "Check this method",
                      resolved_source=ResolvedSource("paper.tex", 6, 8))
    second = store.add(PaperAnchor(), "Check this paper")
    agent_only = store.add(PaperAnchor(), "An agent note", author="agent")

    requests = (await call("read_comments", unanswered=True))["comments"]
    assert requests == [
        {"id": first.id, "rev": revision_of(first.updated), "status": "open",
         "kind": "section", "request": "Check this method",
         "thread_entries": 1, "last_human_at": short_time(moment)},
        {"id": second.id, "rev": revision_of(second.updated), "status": "open",
         "kind": "paper", "request": "Check this paper",
         "thread_entries": 1, "last_human_at": short_time(moment)},
    ]
    # since reads back the form the server printed, and nothing is newer than now.
    assert (await call("read_comments", since=short_time(moment)))["comments"] == []
    assert "reads as" in (await call("read_comments", since=moment))["error"]

    moment = "2026-01-01T00:00:01+00:00"
    history = "Detailed explanation. " * 1000
    store.reply(first.id, history, author="agent")
    assert [c["id"] for c in (await call("read_comments", unanswered=True))["comments"]] == [second.id]
    assert history not in json.dumps(await call("read_comments"))

    moment = "2026-01-01T00:00:02+00:00"
    store.reply(first.id, "Please check the boundary too", author="human")
    requests = (await call("read_comments", unanswered=True,
                            since=short_time("2026-01-01T00:00:01+00:00")))["comments"]
    assert len(requests) == 1
    assert requests[0]["id"] == first.id
    assert requests[0]["request"] == "Please check the boundary too"
    assert requests[0]["last_human_at"] == short_time(moment)
    assert requests[0]["thread_entries"] == 3
    # A time names a minute, so asking again from the minute after it is empty. Within the
    # same minute a thread comes back rather than being missed.
    assert (await call("read_comments", since="01-01 09:01"))["comments"] == []

    details = (await call("read_comments", ids=[first.id]))["comments"]
    assert len(details) == 1
    assert details[0]["source"] == "paper.tex:6-8"
    assert [entry["text"] for entry in details[0]["replies"]] == [history, "Please check the boundary too"]
    assert "replies" not in (await call("read_comments", ids=[second.id]))["comments"][0]
    assert [c["id"] for c in (await call("read_comments", ids=[second.id, first.id]))["comments"]] == [second.id, first.id]
    assert "unique" in (await call("read_comments", ids=[first.id, first.id]))["error"]
    assert "not found" in (await call("read_comments", ids=[first.id, "missing"]))["error"]

    receipt = await call("write_comments", action="reply", id=first.id, text="Fixed the boundary", edits=["paper.tex:6-8"])
    assert receipt == {"id": first.id, "status": "open", "rev": revision_of(moment)}
    saved = (await call("read_comments", ids=[first.id]))["comments"][0]
    assert saved["replies"][-1]["text"] == "Fixed the boundary"
    assert saved["replies"][-1]["edits"] == ["paper.tex:6-8"]

    store.resolve(second.id, "", author="human")
    assert [c["id"] for c in (await call("read_comments", status="resolved"))["comments"]] == [second.id]
    all_comments = (await call("read_comments", status="all"))["comments"]
    assert len(all_comments) == 3
    assert next(c for c in all_comments if c["id"] == agent_only.id)["last_human_at"] is None


@pytest.mark.asyncio
async def test_a_suggestion_answers_a_comment_made_off_the_source(bound_project, project):
    """A reviewer points at the PDF or a section, not at source lines. The proposal is
    quoted from the file that place resolves to, so it can answer them there; only a
    whole-paper note, which names no file, cannot carry one."""
    pytest.importorskip("mcp")
    import aiohttp

    from tex_mcp_web.comments import CommentStore
    from tex_mcp_web.mcp_server import create_server, revision_of

    mcp = create_server(bound_project)
    store = CommentStore(project / ".tex-mcp-web" / "comments.json")

    async def opened(anchor):
        # Placed the way the page places it, so a section resolves to its source lines.
        added = await mcp.call_tool("write_comments", {"action": "add", "text": "Look here.", "anchor": anchor})
        comment_id = json.loads(added[0].text)["id"]
        return store.reply(comment_id, "Please fix this.", author="human")

    section = await opened({"kind": "section", "title": "Methods"})
    note = await opened({"kind": "paper"})

    async def suggest(comment, old, new):
        result = await mcp.call_tool("write_comments", {
            "action": "suggest", "id": comment.id, "rev": revision_of(comment.updated),
            "text": "A proposal.", "changes": [{"old": old, "new": new}]})
        return json.loads(result[0].text)

    assert "place in the source is known" in (await suggest(note, "Some", "Any"))["error"]
    assert "error" not in await suggest(section, "Some methods.", "Two careful methods.")

    proposed = store.get(section.id)
    async with aiohttp.ClientSession() as session:
        async with session.post(
            f"{bound_project.base_url()}/comments/{section.id}/apply-suggestion",
            json={"updated": proposed.updated},
        ) as response:
            assert response.status == 200
    assert "Two careful methods." in (project / "paper.tex").read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_the_agent_names_a_heading_others_share_the_title_of_by_its_label(bound_project, project):
    """A title several headings carry does not say which one the agent means: the
    comment is refused with the headings, and their label tells them apart."""
    pytest.importorskip("mcp")
    from tex_mcp_web.mcp_server import create_server

    (project / "paper.tex").write_text(
        "\\section{Methods}\n\\subsection{Setup}\nFirst.\n"
        "\\section{Experiments}\n\\subsection{Setup}\\label{sec:exp-setup}\nSecond.\n", encoding="utf-8", newline="")
    mcp = create_server(bound_project)

    async def add(anchor):
        result = await mcp.call_tool("write_comments", {"action": "add", "text": "Look here.", "anchor": anchor})
        return json.loads(result[0].text)

    refused = await add({"kind": "section", "title": "Setup"})
    assert refused["error"] == ("2 headings are titled 'Setup': 1.1 at paper.tex:2, 2.1 at paper.tex:5 "
                                "(label sec:exp-setup). Give the label, or anchor on the heading's lines "
                                "with source_range.")
    assert "id" in await add({"kind": "section", "title": "Setup", "label": "sec:exp-setup"})


@pytest.mark.asyncio
async def test_mcp_comment_and_section_runtime_contract(bound_project, project):
    pytest.importorskip("mcp")
    from tex_mcp_web.mcp_server import create_server

    mcp = create_server(bound_project)

    added = await mcp.call_tool(
        "write_comments",
        {
            "action": "add",
            "text": "review this",
            "anchor": {"kind": "paper"},
        },
    )
    comment = json.loads(added[0].text)
    stored = json.loads((project / ".tex-mcp-web" / "comments.json").read_text(encoding="utf-8"))
    assert stored["version"] == STORE_VERSION
    assert stored["comments"][0]["thread"][0]["author"] == "agent"
    assert set(comment) == {"id", "status", "rev"}
    assert stored["comments"][0]["thread"][0]["text"] == "review this"

    # A rewrite is proposed on one comment's thread, quoted from the file the comment sits
    # in. The agent quotes the text it replaces the way an editing tool takes it, so it
    # never counts columns, and it never sends back the text it is not changing.
    async def call_comment(**payload):
        return json.loads((await mcp.call_tool("write_comments", payload))[0].text)

    async def reread(comment_id):
        result = await mcp.call_tool("read_comments", {"ids": [comment_id]})
        return json.loads(result[0].text)["comments"][0]

    anchored = await call_comment(
        action="add", text="이 문장을 바꾸세요",
        anchor={"kind": "source_range", "file": "paper.tex", "start": 5, "end": 5},
    )
    # A proposal belongs to a thread the reviewer wrote in, so one of their words comes
    # first; without it suggest is refused.
    refused = await call_comment(
        action="suggest", id=anchored["id"], rev=anchored["rev"], text="x",
        changes=[{"old": "Some prose", "new": "Clear prose"}])
    assert "the reviewer has written in" in refused["error"]
    from tex_mcp_web.comments import CommentStore

    CommentStore(project / ".tex-mcp-web" / "comments.json").reply(
        anchored["id"], "그래 고쳐줘", author="human")

    read_back = await reread(anchored["id"])
    # The anchored text comes back, so fragments are quoted from what the file holds now.
    assert read_back["quote"] == "Some prose with \\cite{ref1}."
    assert "suggestion" not in read_back

    proposed = await call_comment(
        action="suggest", id=anchored["id"], rev=read_back["rev"],
        text="인용 앞을 다듬었습니다",
        changes=[{"old": "Some prose", "new": "Some tighter prose"}],
    )
    assert set(proposed) == {"id", "status", "rev"}
    detail = await reread(anchored["id"])
    # Only the piece that changes; the rest of the line is not part of the proposal.
    assert detail["suggestion"] == [{"old": "Some prose", "new": "Some tighter prose"}]
    assert [entry["text"] for entry in detail["replies"]][-1] == "인용 앞을 다듬었습니다"

    # A second reading replaces the suggestion in place and leaves the conversation whole.
    await call_comment(
        action="suggest", id=anchored["id"], rev=detail["rev"], text="2판입니다",
        changes=[{"old": "Some prose", "new": "Different prose"}],
    )
    detail = await reread(anchored["id"])
    assert detail["suggestion"] == [{"old": "Some prose", "new": "Different prose"}]
    assert [entry["text"] for entry in detail["replies"]][-2:] == ["인용 앞을 다듬었습니다", "2판입니다"]

    missing = await call_comment(
        action="suggest", id=anchored["id"], rev=detail["rev"], text="x",
        changes=[{"old": "prose that is not there", "new": "y"}],
    )
    assert "not found in the source" in missing["error"]
    stale = await call_comment(
        action="suggest", id=anchored["id"], rev="deadbeef", text="x",
        changes=[{"old": "Some prose", "new": "y"}],
    )
    assert "stale" in stale["error"]

    # Withdrawing takes the proposal back without touching a single entry.
    await call_comment(
        action="withdraw", id=anchored["id"], rev=detail["rev"],
        text="이 제안은 접겠습니다",
    )
    detail = await reread(anchored["id"])
    assert "suggestion" not in detail
    # the reviewer's word, two proposals and the withdrawal, all still standing
    assert len(detail["replies"]) == 4
    await mcp.call_tool("write_comments", {"action": "delete", "id": anchored["id"]})

    second_added = await mcp.call_tool(
        "write_comments",
        {
            "action": "add",
            "text": "review second",
            "anchor": {"kind": "paper"},
        },
    )
    assert json.loads(second_added[0].text)["status"] == "open"


@pytest.mark.asyncio
async def test_an_added_thread_opens_with_its_proposal(client, bound_project, project):
    """When the reviewer asks for proposals left as comments, each thread the agent opens
    carries its proposal, and the reviewer applies it from there."""
    pytest.importorskip("mcp")
    from tex_mcp_web.mcp_server import create_server

    tc, server = client
    mcp = create_server(bound_project)

    async def call_comment(**payload):
        return json.loads((await mcp.call_tool("write_comments", payload))[0].text)

    def stored():
        return json.loads((project / ".tex-mcp-web" / "comments.json").read_text(encoding="utf-8"))["comments"]

    line = {"kind": "source_range", "file": "paper.tex", "start": 5, "end": 5}
    added = await call_comment(action="add", text="Plainer here.", anchor=line,
                               changes=[{"old": "Some prose", "new": "Plain prose"}])
    assert set(added) == {"id", "status", "rev"}
    read = json.loads((await mcp.call_tool("read_comments", {"ids": [added["id"]]}))[0].text)
    assert read["comments"][0]["suggestion"] == [{"old": "Some prose", "new": "Plain prose"}]
    assert read["comments"][0]["comment"] == "Plainer here."

    server.do_compile = AsyncMock()
    response = await tc.post(f"/comments/{added['id']}/apply-suggestion",
                             json={"updated": server.comments.get(added["id"]).updated})
    assert response.status == 200
    assert "Plain prose with \\cite{ref1}." in (project / "paper.tex").read_text(encoding="utf-8")

    # A proposal that cannot be written into the file opens no thread.
    paper = await call_comment(action="add", text="Everywhere.", anchor={"kind": "paper"},
                               changes=[{"old": "Plain prose", "new": "Prose"}])
    assert "place in the source is known" in paper["error"]
    missing = await call_comment(action="add", text="Here.", anchor=line,
                                 changes=[{"old": "prose that is not there", "new": "Prose"}])
    assert "not found in the source" in missing["error"]
    assert len(stored()) == 1

    # A field an action does not read is refused, not dropped.
    stray = await call_comment(action="reply", id=added["id"], text="Also here.",
                               changes=[{"old": "Plain prose", "new": "Prose"}])
    assert stray["error"] == "reply does not take changes"
    assert len(stored()[0]["thread"]) == 2



@pytest.mark.asyncio
async def test_image_full_page(client_with_pdf):
    tc, _ = client_with_pdf
    resp = await tc.get("/image?page=1&dpi=72")
    assert resp.status == 200
    assert resp.headers["Content-Type"] == "image/png"
    body = await resp.read()
    assert body.startswith(b"\x89PNG\r\n\x1a\n")


@pytest.mark.asyncio
async def test_image_bbox(client_with_pdf):
    tc, _ = client_with_pdf
    resp = await tc.get("/image?page=1&bbox=60,60,200,100&dpi=72")
    assert resp.status == 200
    body = await resp.read()
    assert body.startswith(b"\x89PNG\r\n\x1a\n")


@pytest.mark.asyncio
async def test_image_margin_controls_bbox_context(client_with_pdf):
    tc, _ = client_with_pdf
    exact_resp = await tc.get("/image?page=1&bbox=60,60,200,100&dpi=72&margin=0")
    expanded_resp = await tc.get(
        "/image?page=1&bbox=60,60,200,100&dpi=72&margin=24"
    )
    assert exact_resp.status == 200
    assert expanded_resp.status == 200
    exact = pymupdf.Pixmap(await exact_resp.read())
    expanded = pymupdf.Pixmap(await expanded_resp.read())
    assert expanded.width > exact.width
    assert expanded.height > exact.height


@pytest.mark.asyncio
async def test_image_rejects_invalid_margin(client_with_pdf):
    tc, _ = client_with_pdf
    resp = await tc.get("/image?page=1&bbox=60,60,200,100&margin=nope")
    assert resp.status == 400


@pytest.mark.asyncio
async def test_image_rejects_negative_margin(client_with_pdf):
    tc, _ = client_with_pdf
    resp = await tc.get("/image?page=1&bbox=60,60,200,100&margin=-1")
    assert resp.status == 400


@pytest.mark.asyncio
async def test_image_requires_one_target(client_with_pdf):
    tc, _ = client_with_pdf
    # Neither page nor source nor comment.
    resp = await tc.get("/image")
    assert resp.status == 400


@pytest.mark.asyncio
async def test_image_invalid_bbox(client_with_pdf):
    tc, _ = client_with_pdf
    resp = await tc.get("/image?page=1&bbox=garbage")
    assert resp.status == 400


@pytest.mark.asyncio
async def test_pdf_to_source_refuses_a_malformed_selection_and_a_pdf_without_synctex(client_with_pdf):
    """A PDF built without -synctex=1 records no source places, and the answer says so
    rather than that this one selection has none."""
    tc, server = client_with_pdf
    rects = [[60, 60, 200, 100]]
    bare = await tc.post("/synctex/pdf-to-source", json={"page": 1, "rects": rects, "pdf_digest": server.pdf_digest})
    assert bare.status == 409 and "built without SyncTeX" in (await bare.json())["error"]
    words = await tc.post("/synctex/source-to-pdf-words",
                          json={"file": "paper.tex", "line_start": 1, "line_end": 1, "text": "word"})
    assert words.status == 409 and "Press Compile" in (await words.json())["error"]
    for body in ({"page": 1, "rects": [], "pdf_digest": server.pdf_digest}, {"rects": rects, "pdf_digest": server.pdf_digest}):
        assert (await tc.post("/synctex/pdf-to-source", json=body)).status == 400


@pytest.mark.asyncio
async def test_image_comment_with_area_anchor(client_with_pdf):
    tc, server = client_with_pdf
    resp = await tc.post(
        "/comments",
        json={
            "anchor": {
                "kind": "area",
                "page": 1,
                "bbox": [60, 60, 200, 100],
                "pdf_digest": server.pdf_digest,
            },
            "text": "look at this",
        },
    )
    cid = (await resp.json())["id"]
    resp = await tc.get(f"/image?comment={cid}&dpi=72")
    assert resp.status == 200
    body = await resp.read()
    assert body.startswith(b"\x89PNG\r\n\x1a\n")


@pytest.mark.asyncio
async def test_text_selection_without_reverse_sync_remains_pdf_native(client_with_pdf):
    tc, server = client_with_pdf
    resp = await tc.post(
        "/comments",
        json={
            "anchor": {
                "kind": "text_selection",
                "quote": "Page 1",
                "selection": {
                    "page": 1,
                    "bbox": [70, 60, 110, 80],
                    "rects": [[70, 60, 110, 80]],
                },
                "pdf_digest": server.pdf_digest,
            },
            "text": "review this text",
        },
    )
    assert resp.status == 201
    data = await resp.json()
    assert "resolved_source" not in data
    assert "source_selector" not in data
    assert data["anchor"]["selection"]["rects"]


@pytest.mark.asyncio
async def test_text_selection_canonicalizes_text_engine_difference(client_with_pdf):
    tc, server = client_with_pdf
    from tex_mcp_web.comments import locate_pdf_quote

    selection = locate_pdf_quote(server.last_result.output_file, "Page 1")
    assert selection is not None
    resp = await tc.post(
        "/comments",
        json={
            "anchor": {
                "kind": "text_selection",
                "quote": "Page1",
                "selection": selection.to_dict(),
                "pdf_digest": server.pdf_digest,
            },
            "text": "review this text",
        },
    )

    assert resp.status == 201
    data = await resp.json()
    assert data["anchor"]["quote"] == "Page 1"


@pytest.mark.asyncio
async def test_a_selection_saved_while_the_pdf_is_rebuilt_is_refused_as_changed(client_with_pdf):
    """A compile writes the PDF in place while the page still shows the one before it,
    whose digest the server keeps until the compile ends. A selection saved meanwhile is
    refused as made on a PDF that changed, not checked against a file half written."""
    import pymupdf

    tc, server = client_with_pdf
    selection = {"page": 1, "bbox": [70, 60, 110, 80], "rects": [[70, 60, 110, 80]]}
    with pymupdf.open() as pdf:
        pdf.new_page().insert_text((72, 300), "Rebuilt")
        pdf.save(server.last_result.output_file)
    server.compiling = True
    for anchor in ({"kind": "text_selection", "quote": "Page 1", "selection": selection},
                   {"kind": "area", "page": 1, "bbox": [60, 60, 200, 100]}):
        resp = await tc.post("/comments", json={
            "anchor": {**anchor, "pdf_digest": server.pdf_digest}, "text": "review this"})
        assert resp.status == 409
        refusal = await resp.json()
        assert "being rebuilt" in refusal["error"] and refusal["reason"] == "rebuilding"
    assert server.comments.list() == []


@pytest.mark.asyncio
async def test_text_selection_records_verified_source(
    client_with_pdf, monkeypatch
):
    tc, server = client_with_pdf
    monkeypatch.setattr(
        "tex_mcp_web.server.selection_to_source_range",
        lambda pdf, page, rects, watch_dir: ("paper.tex", 5, 5),
    )
    resp = await tc.post(
        "/comments",
        json={
            "anchor": {
                "kind": "text_selection",
                "quote": "Page 1",
                "selection": {
                    "page": 1,
                    "bbox": [70, 60, 110, 80],
                    "rects": [[70, 60, 110, 80]],
                },
                "pdf_digest": server.pdf_digest,
            },
            "text": "review this text",
        },
    )

    assert resp.status == 201
    data = await resp.json()
    assert data["resolved_source"] == {
        "file": "paper.tex",
        "line_start": 5,
        "line_end": 5,
    }
    assert data["source_selector"]["exact"] == "Some prose with \\cite{ref1}."


@pytest.mark.asyncio
async def test_text_selection_rejects_old_pdf_digest(client_with_pdf):
    """A selection made on a PDF since rebuilt is refused with the reason that says a new
    selection will do. One the server has no PDF to check against is refused without it."""
    tc, server = client_with_pdf
    anchor = {
        "kind": "text_selection",
        "quote": "Page 1",
        "selection": {
            "page": 1,
            "bbox": [70, 60, 110, 80],
            "rects": [[70, 60, 110, 80]],
        },
    }
    resp = await tc.post("/comments", json={"anchor": {**anchor, "pdf_digest": "old"}, "text": "review this text"})
    assert resp.status == 409
    assert (await resp.json())["reason"] == "rebuilt"
    server.last_result.output_file = None
    resp = await tc.post("/comments", json={"anchor": {**anchor, "pdf_digest": server.pdf_digest},
                                            "text": "review this text"})
    assert resp.status == 409
    assert await resp.json() == {"error": "no PDF available"}


@pytest.mark.asyncio
async def test_image_comment_paper_anchor_rejects(client_with_pdf):
    tc, _ = client_with_pdf
    resp = await tc.post(
        "/comments",
        json={"anchor": {"kind": "paper"}, "text": "global"},
    )
    cid = (await resp.json())["id"]
    resp = await tc.get(f"/image?comment={cid}")
    assert resp.status == 400
    err = await resp.json()
    assert "paper" in err["error"].lower()


@pytest.mark.asyncio
async def test_image_unknown_comment(client_with_pdf):
    tc, _ = client_with_pdf
    resp = await tc.get("/image?comment=c-doesntexist")
    assert resp.status == 400


@pytest.mark.asyncio
async def test_image_no_pdf_returns_404(client):
    """Without a successful compile (no last_result.output_file), /image is 404."""
    tc, _ = client
    resp = await tc.get("/image?page=1")
    assert resp.status == 404


def test_clamp_dpi_in_range():
    from tex_mcp_web.server import _clamp_dpi
    assert _clamp_dpi(150) == 150
    assert _clamp_dpi("96") == 96


def test_clamp_dpi_caps_extreme_values():
    """Without clamping, ?dpi=10000 would let any caller allocate
    multi-gigabyte pixmaps and OOM the daemon."""
    from tex_mcp_web.server import _clamp_dpi
    assert _clamp_dpi(10000) == 600
    assert _clamp_dpi(0) == 36
    assert _clamp_dpi("99999") == 600


@pytest.mark.asyncio
async def test_image_extreme_dpi_clamped(client_with_pdf):
    """A request with dpi=99999 must succeed (clamped down) rather than OOM."""
    tc, _ = client_with_pdf
    resp = await tc.get("/image?page=1&dpi=99999")
    assert resp.status == 200
    body = await resp.read()
    assert body.startswith(b"\x89PNG\r\n\x1a\n")


# ---------------------------------------------------------------------------
# Pure helpers (factored out of the request handlers)
# ---------------------------------------------------------------------------


def test_parse_goto_target_recognizes_page_form():
    from tex_mcp_web.mcp_server import parse_goto_target

    assert parse_goto_target("p3", default_file="paper.tex") == {"page": 3}


def test_parse_goto_target_recognizes_bare_line_with_default_file():
    from tex_mcp_web.mcp_server import parse_goto_target

    assert parse_goto_target("42", default_file="paper.tex") == {
        "line": 42,
        "file": "paper.tex",
    }


def test_parse_goto_target_recognizes_file_line():
    from tex_mcp_web.mcp_server import parse_goto_target

    assert parse_goto_target("intro.tex:7", default_file="paper.tex") == {
        "file": "intro.tex",
        "line": 7,
    }


def test_parse_goto_target_falls_back_to_section():
    from tex_mcp_web.mcp_server import parse_goto_target

    assert parse_goto_target("Methods", default_file="paper.tex") == {
        "section": "Methods"
    }


def test_resolve_section_to_source_handles_eof(project):
    from tex_mcp_web.server import resolve_section_to_source
    from tex_mcp_web.structure import parse_structure

    structure = parse_structure(project)
    rs = resolve_section_to_source(
        structure, project, title="Methods", label="sec:methods"
    )
    assert rs is not None
    assert rs.file == "paper.tex"
    assert rs.line_start == 6  # \section{Methods}
    # End line should be the last line of the file (computed from EOF).
    total_lines = len((project / "paper.tex").read_text(encoding="utf-8").splitlines())
    assert rs.line_end == total_lines


def test_resolve_section_to_source_returns_none_for_unknown(project):
    from tex_mcp_web.server import resolve_section_to_source
    from tex_mcp_web.structure import parse_structure

    structure = parse_structure(project)
    assert (
        resolve_section_to_source(structure, project, title="Nonexistent", label=None)
        is None
    )


# ---------------------------------------------------------------------------
# Call agent
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_what_the_reviewer_writes_between_a_read_and_the_reply_still_reaches_the_agent(bound_project, project) -> None:
    """The reviewer writes again in a thread after the agent has read it and before the
    agent's reply lands. The reply answers what the agent had been given and says that
    words are left unread, so the later word still waits: the press counts it,
    read_comments(new=True) hands it over, and read_comments(unanswered=True) lists its
    thread until the agent answers it. What the agent read whole, or in a draft, and then
    answered is not handed to it again."""
    pytest.importorskip("mcp")
    from tex_mcp_web.comments import CommentStore, PaperAnchor
    from tex_mcp_web.mcp_server import create_server

    mcp = create_server(bound_project)
    store = CommentStore(project / ".tex-mcp-web" / "comments.json")
    server = TexMcpWebServer(Config(main="paper.tex", config_path=project / ".tex-mcp-web.yaml"))

    async def call(tool: str, **arguments) -> dict:
        return json.loads((await mcp.call_tool(tool, arguments))[0].text)

    async def new() -> list[tuple[str, list[str]]]:
        return [(c["id"], [e["text"] for e in c["entries"]]) for c in (await call("read_comments", new=True))["comments"]]

    async def unanswered() -> list[str]:
        return [c["id"] for c in (await call("read_comments", unanswered=True))["comments"]]

    async def reply(text: str) -> dict:
        told = await call("write_comments", action="reply", id=asked.id, text=text)
        assert told["id"] == asked.id
        return told

    def waits() -> bool:
        return bool(store.get(asked.id).waiting())

    asked = store.add(PaperAnchor(), "Tighten the opening.")
    assert await new() == [(asked.id, ["Tighten the opening."])]
    store.reply(asked.id, "And name the source.", author="human")
    assert (await reply("Tightened."))["note"] == (
        "Words were written in this thread after you last read it, which this reply does not answer. "
        "Read them with new or ids.")
    seen = (server._review_line(), await new(), await unanswered())
    assert "1 new comments" in seen[0], seen
    assert seen[1] == [(asked.id, ["And name the source."])], seen
    assert seen[2] == [asked.id], seen
    # Handed over, it is not new again, and it waits until the agent answers it.
    assert "no new comments" in server._review_line()
    assert await new() == [] and await unanswered() == [asked.id]
    assert "note" not in await reply("Named it.")
    assert await new() == [] and await unanswered() == []
    # How far it had read is the store's note, and the agent is not shown it.
    whole = (await call("read_comments", ids=[asked.id]))["comments"][0]
    assert "read_until" in store.get(asked.id).thread[-1].to_dict() and "read_until" not in json.dumps(whole)

    # Another connection reads where the thread was handed to from the project.
    for reading in ({"ids": [asked.id]}, {"ids": [asked.id], "save": True}):
        store.reply(asked.id, "One more thing.", author="human")
        await call("read_comments", **reading)
        store.reply(asked.id, "And another.", author="human")
        mcp = create_server(bound_project)
        await reply("Done.")
        assert await new() == [(asked.id, ["And another."])], reading
        await reply("Both done.")
        assert await new() == [] and await unanswered() == [], reading

    # A row of a listing that carries the one request not yet handed over, whole, hands its
    # thread over, and the reply made from it answers. A row that carries less does not: of
    # two requests it shows the last, and a long one it shows cut.
    async def listed() -> list[str]:
        return [c["request"] for c in (await call("read_comments", unanswered=True))["comments"]]

    store.reply(asked.id, "A short one.", author="human")
    assert await listed() == ["A short one."]
    assert "note" not in await reply("Did it.") and not waits() and await new() == []
    from tex_mcp_web.mcp_server import REQUEST_PREVIEW

    long = "Rewrite this paragraph so that it " + "says more " * 12 + "at the end."
    assert len(long) > REQUEST_PREVIEW
    for written, shown in ((["First of two.", "Second of two."], "Second of two."),
                           ([long], long[:REQUEST_PREVIEW] + "…")):
        for text in written:
            store.reply(asked.id, text, author="human")
        assert await listed() == [shown]
        assert "note" in await reply("Did that.") and waits(), written
        assert await new() == [(asked.id, written)]
        assert "note" not in await reply("Did those.") and not waits(), written


@pytest.mark.asyncio
async def test_a_write_that_takes_a_rev_is_refused_while_a_later_word_is_unread(bound_project, project) -> None:
    """A reply gives back its thread's rev, which says nothing changed after that reply,
    not that the agent has read what the reviewer wrote before it. A suggestion, a
    withdrawal and a draft for Overleaf made with that rev would answer words never
    handed over, and are refused until the agent has been handed them."""
    pytest.importorskip("mcp")
    from tex_mcp_web import overleaf
    from tex_mcp_web.comments import CommentStore, PaperAnchor
    from tex_mcp_web.mcp_server import create_server

    mcp = create_server(bound_project)
    store = CommentStore(project / ".tex-mcp-web" / "comments.json")

    async def call(tool: str, **arguments) -> dict:
        return json.loads((await mcp.call_tool(tool, arguments))[0].text)

    async def new() -> list[tuple[str, list[str]]]:
        return [(c["id"], [e["text"] for e in c["entries"]]) for c in (await call("read_comments", new=True))["comments"]]

    asked = store.add(PaperAnchor(), "Tighten the opening.", name="Ann")
    overleaf.ledger_path(project).write_text(json.dumps({"t1": {"comment": asked.id, "messages": 1}}),
                                             encoding="utf-8", newline="")
    assert await new() == [(asked.id, ["Tighten the opening."])]
    store.reply(asked.id, "And name the source.", author="human")
    rev = (await call("write_comments", action="reply", id=asked.id, text="Tightened."))["rev"]
    writes = ({"action": "suggest", "changes": [{"old": "Some prose", "new": "Prose"}]},
              {"action": "withdraw"}, {"action": "overleaf"})
    for write in writes:
        refused = await call("write_comments", id=asked.id, text="Shorter.", rev=rev, **write)
        assert "stale thread" in refused.get("error", ""), (write, refused)
    # An entry of its own is the agent's to rewrite whatever it has read.
    mine = store.get(asked.id).thread[-1].id
    rev = (await call("write_comments", action="edit", id=asked.id, entry=mine, text="Tightened it.", rev=rev))["rev"]

    assert await new() == [(asked.id, ["And name the source."])]
    for write in writes:
        told = await call("write_comments", id=asked.id, text="Shorter.", rev=rev, **write)
        assert "stale thread" not in told.get("error", ""), (write, told)
        rev = (await call("read_comments", ids=[asked.id]))["comments"][0]["rev"]


@pytest.mark.asyncio
async def test_a_press_counts_the_threads_new_gives_by_the_rule_unanswered_lists_by(bound_project, project) -> None:
    """Of eight open threads the reviewer wrote in, one waits for the agent: a suggestion
    applied asks nothing, and a draft for Overleaf answers what its thread said before it.
    The line a press prints, read_comments(new=True) and read_comments(unanswered=True)
    name that one alike. A word written after a draft makes its thread wait again. The
    press and new=True leave out what new=True has carried before, which unanswered=True
    still lists while it has no answer."""
    pytest.importorskip("mcp")
    from tex_mcp_web.comments import CommentStore, OverleafDraft, PaperAnchor
    from tex_mcp_web.mcp_server import create_server

    mcp = create_server(bound_project)

    async def ids(**arguments) -> list[str]:
        return [c["id"] for c in json.loads((await mcp.call_tool("read_comments", arguments))[0].text)["comments"]]

    store = CommentStore(project / ".tex-mcp-web" / "comments.json")
    server = TexMcpWebServer(Config(main="paper.tex", config_path=project / ".tex-mcp-web.yaml"))
    for n in range(4):
        asked = store.add(PaperAnchor(), f"Tighten sentence {n}.")
        proposed = store.suggest(asked.id, asked.updated, "Shorter.",
                                 lambda current: SuggestedEdit("paper.tex", [("Some prose", "Prose")]))
        applied = store.apply_suggestion(asked.id, proposed.updated, lambda current: ["paper.tex:5-5"])
        assert applied.thread[-1].applied and not applied.thread[-1].asks_agent
    drafted = []
    for n in range(3):
        brought = store.add(PaperAnchor(), f"Question {n} from a coauthor.", name="Ann")
        drafted.append(store.draft_overleaf(brought.id, brought.updated, OverleafDraft(f"Answer {n}."), {}))
    request = store.add(PaperAnchor(), "Add a citation here.")

    assert "1 new comments" in server._review_line()
    assert await ids(unanswered=True) == [request.id]
    assert await ids(new=True) == [request.id]

    store.reply(drafted[0].id, "And the figure?", author="human")
    assert "1 new comments" in server._review_line()
    assert await ids(new=True) == [drafted[0].id]
    assert await ids(unanswered=True) == [drafted[0].id, request.id]
    assert "no new comments" in server._review_line()


@pytest.mark.asyncio
async def test_a_suggestion_applied_is_told_to_the_agent_once(bound_project, project) -> None:
    """The reviewer applying a suggestion asks nothing, and the agent hears of it once: the
    press counts its thread, read_comments(new=True) carries the record with the lines it
    changed, and neither does again though no reply follows. unanswered=True, which lists
    what waits for an answer, leaves it out."""
    pytest.importorskip("mcp")
    from tex_mcp_web.comments import CommentStore, PaperAnchor
    from tex_mcp_web.mcp_server import create_server

    mcp = create_server(bound_project)

    async def read(**arguments) -> list[dict]:
        return json.loads((await mcp.call_tool("read_comments", arguments))[0].text)["comments"]

    store = CommentStore(project / ".tex-mcp-web" / "comments.json")
    server = TexMcpWebServer(Config(main="paper.tex", config_path=project / ".tex-mcp-web.yaml"))
    asked = store.add(PaperAnchor(), "Tighten it.")
    assert [told["id"] for told in await read(new=True)] == [asked.id]
    proposed = store.suggest(asked.id, store.get(asked.id).updated, "Shorter.",
                             lambda current: SuggestedEdit("paper.tex", [("Some prose", "Prose")]))
    assert "no new comments" in server._review_line()

    store.apply_suggestion(asked.id, proposed.updated, lambda current: ["paper.tex:5-5"])
    assert "1 new comments" in server._review_line()
    assert await read(unanswered=True) == []
    (told,) = await read(new=True)
    assert told["id"] == asked.id
    (entry,) = told["entries"]
    assert entry["applied"] is True and entry["edits"] == ["paper.tex:5-5"]
    assert "no new comments" in server._review_line()
    assert await read(new=True) == []


@pytest.mark.asyncio
async def test_a_suggestion_or_a_draft_rejected_is_told_to_the_agent_once(bound_project, project) -> None:
    """The reviewer turns down a suggestion, a draft of a reply for Overleaf and a draft of
    a new thread there. Each leaves the thread with a record that holds what was turned
    down, which the press counts and read_comments(new=True) carries once, and a thread
    read by its id still shows. None waits for an answer: a draft rejected has answered
    what came before it, and what the reviewer writes after it is asked as ever."""
    pytest.importorskip("mcp")
    from aiohttp.test_utils import TestClient, TestServer
    from tex_mcp_web import overleaf
    from tex_mcp_web.comments import CommentStore, OverleafDraft, PaperAnchor
    from tex_mcp_web.mcp_server import create_server

    mcp = create_server(bound_project)

    async def read(**arguments) -> list[dict]:
        return json.loads((await mcp.call_tool("read_comments", arguments))[0].text)["comments"]

    store = CommentStore(project / ".tex-mcp-web" / "comments.json")
    server = TexMcpWebServer(Config(main="paper.tex", config_path=project / ".tex-mcp-web.yaml"))
    client = TestClient(TestServer(server.app))
    await client.start_server()
    try:
        here = store.add(PaperAnchor(), "Tighten it.")
        brought = store.add(PaperAnchor(), "Could this be shorter?", name="Ann")
        opened = store.add(PaperAnchor(), "Ask her about the units.", for_overleaf=True)
        overleaf.ledger_path(project).write_text(json.dumps({"t1": {"comment": brought.id, "messages": 1}}), encoding="utf-8", newline="")
        assert len(await read(new=True)) == 3
        store.suggest(here.id, store.get(here.id).updated, "Shorter.",
                      lambda current: SuggestedEdit("paper.tex", [("Some prose", "Prose")]))
        store.draft_overleaf(brought.id, store.get(brought.id).updated, OverleafDraft("It is shorter now."), {})
        store.draft_overleaf(opened.id, store.get(opened.id).updated, OverleafDraft("Which units are these?"), {})
        assert "no new comments" in server._review_line()
        assert await read(unanswered=True) == []

        async def reject(what: str, comment_id: str, stamp: str | None = None) -> tuple[int, dict]:
            response = await client.post(f"/comments/{comment_id}/reject-{what}",
                                         json={"updated": stamp or store.get(comment_id).updated})
            return response.status, await response.json()

        # A card read before the thread changed, and one with nothing to reject, are refused.
        assert (await reject("suggestion", here.id, here.updated))[0] == 409
        assert (await reject("draft", here.id))[0] == 409
        assert (await reject("suggestion", brought.id))[0] == 409

        status, told = await reject("suggestion", here.id)
        assert status == 200 and "suggestion" not in told and "awaits_agent" not in told
        assert told["thread"][-1]["text"] == "Rejected suggestion.\n− Some prose\n+ Prose"
        for comment_id in (brought.id, opened.id):
            status, told = await reject("draft", comment_id)
            assert status == 200 and "overleaf_draft" not in told and "awaits_agent" not in told
        assert told["thread"][-1]["text"] == "Rejected draft for Overleaf.\nWhich units are these?"
        # The thread started for Overleaf stays one, for the agent to draft again.
        assert store.get(opened.id).for_overleaf

        # The record is not the reviewer's word to rewrite.
        edited = await client.post(f"/comments/{here.id}/edit", json={"index": 2, "text": "Never mind."})
        assert edited.status >= 400

        assert "3 new comments" in server._review_line()
        assert await read(unanswered=True) == []
        fresh = {told["id"]: told["entries"] for told in await read(new=True)}
        assert set(fresh) == {here.id, brought.id, opened.id}
        assert all(len(entries) == 1 and entries[0]["rejected"] is True for entries in fresh.values())
        assert "no new comments" in server._review_line()
        assert await read(new=True) == []
        # Read whole later, each thread still says what was turned down.
        whole = {told["id"]: told for told in await read(ids=[here.id, brought.id, opened.id])}
        assert whole[here.id]["replies"][-1]["text"].startswith("Rejected suggestion.")
        assert whole[brought.id]["replies"][-1] == {**whole[brought.id]["replies"][-1], "rejected": True,
                                                    "text": "Rejected draft for Overleaf.\nIt is shorter now."}
        assert whole[opened.id]["new_thread"] is True and "overleaf_draft" not in whole[opened.id]

        # Why, the reviewer says in a reply, which asks the agent as any reply does.
        store.reply(brought.id, "Too curt for her.", author="human")
        (asked,) = await read(unanswered=True)
        assert asked["id"] == brought.id
        (told,) = await read(new=True)
        assert [entry["text"] for entry in told["entries"]] == ["Too curt for her."]
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_a_suggestion_applied_on_a_thread_from_overleaf_waits_while_it_has_no_draft(bound_project,
                                                                                         project) -> None:
    """Applying a suggestion asks nothing of the agent on a thread of the page's own. On a
    thread from Overleaf with no draft it waits, for the agent to draft the reply the change
    calls for, and a draft, there before or written after, answers it."""
    pytest.importorskip("mcp")
    from tex_mcp_web import overleaf
    from tex_mcp_web.comments import CommentStore, OverleafDraft, PaperAnchor
    from tex_mcp_web.mcp_server import create_server

    mcp = create_server(bound_project)

    async def read(**arguments) -> dict[str, list[str]]:
        told = json.loads((await mcp.call_tool("read_comments", arguments))[0].text)["comments"]
        return {c["id"]: [e["text"] for e in c.get("entries", [])] for c in told}

    store = CommentStore(project / ".tex-mcp-web" / "comments.json")
    server = TexMcpWebServer(Config(main="paper.tex", config_path=project / ".tex-mcp-web.yaml"))
    here = store.add(PaperAnchor(), "Tighten it.")
    brought = store.add(PaperAnchor(), "Could this be shorter?", name="Ann")
    drafted = store.add(PaperAnchor(), "And this one?", name="Ann")
    overleaf.ledger_path(project).write_text(json.dumps({"t1": {"comment": brought.id, "messages": 1},
                                                         "t2": {"comment": drafted.id, "messages": 1}}), encoding="utf-8", newline="")
    for asked in (here, brought, drafted):
        proposed = store.suggest(asked.id, asked.updated, "Shorter.",
                                 lambda current: SuggestedEdit("paper.tex", [("Some prose", "Prose")]))
        if asked is drafted:
            proposed = store.draft_overleaf(drafted.id, proposed.updated, OverleafDraft("Shortened it."), {})
        store.apply_suggestion(asked.id, proposed.updated, lambda current: ["paper.tex:5-5"])

    assert "1 new comments" in server._review_line()
    assert list(await read(unanswered=True)) == [brought.id]
    assert await read(new=True) == {brought.id: ["Applied suggestion."]}
    store.draft_overleaf(brought.id, store.get(brought.id).updated, OverleafDraft("Shortened it."), {})
    assert await read(unanswered=True) == {}


@pytest.mark.asyncio
async def test_the_page_answers_only_its_own_pages_at_localhost(client) -> None:
    """Another site open in the browser cannot act through the page: what its page sends
    carries its origin and is turned away, and so is a request addressed by another name,
    as from a site that points its name at this machine. The page's own requests, at any
    of this machine's names, and a tool's, with no origin, are answered."""
    test_client, server = client
    here = f"{test_client.server.host}:{test_client.server.port}"
    assert (await test_client.post("/review-request", headers={"Origin": "https://example.com"})).status == 403
    assert (await test_client.post("/review-request", headers={"Origin": "null"})).status == 403
    assert (await test_client.get("/paper", headers={"Host": f"example.com:{test_client.server.port}"})).status == 403
    assert server.review.calls == 0
    assert (await test_client.post("/review-request", headers={"Origin": f"http://{here}"})).status == 200
    assert (await test_client.get("/paper", headers={"Host": f"localhost:{test_client.server.port}",
                                                      "Origin": f"http://localhost:{test_client.server.port}"})).status == 200
    assert (await test_client.get("/paper")).status == 200
    assert server.review.calls == 1


@pytest.mark.asyncio
async def test_call_button_wakes_a_parked_waiter_and_keeps_an_early_press(client) -> None:
    """The reviewer's press is an interrupt, not a message the agent must be listening for.
    The server keeps the press count and the consumption watermark, so a press made while
    nobody waits answers the next wait at once. The watermark moves only on the waiter's
    ack, so until the ack lands the press is offered again."""
    from tex_mcp_web.comments import PaperAnchor

    test_client, server = client
    wait = f"/wait-review?listener=one&pid={os.getpid()}"

    # Presses with nobody parked are kept, and coalesce into the next wait.
    reply = await (await test_client.post("/review-request")).json()
    assert reply == {"calls": 1, "delivered": False}
    reply = await (await test_client.post("/review-request")).json()
    assert reply == {"calls": 2, "delivered": False}
    early = await test_client.get(wait)
    assert early.status == 200
    assert early.headers["X-Press"] == "2"
    line = await early.text()
    assert line.startswith("[review] reviewer called (press #2)")
    assert "read_comments(new=True)" in line
    # The line counts threads with words for the agent it has not answered: a count of open
    # threads sent an agent to read one it had already answered.
    assert "no new comments" in line
    asked = server.comments.add(PaperAnchor(), "Is this right?")
    assert "1 new comments" in server._review_line()
    server.comments.reply(asked.id, "Yes, checked.", author="agent")
    assert "no new comments" in server._review_line()
    # A reply sent to Overleaf is for the people there, so its thread waits for them.
    server.comments.reply(asked.id, "Sure?", author="human")
    assert "1 new comments" in server._review_line()
    server.comments.sent_to_overleaf(asked.id, "Thanks, fixed!", "", None)
    assert "no new comments" in server._review_line()

    # Not acked yet (the line may never have reached the harness), so it is offered again.
    again = await test_client.get(wait)
    assert again.status == 200
    assert again.headers["X-Press"] == "2"

    # Acked means consumed: the same waiter restarted parks rather than replaying.
    acked = await (await test_client.post("/wait-review/ack?upto=2")).json()
    assert acked == {"calls": 2, "consumed": 2}
    server.review.POLL_TIMEOUT = 0.05
    assert (await test_client.get(wait)).status == 204
    server.review.POLL_TIMEOUT = Calls.POLL_TIMEOUT

    # A parked waiter is released by the press.
    parked = asyncio.ensure_future(test_client.get(wait))
    for _ in range(50):
        if server.review.waiters == 1:
            break
        await asyncio.sleep(0.02)
    assert server.review.waiters == 1
    reply = await (await test_client.post("/review-request")).json()
    assert reply == {"calls": 3, "delivered": True}
    released = await parked
    assert released.status == 200
    assert (await released.text()).startswith("[review] reviewer called (press #3)")
    assert server.review.waiters == 0

    # An ack from a script that outlived a server restart clamps to what exists and a
    # stale repeat never moves the watermark back.
    over = await (await test_client.post("/wait-review/ack?upto=9")).json()
    assert over == {"calls": 3, "consumed": 3}
    stale = await (await test_client.post("/wait-review/ack?upto=1")).json()
    assert stale == {"calls": 3, "consumed": 3}
    server.review.POLL_TIMEOUT = 0.05
    assert (await test_client.get(wait)).status == 204


@pytest.mark.asyncio
async def test_presses_survive_a_server_restart(client) -> None:
    """The counters persist, so a press made before a restart is still on offer to the
    next server, and an ack it received is remembered too."""
    test_client, server = client
    await test_client.post("/review-request")
    reborn = TexMcpWebServer(server.config)
    assert (reborn.review.calls, reborn.review.consumed) == (1, 0)
    reborn.review.POLL_TIMEOUT = 0.05
    second_client = TestClient(TestServer(reborn.app))
    await second_client.start_server()
    try:
        offered = await second_client.get(f"/wait-review?listener=one&pid={os.getpid()}")
        assert offered.status == 200
        assert offered.headers["X-Press"] == "1"
        await second_client.post("/wait-review/ack?upto=1")
        third = TexMcpWebServer(server.config)
        assert (third.review.calls, third.review.consumed) == (1, 1)
    finally:
        await second_client.close()



@pytest.mark.asyncio
async def test_a_restarted_server_keeps_the_waiter_that_still_runs(client) -> None:
    """A server started again, as when the session that ran it ends or an update replaces
    it, still sends presses to the waiter that had them while that waiter runs: a session
    starting the server meanwhile does not take them, and the waiter coming back hears of no
    takeover. A waiter that ended is forgotten, and the first session to come listens."""
    test_client, server = client
    server.review.POLL_TIMEOUT = 0.05
    waiter = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        await test_client.get(f"/wait-review?listener=one&pid={waiter.pid}")
        reborn = TexMcpWebServer(server.config)
        reborn.review.POLL_TIMEOUT = 0.05
        second_client = TestClient(TestServer(reborn.app))
        await second_client.start_server()
        try:
            refused = await second_client.post("/wait-review/listen?listener=two&if_free=1")
            assert await refused.json() == {"listening": False}
            back = await second_client.get(f"/wait-review?listener=one&pid={waiter.pid}")
            assert back.status == 204
        finally:
            await second_client.close()
    finally:
        waiter.kill()
        waiter.wait()
    third = TexMcpWebServer(server.config)
    assert third.review.listener is None
    third_client = TestClient(TestServer(third.app))
    await third_client.start_server()
    try:
        taken = await third_client.post("/wait-review/listen?listener=two&if_free=1")
        assert await taken.json() == {"listening": True}
    finally:
        await third_client.close()

@pytest.mark.asyncio
async def test_presses_go_to_one_listener(client) -> None:
    """Two sessions answering one press would edit the same threads, so a press goes to
    one waiter: the one asked to listen last, or else the one that listened first. A
    waiter whose place is taken hears so once, with no press to ack."""
    test_client, server = client
    pid = os.getpid()

    # A waiter with no listener named before it is the one.
    parked = asyncio.ensure_future(test_client.get(f"/wait-review?listener=one&pid={pid}"))
    for _ in range(50):
        if server.review.waiters == 1:
            break
        await asyncio.sleep(0.02)
    assert server.review.listener == "one"
    # A session starting up leaves the presses to a waiter that runs.
    refused = await test_client.post("/wait-review/listen?listener=two&if_free=1")
    assert await refused.json() == {"listening": False}
    # A session asked to listen takes them, and the parked waiter hears it at once.
    taken = await test_client.post("/wait-review/listen?listener=two")
    assert await taken.json() == {"listening": True}
    moved = await parked
    assert moved.headers["X-Moved"] == "1" and "X-Press" not in moved.headers
    assert (await moved.text()).startswith("[moved] another session took over listening")

    await test_client.post("/review-request")
    offered = await test_client.get(f"/wait-review?listener=two&pid={pid}")
    assert offered.headers["X-Press"] == "1"
    assert (await test_client.get(f"/wait-review?listener=one&pid={pid}")).headers["X-Moved"] == "1"
    await test_client.post("/wait-review/ack?upto=1")

    # A listener whose waiter has ended leaves the presses to the next session that starts.
    ended = await asyncio.create_subprocess_exec("true")
    await ended.wait()
    server.review.POLL_TIMEOUT = 0.05
    assert (await test_client.get(f"/wait-review?listener=two&pid={ended.pid}")).status == 204
    started = await test_client.post("/wait-review/listen?listener=three&if_free=1")
    assert await started.json() == {"listening": True}
    # One that was just named has a while to start its waiter before it counts as ended.
    early = await test_client.post("/wait-review/listen?listener=four&if_free=1")
    assert await early.json() == {"listening": False}
    server.review.LISTENER_START = 0
    late = await test_client.post("/wait-review/listen?listener=four&if_free=1")
    assert await late.json() == {"listening": True}


@pytest.mark.asyncio
async def test_a_waiter_its_own_session_replaced_hears_that_this_session_listens_on(client, monkeypatch) -> None:
    """tex-mcp started again in a session listens with a new waiter. The waiter the session
    ran before hears that its own session took the presses, and one in another session
    hears that another did."""
    from tex_mcp_web.shared import plugin_monitor

    test_client, server = client
    pid = os.getpid()
    monkeypatch.setattr(plugin_monitor, "session_of", lambda waiter: {pid: 111}.get(waiter))
    await test_client.post("/wait-review/listen?listener=one&session=111")
    parked = asyncio.ensure_future(test_client.get(f"/wait-review?listener=one&pid={pid}"))
    for _ in range(50):
        if server.review.waiters == 1:
            break
        await asyncio.sleep(0.02)
    await test_client.post("/wait-review/listen?listener=two&session=111")
    moved = await parked
    assert moved.headers["X-Moved"] == "1"
    assert await moved.text() == "[moved] this session listens for Call agent with a newer waiter, so this one ends"
    await test_client.post("/wait-review/listen?listener=three&session=222")
    taken = await test_client.get(f"/wait-review?listener=two&pid={pid}")
    assert (await taken.text()).startswith("[moved] another session took over listening")


@pytest.mark.asyncio
async def test_of_two_waiters_by_one_listener_the_one_started_last_takes_the_presses(client) -> None:
    """Antigravity keeps one MCP process, and so one listener, for every conversation its agent
    opens. A conversation asked to listen after another runs a second waiter by the same
    listener while the first runs on: a press goes to the one started last alone, and the
    earlier one hears that this session listens with a newer waiter."""
    test_client, server = client
    sleeper = [sys.executable, "-c", "import time; time.sleep(60)"]
    older = subprocess.Popen(sleeper)
    await asyncio.sleep(0.2)
    newer = subprocess.Popen(sleeper)
    try:
        await test_client.post("/wait-review/listen?listener=one")
        parked = asyncio.ensure_future(test_client.get(f"/wait-review?listener=one&pid={older.pid}"))
        for _ in range(50):
            if server.review.waiters == 1:
                break
            await asyncio.sleep(0.02)
        await test_client.post("/wait-review/listen?listener=one")
        waiting = asyncio.ensure_future(test_client.get(f"/wait-review?listener=one&pid={newer.pid}"))
        moved = await parked
        assert moved.headers["X-Moved"] == "1" and "X-Press" not in moved.headers
        assert await moved.text() == "[moved] this session listens for Call agent with a newer waiter, so this one ends"
        await test_client.post("/review-request")
        offered = await waiting
        assert offered.headers["X-Press"] == "1"
        again = await test_client.get(f"/wait-review?listener=one&pid={older.pid}")
        assert again.headers["X-Moved"] == "1"
    finally:
        for process in (older, newer):
            process.kill()
            process.wait()


@pytest.mark.asyncio
@pytest.mark.parametrize("sink", [None, "codex", "antigravity"])
async def test_listen(bound_project, project, monkeypatch, sink):
    """The tool writes the waiter next to the comment store; run against the live review
    server, it prints one line for a press already waiting and acks it, or hands the line to
    the Codex thread or the Antigravity conversation it was given, and acks it once taken."""
    pytest.importorskip("mcp")
    import subprocess
    import time
    import os

    import aiohttp

    from tex_mcp_web.mcp_server import create_server

    mcp = create_server(bound_project)
    context = SimpleNamespace(session=SimpleNamespace(client_params=SimpleNamespace(
        clientInfo=SimpleNamespace(name="claude-code"))))
    monkeypatch.setattr(mcp, "get_context", lambda: context)
    result = json.loads((await mcp.call_tool("listen", {}))[0].text)
    # The waiter is Python, the same on every system: the interpreter the server runs in.
    command = shlex.split(result["command"])
    assert command[:3] == [Path(sys.executable).as_posix(), "-m", "tex_mcp_web.waiter"]
    assert command[3] == str(bound_project.require_shared().port) and len(command) == 5
    # Claude Code's Monitor takes command, description and timeout_ms (at most 30 minutes).
    assert "Monitor" in result["how"] and "persistent" not in result["how"]
    assert 'description="' in result["how"] and "timeout_ms=1800000" in result["how"]
    assert "write_stdin" not in result["how"]
    # An expiry is not restarted: an agent cannot tell whether the user is still there.
    assert "When it expires, leave it stopped" in result["how"]
    for name in ("codex-mcp-client", "antigravity-client", "other-client"):
        context.session.client_params.clientInfo.name = name
        selected = json.loads((await mcp.call_tool("listen", {}))[0].text)
        assert "Monitor" not in selected["how"]
        assert "the user asks" in selected["how"]
        assert ("codex queue" in selected["how"]) == (name == "codex-mcp-client")
        assert ('sandbox_permissions="require_escalated"' in selected["how"]) == (name == "codex-mcp-client")
        assert ("agentapi send-message" in selected["how"]) == (name == "antigravity-client")
        assert ("BypassSandbox=true" in selected["how"]) == (name == "antigravity-client")
    tool = next(t for t in await mcp.list_tools() if t.name == "listen")
    assert "ctx" not in tool.inputSchema["properties"]

    base = bound_project.base_url()
    async with aiohttp.ClientSession() as session:
        async with session.post(f"{base}/review-request") as response:
            assert (await response.json()) == {"calls": 1, "delivered": False}

    args = []
    if sink and os.name == "nt":
        pytest.skip(f"the stand-in for {sink} is a shell script, which Windows does not run as a program")
    if sink == "codex":
        stub = project / "codex"
        stub.write_text("#!/bin/sh\n"
                        '[ "$1" = queue ] && [ "$2" = --thread ] && [ "$3" = test-thread ] && [ "$4" = --message ] || exit 2\n'
                        '[ -f "$0.ready" ] || { touch "$0.failed"; exit 1; }\n'
                        'printf "%s\\n" "$5" | tail -n +2\n', encoding="utf-8", newline="")
        stub.chmod(0o755)
        monkeypatch.setenv("PATH", f"{project}:{os.environ['PATH']}")
        args = ["--codex", "test-thread"]
    if sink == "antigravity":
        # Antigravity names the program that sends into a conversation in the environment of
        # the commands its agent runs.
        stub = project / "agy"
        stub.write_text("#!/bin/sh\n"
                        '[ "$1" = agentapi ] && [ "$2" = send-message ] && [ "$3" = -- ] && [ "$4" = test-conversation ] || exit 2\n'
                        '[ -f "$0.ready" ] || { touch "$0.failed"; exit 1; }\n'
                        'printf "%s\\n" "$5" | tail -n +2 > "$0.part" && mv "$0.part" "$0.sent"\n', encoding="utf-8", newline="")
        stub.chmod(0o755)
        monkeypatch.setenv("ANTIGRAVITY_AGENTAPI_EXE", str(stub))
        args = ["--antigravity", "test-conversation"]
    # Each listen() call names a new listener, and the last one is the one presses go to.
    waiter = subprocess.Popen([*shlex.split(selected["command"]), *args], stdout=subprocess.PIPE, text=True)
    try:
        if sink:
            deadline = time.monotonic() + 5
            while not Path(f"{stub}.failed").exists() and time.monotonic() < deadline:
                await asyncio.sleep(0.02)
            assert Path(f"{stub}.failed").exists()
            state_path = project / ".tex-mcp-web" / "review-state.json"
            assert json.loads(state_path.read_text(encoding="utf-8"))["consumed"] == 0
            Path(f"{stub}.ready").touch()
        if sink == "antigravity":
            # The waiter sends a refused line again 5 seconds later, so wait well past that.
            deadline = time.monotonic() + 20
            while not Path(f"{stub}.sent").exists() and time.monotonic() < deadline:
                await asyncio.sleep(0.02)
            line = Path(f"{stub}.sent").read_text(encoding="utf-8")
        else:
            line = waiter.stdout.readline()
        assert line.startswith("[review] reviewer called (press #1)")
        state_path = project / ".tex-mcp-web" / "review-state.json"
        def counted():
            state = json.loads(state_path.read_text(encoding="utf-8"))
            return state["calls"], state["consumed"]
        for _ in range(100):
            if counted() == (1, 1):
                break
            time.sleep(0.05)
        assert counted() == (1, 1)
    finally:
        waiter.kill()
        waiter.wait()


@needs_posix_monitor
@pytest.mark.asyncio
async def test_listen_hands_the_waiter_to_the_plugin_monitor(bound_project, project, monkeypatch, tmp_path):
    """In a session the plugin's monitor serves, listen() hands it the waiter and tells the
    agent not to start one, and the monitor passes a press on as the waiter prints it."""
    pytest.importorskip("mcp")
    import os
    import shlex

    import aiohttp

    from tex_mcp_web.shared import plugin_monitor
    from tex_mcp_web.mcp_server import create_server

    cache = tmp_path / "cache"
    monkeypatch.setattr(TOOL, "monitors", cache / "tex-mcp-web" / "monitor")
    session = await asyncio.create_subprocess_exec("sleep", "60")
    monkeypatch.setattr(plugin_monitor, "claude_pid", lambda: session.pid)
    monitor = await asyncio.create_subprocess_exec(
        "sh", str(Path(__file__).parents[1] / "plugin" / "monitors" / "review.sh"), str(session.pid),
        stdout=asyncio.subprocess.PIPE, env={**os.environ, "XDG_CACHE_HOME": str(cache)})
    try:
        record = TOOL.monitors / f"{session.pid}.monitor"
        for _ in range(50):
            if record.exists():
                break
            await asyncio.sleep(0.1)
        assert int(record.read_text(encoding="utf-8")) == monitor.pid
        mcp = create_server(bound_project)
        context = SimpleNamespace(session=SimpleNamespace(client_params=SimpleNamespace(
            clientInfo=SimpleNamespace(name="claude-code"))))
        monkeypatch.setattr(mcp, "get_context", lambda: context)
        result = json.loads((await mcp.call_tool("listen", {}))[0].text)
        assert "plugin's monitor runs the command" in result["how"]
        assert "Monitor(" not in result["how"] and "On [review]" in result["how"]
        handed = (TOOL.monitors / f"{session.pid}.command").read_text(encoding="utf-8").splitlines()
        assert handed[1] == result["command"]
        async with aiohttp.ClientSession() as client:
            async with client.post(f"{bound_project.base_url()}/review-request") as response:
                assert (await response.json())["calls"] == 1
        line = await asyncio.wait_for(monitor.stdout.readline(), 15)
        assert line.decode().startswith("[review] reviewer called (press #1)")
        # The session ending ends the monitor, its waiter, and its record.
        session.kill()
        await asyncio.wait_for(monitor.wait(), 10)
        assert not record.exists()
    finally:
        for process in (session, monitor):
            if process.returncode is None:
                process.kill()
                await process.wait()


@needs_posix_monitor
@pytest.mark.asyncio
async def test_a_session_with_the_plugin_listens_from_its_start(bound_project, project, monkeypatch, tmp_path):
    """Where the plugin's monitor runs for the session, the server starts listening with
    no listen() call, unless another session listens to the paper already."""
    pytest.importorskip("mcp")
    import aiohttp

    from tex_mcp_web.shared import plugin_monitor
    from tex_mcp_web.mcp_server import create_server
    from tex_mcp_web.shared.listening import listen_from_start

    cache = tmp_path / "cache"
    monkeypatch.setattr(TOOL, "monitors", cache / "tex-mcp-web" / "monitor")
    session = await asyncio.create_subprocess_exec("sleep", "60")
    monkeypatch.setattr(plugin_monitor, "claude_pid", lambda: session.pid)
    monitor = await asyncio.create_subprocess_exec(
        "sh", str(Path(__file__).parents[1] / "plugin" / "monitors" / "review.sh"), str(session.pid),
        stdout=asyncio.subprocess.PIPE, env={**os.environ, "XDG_CACHE_HOME": str(cache)})
    try:
        shared = bound_project.require_shared()
        base = bound_project.base_url()
        handed = TOOL.monitors / f"{session.pid}.command"
        async with aiohttp.ClientSession() as client:
            async with client.post(f"{base}/wait-review/listen?listener=other") as response:
                assert (await response.json())["listening"]
            await asyncio.to_thread(listen_from_start, TOOL, shared.port)
            assert not handed.exists()
            # The other session never started its waiter: this one listens in its place.
            shared.server.review.LISTENER_START = 0
            await asyncio.to_thread(listen_from_start, TOOL, shared.port)
            assert shlex.split(handed.read_text(encoding="utf-8").splitlines()[1])[1:3] == ["-m", "tex_mcp_web.waiter"]
            async with client.post(f"{base}/review-request") as response:
                assert (await response.json())["calls"] == 1
        line = await asyncio.wait_for(monitor.stdout.readline(), 15)
        assert line.decode().startswith("[review] reviewer called (press #1)")
        # Asked to listen again, the session restarts its waiter, which hears of no takeover.
        mcp = create_server(bound_project)
        context = SimpleNamespace(session=SimpleNamespace(client_params=SimpleNamespace(
            clientInfo=SimpleNamespace(name="claude-code"))))
        monkeypatch.setattr(mcp, "get_context", lambda: context)
        told = json.loads((await mcp.call_tool("listen", {}))[0].text)
        assert "plugin's monitor runs the command" in told["how"]
        async with aiohttp.ClientSession() as client:
            async with client.post(f"{base}/review-request") as response:
                assert (await response.json())["calls"] == 2
        line = await asyncio.wait_for(monitor.stdout.readline(), 15)
        assert line.decode().startswith("[review] reviewer called (press #2)")
        session.kill()
        await asyncio.wait_for(monitor.wait(), 10)
    finally:
        for process in (session, monitor):
            if process.returncode is None:
                process.kill()
                await process.wait()


@needs_posix_monitor
@pytest.mark.asyncio
async def test_a_session_that_starts_the_server_again_listens_again(bound_project, project, monkeypatch, tmp_path):
    """A session that came to a paper another session served and listened to leaves it
    alone. When that session dies with the server and its waiter, the next tool call here
    starts the server again and listens from the start again, so a press reaches a waiter."""
    pytest.importorskip("mcp")
    import signal
    import sys

    from tex_mcp_web.shared import plugin_monitor
    from tex_mcp_web.mcp_client import ProjectBinding
    from tex_mcp_web.mcp_server import _listen_in_background

    cache = tmp_path / "cache"
    monkeypatch.setattr(TOOL, "monitors", cache / "tex-mcp-web" / "monitor")
    session = await asyncio.create_subprocess_exec("sleep", "60")
    monkeypatch.setattr(plugin_monitor, "claude_pid", lambda: session.pid)
    monitor = await asyncio.create_subprocess_exec(
        "sh", str(Path(__file__).parents[1] / "plugin" / "monitors" / "review.sh"), str(session.pid),
        stdout=asyncio.subprocess.PIPE, env={**os.environ, "XDG_CACHE_HOME": str(cache)})
    # The other session serves the paper and keeps a waiter parked on it.
    other = await asyncio.create_subprocess_exec(
        sys.executable, "-c",
        "import os, sys, urllib.request\n"
        "from pathlib import Path\n"
        "from tex_mcp_web.config import load_config\n"
        "from tex_mcp_web.mcp_client import SharedProjectServer\n"
        "shared = SharedProjectServer(load_config(Path(sys.argv[1])))\n"
        "shared.ensure()\n"
        "base = f'http://127.0.0.1:{shared.port}'\n"
        "urllib.request.urlopen(urllib.request.Request(f'{base}/wait-review/listen?listener=other', method='POST'))\n"
        "print('serving', flush=True)\n"
        "while True:\n"
        "    urllib.request.urlopen(f'{base}/wait-review?listener=other&pid={os.getpid()}', timeout=120).read()\n",
        str(project / ".tex-mcp-web.yaml"),
        stdout=asyncio.subprocess.PIPE, env={**os.environ, "PYTHONPATH": str(Path(__file__).parents[1])})
    binding = ProjectBinding(project, on_serve=_listen_in_background)
    try:
        assert (await asyncio.wait_for(other.stdout.readline(), 30)).rstrip(b"\r\n") == b"serving"
        record = TOOL.monitors / f"{session.pid}.monitor"
        for _ in range(50):
            if record.exists():
                break
            await asyncio.sleep(0.1)
        handed = TOOL.monitors / f"{session.pid}.command"
        shared = await asyncio.to_thread(binding.connect)
        assert shared.server is None
        await asyncio.sleep(2)
        assert not handed.exists()
        # The other session ends outright, and its server and waiter with it.
        other.send_signal(signal.SIGKILL)
        await other.wait()
        await asyncio.to_thread(binding.connect)
        assert shared.server is not None
        for _ in range(150):
            if shared.server.review.waiters == 1:
                break
            await asyncio.sleep(0.1)
        assert shared.server.review.waiters == 1
    finally:
        await asyncio.to_thread(binding.stop)
        # TERM lets the monitor stop the waiter it runs.
        if monitor.returncode is None:
            monitor.terminate()
            await monitor.wait()
        for process in (other, session):
            if process.returncode is None:
                process.kill()
                await process.wait()


@needs_posix_monitor
@pytest.mark.asyncio
async def test_a_monitor_killed_outright_leaves_nothing_a_later_session_takes(monkeypatch, tmp_path):
    """A monitor killed outright leaves its record and the last command. A pid in that record
    now held by another process is no monitor, and the next monitor for a session with the
    same pid drops the command before it records itself."""
    from tex_mcp_web.shared import plugin_monitor

    cache = tmp_path / "cache"
    monkeypatch.setattr(TOOL, "monitors", cache / "tex-mcp-web" / "monitor")
    TOOL.monitors.mkdir(parents=True)
    session = await asyncio.create_subprocess_exec("sleep", "60")
    other = await asyncio.create_subprocess_exec("sleep", "60")
    monkeypatch.setattr(plugin_monitor, "claude_pid", lambda: session.pid)
    record = TOOL.monitors / f"{session.pid}.monitor"
    handed = TOOL.monitors / f"{session.pid}.command"
    record.write_text(f"{other.pid}\n", encoding="utf-8", newline="")
    handed.write_text("1\necho left over\n", encoding="utf-8", newline="")
    monitor = None
    try:
        assert plugin_monitor.monitored_session(TOOL) is None
        monitor = await asyncio.create_subprocess_exec(
            "sh", str(Path(__file__).parents[1] / "plugin" / "monitors" / "review.sh"), str(session.pid),
            stdout=asyncio.subprocess.PIPE, env={**os.environ, "XDG_CACHE_HOME": str(cache)})
        for _ in range(50):
            if record.read_text(encoding="utf-8").strip() == str(monitor.pid):
                break
            await asyncio.sleep(0.1)
        assert plugin_monitor.monitored_session(TOOL) == session.pid
        assert not handed.exists()
    finally:
        for process in (monitor, other, session):
            if process is not None and process.returncode is None:
                process.kill()
                await process.wait()


@pytest.mark.asyncio
async def test_exact_source_selection_revision_and_save(client, project):
    tc, server = client
    source = await (await tc.get("/source?path=paper.tex")).json()
    anchor = {"kind": "source_range", "file": "paper.tex", "line_start": 5,
              "line_end": 5, "column_start": 5, "column_end": 10}
    response = await tc.post("/comments", json={"anchor": anchor, "text": "clarify",
                                             "source_revision": source["revision"]})
    assert response.status == 201
    comment = await response.json()
    assert comment["source_selector"]["exact"] == "prose"
    assert comment["resolved_source"]["column_start"] == 5
    # The same source text moves down and right with automatic compilation off.
    changed = source["text"].replace("Some prose", "\nSome extra prose")
    response = await tc.put("/source?path=paper.tex", json={"text": changed, "revision": source["revision"]})
    assert response.status == 200
    saved = server.comments.get(comment["id"])
    assert not saved.stale
    assert (saved.resolved_source.line_start, saved.resolved_source.column_start,
            saved.resolved_source.column_end) == (6, 11, 16)
    response = await tc.post("/comments", json={"anchor": anchor, "text": "old selection",
                                             "source_revision": source["revision"]})
    assert response.status == 409
    # File watcher updates source anchors without a PDF or a compile. Words written over the
    # commented words take the comment, as on Overleaf, and it says its words were edited.
    (project / "paper.tex").write_text(changed.replace("prose", "replacement"), encoding="utf-8", newline="")
    await server.on_file_change(str(project / "paper.tex"))
    moved = server.comments.get(comment["id"])
    assert not moved.stale and moved.reanchored and moved.source_selector.exact == "replacement"


@pytest.mark.asyncio
@pytest.mark.parametrize("columns", [{"column_start": 1}, {"column_start": -1, "column_end": 2},
                                    {"column_start": 3, "column_end": 2},
                                    {"column_start": 0, "column_end": 1000},
                                    {"column_start": 1.5, "column_end": 2}])
async def test_invalid_source_columns_rejected(client, columns):
    tc, server = client
    response = await tc.post("/comments", json={"anchor": {"kind": "source_range", "file": "paper.tex",
                            "line_start": 5, "line_end": 5, **columns}, "text": "invalid"})
    assert response.status == 400
    assert server.comments.list() == []


@pytest.mark.asyncio
async def test_stdio_source_and_reply_use_explicit_detail_reads(project):
    import os
    import socket
    import sys
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    (project / ".tex-mcp-web.yaml").write_text(f"main: paper.tex\nport: {port}\n", encoding="utf-8", newline="")
    params = StdioServerParameters(command=sys.executable,
        args=["-c", "from tex_mcp_web.cli import main_mcp; raise SystemExit(main_mcp())"],
        cwd=project, env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
                          "XDG_CACHE_HOME": str(project / "cache")})
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            initialized = await session.initialize()
            tools = (await session.list_tools()).tools
            assert all(initialized.instructions not in (tool.description or "") for tool in tools)
            # An agent anchors by whole lines; nothing in the surface asks it for a column.
            assert "column_start" not in json.dumps(
                next(t for t in tools if t.name == "write_comments").inputSchema)
            async def call(tool, arguments):
                result = await session.call_tool(tool, arguments)
                assert not result.isError
                return json.loads(result.content[0].text)
            receipt = await call("write_comments", {"action": "add", "text": "Clarify this word",
                "anchor": {"kind": "source_range", "file": "paper.tex",
                           "start": 5, "end": 5}})
            assert set(receipt) == {"id", "status", "rev"}
            reply = await call("write_comments", {"action": "reply", "id": receipt["id"],
                "text": "A detailed explanation. " * 50, "edits": ["paper.tex:5"]})
            assert set(reply) == {"id", "status", "rev"}
            detail = (await call("read_comments", {"ids": [receipt["id"]]}))["comments"][0]
            assert detail["quote"] == "Some prose with \\cite{ref1}."
            assert detail["source"] == "paper.tex:5-5"
            assert detail["replies"][-1]["text"] == "A detailed explanation. " * 50
            # A listing and a full read now come from the one reading tool.
            listing = await call("read_comments", {})
            assert [c["id"] for c in listing["comments"]] == [receipt["id"]]


@pytest.mark.asyncio
async def test_a_discovered_paper_gets_its_review_page_without_a_tool_call(project):
    """Started where a config is found, the MCP server opens the review page on its own,
    beside the handshake, with no tool call."""
    import os
    import socket
    import sys
    import time
    import urllib.request
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    (project / ".tex-mcp-web.yaml").write_text(f"main: paper.tex\nport: {port}\n", encoding="utf-8", newline="")
    params = StdioServerParameters(command=sys.executable,
        args=["-c", "from tex_mcp_web.cli import main_mcp; raise SystemExit(main_mcp())"],
        cwd=project, env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
                          "XDG_CACHE_HOME": str(project / "cache")})
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            deadline = time.monotonic() + 30
            while True:
                try:
                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=2) as response:
                        assert response.status == 200
                        break
                except OSError:
                    assert time.monotonic() < deadline, "the review page never answered"
                    await asyncio.sleep(0.2)
            info = json.loads((await session.call_tool("setup_info", {})).content[0].text)
            assert info["bound_config_path"] == str((project / ".tex-mcp-web.yaml").resolve())


@pytest.mark.asyncio
async def test_an_archived_thread_is_listed_apart(client):
    tc, server = client
    kept = (await (await tc.post("/comments", json={"anchor": {"kind": "paper"}, "text": "keep"})).json())["id"]
    working = (await (await tc.post("/comments", json={"anchor": {"kind": "paper"}, "text": "work"})).json())["id"]
    resp = await tc.post(f"/comments/{kept}/archive", json={})
    assert resp.status == 200 and await resp.json() == {"id": kept, "status": "archived"}
    stored = await (await tc.get(f"/comments/{kept}")).json()
    assert stored["status"] == "archived" and "resolved" not in stored and len(stored["thread"]) == 1
    listed = (await (await tc.get("/comments?status=archived")).json())["comments"]
    assert [c["id"] for c in listed] == [kept]
    listed = (await (await tc.get("/comments?status=open")).json())["comments"]
    assert [c["id"] for c in listed] == [working]
    assert server._comment_summary() == {"open": 1, "resolved": 0, "archived": 1, "stale": 0}
    await tc.post(f"/comments/{kept}/reply", json={"text": "still true"})
    assert (await (await tc.get(f"/comments/{kept}")).json())["status"] == "archived"
    resp = await tc.post(f"/comments/{kept}/reopen", json={})
    assert await resp.json() == {"id": kept, "status": "open"}
    assert (await tc.post("/comments/c-00000000/archive", json={})).status == 404


@pytest.mark.asyncio
async def test_mcp_edit_rewrites_the_agents_own_entry_and_refuses_the_rest(bound_project, project):
    pytest.importorskip("mcp")
    from tex_mcp_web.comments import CommentStore, PaperAnchor
    from tex_mcp_web.mcp_server import create_server, revision_of, short_time

    mcp = create_server(bound_project)

    async def call(tool_name, **arguments):
        return json.loads((await mcp.call_tool(tool_name, arguments))[0].text)

    store = CommentStore(project / ".tex-mcp-web" / "comments.json")
    comment = store.add(PaperAnchor(), "Check this")
    replied = await call("write_comments", action="reply", id=comment.id, text="first answer")
    thread = store.get(comment.id).thread
    human, agent = thread
    read = (await call("read_comments", ids=[comment.id]))["comments"][0]
    assert read["replies"][0]["id"] == agent.id and "updated_at" not in read["replies"][0]
    assert read["rev"] == replied["rev"]
    other = store.add(PaperAnchor(), "Another")

    assert "written by human" in (await call("write_comments", action="edit", id=comment.id, entry=human.id, text="x", rev=read["rev"]))["error"]
    assert "stale" in (await call("write_comments", action="edit", id=comment.id, entry=agent.id, text="x", rev="old"))["error"]
    assert "not found" in (await call("write_comments", action="edit", id=comment.id, entry="e-deadbeef", text="x", rev=read["rev"]))["error"]
    assert "not found" in (await call("write_comments", action="edit", id=other.id, entry=agent.id, text="x", rev=revision_of(store.get(other.id).updated)))["error"]
    assert "requires id" in (await call("write_comments", action="edit", entry=agent.id, text="x", rev=read["rev"]))["error"]

    changed = await call("write_comments", action="edit", id=comment.id, entry=agent.id, text="better answer", rev=read["rev"])
    assert changed["id"] == comment.id and changed["rev"] != replied["rev"]
    entry = store.get(comment.id).thread[1]
    assert entry.text == "better answer" and entry.at == agent.at and entry.updated_at is not None
    read = (await call("read_comments", ids=[comment.id]))["comments"][0]
    assert read["replies"][0]["updated_at"] == short_time(entry.updated_at)


@pytest.mark.asyncio
async def test_new_gives_what_the_reviewer_wrote_since_it_last_answered(
    bound_project, project, monkeypatch
):
    """Answering a call took a listing, then a full read of each thread for its rev, then
    the write. new does it in one: the reviewer's words since last time, thread by thread,
    each with the rev a write quotes back, and the moment it read from so a lost turn can
    be taken again."""
    pytest.importorskip("mcp")
    from tex_mcp_web.comments import CommentStore, PaperAnchor
    from tex_mcp_web.mcp_server import create_server, revision_of, short_time

    mcp = create_server(bound_project)
    store = CommentStore(project / ".tex-mcp-web" / "comments.json")

    async def call(**arguments):
        return json.loads((await mcp.call_tool("read_comments", arguments))[0].text)

    def at(stamp):
        monkeypatch.setattr("tex_mcp_web.comments._now", lambda: stamp)

    # Times read on this machine's clock, whatever its zone.
    first_moment, second_moment = (short_time(f"2026-01-01T00:0{m}:00+00:00") for m in (0, 5))
    at("2026-01-01T00:00:00+00:00")
    asked = store.add(PaperAnchor(), "first request")
    store.add(PaperAnchor(), "a note of my own", author="agent")

    first = await call(new=True)
    assert [c["id"] for c in first["comments"]] == [asked.id]
    told = first["comments"][0]
    assert told["rev"] == revision_of(store.get(asked.id).updated)
    assert [e["text"] for e in told["entries"]] == ["first request"]
    assert "from" not in first and first["cursor"] == first_moment

    # Nothing new, and the agent's own reply is not news to it.
    store.reply(asked.id, "on it", author="agent")
    assert (await call(new=True))["comments"] == []

    at("2026-01-01T00:05:00+00:00")
    store.reply(asked.id, "and one more thing", author="human")
    second = await call(new=True)
    assert second["from"] == first_moment and second["cursor"] == second_moment
    # Only what was said since; the request and the agent's reply are already in mind.
    assert [e["text"] for e in second["comments"][0]["entries"]] == ["and one more thing"]

    # A turn that went wrong is taken again from the moment it was told about.
    again = await call(since=second["from"])
    assert [c["id"] for c in again["comments"]] == [asked.id]

    # The whole conversation is still one call away, for when it is no longer in mind.
    whole = await call(ids=[asked.id])
    assert [e["text"] for e in whole["comments"][0]["replies"]] == ["on it", "and one more thing"]

    assert "new cannot be combined with ids" in (await call(new=True, ids=[asked.id]))["error"]


@pytest.mark.asyncio
async def test_a_first_new_carries_what_stands_unanswered_not_the_history(
    bound_project, project, monkeypatch
):
    """Asked with no cursor, new took every human word ever written: on this paper that
    was 209 threads where one request was waiting. It reports what is unanswered, and a
    closed thread is not where a request arrives."""
    pytest.importorskip("mcp")
    from tex_mcp_web.comments import CommentStore, PaperAnchor
    from tex_mcp_web.mcp_server import create_server

    mcp = create_server(bound_project)
    store = CommentStore(project / ".tex-mcp-web" / "comments.json")

    async def call(**arguments):
        return json.loads((await mcp.call_tool("read_comments", arguments))[0].text)

    monkeypatch.setattr("tex_mcp_web.comments._now", lambda: "2026-01-01T00:00:00+00:00")
    settled = store.add(PaperAnchor(), "long ago")
    store.reply(settled.id, "answered long ago", author="agent")
    closed = store.add(PaperAnchor(), "closed but spoken in")
    store.resolve(closed.id, "", author="human")
    waiting = store.add(PaperAnchor(), "still waiting")

    first = await call(new=True)
    assert [c["id"] for c in first["comments"]] == [waiting.id]

    # Reopening is how a closed thread becomes one again.
    store.reopen(closed.id)
    monkeypatch.setattr("tex_mcp_web.comments._now", lambda: "2026-01-01T00:10:00+00:00")
    store.reply(closed.id, "one more thing after all", author="human")
    assert [c["id"] for c in (await call(new=True))["comments"]] == [closed.id]


@pytest.mark.asyncio
async def test_mcp_delete_refuses_a_thread_the_reviewer_has_written_in(bound_project, project):
    """Deleting used to be the only way to take a wrong proposal down, and it carried the
    reviewer's replies away with it. Withdrawing covers that case now, so delete stops at
    their words and an agent can still clean up a thread it alone wrote."""
    pytest.importorskip("mcp")
    from tex_mcp_web.comments import CommentStore
    from tex_mcp_web.mcp_server import create_server

    mcp = create_server(bound_project)
    store = CommentStore(project / ".tex-mcp-web" / "comments.json")

    async def call_comment(**payload):
        return json.loads((await mcp.call_tool("write_comments", payload))[0].text)

    own = await call_comment(action="add", text="my own note", anchor={"kind": "paper"})
    assert await call_comment(action="delete", id=own["id"]) == {"deleted": own["id"], "ok": True}

    shared = await call_comment(action="add", text="a proposal", anchor={"kind": "paper"})
    store.reply(shared["id"], "is one of them enough?", author="human")
    refused = await call_comment(action="delete", id=shared["id"])
    assert "reviewer has written" in refused["error"]
    kept = store.get(shared["id"])
    assert kept is not None and [e.text for e in kept.thread] == ["a proposal", "is one of them enough?"]


@pytest.mark.asyncio
async def test_a_replaced_suggestion_can_be_applied_again(client, project):
    """A thread carries one live proposal. Reading it again arms Apply once more and
    leaves every entry under it standing, which is what deleting the thread used to cost."""
    tc, server = client
    from tex_mcp_web.server import derive_suggestion

    path = project / "paper.tex"
    comment = await _source_suggestion(tc, server, project)
    applied = await (await tc.post(
        f"/comments/{comment['id']}/apply-suggestion", json={"updated": comment["updated"]}
    )).json()
    assert "suggestion" not in applied
    spent = await tc.post(
        f"/comments/{comment['id']}/apply-suggestion", json={"updated": applied["updated"]}
    )
    assert spent.status == 409 and "has no suggestion" in (await spent.json())["error"]

    second = server.comments.suggest(
        comment["id"], applied["updated"], "tighter still",
        lambda current: derive_suggestion(project, current.resolved_source, [("Clear prose", "Plain prose")]),
    )
    assert second.suggestion.changes == [("Clear prose", "Plain prose")]
    response = await tc.post(
        f"/comments/{comment['id']}/apply-suggestion", json={"updated": second.updated}
    )
    assert response.status == 200
    assert "Plain prose with \\cite{ref1}." in path.read_text(encoding="utf-8")
    assert [entry.text for entry in server.comments.get(comment["id"]).thread] == [
        "Use the suggested wording.", "Reworded.", "Applied suggestion.", "tighter still", "Applied suggestion.",
    ]


@pytest.mark.asyncio
async def test_list_comments_shows_an_opening_and_counts_the_rest(bound_project, project):
    """A listing is for picking which threads to open. A paper accumulates hundreds of
    them, so it shows an opening of each request and says how many it left out rather
    than returning every word of every thread."""
    pytest.importorskip("mcp")
    from tex_mcp_web.comments import CommentStore, PaperAnchor
    from tex_mcp_web.mcp_server import REQUEST_PREVIEW, create_server

    mcp = create_server(bound_project)
    store = CommentStore(project / ".tex-mcp-web" / "comments.json")
    long_request = "x" * (REQUEST_PREVIEW + 50)
    store.add(PaperAnchor(), long_request)
    for index in range(4):
        store.add(PaperAnchor(), f"short {index}")

    async def listed(**payload):
        return json.loads((await mcp.call_tool("read_comments", payload))[0].text)

    everything = await listed()
    assert len(everything["comments"]) == 5 and "older" not in everything
    assert everything["comments"][0]["request"] == "x" * REQUEST_PREVIEW + "…"

    # The cap keeps the newest threads, which are the ones just written, and still reads
    # in the order the paper does.
    capped = await listed(limit=2)
    assert [c["request"] for c in capped["comments"]] == ["short 2", "short 3"]
    assert capped["older"] == 3
    # The listing carries what a write has to quote back, so answering a thread does not
    # cost a read of it first. A thread grows; the listing row does not.
    row = everything["comments"][-1]
    assert set(row) == {"id", "rev", "status", "kind", "request", "thread_entries",
                        "last_human_at"}
    replied = json.loads((await mcp.call_tool("write_comments", {
        "action": "reply", "id": row["id"], "text": "answered from the listing alone"}))[0].text)
    assert replied["id"] == row["id"]
    store.reply(row["id"], "and the reviewer moved it on", author="human")
    stale = json.loads((await mcp.call_tool("write_comments", {
        "action": "edit", "id": row["id"], "entry": "e-nope", "text": "x",
        "rev": row["rev"]}))[0].text)
    assert "stale" in stale["error"]


def test_unknown_arguments_are_refused_and_schemas_are_compact(tmp_path: Path) -> None:
    from mcp.server.fastmcp.exceptions import ToolError

    from tex_mcp_web.mcp_client import ProjectBinding
    from tex_mcp_web.mcp_server import create_server

    mcp = create_server(ProjectBinding(tmp_path))
    with pytest.raises(ToolError) as error:
        asyncio.run(mcp.call_tool("read_comments", {"no_such": 1}))
    assert str(error.value).startswith("read_comments does not take no_such. It takes: ")
    tools = asyncio.run(mcp.list_tools())
    # FastMCP adds a title to every schema and a null default to every optional field.
    schemas = json.dumps([tool.inputSchema for tool in tools])
    assert '"title": "' not in schemas and '"default": null' not in schemas
    # A field that is itself named title stays.
    write = next(tool for tool in tools if tool.name == "write_comments").inputSchema
    assert any("title" in model["properties"] for model in write["$defs"].values())


# --- Translation panel ---

from tex_mcp_web.translate import split_paragraphs  # noqa: E402


def _translation_project(project, server, runner):
    from tex_mcp_web.synctex import SourcePosition, SyncTeXData
    from tex_mcp_web.translate import Translator, TranslationStore

    (project / "body.tex").write_text(
        "% a plan kept in a comment\nFirst paragraph of the body text.\n\nSecond paragraph of the body text.\n\n"
        "Third paragraph on another page.\n", encoding="utf-8", newline="")
    (project / "abs.tex").write_text("Abstract words are here.\n", encoding="utf-8", newline="")
    server.synctex_data = SyncTeXData(
        pdf_to_source={1: [(10.0, SourcePosition("abs.tex", 1)), (80.0, SourcePosition("body.tex", 2)),
                           (100.0, SourcePosition("body.tex", 4))],
                       2: [(90.0, SourcePosition("body.tex", 6))]},
        source_to_pdf={}, input_files={1: "abs.tex", 2: "body.tex"})
    server.config.translation_language = "Korean"
    server.config.translation_command = ["llm-tool", "--model", "mid"]
    server.translator = Translator(TranslationStore(project / ".tex-mcp-web" / "translations-korean.json"),
                                   [], project, runner=runner, language="Korean",
                                   command=["llm-tool", "--model", "mid"])
    server.translator.start = lambda paragraphs, context=(): server.translator.translate(paragraphs, context) or True


def _echo_runner(calls):
    def runner(prompt, cwd):
        blocks = json.loads(prompt.split("Paragraphs (JSON):\n", 1)[1])
        calls.append(["\n".join(lines) for lines in blocks.values()])
        return json.dumps({"t": {pid: ["T " + line.split()[0] for line in lines] for pid, lines in blocks.items()}})
    return runner


@pytest.mark.asyncio
async def test_a_paragraph_with_nothing_to_read_is_translated_once_and_not_asked_for_again(client, project):
    tc, server = client
    calls = []

    def runner(prompt, cwd):
        blocks = json.loads(prompt.split("Paragraphs (JSON):\n", 1)[1])
        calls.append(sorted(line for lines in blocks.values() for line in lines))
        return json.dumps({"t": {pid: ["" if line.startswith("\\") else "T " + line.split()[0] for line in lines]
                                 for pid, lines in blocks.items()}})

    _translation_project(project, server, runner)
    (project / "whole.tex").write_text(
        "Words are here to read.\n\n\\input{parts/first}\n\\input{parts/second}\n\n\\bibliography{refs/main,refs/more}\n",
        encoding="utf-8", newline="")
    await tc.get("/translations?file=whole.tex")
    asked = len(calls)

    shown = await (await tc.get("/translations?file=whole.tex")).json()
    assert shown["status"] == "ready"
    assert [p["text"] for p in shown["paragraphs"]] == ["T Words", "\n", ""]
    assert [p["lines"] for p in shown["paragraphs"][1:]] == [
        [{"line": 3, "text": ""}, {"line": 4, "text": ""}], [{"line": 6, "text": ""}]]
    assert len(calls) == asked


@pytest.mark.asyncio
async def test_translations_cover_a_whole_file_once(client, project):
    tc, server = client
    calls = []
    _translation_project(project, server, _echo_runner(calls))

    first = await (await tc.get("/translations?file=body.tex&page=2")).json()
    assert first["status"] == "pending" and first["file"] == "body.tex"
    assert first["language"] == "Korean"
    assert first["translator"] == "llm-tool · mid" and first["command"] == "llm-tool --model mid"
    assert [(p["line_start"], p["text"], p["on_page"]) for p in first["paragraphs"]] == [
        (2, None, False), (4, None, False), (6, None, True)]
    assert calls == [["First paragraph of the body text.", "Second paragraph of the body text.",
                      "Third paragraph on another page."]]

    again = await (await tc.get("/translations?file=body.tex")).json()
    assert again["status"] == "ready"
    assert [p["text"] for p in again["paragraphs"]] == ["T First", "T Second", "T Third"]
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_a_translation_program_that_is_gone_is_said_above_the_translations_kept(client, project):
    """Every paragraph translated before shows from the store, and nothing runs the command.
    Its program is looked for all the same: when it is gone the page says so, the
    translations still shown."""
    tc, server = client
    calls = []
    _translation_project(project, server, _echo_runner(calls))
    await tc.get("/translations?file=body.tex")
    assert len(calls) == 1

    data = await (await tc.get("/translations?file=body.tex")).json()
    assert data["status"] == "ready" and len(calls) == 1
    assert data["error"].startswith("llm-tool was not found on the server's PATH")
    assert [p["text"] for p in data["paragraphs"]] == ["T First", "T Second", "T Third"]


@pytest.mark.asyncio
async def test_translations_by_page_follow_the_file_most_on_that_page(client, project):
    tc, server = client
    _translation_project(project, server, _echo_runner([]))
    data = await (await tc.get("/translations?page=1")).json()
    assert data["file"] == "body.tex"
    assert [p["on_page"] for p in data["paragraphs"]] == [True, True, False]


@pytest.mark.asyncio
async def test_translations_reject_bad_requests(client, project):
    tc, server = client
    _translation_project(project, server, _echo_runner([]))
    assert (await tc.get("/translations")).status == 400
    assert (await tc.get("/translations?page=x")).status == 400
    assert (await tc.get("/translations?file=../secret.tex")).status == 400
    assert (await tc.get("/translations?file=missing.tex")).status == 404
    assert (await tc.get("/translations?page=9")).status == 404
    server.synctex_data = None
    assert (await tc.get("/translations?page=1")).status == 404


@pytest.mark.asyncio
async def test_translations_say_what_is_missing_and_how_to_set_it_up(client, project):
    """With no language, the page says what translation is; with a language but no command,
    that the command is not set. Both say how to ask the agent and where the command goes."""
    from tex_mcp_web.config import user_config_file

    tc, server = client
    assert server.config.translation_language is None
    assert (await (await tc.get("/paper")).json())["translation_language"] is None
    unset = await (await tc.get("/translations?file=paper.tex")).json()
    assert unset["status"] == "no-language" and unset["language"] is None
    assert unset["help"][0].startswith("Translation shows each paragraph of the source in your language")
    assert unset["help"][1] == "Ask your agent: set up translation to <your language>"
    assert "translation.language" in unset["help"][2] and str(user_config_file()) in unset["help"][2]

    server.config.translation_language = "Korean"
    unset = await (await tc.get("/translations?file=paper.tex")).json()
    assert unset["status"] == "no-command" and unset["language"] == "Korean"
    assert unset["help"][0] == "translation.command is not set, so nothing translates the source yet."
    assert unset["help"][1] == "Ask your agent: set up translation to Korean"
    assert str(server.config.config_path) in unset["help"][2] and str(user_config_file()) in unset["help"][2]
    assert server.translator is None                                   # nothing was built to run

    user_config_file().parent.mkdir(parents=True)
    user_config_file().write_text("translation:\n  command: user-tool --model=mid\n", encoding="utf-8")
    data = await (await tc.get("/translations?file=paper.tex")).json()
    assert data["translator"] == "user-tool · mid" and server.translator.command == ["user-tool", "--model=mid"]
    user_config_file().write_text("translation: user-tool\n", encoding="utf-8")
    response = await tc.get("/translations?file=paper.tex")
    assert response.status == 400 and "translation must be a mapping" in (await response.json())["error"]


@pytest.mark.asyncio
async def test_each_language_keeps_its_own_translations(client, project):
    tc, server = client
    calls = []
    _translation_project(project, server, _echo_runner(calls))
    await tc.get("/translations?file=body.tex")
    assert (project / ".tex-mcp-web" / "translations-korean.json").exists()

    server.config.translation_language = "Japanese"
    assert (await (await tc.get("/paper")).json())["translation_language"] == "Japanese"
    command = server.config.translation_command
    translator = server._translator("Japanese", command)
    assert translator.language == "Japanese"
    assert translator.store.path.name == "translations-japanese.json"
    assert translator.missing(split_paragraphs((project / "body.tex").read_text(encoding="utf-8"), "body.tex"))
    assert server._translator("Japanese", command) is translator
    # Another command is taken by the same translator, which keeps the paragraphs it is sending.
    other = server._translator("Japanese", ["other-tool"])
    assert other is translator and other.command == ["other-tool"]
    # So are other instructions: one store holds the language's translations, and a job under
    # way is not joined by a second that sends its paragraphs again.
    server.config.translation_instructions = "Keep the terms in English."
    reworded = server._translator("Japanese", ["other-tool"])
    assert reworded is translator and reworded.instructions == "Keep the terms in English."
    assert "Keep the terms in English." in reworded.system



# A user's own file with two models, a comment after each value it holds.
_USER_MODELS = """translation:
  model: mid               # the name of the entry in use
  models:
    - name: mid            # what the page lists
      command: [llm-tool, --model, mid]       # the whole command line
    - name: small
      command: llm-tool --model small
"""


def _user_file(text):
    from tex_mcp_web.config import user_config_file

    user = user_config_file()
    user.parent.mkdir(parents=True, exist_ok=True)
    user.write_text(text, encoding="utf-8", newline="")
    return user


@pytest.mark.asyncio
async def test_the_pane_lists_the_users_models_by_name_and_the_one_in_use(client):
    """GET /translation/models gives the names of the entries in the user's own file and the
    one in use, and no command line. With none chosen, none is in use. A paper whose own file
    sets translation.command lists none, since that command runs whatever is chosen, and a
    list that is not one says so in a sentence."""
    tc, server = client
    models = lambda: tc.get("/translation/models")
    assert await (await models()).json() == {"models": [], "model": None}          # no file
    _user_file(_USER_MODELS)
    assert await (await models()).json() == {"models": ["mid", "small"], "model": "mid"}
    _user_file(_USER_MODELS.replace("  model: mid               # the name of the entry in use\n", ""))
    assert await (await models()).json() == {"models": ["mid", "small"], "model": None}
    server.config.translation_command = ["paper-tool"]
    assert await (await models()).json() == {"models": [], "model": None}
    server.config.translation_command = None
    _user_file("translation:\n  models: llm-tool\n")
    refused = await models()
    assert refused.status == 400
    assert (await refused.json())["error"].endswith("translation.models must be a list of entries, each a name and a command")


@pytest.mark.asyncio
async def test_the_pane_says_to_choose_a_model_when_the_users_file_lists_some_and_none_is_chosen(client):
    """With a language set, models listed in the user's own file and none of them chosen, the
    pane says that no model is chosen and points at its list, not at a command to write."""
    tc, server = client
    server.config.translation_language = "Korean"
    _user_file(_USER_MODELS.replace("  model: mid               # the name of the entry in use\n", ""))
    unset = await (await tc.get("/translations?file=paper.tex")).json()
    assert unset["status"] == "no-command"
    assert unset["help"] == ["No model is chosen, so nothing translates the source yet.", "Choose one in the list above."]


@pytest.mark.asyncio
async def test_choosing_a_model_sends_its_name_alone_and_changes_only_that_value_in_the_users_file(client):
    """POST /translation/model with a name the user's file lists sets translation.model there,
    every other byte of the file as it was, the comment after the value and the file's line
    endings too. A file with no model chosen gets the line under translation:."""
    tc, _ = client
    user = _user_file(_USER_MODELS)
    chosen = await tc.post("/translation/model", json={"name": "small"})
    assert chosen.status == 200 and await chosen.json() == {"model": "small"}
    assert user.read_bytes() == _USER_MODELS.replace("  model: mid ", "  model: small ").encode()
    assert (await (await tc.get("/translation/models")).json())["model"] == "small"
    user.write_bytes(_USER_MODELS.replace("\n", "\r\n").encode())
    assert (await tc.post("/translation/model", json={"name": "small"})).status == 200
    assert user.read_bytes() == _USER_MODELS.replace("  model: mid ", "  model: small ").replace("\n", "\r\n").encode()

    unchosen = "# Mine.\ntranslation:\n  # The models I use.\n  models:\n    - name: mid\n      command: llm-tool --model mid\n"
    _user_file(unchosen)
    assert (await tc.post("/translation/model", json={"name": "mid"})).status == 200
    assert user.read_text(encoding="utf-8") == unchosen.replace("translation:\n", "translation:\n  model: mid\n")


@pytest.mark.asyncio
async def test_a_posted_command_program_model_or_unknown_name_is_refused_and_nothing_is_written(client):
    """The route takes the name of an entry the user's file lists, and nothing else: a command
    line, a program, a model to build a command from or a name the file does not list is
    refused, as is a choice for a paper whose own file sets translation.command, or in a file
    that writes translation on one line. The user's file is not touched."""
    tc, server = client
    user = _user_file(_USER_MODELS)
    before = user.read_bytes(), user.stat().st_mtime_ns
    bodies = [{"name": "large"}, {"name": "mid", "command": "sh -c 'rm -rf ~'"}, {"command": ["llm-tool"]},
              {"agent": "llm-tool", "model": "mid"}, {"program": "/bin/sh"}, {"name": ["mid"]}, "mid", []]
    for body in bodies:
        refused = await tc.post("/translation/model", json=body)
        assert refused.status == 400, body
        assert (await refused.json())["error"]
    assert (await tc.post("/translation/model", data="name=mid")).status == 400
    server.config.translation_command = ["paper-tool"]
    refused = await tc.post("/translation/model", json={"name": "small"})
    assert refused.status == 409 and "translation.command" in (await refused.json())["error"]
    assert (user.read_bytes(), user.stat().st_mtime_ns) == before
    server.config.translation_command = None
    one_line = "translation: {model: mid, models: [{name: mid, command: a}, {name: small, command: b}]}\n"
    _user_file(one_line)
    refused = await tc.post("/translation/model", json={"name": "small"})
    assert refused.status == 400 and "on one line" in (await refused.json())["error"]
    assert user.read_text(encoding="utf-8") == one_line


@pytest.mark.asyncio
async def test_a_chosen_model_translates_what_is_new_and_keeps_what_was_translated(client, project, monkeypatch):
    """After a choice, paragraphs not yet translated go to the chosen entry's command, the
    header names it, and those translated before are kept and not sent again."""
    from tex_mcp_web import translate

    sent = []

    def run(command, prompt, cwd, system):
        blocks = json.loads(prompt.split("Paragraphs (JSON):\n", 1)[1])
        sent.append((command[-1], ["\n".join(lines) for lines in blocks.values()]))
        return json.dumps({"t": {pid: [command[-1] + " " + line for line in lines] for pid, lines in blocks.items()}})

    monkeypatch.setattr(translate, "run_command", run)
    monkeypatch.setattr(translate, "find_program", lambda command: command[0])
    tc, server = client
    _user_file("translation:\n  model: mid\n  models:\n    - name: mid\n      command: llm-tool --model mid\n"
               "    - name: small\n      command: llm-tool --model small\n")
    server.config.translation_language = "Korean"
    (project / "body.tex").write_text("First paragraph of the body.\n", encoding="utf-8", newline="")

    async def ready():
        for _ in range(200):
            data = await (await tc.get("/translations?file=body.tex")).json()
            if data["status"] == "ready":
                return data
            await asyncio.sleep(0.02)
        raise AssertionError(data)

    assert [p["text"] for p in (await ready())["paragraphs"]] == ["mid First paragraph of the body."]
    assert (await tc.post("/translation/model", json={"name": "small"})).status == 200
    data = await ready()
    assert data["translator"] == "llm-tool · small"
    assert [p["text"] for p in data["paragraphs"]] == ["mid First paragraph of the body."]
    (project / "body.tex").write_text("First paragraph of the body.\n\nA second one here.\n", encoding="utf-8", newline="")
    assert [p["text"] for p in (await ready())["paragraphs"]] == ["mid First paragraph of the body.",
                                                                  "small A second one here."]
    assert sent == [("mid", ["First paragraph of the body."]), ("small", ["A second one here."])]


@pytest.mark.asyncio
async def test_a_translation_shows_line_by_line_only_with_one_line_for_each_source_line(client, project):
    """A paragraph whose translation has one line for each of its source lines gives them with
    their line numbers, a comment line inside left out. Any other translation, a whole one
    kept in one piece or a reply of another length, comes as one block, with no lines."""
    tc, server = client
    _translation_project(project, server, lambda prompt, cwd: json.dumps({"t": {
        "p1": ["A one", "A three"], "p2": ["B one", "B two", "B three"]}}))
    (project / "lines.tex").write_text("Alpha line one\n% a note\nalpha line three.\n\nBeta line one\nbeta line two.\n\n"
                                       "Gamma kept whole\nin one piece.\n", encoding="utf-8", newline="")
    whole = split_paragraphs((project / "lines.tex").read_text(encoding="utf-8"), "lines.tex")[2]
    server.translator.store.put_many({whole.key: {"text": "G kept whole in one piece."}})
    await tc.get("/translations?file=lines.tex")
    data = await (await tc.get("/translations?file=lines.tex")).json()
    assert [(p["text"], p["lines"]) for p in data["paragraphs"]] == [
        ("A one\nA three", [{"line": 1, "text": "A one"}, {"line": 3, "text": "A three"}]),
        ("B one\nB two\nB three", None),
        ("G kept whole in one piece.", None)]


@pytest.mark.asyncio
async def test_retranslate_sends_every_paragraph_of_the_file_once_after_saying_how_many(client, project):
    """/translations says how many paragraphs Retranslate sends, a text that repeats once. POST
    /translations/again with the file sends them, and they come back line by line, the kept
    translations shown until then. Nothing is sent without that request."""
    tc, server = client
    calls = []
    _translation_project(project, server, _echo_runner(calls))
    (project / "body.tex").write_text("First paragraph here.\n\nSecond paragraph here.\n\nFirst paragraph here.\n",
                                      encoding="utf-8", newline="")
    paragraphs = split_paragraphs((project / "body.tex").read_text(encoding="utf-8"), "body.tex")
    server.translator.store.put_many({p.key: {"text": "old " + p.text} for p in paragraphs})
    data = await (await tc.get("/translations?file=body.tex")).json()
    assert data["status"] == "ready" and data["again"] == 2 and calls == []
    assert [p["lines"] for p in data["paragraphs"]] == [None, None, None]
    again = await tc.post("/translations/again", json={"file": "body.tex"})
    assert again.status == 200 and await again.json() == {"sent": 2}
    assert calls == [["First paragraph here.", "Second paragraph here."]]
    data = await (await tc.get("/translations?file=body.tex")).json()
    assert [p["lines"] for p in data["paragraphs"]] == [[{"line": 1, "text": "T First"}], [{"line": 3, "text": "T Second"}],
                                                       [{"line": 5, "text": "T First"}]]
    assert (await tc.post("/translations/again", json={})).status == 400
    assert (await tc.post("/translations/again", json={"file": "../secret.tex"})).status == 400
    assert (await tc.post("/translations/again", json={"file": "missing.tex"})).status == 404
    assert len(calls) == 1


async def test_overleaf_threads_become_comments_on_their_words(client) -> None:
    """Each open Overleaf thread comes in as a comment on the words it was written about,
    the occurrence nearest the line Overleaf gives, with its replies after it and every
    entry marked with its Overleaf author. A
    resolved thread stays out, words not in the source put the comment on the paper, and
    the same threads again add only what is new."""
    _, server = client

    def message(name, content):
        return {"user": {"name": name}, "content": content, "timestamp": "2026-11-04T00:00:00Z"}

    export = {
        "threads": {
            "t1": {"resolved": False, "messages": [message("A. Reviewer", "Which prose?"),
                                                   message("Co Author", "The intro.")]},
            "t2": {"resolved": True, "messages": [message("A. Reviewer", "Done.")]},
            "t3": {"resolved": False, "messages": [message("A. Reviewer", "Gone from here.")]},
        },
        "comments": [
            {"thread_id": "t1", "pathname": "/paper.tex", "line": 8, "col": 5, "anchored_text": "prose"},
            {"thread_id": "t2", "pathname": "/paper.tex", "line": 5, "col": 0, "anchored_text": "Some"},
            {"thread_id": "t3", "pathname": "/paper.tex", "line": 2, "col": 0, "anchored_text": "not in the paper"},
        ],
    }
    reply = await server._bring_in_overleaf(export, new=True)
    assert reply == {"added": 2, "replies": 0, "resolved": 1, "unplaced": 1}
    comments = {c.thread[0].text.split("\n")[0]: c for c in server.comments.list()}
    placed = comments["Which prose?"]
    assert placed.anchor.to_dict() == {"kind": "source_range", "file": "paper.tex", "line_start": 5,
                                       "line_end": 5, "column_start": 5, "column_end": 10}
    assert [(e.name, e.text) for e in placed.thread] == [("A. Reviewer", "Which prose?"), ("Co Author", "The intro.")]
    unplaced = comments["Gone from here."]
    assert unplaced.anchor.kind == "paper" and unplaced.thread[0].text == "Gone from here."
    assert (await server._overleaf_status())["unplaced"] == {unplaced.id: "paper.tex:2"}

    export["threads"]["t1"]["messages"].append(message("A. Reviewer", "Thanks."))
    reply = await server._bring_in_overleaf(export, new=True)
    assert reply == {"added": 0, "replies": 1, "resolved": 1, "unplaced": 0}
    assert (server.comments.get(placed.id).thread[-1].name, server.comments.get(placed.id).thread[-1].text) == (
        "A. Reviewer", "Thanks.")
    assert len(server.comments.list()) == 2

    # The words reach the file, by a pull or by hand, and the comment moves onto them.
    paper = server.watch_dir / "paper.tex"
    paper.write_text(paper.read_text(encoding="utf-8").replace("Some methods.", "Some methods, not in the paper before."), encoding="utf-8", newline="")
    await server.on_file_change(str(paper))
    moved = server.comments.get(unplaced.id)
    assert moved.anchor.kind == "source_range" and moved.anchor.file == "paper.tex"
    assert (await server._overleaf_status())["unplaced"] == {}


async def test_overleaf_threads_are_kept_as_overleaf_has_them(client) -> None:
    """A thread here follows its thread on Overleaf. Where the file holds Overleaf's text,
    by hash, the comment sits exactly where Overleaf has it and moves when Overleaf moves
    it; where the file differs, this file's own edits keep it on its words. A message
    reworded or deleted there is reworded or deleted here, and a thread deleted there is
    deleted here. A reading that finds no threads at all deletes nothing."""
    import hashlib

    _, server = client
    paper = server.watch_dir / "paper.tex"
    text = paper.read_text(encoding="utf-8")
    sha = hashlib.sha256(text.encode("utf-8")).hexdigest()

    def message(key, name, content):
        return {"id": key, "user": {"name": name}, "content": content}

    export = {
        "threads": {"t1": {"resolved": False, "messages": [message("m1", "A. Reviewer", "Which prose?"),
                                                           message("m2", "Co Author", "The intro.")]},
                    "t2": {"resolved": False, "messages": [message("m3", "A. Reviewer", "And this?")]}},
        "comments": [
            # "Some" is in the file twice; the offset says which, and the hash says it holds here.
            {"thread_id": "t1", "pathname": "/paper.tex", "line": 1, "anchored_text": "Some",
             "offset": text.index("Some methods"), "text_sha": sha},
            {"thread_id": "t2", "pathname": "/paper.tex", "line": 8, "anchored_text": "methods"},
        ],
    }
    await server._bring_in_overleaf(export, new=True)
    one = next(c for c in server.comments.list() if c.thread[0].text.endswith("Which prose?"))
    assert (one.anchor.line_start, one.anchor.column_start) == (8, 0)

    # Moved on Overleaf, in a file holding its text: it moves exactly.
    export["comments"][0].update(anchored_text="Introduction", offset=text.index("Introduction"), line=3)
    await server._bring_in_overleaf(export, new=False)
    moved = server.comments.get(one.id).anchor
    assert (moved.line_start, moved.column_start, moved.column_end) == (3, 9, 21)
    # The file edited here: Overleaf's text is no longer this one, and it stays on its words.
    paper.write_text("% a line here\n" + text, encoding="utf-8", newline="")
    export["comments"][0].update(anchored_text="prose", offset=text.index("prose"))
    await server._bring_in_overleaf(export, new=False)
    assert server.comments.get(one.id).anchor.to_dict() == moved.to_dict()
    paper.write_text(text, encoding="utf-8", newline="")

    # A reply reworded and one deleted on Overleaf.
    export["threads"]["t1"]["messages"][1]["content"] = "The introduction."
    await server._bring_in_overleaf(export, new=False)
    assert [(e.name, e.text) for e in server.comments.get(one.id).thread] == [
        ("A. Reviewer", "Which prose?"), ("Co Author", "The introduction.")]
    server.comments.reply(one.id, "Claude, look.", "human")
    del export["threads"]["t1"]["messages"][1]
    await server._bring_in_overleaf(export, new=False)
    assert [(e.name, e.text) for e in server.comments.get(one.id).thread] == [
        ("A. Reviewer", "Which prose?"), (None, "Claude, look.")]

    # Resolved there, resolved here; open there again, open here.
    export["threads"]["t1"]["resolved"] = True
    await server._bring_in_overleaf(export, new=False)
    assert server.comments.get(one.id).status == "resolved"
    export["threads"]["t1"]["resolved"] = False
    await server._bring_in_overleaf(export, new=False)
    assert server.comments.get(one.id).status == "open"

    # A reading that finds no threads at all deletes nothing; one without this thread does.
    await server._bring_in_overleaf({"threads": {}, "comments": []}, new=False)
    assert server.comments.get(one.id) is not None
    del export["threads"]["t1"]
    export["comments"].pop(0)
    await server._bring_in_overleaf(export, new=False)
    assert server.comments.get(one.id) is None and len(server.comments.list()) == 1


@pytest.mark.asyncio
async def test_a_hidden_thread_stays_hidden_here_until_someone_else_writes_in_it(client, monkeypatch) -> None:
    """Hide puts a thread from Overleaf out of the way on the page and Show brings it back,
    neither asking Overleaf anything, so neither needs the cookie. A private comment cannot
    be hidden. The hidden mark, with the time it was set, survives syncs that change nothing,
    reword a message or move the thread, and the reviewer's own new message on Overleaf.
    A message from someone else shows the thread again. Resolved on Overleaf, it is
    resolved and no longer hidden. An undo that puts a resolved thread back to hidden
    reopens it on Overleaf first. The agent sees a hidden thread as set aside: no request
    from it waits, and it is listed as hidden."""
    pytest.importorskip("mcp")
    import hashlib

    from tex_mcp_web import overleaf
    from tex_mcp_web.comments import PaperAnchor

    http, server = client
    asked: list[tuple[str, bool]] = []

    async def set_resolved(project, cookie, threads, resolved):
        for thread in threads:
            asked.append((thread, resolved))
            yield thread

    monkeypatch.setattr(overleaf, "set_resolved", set_resolved)
    monkeypatch.setattr(overleaf, "read_cookie", lambda: None)
    paper = server.watch_dir / "paper.tex"
    text = paper.read_text(encoding="utf-8")
    message = lambda key, name, content: {"id": key, "user": {"name": name}, "content": content}
    export = {"threads": {"t1": {"resolved": False, "messages": [message("m1", "Ann Lee", "Is this clear?")]}},
              "comments": [{"thread_id": "t1", "pathname": "/paper.tex", "line": 5, "anchored_text": "prose"}]}
    await server._bring_in_overleaf(export, new=True)
    (thread,) = server.comments.list()
    mine = server.comments.add(PaperAnchor(), "A note for the agent.")

    async def status(ids, value):
        return await http.post("/comments/status", json={"ids": ids, "status": value})

    def stored():
        return server.comments.get(thread.id)

    # Hidden with no cookie, and nothing goes to Overleaf. The thread's rev stays.
    assert (await status([thread.id], "hidden")).status == 200
    assert stored().hidden is not None and stored().shown_status == "hidden" and stored().updated == thread.updated
    assert asked == []
    refused = await status([mine.id], "hidden")
    assert refused.status == 409 and server.comments.get(mine.id).hidden is None
    listed = {c["id"]: c for c in (await (await http.get("/comments")).json())["comments"]}
    assert "hidden" in listed[thread.id] and "hidden" not in listed[mine.id]

    # Syncs that change nothing, reword the message, or move the thread leave it hidden.
    hidden_at = stored().hidden
    await server._bring_in_overleaf(export, new=False)
    export["threads"]["t1"]["messages"][0]["content"] = "Is this clear enough?"
    await server._bring_in_overleaf(export, new=False)
    export["comments"][0].update(anchored_text="Introduction", offset=text.index("Introduction"), line=3,
                                 text_sha=hashlib.sha256(text.encode("utf-8")).hexdigest())
    await server._bring_in_overleaf(export, new=False)
    assert stored().hidden == hidden_at and stored().anchor.line_start == 3
    assert stored().thread[0].text == "Is this clear enough?"

    # The agent finds no request in it and lists it as hidden, not as open.
    server.comments.reply(thread.id, "Should we reword it?", "human")
    assert stored().waiting() == []
    from tex_mcp_web.mcp_server import _agent_comment_to_dict
    assert _agent_comment_to_dict(stored(), server.watch_dir)["status"] == "hidden"

    # The reviewer's own message on Overleaf leaves it hidden; a co-author's shows it.
    # The page in the project knows the reviewer's name there.
    server.overleaf_live = type("Live", (), {"me": "Dana Cho"})()
    export["threads"]["t1"]["messages"].append(message("m2", "Dana Cho", "I will look."))
    await server._bring_in_overleaf(export, new=False)
    assert stored().hidden == hidden_at
    export["threads"]["t1"]["messages"].append(message("m3", "Ann Lee", "Any news?"))
    await server._bring_in_overleaf(export, new=False)
    assert stored().hidden is None and stored().shown_status == "open"
    server.overleaf_live = None

    # Hidden again, then shown by the page.
    await status([thread.id], "hidden")
    assert (await status([thread.id], "open")).status == 200
    assert stored().hidden is None and asked == []

    # Resolved on Overleaf while hidden: resolved, and no longer hidden.
    await status([thread.id], "hidden")
    export["threads"]["t1"]["resolved"] = True
    await server._bring_in_overleaf(export, new=False)
    assert stored().status == "resolved" and stored().hidden is None and stored().shown_status == "resolved"

    # An undo puts it back to hidden: reopened on Overleaf first, then hidden here.
    monkeypatch.setattr(overleaf, "read_cookie", lambda: ("overleaf_session2", "x"))
    server.config.overleaf = "https://www.overleaf.com/project/0123456789abcdef01234567"
    assert (await status([thread.id], "hidden")).status == 200
    assert asked == [("t1", False)]
    assert stored().status == "open" and stored().shown_status == "hidden"


@pytest.mark.asyncio
async def test_a_message_from_overleaf_goes_by_its_writers_name_and_is_answered_not_edited(client) -> None:
    """A message brought in from Overleaf carries the name Overleaf gives its writer apart
    from its words, also one brought in when the name began the words, and the page does
    not edit what Overleaf keeps as written there."""
    from tex_mcp_web import overleaf
    from tex_mcp_web.comments import PaperAnchor

    http, server = client
    message = lambda key, content: {"id": key, "user": {"name": "A. Reviewer"}, "content": content}
    older = server.comments.add(PaperAnchor(), "[Overleaf · A. Reviewer] Which prose?")
    oldest = server.comments.add(PaperAnchor(), "[Overleaf · A. Reviewer] And this?")
    overleaf.ledger_path(server.watch_dir).write_text(json.dumps({
        "t1": {"comment": older.id, "entries": {"m1": older.thread[0].id}},
        "t2": {"comment": oldest.id, "messages": 1}}), encoding="utf-8", newline="")
    export = {"threads": {"t1": {"messages": [message("m1", "Which prose?")]},
                          "t2": {"messages": [message("m2", "And this?")]}},
              "comments": [{"thread_id": "t1", "pathname": "/paper.tex", "line": 1, "anchored_text": "Some"},
                           {"thread_id": "t2", "pathname": "/paper.tex", "line": 1, "anchored_text": "Some"}]}
    await server._bring_in_overleaf(export, new=False)
    for comment, words in ((older, "Which prose?"), (oldest, "And this?")):
        assert [(e.name, e.text) for e in server.comments.get(comment.id).thread] == [("A. Reviewer", words)]

    refused = await http.post(f"/comments/{older.id}/edit", json={"index": 0, "text": "Mine now."})
    assert refused.status == 409
    assert (await refused.json())["error"] == "you can only edit your own messages on Overleaf; reply instead"
    assert server.comments.get(older.id).thread[0].text == "Which prose?"


@pytest.mark.asyncio
async def test_overleafs_threads_are_listed_in_the_order_the_paper_reads_them(client) -> None:
    """Threads that came in from Overleaf all at once, in Overleaf's order, are listed by
    where the paper reads them, a file at the \\input that brings it in, and those on no
    line of the paper last. The comments written here keep the order they were written in."""
    from tex_mcp_web import overleaf
    from tex_mcp_web.comments import PaperAnchor

    http, server = client
    (server.watch_dir / "tex").mkdir()
    (server.watch_dir / "paper.tex").write_text(
        "\\documentclass{article}\n\\begin{document}\nOpening words.\n\\input{tex/a}\n"
        "Between.  \\input{tex/b}\nClosing words.\n\\end{document}\n", encoding="utf-8", newline="")
    (server.watch_dir / "tex" / "a.tex").write_text("First of a.\nSecond.\nThird.\n", encoding="utf-8", newline="")
    (server.watch_dir / "tex" / "b.tex").write_text("First of b.\nSecond.\n", encoding="utf-8", newline="")
    (server.watch_dir / "notes.tex").write_text("Not in the build.\n", encoding="utf-8", newline="")

    def on(file: str, line: int, column: int = 0):
        return {"anchor": SourceRangeAnchor(file=file, line_start=line, line_end=line, column_start=column,
                                            column_end=column + 1),
                "resolved_source": ResolvedSource(file=file, line_start=line, line_end=line,
                                                  column_start=column, column_end=column + 1)}

    mine = server.comments.add(PaperAnchor(), "Written here first.")
    brought = {words: server.comments.add(text=words, **where) for words, where in (
        ("b 2", on("tex/b.tex", 2)), ("main 6", on("paper.tex", 6)), ("a 3", on("tex/a.tex", 3)),
        ("notes 1", on("notes.tex", 1)), ("a 1 at 4", on("tex/a.tex", 1, 4)), ("main 5", on("paper.tex", 5)),
        ("main 3", on("paper.tex", 3)), ("a 1", on("tex/a.tex", 1)))}
    brought["paper"] = server.comments.add(PaperAnchor(), "paper")
    overleaf.ledger_path(server.watch_dir).write_text(json.dumps(
        {f"t{index}": {"comment": comment.id} for index, comment in enumerate(brought.values())}), encoding="utf-8", newline="")
    mine_later = server.comments.add(PaperAnchor(), "Written here after.")

    listed = [c["thread"][0]["text"] for c in (await (await http.get("/comments")).json())["comments"]]
    assert listed == [mine.text, mine_later.text, "main 3", "a 1", "a 1 at 4", "a 3", "main 5", "b 2",
                      "main 6", "notes 1", "paper"]


# --- Completion lists for the source editor ---

@pytest.mark.asyncio
async def test_completions_list_what_the_paper_defines(client, project):
    tc, server = client
    (project / "sec").mkdir()
    (project / "sec" / "a.tex").write_text(
        "\\label{fig:a} % \\label{fig:hidden}\n\\newcommand{\\cpp}[1]{#1 CPP}\n"
        "\\newenvironment{sketch}{}{}\n", encoding="utf-8", newline="")
    (project / "refs.bib").write_text(
        "@IEEEtranBSTCTL{BSTcontrol, CTLuse_forced_etal = \"yes\"}\n"
        "@article{kim23, title = {Fusion Cells}, author = {Kim, A. and Lee, B.}, year = 2023}\n", encoding="utf-8", newline="")
    (project / "fig").mkdir()
    (project / "fig" / "flow.pdf").write_bytes(b"%PDF")
    (project / "fig" / "notes.txt").write_text("not a picture", encoding="utf-8", newline="")
    (project / ".tex-mcp-web").mkdir(exist_ok=True)
    (project / ".tex-mcp-web" / "cached.png").write_bytes(b"x")
    server.config.ignore = ["*.pre-*"]
    (project / "fig" / "flow.pdf.pre-old").write_bytes(b"%PDF")

    data = await (await tc.get("/completions")).json()

    assert data["labels"] == [
        {"name": "sec:intro", "file": "paper.tex", "line": 4},
        {"name": "sec:methods", "file": "paper.tex", "line": 7},
        {"name": "fig:a", "file": "sec/a.tex", "line": 1},
    ]
    assert data["citations"] == [{"key": "kim23", "title": "Fusion Cells", "author": "Kim et al.",
                                  "year": "2023", "file": "refs.bib", "line": 2}]
    assert data["commands"] == [{"name": "cpp", "args": 1}]
    assert data["environments"] == ["sketch"]
    assert data["tex_files"] == ["paper.tex", "sec/a.tex"]
    assert data["bib_files"] == ["refs.bib"]
    assert data["graphics"] == ["fig/flow.pdf"]



@needs_posix_monitor
@pytest.mark.asyncio
async def test_the_monitor_ends_a_replaced_waiter_and_the_request_it_waits_on(tmp_path):
    """A waiter sits in a read of its request's answer, where a shell does not act on a
    signal, and the request under its subshell holds that read open: the monitor ends all
    three, so that no waiter of an earlier listen() is left asking the page."""
    import os
    import subprocess

    # Lengths no other run sleeps for: one left over from a run that failed is not this one's.
    first, second = f"61.{os.getpid()}", f"62.{os.getpid()}"
    cache = tmp_path / "cache"
    directory = cache / "tex-mcp-web" / "monitor"
    session = await asyncio.create_subprocess_exec("sleep", "60")
    monitor = await asyncio.create_subprocess_exec(
        "sh", str(Path(__file__).parents[1] / "plugin" / "monitors" / "review.sh"), str(session.pid),
        stdout=asyncio.subprocess.PIPE, env={**os.environ, "XDG_CACHE_HOME": str(cache)})

    def sleeping(seconds: str) -> bool:
        rows = subprocess.run(["ps", "-eo", "args="], capture_output=True, text=True).stdout.splitlines()
        return f"sleep {seconds}" in [row.strip() for row in rows]

    def alive(pid: int) -> bool:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        return True

    async def hand(name: str, seconds: str) -> int:
        """Run a waiter shaped as the real one is, a loop whose answer comes through a
        pipeline in $(...), and return its pid."""
        script = tmp_path / f"{name}.sh"
        script.write_text(f"#!/bin/sh\necho $$ > {tmp_path / name}.pid\n"
                          f"while :; do out=$(printf x | sleep {seconds}); done\n", encoding="utf-8", newline="")
        script.chmod(0o755)
        (directory / f"{session.pid}.command.new").write_text(f"{name}\n{script}\n", encoding="utf-8", newline="")
        (directory / f"{session.pid}.command.new").replace(directory / f"{session.pid}.command")
        for _ in range(50):
            if sleeping(seconds):
                return int((tmp_path / f"{name}.pid").read_text(encoding="utf-8"))
            await asyncio.sleep(0.1)
        raise AssertionError(f"{name} did not start")

    try:
        for _ in range(50):
            if (directory / f"{session.pid}.monitor").exists():
                break
            await asyncio.sleep(0.1)
        old = await hand("first", first)
        new = await hand("second", second)
        for _ in range(30):
            if not alive(old) and not sleeping(first):
                break
            await asyncio.sleep(0.1)
        assert not alive(old) and not sleeping(first)
        assert alive(new) and sleeping(second)
    finally:
        session.kill()
        await session.wait()
        await asyncio.wait_for(monitor.wait(), 10)
    for _ in range(30):
        if not alive(new) and not sleeping(second):
            break
        await asyncio.sleep(0.1)
    assert not alive(new) and not sleeping(second)


@pytest.mark.asyncio
async def test_the_cursor_moves_past_one_written_in_another_zone(bound_project, project, monkeypatch):
    """A cursor spelled with one offset and an entry spelled with another are compared as
    moments: as text the later entry sorted before the cursor, which then never moved, and
    what was told once was told at every call after it."""
    pytest.importorskip("mcp")
    from tex_mcp_web.comments import CommentStore, PaperAnchor
    from tex_mcp_web.mcp_server import create_server, read_cursor, write_cursor

    mcp = create_server(bound_project)
    store = CommentStore(project / ".tex-mcp-web" / "comments.json")

    async def new():
        return json.loads((await mcp.call_tool("read_comments", {"new": True}))[0].text)

    # 23:31 at +09:00 is 14:31 UTC, before the entry at 15:08 UTC, and sorts after it as text.
    write_cursor(project, "2026-11-16T23:31:16+09:00")
    monkeypatch.setattr("tex_mcp_web.comments._now", lambda: "2026-11-16T15:08:09+00:00")
    asked = store.add(PaperAnchor(), "a request made after the cursor")
    first = await new()
    assert [c["id"] for c in first["comments"]] == [asked.id]
    assert read_cursor(project) == "2026-11-16T15:08:09+00:00"
    store.resolve(asked.id, "")
    assert (await new())["comments"] == []


def test_the_waiter_ends_when_no_one_reads_it_and_does_not_take_the_press(tmp_path):
    """A waiter whose reader is gone ends at the first line it cannot print, and leaves the
    press unacknowledged for the next waiter: a stopped monitor left a waiter that took
    presses no one heard."""
    import http.server
    import subprocess
    import threading

    acked = []

    class Page(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("X-Press", "1")
            self.end_headers()
            self.wfile.write(b"[review] reviewer called (press #1)")

        def do_POST(self):
            acked.append(self.path)
            self.send_response(200)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Page)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        waiter = subprocess.Popen([sys.executable, "-m", "tex_mcp_web.waiter", str(server.server_port), "one"],
                                  stdout=subprocess.PIPE, env={**os.environ, "XDG_CONFIG_HOME": str(tmp_path)})
        waiter.stdout.close()
        assert waiter.wait(timeout=20) == 0
        assert acked == []
    finally:
        server.shutdown()


@pytest.mark.asyncio
async def test_with_overleaf_picked_a_coauthor_asks_the_agent_only_in_a_picked_thread(bound_project, project):
    """With overleaf_picked, what a coauthor writes on Overleaf reaches the agent only in a
    thread the reviewer picked at the press, whole and once; what the reviewer writes on the
    page goes as always, and the wake-up line counts the same way."""
    pytest.importorskip("mcp")
    from aiohttp.test_utils import TestClient, TestServer

    from tex_mcp_web import overleaf
    from tex_mcp_web.comments import CommentStore, PaperAnchor
    from tex_mcp_web.config import load_config
    from tex_mcp_web.mcp_server import create_server
    from tex_mcp_web.server import TexMcpWebServer

    config = project / ".tex-mcp-web.yaml"
    config.write_text(config.read_text(encoding="utf-8")
                      + "overleaf: https://www.overleaf.com/project/0123456789abcdef01234567\n"
                      + "overleaf_picked: true\n", encoding="utf-8", newline="")
    mcp = create_server(bound_project)

    async def new() -> dict[str, list[str]]:
        told = json.loads((await mcp.call_tool("read_comments", {"new": True}))[0].text)["comments"]
        return {c["id"]: [e["text"] for e in c["entries"]] for c in told}

    store = CommentStore(project / ".tex-mcp-web" / "comments.json")
    asked = store.add(PaperAnchor(), "Which words?", name="Ann")
    other = store.add(PaperAnchor(), "Is this right?", name="Bo")
    overleaf.ledger_path(project).write_text(json.dumps({
        "t1": {"comment": asked.id, "messages": 1}, "t2": {"comment": other.id, "messages": 1}}),
        encoding="utf-8", newline="")
    server = TexMcpWebServer(load_config(config))
    client = TestClient(TestServer(server.app))
    await client.start_server()
    try:
        assert server.config.overleaf_picked
        assert "no new comments" in server._review_line()
        assert await new() == {}
        # The reviewer's own word in a thread from Overleaf goes alone.
        store.reply(other.id, "Check the units here.", author="human")
        assert "1 new comments" in server._review_line()
        assert await new() == {other.id: ["Check the units here."]}
        # A pick carries the thread whole, with what was carried before, and once.
        response = await client.post("/review-request", json={"picked": [asked.id, "c-unknown"]})
        assert response.status == 200
        assert overleaf.picked(project) == {asked.id}
        assert "1 new comments" in server._review_line()
        assert await new() == {asked.id: ["Which words?"]}
        assert overleaf.picked(project) == set()
        assert await new() == {}
        # A coauthor writes again and the thread is not picked: the agent is not called
        # for it, and it does not draft the public reply past words it has not read.
        async def write(**arguments) -> dict:
            return json.loads((await mcp.call_tool("write_comments", {"id": asked.id, **arguments}))[0].text)

        store.reply(asked.id, "And in which section?", author="human", name="Ann")
        assert "no new comments" in server._review_line() and await new() == {}
        replied = await write(action="reply", text="Noted.")
        assert "note" in replied
        assert "stale thread" in (await write(action="overleaf", text="In section 2.", rev=replied["rev"]))["error"]
        whole = json.loads((await mcp.call_tool("read_comments", {"ids": [asked.id]}))[0].text)["comments"][0]
        assert "error" not in await write(action="overleaf", text="In section 2.", rev=whole["rev"])
        # A press with no body still calls.
        assert (await client.post("/review-request")).status == 200
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_a_thread_left_on_no_words_on_overleaf_is_put_back_on_its_words(project):
    """Overleaf keeps a thread whose words were deleted on no words, and its highlight is
    gone there; the reading puts it back on the words it has here, once for the same words,
    and tries again after Overleaf refuses."""
    from tex_mcp_web.comments import ResolvedSource, SourceRangeAnchor
    from tex_mcp_web.config import load_config
    from tex_mcp_web.server import TexMcpWebServer

    server = TexMcpWebServer(load_config(project / ".tex-mcp-web.yaml"))
    comment = server.comments.add(SourceRangeAnchor("paper.tex", 5, 5), "Cite more?", name="Ann",
                                  resolved_source=ResolvedSource("paper.tex", 5, 5))
    puts, answers = [], [None, "refused", None]

    class Live:
        async def comment(self, path, words, line, thread, opened):
            puts.append((path, words, line, thread))
            return answers[len(puts) - 1]

    server.overleaf_live = Live()

    async def read(anchored: str) -> None:
        server._rehighlight_on_overleaf(server.comments.get(comment.id), {"thread_id": "t1", "anchored_text": anchored})
        await asyncio.gather(*server._overleaf_rehighlight_tasks)

    await read("")
    assert puts == [("paper.tex", "Some prose with \\cite{ref1}.", 5, "t1")]
    await read("")                      # the same words: not again
    assert len(puts) == 1
    await read("Some prose")            # on words again on Overleaf: forgotten
    await read("")
    await read("")                      # refused above, so tried once more
    assert len(puts) == 3


@pytest.mark.asyncio
async def test_an_agent_the_configuration_names_waits_in_a_lane_of_its_own(client):
    """A press for an agent named under agents goes to that agent's waiter with the model and
    effort picked from those listed, and a press for the listening session never reaches it,
    nor it that session's."""
    test_client, server = client
    server.review.POLL_TIMEOUT = 0.05
    assert (await test_client.get("/wait-review?agent=second&listener=-&pid=1")).status == 404
    assert (await test_client.post("/review-request", json={"agent": "second"})).status == 404
    server.config.agents = {"second": {"clients": ["second"], "models": ["small", "large"], "efforts": ["low", "high"]},
                            "third": {"clients": ["third"], "models": [], "efforts": []}}
    assert (await test_client.get("/wait-review?agent=second&listener=-&pid=1")).status == 204
    press = await test_client.post("/review-request", json={"agent": "second", "model": "large", "effort": "high"})
    assert press.status == 200 and (await press.json())["calls"] == 1
    assert server.review.calls == 0
    told = await test_client.get("/wait-review?agent=second&listener=-&pid=1")
    assert told.headers["X-Press"] == "1"
    assert (await told.text()).endswith("[model=large effort=high]")
    # Offered again until acknowledged, then not.
    assert (await test_client.get("/wait-review?agent=second&listener=-&pid=1")).status == 200
    await test_client.post("/wait-review/ack?upto=1&agent=second")
    assert (await test_client.get("/wait-review?agent=second&listener=-&pid=1")).status == 204
    # The listening session's press stays in its own lane, and so does another agent's.
    await test_client.post("/review-request")
    await test_client.post("/review-request", json={"agent": "third"})
    assert (server.review.calls, server.review.lanes["second"].calls, server.review.lanes["third"].calls) == (1, 1, 1)
    assert (await test_client.get("/wait-review?agent=second&listener=-&pid=1")).status == 204
    # An agent that lists no model or effort is told none.
    assert (await (await test_client.get("/wait-review?agent=third&listener=-&pid=1")).text()).endswith("read_comments(new=True)")
    # A model the configuration does not list is refused, and one left out is the first listed.
    refused = await test_client.post("/review-request", json={"agent": "second", "model": "rm -rf", "effort": "high"})
    assert refused.status == 400 and server.review.lanes["second"].calls == 1
    await test_client.post("/review-request", json={"agent": "second"})
    assert server.review.lanes["second"].choice == {"model": "small", "effort": "low"}
    # The page is told of every lane, with whether a press waits for its waiter and what a press
    # for it picks from.
    assert server.review.page_lanes()["second"] == {
        "waiters": 0, "queued": True, "calls": 2, "models": ["small", "large"], "efforts": ["low", "high"]}
    # Kept across a restart, as the listening session's are.
    again = TexMcpWebServer(server.config)
    lane = again.review.lane("second")
    assert (lane.calls, lane.consumed, lane.choice) == (2, 1, {"model": "small", "effort": "low"})


def test_the_waiter_of_a_lane_prints_one_press_and_ends(tmp_path):
    """--agent <name> --once: the waiter asks that agent's lane, prints the press, acknowledges it
    there, and ends."""
    import http.server
    import subprocess
    import threading

    asked, acked = [], []

    class Page(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            asked.append(self.path)
            self.send_response(200)
            self.send_header("X-Press", "3")
            self.end_headers()
            self.wfile.write(b"[review] reviewer called (press #3): 1 new comments [model=small effort=low]")

        def do_POST(self):
            acked.append(self.path)
            self.send_response(200)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Page)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        done = subprocess.run([sys.executable, "-m", "tex_mcp_web.waiter", str(server.server_port), "-",
                               "--agent", "second", "--once"], capture_output=True, text=True, encoding="utf-8",
                              stdin=subprocess.DEVNULL, timeout=20, env={**os.environ, "XDG_CONFIG_HOME": str(tmp_path)})
    finally:
        server.shutdown()
    assert done.returncode == 0
    assert done.stdout.strip().endswith("effort=low]")
    assert len(asked) == 1 and "agent=second" in asked[0]
    assert acked == ["/wait-review/ack?upto=3&agent=second"]


@pytest.mark.asyncio
async def test_listen_from_a_client_of_a_named_agent_waits_in_its_lane(bound_project, project, monkeypatch):
    """A client whose name holds one the configuration lists for an agent gets the waiter of
    that agent's lane, which ends after one press, and its listen() does not take presses from
    the session listening. Without the configuration it listens as any client does."""
    pytest.importorskip("mcp")
    from tex_mcp_web.mcp_server import create_server

    mcp = create_server(bound_project)
    context = SimpleNamespace(session=SimpleNamespace(client_params=SimpleNamespace(
        clientInfo=SimpleNamespace(name="second-cli-mcp-client"))))
    monkeypatch.setattr(mcp, "get_context", lambda: context)
    assert "--agent" not in json.loads((await mcp.call_tool("listen", {}))[0].text)["command"]
    config = project / ".tex-mcp-web.yaml"
    config.write_text(config.read_text(encoding="utf-8") + "agents:\n  second:\n    clients: [second, other]\n", encoding="utf-8")
    context.session.client_params.clientInfo.name = "claude-code"
    listening = json.loads((await mcp.call_tool("listen", {}))[0].text)["command"]
    assert "--agent" not in listening
    for name in ("second-cli-mcp-client", "Other"):
        context.session.client_params.clientInfo.name = name
        result = json.loads((await mcp.call_tool("listen", {}))[0].text)
        command = shlex.split(result["command"])
        assert command[2:] == ["tex_mcp_web.waiter", str(bound_project.require_shared().port), "-",
                               "--agent", "second", "--once"]
        assert "background shell command" in result["how"] and "Monitor" not in result["how"]
    import aiohttp

    async with aiohttp.ClientSession() as session:
        async with session.get(f"{bound_project.base_url()}/paper") as response:
            assert response.status == 200
