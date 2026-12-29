"""The review page behind a proxy that shows it under a path of its own (path_proxy.py), as one that
puts several pages behind one address does."""
from __future__ import annotations

import re
from pathlib import Path

from tests import chrome
from tests.path_proxy import Proxy
from tests.test_browser import available_port, needs_browser, post_json, wait_for_build, wait_until, write_page_pdf, PAPER
from tex_mcp_web.config import load_config
from tex_mcp_web.mcp_client import SharedProjectServer

STATIC = Path(__file__).resolve().parent.parent / "tex_mcp_web" / "static"


def test_the_page_names_no_address_from_the_top() -> None:
    """Every address the page's own files name is from where the page or the file is."""
    named = re.compile(r"""(?:fetch|URL|WebSocket|Worker|import|post|call|fetchJson)\(\s*["'`]/|from\s+["']/|(?:src|href|action)\s*[=:]\s*["'`]/"""
                       r"""|url\(["']?/""")
    files = [STATIC / "index.html", STATIC / "viewer.js", STATIC / "style.css", STATIC / "manifest.webmanifest",
             *(file for folder in ("page", "shared") for file in (STATIC / folder).iterdir() if file.suffix in (".js", ".css"))]
    found = {file.name: named.findall(file.read_text(encoding="utf-8")) for file in files}
    # comment-api.js puts its addresses after the base the page names.
    assert {name: at for name, at in found.items() if at and name != "comment-api.js"} == {}
    assert '": "/' not in (STATIC / "manifest.webmanifest").read_text(encoding="utf-8")


@needs_browser
def test_the_page_works_under_a_path(tmp_path: Path, monkeypatch) -> None:
    """The PDF, the source editor, the comments, the files and the socket all come through the path."""
    from tex_mcp_web import server as server_module
    from tex_mcp_web.compiler import CompileResult

    (tmp_path / "paper.tex").write_text(PAPER, encoding="utf-8")
    write_page_pdf(tmp_path / "paper.pdf", 300, 450, "Knead twice.")

    async def built(main_file, compiler, work_dir):
        return CompileResult(success=True, output_file=tmp_path / "paper.pdf")

    monkeypatch.setattr(server_module, "compile_tex", built)
    port = available_port()
    (tmp_path / ".tex-mcp-web.yaml").write_text(f"main: paper.tex\nport: {port}\n", encoding="utf-8")
    shared = SharedProjectServer(load_config(tmp_path / ".tex-mcp-web.yaml"))
    browser = proxy = None
    try:
        shared.ensure()
        wait_for_build(shared)
        proxy = Proxy(port)
        browser = chrome.launch()
        script = browser.execute_script
        browser.navigate(proxy.address)
        wait_until(lambda: shared.server.websockets)
        wait_until(lambda: script('return document.querySelector("#pdf-viewer embedpdf-container")?.shadowRoot'
                                  '?.querySelector("canvas, img") !== null'))
        script('document.querySelector(\'[data-view="source"]\').click();')
        wait_until(lambda: script('return window.ace?.edit("source-editor").getValue().includes("documentclass")'))
        # Ace fetches its mode for the file, and the server's own answers follow a change made there.
        wait_until(lambda: any("/ace/mode-latex.js" in path for path in proxy.passed))
        # A comment written through the path is kept, and the page is told of it on the socket.
        post_json(f"{proxy.address}comments", {"anchor": {"kind": "paper"}, "text": "Say how long it rests."})
        wait_until(lambda: "Say how long it rests." in script('return document.querySelector("#tab-comments").textContent'))
        assert [path for path in proxy.elsewhere if path != "/favicon.ico"] == []
        assert any(path.startswith("/pdf?v=") for path in proxy.passed) and "/ws" in proxy.passed
        browser.assert_quiet_console()
    finally:
        if browser is not None:
            browser.quit()
        if proxy is not None:
            proxy.stop()
        shared.stop()
