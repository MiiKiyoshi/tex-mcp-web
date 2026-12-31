"""Drive the review page in a real browser.

The comment sidebar is plain DOM code that the HTTP tests never execute, so the
one-click close and the in-place edit are exercised through actual clicks here.
"""

import base64
import json
import math
import re
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
import yaml

from tex_mcp_web.config import load_config
from tex_mcp_web.mcp_client import SharedProjectServer


from tests import chrome
from tests.chrome import needs_browser


PAPER = (
    "\\documentclass{article}\n"
    "\\begin{document}\n"
    "\\section{Introduction}\\label{sec:intro}\n"
    "Hello world.\n"
    "\\end{document}\n"
)


def screenshot(browser) -> bytes:
    """The viewport as a PNG at one image pixel per CSS pixel, as the tests measure it. Safari's
    driver gives the screen's pixels, of which a Mac's screen has several to a CSS pixel."""
    shot = base64.b64decode(browser.driver.get_screenshot_as_base64())
    if chrome.KIND == "safari":
        import pymupdf
        pixmap = pymupdf.Pixmap(shot)
        ratio = round(pixmap.width / browser.execute_script("return innerWidth"))
        if ratio > 1:
            pixmap.shrink(ratio.bit_length() - 1)
            shot = pixmap.tobytes("png")
    return shot


def time_zone(browser, name: str) -> None:
    """Have the browser read its clock in the time zone *name*, as "Pacific/Honolulu"."""
    if chrome.KIND == "safari":
        pytest.skip("Safari: the time zone a browser reads its clock in cannot be set")
    browser.driver.execute_cdp_cmd("Emulation.setTimezoneOverride", {"timezoneId": name})


# Whether the browser's canvas turns into an image. On some of the macOS machines CI runs on,
# Safari's canvas gives none (toBlob gives null, even for a few pixels), so no page of any PDF
# is drawn there, though the same Safari draws them on a Mac with a screen.
CANVAS_GIVES_AN_IMAGE = """const done = arguments[arguments.length - 1];
const canvas = document.createElement("canvas");
canvas.width = canvas.height = 8;
canvas.getContext("2d").fillRect(0, 0, 8, 8);
try { canvas.toBlob((blob) => done(blob !== null)); } catch (error) { done(false); }"""


def needs_page_image(browser) -> None:
    """Skip a test that needs the PDF's pages drawn, on a machine whose Safari cannot draw them."""
    if chrome.KIND == "safari" and not browser.driver.execute_async_script(CANVAS_GIVES_AN_IMAGE):
        pytest.skip("Safari: this machine's canvas gives no image, so no PDF page is drawn")


def type_keys(browser, keys):
    """Keys pressed one by one, with <C-[> for Ctrl+[ and <Enter> for Enter."""
    actions = browser.actions("key", "keyboard")
    for key in keys:
        if key == "<C-[>":
            actions.key_down("\ue009").key_down("[").key_up("[").key_up("\ue009")
        elif key == "<Enter>":
            actions.key_down("\ue007").key_up("\ue007")
        else:
            actions.key_down(key).key_up(key)
        # Keys come one after the other as a hand presses them, not all in one instant.
        actions.pause(15)
    actions.perform()

def show_view(browser, view: str) -> None:
    """The comment list's view, chosen as a reader chooses it in the list atop the tab, once the
    page has drawn the tab's views: each comment tab opens on open."""
    wait_until(lambda: browser.execute_script(
        'return [...document.querySelectorAll("#comment-filter option")].some((o) => o.value === arguments[0])',
        script_args=[view]))
    browser.execute_script('const f = document.querySelector("#comment-filter"); f.value = arguments[0];'
                           ' f.dispatchEvent(new Event("change"));', script_args=[view])


def available_port() -> int:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


def get_json(url: str) -> dict:
    with urllib.request.urlopen(url, timeout=3) as response:
        return json.loads(response.read().decode("utf-8"))


def post_suggested(base: str, shared, payload: dict, old: str, new: str) -> dict:
    """A reviewer's comment with the wording the agent proposed for it."""
    from tex_mcp_web.server import derive_suggestion

    asked = post_json(f"{base}/comments", payload)
    shared.server.comments.suggest(
        asked["id"], asked["updated"], "Reworded.",
        lambda current: derive_suggestion(shared.server.watch_dir, current.resolved_source, [(old, new)]))
    return get_json(f"{base}/comments/{asked['id']}")


def post_json(url: str, payload: dict) -> dict:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=5) as response:
        return json.loads(response.read().decode("utf-8"))


def wait_until(check, timeout: float = 30.0, seen=None):
    """Wait for check() to answer truly, and give its answer. When it does not in time, the
    failure says its last answer, and what seen() then gives when a seen is passed."""
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        try:
            last = check()
            if last:
                return last
        except Exception as error:
            last = error
        time.sleep(0.02)
    if seen is not None:
        try:
            last = f"{last}; seen: {seen()}"
        except Exception as error:
            last = f"{last}; seen: {error!r}"
    raise AssertionError(f"condition was not met: {last}")


def wait_for_build(shared, timeout: float = 60.0) -> None:
    """Wait until the server runs no build and has a build's result. A PDF an earlier build
    left on disk shows from the start, so a digest or a viewer on the page does not say that
    the first build has ended."""
    wait_until(lambda: not shared.server.compiling and shared.server.last_result is not None, timeout)


# The Preview's first page as drawn, and the Comment button of the bubble over a selection.
PREVIEW_PAGE = '''const rect = document.querySelector("embedpdf-container")?.shadowRoot
  ?.querySelector("canvas")?.getBoundingClientRect();'''
BUBBLE_COMMENT = '''Array.from(document.querySelector("embedpdf-container").shadowRoot.querySelectorAll("button"))
  .find((button) => button.textContent.trim() === "Comment" && button.getBoundingClientRect().width > 0)'''


def select_in_preview(browser, words, page_width: float) -> None:
    """Drag across *words*, a box in PDF points on the first page of *page_width* points, once the
    page lies still: the viewer draws a new PDF's page at its left edge and centers it a moment
    later, and a drag measured in between misses the words."""
    left, top, width = browser.execute_script(f"""
      const box = () => {{ {PREVIEW_PAGE} return rect && [rect.left, rect.top, rect.width]; }};
      return new Promise((done) => {{
        let last = "", since = performance.now();
        const look = () => {{
          const now = box();
          if (String(now) !== last) [last, since] = [String(now), performance.now()];
          if (now && performance.now() - since > 200) done(now);
          else setTimeout(look, 20);
        }};
        look();
      }});""")
    scale = width / page_width
    y = top + (words.y0 + words.y1) / 2 * scale
    # The pauses give Safari's driver time: without them it sometimes sends a press that
    # closely follows another as a release before the press, and the page sees no drag.
    browser.actions("pointer", "mouse", {"pointerType": "mouse"}) \
        .pointer_move(left + (words.x0 + 1) * scale, y).pause(50).pointer_down().pause(50) \
        .pointer_move(left + (words.x1 - 1) * scale, y, duration=300).pause(50).pointer_up().perform()


@needs_browser
def test_browser_comment_actions(tmp_path: Path) -> None:
    import pymupdf

    (tmp_path / "paper.tex").write_text(PAPER, encoding="utf-8")
    with pymupdf.open() as pdf:
        pdf.new_page().insert_text((72, 72), "Hello world.")
        pdf.save(tmp_path / "paper.pdf")
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(
        f"main: paper.tex\nport: {port}\n", encoding="utf-8"
    )

    shared = SharedProjectServer(load_config(config_path))
    browser = None
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{port}"
        wait_for_build(shared)
        comment = post_json(f"{base}/comments", {
            "anchor": {"kind": "paper"},
            "text": "typo herre",
        })
        cid = comment["id"]

        browser = chrome.launch()
        browser.set_window_rect(x=0, y=0, width=1500, height=1000)
        browser.navigate(base)
        show_view(browser, "open")
        wait_until(lambda: browser.execute_script(
            'return document.querySelectorAll("[data-comment-id]").length === 1'))
        # A paper with no Overleaf project and no threads from one has no leaf tab.
        assert browser.execute_script(
            'return getComputedStyle(document.querySelector(\'.tab-btn[data-tab="overleaf-comments"]\')).display') == "none"
        assert browser.execute_script(
            'return document.querySelectorAll(".sugg-apply").length') == 0
        pdf_zoom = wait_until(lambda: browser.execute_script('''
          const input = document.querySelector("embedpdf-container")?.shadowRoot
            ?.querySelector('input[name="zoom"]');
          const value = Number(input?.value);
          return value > 0 ? value : false;
        '''))

        browser.execute_script('document.querySelector("[data-view=source]").click()')
        wait_until(lambda: browser.execute_script(
            'return document.querySelector(".layout").classList.contains("view-source")'))
        wait_until(lambda: browser.execute_script(
            'return Boolean((window.wrappedJSObject || window).ace)'))
        wait_until(lambda: browser.execute_script('''
          const page = window.wrappedJSObject || window;
          const editor = page.ace.edit("source-editor");
          return editor.getValue().includes("Hello world.")
            && editor.session.getMode().$id === "ace/mode/latex";
        '''))
        assert browser.execute_script('''
          return [document.querySelector("#source-file").textContent,
            getComputedStyle(document.querySelector("#pdf-pane")).display,
            getComputedStyle(document.querySelector("#source-pane")).display];
        ''') == ["paper.tex", "none", "flex"]
        browser.execute_script('''
          const page = window.wrappedJSObject || window;
          const editor = page.ace.edit("source-editor");
          const Range = page.ace.require("ace/range").Range;
          editor.selection.setRange(new Range(3, 0, 3, 12));
          document.querySelector("#source-comment-btn").click();
        ''')
        wait_until(lambda: browser.execute_script(
            'return document.querySelector("#compose-dialog").open'))
        # The comment box holds the words to the agent and nothing else to fill in.
        assert browser.execute_script('''
          return [document.querySelector("#compose-anchor").textContent,
            [...document.querySelectorAll("#compose-form textarea")].filter((box) => box.offsetParent !== null).length];
        ''') == ["Source: paper.tex:4-4", 1]
        browser.execute_script('''
          const input = document.querySelector("#compose-text");
          input.value = "Clarify this source sentence.";
          input.dispatchEvent(new Event("input", {bubbles: true}));
          document.querySelector("#compose-form").requestSubmit();
        ''')
        source_comment = wait_until(lambda: next(
            (item for item in get_json(f"{base}/comments")["comments"]
             if item["anchor"]["kind"] == "source_range"),
            None,
        ))
        source_cid = source_comment["id"]
        assert source_comment["anchor"] == {
            "kind": "source_range", "file": "paper.tex", "line_start": 4, "line_end": 4,
            "column_start": 0, "column_end": 12,
        }
        assert source_comment["source_selector"]["exact"] == "Hello world."
        assert "suggestion" not in source_comment
        # A suggestion on the same words, as the agent leaves one.
        urllib.request.urlopen(urllib.request.Request(
            f"{base}/comments/{source_cid}", method="DELETE"), timeout=5).close()
        source_comment = post_suggested(base, shared, {
            "anchor": source_comment["anchor"], "text": "Clarify this source sentence."},
            "Hello world.", "Hello applied.")
        source_cid = source_comment["id"]
        assert source_comment["suggestion"] == {
            "file": "paper.tex",
            "changes": [{"old": "Hello world.", "new": "Hello applied."}],
        }
        wait_until(lambda: browser.execute_script(f'''
          const cards = Array.from(document.querySelectorAll("[data-comment-id]"));
          const source = cards.find((node) => node.dataset.commentId === "{source_cid}");
          return document.querySelectorAll(".sugg-apply").length === 1
            && source?.querySelector(".sugg-apply")?.textContent === "Apply suggestion";
        '''))
        browser.execute_script(f'''
          const source = Array.from(document.querySelectorAll("[data-comment-id]"))
            .find((node) => node.dataset.commentId === "{source_cid}");
          source.querySelector(".sugg-apply").click();
        ''')
        applied = wait_until(lambda: (
            current
            if len((current := get_json(f"{base}/comments/{source_cid}"))["thread"]) > 2
            else None
        ))
        assert applied["status"] == "open"
        assert applied["thread"][-1]["edits"] == ["paper.tex:4-4"]
        # The proposal is in the file now, so the card no longer offers it.
        assert "suggestion" not in applied
        wait_until(lambda: browser.execute_script(f'''
          const source = Array.from(document.querySelectorAll("[data-comment-id]"))
            .find((node) => node.dataset.commentId === "{source_cid}");
          return source !== undefined && source.querySelector(".sugg-apply") === null;
        '''))
        wait_until(lambda: browser.execute_script('''
          const page = window.wrappedJSObject || window;
          return page.ace.edit("source-editor").getValue().includes("Hello applied.");
        '''))
        refreshed = get_json(f"{base}/comments/{source_cid}")
        assert refreshed["status"] == "open"
        assert "stale" not in refreshed
        wait_until(lambda: browser.execute_script('''
          return document.querySelectorAll("#source-editor .source-comment-highlight").length === 1
            && document.querySelectorAll("#source-editor .source-comment-line").length === 1;
        '''))
        browser.execute_script('''
          const page = window.wrappedJSObject || window;
          const editor = page.ace.edit("source-editor");
          editor.setValue(editor.getValue().replace("Hello applied.", "Hello editor."), -1);
          document.querySelector("#source-save-btn").click();
        ''')
        wait_until(lambda: "Hello editor." in (tmp_path / "paper.tex").read_text(encoding="utf-8"))
        wait_until(lambda: browser.execute_script(
            'return document.querySelector("#source-status").textContent === "Saved"'))

        browser.execute_script('document.querySelector("[data-view=split]").click()')
        wait_until(lambda: browser.execute_script('''
          return document.querySelector(".layout").classList.contains("view-split")
            && getComputedStyle(document.querySelector("#pdf-pane")).display !== "none"
            && getComputedStyle(document.querySelector("#source-pane")).display === "flex";
        '''))
        split_zoom = wait_until(lambda: browser.execute_script('''
          const input = document.querySelector("embedpdf-container")?.shadowRoot
            ?.querySelector('input[name="zoom"]');
          const value = Number(input?.value);
          return value > 0 && value < arguments[0] ? value : false;
        ''', script_args=[pdf_zoom]))
        assert split_zoom < pdf_zoom
        browser.execute_script('document.querySelector("[data-view=pdf]").click()')
        wait_until(lambda: browser.execute_script(
            'return document.querySelector(".layout").classList.contains("view-pdf")'))
        browser.execute_script(f'''
          const card = Array.from(document.querySelectorAll("[data-comment-id]"))
            .find((node) => node.dataset.commentId === "{source_cid}");
          card.querySelector(".cmt-preview, .cmt-id").click();
        ''')
        wait_until(lambda: browser.execute_script('''
          const page = window.wrappedJSObject || window;
          return document.querySelector(".layout").classList.contains("view-source")
            && page.ace.edit("source-editor").getCursorPosition().row === 3;
        '''))
        browser.execute_script('document.querySelector("[data-view=pdf]").click()')
        wait_until(lambda: browser.execute_script(
            'return document.querySelector(".layout").classList.contains("view-pdf")'))

        assert browser.execute_script('''
          const button = document.querySelector("#call-agent-btn");
          return [button.classList.contains("agent-offline"), button.disabled,
            button.getAttribute("aria-label"), button.title, getComputedStyle(button).color];
        ''') == [True, False, "Queue call for agent",
                 f"No agent is listening. The call will be queued until one connects ({chrome.MOD_ALT}+Enter)", "rgb(180, 74, 67)"]
        with ThreadPoolExecutor(max_workers=1) as pool:
            waiter = pool.submit(lambda: urllib.request.urlopen(
                f"{base}/wait-review?listener=one&pid={os.getpid()}", timeout=10).read())
            wait_until(lambda: browser.execute_script('''
              const button = document.querySelector("#call-agent-btn");
              return button.classList.contains("agent-ready")
                && button.getAttribute("aria-label") === "Call agent"
                && button.title === arguments[0]
                && getComputedStyle(button).color === "rgb(79, 119, 88)";
            ''', [f"Call the agent ({chrome.MOD_ALT}+Enter)"]))
            browser.execute_script('document.querySelector("#call-agent-btn").click()')
            wait_until(lambda: browser.execute_script(
                'return document.querySelector("#call-agent-word").textContent === "Called"'))
            assert waiter.result(timeout=10).startswith(b"[review]")
        wait_until(lambda: browser.execute_script('''
          const button = document.querySelector("#call-agent-btn");
          return button.classList.contains("agent-offline") && !button.disabled;
        '''))
        # Ctrl+Alt+Enter presses the bell.
        browser.execute_script('document.body.dispatchEvent(new KeyboardEvent("keydown",'
                               ' {key: "Enter", ctrlKey: true, altKey: true, bubbles: true}))')
        wait_until(lambda: browser.execute_script(
            'return document.querySelector("#call-agent-word").textContent === "Queued"'))
        browser.execute_script(f'''
          const card = Array.from(document.querySelectorAll("[data-comment-id]"))
            .find((node) => node.dataset.commentId === "{cid}");
          card.querySelector(".cmt-preview, .cmt-id").click();
        ''')
        wait_until(lambda: browser.execute_script(
            f'return document.querySelector("[data-comment-id=\\"{cid}\\"] .cmt-edit") !== null'))

        wait_until(lambda: browser.execute_script('''
          const viewer = document.querySelector("embedpdf-container");
          return viewer && !viewer.dispatchEvent(new KeyboardEvent("keydown", {
            key: "c", metaKey: true, bubbles: true, cancelable: true, composed: true,
          }));
        '''))
        # Text selected outside the Preview copies natively: the sidebar, the Settings
        # dialog, the note above the editor.
        assert browser.execute_script('''
          const selection = window.getSelection();
          const select = (node) => {
            const range = document.createRange();
            range.selectNodeContents(node);
            selection.removeAllRanges();
            selection.addRange(range);
            return selection.toString();
          };
          const allowed = (target, modifier) => target.dispatchEvent(new KeyboardEvent(
            "keydown", { key: "c", [modifier]: true, bubbles: true,
              cancelable: true, composed: true }));
          const text = document.querySelector(".thread-text");
          const result = {
            selected: select(text),
            mac: allowed(text, "metaKey"),
            ctrl: allowed(document.body, "ctrlKey"),
          };
          // The editor takes its own Ctrl+C, whatever is selected elsewhere.
          const field = document.querySelector("#source-editor textarea");
          result.field = false;
          field.addEventListener("keydown", () => { result.field = true; }, { once: true });
          allowed(field, "ctrlKey");
          const dialog = document.querySelector("#settings-dialog");
          dialog.showModal();
          result.settings = [select(dialog.querySelector("h3")), allowed(dialog, "ctrlKey")];
          dialog.close();
          document.querySelector("[data-view=split]").click();
          const notice = document.querySelector("#overleaf-file-notice");
          notice.textContent = "Co Author edited this file on Overleaf.";
          notice.hidden = false;
          result.notice = [select(notice), allowed(notice, "ctrlKey")];
          notice.hidden = true;
          document.querySelector("[data-view=pdf]").click();
          selection.removeAllRanges();
          result.pdf = allowed(document.querySelector("embedpdf-container"), "metaKey");
          return result;
        ''') == {"selected": "typo herre", "mac": True, "ctrl": True, "field": True,
                 "settings": ["Settings", True],
                 "notice": ["Co Author edited this file on Overleaf.", True], "pdf": False}

        browser.execute_script(f'''
          const findCard = () => Array.from(document.querySelectorAll("[data-comment-id]"))
            .find((node) => node.dataset.commentId === "{cid}");
          findCard().querySelector(".cmt-edit").click();
          // The click re-renders the card, so the editor is looked up on the new node.
          const card = findCard();
          const input = card.querySelector(".entry-edit-input");
          input.value = "typo here";
          input.dispatchEvent(new Event("input", {{bubbles: true}}));
          Array.from(card.querySelectorAll("button")).find((b) => b.textContent === "Save").click();
        ''')
        wait_until(lambda: get_json(f"{base}/comments/{cid}")["thread"][0]["text"] == "typo here")
        assert len(get_json(f"{base}/comments/{cid}")["thread"]) == 1

        browser.execute_script(f'''
          const card = Array.from(document.querySelectorAll("[data-comment-id]"))
            .find((node) => node.dataset.commentId === "{cid}");
          Array.from(card.querySelectorAll("button")).find((b) => b.textContent === "Resolve").click();
        ''')
        wait_until(lambda: get_json(f"{base}/comments/{cid}")["status"] == "resolved")
        assert len(get_json(f"{base}/comments/{cid}")["thread"]) == 1

        browser.set_window_rect(width=500, height=900)
        wait_until(lambda: browser.execute_script("return window.innerWidth <= 560"))
        mobile = browser.execute_script('''
          const workspace = document.querySelector("#workspace").getBoundingClientRect();
          const sidebar = document.querySelector("#sidebar").getBoundingClientRect();
          const grip = document.querySelector("#sidebar-grip");
          const topbar = document.querySelector(".topbar");
          return {workspaceWidth: workspace.width, workspaceBottom: workspace.bottom,
            sidebarWidth: sidebar.width, sidebarTop: sidebar.top, sidebarHeight: sidebar.height,
            gripDisplay: getComputedStyle(grip).display,
            topbarOverflow: topbar.scrollWidth - topbar.clientWidth};
        ''')
        assert mobile["sidebarTop"] >= mobile["workspaceBottom"] - 2
        assert abs(mobile["sidebarWidth"] - mobile["workspaceWidth"]) <= 2
        assert mobile["gripDisplay"] == "flex"
        assert mobile["topbarOverflow"] <= 1

        grip_box = browser.execute_script('''
          const box = document.querySelector("#sidebar-grip").getBoundingClientRect();
          return {x: Math.round(box.left + box.width / 2),
            y: Math.round(box.top + box.height / 2)};
        ''')
        drag = browser.actions("pointer", "mouse", {"pointerType": "mouse"})
        drag.pointer_move(grip_box["x"], grip_box["y"]).pointer_down()
        drag.pointer_move(grip_box["x"], grip_box["y"] - 80, duration=100)
        drag.pointer_up().perform()
        wait_until(lambda: browser.execute_script(
            'return Number(localStorage.getItem("texMcpPanelHeight"))')
            > mobile["sidebarHeight"] + 40)
        dragged_height = browser.execute_script(
            'return document.querySelector("#sidebar").getBoundingClientRect().height')
        assert dragged_height > mobile["sidebarHeight"] + 40

        # The tabs under the bar are dragged as it is, by as much as the pointer moves, and the
        # drag chooses no tab. A press that does not move chooses one.
        panel = '''
          const tab = document.querySelector('.tab-btn[data-tab="compile"]').getBoundingClientRect();
          return {height: document.querySelector("#sidebar").getBoundingClientRect().height,
                  tab: document.querySelector(".tab-btn.active").dataset.tab,
                  x: Math.round(tab.left + tab.width / 2), y: Math.round(tab.top + tab.height / 2)};'''
        before = browser.execute_script(panel)
        assert before["tab"] == "comments", before
        drag = browser.actions("pointer", "mouse", {"pointerType": "mouse"})
        drag.pointer_move(before["x"], before["y"]).pointer_down()
        drag.pointer_move(before["x"], before["y"] + 30, duration=100)
        drag.pointer_move(before["x"], before["y"] + 60, duration=100)
        drag.pointer_up().perform()
        after = wait_until(lambda: (lambda now: now if abs(before["height"] - 60 - now["height"]) <= 1 else None)(
            browser.execute_script(panel)))
        assert after["tab"] == "comments", after
        assert abs(browser.execute_script('return Number(localStorage.getItem("texMcpPanelHeight"))') - after["height"]) <= 1
        time.sleep(0.5)     # the quiet after a drag, in which the panel takes no click
        browser.find_element("css selector", '.tab-btn[data-tab="compile"]').click()
        tapped = browser.execute_script(panel)
        assert tapped["tab"] == "compile" and tapped["height"] == after["height"], (after, tapped)
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


@needs_browser
def test_a_folder_without_its_paper_says_what_brings_it(tmp_path: Path) -> None:
    """A reviewer whose paper is only on Overleaf opens the page of an empty folder. The
    Preview names the missing file and the step that brings the paper, not a failed build."""
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(f"main: paper.tex\nport: {port}\n", encoding="utf-8")
    shared = SharedProjectServer(load_config(config_path))
    browser = None
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{port}"
        wait_until(lambda: get_json(f"{base}/paper") is not None)
        browser = chrome.launch()
        browser.navigate(base)
        said = lambda: browser.execute_script('return document.querySelector("#pdf-viewer")?.textContent ?? ""')
        wait_until(lambda: said() == "paper.tex is not in this folder. If the paper is on Overleaf, "
                                     "Connect Overleaf brings it here.")
        # Connect Overleaf opens Settings at its head, where the link goes, though the dialog is
        # taller than its room and the focus is on Close at its foot.
        dialog = lambda code: browser.execute_script(f'const d = document.querySelector("#settings-dialog"); {code}')
        dialog('d.style.maxHeight = "220px";')
        browser.execute_script('document.querySelector("#overleaf-live-btn").click()')
        wait_until(lambda: dialog("return d.open"))
        assert dialog("return d.scrollHeight > d.clientHeight + 100")
        wait_until(lambda: dialog("return d.scrollTop === 0"))
        time.sleep(0.3)
        assert dialog("return d.scrollTop") == 0
        dialog('d.close(); d.style.maxHeight = "";')
        # Once the paper is written, Compile builds it.
        (tmp_path / "paper.tex").write_text(
            "\\documentclass{article}\n\\begin{document}\nTea.\n\\end{document}\n", encoding="utf-8")
        browser.execute_script('document.querySelector("#compile-btn").click()')
        wait_until(lambda: "is not in this folder" not in said(), timeout=30)
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


@needs_browser
def test_the_page_says_which_colour_scheme_each_of_its_themes_is(tmp_path: Path) -> None:
    """A browser that paints light-only pages dark by itself, as a phone set to dark may, reads
    from the page as it is sent that it has a light and a dark theme, and from each theme which
    scheme it is: the page keeps its own dark theme and the PDF its own colours."""
    (tmp_path / "paper.tex").write_text(PAPER, encoding="utf-8")
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(f"main: paper.tex\nport: {port}\n", encoding="utf-8")
    shared = SharedProjectServer(load_config(config_path))
    browser = None
    try:
        shared.ensure()
        sent = urllib.request.urlopen(f"http://127.0.0.1:{port}/").read().decode("utf-8")
        assert '<meta name="color-scheme" content="light dark">' in sent
        browser = chrome.launch()
        browser.prefer_scheme("dark")
        browser.navigate(f"http://127.0.0.1:{port}/")
        scheme = lambda: browser.execute_script("return getComputedStyle(document.documentElement).colorScheme")
        wait_until(lambda: scheme() == "dark")
        for theme, expected in (("light", "light"), ("warm", "light"), ("dark", "dark")):
            browser.execute_script('document.querySelector("#settings-btn").click()')
            browser.execute_script(f'document.querySelector("[data-theme-choice={theme}]").click()')
            assert scheme() == expected, theme
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


@needs_browser
def test_the_page_installs_as_an_app_whose_bar_takes_the_ground_of_the_theme(tmp_path: Path, monkeypatch) -> None:
    """A page that asks for its token, opened from its link, installs as an app: the manifest
    and its icons come with the page's cookie. The bar takes the ground of the theme shown."""
    from tex_mcp_web import page_token

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config-home"))
    (tmp_path / "paper.tex").write_text(PAPER, encoding="utf-8")
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(f"main: paper.tex\nport: {port}\npage_token: true\n", encoding="utf-8")
    shared = SharedProjectServer(load_config(config_path))
    browser = None
    try:
        shared.ensure()
        browser = chrome.launch()
        browser.prefer_scheme("dark")
        browser.navigate(f"http://127.0.0.1:{port}/?token={page_token.read_token()}")
        bar = lambda: browser.execute_script('return document.querySelector("meta[name=theme-color]").content')
        wait_until(lambda: bar() == "#4a4944")
        if chrome.KIND != "safari":
            wait_until(lambda: browser.driver.execute_cdp_cmd("Page.getInstallabilityErrors", {})["installabilityErrors"] == [])
        browser.execute_script('document.querySelector("#settings-btn").click()')
        browser.execute_script('document.querySelector("[data-theme-choice=warm]").click()')
        assert bar() == "#e7e1d7"
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


@needs_browser
def test_the_bell_calls_an_agent_the_configuration_names(tmp_path: Path) -> None:
    """With agents in the configuration, the reviewer picks beside the bell which agent it
    calls, with the model and effort that agent lists. The bell is green for the agent picked
    while that agent waits, the press reaches its waiter alone, and the row over the threads
    stays one line however narrow the panel."""
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(f"main: paper.tex\nport: {port}\n", encoding="utf-8")
    (tmp_path / "paper.tex").write_text(
        "\\documentclass{article}\n\\begin{document}\nTea.\n\\end{document}\n", encoding="utf-8")
    shared = SharedProjectServer(load_config(config_path))
    browser = None
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{port}"
        wait_until(lambda: get_json(f"{base}/paper") is not None)
        browser = chrome.launch()
        browser.navigate(base)
        shown = lambda: browser.execute_script("""
          return ["#call-agent-select", "#agent-model-select", "#agent-effort-select"].map((id) => {
            const box = document.querySelector(id);
            return !box.classList.contains("hidden") ? [...box.options].map((option) => option.textContent).join() + "=" + box.value : null;
          });""")
        # Without agents there is no choice beside the bell. Naming them in the configuration
        # while the page is open brings it, and the state another version kept for an agent
        # of the same name is left alone.
        wait_until(lambda: browser.execute_script('return document.querySelector("#call-agent-btn").offsetWidth > 0'))
        assert shown() == [None, None, None]
        (tmp_path / ".tex-mcp-web").mkdir(exist_ok=True)
        (tmp_path / ".tex-mcp-web" / "review-state-second.json").write_text('{"calls": 1, "consumed": 1}', encoding="utf-8")
        config_path.write_text(f"main: paper.tex\nport: {port}\nagents:\n  second:\n    models: [small, large]\n"
                               "    efforts: [low, high]\n  third:\n", encoding="utf-8")
        # The page starts on the session listening, which has no model to pick.
        wait_until(lambda: shown() == ["Agent,Second,Third=", None, None])
        pick = lambda box, value: browser.execute_script(
            "const box = document.querySelector(arguments[0]); box.value = arguments[1];"
            ' box.dispatchEvent(new Event("change", {bubbles: true}));', [box, value])
        pick("#call-agent-select", "third")
        assert shown() == ["Agent,Second,Third=third", None, None]
        pick("#call-agent-select", "second")
        assert shown() == ["Agent,Second,Third=second", "small,large=small", "low,high=low"]
        pick("#agent-model-select", "large")
        # A wide panel holds the three choices and the bell on one line. One with less room
        # keeps the agent and the bell in the row and puts the model and effort behind the
        # dots, and the narrowest puts all four there, where they can still be reached.
        fits = """
          const row = document.querySelector(".filter-row");
          const box = row.getBoundingClientRect();
          const shown = [...row.querySelectorAll("select, input, .icon-btn:not(.sort-icon)")]
            .filter((node) => node.offsetWidth > 0 && !node.closest(".comment-rare-group"));
          const items = shown.map((node) => node.getBoundingClientRect());
          const apart = (a, b) => a.right <= b.left + 0.5 || b.right <= a.left + 0.5;
          const behind = [...document.querySelectorAll(".comment-rare-group > select, .comment-rare-group > button")];
          return box.height < 40 && items.every((a, i) => a.left >= box.left - 0.5 && a.right <= box.right + 0.5
              && items.every((b, j) => i === j || apart(a, b)))
            && [shown.map((node) => node.id), behind.map((node) => node.id)];"""
        choices = ["call-agent-select", "agent-model-select", "agent-effort-select", "call-agent-btn"]
        for width, hidden in ((900, []), (380, choices[1:3]), (200, choices[1:3] + [choices[0], choices[3]])):
            browser.execute_script(
                f'document.querySelector(".layout").style.setProperty("--tex-mcp-sidebar-width", "{width}px")')
            browser.execute_script('window.dispatchEvent(new Event("resize"))')

            def placed():
                found = browser.execute_script(fits)
                return found and [one for one in found[1] if one in choices] == hidden and (
                    set(choices) - set(hidden) <= set(found[0]))
            wait_until(placed, timeout=5)
        browser.execute_script(
            'document.querySelector(".layout").style.setProperty("--tex-mcp-sidebar-width", "900px")')
        browser.execute_script('window.dispatchEvent(new Event("resize"))')
        # The bell is red until the picked agent waits, and its press goes to that agent alone.
        ready = lambda: browser.execute_script(
            'return document.querySelector("#call-agent-btn").classList.contains("agent-ready")')
        assert not ready()
        with ThreadPoolExecutor(max_workers=1) as pool:
            waiter = pool.submit(lambda: urllib.request.urlopen(
                f"{base}/wait-review?agent=second&listener=-&pid={os.getpid()}", timeout=10).read())
            wait_until(ready)
            pick("#call-agent-select", "")
            assert not ready()
            pick("#call-agent-select", "second")
            assert ready() and shown()[1] == "small,large=large"
            browser.execute_script('document.querySelector("#call-agent-btn").click()')
            wait_until(lambda: browser.execute_script(
                'return document.querySelector("#call-agent-word").textContent === "Called"'))
            assert waiter.result(timeout=10).endswith(b"[model=large effort=low]")
        kept = tmp_path / ".tex-mcp-web"
        assert json.loads((kept / "review-lane-second.json").read_text(encoding="utf-8"))["calls"] == 1
        assert not (kept / "review-state.json").exists()
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


# A page of the bell alone, with two ways to call: one to a session that listens, and one that
# runs at once and has a note of its own. Each press is recorded in window.presses.
BELL_WAYS_PAGE = """<!doctype html><html><head>
<link rel="stylesheet" href="/static/shared/look.css"><link rel="stylesheet" href="/static/shared/comment-panel.css">
<link rel="stylesheet" href="/static/shared/agent-bell.css"></head>
<body><div class="filter-row"><span id="row" class="row-group"></span></div><p id="undo-line"></p>
<script type="module">
import { createAgentBell } from "/static/shared/agent-bell.js";
window.presses = [];
window.bell = createAgentBell({ wordStays: 500, ways: [
  { name: "Session", does: "call a session that listens",
    call: async (lane) => { window.presses.push(["Session", lane]); return { calls: 1, delivered: false }; } },
  { name: "Command", does: "start the command", listens: false, note: () => window.commandNote ?? "",
    call: async (lane) => { window.presses.push(["Command", lane]); return { delivered: true, said: "Started" }; } },
] }, { prefix: "bellTest", row: document.querySelector("#row"), noteBefore: document.querySelector("#undo-line"), fit: () => {} });
window.bell.attach();
</script></body></html>"""


@needs_browser
def test_a_bell_with_two_ways_calls_by_the_way_chosen_and_keeps_it(tmp_path: Path) -> None:
    """A page that offers two ways to call has a button beside the bell that names the way, says
    what a press on it does, and chooses the next way. The bell calls by the way chosen: a way to
    a session that listens is red and queued while none does, and a way that runs at once is
    green, says its own word after a press and its own note over the list. The browser keeps
    the way chosen, and behind the dots the button reads its label alone. A page with one way,
    as this one, has no such button."""
    (tmp_path / "paper.tex").write_text(PAPER, encoding="utf-8")
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(f"main: paper.tex\nport: {port}\n", encoding="utf-8")
    shared = SharedProjectServer(load_config(config_path))
    browser = None
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{port}"
        wait_until(lambda: get_json(f"{base}/paper") is not None)
        browser = chrome.launch()
        browser.navigate(base)
        script = browser.execute_script
        wait_until(lambda: script('return document.querySelector("#call-agent-btn") !== null'))
        assert script('return document.querySelector("#call-by-btn")') is None
        frame = '''return new Promise((done) => {
          document.querySelector("iframe")?.remove();
          const frame = document.createElement("iframe");
          frame.srcdoc = arguments[0];
          frame.addEventListener("load", () => done(true), { once: true });
          document.body.append(frame);
        });'''
        in_frame = lambda code: script(f'const w = document.querySelector("iframe").contentWindow, d = w.document; {code}')
        seen = '''const by = d.querySelector("#call-by-btn"), bell = d.querySelector("#call-agent-btn"), note = d.querySelector("#call-agent-why");
          return { way: by.textContent.trim(), label: by.getAttribute("aria-label"), title: by.title,
                   ready: bell.classList.contains("agent-ready"), bell: bell.title, word: d.querySelector("#call-agent-word").textContent,
                   note: note.hidden ? null : note.textContent, presses: w.presses };'''
        script(frame, [BELL_WAYS_PAGE])
        wait_until(lambda: in_frame("return Boolean(w.bell)"))
        key = f"({chrome.MOD_ALT}+Enter)"
        assert in_frame(seen) == {
            "way": "Session", "label": "The bell calls: Session",
            "title": "The bell is set to call a session that listens. Press to start the command instead.",
            "ready": False, "bell": f"No agent is listening. The call will be queued until one connects {key}",
            "word": "", "note": None, "presses": []}
        # By the session way a press with none listening is queued, and the note says so.
        in_frame('d.querySelector("#call-agent-btn").click()')
        wait_until(lambda: in_frame(seen)["word"] == "Queued")
        assert in_frame(seen)["note"] == "No agent is listening yet, so the call is queued until one listens."
        assert in_frame(seen)["presses"] == [["Session", None]]
        # The way that runs at once: green, its own title, and its own note when it has one.
        in_frame('d.querySelector("#call-by-btn").click()')
        assert {name: value for name, value in in_frame(seen).items() if name in ("way", "title", "ready", "bell", "note")} == {
            "way": "Command", "title": "The bell is set to start the command. Press to call a session that listens instead.",
            "ready": True, "bell": f"Start the command {key}", "note": None}
        in_frame('w.commandNote = "The command is running."; w.bell.show();')
        assert in_frame(seen)["note"] == "The command is running."
        wait_until(lambda: not in_frame('return d.querySelector("#call-agent-btn").disabled'))
        in_frame('d.dispatchEvent(new w.KeyboardEvent("keydown", {key: "Enter", ctrlKey: true, altKey: true, bubbles: true}))')
        wait_until(lambda: in_frame(seen)["word"] == "Started")
        assert in_frame(seen)["presses"] == [["Session", None], ["Command", None]]
        # Out of reach of its server the bell is red whatever the way.
        in_frame("w.bell.show({ gone: true })")
        assert [in_frame(seen)[name] for name in ("ready", "bell")] == [False, "The page's server cannot be reached"]
        # Behind the dots the button reads its label alone.
        assert in_frame('''const group = d.createElement("div"); group.className = "comment-rare-group"; d.body.append(group);
          group.append(d.querySelector("#call-by-btn"));
          return w.getComputedStyle(d.querySelector("#call-by-btn .way-name")).display''') == "none"
        # The browser keeps the way chosen.
        assert in_frame('return w.localStorage.getItem("bellTestCallBy")') == "Command"
        script(frame, [BELL_WAYS_PAGE])
        wait_until(lambda: in_frame("return Boolean(w.bell)"))
        assert [in_frame(seen)[name] for name in ("way", "ready")] == ["Command", True]
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


@needs_browser
def test_the_page_says_why_it_waits_and_catches_up_when_its_server_returns(tmp_path: Path) -> None:
    """Nothing greyed, waiting or out of date goes unexplained. A first build that fails says
    so in the Preview, a source changed since the build and a config the server cannot take
    say so in the top bar, a comment asked for over unsaved edits says to save, a suggestion
    the file no longer fits says so on its card, a call no agent hears says so above the
    list, and a server that stopped says so across the top. A page that could not hear its
    server reads again what it missed once it can."""
    import asyncio

    paper = tmp_path / "paper.tex"
    paper.write_text("\\documentclass{article}\n\\begin{document}\n\\badcommand\n\\end{document}\n", encoding="utf-8")
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config = f"main: paper.tex\nport: {port}\n"
    config_path.write_text(config, encoding="utf-8")
    shared = SharedProjectServer(load_config(config_path))
    browser = None
    script = lambda code, *args: browser.execute_script(code, list(args))
    text = lambda selector: script(f'return document.querySelector("{selector}")?.textContent ?? ""')
    shown = lambda selector: script(f'const node = document.querySelector("{selector}"); return Boolean(node) && !node.hidden')
    status = lambda: text("#compile-status")
    editor = '(window.wrappedJSObject || window).ace.edit("source-editor")'
    ahead = " · source changed, Compile to update"
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{port}"
        wait_until(lambda: get_json(f"{base}/paper") is not None)
        browser = chrome.launch()
        browser.navigate(base)

        # The first build fails: the Preview says so, and its button opens Problems.
        wait_until(lambda: text("#pdf-viewer").startswith("The build failed. See Problems for details."))
        script('document.querySelector("#pdf-viewer button")?.click()')
        wait_until(lambda: script('return document.querySelector(".tab-btn[data-tab=compile]").classList.contains("active")'))

        # A source changed after the build says so in the top bar, once, until a build.
        script('document.querySelector("[data-view=split]").click()')
        wait_until(lambda: script(f'return {editor}.getValue().includes("badcommand")'))
        paper.write_text(PAPER, encoding="utf-8")
        # The editor shows the file as it is on disk, line ends included, which Windows writes as CRLF.
        wait_until(lambda: script(f'return {editor}.getValue()') == paper.read_bytes().decode("utf-8"))
        wait_until(lambda: status().endswith(ahead))
        paper.write_text(PAPER + "% again\n", encoding="utf-8")
        wait_until(lambda: script(f'return {editor}.getValue()').rstrip().endswith("% again"))
        wait_until(lambda: status().count("source changed") == 1)
        # The build that follows shows the PDF in the Preview's place.
        script('document.querySelector("#compile-btn").click()')
        wait_until(lambda: script('return document.querySelector("#pdf-viewer embedpdf-container") !== null'))
        wait_until(lambda: status().startswith("✓ ok") and "source changed" not in status())

        # A new source file makes the top bar say the build is behind it.
        (tmp_path / "extra.tex").write_text("Extra.\n", encoding="utf-8")
        wait_until(lambda: status().endswith(ahead))

        # A config the server cannot take is said until it can, and then the build's word is back.
        before = status()
        config_path.write_text(f"main: paper.tex\nport: {port + 1}\n", encoding="utf-8")
        wait_until(lambda: status().startswith("config error: port changed"))
        config_path.write_text(config, encoding="utf-8")
        wait_until(lambda: status() == before)

        # With unsaved edits, the comment button stays pressable and says to save first.
        script(f'''const e = {editor}; e.session.insert({{row: 0, column: 0}}, "% draft\\n");
          e.selection.setRange(new (window.ace.require("ace/range").Range)(4, 0, 4, 5));''')
        wait_until(lambda: script('return !document.querySelector("#source-comment-btn").disabled'))
        script('document.querySelector("#source-comment-btn").click()')
        wait_until(lambda: text("#source-status") == "Save before commenting"
                   and not script('return document.querySelector("#compose-dialog").open'))
        script("window.confirm = () => true; document.querySelector('#source-reload-btn').click()")
        wait_until(lambda: text("#source-status") == "Saved")

        # A suggestion the file no longer fits says so on its card, and nothing pops up.
        suggested = post_suggested(base, shared, {
            "anchor": {"kind": "source_range", "file": "paper.tex", "line_start": 4, "line_end": 4},
            "text": "Say it better."}, "Hello world.", "Hello, world.")
        script('document.querySelector(".tab-btn[data-tab=comments]").click()')
        show_view(browser, "open")
        card = f'document.querySelector("[data-comment-id=\\"{suggested["id"]}\\"]")'
        wait_until(lambda: script(f'return {card}?.querySelector(".sugg-apply") !== null'))
        paper.write_text(PAPER.replace("Hello world.", "Hello there."), encoding="utf-8")
        wait_until(lambda: script(f'return {editor}.getValue()').count("Hello there.") == 1)
        script("window.alerted = []; window.alert = (words) => window.alerted.push(words);")
        wait_until(lambda: script(f'return {card}?.querySelector(".sugg-apply") !== null'))
        script(f'{card}.querySelector(".sugg-apply").click()')
        wait_until(lambda: script(f'return {card}?.querySelector(".sugg-unfit")?.textContent ?? ""').startswith(
            "The file has changed since this was suggested, so it no longer applies. "
            "Reject it, or reply to ask the agent for a new one. (")
            and script("return window.alerted.length") == 0)

        # A call no agent hears says so above the list until one listens.
        script('document.querySelector("#call-agent-btn").click()')
        wait_until(lambda: shown("#call-agent-why") and text("#call-agent-why") == (
            "No agent is listening yet, so the call is queued. Claude Code listens when started in the "
            "paper's folder. In Codex, send “do tex listen”."))
        with ThreadPoolExecutor(max_workers=1) as pool:
            waiter = pool.submit(lambda: urllib.request.urlopen(
                f"{base}/wait-review?listener=one&pid={os.getpid()}", timeout=10).read())
            assert waiter.result(timeout=10).startswith(b"[review]")
        wait_until(lambda: not shown("#call-agent-why"))

        # The page's socket drops for a moment: no band, and back, the page reads what it
        # missed, a comment written meanwhile and a build that ended meanwhile.
        script('''window.bandSeen = false; const band = document.querySelector("#server-alert");
          if (band) new MutationObserver(() => { window.bandSeen ||= !band.hidden; }).observe(band, {attributes: true});''')
        on_server = lambda work: asyncio.run_coroutine_threadsafe(work, shared.loop).result(5)
        on_server(shared.server.broadcast({"type": "compiling", "status": True}))
        wait_until(lambda: script('return document.querySelector("#compile-btn").disabled'))

        async def drop(closing: bool) -> None:
            # The page's socket closes, and with *closing* the port first, as when the agent's
            # process ends.
            if closing:
                for site in list(shared.server._runner.sites):
                    await site.stop()
            for page in list(shared.server.websockets):
                await page.close()

        on_server(drop(False))
        post_json(f"{base}/comments", {"anchor": {"kind": "paper"}, "text": "Written while the page was away."})
        wait_until(lambda: "Written while the page was away." in text("#comments-list")
                   and not script('return document.querySelector("#compile-btn").disabled'))
        wait_until(lambda: script('return document.querySelector("#server-alert")?.hidden === true && !window.bandSeen'))

        # The server stops: once a try to reconnect fails, the band says so and the bell says
        # the server cannot be reached. Back, both go.
        bell = lambda: script('return document.querySelector("#call-agent-btn").title')
        on_server(drop(True))
        shared.stop()
        wait_until(lambda: shown("#server-alert") and text("#server-alert") == (
            "The review page's server stopped. It runs inside your agent: start the agent again, "
            "or ask it to use a tex tool, and this page reconnects by itself.")
            and bell() == "The review page's server cannot be reached")
        shared.ensure()
        wait_until(lambda: not shown("#server-alert")
                   and bell() == f"No agent is listening. The call will be queued until one connects ({chrome.MOD_ALT}+Enter)")
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


@needs_browser
def test_a_call_taken_while_the_page_cannot_hear_its_server_is_not_said_to_wait(tmp_path: Path, monkeypatch) -> None:
    """A press no agent hears is queued, which the note above the list says until an agent
    listens. An agent may take the press while the page's socket is not open: before it first
    opens, on a page slow to load, or while it is closed, as when the server starts again or the
    computer sleeps. The page then hears no waiter come or go, and once its socket opens it hears
    that nothing is queued, and the note goes. So it does for an agent the configuration names.
    A call waits for the agent it was made for: nothing queued for another agent, picked since,
    leaves its note."""
    import asyncio
    import threading

    from tex_mcp_web.server import TexMcpWebServer

    # The page's socket opens only while the test lets it.
    letting = threading.Event()
    serve_socket = TexMcpWebServer._handle_ws

    async def held(self, request):
        while not letting.is_set():
            await asyncio.sleep(0.05)
        return await serve_socket(self, request)

    monkeypatch.setattr(TexMcpWebServer, "_handle_ws", held)
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(f"main: paper.tex\nport: {port}\nagents:\n  second:\n", encoding="utf-8")
    (tmp_path / "paper.tex").write_text(PAPER, encoding="utf-8")
    shared = SharedProjectServer(load_config(config_path))
    base = f"http://127.0.0.1:{port}"
    browser = None
    script = lambda code: browser.execute_script(code)
    note = lambda: script('const note = document.querySelector("#call-agent-why"); return note.hidden ? null : note.textContent')
    queued = ("No agent is listening yet, so the call is queued. Claude Code listens when started in the "
              "paper's folder. In Codex, send “do tex listen”.")
    take = lambda lane: urllib.request.urlopen(f"{base}/wait-review?{lane}listener=one&pid={os.getpid()}", timeout=10).read()

    def press() -> None:
        wait_until(lambda: script('const bell = document.querySelector("#call-agent-btn");'
                                  ' return bell.offsetWidth > 0 && !bell.disabled'))
        script('document.querySelector("#call-agent-btn").click()')
        wait_until(lambda: note() == queued)

    try:
        shared.ensure()
        wait_until(lambda: get_json(f"{base}/paper") is not None)
        browser = chrome.launch()
        browser.navigate(base)
        # Pressed before the socket first opens, the bell queues the call, and an agent takes it.
        press()
        assert take("").startswith(b"[review]")
        assert not shared.server.websockets
        letting.set()
        wait_until(lambda: shared.server.websockets and note() is None)

        async def drop() -> None:
            for page in list(shared.server.websockets):
                await page.close()

        def dropped() -> None:
            asyncio.run_coroutine_threadsafe(drop(), shared.loop).result(5)
            wait_until(lambda: not shared.server.websockets)

        # A call for the session, then another agent picked: back after a break, the page hears
        # that nothing is queued for that agent, and the session's call still waits.
        press()
        script('const pick = document.querySelector("#call-agent-select"); pick.value = "second";'
               ' pick.dispatchEvent(new Event("change", {bubbles: true}));')
        dropped()
        wait_until(lambda: shared.server.websockets)
        time.sleep(1)
        assert note() == queued

        # The socket closes, and an agent the configuration names takes the call made for it.
        press()
        letting.clear()
        dropped()
        assert take("agent=second&").startswith(b"[review]")
        assert not shared.server.websockets
        letting.set()
        wait_until(lambda: shared.server.websockets and note() is None)
    finally:
        letting.set()
        if browser is not None:
            browser.quit()
        shared.stop()


@needs_browser
def test_a_state_made_before_a_press_and_heard_after_its_answer_leaves_its_note(tmp_path: Path) -> None:
    """What the page hears from its socket and the answer to a press come by different ways, so
    the state a page is sent as its socket opens, made before a press, can be heard after the
    press's answer. It says that nothing is queued, which was so before the press, and the note
    that the call is queued stays."""
    import asyncio

    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(f"main: paper.tex\nport: {port}\n", encoding="utf-8")
    (tmp_path / "paper.tex").write_text(PAPER, encoding="utf-8")
    shared = SharedProjectServer(load_config(config_path))
    base = f"http://127.0.0.1:{port}"
    browser = None
    script = lambda code: browser.execute_script(code)
    note = lambda: script('const note = document.querySelector("#call-agent-why"); return note.hidden ? null : note.textContent')
    queued = ("No agent is listening yet, so the call is queued. Claude Code listens when started in the "
              "paper's folder. In Codex, send “do tex listen”.")
    try:
        shared.ensure()
        wait_until(lambda: get_json(f"{base}/paper") is not None)
        browser = chrome.launch()
        browser.navigate(base)
        wait_until(lambda: shared.server.websockets)

        async def state() -> dict:
            return shared.server.page_state()

        before = asyncio.run_coroutine_threadsafe(state(), shared.loop).result(5)
        wait_until(lambda: script('const bell = document.querySelector("#call-agent-btn");'
                                  ' return bell.offsetWidth > 0 && !bell.disabled'))
        script('document.querySelector("#call-agent-btn").click()')
        wait_until(lambda: note() == queued)

        async def late() -> None:
            for page in list(shared.server.websockets):
                await page.send_json(before)

        asyncio.run_coroutine_threadsafe(late(), shared.loop).result(5)
        time.sleep(1)
        assert note() == queued
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


def write_page_pdf(path: Path, width: float, height: float, line: str, pages: int = 1) -> None:
    """A PDF of one page, or of *pages* alike, with words to comment on, always at one place, and *line* under
    them, which tells one build's PDF from another's."""
    import pymupdf

    with pymupdf.open() as pdf:
        for _ in range(pages):
            page = pdf.new_page(width=width, height=height)
            page.insert_text((40, 60), "A sentence to comment on.")
            page.insert_text((40, 120), line)
        pdf.save(path)


def builds_by_hand(monkeypatch, width: float = 450, height: float = 300, pages: int = 1) -> list:
    """Put builds in the server's hands that end when the test opens their gates, which the
    list given back holds in the order the builds start. A TeX engine cuts its PDF short as
    soon as it starts writing it, and so does each of these, which then writes a landscape
    page, unless it is given another size or number."""
    import asyncio
    import threading

    from tex_mcp_web import server as server_module
    from tex_mcp_web.compiler import CompileResult

    gates: list[threading.Event] = []

    async def build(main_file, compiler, work_dir):
        gate = threading.Event()
        gates.append(gate)
        pdf = work_dir / "paper.pdf"
        pdf.write_bytes(b"%PDF-1.5\n")
        while not gate.is_set():
            await asyncio.sleep(0.05)
        write_page_pdf(pdf, width, height, f"Build {len(gates)}.", pages)
        return CompileResult(success=True, output_file=pdf, duration_seconds=1.0)

    monkeypatch.setattr(server_module, "compile_tex", build)
    return gates


@needs_browser
def test_a_pdf_from_an_earlier_build_shows_while_the_first_build_runs(tmp_path: Path, monkeypatch) -> None:
    """The PDF an earlier build left shows as soon as the page opens, though the compiler
    rewrites that file as it starts, and the top bar says a build is running. When the build
    ends, the Preview shows its PDF. A comment on words selected in a PDF that a build has
    made out of date is not placed: the page says to select them again, and what was written
    waits in the next comment box."""
    import hashlib

    import pymupdf

    (tmp_path / "paper.tex").write_text(PAPER, encoding="utf-8")
    write_page_pdf(tmp_path / "paper.pdf", 300, 450, "An earlier build.")
    earlier = (tmp_path / "paper.pdf").read_bytes()
    gates = builds_by_hand(monkeypatch)
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(f"main: paper.tex\nport: {port}\n", encoding="utf-8")
    shared = SharedProjectServer(load_config(config_path))
    browser = None
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{port}"
        # The build has started and the file on disk is no PDF now: the server serves the
        # earlier one, under its digest, and says that a build runs.
        wait_until(lambda: gates)
        paper = get_json(f"{base}/paper")
        assert paper["compiling"] is True and paper["pdf_digest"] == hashlib.sha256(earlier).hexdigest()
        with urllib.request.urlopen(f"{base}/pdf", timeout=3) as response:
            assert response.read() == earlier

        browser = chrome.launch()
        browser.set_window_rect(x=0, y=0, width=1200, height=800)
        browser.navigate(base)
        needs_page_image(browser)
        script = browser.execute_script
        shape = lambda: script(f"""{PREVIEW_PAGE} return rect && rect.width > 50
          ? (rect.width < rect.height ? "portrait" : "landscape") : null;""")
        status = lambda: script('return document.querySelector("#compile-status").textContent')
        wait_until(lambda: shape() == "portrait")
        assert status() == "compiling… · showing the previous build"
        script("window.alerted = []; window.alert = (words) => window.alerted.push(words);")
        with pymupdf.open(stream=earlier) as pdf:
            words = pdf[0].search_for("sentence to comment")[0]
        bubble = lambda: script(f"return Boolean({BUBBLE_COMMENT});")
        dialog_open = lambda: script('return document.querySelector("#compose-dialog").open')
        written = lambda: script('return document.querySelector("#compose-text").value')

        def comment_on_words(page_width):
            select_in_preview(browser, words, page_width)
            wait_until(bubble)
            script(f"{BUBBLE_COMMENT}.click();")
            wait_until(dialog_open)

        # Posted while the build runs, the comment is refused, and the page says what to do.
        comment_on_words(300)
        script('''document.querySelector("#compose-text").value = "Say it more plainly.";
                  document.querySelector("#compose-form").requestSubmit();''')
        wait_until(lambda: script("return window.alerted.length") == 1)
        assert script("return window.alerted[0]") == (
            "The PDF is being rebuilt, so this comment can't be placed on it yet. When the new PDF "
            "appears, select the text again. What you wrote will still be in the comment box.")
        wait_until(lambda: not dialog_open() and not bubble(), timeout=5)
        assert get_json(f"{base}/comments")["comments"] == []
        # The next comment box holds what was written. Posted from a box left open while the
        # build ended, it is refused again, since the PDF changed under it.
        comment_on_words(300)
        assert written() == "Say it more plainly."
        gates[0].set()
        wait_for_build(shared)
        wait_until(lambda: shape() == "landscape" and status().startswith("✓ ok"))
        script('document.querySelector("#compose-form").requestSubmit();')
        wait_until(lambda: script("return window.alerted.length") == 2)
        assert script("return window.alerted[1]") == (
            "The PDF was rebuilt after you made this selection, so the comment wasn't posted. "
            "Please select the text again. What you wrote will still be in the comment box.")
        # Selected again in the new PDF, the words take the comment.
        comment_on_words(450)
        assert written() == "Say it more plainly."
        script('document.querySelector("#compose-form").requestSubmit();')
        (comment,) = wait_until(lambda: get_json(f"{base}/comments")["comments"])
        assert comment["thread"][0]["text"] == "Say it more plainly."
        assert comment["anchor"]["pdf_digest"] == shared.server.pdf_digest != hashlib.sha256(earlier).hexdigest()
        assert script("return window.alerted.length") == 2
    finally:
        for gate in gates:
            gate.set()
        if browser is not None:
            browser.quit()
        shared.stop()


@needs_browser
def test_the_preview_stays_at_its_place_over_builds(tmp_path: Path, monkeypatch) -> None:
    """A build opens its PDF anew, at the very place that was in view: at the top, where the
    gap over the page shows, and in the middle of a page."""
    (tmp_path / "paper.tex").write_text(PAPER, encoding="utf-8")
    write_page_pdf(tmp_path / "paper.pdf", 300, 450, "An earlier build.", pages=4)
    gates = builds_by_hand(monkeypatch, 300, 450, pages=4)
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(f"main: paper.tex\nport: {port}\n", encoding="utf-8")
    shared = SharedProjectServer(load_config(config_path))
    browser = None
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{port}"
        wait_until(lambda: gates)
        browser = chrome.launch()
        browser.set_window_rect(x=0, y=0, width=1200, height=800)
        browser.navigate(base)
        needs_page_image(browser)
        script = browser.execute_script
        top = lambda: script(f"{PREVIEW_PAGE} return rect && rect.width > 50 ? rect.top : null;")

        def build_and_look():
            """The page's place once the next build's PDF is drawn in a viewer of its own."""
            script('window.before = document.querySelector("embedpdf-container");')
            gates[-1].set()
            wait_until(lambda: script('return document.querySelector("embedpdf-container") !== window.before'))
            wait_until(lambda: top() is not None)
            time.sleep(0.5)
            return top()

        wait_until(lambda: top() is not None)
        first = top()
        assert abs(build_and_look() - first) < 1.5

        script("""const root = document.querySelector("embedpdf-container").shadowRoot;
          [...root.querySelectorAll("*")].find((each) => each.scrollHeight > each.clientHeight + 300
            && /auto|scroll/.test(getComputedStyle(each).overflowY)).scrollTop = 222;""")
        wait_until(lambda: abs(top() - (first - 222)) < 1.5)
        time.sleep(0.5)
        script('document.querySelector("#compile-btn").click();')
        wait_until(lambda: len(gates) == 2)
        assert abs(build_and_look() - (first - 222)) < 1.5
    finally:
        for gate in gates:
            gate.set()
        if browser is not None:
            browser.quit()
        shared.stop()


@needs_browser
def test_the_new_pdf_is_fetched_once_and_the_one_before_stays_until_it_is_here(tmp_path: Path, monkeypatch) -> None:
    """The page asks for the viewer's files and the PDF as it opens, each once and none it does not
    use. A build's PDF is fetched once too, and the Preview shows the one before until then."""
    import threading

    from tex_mcp_web.server import TexMcpWebServer

    (tmp_path / "paper.tex").write_text(PAPER, encoding="utf-8")
    write_page_pdf(tmp_path / "paper.pdf", 300, 450, "An earlier build.")
    gates = builds_by_hand(monkeypatch)
    here, asked = threading.Event(), []
    here.set()
    handle_pdf = TexMcpWebServer._handle_pdf

    async def held(self, request):
        import asyncio

        asked.append(request.query.get("v"))
        while not here.is_set():
            await asyncio.sleep(0.05)
        return await handle_pdf(self, request)

    monkeypatch.setattr(TexMcpWebServer, "_handle_pdf", held)
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(f"main: paper.tex\nport: {port}\n", encoding="utf-8")
    shared = SharedProjectServer(load_config(config_path))
    browser = None
    try:
        shared.ensure()
        wait_until(lambda: gates)
        browser = chrome.launch()
        browser.set_window_rect(x=0, y=0, width=1200, height=800)
        browser.navigate(f"http://127.0.0.1:{port}")
        needs_page_image(browser)
        script = browser.execute_script
        shape = lambda: script(f"""{PREVIEW_PAGE} return rect && rect.width > 50
          ? (rect.width < rect.height ? "portrait" : "landscape") : null;""")
        wait_until(lambda: shape() == "portrait")
        named, loaded = script('''return [
          [...document.querySelectorAll("link[rel=preload], link[rel=modulepreload]")].map((link) => link.href),
          performance.getEntriesByType("resource").map((entry) => entry.name)];''')
        classic = script('return [...document.querySelectorAll("script[src]:not([type=module])")].map((one) => one.src);')
        used = [url for url in loaded if re.search(r"\.js$|\.wasm$|/pdf\?", url) and url not in classic]
        assert len(used) == len(set(used)) and len(named) == len(set(named))
        # Safari is not told of the PDF and the viewer's engine ahead, which it would fetch twice.
        assert set(used) - set(named) == ({url for url in used if not url.endswith(".js")} if chrome.KIND == "safari" else set())
        assert set(named) <= set(used)
        assert len(asked) == 1

        # The socket is open once the build is heard of, and the build ends with its PDF on the way.
        wait_until(lambda: shared.server.websockets)
        here.clear()
        gates[0].set()
        wait_for_build(shared)
        status = lambda: script('return document.querySelector("#compile-status").textContent')
        wait_until(lambda: status().startswith("✓ ok"))
        assert shape() == "portrait" and asked[1:] == [shared.server.pdf_digest]
        here.set()
        wait_until(lambda: shape() == "landscape")
        assert asked[1:] == [shared.server.pdf_digest]
        browser.assert_quiet_console()
    finally:
        here.set()
        for gate in gates:
            gate.set()
        if browser is not None:
            browser.quit()
        shared.stop()


@chrome.not_in_safari("holding the page's requests needs a script that runs before the page's own")
@needs_browser
def test_a_build_that_ends_while_the_page_loads_shows_its_pdf(tmp_path: Path, monkeypatch) -> None:
    """A build that ends after the page read the paper and before its socket opened, which
    the page takes a moment to open while it loads the earlier PDF, shows its PDF all the
    same."""
    (tmp_path / "paper.tex").write_text(PAPER, encoding="utf-8")
    write_page_pdf(tmp_path / "paper.pdf", 300, 450, "An earlier build.")
    gates = builds_by_hand(monkeypatch)
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(f"main: paper.tex\nport: {port}\n", encoding="utf-8")
    shared = SharedProjectServer(load_config(config_path))
    browser = None
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{port}"
        wait_until(lambda: gates)
        browser = chrome.launch()
        browser.set_window_rect(x=0, y=0, width=1200, height=800)
        # The page's socket opens only when the test says so: the page has read the paper and
        # shows the earlier PDF by then.
        browser.driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {"source": '''
          const Socket = window.WebSocket;
          const held = new Promise((resolve) => { window.goOn = resolve; });
          window.WebSocket = function (url) {
            const socket = { send: (data) => socket.real.send(data), close: () => socket.real?.close(),
                             get readyState() { return socket.real?.readyState ?? 0; } };
            held.then(() => {
              socket.real = new Socket(url);
              for (const name of ["onopen", "onmessage", "onclose", "onerror"]) {
                socket.real[name] = (event) => socket[name]?.(event);
              }
            });
            return socket;
          };'''})
        browser.navigate(base)
        script = browser.execute_script
        status = lambda: script('return document.querySelector("#compile-status").textContent')
        shape = lambda: script(f"""{PREVIEW_PAGE} return rect && rect.width > 50
          ? (rect.width < rect.height ? "portrait" : "landscape") : null;""")
        wait_until(lambda: shape() == "portrait" and status() == "compiling… · showing the previous build")
        gates[0].set()
        wait_for_build(shared)
        script("window.goOn();")
        wait_until(lambda: shape() == "landscape" and status().startswith("✓ ok"))
    finally:
        for gate in gates:
            gate.set()
        if browser is not None:
            browser.quit()
        shared.stop()


@needs_browser
def test_compile_pressed_while_a_build_runs_says_what_comes_of_it(tmp_path: Path, monkeypatch) -> None:
    """Ctrl+Enter while a build runs says in the top bar, with no alert, what comes of it:
    the running build has the sources as they are, or, after an edit it saves, a build
    follows. A source saved while a build runs, with no build after it, is named as the
    build ends."""
    paper = tmp_path / "paper.tex"
    paper.write_text(PAPER, encoding="utf-8")
    gates = builds_by_hand(monkeypatch)
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(f"main: paper.tex\nport: {port}\n", encoding="utf-8")
    shared = SharedProjectServer(load_config(config_path))
    browser = None
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{port}"
        wait_until(lambda: gates)
        gates[0].set()
        wait_for_build(shared)
        browser = chrome.launch()
        browser.navigate(base)
        script = browser.execute_script
        status = lambda: script('return document.querySelector("#compile-status").textContent')
        busy = lambda: script('return document.querySelector("#compile-btn").disabled')
        editor = '(window.wrappedJSObject || window).ace.edit("source-editor")'
        script('document.querySelector("[data-view=split]").click()')
        wait_until(lambda: script(f'return {editor}.getValue().includes("Introduction")') and status().startswith("✓ ok"))
        script("window.alerted = []; window.alert = (words) => window.alerted.push(words);")

        def press_compile() -> None:
            script(f"{editor}.focus()")
            browser.actions("key", "keyboard").key_down("").key_down("") \
                .key_up("").key_up("").perform()

        script('document.querySelector("#compile-btn").click()')
        wait_until(lambda: len(gates) == 2 and status().startswith("compiling…"))
        press_compile()
        wait_until(lambda: status().endswith(" · this build already includes the latest changes"))
        script(f'{editor}.session.insert({{row: 0, column: 0}}, "% edited\\n")')
        press_compile()
        wait_until(lambda: status().endswith(" · another build will follow to include the latest changes"))
        assert paper.read_text(encoding="utf-8").startswith("% edited\n") and len(gates) == 2
        gates[1].set()
        wait_until(lambda: len(gates) == 3 and status().startswith("compiling…") and "follow" not in status())
        assert busy()
        gates[2].set()
        wait_until(lambda: status().startswith("✓ ok") and not busy())
        assert "source changed" not in status()

        # Saved while the build runs, which the editor shows: the build ends naming it.
        script('document.querySelector("#compile-btn").click()')
        wait_until(lambda: len(gates) == 4 and busy())
        paper.write_text(PAPER + "% saved meanwhile\n", encoding="utf-8")
        wait_until(lambda: script(f"return {editor}.getValue()").rstrip().endswith("% saved meanwhile"))
        gates[3].set()
        wait_until(lambda: status().startswith("✓ ok") and status().endswith(" · source changed, Compile to update"))
        assert len(gates) == 4 and script("return window.alerted") == []
    finally:
        for gate in gates:
            gate.set()
        if browser is not None:
            browser.quit()
        shared.stop()


@needs_browser
def test_highlight_badges_leave_pdf_text_selectable(tmp_path: Path) -> None:
    import pymupdf

    sentence = "The quick brown fox jumps over the lazy dog."
    (tmp_path / "paper.tex").write_text(
        "\\documentclass{article}\n\\begin{document}\n"
        f"{sentence}\n"
        "\\end{document}\n",
        encoding="utf-8",
    )
    with pymupdf.open() as pdf:
        page = pdf.new_page()
        page.insert_text((72, 72), sentence)
        selections = [
            (quote, list(page.search_for(quote)[0]))
            for quote in ("quick brown fox", "lazy dog")
        ]
        pdf.save(tmp_path / "paper.pdf")
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(
        f"main: paper.tex\nport: {port}\n", encoding="utf-8"
    )
    shared = SharedProjectServer(load_config(config_path))
    browser = None
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{port}"
        wait_until(lambda: get_json(f"{base}/paper") is not None)
        wait_for_build(shared)
        digest = shared.server.pdf_digest
        ids = []
        for quote, bbox in selections:
            comment = post_json(f"{base}/comments", {
                "anchor": {
                    "kind": "text_selection",
                    "quote": quote,
                    "selection": {"page": 1, "bbox": bbox, "rects": [bbox]},
                    "pdf_digest": digest,
                },
                "text": quote,
            })
            ids.append(comment["id"])
        store_path = tmp_path / ".tex-mcp-web" / "comments.json"
        stored = json.loads(store_path.read_text(encoding="utf-8"))
        stored["comments"][1]["stale"] = True
        store_path.write_text(json.dumps(stored), encoding="utf-8")

        browser = chrome.launch()
        browser.set_window_rect(x=0, y=0, width=1200, height=800)
        browser.navigate(base)
        wait_until(lambda: browser.execute_script('''
          const root = document.querySelector("embedpdf-container")?.shadowRoot;
          return root?.querySelectorAll(".tex-comment-badge").length === 2;
        '''))
        marks = browser.execute_script('''
          const root = document.querySelector("embedpdf-container").shadowRoot;
          return {
            badges: Array.from(root.querySelectorAll(".tex-comment-badge"))
              .map((badge) => ({text: badge.textContent, stale: badge.classList.contains("stale")})),
            pointers: Array.from(root.querySelectorAll(".tex-comment-segment"))
              .map((segment) => getComputedStyle(segment).pointerEvents),
            badgeWidth: root.querySelector(".tex-comment-badge").getBoundingClientRect().width,
            segmentWidth: root.querySelector(".tex-comment-segment").getBoundingClientRect().width,
          };
        ''')
        assert marks["badges"] == [
            {"text": "1", "stale": False}, {"text": "2", "stale": True},
        ]
        assert marks["pointers"] == ["none", "none"]
        # Ctrl with the wheel zooms about the point under the pointer, a quarter a notch: a
        # highlight under it stays under it, across too once the page is wider than the
        # pane, which centres a narrower page. The viewer's own gesture eased from the pane's
        # middle to the pointer over a third of the pane's width, so the words slid aside.
        def wheel_on_segment(delta_y):
            return browser.execute_script('''
              const root = document.querySelector("embedpdf-container").shadowRoot;
              const box = root.querySelector(".tex-comment-segment").getBoundingClientRect();
              const x = box.left + box.width / 2, y = box.top + box.height / 2;
              root.elementFromPoint(x, y).dispatchEvent(new WheelEvent("wheel", {
                deltaY: arguments[0], deltaMode: WheelEvent.DOM_DELTA_LINE, ctrlKey: true,
                clientX: x, clientY: y, bubbles: true, cancelable: true, composed: true}));
              return [x, y, box.width];
            ''', script_args=[delta_y])

        def settled(x, y, width, exact):
            # While the gesture runs the pages are a scaled picture; it ends with the zoom.
            box = browser.execute_script('''
              const root = document.querySelector("embedpdf-container").shadowRoot;
              if (Array.from(root.querySelectorAll("div")).some((node) => /scale/.test(node.style.transform))) {
                return [NaN, NaN, NaN];
              }
              const box = root.querySelector(".tex-comment-segment").getBoundingClientRect();
              return [box.left + box.width / 2, box.top + box.height / 2, box.width];
            ''')
            # The viewer keeps a zoom to two decimals, so the size lands within a step of it.
            return box if abs(box[2] - width) < width * 0.02 and abs(box[1] - y) <= 2 \
                and (not exact or abs(box[0] - x) <= 2) else None

        # Exact across only once the column under the pointer is wide enough to fill the pane
        # wherever the pointer holds it: below that the column is kept whole, or filling the
        # pane (further on).
        for delta_y, exact in ((-3, False),) * 6 + ((-3, True), (3, True)):
            x, y, width = wheel_on_segment(delta_y)
            wait_until(lambda: settled(x, y, width * (1.25 if delta_y < 0 else 1 / 1.25), exact))
        # Outside the Preview the same pinch does nothing, where the browser would magnify the
        # whole page. A wheel without Ctrl still scrolls there.
        assert browser.execute_script('''
          const turn = (ctrlKey) => document.querySelector(".sidebar-tabs").dispatchEvent(
            new WheelEvent("wheel", {deltaY: -3, ctrlKey, bubbles: true, cancelable: true}));
          return [turn(true), turn(false)];''') == [False, True]
        # A paper is read a column at a time: from a page a little narrower than the pane to
        # one a little wider, a pinch on a column leaves that column, the half of the page it
        # was on, whole in the pane rather than pushing its outer edge off.
        widths = '''
          const root = document.querySelector("embedpdf-container").shadowRoot;
          const viewport = Array.from(root.querySelectorAll("div")).find((node) =>
            /(auto|scroll)/.test(getComputedStyle(node).overflowY) && node.scrollHeight > node.clientHeight);
          const pages = viewport.firstElementChild;
          return /scale/.test(pages.style.transform) ? null
            : [viewport.clientWidth, pages.getBoundingClientRect().width];
        '''

        # The pane, the pages, the first page and the middle of the first highlight, as the
        # viewer draws them now; null while a gesture runs.
        geometry = '''
          const root = document.querySelector("embedpdf-container").shadowRoot;
          const viewport = Array.from(root.querySelectorAll("div")).find((node) =>
            /(auto|scroll)/.test(getComputedStyle(node).overflowY) && node.scrollHeight > node.clientHeight);
          const pages = viewport.firstElementChild;
          if (/scale/.test(pages.style.transform)) return null;
          const view = viewport.getBoundingClientRect(), page = pages.firstElementChild.getBoundingClientRect();
          const box = root.querySelector(".tex-comment-segment").getBoundingClientRect();
          return {pane: viewport.clientWidth, pages: pages.getBoundingClientRect().width,
                  view: [view.left, view.top, view.right, view.bottom],
                  page: [page.left, page.top, page.right, page.bottom],
                  x: box.left + box.width / 2, y: box.top + box.height / 2};
        '''

        def on_its_page(now):
            # The highlight lies on its page in the pane: after a zoom the viewer may draw
            # the highlights a moment after the page.
            inside = lambda box: box[0] < now["x"] < box[2] and box[1] < now["y"] < box[3]
            return inside(now["page"]) and inside(now["view"])

        def pinch_to(share):
            now = wait_until(lambda: (now := browser.execute_script(geometry)) and on_its_page(now) and now,
                             seen=lambda: browser.execute_script(geometry))
            pane, x, y = now["pane"], now["x"], now["y"]
            delta = -100 * math.log(share * pane / now["pages"])
            # A trackpad's steps are small; one past 40px reads as a mouse notch.
            steps = max(1, math.ceil(abs(delta) / 30))
            lost = browser.execute_script('''
              const root = document.querySelector("embedpdf-container").shadowRoot;
              const [x, y, delta, steps] = arguments;
              for (let step = 0; step < steps; step++) {
                const target = root.elementFromPoint(x, y);
                if (target === null) return {step, x, y, width: innerWidth, height: innerHeight};
                target.dispatchEvent(new WheelEvent("wheel", {
                  deltaY: delta / steps, deltaMode: WheelEvent.DOM_DELTA_PIXEL, ctrlKey: true,
                  clientX: x, clientY: y, bubbles: true, cancelable: true, composed: true}));
              }
              return null;
            ''', script_args=[x, y, delta, steps])
            assert lost is None, (lost, now)
            wait_until(lambda: (now := browser.execute_script(widths))
                       and abs(now[1] - share * pane) < 0.02 * pane,
                       seen=lambda: (share * pane, browser.execute_script(geometry)))
            return x, y

        pinch_to(0.95)
        x, _ = pinch_to(1.12)
        assert wait_until(lambda: browser.execute_script('''
          const root = document.querySelector("embedpdf-container").shadowRoot;
          const viewport = Array.from(root.querySelectorAll("div")).find((node) =>
            /(auto|scroll)/.test(getComputedStyle(node).overflowY) && node.scrollHeight > node.clientHeight);
          const page = viewport.firstElementChild.firstElementChild.getBoundingClientRect();
          const view = viewport.getBoundingClientRect();
          const middle = page.left + page.width / 2;
          const [left, right] = arguments[0] < middle ? [page.left, middle] : [middle, page.right];
          return left >= view.left - 1 && right <= view.left + viewport.clientWidth + 1;
        ''', script_args=[x]))
        # On the gap between the columns, the middle of the page, no column is chosen: the
        # page zooms about the pointer, and its middle stays under it. The pinch comes once the
        # page has stayed put, as the badges are clicked below.
        def page_at_rest():
            before = browser.execute_script(geometry)
            time.sleep(0.3)
            return before is not None and browser.execute_script(geometry) == before

        wait_until(page_at_rest, seen=lambda: browser.execute_script(geometry))
        middle = browser.execute_script('''
          const root = document.querySelector("embedpdf-container").shadowRoot;
          const viewport = Array.from(root.querySelectorAll("div")).find((node) =>
            /(auto|scroll)/.test(getComputedStyle(node).overflowY) && node.scrollHeight > node.clientHeight);
          const page = viewport.firstElementChild.firstElementChild.getBoundingClientRect();
          const x = page.left + page.width / 2, y = viewport.getBoundingClientRect().top + 200;
          root.elementFromPoint(x, y).dispatchEvent(new WheelEvent("wheel", {
            deltaY: -10, deltaMode: WheelEvent.DOM_DELTA_PIXEL, ctrlKey: true,
            clientX: x, clientY: y, bubbles: true, cancelable: true, composed: true}));
          return [x, page.width];
        ''')
        assert wait_until(lambda: (page := browser.execute_script('''
          const root = document.querySelector("embedpdf-container").shadowRoot;
          const viewport = Array.from(root.querySelectorAll("div")).find((node) =>
            /(auto|scroll)/.test(getComputedStyle(node).overflowY) && node.scrollHeight > node.clientHeight);
          const pages = viewport.firstElementChild;
          if (/scale/.test(pages.style.transform)) return null;
          const box = pages.firstElementChild.getBoundingClientRect();
          return [box.left + box.width / 2, box.width];
        ''')) and page[1] > middle[1] * 1.05 and abs(page[0] - middle[0]) <= 2,
            seen=lambda: (middle, browser.execute_script(geometry)))
        # The badge keeps its size, once it is placed again: as the gesture ends it is drawn for a
        # moment by the size the gesture gave it.
        sizes = '''
          const root = document.querySelector("embedpdf-container").shadowRoot;
          return [".tex-comment-badge", ".tex-comment-segment"].map((one) =>
            root.querySelector(one)?.getBoundingClientRect().width ?? 0);
        '''
        wait_until(lambda: (now := browser.execute_script(sizes))[1] > marks["segmentWidth"] * 1.1
                   and abs(now[0] - marks["badgeWidth"]) < 0.5,
                   seen=lambda: (marks, browser.execute_script(sizes)))

        geometry = browser.execute_script('''
          const root = document.querySelector("embedpdf-container").shadowRoot;
          return Array.from(root.querySelectorAll(".tex-comment-segment")).map((segment) => {
            const rect = segment.getBoundingClientRect();
            return {left: rect.left, right: rect.right, y: rect.top + rect.height / 2};
          });
        ''')
        first, second = geometry
        browser.actions("pointer", "mouse", {"pointerType": "mouse"}) \
            .pointer_move(int(first["left"] + 5), int(first["y"])).pointer_down() \
            .pointer_move(int(first["right"] + 70), int(first["y"])).pointer_up().perform()
        wait_until(lambda: browser.execute_script('''
          const root = document.querySelector("embedpdf-container").shadowRoot;
          return Array.from(root.querySelectorAll("button")).some((button) =>
            /comment/i.test(button.textContent) && button.getBoundingClientRect().width > 0);
        '''))
        # Ctrl+C over words picked in the Preview is still the Preview's to copy.
        assert browser.execute_script('''
          return !document.querySelector("embedpdf-container").dispatchEvent(new KeyboardEvent(
            "keydown", { key: "c", ctrlKey: true, bubbles: true, cancelable: true, composed: true }));
        ''') is True
        browser.actions("pointer", "mouse", {"pointerType": "mouse"}) \
            .pointer_move(int(first["right"] + 250), int(first["y"] + 260)) \
            .pointer_down().pointer_up() \
            .perform()
        wait_until(lambda: browser.execute_script('''
          const root = document.querySelector("embedpdf-container").shadowRoot;
          return !Array.from(root.querySelectorAll("button")).some((button) =>
            /comment/i.test(button.textContent) && button.getBoundingClientRect().width > 0);
        '''))
        browser.actions("pointer", "mouse", {"pointerType": "mouse"}) \
            .pointer_move(int(second["left"] - 40), int(second["y"])).pointer_down() \
            .pointer_move(int(second["left"] - 20), int(second["y"])) \
            .pointer_move(int(second["left"] + 5), int(second["y"])).pointer_up().perform()
        wait_until(lambda: browser.execute_script('''
          const root = document.querySelector("embedpdf-container").shadowRoot;
          return Array.from(root.querySelectorAll("button")).some((button) =>
            /comment/i.test(button.textContent) && button.getBoundingClientRect().width > 0);
        '''))

        def badge_center(index):
            return browser.execute_script(f'''
              const root = document.querySelector("embedpdf-container").shadowRoot;
              const badge = root.querySelectorAll(".tex-comment-badge")[{index}];
              const rect = badge.getBoundingClientRect();
              const x = rect.left + rect.width / 2;
              const y = rect.top + rect.height / 2;
              const hit = root.elementFromPoint(x, y);
              return hit === badge ? {{x, y}} : false;
            ''')

        def click_badge(index):
            # Collapsing the sidebar widens the viewer, which re-fits the page a moment
            # later and moves the badges with it: a click aimed before that lands beside
            # the badge. The badge is clicked once it has stayed put.
            def settled():
                before = badge_center(index)
                if not before:
                    return False
                time.sleep(0.3)
                after = badge_center(index)
                return after if after == before else False
            target = wait_until(settled)
            browser.actions("pointer", "mouse", {"pointerType": "mouse"}) \
                .pointer_move(int(target["x"]), int(target["y"])) \
                .pointer_down().pointer_up().perform()

        browser.execute_script('''
          document.querySelector(".layout").classList.add("sidebar-collapsed");
        ''')
        click_badge(1)
        wait_until(lambda: browser.execute_script(f'''
          return !document.querySelector(".layout").classList.contains("sidebar-collapsed")
            && document.querySelector('[data-comment-id="{ids[1]}"]').classList.contains("is-focused");
        '''))
        # A second click on the badge of the comment the panel shows hides the panel, as its
        # title says.
        assert browser.execute_script('''
          return document.querySelector("embedpdf-container").shadowRoot.querySelectorAll(".tex-comment-badge")[1].title;
        ''').endswith("\n\nClick to show this comment in the panel. Click again to hide the panel.")
        click_badge(1)
        wait_until(lambda: browser.execute_script('''
          return document.querySelector(".layout").classList.contains("sidebar-collapsed");
        '''))
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


@needs_browser
def test_the_area_button_draws_a_box_to_comment_on(tmp_path: Path) -> None:
    """With the viewer's Area tool on, a drag draws a box even where it starts on text, the
    box becomes an area comment in PDF points, and the next drag selects text again."""
    import pymupdf

    sentence = "The quick brown fox jumps over the lazy dog."
    (tmp_path / "paper.tex").write_text(
        f"\\documentclass{{article}}\n\\begin{{document}}\n{sentence}\n\\end{{document}}\n",
        encoding="utf-8",
    )
    with pymupdf.open() as pdf:
        pdf.new_page().insert_text((72, 72), sentence)
        pdf.save(tmp_path / "paper.pdf")
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(f"main: paper.tex\nport: {port}\n", encoding="utf-8")
    shared = SharedProjectServer(load_config(config_path))
    browser = None
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{port}"
        wait_for_build(shared)
        with pymupdf.open(shared.server.last_result.output_file) as pdf:
            words = pdf[0].search_for("quick brown fox")[0]
            page_width = pdf[0].rect.width
        browser = chrome.launch()
        browser.set_window_rect(x=0, y=0, width=1200, height=800)
        browser.navigate(base)
        needs_page_image(browser)
        page = wait_until(lambda: browser.execute_script(f'''
          const image = document.querySelector("embedpdf-container")?.shadowRoot?.querySelector("canvas");
          const rect = image?.getBoundingClientRect();
          return rect && rect.width > 100 ? [rect.left, rect.top, rect.width / {page_width}] : false;
        '''))

        def at(x, y):
            return int(page[0] + x * page[2]), int(page[1] + y * page[2])

        def drag(start, end):
            browser.actions("pointer", "mouse", {"pointerType": "mouse"}) \
                .pointer_move(*start).pointer_down() \
                .pointer_move(end[0], end[1], duration=300).pointer_up().perform()

        # The tool sits with pan and pointer in the viewer's toolbar and shows pressed as they do.
        area_tool = ('document.querySelector("embedpdf-container").shadowRoot'
                     '.querySelector(\'[data-epdf-i="main-toolbar"] button[aria-label="Draw a box to comment on"]\')')
        pressed = f'return {area_tool}.classList.contains("bg-interactive-selected");'
        wait_until(lambda: browser.execute_script(f"return {area_tool} !== null"))
        browser.execute_script(f"{area_tool}.click();")
        wait_until(lambda: browser.execute_script(pressed))
        box = (words.x0 - 20, words.y0 - 20, words.x1 + 120, words.y1 + 150)
        drag(at(words.x0 + 2, (words.y0 + words.y1) / 2), at(box[2], box[3]))
        wait_until(lambda: browser.execute_script('return document.querySelector("#compose-dialog").open'))
        assert browser.execute_script(
            'return document.querySelector("#compose-anchor").textContent') == "PDF area on p1"
        assert not browser.execute_script(pressed)
        browser.execute_script('''
          document.querySelector("#compose-text").value = "this box";
          document.querySelector("#compose-form").requestSubmit();
        ''')
        comments = wait_until(lambda: get_json(f"{base}/comments")["comments"] or False)
        anchor = comments[0]["anchor"]
        assert anchor["kind"] == "area" and anchor["page"] == 1 and anchor["region"]
        drawn = (words.x0 + 2, (words.y0 + words.y1) / 2, box[2], box[3])
        assert all(abs(got - want) < 2 / page[2] for got, want in zip(anchor["bbox"], drawn)), anchor

        # With the button up again, a drag across the words selects them.
        y = (words.y0 + words.y1) / 2
        drag(at(words.x0 + 2, y), at(words.x1 - 2, y))
        wait_until(lambda: browser.execute_script('''
          const root = document.querySelector("embedpdf-container").shadowRoot;
          return Array.from(root.querySelectorAll("button")).some((button) =>
            /comment/i.test(button.textContent) && button.getBoundingClientRect().width > 0);
        '''))
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


@needs_browser
@pytest.mark.skipif(shutil.which("synctex") is None or shutil.which("latexmk") is None,
                    reason="latexmk and synctex are required")
def test_source_beside_comment_opens_the_selected_words_in_the_editor(tmp_path: Path) -> None:
    """Source on a PDF selection opens the editor beside the Preview at the lines SyncTeX
    names and selects the words there, though the PDF joined the lines into one paragraph.
    → Preview goes the other way. Either turns the view to Split."""
    import pymupdf

    (tmp_path / "paper.tex").write_text(
        "\\documentclass{article}\n\\begin{document}\n"
        "A first line of the paragraph.\n"
        "The quick~brown fox jumps over the lazy dog.\n"
        "A last line follows.\n"
        "\\end{document}\n",
        encoding="utf-8",
    )
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(f"main: paper.tex\nport: {port}\n", encoding="utf-8")
    shared = SharedProjectServer(load_config(config_path))
    browser = None
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{port}"
        wait_for_build(shared)
        with pymupdf.open(shared.server.last_result.output_file) as pdf:
            words = pdf[0].search_for("quick brown fox")[0]
            page_width = pdf[0].rect.width
        browser = chrome.launch()
        browser.set_window_rect(x=0, y=0, width=1400, height=900)
        browser.navigate(base)
        needs_page_image(browser)
        page = wait_until(lambda: browser.execute_script(f'''
          const image = document.querySelector("embedpdf-container")?.shadowRoot?.querySelector("canvas");
          const rect = image?.getBoundingClientRect();
          return rect && rect.width > 100 ? [rect.left, rect.top, rect.width / {page_width}] : false;
        '''))
        def select_words():
            image = browser.execute_script('''
              const rect = document.querySelector("embedpdf-container").shadowRoot
                .querySelector("canvas").getBoundingClientRect();
              return [rect.left, rect.top];
            ''')
            y = image[1] + (words.y0 + words.y1) / 2 * page[2]
            browser.actions("pointer", "mouse", {"pointerType": "mouse"}) \
                .pointer_move(int(image[0] + (words.x0 + 1) * page[2]), int(y)).pointer_down() \
                .pointer_move(int(image[0] + (words.x1 - 1) * page[2]), int(y), duration=300).pointer_up().perform()

        def menu_button(label):
            return browser.execute_script(f'''
              return Array.from(document.querySelector("embedpdf-container").shadowRoot.querySelectorAll("button"))
                .some((button) => button.textContent.trim() === "{label}" && button.getBoundingClientRect().width > 0);
            ''')

        # The build says where the body ends, and the Problems tab shows it as the agent's
        # compile() reports it: the page, the column, the line and the room under it.
        end = get_json(f"{base}/paper")["last_compile"]["layout"]["body_end"]
        assert (end["page"], end["column"], end["columns"], end["source"]) == (1, 1, 1, "paper.tex:5")
        assert browser.execute_script(
            'return document.querySelector(\'.tab-btn[data-tab="compile"] .tab-label\').textContent') == "Problems"
        shown = wait_until(lambda: browser.execute_script(
            'const item = document.querySelector("#error-banner .err-item.err-info");'
            ' return item ? [item.querySelector(".err-level").textContent, item.querySelector(".err-loc").textContent,'
            ' item.querySelector(".err-msg").textContent] : false'))
        assert shown[0] == "BODY END" and shown[1].endswith("paper.tex:5")
        # A paper of one short column has no full column to measure the room by.
        assert shown[2] == "The body ends on page 1, column 1." and "room_lines" not in end
        # The paragraph's last line is under a quarter of the column: a short line, which
        # the tab counts, and a click on it marks the line where the Preview prints it,
        # with the view left as it is.
        (short,) = get_json(f"{base}/paper")["last_compile"]["layout"]["short_lines"]
        assert (short["text"], short["source"]) == ("A last line follows.", "paper.tex:5")
        assert browser.execute_script('return document.querySelector("#compile-tab-count").textContent') == "1"
        assert browser.execute_script(
            'return document.querySelector("#error-banner .err-item.err-warning .err-msg").textContent') \
            == f"A paragraph on page 1, column 1 ends with a short line ({short['width']} of the column width): “A last line follows.”"
        browser.execute_script('document.querySelector("#error-banner .err-item.err-warning").click()')
        pointed = wait_until(lambda: browser.execute_script('''
          const root = document.querySelector("embedpdf-container").shadowRoot;
          const image = root.querySelector("canvas").getBoundingClientRect();
          const mark = Array.from(root.querySelectorAll("div"))
            .find((node) => node.style.opacity === "0.55" && node.getBoundingClientRect().width > 0);
          if (!mark) return false;
          const rect = mark.getBoundingClientRect();
          return [rect.left - image.left, rect.top - image.top, rect.right - image.left, rect.bottom - image.top];
        '''))
        assert all(abs(got / page[2] - want) < 3 for got, want in zip(pointed, short["bbox"])), (pointed, short["bbox"])
        assert browser.execute_script('return document.querySelector(".layout").classList.contains("view-pdf")')
        # Pressed in the Preview alone, Source turns the view to Split and selects the
        # words.
        select_words()
        wait_until(lambda: menu_button("Source"))
        browser.execute_script('''
          Array.from(document.querySelector("embedpdf-container").shadowRoot.querySelectorAll("button"))
            .find((button) => button.textContent.trim() === "Source").click();
        ''')
        opened = wait_until(lambda: browser.execute_script('''
          const editor = (window.wrappedJSObject || window).ace?.edit("source-editor");
          const range = editor?.getSelectionRange();
          return document.querySelector(".layout").classList.contains("view-split") && editor
            && editor.getSelectedText() !== ""
            ? {text: editor.getSelectedText(), row: range.start.row} : false;
        '''))
        assert opened == {"text": "quick~brown fox", "row": 3}

        # And back: → Preview on words selected in the editor alone turns the view to Split
        # and marks where the Preview prints them.
        browser.execute_script('document.querySelector(".view-tab[data-view=source]").click()')
        wait_until(lambda: browser.execute_script(
            'return document.querySelector(".layout").classList.contains("view-source")'))
        browser.execute_script('''
          const page = window.wrappedJSObject || window;
          const editor = page.ace.edit("source-editor");
          const Range = page.ace.require("ace/range").Range;
          editor.selection.setRange(new Range(3, 10, 3, 22));   // "brown fox ju"
          editor.focus();
        ''')
        # Its keys, Ctrl+Alt+P, do what the button does.
        browser.actions("key", "keyboard").key_down(chrome.MOD).key_down("\ue00a").key_down("p") \
            .key_up("p").key_up("\ue00a").key_up(chrome.MOD).perform()
        with pymupdf.open(shared.server.last_result.output_file) as pdf:
            printed = pdf[0].search_for("brown fox ju")[0]
        marked = wait_until(lambda: browser.execute_script('''
          const root = document.querySelector("embedpdf-container").shadowRoot;
          const image = root.querySelector("canvas").getBoundingClientRect();
          const mark = Array.from(root.querySelectorAll("div"))
            .find((node) => node.style.opacity === "0.6" && node.getBoundingClientRect().width > 0);
          if (!mark) return false;
          const rect = mark.getBoundingClientRect();
          return [rect.left - image.left, rect.top - image.top, rect.right - image.left, rect.bottom - image.top,
                  image.width];
        '''))
        scale = marked[4] / page_width
        drawn = [value / scale for value in marked[:4]]
        assert all(abs(got - want) < 3 for got, want in zip(drawn, printed)), (drawn, printed)
        assert browser.execute_script('return document.querySelector(".layout").classList.contains("view-split")')
        # With Vim keys, gss shows the cursor's line in the Preview as the keys above do.
        browser.execute_script('''
          const page = window.wrappedJSObject || window;
          const fetch = page.fetch.bind(page);
          page.shown = 0;
          page.fetch = (url, ...rest) => {
            if (String(url).includes("synctex/source-to-pdf-words")) page.shown += 1;
            return fetch(url, ...rest);
          };
          document.querySelector("#source-vim-btn").click();
        ''', sandbox=None)
        editor = '(window.wrappedJSObject || window).ace.edit("source-editor")'
        wait_until(lambda: browser.execute_script(f"return Boolean({editor}.$vimModeHandler);"))
        browser.execute_script(f"{editor}.focus(); {editor}.gotoLine(4, 0);")
        type_keys(browser, [*"gss"])
        assert wait_until(lambda: browser.execute_script("return window.shown;", sandbox=None))
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


@needs_browser
def test_the_selection_bubble_goes_with_the_selection(tmp_path: Path) -> None:
    """Words selected in the PDF show a bubble with Comment and Source. The comment
    dialog that Comment opens takes the selection with it when it closes, by Escape, Cancel
    or Ctrl+[, or by posting, and the bubble goes with the selection, also when the
    selection is cleared on its own."""
    import pymupdf

    sentence = "The quick brown fox jumps over the lazy dog."
    (tmp_path / "paper.tex").write_text(
        f"\\documentclass{{article}}\n\\begin{{document}}\n{sentence}\n\\end{{document}}\n", encoding="utf-8")
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(f"main: paper.tex\nport: {port}\n", encoding="utf-8")
    shared = SharedProjectServer(load_config(config_path))
    browser = None
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{port}"
        wait_for_build(shared)
        with pymupdf.open(shared.server.last_result.output_file) as pdf:
            words = pdf[0].search_for("quick brown fox")[0]
            page_width = pdf[0].rect.width
        browser = chrome.launch()
        browser.set_window_rect(x=0, y=0, width=1200, height=800)
        browser.navigate(base)
        needs_page_image(browser)
        script = browser.execute_script
        wait_until(lambda: script(f"{PREVIEW_PAGE} return rect !== undefined && rect.width > 100;"))
        select_words = lambda: select_in_preview(browser, words, page_width)
        bubble = lambda: script(f"return Boolean({BUBBLE_COMMENT});")
        dialog_open = lambda: script('return document.querySelector("#compose-dialog").open')

        def comment_on_words():
            select_words()
            wait_until(bubble)
            script(f"{BUBBLE_COMMENT}.click();")
            wait_until(dialog_open)

        # Escape closes the dialog, and the bubble goes with the selection.
        comment_on_words()
        browser.actions("key", "keyboard").key_down(chrome.ESCAPE).key_up(chrome.ESCAPE).perform()
        wait_until(lambda: not dialog_open())
        wait_until(lambda: not bubble(), timeout=5)
        # So do Cancel and Ctrl+[, which does what Escape does.
        comment_on_words()
        script('document.querySelector("#compose-cancel").click();')
        wait_until(lambda: not dialog_open() and not bubble(), timeout=5)
        comment_on_words()
        type_keys(browser, ["<C-[>"])
        wait_until(lambda: not dialog_open() and not bubble(), timeout=5)
        # A posted comment takes the selection along too.
        comment_on_words()
        script('''document.querySelector("#compose-text").value = "On these words.";
                  document.querySelector("#compose-form").requestSubmit();''')
        wait_until(lambda: len(get_json(f"{base}/comments")["comments"]) == 1)
        wait_until(lambda: not dialog_open() and not bubble(), timeout=5)
        # A selection cleared by the viewer's own call takes the bubble along.
        select_words()
        wait_until(bubble)
        script('''return document.querySelector("embedpdf-container").registry.then((registry) =>
          registry.getPlugin("selection").provides().forDocument("paper").clear());''')
        wait_until(lambda: not bubble(), timeout=5)
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


@chrome.not_in_safari("no touch input or touch emulation in safaridriver")
@needs_browser
def test_a_finger_held_on_a_word_selects_it(tmp_path: Path) -> None:
    """The viewer selects by a drag or a double click; a tablet asks with a finger held
    still. The hold selects the word under it, a highlight in between or not, the
    browser's long-press menu is kept off the touch, and a drag, a tap, a cancelled
    touch and a mouse do what they did."""
    import pymupdf

    sentence = "The quick brown fox jumps over the lazy dog."
    (tmp_path / "paper.tex").write_text(
        "\\documentclass{article}\n\\begin{document}\n"
        f"{sentence}\n"
        "\\end{document}\n",
        encoding="utf-8",
    )
    with pymupdf.open() as pdf:
        page = pdf.new_page()
        page.insert_text((72, 72), sentence)
        bbox = list(page.search_for("quick brown fox")[0])
        pdf.save(tmp_path / "paper.pdf")
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(
        f"main: paper.tex\nport: {port}\n", encoding="utf-8"
    )
    shared = SharedProjectServer(load_config(config_path))
    # A coarse pointer is what a finger is; the touch rules key off it.
    browser = None
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{port}"
        wait_until(lambda: get_json(f"{base}/paper") is not None)
        wait_for_build(shared)
        post_json(f"{base}/comments", {
            "anchor": {
                "kind": "text_selection",
                "quote": "quick brown fox",
                "selection": {"page": 1, "bbox": bbox, "rects": [bbox]},
                "pdf_digest": shared.server.pdf_digest,
            },
            "text": "quick brown fox",
        })

        browser = chrome.launch(touch=True)
        browser.set_window_rect(x=0, y=0, width=800, height=1100)
        browser.navigate(base)
        wait_until(lambda: browser.execute_script('''
          const root = document.querySelector("embedpdf-container")?.shadowRoot;
          return root?.querySelectorAll(".tex-comment-segment").length === 1;
        '''))
        highlight = browser.execute_script('''
          const root = document.querySelector("embedpdf-container").shadowRoot;
          const rect = root.querySelector(".tex-comment-segment").getBoundingClientRect();
          return {left: rect.left, right: rect.right, y: rect.top + rect.height / 2};
        ''')
        y = int(highlight["y"])
        menu_shown = '''
          const root = document.querySelector("embedpdf-container").shadowRoot;
          return Array.from(root.querySelectorAll("button")).some((button) =>
            /comment/i.test(button.textContent) && button.getBoundingClientRect().width > 0);
        '''

        def finger():
            return browser.actions("pointer", "finger", {"pointerType": "touch"})

        def quoted():
            wait_until(lambda: browser.execute_script(menu_shown))
            browser.execute_script('''
              const root = document.querySelector("embedpdf-container").shadowRoot;
              Array.from(root.querySelectorAll("button")).find((button) =>
                /comment/i.test(button.textContent) && button.getBoundingClientRect().width > 0).click();
            ''')
            wait_until(lambda: browser.execute_script(
                'return document.querySelector("#compose-dialog").open'))
            anchor = browser.execute_script(
                'return document.querySelector("#compose-anchor").textContent')
            browser.execute_script('document.querySelector("#compose-cancel").click()')
            wait_until(lambda: not browser.execute_script(
                'return document.querySelector("#compose-dialog").open'))
            browser.actions("pointer", "mouse", {"pointerType": "mouse"}) \
                .pointer_move(int(highlight["right"] + 200), y + 300) \
                .pointer_down().pointer_up().perform()
            wait_until(lambda: not browser.execute_script(menu_shown))
            return anchor

        # A touch screen starts in the pointer mode, where a finger dragged on the pages
        # scrolls them too: the layer the viewer selects on lets a touch pan.
        pressed = '''
          return document.querySelector("embedpdf-container").shadowRoot
            .querySelector(`button[aria-label="Toggle ${arguments[0]} Mode"]`)
            .classList.contains("bg-interactive-selected");
        '''
        assert browser.execute_script(pressed, script_args=["Pointer"])
        assert not browser.execute_script(pressed, script_args=["Pan"])
        assert browser.execute_script('''
          const root = document.querySelector("embedpdf-container").shadowRoot;
          const layers = Array.from(root.querySelectorAll('[style*="touch-action: none"]'))
            .filter((node) => !node.matches("[data-epdf-handle], [data-epdf-vertex]"));
          return layers.length > 0 && layers.every((node) => getComputedStyle(node).touchAction === "pan-x pan-y");
        ''')

        # Held still on a bare word, the finger selects that word.
        bare_x = int(highlight["right"] + 12)                 # inside "jumps"
        finger().pointer_move(bare_x, y).pointer_down().pause(700).pointer_up().perform()
        assert quoted() == 'PDF text: "jumps"'

        # Held on a comment's highlight, it selects the word under the highlight and
        # does not open the comment.
        finger().pointer_move(int(highlight["left"] + 5), y).pointer_down().pause(700) \
            .pointer_up().perform()
        assert quoted() == 'PDF text: "quick"'
        assert not browser.execute_script(
            'return Boolean(document.querySelector("[data-comment-id].is-focused"))')

        # Dragged on after the hold, it selects from the word onward.
        finger().pointer_move(int(highlight["left"] + 5), y).pointer_down().pause(700) \
            .pointer_move(int(highlight["right"] + 60), y).pointer_up().perform()
        assert "brown fox jumps" in quoted()

        # Dragged at once, it scrolls and selects nothing: the viewer never sees the press.
        finger().pointer_move(int(highlight["left"] + 5), y).pointer_down() \
            .pointer_move(int(highlight["left"] + 40), y) \
            .pointer_move(int(highlight["right"] + 60), y).pointer_up().perform()
        time.sleep(0.8)
        assert not browser.execute_script(menu_shown)

        # A tap selects nothing.
        finger().pointer_move(bare_x, y).pointer_down().pause(80).pointer_up().perform()
        time.sleep(0.8)
        assert not browser.execute_script(menu_shown)

        # While the finger is held, the browser's long-press menu is refused; a mouse
        # keeps its menu.
        contextmenu = f'''
          const root = document.querySelector("embedpdf-container").shadowRoot;
          return root.elementFromPoint({bare_x}, {y}).dispatchEvent(new PointerEvent("contextmenu",
            {{bubbles: true, cancelable: true, composed: true, clientX: {bare_x}, clientY: {y},
              pointerType: arguments[0]}}));
        '''
        assert browser.execute_script(contextmenu, script_args=["mouse"]) is True
        finger().pointer_move(bare_x, y).pointer_down().perform()
        assert browser.execute_script(contextmenu, script_args=["touch"]) is False
        finger().pause(700).pointer_up().perform()
        assert quoted() == 'PDF text: "jumps"'

        # A touch the browser cancels before the hold is up selects nothing.
        finger().pointer_move(bare_x, y).pointer_down().perform()
        browser.execute_script(f'''
          const root = document.querySelector("embedpdf-container").shadowRoot;
          root.elementFromPoint({bare_x}, {y}).dispatchEvent(new PointerEvent("pointercancel",
            {{bubbles: true, composed: true, pointerType: "touch", isPrimary: true}}));
        ''')
        finger().pause(700).pointer_up().perform()
        time.sleep(0.8)
        assert not browser.execute_script(menu_shown)

        # A second finger is a pinch: the viewer never sees its press, which began a
        # selection under it as it moved.
        def touch(name, x, *then):
            return {"type": "pointer", "id": name, "parameters": {"pointerType": "touch"},
                    "actions": [{"type": "pointerMove", "x": x, "y": y, "duration": 0},
                                {"type": "pointerDown", "button": 0}, *then, {"type": "pointerUp", "button": 0}]}
        left = int(highlight["left"] + 5)
        browser.perform([
            touch("first", left, {"type": "pause", "duration": 0}, {"type": "pause", "duration": 0}),
            touch("second", left + 30,
                  {"type": "pointerMove", "x": left + 60, "y": y, "duration": 0},
                  {"type": "pointerMove", "x": int(highlight["right"] + 60), "y": y, "duration": 0}),
        ])
        time.sleep(0.8)
        assert not browser.execute_script(menu_shown)

        # Two fingers zoom and move the pages as they go: the point between them stays
        # between them, while the pinch runs and once it has ended.
        pinch = '''
          const root = document.querySelector("embedpdf-container").shadowRoot;
          const viewport = Array.from(root.querySelectorAll("div")).find((node) =>
            /(auto|scroll)/.test(getComputedStyle(node).overflowY) && node.scrollHeight > node.clientHeight);
          const pages = viewport.firstElementChild;
          const segment = () => {
            const box = root.querySelector(".tex-comment-segment").getBoundingClientRect();
            return [box.left + box.width / 2, box.top + box.height / 2, box.width];
          };
          const [phase, spread, dx, dy] = arguments;
          if (phase === "read") return /scale/.test(pages.style.transform) ? null : segment();
          const [x, y] = window.pinchFrom ?? segment();
          window.pinchFrom ??= [x, y];
          const touches = [-1, 1].map((side, identifier) => new Touch({
            identifier, target: pages, clientX: x + dx + side * spread, clientY: y + dy}));
          pages.dispatchEvent(new TouchEvent(phase, {
            bubbles: true, cancelable: true, composed: true,
            touches: phase === "touchend" ? [] : touches, changedTouches: touches}));
          return segment();
        '''
        start = browser.execute_script(pinch, script_args=["touchstart", 40, 0, 0])
        moved = browser.execute_script(pinch, script_args=["touchmove", 60, 30, -50])
        assert abs(moved[0] - (start[0] + 30)) <= 1 and abs(moved[1] - (start[1] - 50)) <= 1
        assert abs(moved[2] - start[2] * 1.5) <= 1
        browser.execute_script(pinch, script_args=["touchend", 60, 30, -50])
        assert wait_until(lambda: (ended := browser.execute_script(pinch, script_args=["read", 0, 0, 0]))
                          and abs(ended[0] - moved[0]) <= 3 and abs(ended[1] - moved[1]) <= 3
                          and abs(ended[2] - moved[2]) < moved[2] * 0.02)
        # Two fingers kept as far apart move the pages and leave their size.
        browser.execute_script("delete window.pinchFrom")
        start = browser.execute_script(pinch, script_args=["touchstart", 40, 0, 0])
        browser.execute_script(pinch, script_args=["touchmove", 40, -20, -60])
        browser.execute_script(pinch, script_args=["touchend", 40, -20, -60])
        assert wait_until(lambda: (ended := browser.execute_script(pinch, script_args=["read", 0, 0, 0]))
                          and abs(ended[0] - (start[0] - 20)) <= 3 and abs(ended[1] - (start[1] - 60)) <= 3
                          and abs(ended[2] - start[2]) <= 1)
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


@needs_browser
def test_browser_source_selection_and_split_resize(tmp_path: Path) -> None:
    import pymupdf

    (tmp_path / "paper.tex").write_text(PAPER.replace("Hello world.", "prefix " * 15 + "SELECTED " * 10 + " suffix" * 30), encoding="utf-8")
    with pymupdf.open() as pdf:
        pdf.new_page().insert_text((72, 72), "Hello world.")
        pdf.save(tmp_path / "paper.pdf")
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(
        f"main: paper.tex\nport: {port}\n", encoding="utf-8"
    )

    shared = SharedProjectServer(load_config(config_path))
    browser = None
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{port}"
        wait_until(lambda: get_json(f"{base}/paper") is not None)
        comment = post_json(
            f"{base}/comments", {"anchor": {"kind": "paper"}, "text": "typo herre"}
        )
        cid = comment["id"]

        # System access lets the test change the scheme the system prefers, for System to follow.
        browser = chrome.launch()
        browser.set_window_rect(x=0, y=0, width=1500, height=1000)
        browser.navigate(base)

        browser.execute_script('document.querySelector("[data-view=split]").click()')
        wait_until(lambda: browser.execute_script('''
          const page = window.wrappedJSObject || window;
          return page.ace?.edit("source-editor").getValue().includes("SELECTED");
        '''))
        # − and + in the editor's ⋯ menu step its type by a pixel and keep the size for the next visit.
        font_size = 'return (window.wrappedJSObject || window).ace.edit("source-editor").getFontSize();'
        assert browser.execute_script(font_size) == "13px"
        for button in ("larger", "larger", "smaller"):
            browser.execute_script(f'document.querySelector("#source-font-{button}-btn").click()')
        assert browser.execute_script(font_size) == "14px"
        assert browser.execute_script('return localStorage.getItem("texMcpSourceFontSize")') == "14"
        browser.execute_script('document.querySelector("#source-font-smaller-btn").click()')
        # The moon button turns the page dark and back, keeps the choice, and takes the
        # editor and the PDF viewer with it.
        # The first build ends, which takes some TeX installs seconds, and Compile is free again
        # once the page has put that build's PDF in the viewer.
        wait_for_build(shared)
        wait_until(lambda: not browser.execute_script('return document.querySelector("#compile-btn").disabled'))
        theme = '''
          const page = window.wrappedJSObject || window;
          const viewer = document.querySelector("embedpdf-container");
          return [document.documentElement.dataset.theme, localStorage.getItem("texMcpTheme"),
                  page.ace.edit("source-editor").getTheme(), viewer.getAttribute("data-tex-theme"),
                  (viewer.wrappedJSObject || viewer).themePreference];
        '''
        pick = 'document.querySelector("[data-theme-choice=%s]").click()'
        browser.execute_script(pick % "dark")
        assert browser.execute_script(theme) == ["dark", "dark", "ace/theme/one_dark", "dark", "dark"]
        # Warm, the restful theme, is drawn on the light schemes with its own colours.
        browser.execute_script(pick % "warm")
        assert browser.execute_script(theme) == ["warm", "warm", "ace/theme/textmate", "warm", "light"]
        assert browser.execute_script(
            'return document.querySelector("[data-theme-choice=warm]").getAttribute("aria-checked")') == "true"
        assert browser.execute_script(
            'return getComputedStyle(document.body).backgroundColor') == "rgb(231, 225, 215)"
        browser.execute_script(pick % "light")
        assert browser.execute_script(theme) == ["light", "light", "ace/theme/textmate", "light", "light"]
        # System, first in the row, gives the choice up: the page takes the system's scheme,
        # and goes on taking it as the system changes.
        checked = 'return document.querySelector("[data-theme-choice=%s]").getAttribute("aria-checked")'
        browser.execute_script(pick % "system")
        assert browser.execute_script(theme)[:2] == ["light", None]
        assert browser.execute_script(checked % "system") == "true" and browser.execute_script(checked % "light") == "false"
        browser.prefer_scheme("dark")
        try:
            wait_until(lambda: browser.execute_script(theme) == ["dark", None, "ace/theme/one_dark", "dark", "dark"],
                       timeout=5)
        finally:
            browser.prefer_scheme(None)
        wait_until(lambda: browser.execute_script(theme)[0] == "light", timeout=5)
        # A theme chosen holds while the system changes.
        browser.execute_script(pick % "light")
        browser.prefer_scheme("dark")
        try:
            time.sleep(0.5)
            assert browser.execute_script(theme)[:2] == ["light", "light"]
        finally:
            browser.prefer_scheme(None)
        # Enter sends a comment, shift with enter writing a new line, until Settings chooses
        # shift with enter, and Enter then writes the new line. The control key with enter
        # sends either way, and an Enter that ends a word an input method is still composing
        # sends once composing ends. The choice is kept for next time.
        browser.execute_script('''
          window.sent = 0;
          document.querySelector("#compose-form").requestSubmit = () => { window.sent += 1; };
        ''', sandbox=None)
        press = '''
          const event = new KeyboardEvent("keydown",
            {key: "Enter", bubbles: true, cancelable: true, ...arguments[0]});
          document.querySelector("#compose-text").dispatchEvent(event);
          return [window.sent, event.defaultPrevented];
        '''
        chosen = '''
          return [localStorage.getItem("texMcpSendKey"),
                  [...document.querySelectorAll("[data-send-choice]")].map((button) =>
                    button.dataset.sendChoice + "=" + button.getAttribute("aria-checked"))];
        '''
        # Enter comes first in Settings and is chosen until another choice is kept.
        assert browser.execute_script(chosen) == [None, ["enter=true", "shift=false"]]
        assert browser.execute_script(press, script_args=[{"shiftKey": True}], sandbox=None) == [0, False]
        assert browser.execute_script(press, script_args=[{}], sandbox=None) == [1, True]
        assert browser.execute_script(press, script_args=[{"ctrlKey": True}], sandbox=None) == [2, True]
        assert browser.execute_script(press, script_args=[{"isComposing": True}], sandbox=None) == [2, False]
        browser.execute_script(
            'document.querySelector("#compose-text").dispatchEvent(new CompositionEvent("compositionend", {data: "가"}))')
        assert wait_until(lambda: browser.execute_script("return window.sent;", sandbox=None) == 3)
        browser.execute_script('document.querySelector("[data-send-choice=shift]").click()')
        assert browser.execute_script(chosen) == ["shift", ["enter=false", "shift=true"]]
        assert browser.execute_script(press, script_args=[{}], sandbox=None) == [3, False]
        assert browser.execute_script(press, script_args=[{"shiftKey": True}], sandbox=None) == [4, True]
        assert browser.execute_script(press, script_args=[{"ctrlKey": True}], sandbox=None) == [5, True]
        browser.execute_script('document.querySelector("[data-send-choice=enter]").click()')
        assert browser.execute_script(chosen) == ["enter", ["enter=true", "shift=false"]]
        # Ctrl+Enter in the editor compiles, as the button does.
        browser.execute_script('''
          window.compiles = 0;
          const fetch = window.fetch.bind(window);
          window.fetch = (url, ...rest) => {
            if (String(url) === "compile") window.compiles += 1;
            return fetch(url, ...rest);
          };
        ''', sandbox=None)
        browser.execute_script('(window.wrappedJSObject || window).ace.edit("source-editor").focus()')
        browser.actions("key", "keyboard").key_down("\ue009").key_down("\ue007") \
            .key_up("\ue007").key_up("\ue009").perform()
        assert wait_until(lambda: browser.execute_script("return window.compiles;", sandbox=None)) == 1
        wait_until(lambda: not browser.execute_script('return document.querySelector("#compile-btn").disabled'))
        # Long lines wrap until Wrap long lines in the editor's ⋯ menu turns it off, and Vim keys
        # there gives the editor Vim keys, with Ctrl+[ as Escape and :w saving.
        editor = '(window.wrappedJSObject || window).ace.edit("source-editor")'
        assert browser.execute_script(f"return {editor}.session.getUseWrapMode();") is True
        browser.execute_script('document.querySelector("#source-wrap-btn").click()')
        assert browser.execute_script(f"return {editor}.session.getUseWrapMode();") is False
        assert browser.execute_script('return localStorage.getItem("texMcpSourceWrap")') == "0"
        browser.execute_script('document.querySelector("#source-wrap-btn").click()')
        assert browser.execute_script(f"return {editor}.session.getUseWrapMode();") is True
        before = browser.execute_script(f"return {editor}.getValue();")
        browser.execute_script('document.querySelector("#source-vim-btn").click()')
        wait_until(lambda: browser.execute_script(f"return Boolean({editor}.$vimModeHandler);"))
        # Outside Insert mode the editor's input field is read-only, so a held key repeats
        # rather than opening macOS's accent menu; Insert mode writes again.
        # A yank goes to the system clipboard too.
        browser.execute_script('''
          navigator.clipboard.writeText = (text) => { window.copied = text; return Promise.resolve(); };
        ''', sandbox=None)
        type_keys(browser, [*"ggyy"])
        assert wait_until(lambda: browser.execute_script("return window.copied ?? null;", sandbox=None)) \
            == browser.execute_script(f"return {editor}.session.getLine(0) + {editor}.session.doc.getNewLineCharacter();")
        field = f"{editor}.textInput.getElement().readOnly"
        assert browser.execute_script(f"return {field};") is True
        type_keys(browser, ["i"])
        assert browser.execute_script(f"return {field};") is False
        type_keys(browser, ["<C-[>"])
        assert browser.execute_script(f"return {field};") is True
        # jj typed quickly leaves Insert mode too, and leaves no j behind.
        kept = browser.execute_script(f"return {editor}.getValue();")
        type_keys(browser, ["i", "j", "j"])
        assert wait_until(lambda: browser.execute_script(f"return {field};") is True)
        assert browser.execute_script(f"return {editor}.getValue();") == kept
        # With a Korean input method on, a key outside Insert mode is read by where it sits
        # (the key that gives ㅣ is l), and the letter the method composes is dropped.
        ime = browser.execute_script(f"""
          const editor = {editor};
          editor.focus();
          editor.gotoLine(1, 0);
          const press = (code) => editor.textInput.getElement().dispatchEvent(new KeyboardEvent("keydown",
            {{key: "Process", code, bubbles: true, cancelable: true}}));
          let blurred = 0;
          editor.textInput.getElement().addEventListener("blur", () => {{ blurred += 1; }});
          editor.textInput.getElement().dispatchEvent(new CompositionEvent("compositionstart", {{bubbles: true, data: ""}}));
          editor.textInput.getElement().dispatchEvent(new CompositionEvent("compositionupdate", {{bubbles: true, data: "ㅣ"}}));
          press("KeyL");
          const column = editor.getCursorPosition().column;
          editor.onTextInput("ㅣ");
          press("KeyH");
          return [column, editor.getCursorPosition().column, editor.getValue() === arguments[0], blurred];
        """, script_args=[before], sandbox=None)
        # A composition outside Insert mode never reaches Ace, which cancelled it by taking
        # the focus off the editor and back: the cursor flickered in Safari at each key.
        assert ime == [1, 0, True, 0], ime
        type_keys(browser, [*"ggOvimtest", "<C-[>", *"dd"])
        assert browser.execute_script(f"return {editor}.getValue();") == before
        assert browser.execute_script('return document.querySelector("#source-save-btn").disabled') is False
        type_keys(browser, [*":w", "<Enter>"])
        wait_until(lambda: browser.execute_script('return document.querySelector("#source-save-btn").disabled'))
        # gc comments on what a motion covers: gcc the line the cursor is on, gcj that line
        # and the next. The editor has the keys back once the comment is dropped.
        for keys, label in (("ggjgcc", "Source: paper.tex:2-2"), ("gggcj", "Source: paper.tex:1-2")):
            # The keys are the editor's once the line that took :w has closed.
            wait_until(lambda: browser.execute_script(
                'return document.activeElement === (window.ace.edit("source-editor").textInput.getElement())'
                ' && !document.querySelector("#source-editor .ace_dialog, #source-editor .cm-vim-message")'))
            type_keys(browser, [*keys])
            wait_until(lambda: browser.execute_script('return document.querySelector("#compose-dialog").open'))
            assert browser.execute_script('return document.querySelector("#compose-anchor").textContent') == label
            browser.execute_script('document.querySelector("#compose-cancel").click()')
            wait_until(lambda: browser.execute_script(
                'return document.querySelector("#source-editor").contains(document.activeElement)'))
        browser.execute_script('document.querySelector("#source-vim-btn").click()')
        wait_until(lambda: not browser.execute_script(f"return Boolean({editor}.$vimModeHandler);"))
        assert browser.execute_script(f"return {editor}.textInput.getElement().readOnly;") is False
        # Without Vim keys, Ctrl+Alt+M comments on the selection.
        browser.execute_script(f"{editor}.focus(); {editor}.selection.selectLine();")
        # The comment button says what a press does to a screen reader as it does in its tooltip.
        wait_until(lambda: browser.execute_script(
            'const b = document.querySelector("#source-comment-btn");'
            ' return b.title.startsWith("Comment on the selected source text") && b.getAttribute("aria-label") === b.title'))
        browser.actions("key", "keyboard").key_down(chrome.MOD).key_down("\ue00a").key_down("m") \
            .key_up("m").key_up("\ue00a").key_up(chrome.MOD).perform()
        wait_until(lambda: browser.execute_script('return document.querySelector("#compose-dialog").open'))
        # Ctrl+[ drops the comment being written, as Escape does where Safari keeps Escape.
        browser.actions("key", "keyboard").key_down("\ue009").key_down("[") \
            .key_up("[").key_up("\ue009").perform()
        wait_until(lambda: browser.execute_script('return !document.querySelector("#compose-dialog").open'))
        coords = browser.execute_script('''
          const editor = (window.wrappedJSObject || window).ace.edit("source-editor");
          return [90, 175].map(column => {
            const point = editor.renderer.textToScreenCoordinates(3, column);
            return {x: point.pageX, y: point.pageY + editor.renderer.lineHeight / 2};
          });
        ''')
        assert coords[1]["y"] > coords[0]["y"]  # One source line, several visual lines.
        browser.actions("pointer", "mouse", {"pointerType": "mouse"}) \
            .pointer_move(round(coords[0]["x"]), round(coords[0]["y"])) \
            .pointer_down().pointer_move(round(coords[1]["x"]), round(coords[1]["y"]), duration=300) \
            .pointer_up().perform()
        selection = browser.execute_script('''
          const editor = (window.wrappedJSObject || window).ace.edit("source-editor");
          return {text: editor.getSelectedText(), start: editor.getSelectionRange().start,
            end: editor.getSelectionRange().end};
        ''')
        assert selection["start"] == {"row": 3, "column": 90}
        assert selection["end"] == {"row": 3, "column": 175}
        browser.execute_script('document.querySelector("#source-comment-btn").click();')
        wait_until(lambda: browser.execute_script('return document.querySelector("#compose-dialog").open'))
        browser.execute_script('''
          const input = document.querySelector("#compose-text");
          input.value = "Only these characters";
          input.dispatchEvent(new Event("input", {bubbles: true}));
        ''')
        browser.find_element("css selector", "#compose-submit").click()
        comment = wait_until(lambda: next((item for item in get_json(f"{base}/comments")["comments"]
            if item["anchor"]["kind"] == "source_range"), None))
        assert comment["source_selector"]["exact"] == selection["text"]
        assert (comment["anchor"]["column_start"], comment["anchor"]["column_end"]) == (90, 175)
        coverage = '''
          const editor = (window.wrappedJSObject || window).ace.edit("source-editor");
          const rects = Array.from(document.querySelectorAll(".source-comment-highlight"), n => n.getBoundingClientRect());
          return [89, 90, 130, 174, 175].map(column => {
            const point = editor.renderer.textToScreenCoordinates(3, column);
            const x = point.pageX + editor.renderer.characterWidth / 2;
            const y = point.pageY + editor.renderer.lineHeight / 2;
            return rects.some(r => x >= r.left && x < r.right && y >= r.top && y < r.bottom);
          });
        '''
        wait_until(lambda: browser.execute_script(coverage) == [False, True, True, True, False])
        # Ctrl+Alt+K on the commented characters opens their comment in the comments.
        browser.execute_script('const e = (window.wrappedJSObject || window).ace.edit("source-editor"); e.focus(); e.moveCursorTo(3, 130);')
        browser.actions("key", "keyboard").key_down(chrome.MOD).key_down("\ue00a").key_down("k") \
            .key_up("k").key_up("\ue00a").key_up(chrome.MOD).perform()
        wait_until(lambda: browser.execute_script(
            'return document.querySelector("[data-comment-id].is-focused")?.dataset.commentId') == comment["id"])
        grip = browser.execute_script('''
          const r = document.querySelector("#split-grip").getBoundingClientRect();
          return {x: r.x + r.width / 2, y: r.y + r.height / 2,
            before: document.querySelector("#pdf-pane").getBoundingClientRect().width};
        ''')
        browser.actions("pointer", "mouse", {"pointerType": "mouse"}) \
            .pointer_move(round(grip["x"]), round(grip["y"])).pointer_down() \
            .pointer_move(round(grip["x"] - 130), round(grip["y"]), duration=300).pointer_up().perform()
        wait_until(lambda: browser.execute_script('return document.querySelector("#pdf-pane").getBoundingClientRect().width') < grip["before"] - 110)
        wait_until(lambda: browser.execute_script(coverage) == [False, True, True, True, False])
        ratio = browser.execute_script('return document.querySelector("#split-grip").getAttribute("aria-valuenow")')
        browser.refresh()
        wait_until(lambda: browser.execute_script('return document.querySelector("#split-grip").getAttribute("aria-valuenow")') == ratio)
        wait_until(lambda: browser.execute_script(coverage) == [False, True, True, True, False])
        (tmp_path / "split-selection.png").write_bytes(screenshot(browser))
        browser.set_window_rect(width=800, height=1000)
        wait_until(lambda: browser.execute_script('return document.querySelector("#split-grip").getAttribute("aria-orientation")') == "horizontal")
        grip = browser.execute_script('''
          const r = document.querySelector("#split-grip").getBoundingClientRect();
          return {x: r.x + r.width / 2, y: r.y + r.height / 2,
            before: document.querySelector("#pdf-pane").getBoundingClientRect().height};
        ''')
        browser.actions("pointer", "mouse", {"pointerType": "mouse"}) \
            .pointer_move(round(grip["x"]), round(grip["y"])).pointer_down() \
            .pointer_move(round(grip["x"]), round(grip["y"] + 65), duration=300).pointer_up().perform()
        wait_until(lambda: browser.execute_script('return document.querySelector("#pdf-pane").getBoundingClientRect().height') > grip["before"] + 45)

        # Upright, the comments sit under the stacked panes, and their bar changes the height
        # those panes share: the split's own bar was carried up the screen with it. It stays
        # where it was, and the ratio that keeps it there is what the split remembers.
        wait_until(lambda: browser.execute_script(
            'return getComputedStyle(document.querySelector("#sidebar-grip")).display') == "flex")
        split_center = '''
          const r = document.querySelector("#split-grip").getBoundingClientRect();
          return r.top + r.height / 2;'''
        split_ratio = 'return document.querySelector("#split-grip").getAttribute("aria-valuenow")'
        held = browser.execute_script(split_center)
        ratio_before = browser.execute_script(split_ratio)
        side_before = browser.execute_script(
            'return document.querySelector("#sidebar").getBoundingClientRect().height')
        box = browser.execute_script('''
          const r = document.querySelector("#sidebar-grip").getBoundingClientRect();
          return {x: Math.round(r.left + r.width / 2), y: Math.round(r.top + r.height / 2)};
        ''')
        drag = browser.actions("pointer", "mouse", {"pointerType": "mouse"})
        drag.pointer_move(box["x"], box["y"]).pointer_down()
        for step in range(1, 5):
            drag.pointer_move(box["x"], box["y"] - 40 * step, duration=30)
        drag.pointer_up().perform()
        wait_until(lambda: browser.execute_script(
            'return document.querySelector("#sidebar").getBoundingClientRect().height') > side_before + 120)
        assert abs(browser.execute_script(split_center) - held) <= 2
        ratio_after = browser.execute_script(split_ratio)
        assert ratio_after != ratio_before
        stored = browser.execute_script('return Number(localStorage.getItem("texMcpSplitRatio"))')
        assert round(stored * 100) == int(ratio_after)
        # The two bars are drawn alike, in bands of the same thickness.
        bars = browser.execute_script('''
          const split = getComputedStyle(document.querySelector("#split-grip"), "::after");
          const grip = document.querySelector("#sidebar-grip");
          const side = getComputedStyle(grip, "::before");
          return {split: [split.width, split.height], side: [side.width, side.height],
                  splitBand: document.querySelector("#split-grip").getBoundingClientRect().height,
                  band: grip.getBoundingClientRect().height};
        ''')
        assert bars["split"] == bars["side"] == ["32px", "3px"], bars
        assert abs(bars["band"] - bars["splitBand"]) <= 1, bars

        # The keys move the bar as the split's do, and the height they reach is kept.
        keyed = browser.execute_script('''
          const grip = document.querySelector("#sidebar-grip");
          const before = document.querySelector("#sidebar").getBoundingClientRect().height;
          grip.focus();
          grip.dispatchEvent(new KeyboardEvent("keydown", {key: "ArrowDown", bubbles: true}));
          const after = document.querySelector("#sidebar").getBoundingClientRect().height;
          return {before, after, stored: Number(localStorage.getItem("texMcpPanelHeight"))};
        ''')
        assert keyed["after"] < keyed["before"] - 20, keyed
        assert abs(keyed["stored"] - keyed["after"]) <= 2, keyed

        # A page whose own layout reaches below the window, with the panel standing at the
        # window's foot as a phone's sheet does: the bar follows the pointer there too.
        browser.execute_script('''
          const style = document.createElement("style");
          style.textContent = ".layout { display: block !important; flex: none !important; height: 4000px !important; }"
            + " #sidebar { position: fixed !important; left: 0; right: 0; bottom: 0;"
            + " height: var(--tex-mcp-panel-height, 45vh) !important; }";
          document.head.append(style);''')
        sheet = 'return document.querySelector("#sidebar").getBoundingClientRect().height'
        box = browser.execute_script('''
          const r = document.querySelector("#sidebar-grip").getBoundingClientRect();
          return {x: Math.round(r.left + r.width / 2), y: Math.round(r.top + r.height / 2),
                  foot: document.querySelector("#sidebar").getBoundingClientRect().bottom,
                  below: document.querySelector(".layout").getBoundingClientRect().bottom > innerHeight + 1000};
        ''')
        assert box["below"], box
        drag = browser.actions("pointer", "mouse", {"pointerType": "mouse"})
        drag.pointer_move(box["x"], box["y"]).pointer_down()
        for step in range(1, 5):
            drag.pointer_move(box["x"], box["y"] + 20 * step, duration=30)
        drag.pointer_up().perform()
        wait_until(lambda: abs(browser.execute_script(sheet) - (box["foot"] - box["y"] - 80)) <= 1,
                   seen=lambda: (box, browser.execute_script(sheet)))
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


# A page an iPhone shows, which is the only one that zooms into a field as it takes the cursor.
IPHONE = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 "
          "(KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1")
# And one an Android phone's Chrome shows, which does not.
ANDROID = ("Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) "
           "Chrome/131.0.0.0 Mobile Safari/537.36")
# A finger landing on, or lifting from, the element the selector names, as a touch screen sends it.
FINGER = '''
  const [kind, selector] = arguments;
  const target = document.querySelector(selector);
  const box = target.getBoundingClientRect();
  const touch = new Touch({identifier: 1, target, clientX: box.left + 2, clientY: box.top + 2});
  const lifted = kind === "touchend";
  target.dispatchEvent(new TouchEvent(kind, {bubbles: true, cancelable: true, composed: true,
    touches: lifted ? [] : [touch], targetTouches: lifted ? [] : [touch], changedTouches: [touch]}));
  return document.querySelector('meta[name="viewport"]').content;'''


@needs_browser
def test_the_panels_left_edge_sets_its_width_and_keeps_it(tmp_path: Path) -> None:
    """Beside the Preview, the panel's left edge is dragged to set its width, or moved by the
    keys on it, between 240px and 70% of the window. The width is kept for the next visit, a
    tap that ends a drag reaches no tab, and stacked the edge gives way to the bar on top."""
    import pymupdf

    (tmp_path / "paper.tex").write_text(PAPER, encoding="utf-8")
    with pymupdf.open() as pdf:
        pdf.new_page().insert_text((72, 72), "Hello world.")
        pdf.save(tmp_path / "paper.pdf")
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(f"main: paper.tex\nport: {port}\n", encoding="utf-8")
    shared = SharedProjectServer(load_config(config_path))
    browser = None
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{port}"
        wait_for_build(shared)
        first, second = (post_json(f"{base}/comments", {"anchor": {"kind": "paper"}, "text": text})["id"]
                         for text in ("One.", "Two."))
        browser = chrome.launch()
        browser.set_window_rect(x=0, y=0, width=1500, height=1000)
        browser.navigate(base)
        wait_until(lambda: browser.execute_script('return document.querySelector(".tab-btn.active")?.dataset.tab') == "comments")
        width = 'return document.querySelector("#sidebar").getBoundingClientRect().width'
        stored = 'return Number(localStorage.getItem("texMcpSidebarWidth"))'
        assert browser.execute_script(width) == 380
        grip = browser.execute_script('''
          const box = document.querySelector("#sidebar-width-grip").getBoundingClientRect();
          return {x: Math.round(box.left + box.width / 2), y: Math.round(box.top + box.height / 2)};''')
        # The tap that ends the drag lands on no tab. It comes just after the release, as a
        # finger's does, from the page itself: a command sent after the drag may come later.
        browser.execute_script('''document.addEventListener("pointerup", () => setTimeout(() => {
            document.querySelector(".tab-btn[data-tab=sections]").click();
            window.tappedAfterDrag = true;
          }, 50), {capture: true, once: true});''')
        browser.actions("pointer", "mouse", {"pointerType": "mouse"}).pointer_move(grip["x"], grip["y"]).pointer_down() \
            .pointer_move(grip["x"] - 120, grip["y"], duration=200).pointer_up().perform()
        wait_until(lambda: browser.execute_script("return window.tappedAfterDrag === true"))
        assert browser.execute_script('return document.querySelector(".tab-btn.active").dataset.tab') == "comments"
        wait_until(lambda: browser.execute_script(stored) > 0)
        dragged = browser.execute_script(width)
        assert abs(dragged - 500) <= 2 and abs(browser.execute_script(stored) - dragged) <= 1
        assert browser.execute_script('''return [document.body.classList.contains("sidebar-resizing"),
          document.querySelector("#sidebar-width-grip").classList.contains("dragging")]''') == [False, False]
        time.sleep(0.5)
        browser.execute_script('document.querySelector(".tab-btn[data-tab=sections]").click()')
        assert browser.execute_script('return document.querySelector(".tab-btn.active").dataset.tab') == "sections"
        browser.execute_script('document.querySelector(".tab-btn[data-tab=comments]").click()')

        # The keys: a step wider or narrower, the widest and the narrowest, each kept.
        keyed = browser.execute_script('''
          const grip = document.querySelector("#sidebar-width-grip");
          const width = () => document.querySelector("#sidebar").getBoundingClientRect().width;
          grip.focus();
          return ["ArrowLeft", "ArrowRight", "ArrowRight", "Home", "End"].map((key) => {
            grip.dispatchEvent(new KeyboardEvent("keydown", {key, bubbles: true, cancelable: true}));
            return [width(), Number(localStorage.getItem("texMcpSidebarWidth"))];
          });''')
        widest = round(browser.execute_script("return innerWidth") * 0.7)
        assert [round(shown) for shown, _ in keyed] == [round(dragged) + 40, round(dragged), round(dragged) - 40, widest, 240]
        assert all(abs(shown - kept) <= 1 for shown, kept in keyed)
        browser.execute_script('document.querySelector("#sidebar-width-grip").dispatchEvent(new KeyboardEvent("keydown", {key: "ArrowLeft", bubbles: true, cancelable: true}))')
        browser.refresh()
        wait_until(lambda: browser.execute_script(width) == 280)
        # The keys the edge takes are not the comment list's: Home on it leaves the ring where it is.
        ringed = 'return document.querySelector("#comments-list .cmt.is-focused")?.dataset.commentId ?? null'
        wait_until(lambda: browser.execute_script('return document.querySelectorAll("#comments-list .cmt").length') == 2)
        browser.execute_script('const list = document.querySelector("#comments-list"); list.focus();'
                               ' for (const key of ["j", "j"]) list.dispatchEvent(new KeyboardEvent("keydown", {key, bubbles: true, cancelable: true}));')
        wait_until(lambda: browser.execute_script(ringed) == second)
        browser.execute_script('const grip = document.querySelector("#sidebar-width-grip"); grip.focus();'
                               ' grip.dispatchEvent(new KeyboardEvent("keydown", {key: "Home", bubbles: true, cancelable: true}));')
        assert browser.execute_script(ringed) == second
        # A double click on the edge gives back the page's own width and forgets the kept one.
        browser.execute_script('document.querySelector("#sidebar-width-grip").dispatchEvent(new MouseEvent("dblclick", {bubbles: true}))')
        assert [browser.execute_script(width), browser.execute_script('return localStorage.getItem("texMcpSidebarWidth")')] == [380, None]

        # Stacked, the panel sits under the Preview and the bar on its top sets its height.
        browser.set_window_rect(x=0, y=0, width=500, height=900)
        wait_until(lambda: browser.execute_script('''return [getComputedStyle(document.querySelector("#sidebar-width-grip")).display,
          getComputedStyle(document.querySelector("#sidebar-grip")).display]''') == ["none", "flex"])
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


@chrome.not_in_safari("no touch input or touch emulation in safaridriver")
@needs_browser
def test_on_a_touch_screen_the_box_written_in_stands_over_the_keyboard(tmp_path: Path) -> None:
    """A tablet's keyboard covers half the page, and the box Edit opened was under it, with nothing
    left to scroll. The box being written in stands just over the keyboard, centred, in a page of
    its own and in one framed by a page that tells it what is in sight; its buttons hold still under
    the finger; and it goes back to its card once left. Two fingers with one on the panel's edge
    zoom the page and leave the panel its size, and a long path does not widen the list."""
    import functools
    import http.server
    import threading

    import pymupdf

    (tmp_path / "paper.tex").write_text(PAPER, encoding="utf-8")
    with pymupdf.open() as pdf:
        pdf.new_page().insert_text((72, 72), "Hello world.")
        pdf.save(tmp_path / "paper.pdf")
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(f"main: paper.tex\nport: {port}\n", encoding="utf-8")
    shared = SharedProjectServer(load_config(config_path))
    base = f"http://127.0.0.1:{port}"
    host = tmp_path / "host"
    host.mkdir()
    (host / "index.html").write_text(
        f'<!doctype html><body style="margin:0"><iframe src="{base}" style="border:0;width:100vw;height:100vh"></iframe>',
        encoding="utf-8")
    web = http.server.ThreadingHTTPServer(
        ("127.0.0.1", 0), functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(host)))
    threading.Thread(target=web.serve_forever, daemon=True).start()
    browser = None
    try:
        shared.ensure()
        wait_for_build(shared)
        dough = post_json(f"{base}/comments", {"anchor": {"kind": "paper"}, "text": "How long does the dough rest?"})["id"]
        post_json(f"{base}/comments/{dough}/reply", {"text": "kitchen/recipes/sourdough/figures/" + "a_long_name_" * 8 + ".png"})
        browser = chrome.launch(touch=True)
        browser.set_window_rect(x=0, y=0, width=950, height=700)
        look = browser.execute_script
        # Where the box with the cursor stands: [its position, how far its middle is from the
        # window's, its foot, whether it holds the cursor's field and all its buttons].
        box = '''
          const box = document.activeElement.closest(".typing-box");
          if (!box) return null;
          const at = box.getBoundingClientRect();
          const inside = [...box.querySelectorAll("textarea, button")].filter((part) => part.offsetParent !== null)
            .every((part) => part.getBoundingClientRect().bottom <= at.bottom && part.getBoundingClientRect().top >= at.top);
          return [getComputedStyle(box).position, Math.round(at.left + at.width / 2 - innerWidth / 2), Math.round(at.bottom), inside];'''

        def edit():
            wait_until(lambda: look('return document.querySelectorAll("#comments-list .cmt").length') == 1)
            look('''const card = document.querySelector("#comments-list .cmt");
              if (!card.querySelector(".cmt-thread")) card.querySelector(".cmt-head").click();''')
            wait_until(lambda: look('return document.querySelector("#comments-list .cmt-edit") !== null'))
            look('document.querySelector("#comments-list .cmt-edit").click()')
            wait_until(lambda: look('return document.activeElement.classList.contains("entry-edit-input")'))

        def tap(selector):
            at = look('''const at = document.querySelector(arguments[0]).getBoundingClientRect();
              return {x: Math.round(at.left + at.width / 2), y: Math.round(at.top + at.height / 2)};''', script_args=[selector])
            browser.driver.execute_cdp_cmd("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [at]})
            browser.driver.execute_cdp_cmd("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})

        browser.navigate(base)
        edit()
        assert look('const list = document.querySelector("#comments-list"); return list.scrollWidth - list.clientWidth') == 0
        # The keyboard, as the browser tells a page of it.
        keyboard = '''Object.defineProperty(visualViewport, "height", {value: arguments[0], configurable: true});
          visualViewport.dispatchEvent(new Event("resize"));'''
        look(keyboard, script_args=[380])
        assert look(box) == ["fixed", 0, 372, True]
        look('const field = document.activeElement; field.value = "How long does it rest?"; field.dispatchEvent(new Event("input"));')
        tap(".cmt-form-submit")
        wait_until(lambda: get_json(f"{base}/comments")["comments"][0]["thread"][0]["text"] == "How long does it rest?")
        # The page has the answer a moment after the server has the words, and closes its box then.
        wait_until(lambda: look('''return document.querySelector("#comments-list .entry-edit-input") === null
          && document.querySelector("#comments-list .thread-text")?.textContent === "How long does it rest?"'''))

        # Left by the cursor, it is on its card again, with its words.
        edit()
        look('''const field = document.activeElement; field.value = "Rest?"; field.dispatchEvent(new Event("input")); field.blur();''')
        assert look('''const form = document.querySelector("#comments-list .cmt .cmt-form");
          return [getComputedStyle(form).position, form.querySelector("textarea").value];''') == ["static", "Rest?"]
        look('document.querySelector("#comments-list .cmt-form-cancel").click()')

        # The dialog of a new comment stands there too.
        look('document.querySelector("#paper-comment-btn").click()')
        wait_until(lambda: look('return document.activeElement.id') == "compose-text")
        assert look(box) == ["fixed", 0, 372, True]
        look('document.querySelector("#compose-cancel").click()')

        # Two fingers, one of them on the panel's edge.
        edge = look('''const at = document.querySelector("#sidebar-width-grip").getBoundingClientRect();
          return {x: Math.round(at.left + at.width / 2), y: 300};''')
        width = 'return document.querySelector("#sidebar").getBoundingClientRect().width'
        before = look(width)
        look('window.taken = 0; document.querySelector("#sidebar-width-grip").addEventListener("pointercancel", () => { taken += 1; });')
        touch = lambda kind, *points: browser.driver.execute_cdp_cmd("Input.dispatchTouchEvent", {
            "type": kind, "touchPoints": [{"x": x, "y": y, "id": each} for each, (x, y) in enumerate(points)]})
        touch("touchStart", (edge["x"], 300))
        touch("touchMove", (edge["x"] + 9, 300))
        touch("touchStart", (edge["x"] + 9, 300), (edge["x"] + 90, 260))
        for step in range(1, 8):
            touch("touchMove", (edge["x"] + 9 - 8 * step, 300 + 6 * step), (edge["x"] + 90 + 8 * step, 260 - 6 * step))
        touch("touchEnd")
        wait_until(lambda: look("return taken") == 1)
        assert look(width) == before
        assert look('return localStorage.getItem("texMcpSidebarWidth")') is None

        # Framed, the page reads its own window as whole, and stands where the framing page says.
        browser.navigate(f"http://127.0.0.1:{web.server_address[1]}/")
        browser.driver.switch_to.frame(browser.driver.find_element("css selector", "iframe"))
        edit()
        assert look(box)[2] == 692
        browser.driver.switch_to.default_content()
        look('''document.querySelector("iframe").contentWindow.postMessage(
          {pageSeen: {left: 0, top: 0, width: innerWidth, height: 340}}, "*");''')
        browser.driver.switch_to.frame(browser.driver.find_element("css selector", "iframe"))
        wait_until(lambda: look(box) == ["fixed", 0, 332, True])
    finally:
        if browser is not None:
            browser.quit()
        web.shutdown()
        web.server_close()
        shared.stop()


def paper_with_files(tmp_path: Path) -> SharedProjectServer:
    """A built paper with a folder of its own beside it, as the file panel lists it."""
    import pymupdf

    (tmp_path / "paper.tex").write_text(PAPER, encoding="utf-8")
    (tmp_path / "sections").mkdir()
    (tmp_path / "sections" / "intro.tex").write_text("Intro.\n", encoding="utf-8")
    with pymupdf.open() as pdf:
        pdf.new_page().insert_text((72, 72), "Hello world.")
        pdf.save(tmp_path / "paper.pdf")
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(f"main: paper.tex\nport: {available_port()}\n", encoding="utf-8")
    return SharedProjectServer(load_config(config_path))


# The boxes of the file panel, the workspace and the comment panel as [left, top, width, height],
# with whether the file panel is open.
LAYOUT_BOXES = '''const box = (selector) => {
  const r = document.querySelector(selector).getBoundingClientRect();
  return [r.left, r.top, r.width, r.height].map(Math.round);
};
return {open: document.querySelector(".layout").classList.contains("files-open"),
  pressed: document.querySelector("#files-btn").getAttribute("aria-pressed"),
  files: box("#files-panel"), workspace: box("#workspace"), sidebar: box("#sidebar")};'''
FILES_LISTED = 'return document.querySelector(\'#files-tree .files-entry[title="sections"]\') !== null'


@needs_browser
def test_the_file_panel_is_widened_by_its_right_edge_and_keeps_its_width(tmp_path: Path) -> None:
    """On a wide screen the file panel's right edge is dragged to widen it, as the comment
    panel's left edge is. The keys on the focused edge step it, Home to half the window and End
    to the narrowest, the browser keeps the width across a reload, and a double click gives back
    the usual width and forgets the kept one. Where the panel lies over the workspace, its edge
    is not offered."""
    shared = paper_with_files(tmp_path)
    browser = None
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{shared.port}"
        wait_for_build(shared)
        browser = chrome.launch()
        browser.set_window_rect(x=0, y=0, width=1500, height=1000)
        browser.navigate(base)
        browser.execute_script('document.querySelector("#files-btn").click()')
        wait_until(lambda: browser.execute_script(FILES_LISTED))
        width = 'return document.querySelector("#files-panel").getBoundingClientRect().width'
        stored = 'return Number(localStorage.getItem("texMcpFilesWidth"))'
        assert browser.execute_script(width) == 240
        grip = browser.execute_script('''
          const box = document.querySelector("#files-width-grip").getBoundingClientRect();
          return {x: Math.round(box.left + box.width / 2), y: Math.round(box.top + box.height / 2)};''')
        browser.actions("pointer", "mouse", {"pointerType": "mouse"}).pointer_move(grip["x"], grip["y"]).pointer_down() \
            .pointer_move(grip["x"] + 120, grip["y"], duration=200).pointer_up().perform()
        wait_until(lambda: browser.execute_script(stored) > 0)
        dragged = browser.execute_script(width)
        assert abs(dragged - 360) <= 3 and abs(browser.execute_script(stored) - dragged) <= 1
        assert browser.execute_script('''return [document.body.classList.contains("sidebar-resizing"),
          document.querySelector("#files-width-grip").classList.contains("dragging")]''') == [False, False]
        # The workspace beside it narrows by as much.
        assert abs(browser.execute_script('return document.querySelector("#workspace").getBoundingClientRect().left')
                   - browser.execute_script('return document.querySelector("#files-panel").getBoundingClientRect().right')) <= 2

        keyed = browser.execute_script('''
          const grip = document.querySelector("#files-width-grip");
          const width = () => document.querySelector("#files-panel").getBoundingClientRect().width;
          grip.focus();
          return ["ArrowRight", "ArrowLeft", "ArrowLeft", "Home", "End", "ArrowRight"].map((key) => {
            grip.dispatchEvent(new KeyboardEvent("keydown", {key, bubbles: true, cancelable: true}));
            return [width(), Number(localStorage.getItem("texMcpFilesWidth"))];
          });''')
        widest = round(browser.execute_script("return innerWidth") * 0.5)
        assert [round(shown) for shown, _ in keyed] == [round(dragged) + 40, round(dragged), round(dragged) - 40, widest, 160, 200]
        assert all(abs(shown - kept) <= 1 for shown, kept in keyed)
        browser.refresh()
        wait_until(lambda: browser.execute_script(FILES_LISTED))
        wait_until(lambda: browser.execute_script(width) == 200)
        browser.execute_script('document.querySelector("#files-width-grip").dispatchEvent(new MouseEvent("dblclick", {bubbles: true}))')
        assert [browser.execute_script(width), browser.execute_script('return localStorage.getItem("texMcpFilesWidth")')] == [240, None]

        browser.set_window_rect(x=0, y=0, width=900, height=1000)
        wait_until(lambda: browser.execute_script(
            'return getComputedStyle(document.querySelector("#files-width-grip")).display') == "none")
        browser.assert_quiet_console()
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


@needs_browser
def test_the_folder_button_opens_the_files_beside_the_workspace_and_the_comments_keep_their_width(
        tmp_path: Path) -> None:
    """On a wide screen the folder button in the top bar opens the paper's files as a column at
    the left. The workspace gives up the room, the Preview fits its narrower pane and Split's grip
    still parts the panes, while the comment panel keeps the width it was given and the edge that
    sets it. The button closes the column and gives the workspace its room back."""
    shared = paper_with_files(tmp_path)
    browser = None
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{shared.port}"
        wait_for_build(shared)
        browser = chrome.launch()
        browser.set_window_rect(x=0, y=0, width=1500, height=1000)
        browser.navigate(base)
        browser.execute_script('localStorage.setItem("texMcpSidebarWidth", "500")')
        browser.refresh()
        wait_until(lambda: browser.execute_script(LAYOUT_BOXES)["sidebar"][2] == 500)
        closed = browser.execute_script(LAYOUT_BOXES)
        assert closed["open"] is False and closed["pressed"] == "false" and closed["files"][2] == 0
        assert closed["workspace"][:3] == [0, closed["workspace"][1], 1000]

        browser.execute_script('document.querySelector("#files-btn").click()')
        wait_until(lambda: browser.execute_script(FILES_LISTED))
        opened = browser.execute_script(LAYOUT_BOXES)
        assert opened["open"] is True and opened["pressed"] == "true"
        assert opened["files"][0] == 0 and opened["files"][2] == 240
        assert opened["workspace"][0] == 240 and opened["workspace"][2] == 760
        assert opened["sidebar"] == closed["sidebar"]
        assert browser.execute_script(
            'return getComputedStyle(document.querySelector("#sidebar-width-grip")).display') != "none"
        # The Preview's page fits the narrower pane.
        needs_page_image(browser)
        wait_until(lambda: browser.execute_script(f'''{PREVIEW_PAGE}
          const pane = document.querySelector("#pdf-pane").getBoundingClientRect();
          return rect !== undefined && rect.left >= pane.left - 1 && rect.right <= pane.right + 1;'''))

        # Split's grip parts the Preview and the Source within the workspace.
        browser.execute_script('document.querySelector("[data-view=split]").click()')
        wait_until(lambda: browser.execute_script(
            'return getComputedStyle(document.querySelector("#source-pane")).display') != "none")
        grip = browser.execute_script('''
          const r = document.querySelector("#split-grip").getBoundingClientRect();
          return {x: r.x + r.width / 2, y: r.y + r.height / 2,
            before: document.querySelector("#pdf-pane").getBoundingClientRect().width};''')
        browser.actions("pointer", "mouse", {"pointerType": "mouse"}) \
            .pointer_move(round(grip["x"]), round(grip["y"])).pointer_down() \
            .pointer_move(round(grip["x"] - 100), round(grip["y"]), duration=300).pointer_up().perform()
        wait_until(lambda: browser.execute_script(
            'return document.querySelector("#pdf-pane").getBoundingClientRect().width') < grip["before"] - 80)
        assert round(browser.execute_script('return document.querySelector("#pdf-pane").getBoundingClientRect().left')) == 240

        # The comment panel's edge still sets its width, and the workspace gives the room.
        browser.execute_script('document.querySelector("#sidebar-width-grip").dispatchEvent('
                               'new KeyboardEvent("keydown", {key: "ArrowLeft", bubbles: true, cancelable: true}))')
        widened = browser.execute_script(LAYOUT_BOXES)
        assert widened["sidebar"][2] == 540 and widened["files"][2] == 240 and widened["workspace"][2] == 720

        browser.execute_script('document.querySelector("#files-btn").click()')
        wait_until(lambda: browser.execute_script(LAYOUT_BOXES)["files"][2] == 0)
        again = browser.execute_script(LAYOUT_BOXES)
        assert again["open"] is False and again["pressed"] == "false"
        assert again["workspace"][0] == 0 and again["workspace"][2] == 960 and again["sidebar"][2] == 540
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


@needs_browser
def test_on_a_narrow_or_upright_screen_the_files_lie_over_the_workspace_and_go_once_a_file_is_chosen(
        tmp_path: Path) -> None:
    """Where the workspace stacks its panes, the open file panel lies over the workspace's left
    side and takes no room: at 900px wide the comment panel stays beside the workspace, and on a
    phone under it, each where it is with the panel closed. On a phone the panel comes back over
    the workspace after a reload, and choosing a file opens it and closes the panel."""
    shared = paper_with_files(tmp_path)
    browser = None
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{shared.port}"
        wait_for_build(shared)
        browser = chrome.launch()
        browser.set_window_rect(x=0, y=0, width=1500, height=1000)
        browser.navigate(base)
        browser.execute_script('document.querySelector("#files-btn").click()')
        wait_until(lambda: browser.execute_script(FILES_LISTED))

        def toggled():
            """The boxes with the panel open, and with it closed by the button and opened again."""
            opened = browser.execute_script(LAYOUT_BOXES)
            browser.execute_script('document.querySelector("#files-btn").click()')
            closed = browser.execute_script(LAYOUT_BOXES)
            browser.execute_script('document.querySelector("#files-btn").click()')
            assert browser.execute_script(LAYOUT_BOXES) == opened
            return opened, closed

        def over_workspace(opened):
            """The panel's box is the left of the workspace's, as tall as it, and drawn on top."""
            files, workspace = opened["files"], opened["workspace"]
            assert opened["open"] is True and files[2] == 240
            assert [files[0], files[1], files[3]] == [workspace[0], workspace[1], workspace[3]]
            assert browser.execute_script('''const r = document.querySelector("#files-panel").getBoundingClientRect();
              return document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2).closest("#files-panel") !== null''')

        # 900px wide: the panes stack, and the comment panel stays beside them.
        browser.set_window_rect(x=0, y=0, width=900, height=700)
        wait_until(lambda: browser.execute_script(LAYOUT_BOXES)["workspace"][0] == 0)
        opened, closed = toggled()
        over_workspace(opened)
        assert opened["workspace"] == closed["workspace"] and opened["sidebar"] == closed["sidebar"]
        assert opened["sidebar"][0] == opened["workspace"][2]

        # A phone: the comment panel goes under the workspace, both the window's width.
        browser.set_window_rect(x=0, y=0, width=500, height=900)
        wait_until(lambda: browser.execute_script(LAYOUT_BOXES)["sidebar"][0] == 0)
        opened, closed = toggled()
        over_workspace(opened)
        assert opened["workspace"] == closed["workspace"] and opened["sidebar"] == closed["sidebar"]
        assert opened["workspace"][2] == opened["sidebar"][2] == browser.execute_script("return innerWidth")
        assert opened["sidebar"][1] >= opened["workspace"][1] + opened["workspace"][3]

        browser.refresh()
        wait_until(lambda: browser.execute_script(FILES_LISTED))
        wait_until(lambda: browser.execute_script(LAYOUT_BOXES) == opened)
        over_workspace(browser.execute_script(LAYOUT_BOXES))

        browser.execute_script('document.querySelector(\'#files-tree .files-entry[title="paper.tex"]\').click()')
        wait_until(lambda: browser.execute_script('''
          const page = window.wrappedJSObject || window;
          return page.ace?.edit("source-editor").getValue().includes("Hello world.");'''))
        chosen = browser.execute_script(LAYOUT_BOXES)
        assert chosen["open"] is False and chosen["pressed"] == "false" and chosen["files"][2] == 0
        assert chosen["workspace"] == closed["workspace"] and chosen["sidebar"] == closed["sidebar"]
        assert browser.execute_script('return localStorage.getItem("texMcpFilesPanel")') == "0"
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


@needs_browser
def test_a_picture_chosen_in_the_files_shows_over_the_page_with_a_close_that_can_be_read(tmp_path: Path) -> None:
    """A picture chosen in the file panel shows over the page, its path under it beside Close.
    Close is drawn as the page's buttons are, its words readable on its ground, and takes the
    picture away."""
    shared = paper_with_files(tmp_path)
    (tmp_path / "sections" / "plot.png").write_bytes(bytes.fromhex(
        "89504e470d0a1a0a0000000d4948445200000002000000020802000000fdd49a73000000164944415478"
        "9c63f8cfc0f01f0c81346030303000002f1e03fd65bee4ed0000000049454e44ae426082"))
    browser = None
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{shared.port}"
        wait_for_build(shared)
        browser = chrome.launch()
        browser.navigate(base)
        browser.execute_script('localStorage.setItem("texMcpFilesOpen", JSON.stringify(["sections"]))')
        browser.refresh()
        browser.execute_script('document.querySelector("#files-btn").click()')
        wait_until(lambda: browser.execute_script(
            'return document.querySelector(\'#files-tree .files-entry[title="sections/plot.png"]\') !== null'))
        browser.execute_script('document.querySelector(\'#files-tree .files-entry[title="sections/plot.png"]\').click()')
        wait_until(lambda: browser.execute_script(
            'const image = document.querySelector(".files-preview img");'
            'return image !== null && image.complete && image.naturalWidth === 2'))
        # The contrast of its words on its ground, as WCAG reckons it.
        contrast = browser.execute_script('''const s = getComputedStyle(document.querySelector(".files-preview-close"));
          const light = (colour) => {
            const [r, g, b] = colour.match(/[\\d.]+/g).slice(0, 3).map((v) => {
              const c = Number(v) / 255;
              return c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
            });
            return 0.2126 * r + 0.7152 * g + 0.0722 * b;
          };
          const [a, b] = [light(s.color), light(s.backgroundColor)].sort((x, y) => y - x);
          return (a + 0.05) / (b + 0.05);''')
        assert contrast >= 4.5
        browser.execute_script('document.querySelector(".files-preview-close").click()')
        assert browser.execute_script('return document.querySelector(".files-preview")') is None
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


def paper_with_files_and_a_language(tmp_path: Path) -> SharedProjectServer:
    """The paper of paper_with_files with a translation language set, and nothing to translate
    with."""
    paper_with_files(tmp_path)
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(config_path.read_text(encoding="utf-8") + "translation:\n  language: Korean\n",
                           encoding="utf-8")
    return SharedProjectServer(load_config(config_path))


# The picture of the panes in Settings as the reader sees it: its boxes column by column from
# the left, each column's from the top, the box the keys are on, and whether the picture and the
# four places of the translation show.
PICTURE = '''const boxes = [...document.querySelectorAll("#layout-arrange .arrange-box")].map((box) => {
  const r = box.getBoundingClientRect();
  return {pane: box.dataset.pane, left: Math.round(r.left), top: Math.round(r.top)};
}).sort((a, b) => a.left - b.left || a.top - b.top);
const columns = [];
for (const box of boxes) {
  const column = columns.find((other) => other.left === box.left);
  if (column) column.panes.push(box.pane);
  else columns.push({left: box.left, panes: [box.pane]});
}
return {columns: columns.map((column) => column.panes), focus: document.activeElement.dataset.pane ?? null,
  picture: document.querySelector("#layout-arrange").getClientRects().length > 0,
  places: document.querySelector("[data-place-choice]").getClientRects().length > 0};'''
# The panes on the page as [left, top, width, height], those that show, by name.
PANES = '''const out = {};
for (const [name, selector] of [["files", "#files-panel"], ["preview", "#pdf-pane"], ["source", "#source-pane"],
                                ["translation", "#translation-pane"], ["comments", "#sidebar"]]) {
  const r = document.querySelector(selector).getBoundingClientRect();
  if (r.width > 0 && r.height > 0) out[name] = [r.left, r.top, r.width, r.height].map(Math.round);
}
return out;'''
# What an arrangement writes on the page: the layout's class and grid, the grips it adds, and
# the grid areas on the panes, which the page's own layout leaves to its stylesheet.
TRACES = '''const layout = document.querySelector(".layout");
return {arranged: layout.classList.contains("arranged"),
  grid: [layout.style.gridTemplateColumns, layout.style.gridTemplateRows, layout.style.gridTemplateAreas],
  grips: document.querySelectorAll(".arranged-grip").length,
  areas: [...document.querySelectorAll("#files-panel, #sidebar, #workspace > *")].map((pane) => pane.style.gridArea)};'''
NO_TRACES = {"arranged": False, "grid": ["", "", ""], "grips": 0, "areas": [""] * 7}


def open_settings(browser) -> None:
    browser.execute_script('document.querySelector("#settings-btn").click()')
    wait_until(lambda: browser.execute_script('return document.querySelector("#settings-dialog").open'))


def show_split(browser) -> None:
    browser.execute_script('document.querySelector("[data-view=split]").click()')
    wait_until(lambda: "source" in browser.execute_script(PANES))


def press_on_box(browser, pane: str, *keys: str) -> None:
    """The keys pressed on the picture's box of *pane*, focused first. A box takes the focus
    only once Settings shows the picture, which a window just widened shows a frame later."""
    wait_until(lambda: browser.execute_script('''const box = document.querySelector(
        `#layout-arrange [data-pane="${arguments[0]}"]`);
      box.focus();
      return document.activeElement === box;''', script_args=[pane]))
    press(browser, *keys)


@needs_browser
def test_a_box_moved_in_the_layout_picture_arranges_the_panes_and_stays_after_a_reload(tmp_path: Path) -> None:
    """On a wide screen Settings draws the panes as boxes in columns, as Split lays them out,
    beside the four places of the translation. The Comments box dragged onto the lower half of
    the Source box stacks the comment panel under the Source on the page, and the four places
    leave Settings. The grip between the two shares their room by the keys, the arrangement and
    its shares stay after a reload, and the comment panel's own button and the Files button still
    take their panes away and bring them back. The Preview's page fits its pane once more."""
    shared = paper_with_files_and_a_language(tmp_path)
    browser = None
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{shared.port}"
        wait_for_build(shared)
        browser = chrome.launch()
        browser.set_window_rect(x=0, y=0, width=1500, height=1000)
        browser.navigate(base)
        show_split(browser)
        open_settings(browser)
        # The translation's box comes once the page has the translation's state.
        picture = wait_until(lambda: (lambda now: now if len(now["columns"]) == 4
                                      and "translation" in sum(now["columns"], []) else False)(
            browser.execute_script(PICTURE)))
        assert picture["columns"] == [["files"], ["preview", "translation"], ["source"], ["comments"]]
        assert picture["picture"] is True and picture["places"] is True

        boxes = browser.execute_script('''const box = (pane) => document.querySelector(
            `#layout-arrange [data-pane="${pane}"]`).getBoundingClientRect();
          const from = box("comments"), to = box("source");
          return [from.x + from.width / 2, from.y + from.height / 2, to.x + to.width / 2, to.y + to.height * 0.8];''')
        browser.actions("pointer", "mouse", {"pointerType": "mouse"}) \
            .pointer_move(boxes[0], boxes[1]).pause(50).pointer_down().pause(50) \
            .pointer_move(boxes[2], boxes[3], duration=300).pause(50).pointer_up().perform()
        picture = wait_until(lambda: (lambda now: now if len(now["columns"]) == 3 else False)(
            browser.execute_script(PICTURE)))
        assert picture["columns"] == [["files"], ["preview", "translation"], ["source", "comments"]]
        assert picture["picture"] is True and picture["places"] is False
        browser.execute_script('document.querySelector("#settings-dialog").close()')

        panes = browser.execute_script(PANES)
        assert set(panes) == {"preview", "source", "comments"}
        assert panes["preview"][0] == 0 and panes["source"][0] > panes["preview"][2]
        assert panes["comments"][0] == panes["source"][0] and panes["comments"][2] == panes["source"][2]
        assert panes["comments"][1] > panes["source"][1] + panes["source"][3]
        assert browser.execute_script(TRACES)["arranged"] is True
        browser.refresh()
        wait_until(lambda: browser.execute_script(PANES) == panes)

        # The grip between the Source and the comment panel moves up by a key.
        browser.execute_script('document.querySelector(\'.arranged-grip[aria-orientation="horizontal"]\').dispatchEvent('
                               'new KeyboardEvent("keydown", {key: "ArrowUp", bubbles: true, cancelable: true}))')
        moved = wait_until(lambda: (lambda now: now if now["source"][3] < panes["source"][3] - 20 else False)(
            browser.execute_script(PANES)))
        assert moved["comments"][3] > panes["comments"][3] + 20

        browser.refresh()
        wait_until(lambda: browser.execute_script(PANES) == moved)

        # The comment panel's button and the Files button take their panes away and bring them back.
        browser.execute_script('document.querySelector("#sidebar-toggle-btn").click()')
        hidden = wait_until(lambda: (lambda now: now if "comments" not in now else False)(browser.execute_script(PANES)))
        assert hidden["source"][3] == hidden["preview"][3]
        browser.execute_script('document.querySelector("#sidebar-toggle-btn").click()')
        wait_until(lambda: browser.execute_script(PANES) == moved)
        browser.execute_script('document.querySelector("#files-btn").click()')
        wait_until(lambda: browser.execute_script(FILES_LISTED))
        opened = browser.execute_script(PANES)
        assert opened["files"][0] == 0 and opened["preview"][0] > opened["files"][2]
        assert opened["comments"][0] == opened["source"][0]

        needs_page_image(browser)
        wait_until(lambda: browser.execute_script(f'''{PREVIEW_PAGE}
          const pane = document.querySelector("#pdf-pane").getBoundingClientRect();
          return rect !== undefined && rect.left >= pane.left - 1 && rect.right <= pane.right + 1;'''))
        browser.assert_quiet_console()
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


@needs_browser
def test_reset_gives_back_the_pages_own_layout_and_the_comment_panels_kept_width(tmp_path: Path) -> None:
    """A box moved in the picture lays the panes out anew, and the comment panel takes a column's
    share instead of its kept width. Reset forgets the arrangement: the page is laid out as one
    never arranged, the comment panel as wide as it was kept, the Reset button off and the
    picture as Split lays the panes out, and so after a reload."""
    shared = paper_with_files(tmp_path)
    browser = None
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{shared.port}"
        wait_for_build(shared)
        browser = chrome.launch()
        browser.set_window_rect(x=0, y=0, width=1500, height=1000)
        browser.navigate(base)
        browser.execute_script('localStorage.setItem("texMcpSidebarWidth", "500")')
        browser.refresh()
        show_split(browser)
        browser.execute_script('document.querySelector("#files-btn").click()')
        wait_until(lambda: browser.execute_script(FILES_LISTED))
        own = wait_until(lambda: (lambda now: now if now["sidebar"][2] == 500 and now["files"][2] == 240 else False)(
            browser.execute_script(LAYOUT_BOXES)))
        own_panes = browser.execute_script(PANES)

        open_settings(browser)
        assert browser.execute_script('return document.querySelector("#arrange-reset-btn").disabled') is True
        press_on_box(browser, "comments", ARROW_LEFT)
        wait_until(lambda: browser.execute_script(PICTURE)["columns"] == [["files"], ["preview"], ["source", "comments"]])
        arranged = wait_until(lambda: (lambda now: now if now["comments"][1] > now["source"][1] else False)(
            browser.execute_script(PANES)))
        assert arranged["comments"][2] != 500

        browser.execute_script('document.querySelector("#arrange-reset-btn").click()')
        wait_until(lambda: browser.execute_script(LAYOUT_BOXES) == own)
        assert browser.execute_script(PANES) == own_panes
        assert browser.execute_script(TRACES) == NO_TRACES
        assert browser.execute_script('return [document.querySelector("#arrange-reset-btn").disabled,'
                                      ' localStorage.getItem("texMcpArrangement")]') == [True, None]
        assert browser.execute_script(PICTURE)["columns"] == [["files"], ["preview"], ["source"], ["comments"]]
        browser.execute_script('document.querySelector("#settings-dialog").close()')

        browser.refresh()
        wait_until(lambda: browser.execute_script(FILES_LISTED))
        wait_until(lambda: browser.execute_script(LAYOUT_BOXES) == own)
        assert browser.execute_script(TRACES) == NO_TRACES
        browser.assert_quiet_console()
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


@needs_browser
def test_a_narrow_or_upright_window_lays_the_page_out_as_before_and_a_wide_one_brings_the_arrangement_back(
        tmp_path: Path) -> None:
    """The arrangement applies only on a wide screen in landscape, where the Files panel is a
    column. Narrowed to 900px, upright at 960px wide, or on a phone, a page with a kept
    arrangement is laid out as one never arranged, with the Files panel over the workspace, and
    nothing of the arrangement is left on it. Wide again, the arrangement comes back."""
    shared = paper_with_files(tmp_path)
    browser = None
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{shared.port}"
        wait_for_build(shared)
        browser = chrome.launch()
        browser.set_window_rect(x=0, y=0, width=1500, height=1000)
        browser.navigate(base)
        show_split(browser)
        browser.execute_script('document.querySelector("#files-btn").click()')
        wait_until(lambda: browser.execute_script(FILES_LISTED))

        # The page never arranged, narrow, upright and on a phone: the comment panel beside the
        # workspace and Split's panes stacked, then the comment panel under the workspace and the
        # panes side by side, then both under each other, and the Files panel over the workspace
        # each time.
        sizes = {(900, 700): lambda boxes, panes: boxes["sidebar"][0] == boxes["workspace"][2]
                 and panes["source"][1] > panes["preview"][1],
                 (960, 1000): lambda boxes, panes: boxes["sidebar"][0] == 0
                 and panes["source"][0] > panes["preview"][0],
                 (500, 900): lambda boxes, panes: boxes["sidebar"][0] == 0
                 and panes["source"][1] > panes["preview"][1]}
        own = {}
        for (width, height), laid_out in sizes.items():
            browser.set_window_rect(x=0, y=0, width=width, height=height)
            own[width, height] = wait_until(lambda: (lambda now: now if laid_out(*now) else False)(
                (browser.execute_script(LAYOUT_BOXES), browser.execute_script(PANES))))
            boxes = own[width, height][0]
            assert boxes["files"][:2] == boxes["workspace"][:2] and boxes["files"][2] == 240

        browser.set_window_rect(x=0, y=0, width=1500, height=1000)
        open_settings(browser)
        press_on_box(browser, "comments", ARROW_LEFT)
        browser.execute_script('document.querySelector("#settings-dialog").close()')
        arranged = wait_until(lambda: (lambda now: now if now["comments"][1] > now["source"][1] else False)(
            browser.execute_script(PANES)))
        traces = browser.execute_script(TRACES)
        assert traces["arranged"] is True and traces["grips"] == 3

        for (width, height), laid_out in own.items():
            browser.set_window_rect(x=0, y=0, width=width, height=height)
            wait_until(lambda: (browser.execute_script(LAYOUT_BOXES), browser.execute_script(PANES)) == laid_out)
            assert browser.execute_script(TRACES) == NO_TRACES
            browser.set_window_rect(x=0, y=0, width=1500, height=1000)
            wait_until(lambda: browser.execute_script(PANES) == arranged)
            assert browser.execute_script(TRACES) == traces
        browser.assert_quiet_console()
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


@needs_browser
def test_the_layout_picture_is_in_settings_without_a_translation_language(tmp_path: Path) -> None:
    """With no translation language, Settings on a wide screen still draws the panes, with no
    Translation box among them, offers no place for the translation, and its last heading is
    still the editor's cursor. Upright, the picture leaves Settings, and comes back in landscape."""
    shared = paper_with_files(tmp_path)
    browser = None
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{shared.port}"
        wait_for_build(shared)
        browser = chrome.launch()
        browser.set_window_rect(x=0, y=0, width=1500, height=1000)
        browser.navigate(base)
        open_settings(browser)
        picture = wait_until(lambda: (lambda now: now if now["columns"] else False)(browser.execute_script(PICTURE)))
        assert picture["columns"] == [["files"], ["preview"], ["source"], ["comments"]]
        assert picture["picture"] is True and picture["places"] is False
        assert browser.execute_script('return [...document.querySelectorAll("#settings-form h4")]'
                                      '.filter((h) => h.getClientRects().length).map((h) => h.textContent)') \
            == ["Overleaf", "Layout", "Theme", "Text size of the top bar, panels and dialogs", "Send a comment with",
                "Shortcut letters on a comment's buttons", "Editor cursor position"] \
            + ["Share"] * sys.platform.startswith("linux")
        browser.set_window_rect(x=0, y=0, width=960, height=1000)
        wait_until(lambda: browser.execute_script(PICTURE)["picture"] is False)
        assert browser.execute_script(TRACES) == NO_TRACES
        browser.set_window_rect(x=0, y=0, width=1500, height=1000)
        wait_until(lambda: browser.execute_script(PICTURE)["picture"] is True)
        browser.assert_quiet_console()
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


# Each button's icon off its button's middle, and each tab's room above its words less the room
# below them, in pixels, for those that show.
OFF_MIDDLE = '''const off = {};
for (const button of document.querySelectorAll(".topbar button, .source-toolbar button")) {
  const icon = [...button.querySelectorAll("svg")].find((svg) => svg.getClientRects().length);
  if (!icon || !button.getClientRects().length) continue;
  const b = button.getBoundingClientRect(), i = icon.getBoundingClientRect();
  off[button.id] = Math.round(i.top + i.height / 2 - (b.top + b.height / 2));
}
for (const tab of document.querySelectorAll(".view-tab, .tab-btn, #help-tabs [role=tab]")) {
  const s = getComputedStyle(tab), px = (name) => parseFloat(s[name]);
  off[tab.id || tab.dataset.view || tab.dataset.tab || tab.textContent.trim()] =
    px("borderTopWidth") + px("paddingTop") - px("borderBottomWidth") - px("paddingBottom");
}
return off;'''
# The editor's bar: the file it shows, the status's distance from the file's end, whether the
# buttons share one row, and whether the file or the status is cut short.
SOURCE_BAR = '''const file = document.querySelector("#source-file"), status = document.querySelector("#source-status");
const tops = [...document.querySelectorAll(".source-toolbar > button, .source-toolbar > .more > button")]
  .filter((b) => b.getClientRects().length).map((b) => Math.round(b.getBoundingClientRect().top));
return {file: file.textContent, gap: Math.round(status.getBoundingClientRect().left - file.getBoundingClientRect().right),
  row: new Set(tops).size === 1, cut: [file, status].some((node) => node.scrollWidth > node.clientWidth)};'''

# Each box of the layout picture: its pane, whether its name starts inside it, and how a name
# too long for it ends.
NAMES_IN_BOXES = '''return [...document.querySelectorAll("#layout-arrange .arrange-box")].map((box) => {
  const range = document.createRange();
  range.selectNodeContents(box);
  const label = box.querySelector("span") ?? box;
  return [box.dataset.pane, range.getBoundingClientRect().left >= box.getBoundingClientRect().left + 1,
    getComputedStyle(label).textOverflow];
});'''


@needs_browser
def test_the_bars_keep_icons_and_words_in_the_middle_and_the_editor_names_its_file(tmp_path: Path) -> None:
    """The top bar starts with the folder button and the main file. Every icon sits in the
    middle of its button, and the tabs have as much room above their words as below. The
    editor's bar names the file open, which the file panel chooses, with the status right after
    it, and in an editor narrowed by the file panel both end in an ellipsis before a button
    leaves the row. The file panel's words take the page's sizes, as Settings scales them, and
    its search and the translation's lists are drawn as the comment panel's fields. Settings
    draws the layout picture as wide as the form, every pane's name whole, and Reset dimmed
    while there is nothing to reset."""
    shared = paper_with_files_and_a_language(tmp_path)
    browser = None
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{shared.port}"
        wait_for_build(shared)
        browser = chrome.launch()
        browser.set_window_rect(x=0, y=0, width=1500, height=1000)
        browser.navigate(base)
        show_split(browser)
        wait_until(lambda: browser.execute_script('return document.querySelector("#source-file").textContent') == "paper.tex")
        assert browser.execute_script('return [...document.querySelector(".topbar").children]'
                                      '.slice(0, 2).map((node) => node.id)') == ["files-btn", "main-file"]
        assert browser.execute_script('return document.querySelector(".topbar h1")') is None
        browser.execute_script('document.querySelector("#help-btn").click()')
        wait_until(lambda: browser.execute_script('return document.querySelector("#help-dialog")?.open === true'))
        off = browser.execute_script(OFF_MIDDLE)
        assert {"files-btn", "settings-btn", "source-comment-btn", "pdf", "split"} <= set(off)
        assert len([name for name in off if name.startswith("help-tab-")]) > 1
        assert {name: value for name, value in off.items() if value} == {}
        browser.execute_script('document.querySelector("#help-dialog").close()')

        bar = browser.execute_script(SOURCE_BAR)
        assert bar["file"] == "paper.tex" and 0 <= bar["gap"] <= 12 and bar["row"] and not bar["cut"]
        browser.execute_script('document.querySelector("#files-btn").click()')
        wait_until(lambda: browser.execute_script(FILES_LISTED))
        # The file panel's words take the page's sizes, which Settings scales: the names that of
        # the comments' search, the sizes that of the tabs in the top bar.
        sizes = '''const size = (selector) => parseFloat(getComputedStyle(document.querySelector(selector)).fontSize);
          return [".files-entry", ".files-head b", ".files-search input", ".comment-search", ".files-size", ".files-count",
            ".topbar .view-tab"].map(size);'''
        for scale in ("1", "1.3"):
            browser.execute_script(f'document.documentElement.style.setProperty("--text-scale", "{scale}")')
            name, head, search, comments, size, count, tab = browser.execute_script(sizes)
            assert name == head == search == comments and size == count == tab and tab > 11
        browser.execute_script('document.documentElement.style.removeProperty("--text-scale")')
        # The file panel's search is drawn as the comment panel's search, and the translation's
        # lists as its list. Safari draws a list in the system's own look and says so in its
        # style, so a list is held to a list.
        looks = browser.execute_script('''const look = (selector) => {
            const s = getComputedStyle(document.querySelector(selector));
            return [s.borderTopWidth, s.borderTopStyle, s.borderTopColor, s.borderTopLeftRadius].join(" ");
          };
          return [["#files-search", "#comment-search"], ["#translation-file", "#translation-model", "#comment-filter"]]
            .map((kind) => kind.map(look));''')
        assert [len(set(kind)) for kind in looks] == [1, 1], looks
        browser.execute_script('document.querySelector(\'#files-tree .files-entry[title="sections"]\').click()')
        wait_until(lambda: browser.execute_script(
            'return document.querySelector(\'#files-tree .files-entry[title="sections/intro.tex"]\') !== null'))
        browser.execute_script('document.querySelector(\'#files-tree .files-entry[title="sections/intro.tex"]\').click()')
        wait_until(lambda: browser.execute_script(SOURCE_BAR)["file"] == "sections/intro.tex")
        browser.set_window_rect(x=0, y=0, width=1280, height=1000)
        wait_until(lambda: browser.execute_script(SOURCE_BAR)["cut"])
        assert browser.execute_script(SOURCE_BAR)["row"]

        browser.set_window_rect(x=0, y=0, width=1500, height=1000)
        open_settings(browser)
        wait_until(lambda: browser.execute_script(PICTURE)["picture"] is True)
        assert browser.execute_script('''
          const frame = document.querySelector("#layout-arrange").getBoundingClientRect();
          const hint = document.querySelector("#layout-hint").getBoundingClientRect();
          return [Math.round(frame.left - hint.left), Math.round(frame.right - hint.right)];''') == [0, 0]
        assert browser.execute_script(NAMES_IN_BOXES) == [
            [pane, True, "ellipsis"] for pane in ("files", "preview", "translation", "source", "comments")]
        assert browser.execute_script('''const reset = document.querySelector("#arrange-reset-btn");
          return [reset.disabled, getComputedStyle(reset).opacity];''') == [True, "0.5"]
        # A column narrowed below its pane's name ends the name in an ellipsis.
        browser.execute_script('localStorage.setItem("texMcpArrangement", JSON.stringify(arguments[0]))', script_args=[[
            {"panes": ["files"], "width": 0.14, "heights": [1]},
            {"panes": ["preview", "translation"], "width": 0.4, "heights": [0.64, 0.36]},
            {"panes": ["source"], "width": 0.36, "heights": [1]},
            {"panes": ["comments"], "width": 0.1, "heights": [1]}]])
        browser.navigate(base)
        open_settings(browser)
        wait_until(lambda: browser.execute_script(PICTURE)["picture"] is True)
        assert browser.execute_script('const name = document.querySelector(\'#layout-arrange [data-pane="comments"] span\');'
                                      ' return name.scrollWidth > name.clientWidth')
        assert browser.execute_script(NAMES_IN_BOXES)[-1] == ["comments", True, "ellipsis"]
        browser.assert_quiet_console()
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


@needs_browser
def test_the_arrow_keys_move_a_focused_box_in_the_layout_picture(tmp_path: Path) -> None:
    """The hint under the picture says what the arrow keys do. Up and down move the focused box
    within its stack, left and right to the bottom of the next column, or at the edge into a
    column of its own, and the box keeps the keys. A key that cannot move the box keeps nothing,
    and the page stays as it was."""
    shared = paper_with_files_and_a_language(tmp_path)
    browser = None
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{shared.port}"
        wait_for_build(shared)
        browser = chrome.launch()
        browser.set_window_rect(x=0, y=0, width=1500, height=1000)
        browser.navigate(base)
        open_settings(browser)
        assert "The arrow keys move a focused box between columns and up or down its stack." in \
            browser.execute_script('return document.querySelector("#layout-hint").textContent')
        wait_until(lambda: browser.execute_script(PICTURE)["columns"]
                   == [["files"], ["preview", "translation"], ["source"], ["comments"]])

        press_on_box(browser, "preview", ARROW_UP)
        press_on_box(browser, "files", ARROW_LEFT)
        assert browser.execute_script(PICTURE)["columns"] == [["files"], ["preview", "translation"], ["source"], ["comments"]]
        assert browser.execute_script('return localStorage.getItem("texMcpArrangement")') is None
        assert browser.execute_script(TRACES) == NO_TRACES

        steps = [
            ("translation", ARROW_UP, [["files"], ["translation", "preview"], ["source"], ["comments"]]),
            ("translation", ARROW_DOWN, [["files"], ["preview", "translation"], ["source"], ["comments"]]),
            ("translation", ARROW_RIGHT, [["files"], ["preview"], ["source", "translation"], ["comments"]]),
            ("translation", ARROW_RIGHT, [["files"], ["preview"], ["source"], ["comments", "translation"]]),
            ("translation", ARROW_RIGHT, [["files"], ["preview"], ["source"], ["comments"], ["translation"]]),
            ("translation", ARROW_RIGHT, [["files"], ["preview"], ["source"], ["comments"], ["translation"]]),
            ("source", ARROW_LEFT, [["files"], ["preview", "source"], ["comments"], ["translation"]]),
            ("source", ARROW_LEFT, [["files", "source"], ["preview"], ["comments"], ["translation"]]),
            ("source", ARROW_LEFT, [["source"], ["files"], ["preview"], ["comments"], ["translation"]]),
        ]
        for pane, key, columns in steps:
            if browser.execute_script(PICTURE)["focus"] == pane:
                press(browser, key)
            else:
                press_on_box(browser, pane, key)
            assert browser.execute_script(PICTURE) == {"columns": columns, "focus": pane, "picture": True, "places": False}
        assert browser.execute_script('return document.activeElement.getAttribute("aria-label")') == "Source, column 1 of 5"
        assert browser.execute_script(TRACES)["arranged"] is True
        browser.assert_quiet_console()
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


@needs_browser
def test_settings_offers_the_four_places_on_a_narrow_screen_and_the_picture_on_a_wide_one(tmp_path: Path) -> None:
    """On a wide screen Settings shows the picture, and the four places of the translation too
    while the page keeps its own layout. Once a box is moved only the picture shows. On a narrow
    screen only the four places show, the kept one marked, and they still place the translation
    in the stacked Split there, in place of the Source too. Wide again, the picture alone shows
    and the panes are arranged as before, the Source among them, so a file opened from the Files
    panel opens beside the Preview in Split. Reset brings back the four places."""
    shared = paper_with_files_and_a_language(tmp_path)
    browser = None
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{shared.port}"
        wait_for_build(shared)
        browser = chrome.launch()
        browser.set_window_rect(x=0, y=0, width=1500, height=1000)
        browser.navigate(base)
        show_split(browser)
        browser.execute_script('document.querySelector("#translation-btn").click()')
        wait_until(lambda: "translation" in browser.execute_script(PANES))
        open_settings(browser)
        wait_until(lambda: browser.execute_script(PICTURE)["columns"]
                   == [["files"], ["preview", "translation"], ["source"], ["comments"]])
        assert browser.execute_script(PICTURE)["places"] is True
        press_on_box(browser, "translation", ARROW_RIGHT)
        shown = browser.execute_script(PICTURE)
        assert [shown["picture"], shown["places"]] == [True, False]
        arranged = browser.execute_script(PANES)
        assert arranged["translation"][0] == arranged["source"][0]

        browser.set_window_rect(x=0, y=0, width=900, height=700)
        wait_until(lambda: (lambda now: not now["picture"] and now["places"])(browser.execute_script(PICTURE)))
        assert browser.execute_script(
            'return document.querySelector("[aria-checked=true][data-place-choice]").dataset.placeChoice') == "preview"
        stacked = wait_until(lambda: (lambda now: now if now["source"][1] > now["preview"][1] else False)(
            browser.execute_script(PANES)))
        assert stacked["preview"][1] < stacked["translation"][1] < stacked["source"][1]
        browser.execute_script('document.querySelector("[data-place-choice=column]").click()')
        stacked = wait_until(lambda: (lambda now: now if now["translation"][1] > now["source"][1] else False)(
            browser.execute_script(PANES)))
        assert stacked["preview"][1] < stacked["source"][1] < stacked["translation"][1]
        browser.execute_script('document.querySelector("[data-place-choice=replace]").click()')
        wait_until(lambda: set(browser.execute_script(PANES)) == {"preview", "translation", "comments"})

        browser.set_window_rect(x=0, y=0, width=1500, height=1000)
        wait_until(lambda: (lambda now: now["picture"] and not now["places"])(browser.execute_script(PICTURE)))
        wait_until(lambda: browser.execute_script(PANES) == arranged)
        browser.execute_script('document.querySelector("#settings-dialog").close()')
        browser.execute_script('document.querySelector("#files-btn").click()')
        wait_until(lambda: browser.execute_script(FILES_LISTED))
        browser.execute_script('document.querySelector(\'#files-tree .files-entry[title="sections"]\').click()')
        wait_until(lambda: browser.execute_script(
            'return document.querySelector(\'#files-tree .files-entry[title="sections/intro.tex"]\') !== null'))
        browser.execute_script('document.querySelector(\'#files-tree .files-entry[title="sections/intro.tex"]\').click()')
        wait_until(lambda: browser.execute_script('return document.querySelector("#source-file").textContent') == "sections/intro.tex")
        assert browser.execute_script('return document.querySelector(".layout").classList.contains("view-split")')
        assert {"preview", "source", "translation"} <= set(browser.execute_script(PANES))

        open_settings(browser)
        browser.execute_script('document.querySelector("#arrange-reset-btn").click()')
        shown = browser.execute_script(PICTURE)
        assert shown["places"] is True
        assert shown["columns"] == [["files"], ["preview"], ["source", "translation"], ["comments"]]
        browser.assert_quiet_console()
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


# The keys the file panel's tests press, as WebDriver names them.
ARROW_LEFT, ARROW_UP, ARROW_RIGHT, ARROW_DOWN = "", "", "", ""
DELETE, F2, F10 = "", "", ""
# Where the keys are in the file panel: the row focused and the rows Tab reaches and the tree
# marks selected, each by its path, and each row shown with whether it is open.
TREE_KEYS = '''const rows = [...document.querySelectorAll('#files-tree [role="treeitem"]')];
return {focus: document.activeElement.dataset?.path ?? document.activeElement.textContent,
  tabbable: rows.filter((row) => row.tabIndex === 0).map((row) => row.dataset.path),
  selected: rows.filter((row) => row.getAttribute("aria-selected") === "true").map((row) => row.dataset.path),
  rows: rows.map((row) => [row.dataset.path, row.getAttribute("aria-expanded")])};'''
FILE_MENU = 'return [...document.querySelectorAll(".files-menu [role=menuitem]")].map((item) => item.textContent)'


def press(browser, *keys: str) -> None:
    """Each key pressed and let go in turn, as by a keyboard."""
    actions = browser.actions("key", "keyboard")
    for key in keys:
        actions.key_down(key).key_up(key)
    actions.perform()


@needs_browser
def test_the_files_answer_the_keys_of_a_tree(tmp_path: Path, monkeypatch) -> None:
    """In the file panel the arrows move from row to row, right opens a folder and goes into it,
    left goes back to the folder and closes it, Enter opens a file, F2 renames and Delete
    deletes. Shift+F10 opens the row's menu with the keys in it, the arrows move through its
    items and Escape gives the keys back to the row. One row at a time is reached by Tab and
    marked selected, and the ⋯ at the top opens its menu from the keys too. Delete's question
    says how many days the trash keeps a file, as the server's list gives it."""
    from tex_mcp_web.shared import files_panel

    monkeypatch.setattr(files_panel, "TRASH_DAYS", 3)
    shared = paper_with_files(tmp_path)
    browser = None
    state = lambda: browser.execute_script(TREE_KEYS)
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{shared.port}"
        wait_for_build(shared)
        browser = chrome.launch()
        browser.navigate(base)
        browser.execute_script('document.querySelector("#files-btn").click()')
        wait_until(lambda: browser.execute_script(FILES_LISTED))
        # The paper's PDF, its build's other files and its settings are not listed.
        assert state()["rows"] == [["sections", "false"], ["paper.tex", None]]
        browser.execute_script('document.querySelector(\'#files-tree [tabindex="0"]\').focus()')
        now = state()
        assert now["focus"] == "sections" and now["tabbable"] == now["selected"] == ["sections"]

        press(browser, ARROW_DOWN)
        assert state()["focus"] == "paper.tex" and state()["tabbable"] == state()["selected"] == ["paper.tex"]
        press(browser, ARROW_UP, ARROW_RIGHT)
        wait_until(lambda: state()["rows"] == [["sections", "true"], ["sections/intro.tex", None], ["paper.tex", None]])
        assert state()["focus"] == "sections"
        press(browser, ARROW_RIGHT)
        assert state()["focus"] == "sections/intro.tex"
        press(browser, ARROW_LEFT)
        assert state()["focus"] == "sections"
        press(browser, ARROW_LEFT)
        wait_until(lambda: state()["rows"] == [["sections", "false"], ["paper.tex", None]])
        assert state()["focus"] == "sections" and state()["tabbable"] == ["sections"]

        # Enter opens a file in the editor.
        press(browser, ARROW_RIGHT, ARROW_RIGHT, chrome.ENTER)
        wait_until(lambda: browser.execute_script('return document.querySelector("#source-file").textContent')
                   == "sections/intro.tex")
        browser.execute_script('document.querySelector(\'#files-tree [tabindex="0"]\').focus()')
        assert state()["focus"] == "sections/intro.tex"

        # F2 renames, and the keys stay on the row under its new name.
        browser.execute_script('window.prompt = () => "sections/renamed.tex";')
        press(browser, F2)
        wait_until(lambda: (tmp_path / "sections" / "renamed.tex").is_file())
        wait_until(lambda: state()["focus"] == "sections/renamed.tex")
        # Delete asks, and goes on to the folder the row was in.
        browser.execute_script('window.asked = []; window.confirm = (words) => window.asked.push(words) > 0;')
        press(browser, DELETE)
        wait_until(lambda: not (tmp_path / "sections" / "renamed.tex").exists())
        assert list((tmp_path / ".tex-mcp-web" / "trash").rglob("renamed.tex"))
        assert browser.execute_script("return window.asked") == [
            "Delete sections/renamed.tex? It goes to .tex-mcp-web/trash in the paper, which is emptied after 3 days."]
        wait_until(lambda: state()["focus"] == "sections")

        # Shift+F10 opens the row's menu, with no delete for good in it.
        press(browser, ARROW_DOWN)
        if chrome.KIND == "safari":
            # Shift+F10 pressed through Safari's driver opens no menu, so the page is handed the key.
            browser.execute_script('document.activeElement.dispatchEvent(new KeyboardEvent("keydown", '
                                   '{key: "F10", shiftKey: true, bubbles: true, cancelable: true}))')
        else:
            browser.actions("key", "keyboard").key_down(chrome.SHIFT).key_down(F10).key_up(F10) \
                .key_up(chrome.SHIFT).perform()
        assert browser.execute_script(FILE_MENU) == ["Rename…", "Download", "Delete"]
        assert browser.execute_script("return document.activeElement.textContent") == "Rename…"
        press(browser, ARROW_DOWN)
        assert browser.execute_script("return document.activeElement.textContent") == "Download"
        press(browser, ARROW_UP, ARROW_UP)
        assert browser.execute_script("return document.activeElement.textContent") == "Delete"
        press(browser, chrome.ESCAPE)
        assert browser.execute_script(FILE_MENU) == [] and state()["focus"] == "paper.tex"

        # The ⋯ at the top, pressed from the keys, gives its menu the keys and takes them back.
        browser.execute_script('document.querySelector("#files-root-more").focus()')
        press(browser, chrome.ENTER)
        assert browser.execute_script("return document.activeElement.textContent") == "New file…"
        press(browser, chrome.ESCAPE)
        assert browser.execute_script(FILE_MENU) == []
        assert browser.execute_script("return document.activeElement.id") == "files-root-more"
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


@needs_browser
def test_the_file_panel_reads_only_the_folders_it_shows_and_one_time_after_another(tmp_path: Path) -> None:
    """The panel asks the server for the folders the reader opened and no other. Told of changes
    again and again, it reads them once more after the read under way, however many there were. A
    search asks once the reader stops typing, shows each file in its folders, and gives the tree
    back when it is cleared."""
    import asyncio

    shared = paper_with_files(tmp_path)
    (tmp_path / "data" / "run1" / "plots").mkdir(parents=True)
    (tmp_path / "data" / "run1" / "plots" / "crumb.png").write_bytes(b"x")
    (tmp_path / "data" / "run1" / "crust.png").write_bytes(b"x")
    browser = None
    try:
        shared.ensure()
        wait_for_build(shared)
        browser = chrome.launch()
        browser.navigate(f"http://127.0.0.1:{shared.port}")
        script = browser.execute_script
        rows = lambda: [path for path, _ in script(TREE_KEYS)["rows"]]
        script("""window.asked = []; window.slow = 0; const fetched = window.fetch;
          window.fetch = async (url, ...rest) => {
            if (!/^files(\\?|$)/.test(url)) return fetched(url, ...rest);
            window.asked.push(url);
            await new Promise((done) => setTimeout(done, window.slow));
            return fetched(url, ...rest);
          };""", sandbox=None)
        asked = lambda: script("return window.asked.splice(0)", sandbox=None)
        script('document.querySelector("#files-btn").click()')
        wait_until(lambda: rows() == ["data", "sections", "paper.tex"])
        assert asked() == ["files"]
        script('document.querySelector(\'#files-tree .files-entry[title="data"]\').click()')
        wait_until(lambda: rows() == ["data", "data/run1", "sections", "paper.tex"])
        assert asked() == ["files?dir=data"]

        # Twenty changes while a read takes half a second: that read, and one after it.
        script("window.slow = 500;", sandbox=None)
        (tmp_path / "data" / "run2").mkdir()
        for _ in range(20):
            asyncio.run_coroutine_threadsafe(shared.server.broadcast({"type": "files_changed"}), shared.loop).result(5)
        wait_until(lambda: "data/run2" in rows())
        time.sleep(1.5)
        assert asked() == ["files", "files?dir=data"] * 2
        script("window.slow = 0;", sandbox=None)

        search = """const box = document.querySelector("#files-search");
          for (const words of arguments[0]) { box.value = words; box.dispatchEvent(new Event("input")); }"""
        script(search, [["c", "cr", "cru"]])
        wait_until(lambda: rows() == ["data", "data/run1", "data/run1/plots", "data/run1/plots/crumb.png", "data/run1/crust.png"])
        assert asked() == ["files?find=cru"]
        script(search, [["no such loaf"]])
        wait_until(lambda: script('return document.querySelector("#files-tree").textContent') == "No file names match.")
        # A folder found by its own name opens on what it holds.
        script(search, [["plots"]])
        wait_until(lambda: rows() == ["data", "data/run1", "data/run1/plots"])
        script('document.querySelector(\'#files-tree .files-entry[title="data/run1/plots"]\').click()')
        wait_until(lambda: rows()[-1] == "data/run1/plots/crumb.png")
        script(search, [[""]])
        wait_until(lambda: rows() == ["data", "data/run1", "data/run2", "sections", "paper.tex"])
        browser.assert_quiet_console()
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


@needs_browser
def test_unsaved_edits_are_asked_about_once_before_another_file_opens_or_theirs_goes(tmp_path: Path) -> None:
    """With unsaved edits in the editor, choosing another file asks first, and No keeps the edits
    and opens nothing else, in no new tab either. Deleting the file the edits are to asks first
    too, and Yes deletes it and shows the main file without asking a second time. Renaming the
    main file with unsaved edits asks once as well, names it anew in the settings, builds the
    paper from it and shows it in the editor and the list."""
    shared = paper_with_files(tmp_path)
    browser = None
    shown = lambda: browser.execute_script('return document.querySelector("#source-file").textContent')
    click = lambda selector: browser.execute_script(f"document.querySelector('{selector}').click()")
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{shared.port}"
        wait_for_build(shared)
        browser = chrome.launch()
        browser.navigate(base)
        click("#files-btn")
        wait_until(lambda: browser.execute_script(FILES_LISTED))
        click('#files-tree .files-entry[title="sections"]')
        wait_until(lambda: browser.execute_script(
            'return document.querySelector(\'#files-tree .files-entry[title="sections/intro.tex"]\') !== null'))
        click('#files-tree .files-entry[title="sections/intro.tex"]')
        wait_until(lambda: shown() == "sections/intro.tex")
        browser.execute_script('''const page = window.wrappedJSObject || window;
          page.ace.edit("source-editor").insert("More. ");
          page.asked = []; page.confirm = (words) => { page.asked.push(words); return false; };
          page.opened = []; page.open = (...args) => { page.opened.push(args[0]); };''', sandbox=None)
        wait_until(lambda: not browser.execute_script('return document.querySelector("#source-save-btn").disabled'))

        click('#files-tree .files-entry[title="paper.tex"]')
        wait_until(lambda: browser.execute_script("return window.asked.length") == 1)
        time.sleep(0.3)
        assert browser.execute_script("return window.asked") == ["Discard unsaved changes to sections/intro.tex?"]
        assert browser.execute_script("return window.opened") == []
        assert shown() == "sections/intro.tex"
        assert "More. " in browser.execute_script('return (window.wrappedJSObject || window).ace.edit("source-editor").getValue()')

        def delete_intro():
            click('#files-tree .files-row[data-path="sections/intro.tex"] .files-more')
            browser.execute_script('''[...document.querySelectorAll(".files-menu [role=menuitem]")]
              .find((item) => item.textContent === "Delete").click()''')

        delete_intro()
        wait_until(lambda: browser.execute_script("return window.asked.length") == 2)
        assert "unsaved changes to sections/intro.tex" in browser.execute_script("return window.asked[1]")
        assert (tmp_path / "sections" / "intro.tex").is_file()
        browser.execute_script("window.confirm = (words) => window.asked.push(words) > 0;")
        delete_intro()
        wait_until(lambda: not (tmp_path / "sections" / "intro.tex").exists())
        wait_until(lambda: shown() == "paper.tex")
        assert len(browser.execute_script("return window.asked")) == 3
        assert browser.execute_script("return window.opened") == []

        browser.execute_script('''const page = window.wrappedJSObject || window;
          page.ace.edit("source-editor").insert("More. ");
          page.prompt = () => "main.tex";''', sandbox=None)
        wait_until(lambda: not browser.execute_script('return document.querySelector("#source-save-btn").disabled'))
        browser.execute_script('document.querySelector(\'#files-tree [role="treeitem"][data-path="paper.tex"]\').focus()')
        press(browser, F2)
        wait_until(lambda: shown() == "main.tex" and browser.execute_script(FILES_LISTED.replace("sections", "main.tex")))
        wait_until(lambda: (tmp_path / "main.pdf").is_file())
        assert load_config(tmp_path / ".tex-mcp-web.yaml").main == "main.tex"
        assert len(browser.execute_script("return window.asked")) == 4
        assert "unsaved changes to paper.tex" in browser.execute_script("return window.asked[3]")
        assert not (tmp_path / "paper.tex").exists() and shared.server.last_result.success
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


@needs_browser
@chrome.not_in_safari("a drop made by a script carries files with no path behind them, which the page cannot read")
def test_a_drop_says_how_many_files_it_left_out_and_the_list_shows_what_it_saved(tmp_path: Path) -> None:
    """Files dropped on a folder that are none of the paper's are left out, and a line under the
    search box says how many. What was saved before a name already there stopped the upload is
    in the list too."""
    shared = paper_with_files(tmp_path)
    browser = None
    drop = '''const transfer = new DataTransfer();
      for (const [name, text] of arguments[0]) transfer.items.add(new File([text], name));
      document.querySelector('#files-tree .files-row[data-path="sections"]').dispatchEvent(
        new DragEvent("drop", {dataTransfer: transfer, bubbles: true, cancelable: true}));'''
    listed = lambda path: browser.execute_script(
        f'return document.querySelector(\'#files-tree .files-entry[title="{path}"]\') !== null')
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{shared.port}"
        wait_for_build(shared)
        browser = chrome.launch()
        browser.navigate(base)
        browser.execute_script('document.querySelector("#files-btn").click()')
        wait_until(lambda: browser.execute_script(FILES_LISTED))
        browser.execute_script(drop, [[["a.png", "png"], [".DS_Store", "mac"]]])
        wait_until(lambda: listed("sections/a.png"))
        assert (tmp_path / "sections" / "a.png").read_bytes() == b"png"
        assert not (tmp_path / "sections" / ".DS_Store").exists()
        assert browser.execute_script('return document.querySelector("#files-status").textContent') \
            == "Left out 1 file that is none of the paper's."

        browser.execute_script("window.confirm = () => false;")
        browser.execute_script(drop, [[["b.png", "png"], ["intro.tex", "again"]]])
        wait_until(lambda: listed("sections/b.png"))
        assert (tmp_path / "sections" / "intro.tex").read_text(encoding="utf-8") == "Intro.\n"
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


@needs_browser
def test_a_folder_synced_with_overleaf_by_hand_offers_no_rename_or_move_until_it_is_disconnected(
        tmp_path: Path, monkeypatch) -> None:
    """In a folder whose files sync with Overleaf by hand, the file panel opened with the page
    learns once the files follow Overleaf, and offers no Rename in a row's menu, no row to drag
    onto a folder and no F2, which says why instead. Disconnected, it offers them again."""
    import asyncio
    import threading
    from aiohttp.test_utils import TestServer
    from tests.test_overleaf_sync import BODY, FIGURE, MAIN, PROJECT_ID, FakeOverleaf
    from tex_mcp_web import overleaf

    loop = asyncio.new_event_loop()
    threading.Thread(target=loop.run_forever, daemon=True).start()
    fake = FakeOverleaf()
    site = TestServer(fake.app, loop=loop)
    asyncio.run_coroutine_threadsafe(site.start_server(), loop).result(10)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config-home"))
    monkeypatch.delenv(overleaf.COOKIE_ENV, raising=False)
    overleaf.save_cookie(fake.cookie)
    (tmp_path / "tex").mkdir()
    (tmp_path / "main.tex").write_text(MAIN, encoding="utf-8")
    (tmp_path / "tex" / "body.tex").write_text(BODY, encoding="utf-8")
    (tmp_path / "fig").mkdir()
    (tmp_path / "fig" / "plot.png").write_bytes(FIGURE)
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(f"main: main.tex\nport: {port}\n"
                           f"overleaf: http://127.0.0.1:{site.port}/project/{PROJECT_ID}\n", encoding="utf-8")
    shared = SharedProjectServer(load_config(config_path))
    browser = None
    draggable = lambda: browser.execute_script(
        'return [...document.querySelectorAll("#files-tree .files-row")].map((row) => row.draggable)')
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{port}"
        wait_until(lambda: get_json(f"{base}/paper") is not None)
        browser = chrome.launch()
        browser.navigate(base)
        # The panel opens with the page, and lists the files before the files follow Overleaf.
        browser.execute_script('localStorage.setItem("texMcpFilesPanel", "1")')
        browser.refresh()
        wait_until(lambda: "is in sync with Overleaf" in browser.execute_script(
            'return document.querySelector("#overleaf-git-state").textContent'), timeout=20)
        wait_until(lambda: draggable() and not any(draggable()))
        browser.execute_script('document.querySelector(\'#files-tree .files-row[data-path="main.tex"] .files-more\').click()')
        assert browser.execute_script(FILE_MENU) == ["Download", "Delete"]
        browser.execute_script('''window.prompted = 0; window.prompt = () => { window.prompted += 1; return null; };
          document.querySelector('#files-tree [role="treeitem"][data-path="main.tex"]').focus();''')
        press(browser, F2)
        assert browser.execute_script("return window.prompted") == 0
        assert "syncs with Overleaf" in browser.execute_script('return document.querySelector("#files-status").textContent')

        browser.execute_script('window.confirm = () => true; document.querySelector("#settings-btn").click()')
        browser.execute_script('document.querySelector("#overleaf-disconnect-btn").click()')
        wait_until(lambda: browser.execute_script('return document.querySelector("#overleaf-status").textContent')
                   == "Disconnected.")
        wait_until(lambda: draggable() and all(draggable()))
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()
        asyncio.run_coroutine_threadsafe(site.close(), loop).result(10)
        loop.call_soon_threadsafe(loop.stop)


@chrome.not_in_safari("no touch input or touch emulation in safaridriver")
@needs_browser
def test_a_finger_on_a_field_keeps_an_iphone_from_zooming_into_it(tmp_path: Path) -> None:
    """An iPhone zooms the page into a field whose text is under 16px as it takes the cursor.
    The fields keep the size of the text around them, and from a finger landing on one until
    just after it has the cursor the page may not grow past its size. A finger anywhere else
    frees it at once, and a browser that does not zoom into fields is left as it is. The source
    editor's hidden input, which no finger lands on, is 16px."""
    import pymupdf

    (tmp_path / "paper.tex").write_text(PAPER, encoding="utf-8")
    with pymupdf.open() as pdf:
        pdf.new_page().insert_text((72, 72), "Hello world.")
        pdf.save(tmp_path / "paper.pdf")
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(f"main: paper.tex\nport: {port}\n", encoding="utf-8")
    shared = SharedProjectServer(load_config(config_path))
    browser = None
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{port}"
        wait_for_build(shared)
        browser = chrome.launch(touch=True)
        browser.set_window_rect(x=0, y=0, width=900, height=1000)
        free = "width=device-width, initial-scale=1.0"
        # A browser that does not zoom into fields keeps its viewport. It is named, since the
        # Chrome of a Mac with a touch screen emulated reads as an iPad.
        browser.user_agent(ANDROID)
        browser.navigate(base)
        wait_until(lambda: browser.execute_script('return document.querySelector("#comment-search") !== null'))
        assert browser.execute_script(FINGER, script_args=["touchstart", "#comment-search"]) == free
        browser.execute_script(FINGER, script_args=["touchend", "#comment-search"])

        browser.user_agent(IPHONE)
        browser.navigate(base)
        wait_until(lambda: browser.execute_script('return navigator.userAgent.includes("iPhone")'))
        wait_until(lambda: browser.execute_script('return document.querySelector("#comment-search") !== null'))
        assert browser.execute_script('return matchMedia("(pointer: coarse)").matches') is True
        assert browser.execute_script('''
          const field = getComputedStyle(document.querySelector("#comment-search")).fontSize;
          const probe = document.createElement("textarea");
          probe.className = "ace_text-input";
          document.body.append(probe);
          const hidden = getComputedStyle(probe).fontSize;
          probe.remove();
          return [parseFloat(field) < 16, hidden];''') == [True, "16px"]
        held = f"{free}, maximum-scale=1"
        assert browser.execute_script(FINGER, script_args=["touchstart", "#comment-search"]) == held
        # The field takes the cursor and the finger lifts in one script, as a phone does both
        # within milliseconds: the hold ends 500 ms after the cursor comes, which a second
        # command from the test may come after.
        assert browser.execute_script('document.querySelector(arguments[1]).focus();' + FINGER,
                                      script_args=["touchend", "#comment-search"]) == held
        wait_until(lambda: browser.execute_script('return document.querySelector(\'meta[name="viewport"]\').content') == free)
        # A finger on anything but a field frees the page at once.
        browser.execute_script(FINGER, script_args=["touchstart", "#comment-search"])
        browser.execute_script(FINGER, script_args=["touchstart", "#settings-btn"])
        wait_until(lambda: browser.execute_script('return document.querySelector(\'meta[name="viewport"]\').content') == free)
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


@needs_browser
def test_a_whole_line_selected_in_the_editor_is_that_line_alone(tmp_path: Path) -> None:
    """A selection of whole lines ends at the start of the next line, which holds none of it:
    the comment is on the lines selected, in the dialog, on its card and in what is kept."""
    (tmp_path / "paper.tex").write_text(PAPER, encoding="utf-8")
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(f"main: paper.tex\nport: {port}\n", encoding="utf-8")
    shared = SharedProjectServer(load_config(config_path))
    browser = None
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{port}"
        wait_until(lambda: get_json(f"{base}/paper") is not None)
        browser = chrome.launch()
        browser.navigate(base)
        script = browser.execute_script
        script('document.querySelector("[data-view=source]").click()')
        wait_until(lambda: script('return Boolean(window.ace) && ace.edit("source-editor").getValue().includes("Hello")'))
        # Line 4 whole, as a click in the gutter or Shift+Down selects it.
        script('const e = ace.edit("source-editor"); const Range = ace.require("ace/range").Range;'
               ' e.selection.setRange(new Range(3, 0, 4, 0));')
        wait_until(lambda: not script('return document.querySelector("#source-comment-btn").disabled'))
        script('document.querySelector("#source-comment-btn").click()')
        wait_until(lambda: script('return document.querySelector("#compose-dialog").open'))
        assert script('return document.querySelector("#compose-anchor").textContent') == "Source: paper.tex:4-4"
        script('const input = document.querySelector("#compose-text"); input.value = "Say more here.";'
               ' input.dispatchEvent(new Event("input", {bubbles: true}));'
               ' document.querySelector("#compose-form").requestSubmit();')
        made = wait_until(lambda: get_json(f"{base}/comments")["comments"])[0]
        assert made["anchor"] == {"kind": "source_range", "file": "paper.tex", "line_start": 4, "line_end": 4,
                                  "column_start": 0, "column_end": 12}
        assert made["source_selector"]["exact"] == "Hello world."
        assert (made["resolved_source"]["line_start"], made["resolved_source"]["line_end"]) == (4, 4)
        wait_until(lambda: script('return document.querySelector(".cmt-anchor")?.textContent') == "paper.tex:4-4")
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


# The steps the top bar takes while it would spill over, in their order (page/top-bar.js).
TOPBAR_STEPS = ["no-file", "icons", "one-face", "tight", "faceless", "countless", "tabs-cut"]
# Each text size Settings offers, read from the page, after the bars have been fitted again.
TEXT_SIZES = 'return [...document.querySelectorAll("[data-text-choice]")].map((button) => button.dataset.textChoice)'
FITTED = 'return new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(() => done(true))))'


@needs_browser
def test_the_top_bar_fits_a_phone_at_every_text_size(tmp_path: Path) -> None:
    """On a phone, with both git buttons and two faces in the top bar, the bar fits its width at
    every text size: the second face goes, the tabs and the buttons draw closer, then the first
    face, the git buttons' counts and last the tabs' full names give way, while the tabs, Compile,
    the git buttons, the ⋯ menu and the panel's button stay."""
    (tmp_path / "paper.tex").write_text(PAPER, encoding="utf-8")
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(f"main: paper.tex\nport: {port}\n", encoding="utf-8")
    shared = SharedProjectServer(load_config(config_path))
    browser = None
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{port}"
        # The build is over first, so the page does not catch up with it once it is open.
        wait_for_build(shared)
        browser = chrome.launch()
        browser.set_window_rect(width=480, height=800)
        browser.navigate(base)
        script = browser.execute_script
        # The page draws its own git buttons once it has read where the folder stands, which
        # also writes the note on following Overleaf by hand.
        wait_until(lambda: script('return document.querySelector("#overleaf-mode-hand-note").textContent !== ""'))
        # Both git buttons with their counts, and two collaborators on Overleaf, as the page
        # draws them, put in again before each reading.
        drawn = '''
          for (const [id, count] of [["#git-pull-btn", "3"], ["#git-push-btn", "12"]]) {
            const button = document.querySelector(id);
            button.hidden = false;
            button.querySelector(".git-count").textContent = count;
          }
          const faces = document.querySelector("#overleaf-live-faces");
          faces.replaceChildren(...["AL", "BP"].map((initials) => {
            const face = document.createElement("button");
            face.className = "overleaf-face";
            face.textContent = initials;
            return face;
          }));'''
        bar = "return (async () => {" + drawn + '''
          await new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done)));
          const bar = document.querySelector(".topbar");
          const shown = (selector) => [...bar.querySelectorAll(selector)].some((part) => part.getBoundingClientRect().width > 0);
          return {fits: bar.scrollWidth <= bar.clientWidth, steps: [...bar.classList].filter((name) => name !== "topbar"),
                  kept: ["#compile-btn", "#git-pull-btn", "#git-push-btn", "#more-btn", "#sidebar-toggle-btn"].every(shown)
                    && [...bar.querySelectorAll(".view-tab")].every((tab) => tab.getBoundingClientRect().width > 0)};
        })();'''
        sizes = script(TEXT_SIZES)
        assert len(sizes) >= 5
        for width in (480, 360):
            browser.set_window_rect(width=width, height=800)
            for size in sizes:
                script(f'document.querySelector(\'[data-text-choice="{size}"]\').click()')
                script(FITTED)
                now = script(bar)
                assert now["fits"] and now["kept"], (width, size, now)
        # At the page's own size a phone's width has room for all of it.
        browser.set_window_rect(width=480, height=800)
        script('document.querySelector(\'[data-text-choice="100"]\').click()')
        script(FITTED)
        assert script(bar)["steps"] == []
        script('document.querySelector(\'[data-text-choice="150"]\').click()')
        script(FITTED)
        # At the largest size the bar takes its steps in their order, as many as the fonts
        # of the system need. A phone's bar starts with the first two taken, so the first to
        # show is the second face.
        steps = script(bar)["steps"]
        assert "one-face" in steps and steps == TOPBAR_STEPS[:len(steps)]
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


@needs_browser
def test_the_top_bar_is_one_row_at_every_width_and_gives_way_a_step_at_a_time(tmp_path: Path) -> None:
    """Between a phone's width and a desktop's, as on a tablet held upright, the top bar is one
    row, no higher than on a wide screen, at every text size, with both git buttons and two faces in
    it: it fits its width, the page does not scroll sideways, and the tabs, Compile, the git
    buttons, the ⋯ menu and the panel's button stay. It takes its steps in their order, and a
    wide screen takes none. With one face and Send in it, the main file's name is the first
    thing to go as the bar narrows, alone: the buttons keep their words and the build's status
    is whole."""
    (tmp_path / "paper.tex").write_text(PAPER, encoding="utf-8")
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(f"main: paper.tex\nport: {port}\n", encoding="utf-8")
    shared = SharedProjectServer(load_config(config_path))
    browser = None
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{port}"
        wait_for_build(shared)
        browser = chrome.launch()
        browser.set_window_rect(width=1500, height=800)
        browser.navigate(base)
        script = browser.execute_script
        wait_until(lambda: script('return document.querySelector("#overleaf-mode-hand-note").textContent !== ""'))
        wait_until(lambda: script('return document.querySelector("#main-file").textContent') == "paper.tex")
        # What the page draws in the bar, put in again before each reading: the faces of who is
        # in the project, and the git buttons with their words and counts.
        drawn = '''
          const [faces, pull, push] = arguments;
          for (const [id, button] of [["#git-pull-btn", pull], ["#git-push-btn", push]]) {
            const node = document.querySelector(id);
            node.hidden = button === null;
            if (button === null) continue;
            node.querySelector(".wide-label").textContent = button[0];
            node.querySelector(".git-count").textContent = button[1];
          }
          document.querySelector("#overleaf-live-btn").hidden = true;
          document.querySelector("#overleaf-live-faces").replaceChildren(...faces.map((initials) => {
            const face = document.createElement("button");
            face.className = "overleaf-face";
            face.textContent = initials;
            return face;
          }));'''
        bar = "return (async () => {" + drawn + '''
          await new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done)));
          const bar = document.querySelector(".topbar");
          const status = document.querySelector("#compile-status");
          const shown = (selector) => [...bar.querySelectorAll(selector)].some((part) => part.getBoundingClientRect().width > 0);
          return {fits: bar.scrollWidth <= bar.clientWidth && document.documentElement.scrollWidth <= innerWidth,
                  height: bar.getBoundingClientRect().height,
                  steps: [...bar.classList].filter((name) => name !== "topbar"),
                  kept: ["#compile-btn", "#more-btn", "#sidebar-toggle-btn"].every(shown)
                    && [pull, push].every((button, at) => button === null || shown(["#git-pull-btn", "#git-push-btn"][at]))
                    && [...bar.querySelectorAll(".view-tab")].every((tab) => tab.getBoundingClientRect().width > 0),
                  words: shown("#compile-btn .wide-label"), file: shown(".main-file"),
                  status: status.scrollWidth <= status.clientWidth && status.getBoundingClientRect().width > 0};
        })();'''
        fullest = (["AL", "BP"], ["git pull", "3"], ["git push", "12"])
        sizes = script(TEXT_SIZES)
        assert len(sizes) >= 5
        for size in sizes:
            script(f'document.querySelector(\'[data-text-choice="{size}"]\').click()')
            browser.set_window_rect(width=1500, height=800)
            script(FITTED)
            wide = script(bar, fullest)
            assert wide["fits"] and wide["kept"] and wide["steps"] == [] and wide["file"] and wide["words"], (size, wide)
            for width in (950, 705, 561):
                browser.set_window_rect(width=width, height=800)
                script(FITTED)
                now = script(bar, fullest)
                # One row: a second one would make it about twice as high. Once the faces, the tallest
                # thing in it, are gone it is lower, by how far they stood over the buttons in the
                # machine's fonts.
                assert now["fits"] and now["kept"] and now["height"] <= wide["height"] + 1, (width, size, now, wide["height"])
                assert now["steps"] == TOPBAR_STEPS[:len(now["steps"])], (width, size, now)
        # With one collaborator and commits to send by hand, as on a tablet held upright: the
        # widest width at which the bar takes a step, found between one where it takes none and
        # a phone's. Where that is depends on the fonts of the machine, what goes first does not.
        script('document.querySelector(\'[data-text-choice="100"]\').click()')

        def at(width: int) -> dict:
            browser.set_window_rect(width=width, height=800)
            script(FITTED)
            return script(bar, (["G"], None, ["Send", "9"]))

        roomy, tight = 1500, 561
        assert at(roomy)["steps"] == [] and at(tight)["steps"] != []
        while roomy - tight > 2:
            middle = (roomy + tight) // 2
            roomy, tight = (roomy, middle) if at(middle)["steps"] else (middle, tight)
        first = at(tight)
        assert first["steps"] == ["no-file"] and first["fits"] and first["kept"], (tight, first)
        assert first["words"] and first["status"] and not first["file"], (tight, first)
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


@needs_browser
def test_the_look_kept_is_set_before_the_page_is_drawn_and_follows_a_frame_of_the_page(tmp_path: Path) -> None:
    """The text size kept is set before the page is drawn, as the theme is, so a page kept at
    130% is not drawn at 100% first, and a size Settings does not offer is left alone. A choice
    kept by another document of the page's own address, such as a frame in it, is taken up at
    once, and Settings marks it."""
    (tmp_path / "paper.tex").write_text(PAPER, encoding="utf-8")
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(f"main: paper.tex\nport: {port}\n", encoding="utf-8")
    shared = SharedProjectServer(load_config(config_path))
    browser = None
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{port}"
        wait_until(lambda: get_json(f"{base}/paper") is not None)
        browser = chrome.launch()
        browser.navigate(base)
        script = browser.execute_script
        wait_until(lambda: script('return document.querySelectorAll("[data-text-choice]").length > 0'))
        # A frame that runs look-early.js alone, before anything else could draw it.
        early = '''return new Promise((done) => {
          const frame = document.createElement("iframe");
          frame.srcdoc = '<!doctype html><html><head><script src="/static/shared/look-early.js" data-prefix="texMcp"><\\/script></head><body></body></html>';
          frame.addEventListener("load", () => {
            const root = frame.contentDocument.documentElement;
            done([root.dataset.theme, root.style.getPropertyValue("--text-scale")]);
          }, { once: true });
          document.body.append(frame);
        });'''
        script('localStorage.setItem("texMcpTheme", "dark")')
        for size in script(TEXT_SIZES):
            script(f'localStorage.setItem("texMcpTextSize", "{size}")')
            assert script(early) == ["dark", f"{int(size) / 100:g}"], size
        script('localStorage.setItem("texMcpTextSize", "1000")')
        assert script(early) == ["dark", ""]
        # Choices the frame keeps are the page's at once.
        page = '''const choice = (name) => document.querySelector(`[data-${name}-choice][aria-checked="true"]`).dataset[`${name}Choice`];
          return [document.documentElement.dataset.theme, document.documentElement.style.getPropertyValue("--text-scale"),
                  choice("theme"), choice("text"), choice("send"), choice("letters")];'''
        script('''const kept = document.querySelector("iframe[srcdoc]").contentWindow.localStorage;
          kept.setItem("texMcpTheme", "warm"); kept.setItem("texMcpTextSize", "115");
          kept.setItem("texMcpSendKey", "shift"); kept.setItem("texMcpKeyLetters", "off");''')
        wait_until(lambda: script(page) == ["warm", "1.15", "warm", "115", "shift", "off"])
        script('document.querySelector("iframe[srcdoc]").contentWindow.localStorage.removeItem("texMcpTheme")')
        wait_until(lambda: script(page)[2] == "system")
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


@needs_browser
def test_the_row_above_the_leaf_tabs_list_stays_one_line_at_every_text_size(tmp_path: Path) -> None:
    """In the leaf tab, with a search that finds a thread and a suggested edit from Overleaf, so
    that Resolve, Hide, Accept, Reject and Send all show, the row above the list stays one line
    at every text size from a 240px panel up, a thread picked or not: Send drops its leaf,
    Accept and Reject wait behind the dots, and last the view list is its icon."""
    (tmp_path / "paper.tex").write_text(PAPER, encoding="utf-8")
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(f"main: paper.tex\nport: {port}\n"
                           "overleaf: https://www.overleaf.com/project/0123456789abcdef01234567\n", encoding="utf-8")
    shared = SharedProjectServer(load_config(config_path))
    browser = None
    try:
        shared.ensure()
        shared.server._tracked_view = lambda: [{
            "id": "tc-1", "doc": "d-1", "ids": ["1"], "file": "paper.tex", "line": 4, "inserted": "Hi",
            "deleted": "Hello", "user_id": "u-1", "name": "Ann Lee", "at": "2026-11-13T00:49:00.000Z", "here": None}]
        base = f"http://127.0.0.1:{port}"
        wait_until(lambda: get_json(f"{base}/paper") is not None)
        browser = chrome.launch()
        browser.navigate(base)
        script = browser.execute_script
        tab = '.tab-btn[data-tab="overleaf-comments"]'
        wait_until(lambda: script(f'return !document.querySelector(\'{tab}\').hidden'))
        # A thread for Overleaf with its first message to send, which Resolve and Send count once
        # it is picked.
        post_json(f"{base}/comments", {"anchor": {"kind": "source_range", "file": "paper.tex", "line_start": 4,
                                                  "line_end": 4, "column_start": 0, "column_end": 5},
                                       "draft": "Is this greeting right?", "text": "ask politely", "overleaf": True})
        script(f'document.querySelector(\'{tab}\').click()')
        # The open view lists the thread and then the suggested edit.
        wait_until(lambda: script('return [...document.querySelectorAll("#comments-list .cmt")]'
                                  '.map((card) => card.classList.contains("suggested-edit"))') == [False, True])
        script('const box = document.querySelector("#comment-search"); box.value = "hello";'
               ' box.dispatchEvent(new Event("input"))')
        wait_until(lambda: script('return document.querySelector("#comments-list .suggested-edit") !== null'
                                  ' && document.querySelectorAll("#comments-list .cmt").length === 2'))
        assert script('return ["#resolve-picked-btn", "#hide-picked-btn", "#accept-picked-btn", "#send-picked-btn"]'
                      '.every((id) => !document.querySelector(id).hidden)')
        sizes = script(TEXT_SIZES)
        row = '''const row = document.querySelector(".filter-row");
          return row.scrollWidth <= row.clientWidth && !row.classList.contains("wrapped")
            && row.getBoundingClientRect().height < 2 * document.querySelector("#resolve-picked-btn").getBoundingClientRect().height;'''
        for picked in (False, True):
            if picked:
                script('document.querySelector("#pick-all-btn").click()')
                wait_until(lambda: script('return document.querySelector("#send-picked-btn .count").textContent') == "1")
            for size in sizes:
                script(f'document.querySelector(\'[data-text-choice="{size}"]\').click()')
                for width in range(700, 239, -20):
                    script(f'document.querySelector(".layout").style.setProperty("--tex-mcp-sidebar-width", "{width}px")')
                    script(FITTED)
                    assert script(row), (picked, size, width)
        # Behind the dots, Accept and Reject are named, and still act on the picked edits.
        assert script('return [...document.querySelectorAll(".comment-rare-group .icon-btn:not([hidden])")]'
                      '.map((button) => button.id).filter((id) => ["accept-picked-btn", "reject-picked-btn"].includes(id))') \
            == ["accept-picked-btn", "reject-picked-btn"]
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


@needs_browser
def test_the_page_says_how_to_comment_how_comments_reach_the_agent_and_what_a_search_covers(tmp_path: Path) -> None:
    """An empty comment tab says how to comment. After a comment is posted while comments wait
    for the agent, the line above the list says they reach it at the bell, with its shortcut,
    until the bell is pressed, and not again in this visit. While words are in the search box
    the view list reads all, greyed, and goes back to the view once the search is cleared. The
    Post buttons name the key that sends, a comment's box says what Shift+click does, the
    editor's status line says when the cursor is in a comment's words and which key opens it,
    and a section's title says what a click on it does."""
    (tmp_path / "paper.tex").write_text(PAPER, encoding="utf-8")
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(f"main: paper.tex\nport: {port}\n", encoding="utf-8")
    shared = SharedProjectServer(load_config(config_path))
    browser = None
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{port}"
        wait_until(lambda: get_json(f"{base}/paper") is not None)
        browser = chrome.launch()
        browser.navigate(base)
        script = browser.execute_script
        listed = 'return [...document.querySelectorAll("#comments-list .placeholder")].map((line) => line.textContent)'
        how = "To comment, select words in the Preview or the Source, or draw a box with the box tool."
        # Nothing at all in the tab: the list says how to comment, in every view.
        wait_until(lambda: script(listed) == ["No comments in this view.", how])
        show_view(browser, "unanswered")
        wait_until(lambda: script(listed) == ["No comments in this view.", how]
                   and script('return document.querySelector("#comment-filter").value') == "unanswered")
        show_view(browser, "open")
        note = 'const note = document.querySelector("#call-agent-why"); return note.hidden ? null : note.textContent'
        assert script(note) is None
        # The Post button names the key that sends, as Settings chooses it.
        posts = 'document.querySelector("#paper-comment-btn").click(); return document.querySelector("#compose-submit").title'
        assert script(posts) == "Post (Enter)"
        # Cancelled and opened again at once, the dialog keeps what it is opened on now, though
        # the close event of the one before comes after: the comment below is posted.
        for choice, named in [("shift", "Post (Shift+Enter)"), ("enter", "Post (Enter)")]:
            assert script('document.querySelector("#compose-cancel").click();'
                          f' document.querySelector("[data-send-choice={choice}]").click(); {posts}') == named
        wait_until(lambda: script('return document.querySelector("#compose-dialog").open'))
        script('const box = document.querySelector("#compose-text"); box.value = "Tighten the opening.";'
               ' box.dispatchEvent(new Event("input", {bubbles: true}));'
               ' document.querySelector("#compose-form").requestSubmit();')
        # Posted, the comment waits for the agent, and the line above the list says how it gets there.
        reminder = f"Your comments reach the agent when you press the bell ({chrome.MOD_ALT}+Enter)."
        wait_until(lambda: script(note) == reminder)
        assert script(listed) == []
        # A comment's box says what Shift+click does, and Post reply names the key that sends.
        assert script('return document.querySelector("#comments-list .comment-pick").title') == \
            "Select this comment. Shift+click selects or clears every comment from the last one you clicked."
        script('document.querySelector("#comments-list .cmt-head").click()')
        wait_until(lambda: script('return document.querySelector("#comments-list .cmt-reply") !== null'))
        script('document.querySelector("#comments-list .cmt-reply").click()')
        wait_until(lambda: script('return document.querySelector("#comments-list .cmt-form-submit") !== null'))
        assert script('return document.querySelector("#comments-list .cmt-form-submit").title') == "Post reply (Enter)"
        script('document.querySelector("#comments-list .cmt-form-cancel").click()')
        # While words are in the search box the view list reads all, greyed, and says why; cleared,
        # the list is back on its view.
        view = ('const f = document.querySelector("#comment-filter");'
                ' return [f.value, f.classList.contains("searching"), getComputedStyle(f).color, f.title]')
        shown = script(view)
        assert shown[:2] == ["open", False] and shown[3] == "Showing open"
        script('const box = document.querySelector("#comment-search"); box.value = "opening";'
               ' box.dispatchEvent(new Event("input"))')
        wait_until(lambda: script(view)[:2] == ["all", True])
        searching = script(view)
        assert searching[2] != shown[2] and searching[3] == "The search covers all comments. Choose a view to clear it."
        script('const box = document.querySelector("#comment-search"); box.focus();'
               ' box.dispatchEvent(new KeyboardEvent("keydown", {key: "Escape", bubbles: true, cancelable: true}))')
        wait_until(lambda: script(view)[:2] == ["open", False])
        # The bell takes the note about it away, and a comment posted after says it no more.
        script('document.querySelector("#call-agent-btn").click()')
        wait_until(lambda: script(note) != reminder)
        post_json(f"{base}/comments", {"anchor": {"kind": "paper"}, "text": "And the closing."})
        script('document.querySelector("#paper-comment-btn").click()')
        wait_until(lambda: script('return document.querySelector("#compose-dialog").open'))
        script('const box = document.querySelector("#compose-text"); box.value = "One more.";'
               ' box.dispatchEvent(new Event("input", {bubbles: true}));'
               ' document.querySelector("#compose-form").requestSubmit();')
        wait_until(lambda: len(get_json(f"{base}/comments")["comments"]) == 3)
        time.sleep(0.5)
        assert script(note) != reminder
        # In the editor the status line says when the cursor is in a comment's words, and which
        # key opens it.
        post_json(f"{base}/comments", {"anchor": {"kind": "source_range", "file": "paper.tex", "line_start": 4,
                                                  "line_end": 4, "column_start": 0, "column_end": 5}, "text": "Say hi."})
        script('document.querySelector("[data-view=source]").click()')
        wait_until(lambda: script('return document.querySelector("#source-editor .source-comment-highlight") !== null'))
        status = 'return document.querySelector("#source-status").textContent'
        script('ace.edit("source-editor").gotoLine(4, 2)')
        wait_until(lambda: script(status) == f"A comment is here. {chrome.MOD_ALT}+K opens it.")
        # What the editor has just said shows until the cursor moves.
        script('ace.edit("source-editor").execCommand("goToDefinition")')
        wait_until(lambda: script(status) == "No \\input, \\ref or \\cite under the cursor")
        time.sleep(0.3)
        assert script(status) == "No \\input, \\ref or \\cite under the cursor"
        script('ace.edit("source-editor").gotoLine(4, 3)')
        wait_until(lambda: script(status) == f"A comment is here. {chrome.MOD_ALT}+K opens it.")
        script('ace.edit("source-editor").gotoLine(2, 0)')
        wait_until(lambda: script(status) != f"A comment is here. {chrome.MOD_ALT}+K opens it.")
        # A section's title says what a click on it does.
        script('document.querySelector(\'.tab-btn[data-tab="sections"]\').click()')
        wait_until(lambda: script('return document.querySelector(".paper-section-title") !== null'))
        assert script('return document.querySelector(".paper-section-title").title') == \
            "Show this heading in the source, at paper.tex:3"
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


@needs_browser
def test_shift_picks_the_run_between_two_boxes(tmp_path: Path) -> None:
    """Picking six threads one box at a time is six clicks. Shift takes the run from the
    box the pick started at to the one it ends at, the way a list of files does, and the
    run takes the value the second box just took, so shift also lets a run go."""
    import pymupdf

    (tmp_path / "paper.tex").write_text(PAPER, encoding="utf-8")
    with pymupdf.open() as pdf:
        pdf.new_page().insert_text((72, 72), "Hello world.")
        pdf.save(tmp_path / "paper.pdf")
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(f"main: paper.tex\nport: {port}\n", encoding="utf-8")

    shared = SharedProjectServer(load_config(config_path))
    browser = None
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{port}"
        wait_until(lambda: get_json(f"{base}/paper") is not None)
        ids = [post_json(f"{base}/comments",
                         {"anchor": {"kind": "paper"}, "text": f"request {n}"})["id"]
               for n in range(5)]

        browser = chrome.launch()
        browser.set_window_rect(x=0, y=0, width=1500, height=1000)
        browser.navigate(base)
        show_view(browser, "open")
        wait_until(lambda: browser.execute_script(
            "return document.querySelectorAll('#comments-list .comment-pick').length === 5 || false;"))

        def click(comment_id, shift):
            browser.execute_script(f"""
              const box = document.querySelector("[data-comment-id='{comment_id}'] .comment-pick");
              box.dispatchEvent(new MouseEvent("click",
                {{bubbles: true, cancelable: true, shiftKey: {str(shift).lower()}}}));
            """)

        def picked():
            return browser.execute_script(
                "return Array.from(document.querySelectorAll('[data-comment-id]'))"
                "  .filter((card) => card.querySelector('.comment-pick').checked)"
                "  .map((card) => card.dataset.commentId);")

        click(ids[1], shift=False)
        assert picked() == [ids[1]]
        # Two clicks take the four threads between them, ends included.
        click(ids[4], shift=True)
        assert picked() == ids[1:5]
        assert browser.execute_script(
            "return document.querySelector('#archive-picked-btn').getAttribute('aria-label');"
        ) == "Archive 4"

        # The run takes what the second box became, so the same gesture lets it go again.
        click(ids[1], shift=False)
        assert picked() == ids[2:5]
        click(ids[4], shift=True)
        assert picked() == []

        # Without shift only the one box moves.
        click(ids[0], shift=False)
        click(ids[3], shift=False)
        assert picked() == [ids[0], ids[3]]

        # The box atop the list is a card's box: half checked while some comments are picked,
        # checked once all are, and empty once none is. A click picks all, or lets all go.
        every = '''const box = document.querySelector("#pick-all-btn");
          return [box.type, box.className, box.checked, box.indeterminate, box.getAttribute("aria-label")];'''
        assert browser.execute_script(every) == ["checkbox", "comment-pick", False, True, "Select all"]
        browser.find_element("css selector", "#pick-all-btn").click()
        assert picked() == ids
        assert browser.execute_script(every)[2:] == [True, False, "Clear selection"]
        browser.find_element("css selector", "#pick-all-btn").click()
        assert picked() == []
        assert browser.execute_script(every)[2:] == [False, False, "Select all"]
        click(ids[0], shift=False)
        click(ids[3], shift=False)

        # However narrow the panel, the row stays one line inside it. The sort list's words and
        # then the words beside the icons go first, then Expand all waits behind the dots, named
        # there by its words, while Archive and the rest of what acts on the picked comments
        # stay in the row.
        row = '''const row = document.querySelector(".filter-row");
          const edge = row.getBoundingClientRect();
          const archive = document.querySelector("#archive-picked-btn").getBoundingClientRect();
          const fold = document.querySelector("#fold-all-btn");
          return [row.scrollWidth <= row.clientWidth && edge.height < 40,
                  archive.width > 0 && archive.right <= edge.right + 0.5,
                  getComputedStyle(document.querySelector("#resolve-picked-btn .wide-label")).display !== "none",
                  fold.closest(".comment-rare-group") !== null, fold.getBoundingClientRect().width > 0,
                  getComputedStyle(fold, "::after").content];'''
        width = lambda pixels: browser.execute_script(
            f'document.querySelector(".layout").style.setProperty("--tex-mcp-sidebar-width", "{pixels}px")')
        width(700)
        wait_until(lambda: browser.execute_script(row) == [True, True, True, False, True, "none"])
        assert browser.execute_script('return document.querySelector("#comment-rare").offsetWidth') == 0
        width(240)
        wait_until(lambda: browser.execute_script(row) == [True, True, False, True, False, '"Expand all"'])
        browser.find_element("css selector", "#comment-rare-btn").click()
        assert browser.execute_script(row)[4] is True
        # The opened dots hang inside the panel.
        assert browser.execute_script('''const menu = document.querySelector(".comment-rare-group").getBoundingClientRect();
          const panel = document.querySelector("#sidebar").getBoundingClientRect();
          return menu.left >= panel.left && menu.right <= panel.right;''') is True
        browser.find_element("css selector", "#comments-list").click()
        assert browser.execute_script(row)[4] is False
        width(700)
        wait_until(lambda: browser.execute_script(row) == [True, True, True, False, True, "none"])
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


@needs_browser
def test_a_comment_highlight_shows_on_the_cursors_line_in_every_look(tmp_path: Path) -> None:
    """The editor bands the cursor's line. In every look the band lets a comment's highlight
    on that line show through, rather than painting over it."""
    import pymupdf

    (tmp_path / "paper.tex").write_text(
        "\\documentclass{article}\n\\begin{document}\n\\section{Introduction}\n"
        "A plain sentence that the reviewer marks for a closer look at its wording here.\n"
        "\\end{document}\n", encoding="utf-8")
    with pymupdf.open() as pdf:
        pdf.new_page().insert_text((72, 72), "Hello world.")
        pdf.save(tmp_path / "paper.pdf")
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(f"main: paper.tex\nport: {port}\n", encoding="utf-8")

    shared = SharedProjectServer(load_config(config_path))
    browser = None
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{port}"
        wait_until(lambda: get_json(f"{base}/paper") is not None)
        post_json(f"{base}/comments", {
            "anchor": {"kind": "source_range", "file": "paper.tex", "line_start": 4, "line_end": 4,
                       "column_start": 0, "column_end": 40},
            "text": "Look at this wording."})
        browser = chrome.launch()
        browser.set_window_rect(x=0, y=0, width=1500, height=900)
        browser.navigate(base)
        show_view(browser, "open")
        wait_until(lambda: browser.execute_script(
            'return document.querySelectorAll("#comments-list .cmt").length === 1'))
        browser.execute_script('document.querySelector("[data-view=source]").click()')
        wait_until(lambda: browser.execute_script(
            'return document.querySelector("#source-editor .source-comment-highlight") !== null'))

        def colour(row):
            browser.execute_script('const e = (window.wrappedJSObject || window).ace.edit("source-editor");'
                                   f' e.focus(); e.moveCursorTo({row}, 0);')
            browser.execute_script('return new Promise((r) => requestAnimationFrame(() => requestAnimationFrame(r)))')
            spot = browser.execute_script(
                'const mark = document.querySelector("#source-editor .source-comment-highlight").getBoundingClientRect();'
                ' return [Math.round(mark.left + 60), Math.round(mark.top + mark.height / 2)];')
            return pymupdf.Pixmap(screenshot(browser)).pixel(*spot)[:3]

        for look in ("light", "dark", "warm"):
            browser.execute_script(f'document.querySelector(\'[data-theme-choice="{look}"]\').click()')
            away, on = colour(5), colour(3)
            assert sum(abs(a - b) for a, b in zip(away, on)) < 60, (look, away, on)
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


@needs_browser
def test_a_comment_opened_by_space_shows_its_line_a_third_of_the_way_down_the_editor(tmp_path: Path) -> None:
    """Space opening a comment puts the editor's cursor on its words and their line a third of
    the way down the editor, whether the line was out of sight or already in it."""
    import pymupdf

    body = "\n".join(f"Line {n} of an invented body." for n in range(1, 81))
    (tmp_path / "paper.tex").write_text(
        f"\\documentclass{{article}}\n\\begin{{document}}\n{body}\n\\end{{document}}\n", encoding="utf-8")
    with pymupdf.open() as pdf:
        pdf.new_page().insert_text((72, 72), "Hello world.")
        pdf.save(tmp_path / "paper.pdf")
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(f"main: paper.tex\nport: {port}\n", encoding="utf-8")

    shared = SharedProjectServer(load_config(config_path))
    browser = None
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{port}"
        wait_until(lambda: get_json(f"{base}/paper") is not None)
        for line in (62, 22):
            post_json(f"{base}/comments", {
                "anchor": {"kind": "source_range", "file": "paper.tex", "line_start": line, "line_end": line,
                           "column_start": 0, "column_end": 8},
                "text": f"About line {line - 2}."})
        browser = chrome.launch()
        browser.set_window_rect(x=0, y=0, width=1500, height=900)
        browser.navigate(base)
        show_view(browser, "open")
        wait_until(lambda: browser.execute_script(
            'return document.querySelectorAll("#comments-list .cmt").length === 2'))
        browser.execute_script('document.querySelector("[data-view=source]").click()')
        wait_until(lambda: browser.execute_script(
            'return document.querySelector("#source-editor .source-comment-highlight") !== null'))
        editor = '''const page = window.wrappedJSObject || window;
          const editor = page.ace.edit("source-editor");'''
        place = f'''{editor}
          const row = editor.getCursorPosition().row;
          const top = editor.renderer.textToScreenCoordinates(row, 0).pageY
            - editor.renderer.scroller.getBoundingClientRect().top;
          return [row, Math.abs(top - editor.renderer.scroller.clientHeight / 3) <= editor.renderer.lineHeight];'''
        browser.execute_script("document.activeElement.blur();")
        # Out of sight below.
        type_keys(browser, ["j", " "])
        wait_until(lambda: browser.execute_script(place) == [61, True])
        # Already in sight, three lines from the editor's bottom.
        browser.execute_script(f'{editor} editor.session.setScrollTop('
                               '25 * editor.renderer.lineHeight - editor.renderer.scroller.clientHeight);')
        type_keys(browser, ["j", " "])
        wait_until(lambda: browser.execute_script(place) == [21, True])
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


@needs_browser
def test_r_right_after_space_keeps_the_reply_box_when_the_jump_ends(tmp_path: Path) -> None:
    """Space opens a comment and jumps to its place in the source, which may take a moment, and
    r opens its reply box at once. The box keeps the keys when the jump ends."""
    (tmp_path / "paper.tex").write_text(PAPER, encoding="utf-8")
    (tmp_path / "other.tex").write_text("Another invented line.\n", encoding="utf-8")
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(f"main: paper.tex\nport: {port}\n", encoding="utf-8")
    shared = SharedProjectServer(load_config(config_path))
    browser = None
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{port}"
        wait_until(lambda: get_json(f"{base}/paper") is not None)
        post_json(f"{base}/comments", {"anchor": {"kind": "source_range", "file": "other.tex", "line_start": 1,
                                                  "line_end": 1, "column_start": 0, "column_end": 7},
                                       "text": "Say more."})
        browser = chrome.launch()
        browser.navigate(base)
        script = browser.execute_script
        show_view(browser, "open")
        wait_until(lambda: script('return document.querySelectorAll("#comments-list .cmt").length === 1'))
        # The file comes slowly, as from a server far away.
        script('const page = window.wrappedJSObject || window; const fetch = page.fetch.bind(page);'
               ' page.fetch = (url, ...rest) => String(url).startsWith("source?")'
               ' ? new Promise((done) => setTimeout(done, 800)).then(() => fetch(url, ...rest)) : fetch(url, ...rest);')
        script("document.activeElement.blur();")
        type_keys(browser, ["j", " ", "r", *"Shorter"])
        wait_until(lambda: script('return ace.edit("source-editor").getValue().includes("Another invented line.")'))
        time.sleep(0.3)
        type_keys(browser, [*" here"])
        box = "#comments-list .cmt-form.mode-reply .cmt-form-input"
        assert script(f'return [document.activeElement.matches("{box}"), document.querySelector("{box}")?.value]') \
            == [True, "Shorter here"]
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


@chrome.not_in_safari("a key that opens a confirm() does not return until the dialog closes, and the driver takes no command meanwhile")
@needs_browser
def test_the_comments_tab_opens_on_open_and_marks_what_waits_for_the_reviewer(tmp_path: Path) -> None:
    """The Comments tab opens on open. A comment is unanswered while its last message is the
    agent's, a reply or a proposed change, until the reviewer replies, applies or rejects: the
    open view marks it, the unanswered view lists it, and the tab's number counts it. A comment
    the agent has not answered yet is open and nothing more. The editor marks every open
    comment, and one opened from its mark shows in the open view."""
    lines = [f"Sentence {n} of an invented body." for n in range(1, 21)]
    (tmp_path / "paper.tex").write_text(
        "\\documentclass{article}\n\\begin{document}\n" + "\n".join(lines) + "\n\\end{document}\n", encoding="utf-8")
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(f"main: paper.tex\nport: {port}\n", encoding="utf-8")
    shared = SharedProjectServer(load_config(config_path))
    browser = None
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{port}"
        wait_until(lambda: get_json(f"{base}/paper") is not None)
        anchor = lambda line: {"kind": "source_range", "file": "paper.tex", "line_start": line, "line_end": line,
                               "column_start": 0, "column_end": 8}
        asked = post_json(f"{base}/comments", {"anchor": anchor(5), "text": "Is this right?"})
        proposed = post_suggested(base, shared, {"anchor": anchor(9), "text": "Rename it."}, "Sentence 7 ", "Line 7 ")
        browser = chrome.launch()
        browser.set_window_rect(x=0, y=0, width=1500, height=900)
        browser.navigate(base)
        browser.execute_script('localStorage.setItem("texMcpVimKeys", "1")')
        browser.navigate(base)
        script = lambda code: browser.execute_script(code, sandbox=None)
        listed = lambda: script('return [...document.querySelectorAll("#comments-list .cmt")].map((c) => c.dataset.commentId)')
        wait_until(lambda: listed() == [asked["id"], proposed["id"]])
        assert script('return document.querySelector("#comment-filter-name").textContent') == "open"
        assert script('return document.querySelector("#comments-tab-count").textContent') == "1"
        # Only the comment with a change for the reviewer is marked: the other waits for the agent.
        marked = lambda: script('return [...document.querySelectorAll("#comments-list .cmt")]'
                                '.filter((c) => c.querySelector(".cmt-unanswered")).map((c) => c.dataset.commentId)')
        assert marked() == [proposed["id"]]
        assert script('return document.querySelector("#comments-list .cmt-unanswered").title') == "Waiting for your response"
        # The unanswered view lists that one alone, and there its card needs no mark.
        show_view(browser, "unanswered")
        wait_until(lambda: listed() == [proposed["id"]])
        assert marked() == []
        # The editor marks both open comments, whatever the list shows.
        script('document.querySelector("[data-view=source]").click()')
        wait_until(lambda: script('return document.querySelectorAll("#source-editor .source-comment-highlight").length') == 2)
        # K on the words of the comment the view leaves out opens it in the open view.
        script('const e = ace.edit("source-editor"); e.focus(); e.gotoLine(5, 2);')
        type_keys(browser, ["K"])
        wait_until(lambda: script('return document.querySelector("#comment-filter").value') == "open")
        wait_until(lambda: script('return document.querySelector(".cmt.is-focused")?.dataset.commentId') == asked["id"])
        # Answered by the agent, the comment is unanswered too, and the tab counts both.
        shared.server.comments.reply(asked["id"], "It is.", author="agent")
        show_view(browser, "unanswered")
        wait_until(lambda: listed() == [asked["id"], proposed["id"]])
        wait_until(lambda: script('return document.querySelector("#comments-tab-count").textContent') == "2")
        # Applied, the suggestion is answered; a reply answers the other.
        script('document.querySelector("#comments-list .sugg-apply").click()')
        wait_until(lambda: listed() == [asked["id"]])
        post_json(f"{base}/comments/{asked['id']}/reply", {"text": "And the next one?"})
        show_view(browser, "unanswered")
        wait_until(lambda: script('return document.querySelector("#comments-list").textContent') == "No comments in this view.")
        assert script('return document.querySelector("#comments-tab-count").classList.contains("hidden")')
        # Reject takes a suggestion off its card and answers it, the thread saying what was
        # turned down.
        shared.server.comments.reply(asked["id"], "The next one too.", author="agent")
        turned = post_suggested(base, shared, {"anchor": anchor(12), "text": "Shorten it."}, "Sentence 10 ", "Line 10 ")
        show_view(browser, "unanswered")
        wait_until(lambda: listed() == [asked["id"], turned["id"]])
        # The card is listed a moment before its suggestion is drawn on it.
        wait_until(lambda: script('return [...document.querySelectorAll("#comments-list .sugg-actions button")].map((b) => b.textContent)')
                   == ["Reject", "Apply suggestion"])
        # nn presses Reject on the ringed card, as aa presses Apply suggestion.
        script(f'document.querySelector(\'[data-comment-id="{turned["id"]}"] .cmt-head\')'
               '.dispatchEvent(new MouseEvent("mousedown", {bubbles: true}))')
        script('document.querySelector("#comments-list").focus()')
        type_keys(browser, ["n", "n"])
        wait_until(lambda: listed() == [asked["id"]])
        wait_until(lambda: script('return document.querySelector("#comments-tab-count").textContent') == "1")
        last = shared.server.comments.get(turned["id"]).thread[-1]
        assert last.rejected and last.text == "Rejected suggestion.\n− Sentence 10 \n+ Line 10 "
        assert (tmp_path / "paper.tex").read_text(encoding="utf-8").count("Sentence 10 ") == 1
        post_json(f"{base}/comments/{turned['id']}/reply", {"text": "Keep the word."})
        show_view(browser, "open")
        wait_until(lambda: listed() == [asked["id"], proposed["id"], turned["id"]])
        # / opens the search, which lists the tab's comments holding every word typed, in
        # any letter case, whatever their status and whatever view was shown: in a reply,
        # in what a rejected suggestion proposed, in a resolved comment.
        post_json(f"{base}/comments/{asked['id']}/resolve", {"summary": ""})
        wait_until(lambda: listed() == [proposed["id"], turned["id"]])
        script('document.querySelector("#comments-list").focus()')
        type_keys(browser, ["/", *"NEXT one"])
        assert script('return document.activeElement.id') == "comment-search"
        assert script('return document.activeElement.placeholder') == "Search words, a file or a name…"
        wait_until(lambda: listed() == [asked["id"]])
        script('const box = document.querySelector("#comment-search"); box.value = "line 10 keep";'
               ' box.dispatchEvent(new Event("input"))')
        wait_until(lambda: listed() == [turned["id"]])
        script('const box = document.querySelector("#comment-search"); box.value = "nowhere";'
               ' box.dispatchEvent(new Event("input"))')
        wait_until(lambda: script('return document.querySelector("#comments-list").textContent')
                   == "No comments match your search.")
        script('const box = document.querySelector("#comment-search"); box.value = "sentence";'
               ' box.dispatchEvent(new Event("input"))')
        # The words a comment is on are searched too, as the file has them now.
        wait_until(lambda: sorted(listed()) == sorted([asked["id"], turned["id"]]))
        # Enter gives the keys to the comments found, and Escape in the box puts the search
        # away, the list showing its view again.
        type_keys(browser, ["\ue007"])
        assert script('return document.activeElement.id') == "comments-list"
        assert len(listed()) == 2 and script('return document.querySelector("#comment-search").value') == "sentence"
        type_keys(browser, ["/", "\ue00c"])
        wait_until(lambda: listed() == [proposed["id"], turned["id"]])
        assert script('return [document.querySelector("#comment-search").value,'
                      ' document.querySelector("#comment-filter").value]') == ["", "open"]
        # D deletes the last thing the reviewer wrote in the ringed thread, once they say yes:
        # the reply, and not the thread, which dd deletes. Declined, nothing goes.
        said = lambda: [entry.text for entry in shared.server.comments.get(turned["id"]).thread]
        assert said()[-1] == "Keep the word."
        script(f'document.querySelector(\'[data-comment-id="{turned["id"]}"] .cmt-head\')'
               '.dispatchEvent(new MouseEvent("mousedown", {bubbles: true}))')
        script('document.querySelector("#comments-list").focus()')
        for accept in (False, True):
            type_keys(browser, ["D"])
            asked_first = wait_until(lambda: browser.driver.switch_to.alert)
            assert asked_first.text == "Delete this message?"
            asked_first.accept() if accept else asked_first.dismiss()
            if not accept:
                assert said()[-1] == "Keep the word."
        wait_until(lambda: said()[-1].startswith("Rejected suggestion."))
        assert shared.server.comments.get(turned["id"]) is not None
        assert script('return document.querySelector("#comment-filter-name").textContent') == "open"
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


def local_moment(month: int, day: int, hour: int = 12, minute: int = 0, year: int | None = None) -> str:
    """A moment on this machine's clock, which the browser's is, written as the store writes
    one. Without a year, this year, which a date in a search names when it has none."""
    from datetime import datetime
    return datetime(year or datetime.now().year, month, day, hour, minute).astimezone().isoformat()


def stamp(store: Path, moments: dict[str, list[str]]) -> None:
    """The stored comments written at the moments given, entry by entry: each one made at its
    first entry and touched last at its last."""
    data = json.loads(store.read_text(encoding="utf-8"))
    for comment in data["comments"]:
        if comment["id"] in moments:
            for entry, at in zip(comment["thread"], moments[comment["id"]]):
                entry["at"] = at
            comment["created"], comment["updated"] = moments[comment["id"]][0], moments[comment["id"]][-1]
    store.write_text(json.dumps(data), encoding="utf-8")


@needs_browser
def test_the_overleaf_facts_tell_their_listeners_only_of_a_change(tmp_path: Path) -> None:
    """The comments' reading takes in the same answer of the project again and again, and the live
    session tells the same of the cookie with each snapshot: the parts that follow the project's
    facts are told only when one of them changes."""
    (tmp_path / "paper.tex").write_text(PAPER, encoding="utf-8")
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(f"main: paper.tex\nport: {port}\n", encoding="utf-8")
    shared = SharedProjectServer(load_config(config_path))
    browser = None
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{port}"
        wait_until(lambda: get_json(f"{base}/paper") is not None)
        browser = chrome.launch()
        browser.navigate(base)
        wait_until(lambda: browser.execute_script('return document.querySelector("#comment-search") !== null'))
        told = browser.execute_script('''
          return import("/static/page/overleaf-project.js").then(({ createOverleafProject }) => {
            const overleaf = createOverleafProject();
            let told = 0;
            overleaf.changed(() => { told += 1; });
            const answer = { project: "https://example.org/project/1", cookie: "file", imported: ["b", "a"] };
            const counts = [];
            overleaf.apply(answer);
            counts.push(told);
            overleaf.apply({ ...answer, imported: ["a", "b"] });
            overleaf.heardCookie(false);
            overleaf.heardCookie(undefined);
            overleaf.heardWaiting(0);
            counts.push(told);
            overleaf.heardCookie(true);
            overleaf.heardCookie(true);
            overleaf.heardWaiting(3);
            overleaf.heardWaiting(3);
            counts.push(told);
            return counts;
          });
        ''')
        assert told == [1, 1, 3]
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


@needs_browser
def test_the_search_reads_the_conditions_mail_and_code_search_have(tmp_path: Path) -> None:
    """Each word typed is held somewhere in a comment, in any letter case. OR in capitals takes
    either side and binds looser than the spaces, quotes hold a phrase together, and a minus
    asks for what does not meet the term after it. from: is someone who wrote in the thread,
    the agent as agent and the reviewer as me; file: the comment's file; after: and before: a
    day, or a minute of it. Each condition is met by the thread, not by one entry. Any other
    word with a colon is a word."""
    from datetime import datetime

    (tmp_path / "paper.tex").write_text(PAPER, encoding="utf-8")
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(f"main: paper.tex\nport: {port}\n", encoding="utf-8")
    shared = SharedProjectServer(load_config(config_path))
    browser = None
    on = lambda month, day, hour=12, minute=0: local_moment(month, day, hour, minute, year=2026)
    entry = lambda at, text, **writer: {"author": "human", "at": at, "text": text, **writer}
    # The reviewer is Dana Cho on Overleaf.
    comments = [
        {"id": "t1", "anchor": {"kind": "source_range", "file": "sections/2_main.tex"},
         "resolved_source": {"file": "sections/2_main.tex"},
         "thread": [entry(on(11, 10, 9), "The bound is loose."), entry(on(11, 11), "Tightened the bound.", author="agent")]},
        {"id": "t2", "anchor": {"kind": "paper"},
         "thread": [entry(on(11, 12, 9, 30), "Please cite the survey.", name="Ann Lee"),
                    entry(on(11, 13, 17, 45), "Agreed, cite it.", name="Bo Park")]},
        {"id": "t3", "anchor": {"kind": "source_range", "file": "my file.tex"}, "resolved_source": {"file": "my file.tex"},
         "thread": [entry(on(11, 14), "Loose ends in the proof sketch.")]},
        {"id": "t4", "anchor": {"kind": "paper"}, "thread": [entry(on(11, 9), "A note: see the appendix.", name="Dana Cho")]},
    ]
    cases = [
        ("bound", ["t1"]),
        ("BOUND Tightened", ["t1"]),
        ("loose", ["t1", "t3"]),
        ("cite OR sketch", ["t2", "t3"]),
        ("cite or sketch", []),
        ("loose OR cite agreed", ["t1", "t2", "t3"]),
        ("bound loose OR cite", ["t1", "t2"]),
        ('"cite the"', ["t2"]),
        ('"the cite"', []),
        ("the cite", ["t2"]),
        ('"loose  ends"', ["t3"]),
        ("loose -sketch", ["t1"]),
        ('loose -"the bound"', ["t3"]),
        ("from:ann", ["t2"]),
        ('from:"ann lee"', ["t2"]),
        ("from:LEE", ["t2"]),
        ("from:agent", ["t1"]),
        ("from:me", ["t1", "t3", "t4"]),
        ("-from:agent", ["t2", "t3", "t4"]),
        ("from:me -from:agent", ["t3", "t4"]),
        ("file:2_main", ["t1"]),
        ('file:"my file"', ["t3"]),
        ("-file:main", ["t2", "t3", "t4"]),
        ("from:ann OR file:my", ["t2", "t3"]),
        ("note:", ["t4"]),
        ("after:11-12", ["t2", "t3"]),
        ("before:11-10", ["t4"]),
        ("after:11-10 before:11-11", ["t1"]),
        ("after:2026-11-13", ["t2", "t3"]),
        ("after:11-13T17:45", ["t2", "t3"]),
        ("after:11-13T17:46", ["t3"]),
        ('after:"11-13 17:45"', ["t2", "t3"]),
        ("after:11-12T09", ["t2", "t3"]),
        ("before:11-12T09:30", ["t1", "t4"]),
        ("before:11-12T09:31", ["t1", "t2", "t4"]),
        ("-after:11-12", ["t1", "t4"]),
        ("from:ann after:11-13", ["t2"]),
        ("after:13-45", []),
        ("after:02-30", []),
        ("after:yesterday", []),
    ]
    word = lambda value, no=False: {"not": no, "field": "", "value": value}
    moment = lambda *at: datetime(*at).timestamp() * 1000
    readings = [
        ("", []),
        ("OR", []),
        ("from: - \"\" after:", []),
        ("a OR OR b OR", [[word("a")], [word("b")]]),
        ("size:10", [[word("size:10")]]),
        ("-From:Ann", [[word("from:ann", True)]]),
        ('-file:"My File"', [[{"not": True, "field": "file", "value": "my file"}]]),
        ("after:11-12", [[{"not": False, "field": "after", "value": moment(2026, 11, 12)}]]),
        ('before:"2026-11-13 09:30"', [[{"not": False, "field": "before", "value": moment(2026, 11, 13, 9, 30)}]]),
        ("after:11-13T9", [[{"not": False, "field": "after", "value": moment(2026, 11, 13, 9)}]]),
    ]
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{port}"
        wait_until(lambda: get_json(f"{base}/paper") is not None)
        browser = chrome.launch()
        browser.navigate(base)
        wait_until(lambda: browser.execute_script('return document.querySelector("#comment-search") !== null'))
        found, read, loads = browser.execute_script('''const [comments, queries, texts] = arguments;
          return import("/static/shared/comment-search.js").then(({ parseSearch, meetsSearch }) => [
            queries.map((query) => comments.filter((comment) => meetsSearch(comment, parseSearch(query, 2026), {
              me: () => "Dana Cho", words: () => [], files: (each) => [each.anchor.file], said: (each) => each.thread }))
              .map((comment) => comment.id)),
            texts.map((text) => parseSearch(text, 2026)),
            performance.getEntriesByType("resource").filter((entry) => new URL(entry.name).pathname.endsWith("/viewer.js")).length]);''',
            script_args=[comments, [query for query, _ in cases], [text for text, _ in readings]])
        # The search stands on its own: importing it read the page's viewer.js no second time.
        assert loads == 1
        assert dict(zip([query for query, _ in cases], found)) == dict(cases)
        assert read == [reading for _, reading in readings]
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


# What markdown.js draws of a text, as HTML, and the words it leaves without their marks.
OPENS = 'target="_blank" rel="noopener"'
MARKDOWN = [
    ("Plain words.\nA line under them.\n\nA second paragraph.", None, None),
    ("**Fixed.** The caption says *what* and _why_.",
     "<strong>Fixed.</strong> The caption says <em>what</em> and <em>why</em>.", "Fixed. The caption says what and why."),
    ("**그림 2**의 캡션과 `x`를 *강조*합니다", "<strong>그림 2</strong>의 캡션과 <code>x</code>를 <em>강조</em>합니다",
     "그림 2의 캡션과 x를 강조합니다"),
    ("Use `snake_case_names` and *a **bold** word*.",
     "Use <code>snake_case_names</code> and <em>a <strong>bold</strong> word</em>.", "Use snake_case_names and a bold word."),
    ("Changes:\n- one\n- **two**\n  - under two\n  goes on\n1. first\n2. second",
     "Changes:\n<ul><li>one</li><li><strong>two</strong><ul><li>under two\ngoes on</li></ul></li></ul>"
     "<ol><li>first</li><li>second</li></ol>",
     "Changes:\n• one\n• two\n  • under two\n    goes on\n1. first\n2. second"),
    ("Intro\n\n3. third\n4. fourth\n\nOutro", 'Intro\n\n<ol start="3"><li>third</li><li>fourth</li></ol>\nOutro',
     "Intro\n\n3. third\n4. fourth\n\nOutro"),
    ("Before\n```latex\n\\caption{Tea, $a*b*c$.}\n**not bold**\n```\nAfter",
     "Before\n<pre><code>\\caption{Tea, $a*b*c$.}\n**not bold**</code></pre>After",
     "Before\n\\caption{Tea, $a*b*c$.}\n**not bold**\nAfter"),
    ("## Summary\nDone.", "<div><strong>Summary</strong></div>Done.", "Summary\nDone."),
    ("[the guide](https://example.com/a_b) and https://example.org/x_y. (see https://example.com/page)",
     f'<a href="https://example.com/a_b" {OPENS}>the guide</a> and <a href="https://example.org/x_y" {OPENS}>'
     f'https://example.org/x_y</a>. (see <a href="https://example.com/page" {OPENS}>https://example.com/page</a>)',
     "the guide and https://example.org/x_y. (see https://example.com/page)"),
    (r"$f^*$ and $x^{2}_{i}$ in **bold $a_b$**, and set apart: $$ \frac{a}{b} $$",
     '<span class="math" title="f^*">$f^*$</span> and <span class="math" title="x^{2}_{i}">$x^{2}_{i}$</span> in '
     '<strong>bold <span class="math" title="a_b">$a_b$</span></strong>, and set apart: '
     r'<span class="math display" title="\frac{a}{b}">$$ \frac{a}{b} $$</span>',
     r"$f^*$ and $x^{2}_{i}$ in bold $a_b$, and set apart: $$ \frac{a}{b} $$"),
    # Tables: the cells' own marks, sides, a | in code, in math and escaped, a line break in a cell,
    # rows with too few and too many cells, and one under a list's item.
    ("Compared:\n\n| | **PDA** | Ours |\n|---|:-:|--:|\n| 보는 범위 | `a|b` | $|x|$ |\n| c\\|d | one<br>two |\nAfter",
     'Compared:\n\n<div class="table"><table><thead><tr><th></th><th style="text-align: center;"><strong>PDA</strong></th>'
     '<th style="text-align: right;">Ours</th></tr></thead><tbody><tr><td>보는 범위</td><td style="text-align: center;">'
     '<code>a|b</code></td><td style="text-align: right;"><span class="math" title="|x|">$|x|$</span></td></tr>'
     '<tr><td>c|d</td><td style="text-align: center;">one\ntwo</td><td style="text-align: right;"></td></tr></tbody></table></div>After',
     "Compared:\n\n | PDA | Ours\n보는 범위 | a|b | $|x|$\nc|d | one two | \nAfter"),
    ("- item\n\n  a | b\n  --|--\n  1 | 2 | 3\n  a/long/path/to/a/file.tex | it` | `s",
     '<ul><li>item</li></ul>\n<div class="table"><table><thead><tr><th>a</th><th>b</th></tr></thead><tbody>'
     '<tr><td>1</td><td>2 | 3</td></tr><tr><td class="long">a/long/path/to/a/file.tex</td><td>it` | `s</td></tr></tbody></table></div>',
     "• item\n\na | b\n1 | 2 | 3\na/long/path/to/a/file.tex | it` | `s"),
    # Written as they are.
    ("a | b\nc | d\n\n| one |\n| two |\n\na | b\n---\n\n| a | b |\n|---|", None, None),
    ("− a | b\n---|---", None, None),
    ("snake_case_names, __init__, a*b*c, 2*3, x * y", None, None),
    (r"\$y$ costs $5 and $10, US$5 to US$10, and $ alone", None, None),
    ("tex_mcp_web/static/shared/comment-panel.js, src/*.js and lib/*.ts, C:\\tea\\*.txt", None, None),
    ("\\*not italic\\*, \\_x\\_, **unclosed and *half, it`s, `code`s", None, None),
    ("``quoted'' and ``again'', `single' and `other'", None, None),
    ("#### Four\n#hashtag\n+ not a bullet\n2026-11-13", None, None),
    ("Rejected suggestion.\n− Tea is *served*.\n+ Tea is **poured**.", None, None),
    ("[run](javascript:alert(1)) [page](data:text/html,hi) [file](ftp://example.com/f) javascript:alert(1)", None, None),
    ("<b>bold</b> <img src=x onerror=alert(1)> &amp;", None, None),
]


@needs_browser
def test_markdown_draws_an_agents_marks_and_leaves_the_rest_as_written(tmp_path: Path) -> None:
    """A comment's words are drawn as markdown: bold, italic, code, links, fenced code, tables, lists one
    level deep and one under it, # to ### as a bold line, and math between $ and $ or $$ and $$,
    each line where it was written. Math shows as written until KaTeX draws it, and stays so
    where KaTeX cannot read it. Everything else stays as written: words with underscores,
    prices, paths, backslashes, LaTeX quotes, HTML, a link to anything but http or https, and
    the − and + lines of a suggestion. Text with no marks comes back as one text node. The words
    without their marks keep the lines, a bullet as •, and math as written."""
    (tmp_path / "paper.tex").write_text(PAPER, encoding="utf-8")
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(f"main: paper.tex\nport: {port}\n", encoding="utf-8")
    shared = SharedProjectServer(load_config(config_path))
    browser = None
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{port}"
        wait_until(lambda: get_json(f"{base}/paper") is not None)
        browser = chrome.launch()
        browser.navigate(base)
        wait_until(lambda: browser.execute_script('return document.querySelector("#comment-search") !== null'))
        drawn = browser.execute_script('''return import("/static/shared/markdown.js").then(({ renderMarkdown, renderWords }) =>
          arguments[0].map((text) => {
            const box = document.createElement("div");
            box.append(renderMarkdown(text));
            return { html: box.innerHTML, nodes: box.childNodes.length, text: renderWords(text).textContent };
          }));''', script_args=[[text for text, _, _ in MARKDOWN]])
        for (text, html, words), got in zip(MARKDOWN, drawn):
            if html is None:
                assert (got["nodes"], got["text"]) == (1, text)
                assert got["html"] == text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            else:
                assert (got["html"], got["text"]) == (html, words)
        # KaTeX draws each formula once it has loaded, its source on hover; one it cannot read
        # stays as written. The words alone draw their math too, a formula set apart in the line.
        browser.execute_script('''import("/static/shared/markdown.js").then(({ renderMarkdown, renderWords }) => {
          const box = document.createElement("div");
          box.id = "math-box";
          box.append(renderMarkdown(arguments[0]));
          const words = document.createElement("div");
          words.id = "words-box";
          words.append(renderWords(arguments[1]));
          document.body.append(box, words);
        });''', script_args=[r"$x^2$ and $\frac{1}{$", r"**Since** $$ a+b $$ holds"])
        wait_until(lambda: browser.execute_script('return document.querySelectorAll("#math-box .katex, #words-box .katex").length === 2'))
        spans = browser.execute_script('''return Array.from(document.querySelectorAll("#math-box .math"), (span) =>
          [span.title, span.querySelector(".katex") ? null : span.textContent]);''')
        assert spans == [["x^2", None], [r"\frac{1}{", r"$\frac{1}{$"]]
        assert browser.execute_script('''const box = document.querySelector("#words-box");
          return [box.querySelector("strong, .katex-display, .display") === null, box.firstChild.data];''') == [True, "Since "]
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


@needs_browser
def test_scroll_to_show_scrolls_the_box_around_an_element_and_no_box_outside_it(tmp_path: Path) -> None:
    """scrollToShow brings an element into view by the box that scrolls around it, in its own
    document. A box around that one which lets no one scroll it stays where it is, also when
    the element is in a frame: scrollIntoView scrolled such boxes up to the browser's window,
    and in Safari the whole review page moved up when a comment was shown."""
    (tmp_path / "paper.tex").write_text(PAPER, encoding="utf-8")
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(f"main: paper.tex\nport: {port}\n", encoding="utf-8")
    shared = SharedProjectServer(load_config(config_path))
    browser = None
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{port}"
        wait_until(lambda: get_json(f"{base}/paper") is not None)
        browser = chrome.launch()
        browser.navigate(base)
        wait_until(lambda: browser.execute_script('return document.querySelector("#comment-search") !== null'))
        # A box that hides what overflows it, holding a list that scrolls and a frame, each
        # taller than the box, with a line far down in each.
        browser.execute_script('''
          const outer = document.createElement("div");
          outer.id = "reveal-outer";
          outer.style.cssText = "position: fixed; top: 0; left: 0; width: 300px; height: 200px; overflow: hidden; z-index: 99;";
          const list = document.createElement("div");
          list.id = "reveal-list";
          list.style.cssText = "height: 300px; overflow: auto;";
          list.innerHTML = '<div style="height: 1000px"></div><p id="reveal-line">line</p><div style="height: 1000px"></div>';
          const frame = document.createElement("iframe");
          frame.id = "reveal-frame";
          frame.style.cssText = "display: block; width: 280px; height: 300px; border: 0;";
          frame.srcdoc = '<body style="margin: 0"><div style="height: 1000px"></div><p id="far">far</p><div style="height: 1000px"></div></body>';
          outer.append(list, frame);
          document.body.append(outer);''')
        wait_until(lambda: browser.execute_script(
            'return document.querySelector("#reveal-frame").contentDocument?.querySelector("#far") != null'))
        placed = browser.execute_script('''return import("/static/shared/dom.js").then(({ scrollToShow }) => {
          const outer = document.querySelector("#reveal-outer");
          const list = document.querySelector("#reveal-list");
          const line = document.querySelector("#reveal-line");
          scrollToShow(line, { block: "center" });
          const inList = line.getBoundingClientRect().top - list.getBoundingClientRect().top;
          const afterList = [outer.scrollTop, Math.round(inList + line.offsetHeight / 2)];
          list.scrollTop = 0;
          const frame = document.querySelector("#reveal-frame");
          const far = frame.contentDocument.querySelector("#far");
          scrollToShow(far, { block: "start" });
          return [afterList, outer.scrollTop, document.scrollingElement.scrollTop,
                  Math.round(far.getBoundingClientRect().top), frame.contentDocument.scrollingElement.scrollTop > 0];
        });''')
        # The line's middle is the list's, to a pixel: Safari rounds the scroll a pixel off.
        (outer, middle), *rest = placed
        assert outer == 0 and abs(middle - 150) <= 1 and rest == [0, 0, 0, True], placed
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


@needs_browser
def test_an_agents_reply_shows_its_markdown_and_a_closed_card_its_words(tmp_path: Path) -> None:
    """An opened card draws a reply's bold, list and code, the list on the line under the words
    before it. A closed card shows the same words without their marks, and the search finds
    the reply by what is stored. The record of a rejected suggestion quotes the file's text and
    is drawn as stored."""
    (tmp_path / "paper.tex").write_text(PAPER, encoding="utf-8")
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(f"main: paper.tex\nport: {port}\n", encoding="utf-8")
    shared = SharedProjectServer(load_config(config_path))
    browser = None
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{port}"
        asked = post_json(f"{base}/comments", {"anchor": {"kind": "paper"}, "text": "Shorten the caption."})["id"]
        shared.server.comments.reply(asked, "**Done.** The caption is shorter.\n- Cut `the second sentence`\n- Kept the label",
                                     author="agent")
        turned = post_suggested(base, shared, {"anchor": {
            "kind": "source_range", "file": "paper.tex", "line_start": 4, "line_end": 4, "column_start": 0, "column_end": 12},
            "text": "Reword this."}, "Hello world.", "Hello **world**\n- again.")
        record = shared.server.comments.reject_suggestion(turned["id"], turned["updated"]).thread[-1].text
        assert record == "Rejected suggestion.\n− Hello world.\n+ Hello **world**\n- again."
        browser = chrome.launch()
        browser.navigate(base)
        card = f'document.querySelector(\'[data-comment-id="{asked}"]\')'
        wait_until(lambda: browser.execute_script(f'return {card}?.querySelector(".cmt-latest")?.textContent')
                   == "agent  Done. The caption is shorter.\n• Cut the second sentence\n• Kept the label")
        browser.execute_script('const box = document.querySelector("#comment-search"); box.value = arguments[0];'
                               ' box.dispatchEvent(new Event("input"))', script_args=['"**done.** the caption"'])
        wait_until(lambda: browser.execute_script('return [...document.querySelectorAll("#comments-list .cmt")]'
                                                  '.map((each) => each.dataset.commentId)') == [asked])
        browser.execute_script(f"{card}.querySelector('.cmt-head').click()")
        reply = f"{card}.querySelector('.thread-entry.author-agent .thread-text')"
        wait_until(lambda: browser.execute_script(f"return {reply}?.querySelector('strong')?.textContent") == "Done.")
        assert browser.execute_script(f"return [...{reply}.querySelectorAll('ul > li')].map((item) => item.textContent)") \
            == ["Cut the second sentence", "Kept the label"]
        assert browser.execute_script(f"return {reply}.querySelector('li code').textContent") == "the second sentence"
        assert "*" not in browser.execute_script(f"return {reply}.textContent")
        # The line break before the list is the one that ends the line above, with no empty line.
        gap, line = browser.execute_script(f"const bold = {reply}.querySelector('strong').getBoundingClientRect();"
                                           f" return [{reply}.querySelector('ul').getBoundingClientRect().top - bold.bottom, bold.height]")
        assert -1 <= gap < line / 2
        # A table too wide for the card scrolls across in its own box, and the list stays still.
        shared.server.comments.reply(asked, "| " + " | ".join(["Measured"] * 12) + " |\n" + "|---" * 12 + "|", author="agent")
        wide = f"{card}.querySelector('.thread-text .table')"
        wait_until(lambda: browser.execute_script(f"return {wide} !== null"))
        assert browser.execute_script(f"const list = document.querySelector('#comments-list'), box = {wide};"
                                      " return [box.scrollWidth > box.clientWidth, list.scrollWidth <= list.clientWidth]") == [True, True]
        # The record, opened, is the text stored.
        rejected = f"document.querySelector('[data-comment-id=\"{turned['id']}\"]')"
        browser.execute_script("const box = document.querySelector('#comment-search'); box.value = '';"
                               " box.dispatchEvent(new Event('input'))")
        wait_until(lambda: browser.execute_script(f"return {rejected} !== null"))
        browser.execute_script(f"{rejected}.querySelector('.cmt-head').click()")
        wait_until(lambda: browser.execute_script(
            f"const text = [...{rejected}.querySelectorAll('.thread-text')].at(-1);"
            " return text && [text.textContent, text.childElementCount]") == [record, 0])
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


@needs_browser
def test_a_day_in_the_search_and_on_the_cards_is_the_browsers_own(tmp_path: Path) -> None:
    """The cards say when each entry was written on the browser's clock, and after: and before:
    name days and minutes on that clock: a browser in Honolulu reads 03:00 UTC on 11-14 as
    11-13 17:00, whatever the server's own time zone."""
    (tmp_path / "paper.tex").write_text(PAPER, encoding="utf-8")
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(f"main: paper.tex\nport: {port}\n", encoding="utf-8")
    shared = SharedProjectServer(load_config(config_path))
    browser = None
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{port}"
        wait_until(lambda: get_json(f"{base}/paper") is not None)
        add = lambda text: post_json(f"{base}/comments", {"anchor": {"kind": "paper"}, "text": text})["id"]
        early, late = add("Written in the morning."), add("Written in the afternoon.")
        # In Honolulu, ten hours behind UTC, both are on 11-13; in UTC the second is on 11-14,
        # and east of UTC from nine hours ahead both are.
        stamp(tmp_path / ".tex-mcp-web" / "comments.json",
              {early: ["2026-11-13T20:00:00+00:00"], late: ["2026-11-14T03:00:00+00:00"]})
        browser = chrome.launch()
        time_zone(browser, "Pacific/Honolulu")
        browser.navigate(base)
        script = browser.execute_script
        show_view(browser, "all")
        listed = lambda: sorted(script(
            'return [...document.querySelectorAll("#comments-list [data-comment-id]")].map((c) => c.dataset.commentId)'))
        wait_until(lambda: listed() == sorted([early, late]))
        for cid in (early, late):
            script(f'document.querySelector(\'[data-comment-id="{cid}"] .cmt-head\').click()')
        when = lambda cid: script(f'return document.querySelector(\'[data-comment-id="{cid}"] .thread-meta span\')'
                                  '?.textContent ?? ""')
        wait_until(lambda: when(early) and when(late))
        assert [when(early), when(late)] == ["human · 11-13 10:00", "human · 11-13 17:00"]
        cases = [
            ("after:11-13", [early, late]),
            ("after:11-14", []),
            ("before:11-14", [early, late]),
            ("before:11-13", []),
            ('after:"11-13 17:00"', [late]),
            ("before:11-13T17", [early]),
        ]
        for query, expected in cases:
            script('const box = document.querySelector("#comment-search"); box.value = arguments[0];'
                   ' box.dispatchEvent(new Event("input"))', script_args=[query])
            wait_until(lambda: listed() == sorted(expected)
                       or (not expected and "No comments match" in script('return document.querySelector("#comments-list").textContent')))
            assert listed() == sorted(expected), query
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


@needs_browser
def test_the_sort_list_orders_each_tab_and_its_search_and_the_keys_follow(tmp_path: Path) -> None:
    """Beside the views, the sort list puts the list in paper order, latest first or oldest
    first, by when each thread was last written in, in a view and in a search alike. j, k and a
    range follow the order shown, o steps to the next order, and each comment tab keeps its own
    across a reload. The row stays one line: the list shrinks to its icon before the word on
    Resolve goes, then waits behind the dots before Expand all does."""
    from tex_mcp_web.comments import CommentStore, PaperAnchor

    (tmp_path / "paper.tex").write_text(PAPER, encoding="utf-8")
    store = tmp_path / ".tex-mcp-web" / "comments.json"
    kept = CommentStore(store)
    first = kept.add(PaperAnchor(), "First request, on the abstract.")
    kept.reply(first.id, "Still waiting on this request.", "human")
    second = kept.add(PaperAnchor(), "Second request, on the figures.")
    third = kept.add(PaperAnchor(), "Third request, on the tables.")
    leaf = kept.add(PaperAnchor(), "A co-author's note.", name="Ann Lee")
    # The first was written first and answered last, so the three orders all differ.
    stamp(store, {first.id: [local_moment(11, 1), local_moment(11, 12)], second.id: [local_moment(11, 5)],
                  third.id: [local_moment(11, 8)], leaf.id: [local_moment(11, 2)]})
    (tmp_path / ".tex-mcp-web" / "overleaf-imported.json").write_text(
        json.dumps({"t1": {"comment": leaf.id, "entries": {}}}), encoding="utf-8")
    ids = {first.id: "first", second.id: "second", third.id: "third", leaf.id: "leaf"}
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(f"main: paper.tex\nport: {port}\n", encoding="utf-8")
    shared = SharedProjectServer(load_config(config_path))
    browser = None
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{port}"
        wait_until(lambda: get_json(f"{base}/paper") is not None)
        browser = chrome.launch()
        browser.set_window_rect(x=0, y=0, width=1500, height=1000)
        browser.navigate(base)
        script = lambda code, *args: browser.execute_script(code, script_args=args)
        listed = lambda: [ids[card] for card in script(
            'return [...document.querySelectorAll("#comments-list .cmt")].map((c) => c.dataset.commentId)')]
        sorted_by = lambda value: script('const s = document.querySelector("#comment-sort"); s.value = arguments[0];'
                                         ' s.dispatchEvent(new Event("change"));', value)
        shown_sort = lambda: script('return [document.querySelector("#comment-sort").value,'
                                    ' document.querySelector("#comment-sort-name").textContent]')
        show_view(browser, "open")
        wait_until(lambda: listed() == ["first", "second", "third"])
        assert shown_sort() == ["paper", "paper order"]
        sorted_by("latest")
        wait_until(lambda: listed() == ["first", "third", "second"])
        sorted_by("oldest")
        wait_until(lambda: listed() == ["second", "third", "first"])
        # A search is ordered by the same list, and keeps its words while the order changes. In
        # paper order it keeps the server's order, as the open view does. The view list reads
        # "all" while words are in the box.
        script('const box = document.querySelector("#comment-search"); box.value = "request";'
               ' box.dispatchEvent(new Event("input"))')
        searched = lambda: (listed(), script('return document.querySelector("#comment-filter").value'))
        try:
            wait_until(lambda: searched() == (["second", "third", "first"], "all"))
        except AssertionError:
            raise AssertionError(f"the search shows {searched()}") from None
        sorted_by("latest")
        wait_until(lambda: listed() == ["first", "third", "second"])
        sorted_by("paper")
        wait_until(lambda: listed() == ["first", "second", "third"])
        assert script('return document.querySelector("#comment-search").value') == "request"
        # The keys go down the list as it is shown: j rings the first and the second, and a range
        # from the first stretched by j picks the two at the top.
        sorted_by("latest")
        wait_until(lambda: listed() == ["first", "third", "second"])
        ringed = lambda: ids.get(script('return document.querySelector(".cmt.is-focused")?.dataset.commentId ?? ""'))
        script('document.querySelector("#comments-list").focus()')
        type_keys(browser, ["j"])
        wait_until(lambda: ringed() == "first")
        type_keys(browser, ["j"])
        wait_until(lambda: ringed() == "third")
        type_keys(browser, ["k", "v", "j", "x"])
        wait_until(lambda: sorted(ids[card] for card in script(
            'return [...document.querySelectorAll(".cmt")].filter((c) => c.querySelector(".comment-pick").checked)'
            '.map((c) => c.dataset.commentId)')) == ["first", "third"])
        # o steps through the orders, round to the first, and the Keys page of Help lists it.
        for order, name, shown in [("oldest", "oldest first", ["second", "third", "first"]),
                                   ("paper", "paper order", ["first", "second", "third"]),
                                   ("latest", "latest first", ["first", "third", "second"])]:
            type_keys(browser, ["o"])
            wait_until(lambda: shown_sort() == [order, name] and listed() == shown)
        type_keys(browser, ["?"])
        wait_until(lambda: script('return document.querySelector("#help-dialog").open'))
        assert "Next sort order (paper order, latest first, oldest first)" in script(
            'return document.querySelector("#keys-list").textContent')
        script('document.querySelector("#help-dialog").close()')
        # The leaf tab keeps an order of its own, and a reload brings each tab's back.
        script('document.querySelector(\'.tab-btn[data-tab="overleaf-comments"]\').click()')
        wait_until(lambda: shown_sort() == ["paper", "paper order"])
        sorted_by("oldest")
        browser.refresh()
        wait_until(lambda: shown_sort() == ["latest", "latest first"])
        show_view(browser, "open")
        wait_until(lambda: listed() == ["first", "third", "second"])
        script('document.querySelector(\'.tab-btn[data-tab="overleaf-comments"]\').click()')
        wait_until(lambda: shown_sort() == ["oldest", "oldest first"])
        script('document.querySelector(\'.tab-btn[data-tab="comments"]\').click()')
        wait_until(lambda: shown_sort() == ["latest", "latest first"])
        # However narrow the panel, the row stays one line. The sort list shows its words, then
        # its icon alone, with the list lying over the icon, while the word on Resolve stays;
        # the word goes before the list waits behind the dots, and Expand all goes there only
        # after it.
        steps = script('''return (async () => {
          const layout = document.querySelector(".layout");
          const row = document.querySelector(".filter-row");
          const sort = document.querySelector("#comment-sort-pick");
          const frame = () => new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done)));
          const seen = [];
          for (let width = 700; width >= 240; width -= 5) {
            layout.style.setProperty("--tex-mcp-sidebar-width", `${width}px`);
            await frame();
            const icon = sort.querySelector(".sort-icon").getBoundingClientRect();
            const list = sort.querySelector("select").getBoundingClientRect();
            seen.push({
              width, line: row.scrollWidth <= row.clientWidth && row.getBoundingClientRect().height < 40,
              sort: sort.closest(".comment-rare-group") ? "behind" : icon.width > 0 ? "icon" : "words",
              over: icon.width > 0 && Math.abs(icon.left - list.left) < 1 && Math.abs(icon.right - list.right) < 1
                && getComputedStyle(sort.querySelector("select")).opacity === "0",
              fold: document.querySelector("#fold-all-btn").closest(".comment-rare-group") !== null,
              words: getComputedStyle(document.querySelector("#resolve-picked-btn .wide-label")).display !== "none",
            });
          }
          layout.style.removeProperty("--tex-mcp-sidebar-width");
          return seen;
        })();''')
        assert all(step["line"] for step in steps), steps
        states = [step["sort"] for step in steps]
        assert states[0] == "words" and states[-1] == "behind" and "icon" in states, states
        assert states == sorted(states, key=["words", "icon", "behind"].index), states
        assert all(step["over"] for step in steps if step["sort"] == "icon"), steps
        words = [step["words"] for step in steps]
        assert words == sorted(words, reverse=True), steps
        assert all(step["words"] for step in steps if step["sort"] == "words"), steps
        assert any(step["sort"] == "icon" and step["words"] for step in steps), steps
        assert any(step["sort"] == "icon" and not step["words"] for step in steps), steps
        assert all(not step["words"] for step in steps if step["sort"] == "behind"), steps
        assert all(step["sort"] == "behind" for step in steps if step["fold"]) and steps[-1]["fold"], steps
        assert any(step["sort"] == "behind" and not step["fold"] for step in steps), steps
        # Behind the dots it is the list with its words, and an order chosen there closes them.
        script('document.querySelector(".layout").style.setProperty("--tex-mcp-sidebar-width", "240px")')
        wait_until(lambda: script('return document.querySelector("#comment-sort-pick").closest(".comment-rare-group") !== null'))
        browser.find_element("css selector", "#comment-rare-btn").click()
        assert script('return document.querySelector("#comment-sort").getBoundingClientRect().width > 60')
        sorted_by("oldest")
        wait_until(lambda: listed() == ["second", "third", "first"])
        assert script('return document.querySelector("#comment-rare").classList.contains("open")') is False
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


@needs_browser
def test_a_reviewer_finds_a_co_authors_thread_by_its_writer_file_and_day(tmp_path: Path) -> None:
    """Several co-authors wrote threads on Overleaf. The reviewer remembers that one of them
    wrote about a step in 2_main.tex around a certain day: in the search box, focused, the
    conditions show under it. from: offers the tab's writers, file: typed by hand its files,
    and after: waits for a day. The thread found, the reviewer opens it and asks about it in a
    private reply."""
    from tex_mcp_web.comments import CommentStore, ResolvedSource, SourceRangeAnchor, capture_source_selector

    (tmp_path / "paper.tex").write_text(
        "\\documentclass{article}\n\\begin{document}\n\\input{1_intro}\n\\input{2_main}\n\\end{document}\n",
        encoding="utf-8")
    (tmp_path / "1_intro.tex").write_text("We open with a question.\nIt is old.\n", encoding="utf-8")
    (tmp_path / "2_main.tex").write_text(
        "Theorem one holds.\nBy induction on n, the claim follows.\nThe second display ends here.\n", encoding="utf-8")
    store = tmp_path / ".tex-mcp-web" / "comments.json"
    kept = CommentStore(store)

    def thread(file, line, name, text):
        return kept.add(SourceRangeAnchor(file=file, line_start=line, line_end=line), text,
                        resolved_source=ResolvedSource(file=file, line_start=line, line_end=line),
                        source_selector=capture_source_selector(tmp_path / file, line, line), name=name)

    early = thread("2_main.tex", 1, "Mina Seo", "Is the constant in Theorem one tight?")
    sought = thread("2_main.tex", 2, "Mina Seo", "This step skips the induction base.")
    elsewhere = thread("1_intro.tex", 1, "Mina Seo", "Shorten the opening.")
    other = thread("2_main.tex", 3, "Jun Ito", "Typo in the second display.")
    replied = thread("1_intro.tex", 2, "Leo Park", "Which question?")
    kept.reply(replied.id, "The old one, I think.", "human", name="Jun Ito")
    stamp(store, {early.id: [local_moment(11, 4)], sought.id: [local_moment(11, 12, 10, 15)],
                  elsewhere.id: [local_moment(11, 12, 11)], other.id: [local_moment(11, 13, 9)],
                  replied.id: [local_moment(11, 6), local_moment(11, 7)]})
    (tmp_path / ".tex-mcp-web" / "overleaf-imported.json").write_text(json.dumps(
        {f"t{n}": {"comment": comment.id, "entries": {}} for n, comment in enumerate([early, sought, elsewhere, other, replied])}),
        encoding="utf-8")
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(f"main: paper.tex\nport: {port}\n", encoding="utf-8")
    shared = SharedProjectServer(load_config(config_path))
    browser = None
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{port}"
        wait_until(lambda: get_json(f"{base}/paper") is not None)
        browser = chrome.launch()
        browser.set_window_rect(x=0, y=0, width=1500, height=1000)
        browser.navigate(base)
        script = lambda code: browser.execute_script(code)
        listed = lambda: script('return [...document.querySelectorAll("#comments-list .cmt")].map((c) => c.dataset.commentId)')
        box = lambda: script('const box = document.querySelector("#comment-search");'
                             ' return [box.value, box.selectionStart, document.activeElement === box];')
        terms = 'return getComputedStyle(document.querySelector("#search-terms")).display !== "none"'
        offered = lambda: script('const pick = document.querySelector("#search-pick"); return pick.hidden ? null'
                                 ' : [...pick.children].map((choice) => choice.textContent)')
        leaf_tab = '.tab-btn[data-tab="overleaf-comments"]'
        wait_until(lambda: script(f"return !document.querySelector('{leaf_tab}').hidden"))
        script(f"document.querySelector('{leaf_tab}').click()")
        show_view(browser, "all")
        wait_until(lambda: len(listed()) == 5)
        # Nothing shows under the box until it has the focus.
        assert script(terms) is False
        browser.find_element("css selector", "#comment-search").click()
        wait_until(lambda: script(terms))
        assert script('return [...document.querySelectorAll("#search-terms button")].map((b) => b.textContent)') \
            == ["from:", "file:", '"phrase"', "-not", "OR", "after:", "before:", "more…"]
        # from: typed by hand lists the tab's writers. The arrows go through them, round from the
        # last to the first, and Enter completes the name, the focus kept and the list closed.
        type_keys(browser, list("from:"))
        wait_until(lambda: offered() == ["Jun Ito", "Leo Park", "Mina Seo"])
        type_keys(browser, ["", "", "", ""])
        assert script('return [...document.querySelectorAll("#search-pick [aria-selected=true]")]'
                      '.map((choice) => choice.textContent)') == ["Mina Seo"]
        type_keys(browser, [""])
        assert box() == ['from:"Mina Seo" ', 16, True] and offered() is None
        wait_until(lambda: sorted(listed()) == sorted([early.id, sought.id, elsewhere.id]))
        type_keys(browser, [""])
        wait_until(lambda: len(listed()) == 5 and script(terms) is False)
        # A click on "phrase" puts the quotes in with the cursor between them, the focus kept.
        browser.find_element("css selector", "#comment-search").click()
        browser.find_element("css selector", '#search-terms [data-insert=\'""\']').click()
        assert box() == ['""', 1, True]
        type_keys(browser, list("induction base"))
        wait_until(lambda: listed() == [sought.id])
        # Escape puts the search away, and the conditions go with the focus.
        type_keys(browser, ["\ue00c"])
        wait_until(lambda: len(listed()) == 5 and script(terms) is False)
        # from: offers the tab's writers, and a click on one completes it, in quotes.
        browser.find_element("css selector", "#comment-search").click()
        browser.find_element("css selector", '#search-terms [data-insert="from:"]').click()
        assert box() == ["from:", 5, True]
        wait_until(lambda: offered() == ["Jun Ito", "Leo Park", "Mina Seo"])
        type_keys(browser, list("se"))
        wait_until(lambda: offered() == ["Mina Seo"])
        browser.find_element("css selector", "#search-pick .search-choice").click()
        assert box() == ['from:"Mina Seo" ', 16, True]
        assert offered() is None
        wait_until(lambda: sorted(listed()) == sorted([early.id, sought.id, elsewhere.id]))
        # file: typed by hand offers the files; Escape closes the list and keeps the search, and
        # what is typed next filters it again.
        type_keys(browser, list("file:"))
        wait_until(lambda: offered() == ["1_intro.tex", "2_main.tex"])
        type_keys(browser, ["\ue00c"])
        assert offered() is None and box() == ['from:"Mina Seo" file:', 21, True]
        type_keys(browser, list("2_m"))
        wait_until(lambda: offered() == ["2_main.tex"])
        type_keys(browser, ["\ue00c"])
        type_keys(browser, list("ain"))
        wait_until(lambda: offered() == ["2_main.tex"])
        type_keys(browser, ["\ue00c"])
        wait_until(lambda: sorted(listed()) == sorted([early.id, sought.id]))
        # after: waits after its colon for the day, and lists no names.
        browser.find_element("css selector", '#search-terms [data-insert="after:"]').click()
        assert box() == ['from:"Mina Seo" file:2_main after:', 34, True]
        assert offered() is None
        type_keys(browser, list("11-12"))
        wait_until(lambda: listed() == [sought.id])
        # Enter gives the keys to the thread found: it opens, and r writes a private reply to it.
        type_keys(browser, ["\ue007"])
        assert script('return document.activeElement.id') == "comments-list" and script(terms) is False
        type_keys(browser, ["j", " "])
        wait_until(lambda: script(f'return document.querySelector(\'[data-comment-id="{sought.id}"] .cmt-reply\') !== null'))
        # Space shows its line in the source, here with no PDF yet, and gives the keys back.
        wait_until(lambda: script('const editor = ace.edit("source-editor"); return editor.getValue().startsWith("Theorem one")'
                                  ' && editor.getCursorPosition().row === 1'))
        type_keys(browser, ["r"])
        wait_until(lambda: script('return document.activeElement.classList.contains("cmt-form-input")'))
        type_keys(browser, list("Do you mean the case n = 0?"))
        type_keys(browser, [""])
        wait_until(lambda: shared.server.comments.get(sought.id).thread[-1].text == "Do you mean the case n = 0?")
        asked = shared.server.comments.get(sought.id).thread[-1]
        assert (asked.author, asked.name, asked.overleaf) == ("human", None, None)
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


def help_story(tmp_path: Path) -> dict[str, str]:
    """The co-authors' threads on Overleaf that the Search page of Help tells its example about,
    by name: Ann Lee's on three files, one on 2_main.tex written on the morning of 11-13, and
    one she wrote in on 11-10 that Ben Cho answered on 11-12. Ben Cho has one of his own."""
    from tex_mcp_web.comments import CommentStore, ResolvedSource, SourceRangeAnchor, capture_source_selector

    (tmp_path / "paper.tex").write_text(
        "\\documentclass{article}\n\\begin{document}\n\\input{1_intro}\n\\input{2_main}\n\\input{3_results}\n"
        "\\end{document}\n", encoding="utf-8")
    (tmp_path / "1_intro.tex").write_text("We open with a question.\n", encoding="utf-8")
    (tmp_path / "2_main.tex").write_text(
        "The constant is two.\nLet n be large.\nBy induction on n, the claim follows.\n", encoding="utf-8")
    (tmp_path / "3_results.tex").write_text("The table lists every run.\n", encoding="utf-8")
    store = tmp_path / ".tex-mcp-web" / "comments.json"
    kept = CommentStore(store)

    def thread(file, line, name, text):
        return kept.add(SourceRangeAnchor(file=file, line_start=line, line_end=line), text,
                        resolved_source=ResolvedSource(file=file, line_start=line, line_end=line),
                        source_selector=capture_source_selector(tmp_path / file, line, line), name=name)

    made = {
        "intro": thread("1_intro.tex", 1, "Ann Lee", "Could the opening be shorter?"),
        "constant": thread("2_main.tex", 1, "Ann Lee", "Is this constant tight?"),
        "define": thread("2_main.tex", 2, "Ann Lee", "Define n before using it."),
        "sought": thread("2_main.tex", 3, "Ann Lee", "This step skips the base case."),
        "runs": thread("3_results.tex", 1, "Ann Lee", "Which runs are in this table?"),
        "typo": thread("2_main.tex", 3, "Ben Cho", "Typo in the second display."),
    }
    kept.reply(made["runs"].id, "All of them.", "human", name="Ben Cho")
    stamp(store, {made["intro"].id: [local_moment(11, 5, 10)], made["constant"].id: [local_moment(11, 9, 15)],
                  made["define"].id: [local_moment(11, 12, 16, 40)], made["sought"].id: [local_moment(11, 13, 10, 20)],
                  made["runs"].id: [local_moment(11, 10, 11), local_moment(11, 12, 9, 15)],
                  made["typo"].id: [local_moment(11, 13, 10, 5)]})
    (tmp_path / ".tex-mcp-web" / "overleaf-imported.json").write_text(json.dumps(
        {f"t{n}": {"comment": comment.id, "entries": {}} for n, comment in enumerate(made.values())}), encoding="utf-8")
    return {name: comment.id for name, comment in made.items()}


@needs_browser
def test_help_opens_from_the_menu_and_the_question_mark_on_the_page_shown_last(tmp_path: Path) -> None:
    """Help opens from the ⋯ menu, from ? and from more… under the search box, which opens its
    Search page. Its four pages go by tabs, which the arrow keys, Home and End move through,
    round from the last to the first. Each page opens at its top, and the page shown last
    opens next time, after a reload too. Its text follows the size Settings chooses."""
    (tmp_path / "paper.tex").write_text(PAPER, encoding="utf-8")
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(f"main: paper.tex\nport: {port}\n", encoding="utf-8")
    shared = SharedProjectServer(load_config(config_path))
    browser = None
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{port}"
        wait_until(lambda: get_json(f"{base}/paper") is not None)
        browser = chrome.launch()
        browser.set_window_rect(width=1100, height=700)
        browser.navigate(base)
        script = lambda code, *args: browser.execute_script(code, script_args=args)
        wait_until(lambda: script('return document.querySelector("#comments-list") !== null'))
        shown = lambda: script('''const d = document.querySelector("#help-dialog");
          const tab = document.querySelector('#help-tabs [aria-selected="true"]');
          return d.open ? [tab.dataset.page, document.activeElement === tab,
                           [...document.querySelectorAll(".help-page")].filter((p) => !p.hidden).map((p) => p.id),
                           document.querySelector("#help-pages").scrollTop] : null''')
        close = lambda: script('document.querySelector("#help-dialog").close(); document.activeElement.blur();')
        assert script('return document.querySelector("#help-btn").textContent') == "Help (?)"
        browser.find_element("css selector", "#more-btn").click()
        browser.find_element("css selector", "#help-btn").click()
        wait_until(lambda: shown() == ["start", True, ["help-start"], 0])
        assert script('return document.querySelector("#help-title").textContent') == "Help"
        assert script('return [...document.querySelectorAll("#help-tabs [role=tab]")].map((t) => t.textContent)') \
            == ["Start here", "Search", "Overleaf", "Keys"]
        # Right and Left go round the tabs, and Home and End go to the ends.
        for key, page in [("\ue014", "search"), ("\ue014", "overleaf"), ("\ue014", "keys"), ("\ue014", "start"),
                          ("\ue012", "keys"), ("\ue011", "start"), ("\ue010", "keys")]:
            type_keys(browser, [key])
            wait_until(lambda: shown() == [page, True, [f"help-{page}"], 0])
        # A page scrolled down opens at its top next time, and ? opens the page shown last.
        browser.find_element("css selector", "#help-tab-search").click()
        # The page is put at its top a frame after the tab is chosen.
        script('return new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(done)))')
        script('document.querySelector("#help-pages").scrollTop = 300')
        assert script('return document.querySelector("#help-pages").scrollTop') > 0
        close()
        type_keys(browser, ["?"])
        wait_until(lambda: shown() == ["search", True, ["help-search"], 0])
        close()
        browser.refresh()
        wait_until(lambda: script('return document.querySelector("#comments-list") !== null'))
        type_keys(browser, ["?"])
        wait_until(lambda: (shown() or [None])[0] == "search")
        # The text follows the size Settings chooses, as the other dialogs do.
        size = lambda: script('return parseFloat(getComputedStyle(document.querySelector("#help-search p")).fontSize)')
        at_100 = size()
        script('document.querySelector("[data-text-choice=\'130\']").click()')
        assert size() == pytest.approx(at_100 * 1.3, abs=0.1)
        script('document.querySelector("[data-text-choice=\'100\']").click()')
        # more… under the search box opens the Search page, whichever page was shown last.
        browser.find_element("css selector", "#help-tab-keys").click()
        close()
        browser.find_element("css selector", "#comment-search").click()
        wait_until(lambda: script('return !document.querySelector("#search-terms").hidden'))
        assert script('return document.querySelector("#search-help-btn").textContent') == "more…"
        browser.find_element("css selector", "#search-help-btn").click()
        wait_until(lambda: shown() == ["search", True, ["help-search"], 0])
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


@needs_browser
def test_the_search_examples_in_help_find_what_help_says(tmp_path: Path) -> None:
    """The Search page's example, typed into the search box of the leaf tab step by step, lists
    what each step says: Ann Lee's threads, those on 2_main.tex, the two with a message from
    11-12 on and one before 11-14, and the one from that morning. A thread Ann wrote in on 11-10
    that Ben Cho answered on 11-12 meets from:ann after:11-12, as the notes say. Every other
    example on the page reads as the condition its row names."""
    from datetime import datetime

    ids = help_story(tmp_path)
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(f"main: paper.tex\nport: {port}\n", encoding="utf-8")
    shared = SharedProjectServer(load_config(config_path))
    browser = None
    names = {cid: name for name, cid in ids.items()}
    steps = [
        ("from:ann", ["intro", "constant", "define", "sought", "runs"]),
        ("from:ann file:2_main", ["constant", "define", "sought"]),
        ("from:ann file:2_main after:11-12 before:11-14", ["define", "sought"]),
        ("from:ann file:2_main after:11-13T09 before:11-13T12", ["sought"]),
    ]
    year = datetime.now().year
    word = lambda value, no=False: {"not": no, "field": "", "value": value}
    term = lambda field, value, no=False: {"not": no, "field": field, "value": value}
    moment = lambda *at: datetime(year, *at).timestamp() * 1000
    # What each other example reads as: from: alone, with nothing typed after it, asks for
    # nothing yet. A date in the dates table is read after after:.
    readings = {
        "caption width": [[word("caption"), word("width")]],
        "figure OR table": [[word("figure")], [word("table")]],
        '"base case"': [[word("base case")]],
        "-appendix": [[word("appendix", True)]],
        "from:ann": [[term("from", "ann")]],
        "from:": [],
        "file:2_main": [[term("file", "2_main")]],
        "after:11-12": [[term("after", moment(11, 12))]],
        "before:11-14": [[term("before", moment(11, 14))]],
        "caption width OR table": [[word("caption"), word("width")], [word("table")]],
        "-from:agent": [[term("from", "agent", True)]],
        "from:me": [[term("from", "me")]],
        "from:agent": [[term("from", "agent")]],
        'from:"Ann Lee"': [[term("from", "ann lee")]],
        "from:ann after:11-12": [[term("from", "ann"), term("after", moment(11, 12))]],
        "note:": [[word("note:")]],
        "11-12": [[term("after", moment(11, 12))]],
        f"{year}-11-12": [[term("after", moment(11, 12))]],
        "11-12T09": [[term("after", moment(11, 12, 9))]],
        "11-12T09:30": [[term("after", moment(11, 12, 9, 30))]],
        '"11-12 09:30"': [[term("after", moment(11, 12, 9, 30))]],
    }
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{port}"
        wait_until(lambda: get_json(f"{base}/paper") is not None)
        browser = chrome.launch()
        browser.set_window_rect(width=1500, height=1000)
        browser.navigate(base)
        script = lambda code, *args: browser.execute_script(code, script_args=args)
        listed = lambda: sorted(names[cid] for cid in script(
            'return [...document.querySelectorAll("#comments-list .cmt")].map((c) => c.dataset.commentId)'))
        leaf_tab = '.tab-btn[data-tab="overleaf-comments"]'
        wait_until(lambda: script(f"return !document.querySelector('{leaf_tab}').hidden"))
        script(f"document.querySelector('{leaf_tab}').click()")
        wait_until(lambda: len(listed()) == 6)
        # The page's steps are these, in this order, and the dates table names this year's.
        typed = script('return [...document.querySelectorAll("#help-search .help-typed")].map((c) => c.textContent)')
        assert typed == [text for text, _ in steps]
        examples = script('return [...document.querySelectorAll("#help-search code:not(.help-typed)")].map((c) => c.textContent)')
        examples = [f"{year}-11-12" if text == "2026-11-12" else text for text in examples]
        assert sorted(set(examples)) == sorted(readings)
        dated = set(script('return [...document.querySelectorAll("#help-search-dates code")].map((c) => c.textContent)'))
        read = script('''const [texts, dated] = arguments;
          return import("/static/shared/comment-search.js").then(({ parseSearch }) =>
            texts.map((text) => parseSearch(dated.includes(text) ? `after:${text}` : text, arguments[2])));''',
                      examples, [f"{year}-11-12" if text == "2026-11-12" else text for text in dated], year)
        assert dict(zip(examples, read)) == {text: readings[text] for text in examples}
        # Each step, typed into the box, lists what the page says it lists.
        for text, expected in [*steps, ("from:ann after:11-12", ["define", "sought", "runs"])]:
            script('const box = document.querySelector("#comment-search"); box.value = arguments[0];'
                   ' box.dispatchEvent(new Event("input"))', text)
            wait_until(lambda: listed() == sorted(expected))
            assert script('return document.querySelector("#comment-filter").value') == "all", text
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


@needs_browser
def test_help_fits_a_narrow_window_on_every_page(tmp_path: Path) -> None:
    """At 480 pixels wide, every page of Help fits the dialog at the default text size and at
    the largest, with the key names of this system and, in Chrome, with a Mac's, which are
    longer: nothing sticks out of it, and nothing in it scrolls sideways."""
    (tmp_path / "paper.tex").write_text(PAPER, encoding="utf-8")
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(f"main: paper.tex\nport: {port}\n", encoding="utf-8")
    shared = SharedProjectServer(load_config(config_path))
    browser = None
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{port}"
        wait_until(lambda: get_json(f"{base}/paper") is not None)
        browser = chrome.launch()
        browser.set_window_rect(width=480, height=700)
        script = lambda code, *args: browser.execute_script(code, script_args=args)
        for system, size in [(None, "100"), (None, "150")] + (
                [] if chrome.KIND == "safari" else [("MacIntel", "100"), ("MacIntel", "150")]):
            if system is not None:
                browser.platform(system)
            browser.navigate(base)
            wait_until(lambda: script('return document.querySelector("#comments-list") !== null'))
            script('document.querySelector(`[data-text-choice="${arguments[0]}"]`).click()', size)
            for page in ("start", "search", "overleaf", "keys"):
                script('document.querySelector("#help-dialog").open || document.querySelector("#help-btn").click();'
                       ' document.querySelector(`#help-tab-${arguments[0]}`).click()', page)
                spill = script('''const dialog = document.querySelector("#help-dialog");
                  const box = dialog.getBoundingClientRect();
                  const out = [...dialog.querySelectorAll("*")].filter((node) => {
                    const at = node.getBoundingClientRect();
                    return at.width > 0 && (at.right > box.right + 0.5 || at.left < box.left - 0.5);
                  }).map((node) => `${node.tagName} ${node.getAttribute("class") ?? ""} ${node.textContent.slice(0, 40)}`);
                  const sideways = [dialog, ...dialog.querySelectorAll("*")].filter((node) => node.clientWidth > 0
                    && node.scrollWidth > node.clientWidth + 1 && getComputedStyle(node).overflowX !== "visible")
                    .map((node) => node.id || node.tagName);
                  return [out, sideways, box.right <= innerWidth, document.documentElement.scrollWidth <= innerWidth];''')
                assert spill == [[], [], True, True], (system, size, page, spill)
            # The search terms keep their table where it fits whatever the fonts, and stand above
            # what they find where it may not.
            assert script('return getComputedStyle(document.querySelector("#help-search-terms td")).display') == (
                "block" if size == "150" else "table-cell"), (system, size)
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


@needs_browser
def test_hide_puts_a_thread_from_overleaf_out_of_the_way_on_this_page_only(tmp_path: Path) -> None:
    """The leaf tab opens on open, and its number counts the unanswered threads: those whose
    last message on Overleaf is someone else's, not one answered from here. Hide on a card, or
    on the picked threads in the row, moves threads to the hidden view without asking Overleaf
    anything: they leave open, the number and the editor's marks, and the line above the list
    offers Undo. In the hidden view the row's button reads Show, and A shows the ringed thread
    again, as it archives a comment in the other tab."""
    from tex_mcp_web.comments import CommentStore, ResolvedSource, SourceRangeAnchor, capture_source_selector

    (tmp_path / "paper.tex").write_text(
        "\\documentclass{article}\n\\begin{document}\nThe first claim.\nThe second claim.\nThe third claim.\n"
        "\\end{document}\n", encoding="utf-8")
    store = tmp_path / ".tex-mcp-web" / "comments.json"
    kept = CommentStore(store)

    def thread(line, text):
        return kept.add(SourceRangeAnchor(file="paper.tex", line_start=line, line_end=line), text,
                        resolved_source=ResolvedSource(file="paper.tex", line_start=line, line_end=line),
                        source_selector=capture_source_selector(tmp_path / "paper.tex", line, line), name="Ann Lee")

    first, second, third = thread(3, "Cite a source here."), thread(4, "Is this proved?"), thread(5, "Reword this.")
    kept.sent_to_overleaf(second.id, "Yes, in the appendix.", "", None)
    (tmp_path / ".tex-mcp-web" / "overleaf-imported.json").write_text(json.dumps(
        {f"t{n}": {"comment": comment.id, "entries": {}} for n, comment in enumerate([first, second, third])}),
        encoding="utf-8")
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(f"main: paper.tex\nport: {port}\n", encoding="utf-8")
    shared = SharedProjectServer(load_config(config_path))
    browser = None
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{port}"
        wait_until(lambda: get_json(f"{base}/paper") is not None)
        mine = post_json(f"{base}/comments", {"anchor": {"kind": "paper"}, "text": "A note for later."})["id"]
        browser = chrome.launch()
        browser.set_window_rect(width=1500, height=1000)
        browser.navigate(base)
        script = lambda code, *args: browser.execute_script(code, script_args=args)
        listed = lambda: script('return [...document.querySelectorAll("#comments-list .cmt")].map((c) => c.dataset.commentId)')
        line = lambda: script('return document.querySelector("#undo-line").offsetHeight > 0'
                              ' ? document.querySelector("#undo-text").textContent : null')
        count = lambda: script('const badge = document.querySelector("#overleaf-tab-count");'
                               ' return badge.classList.contains("hidden") ? "" : badge.textContent')
        marks = lambda: script('return document.querySelectorAll("#source-editor .source-comment-highlight").length')
        hidden = lambda cid: shared.server.comments.get(cid).hidden is not None
        leaf_tab = '.tab-btn[data-tab="overleaf-comments"]'
        wait_until(lambda: script(f"return !document.querySelector('{leaf_tab}').hidden"))
        script(f"document.querySelector('{leaf_tab}').click()")
        wait_until(lambda: listed() == [first.id, second.id, third.id])
        assert script('return document.querySelector("#comment-filter").value') == "open"
        wait_until(lambda: count() == "2")
        script('document.querySelector("[data-view=split]").click()')
        wait_until(lambda: marks() == 3)
        # Hide on a card, named for what it does and for its key.
        script(f'document.querySelector(\'[data-comment-id="{first.id}"] .cmt-head\').click()')
        wait_until(lambda: script(f'return document.querySelector(\'[data-comment-id="{first.id}"] .cmt-hide\') !== null'))
        assert script(f'return document.querySelector(\'[data-comment-id="{first.id}"] .cmt-hide\').title') \
            == "Hide this thread here without changing it on Overleaf (A)"
        script(f'document.querySelector(\'[data-comment-id="{first.id}"] .cmt-hide\').click()')
        wait_until(lambda: line() == "Hid 1 thread." and listed() == [second.id, third.id])
        assert hidden(first.id) and shared.server.comments.get(first.id).status == "open"
        wait_until(lambda: count() == "1" and marks() == 2)
        script('document.querySelector("#undo-btn").click()')
        wait_until(lambda: listed() == [first.id, second.id, third.id] and line() is None)
        assert not hidden(first.id)
        wait_until(lambda: count() == "2" and marks() == 3)
        # The picked threads, hidden from the row, which counts them.
        for cid in (first.id, third.id):
            script(f'document.querySelector(\'[data-comment-id="{cid}"] .comment-pick\').click()')
        assert script('return document.querySelector("#hide-picked-btn").getAttribute("aria-label")') == "Hide 2"
        script('document.querySelector("#hide-picked-btn").click()')
        wait_until(lambda: line() == "Hid 2 threads." and listed() == [second.id])
        wait_until(lambda: count() == "" and marks() == 1)
        # The hidden view lists them, and its row button reads Show.
        show_view(browser, "hidden")
        wait_until(lambda: listed() == [first.id, third.id])
        assert script('const b = document.querySelector("#hide-picked-btn");'
                      ' return [b.getAttribute("aria-label"), b.querySelector(".icon-show").classList.contains("hidden")]') \
            == ["Show", False]
        # A on the ringed thread shows it again.
        script(f'document.querySelector(\'[data-comment-id="{third.id}"] .cmt-head\')'
               '.dispatchEvent(new MouseEvent("mousedown", {bubbles: true}))')
        script('document.querySelector("#comments-list").focus()')
        type_keys(browser, ["A"])
        wait_until(lambda: line() == "Showed 1 thread again." and listed() == [first.id])
        assert not hidden(third.id) and hidden(first.id)
        wait_until(lambda: count() == "1")
        # The drafts view lists what is not yet sent to Overleaf, new threads first, in any
        # order the sort list sets: here a new thread, then a reply drafted on an open thread.
        # A hidden thread's draft is left out with it.
        from tex_mcp_web.comments import OverleafDraft
        for cid in (second.id, first.id):
            kept.draft_overleaf(cid, kept.get(cid).updated, OverleafDraft("Thanks, it is fixed now."), {})
        started = kept.add(SourceRangeAnchor(file="paper.tex", line_start=5, line_end=5), "ask about the wording",
                           resolved_source=ResolvedSource(file="paper.tex", line_start=5, line_end=5),
                           source_selector=capture_source_selector(tmp_path / "paper.tex", 5, 5), for_overleaf=True).id
        show_view(browser, "drafts")
        wait_until(lambda: listed() == [started, second.id])
        for order in ("latest", "oldest"):
            script('const s = document.querySelector("#comment-sort"); s.value = arguments[0];'
                   ' s.dispatchEvent(new Event("change"))', order)
            wait_until(lambda: listed() == [started, second.id])
        script('const s = document.querySelector("#comment-sort"); s.value = "paper"; s.dispatchEvent(new Event("change"))')
        # The new thread has no message yet, so it is not unanswered.
        assert count() == "1"
        # In the other tab, A archives as before.
        script('document.querySelector(\'.tab-btn[data-tab="comments"]\').click()')
        wait_until(lambda: listed() == [mine])
        assert script('return [document.querySelector("#hide-picked-btn").hidden,'
                      ' document.querySelector("#archive-picked-btn").hidden]') == [True, False]
        script(f'document.querySelector(\'[data-comment-id="{mine}"] .cmt-head\')'
               '.dispatchEvent(new MouseEvent("mousedown", {bubbles: true}))')
        script('document.querySelector("#comments-list").focus()')
        type_keys(browser, ["A"])
        wait_until(lambda: shared.server.comments.get(mine).status == "archived" and line() == "Archived 1 comment.")
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


@needs_browser
def test_applying_a_suggestion_keeps_the_ring_where_it_is(tmp_path: Path) -> None:
    """A comment on PDF words opened earlier leaves its highlight selected. The highlights are
    drawn again whenever the list is, as after Apply suggestion on another comment, and that
    highlight coming back selected does not take the ring to its comment."""
    import pymupdf

    lines = [f"Sentence {n} of an invented body." for n in range(1, 41)]
    (tmp_path / "paper.tex").write_text(
        "\\documentclass{article}\n\\begin{document}\n" + "\n".join(lines) + "\n\\end{document}\n", encoding="utf-8")
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(f"main: paper.tex\nport: {port}\n", encoding="utf-8")
    shared = SharedProjectServer(load_config(config_path))
    browser = None
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{port}"
        wait_for_build(shared)
        with pymupdf.open(tmp_path / "paper.pdf") as pdf:
            box = list(pdf[0].search_for("Sentence 1 of")[0])
        post_json(f"{base}/comments", {"anchor": {"kind": "text_selection", "quote": "Sentence 1 of",
                                                  "selection": {"page": 1, "bbox": box, "rects": [box]},
                                                  "pdf_digest": shared.server.pdf_digest}, "text": "On the PDF."})
        for n in range(5, 40, 5):
            post_suggested(base, shared, {
                "anchor": {"kind": "source_range", "file": "paper.tex", "line_start": n + 2, "line_end": n + 2,
                           "column_start": 0, "column_end": 8},
                "text": f"Rename sentence {n}."}, f"Sentence {n} ", f"Line {n} ")
        browser = chrome.launch()
        browser.set_window_rect(x=0, y=0, width=1500, height=700)
        browser.navigate(base)
        show_view(browser, "open")
        script = lambda code: browser.execute_script(code, sandbox=None)
        wait_until(lambda: script('return document.querySelectorAll("#comments-list .cmt").length') == 8)
        ringed = lambda: script('return document.querySelector(".cmt.is-focused")?.dataset.commentId ?? null')
        # The comment on the PDF opened by Space, which selects its highlight, then the ring moved on.
        script('document.querySelector("#comments-list").focus()')
        type_keys(browser, ["j", " "])
        time.sleep(1)
        type_keys(browser, [" ", "j", "j", "j", "j", "j"])
        before = wait_until(ringed)
        assert before != script('return document.querySelector("#comments-list .cmt").dataset.commentId')
        type_keys(browser, ["a", "a"])
        wait_until(lambda: "Line " in (tmp_path / "paper.tex").read_text(encoding="utf-8"), timeout=15)
        time.sleep(2)
        assert ringed() == before
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


@needs_browser
def test_the_editor_holds_the_cursor_line_a_third_down_when_chosen(tmp_path: Path) -> None:
    """Chosen in Settings, the cursor's line stays a third of the way down the editor as Vim's
    keys move it, the last line too, and the first lines stay at the top."""
    import pymupdf

    body = "\n".join(f"Line {n} of an invented body." for n in range(1, 121))
    (tmp_path / "paper.tex").write_text(
        f"\\documentclass{{article}}\n\\begin{{document}}\n{body}\n\\end{{document}}\n", encoding="utf-8")
    with pymupdf.open() as pdf:
        pdf.new_page().insert_text((72, 72), "Hello world.")
        pdf.save(tmp_path / "paper.pdf")
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(f"main: paper.tex\nport: {port}\n", encoding="utf-8")
    shared = SharedProjectServer(load_config(config_path))
    browser = None
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{port}"
        wait_until(lambda: get_json(f"{base}/paper") is not None)
        browser = chrome.launch()
        browser.set_window_rect(x=0, y=0, width=1500, height=900)
        browser.navigate(base)
        browser.execute_script('localStorage.setItem("texMcpVimKeys", "1")')
        browser.navigate(base)
        browser.execute_script('document.querySelector("[data-view=source]").click()')
        editor = ('const page = window.wrappedJSObject || window;'
                  ' const editor = page.ace.edit("source-editor");')
        wait_until(lambda: browser.execute_script(f'{editor} return editor.getValue().includes("Line 120")'))
        choice = lambda name: f'document.querySelector(\'[data-cursor-choice="{name}"]\')'
        browser.execute_script(f"{choice('third')}.click()")
        assert browser.execute_script(f'return {choice("third")}.getAttribute("aria-checked")') == "true"
        # Which row the cursor is on, the screen line it shows on, and the line a third down.
        place = (f'{editor} const row = editor.getCursorPosition().row;'
                 ' const top = editor.renderer.textToScreenCoordinates(row, 0).pageY'
                 ' - editor.renderer.scroller.getBoundingClientRect().top;'
                 ' return [row, Math.round(top / editor.renderer.lineHeight),'
                 ' Math.round(editor.renderer.scroller.clientHeight / 3 / editor.renderer.lineHeight)];')
        held = lambda row: (lambda r: r[0] == row and abs(r[1] - r[2]) <= 1)(browser.execute_script(place))
        browser.execute_script(f"{editor} editor.focus();")
        type_keys(browser, ["j"] * 40)
        wait_until(lambda: held(40))
        # At the end the last line goes only as low as the editor scrolls, with no room made below.
        type_keys(browser, ["G"])
        bottom = (f'{editor} return editor.session.getScrollTop() <= editor.session.getScreenLength()'
                  ' * editor.renderer.lineHeight - 0.75 * editor.renderer.scroller.clientHeight'
                  ' + editor.renderer.lineHeight;')
        wait_until(lambda: browser.execute_script(place)[0] == 123 and browser.execute_script(bottom))
        assert browser.execute_script(place)[1] > browser.execute_script(place)[2] + 1
        type_keys(browser, ["g", "g"])
        wait_until(lambda: browser.execute_script(place)[:2] == [0, 0])
        type_keys(browser, ["j"] * 30)
        wait_until(lambda: held(30))
        # A click moves the cursor and leaves the text where it is.
        scroll = f"{editor} return editor.session.getScrollTop();"
        before = browser.execute_script(scroll)
        point = browser.execute_script(f"{editor} const at = editor.renderer.textToScreenCoordinates(44, 2);"
                                       " return [Math.round(at.pageX + 4), Math.round(at.pageY + 4)];")
        click = browser.actions("pointer", "mouse")
        click.pointer_move(point[0], point[1]).pointer_down().pointer_up().perform()
        wait_until(lambda: browser.execute_script(place)[0] == 44)
        assert browser.execute_script(scroll) == before
        # Anywhere again: the keys move the cursor and the text stays.
        browser.execute_script(f"{choice('free')}.click()")
        browser.execute_script(f"{editor} editor.focus();")
        type_keys(browser, ["j"] * 5)
        wait_until(lambda: browser.execute_script(place)[0] == 49)
        assert browser.execute_script(scroll) == before
        # 1/2 down holds the cursor's line in the middle of the editor, and is kept for next time.
        browser.execute_script(f"{choice('half')}.click()")
        assert [browser.execute_script(f'return {choice(name)}.getAttribute("aria-checked")')
                for name in ("free", "third", "half")] == ["false", "false", "true"]
        browser.execute_script(f"{editor} editor.focus();")
        type_keys(browser, ["j"] * 5)
        middle = place.replace("clientHeight / 3", "clientHeight / 2")
        wait_until(lambda: (lambda r: r[0] == 54 and abs(r[1] - r[2]) <= 1)(browser.execute_script(middle)))
        browser.navigate(base)
        assert wait_until(lambda: browser.execute_script(
            f'return {choice("half")}.getAttribute("aria-checked")')) == "true"
        assert browser.execute_script(
            'return [...document.querySelectorAll("[data-cursor-choice]")].map((button) => button.textContent)') \
            == ["Anywhere", "1/3 down", "1/2 down"]
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


# Vim's code as a slow or a broken connection brings it. "late" holds its fetch until the call
# window.vimCode() lets it go, and "lost" fails the next fetch. window.vimCode is null until then.
VIM_CODE = '''
  window.vimCode = null;
  let lost = arguments[0] === "lost";
  for (const put of ["append", "appendChild"]) {
    const really = document.head[put].bind(document.head);
    document.head[put] = (node) => {
      if (!String(node.src || "").includes("keybinding-vim")) return really(node);
      if (lost) {
        lost = false;
        node.src = "/static/lost.js";
        window.vimCode = "lost";
      } else if (arguments[0] === "late") {
        window.vimCode = () => really(node);
        return node;
      }
      return really(node);
    };
  }
'''


@needs_browser
def test_the_editor_has_its_vim_keys_before_it_takes_a_key(tmp_path: Path) -> None:
    """With Vim keys chosen the source editor opens with them, however late their code comes: a j
    pressed in it moves the cursor and is not written into the file. The menu marks the keys on
    once the editor has them. When the code does not come, the editor opens with the ordinary
    keys, and the menu fetches it again."""
    import pymupdf

    body = "\n".join(f"Line {n} of an invented body." for n in range(1, 61))
    (tmp_path / "paper.tex").write_text(
        f"\\documentclass{{article}}\n\\begin{{document}}\n{body}\n\\end{{document}}\n", encoding="utf-8")
    with pymupdf.open() as pdf:
        pdf.new_page().insert_text((72, 72), "Hello world.")
        pdf.save(tmp_path / "paper.pdf")
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(f"main: paper.tex\nport: {port}\n", encoding="utf-8")
    shared = SharedProjectServer(load_config(config_path))
    browser = None
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{port}"
        wait_until(lambda: get_json(f"{base}/paper") is not None)
        browser = chrome.launch()
        browser.set_window_rect(x=0, y=0, width=1500, height=900)
        browser.navigate(base)
        script = lambda code, *given: browser.execute_script(code, script_args=given)
        editor = 'const editor = (window.wrappedJSObject || window).ace.edit("source-editor");'
        made = lambda: script('return document.querySelector("#source-editor").classList.contains("ace_editor")')
        filled = lambda: made() and script(f'{editor} return editor.getValue().includes("Line 60")')
        # Whether the menu marks the keys on, and whether the editor has them.
        keys = lambda: script(f'{editor} return [document.querySelector("#source-vim-btn").getAttribute("aria-checked"),'
                              ' Boolean(editor.$vimModeHandler)];')

        def reload(chosen: str) -> None:
            """The page loaded again on its PDF, with Vim keys chosen or not."""
            script('document.querySelector("[data-view=pdf]").click();'
                   ' localStorage.setItem("texMcpVimKeys", arguments[0])', chosen)
            browser.navigate(base)
            assert made() is False

        # The code does not come: the editor opens with the ordinary keys, and the menu says so.
        reload("1")
        script(VIM_CODE, "lost")
        script('document.querySelector("[data-view=source]").click()')
        wait_until(filled)
        assert script("return window.vimCode") == "lost"
        assert keys() == ["false", False]
        # A press of Vim keys in the menu fetches it again.
        script('document.querySelector("#source-vim-btn").click()')
        wait_until(lambda: keys() == ["true", True])

        # The code comes late: there is no editor to type in until it is here.
        reload("1")
        script(VIM_CODE, "late")
        script('document.querySelector("[data-view=source]").click()')
        wait_until(lambda: script("return typeof window.vimCode") == "function")
        assert made() is False
        script("window.vimCode()")
        wait_until(filled)
        assert keys() == ["true", True]
        text = script(f"{editor} return editor.getValue();")
        script(f"{editor} editor.focus();")
        type_keys(browser, ["j"] * 20)
        wait_until(lambda: script(f"{editor} return editor.getCursorPosition().row;") == 20)
        assert script(f"{editor} return editor.getValue();") == text

        # Turned on in an open editor, the menu marks the keys on when the editor has them.
        reload("0")
        script('document.querySelector("[data-view=source]").click()')
        wait_until(filled)
        script(VIM_CODE, "late")
        script('document.querySelector("#source-vim-btn").click()')
        wait_until(lambda: script("return typeof window.vimCode") == "function")
        assert keys() == ["false", False]
        script("window.vimCode()")
        wait_until(lambda: keys() == ["true", True])
        assert script('return localStorage.getItem("texMcpVimKeys")') == "1"
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


@needs_browser
def test_on_a_mac_the_page_names_the_keys_a_mac_has(tmp_path: Path) -> None:
    """A Mac holds the page's shortcuts with Cmd and Option. Its tooltips, every page of Help
    and the notes name them so, while Ctrl+[ and Ctrl+Space stay Ctrl, and another system reads
    Ctrl and Alt."""
    import pymupdf

    (tmp_path / "paper.tex").write_text(PAPER, encoding="utf-8")
    with pymupdf.open() as pdf:
        pdf.new_page().insert_text((72, 72), "Hello world.")
        pdf.save(tmp_path / "paper.pdf")
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(f"main: paper.tex\nport: {port}\n", encoding="utf-8")
    shared = SharedProjectServer(load_config(config_path))
    browser = None
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{port}"
        wait_until(lambda: get_json(f"{base}/paper") is not None)
        browser = chrome.launch()
        names = '''
          const said = [document.querySelector("#compile-btn").title, document.querySelector("#call-agent-btn").title,
                        document.querySelector("#source-pdf-btn").title, document.querySelector("#help-dialog").textContent];
          document.querySelector("#help-dialog").close();
          return said;'''
        for platform, held, alt in (("MacIntel", "Cmd", "Option"), ("Win32", "Ctrl", "Alt")):
            browser.platform(platform)
            browser.navigate(base)
            wait_until(lambda: browser.execute_script('return document.querySelector("#comments-list") !== null'))
            wait_until(lambda: f"{held}+{alt}+Enter" in browser.execute_script('return document.querySelector("#call-agent-btn").title'))
            browser.execute_script('document.querySelector("#help-btn").click()')
            wait_until(lambda: browser.execute_script('return document.querySelector("#help-dialog").open'))
            # Start here names the bell's key.
            assert f"{held}+{alt}+Enter" in browser.execute_script('return document.querySelector("#help-start").textContent')
            # The Keys page, taller than the dialog, opens on its first lines.
            browser.execute_script('document.querySelector("#help-tab-keys").click()')
            wait_until(lambda: browser.execute_script(
                'const pages = document.querySelector("#help-pages");'
                ' return !document.querySelector("#help-keys").hidden'
                ' && pages.scrollHeight > pages.clientHeight && pages.scrollTop === 0'))
            editor_keys = browser.execute_script('return document.querySelector("#help-keys").textContent')
            assert all(f"{held}+{key}" in editor_keys for key in ("S", "Enter", f"{alt}+M", f"{alt}+K", "double-click"))
            assert "Ctrl+[" in editor_keys and "Ctrl+Space" in editor_keys
            compile_title, call_title, preview_title, keys = browser.execute_script(names)
            assert f"({held}+Enter" in compile_title and f"{held}+{alt}+Enter" in call_title
            assert f"{held}+{alt}+P" in preview_title
            assert f"{held}+{alt}+K" in keys
            other = "Ctrl+Alt+" if held == "Cmd" else "Cmd+Option+"
            assert other not in compile_title + call_title + preview_title + keys
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


@needs_browser
def test_the_editors_menu_holds_text_size_wrap_and_vim_keys(tmp_path: Path) -> None:
    """The editor's bar keeps the text size, wrapping and Vim keys in its ⋯ menu, named there
    and checked as remembered. The menu stays open as the size steps, and Vim keys, Escape or
    a click outside closes it."""
    import pymupdf

    (tmp_path / "paper.tex").write_text(PAPER, encoding="utf-8")
    with pymupdf.open() as pdf:
        pdf.new_page().insert_text((72, 72), "Hello world.")
        pdf.save(tmp_path / "paper.pdf")
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(f"main: paper.tex\nport: {port}\n", encoding="utf-8")
    shared = SharedProjectServer(load_config(config_path))
    browser = None
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{port}"
        wait_until(lambda: get_json(f"{base}/paper") is not None)
        browser = chrome.launch()
        browser.set_window_rect(x=0, y=0, width=1500, height=900)
        browser.navigate(base)
        browser.execute_script('localStorage.setItem("texMcpSourceWrap", "0"); localStorage.setItem("texMcpVimKeys", "1");')
        browser.navigate(base)
        browser.execute_script('document.querySelector("[data-view=source]").click()')
        editor = '(window.wrappedJSObject || window).ace.edit("source-editor")'
        wait_until(lambda: browser.execute_script(f'return {editor}.getValue().includes("Hello")'))
        vim_on = lambda: browser.execute_script(f"return Boolean({editor}.$vimModeHandler);")
        wait_until(vim_on)
        script = browser.execute_script
        shown = lambda selector: script(f'return document.querySelector("{selector}").getClientRects().length > 0')
        menu_open = lambda: not script('return document.querySelector("#source-more-menu").hidden')
        assert shown("#source-more-btn")
        assert not any(shown(f"#source-{name}-btn") for name in ("font-smaller", "font-larger", "wrap", "vim"))
        # The leaf shows only once the paper names its Overleaf project, which this one does not.
        assert not shown("#source-leaf-btn")
        browser.find_element("css selector", "#source-more-btn").click()
        assert menu_open() and script(
            'return document.querySelector("#source-more-btn").getAttribute("aria-expanded")') == "true"
        assert script('''
          const menu = document.querySelector("#source-more-menu");
          return [menu.innerText.includes("Text size"),
                  ...[...menu.querySelectorAll("[role^=menuitem]")].map((item) => item.getAttribute("aria-label") || item.textContent)];
        ''') == [True, "Smaller text", "Larger text", "Wrap long lines", "Vim keys"]
        # The check marks show the remembered choices: wrapping off, Vim keys on.
        marks = '''return ["#source-wrap-btn", "#source-vim-btn"].map((id) => [document.querySelector(id).getAttribute("aria-checked"),
                    getComputedStyle(document.querySelector(id), "::after").content]);'''
        assert script(marks) == [["false", "none"], ["true", '"✓"']]
        # The size steps by a pixel at each press, the menu open throughout.
        for size in ("14px", "15px"):
            browser.find_element("css selector", "#source-font-larger-btn").click()
            assert script(f"return {editor}.getFontSize();") == size and menu_open()
        # Vim keys there turns them off and on, closing the menu.
        browser.find_element("css selector", "#source-vim-btn").click()
        assert wait_until(lambda: not vim_on()) and not menu_open()
        assert script(marks)[1] == ["false", "none"]
        browser.find_element("css selector", "#source-more-btn").click()
        browser.find_element("css selector", "#source-vim-btn").click()
        assert wait_until(vim_on) and not menu_open()
        assert script(marks)[1] == ["true", '"✓"']
        assert script('return localStorage.getItem("texMcpVimKeys")') == "1"
        # Escape closes the menu before the editor, which has the focus, takes it, and once the
        # menu is closed Escape is the editor's again.
        browser.find_element("css selector", "#source-more-btn").click()
        script(f"{editor}.focus();")
        assert menu_open()
        escape = lambda: browser.actions("key", "keyboard").key_down(chrome.ESCAPE).key_up(chrome.ESCAPE).perform()
        escape()
        assert not menu_open() and script(
            'return document.querySelector("#source-more-btn").getAttribute("aria-expanded")') == "false"
        field = f"return {editor}.textInput.getElement().readOnly;"
        type_keys(browser, ["i"])
        assert script(field) is False
        escape()
        assert wait_until(lambda: script(field))
        # A click outside closes it too.
        browser.find_element("css selector", "#source-more-btn").click()
        assert menu_open()
        browser.find_element("css selector", "#source-editor").click()
        assert not menu_open()
        # The top bar's ⋯ menu closes on Escape and on a click outside, as the editor's does.
        top_open = lambda: not script('return document.querySelector("#more-menu").hidden')
        browser.find_element("css selector", "#more-btn").click()
        assert top_open()
        escape()
        assert not top_open() and script(
            'return document.querySelector("#more-btn").getAttribute("aria-expanded")') == "false"
        browser.find_element("css selector", "#more-btn").click()
        assert top_open()
        browser.find_element("css selector", "#source-editor").click()
        assert not top_open()
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


@chrome.not_in_safari("its driver sends Shift+Space as a dead key under a Korean input source, where a real "
                      "Shift+Space reaches the page")
@needs_browser
def test_the_ring_holds_a_third_of_the_way_down_and_an_opened_card_shows_its_end(tmp_path: Path) -> None:
    """Moving by keys keeps the ringed card's middle a third of the way down the list, so
    the eye stays put, and a card opened by Space shows its end, where the latest words are."""
    import pymupdf

    (tmp_path / "paper.tex").write_text(PAPER, encoding="utf-8")
    with pymupdf.open() as pdf:
        pdf.new_page().insert_text((72, 72), "Hello world.")
        pdf.save(tmp_path / "paper.pdf")
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(f"main: paper.tex\nport: {port}\n", encoding="utf-8")

    shared = SharedProjectServer(load_config(config_path))
    browser = None
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{port}"
        wait_until(lambda: get_json(f"{base}/paper") is not None)
        ids = [post_json(f"{base}/comments", {"anchor": {"kind": "paper"}, "text": f"Request number {n}."})["id"]
               for n in range(12)]
        for n in range(6):
            post_json(f"{base}/comments/{ids[-1]}/reply", {"text": f"Thought number {n} on the last request."})

        browser = chrome.launch()
        browser.set_window_rect(x=0, y=0, width=1500, height=700)
        browser.navigate(base)
        show_view(browser, "open")
        wait_until(lambda: browser.execute_script(
            "return document.querySelectorAll('#comments-list .cmt').length === 12 || false;"))
        browser.execute_script("document.activeElement.blur();")
        place = """const list = document.querySelector("#comments-list");
          const card = list.querySelector(".cmt.is-focused");
          const box = list.getBoundingClientRect(), it = card.getBoundingClientRect();
          return {id: card.dataset.commentId, middle: it.top + it.height / 2 - box.top,
                  below: it.bottom - box.bottom, third: list.clientHeight / 3, scroll: list.scrollTop};"""

        # The list's end holds the ring back where it cannot scroll further, which the
        # system's type decides how soon.
        at_end = ('const list = document.querySelector("#comments-list");'
                  ' return list.scrollTop + list.clientHeight >= list.scrollHeight - 1')
        type_keys(browser, ["j"] * 6)
        at = browser.execute_script(place)
        assert at["id"] == ids[5] and at["scroll"] > 0
        assert abs(at["middle"] - at["third"]) <= 2 or browser.execute_script(at_end), at
        type_keys(browser, ["j"])
        moved = browser.execute_script(place)
        assert moved["id"] == ids[6]
        assert abs(moved["middle"] - at["middle"]) <= 2 or browser.execute_script(at_end), (at, moved)
        # At the list's start the ring cannot sit lower than the first card does.
        type_keys(browser, ["g", "g"])
        assert browser.execute_script(place)["scroll"] == 0
        # Space opens the last card and shows its end.
        type_keys(browser, ["G", " "])
        opened = browser.execute_script(place)
        assert opened["id"] == ids[-1] and opened["below"] <= 0
        assert browser.execute_script(
            'return document.querySelector("#comments-list .cmt.is-focused .cmt-thread").textContent'
            '.includes("Thought number 5 on the last request.")')
        # Shift+Space opens every card, and again closes them all.
        shift_space = lambda: browser.actions("key", "keyboard").key_down("\ue008").key_down(" ") \
            .key_up(" ").key_up("\ue008").perform()
        opened = 'return document.querySelectorAll("#comments-list .cmt .cmt-actions").length'
        shift_space()
        assert browser.execute_script(opened) == 12
        shift_space()
        assert browser.execute_script(opened) == 0
        # A ringed card that leaves the view hands the ring to the next, in the ring's place,
        # wherever the list was scrolled.
        type_keys(browser, ["g", "g"] + ["j"] * 5)
        browser.execute_script('document.querySelector("#comments-list").scrollTop = 0;')
        browser.execute_script("(window.wrappedJSObject || window).confirm = () => true;", sandbox=None)
        for keys, then in ((["R"], ids[6]), (["A"], ids[7]), (["d", "d"], ids[8])):
            type_keys(browser, keys)
            wait_until(lambda: browser.execute_script(place)["id"] == then)
            handed = browser.execute_script(place)
            # The list's end holds the ring back where it cannot scroll further.
            ended = browser.execute_script('const list = document.querySelector("#comments-list");'
                                           ' return list.scrollTop + list.clientHeight >= list.scrollHeight - 1')
            # A list short enough to show whole does not scroll at all.
            assert ended or (handed["scroll"] > 0 and abs(handed["middle"] - handed["third"]) <= 2), (keys, handed)
            browser.execute_script('document.querySelector("#comments-list").scrollTop = 0;')
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


@needs_browser
def test_the_comment_list_goes_by_keys(tmp_path: Path) -> None:
    """The comments go by keys as a notebook's cells do: j and k move the ring and leave
    every card as it was, a key presses the ringed card's button, a key that changes the
    file or deletes is pressed twice, and the keys rest while another tab or a dialog is
    shown."""
    import pymupdf

    (tmp_path / "paper.tex").write_text(PAPER, encoding="utf-8")
    with pymupdf.open() as pdf:
        pdf.new_page().insert_text((72, 72), "Hello world.")
        pdf.save(tmp_path / "paper.pdf")
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(f"main: paper.tex\nport: {port}\n", encoding="utf-8")

    shared = SharedProjectServer(load_config(config_path))
    browser = None
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{port}"
        wait_until(lambda: get_json(f"{base}/paper") is not None)
        note = lambda text: post_json(f"{base}/comments", {"anchor": {"kind": "paper"}, "text": text})["id"]
        first = note("Name the second example.")
        source = post_suggested(base, shared, {
            "anchor": {"kind": "source_range", "file": "paper.tex", "line_start": 4, "line_end": 4,
                       "column_start": 0, "column_end": 12},
            "text": "Say who is greeted.",
        }, "Hello world.", "Hello there.")["id"]
        third = note("Shorten the title.")
        fourth = note("Cite the survey here.")

        browser = chrome.launch()
        browser.set_window_rect(x=0, y=0, width=1500, height=1000)
        browser.navigate(base)
        show_view(browser, "open")
        wait_until(lambda: browser.execute_script(
            "return document.querySelectorAll('#comments-list .cmt').length === 4 || false;"))
        browser.execute_script("document.activeElement.blur();")

        def press(*keys):
            type_keys(browser, keys)

        def ringed():
            return browser.execute_script(
                'return document.querySelector("#comments-list .cmt.is-focused")?.dataset.commentId ?? null')

        def opened():
            return browser.execute_script(
                'return [...document.querySelectorAll("#comments-list .cmt")]'
                '  .filter((card) => card.querySelector(".cmt-actions")).map((card) => card.dataset.commentId)')

        def status(comment_id):
            return get_json(f"{base}/comments/{comment_id}")["status"]

        escape, home, end = "", "", ""
        # The ring moves and opens no card.
        press("j")
        assert [ringed(), opened()] == [first, []]
        press("j")
        assert [ringed(), opened()] == [source, []]
        press("k")
        assert [ringed(), opened()] == [first, []]
        press("G")
        assert ringed() == fourth
        press("g", "g")
        assert ringed() == first
        press(end)
        assert ringed() == fourth
        press(home)
        assert ringed() == first
        # With a Korean input method on, a letter key arrives as the letter it composes, and
        # is read by where it sits on the keyboard.
        browser.execute_script('document.body.dispatchEvent(new KeyboardEvent("keydown",'
                               ' {key: "ㅓ", code: "KeyJ", bubbles: true, cancelable: true}))')
        assert ringed() == source
        # Space opens or closes the ringed card, which stays so when the ring moves on.
        press(" ")
        assert opened() == [source]
        press("j")
        assert [ringed(), opened()] == [third, [source]]
        press("k", " ")
        assert opened() == []
        press(" ")
        assert [ringed(), opened()] == [source, [source]]
        assert browser.execute_script(
            'return document.querySelector("#comments-list .is-focused .cmt-resolve").title') == "Resolve (R)"
        # Moving by keys puts each key's letter on the ringed comment's controls, a touch of
        # the mouse takes the letters away, and Settings can turn them off.
        letters = ('return [document.querySelector("#comments-list").classList.contains("show-keys"),'
                   ' [...document.querySelectorAll("#comments-list [data-key]")].map((node) => node.dataset.key)]')
        shown, marked = browser.execute_script(letters)
        assert shown is True and sorted(marked) == sorted(["x", "e", "D", "aa", "nn", "r", "R", "A", "dd"])
        browser.actions("pointer", "mouse", {"pointerType": "mouse"}) \
            .pointer_move(300, 300).pointer_move(340, 340).perform()
        assert browser.execute_script(letters)[0] is False
        browser.execute_script('document.querySelector(\'[data-letters-choice="off"]\').click()')
        press("j", "k")
        assert browser.execute_script(letters)[0] is False
        browser.execute_script('document.querySelector(\'[data-letters-choice="on"]\').click()')
        press("j", "k")
        assert browser.execute_script(letters)[0] is True
        assert ringed() == source
        # Text size in Settings sizes the page's own text and the dialogs', up to 150%, and
        # Settings itself holds still while its size buttons are pressed.
        heading = 'return document.querySelector("#settings-form h3").getBoundingClientRect().height'
        sizes = ('return [getComputedStyle(document.body).fontSize,'
                 ' getComputedStyle(document.querySelector("#compose-title")).fontSize]')
        browser.execute_script('document.querySelector("#settings-dialog").showModal()')
        held = browser.execute_script(heading)
        browser.execute_script('document.querySelector(\'[data-text-choice="150"]\').click()')
        assert browser.execute_script(sizes) == ["21px", "21px"]
        assert abs(browser.execute_script(heading) - held) < 0.5
        browser.execute_script('document.querySelector(\'[data-text-choice="100"]\').click()')
        assert browser.execute_script(sizes) == ["14px", "14px"]
        browser.execute_script('document.querySelector("#settings-dialog").close()')

        # Space opening a card shows the comment's words in the source, and the keys stay with
        # the list. Closing it shows nothing.
        editor = '''const page = window.wrappedJSObject || window;
          const editor = page.ace.edit("source-editor");'''
        browser.execute_script(f'{editor} editor.moveCursorTo(0, 0); document.querySelector("[data-view=pdf]").click();')
        wait_until(lambda: browser.execute_script('return document.querySelector(".layout").classList.contains("view-pdf")'))
        browser.execute_script("document.activeElement.blur();")
        press(" ")
        assert browser.execute_script('return document.querySelector(".layout").classList.contains("view-pdf")')
        press(" ")
        wait_until(lambda: browser.execute_script(
            f'{editor} return editor.getCursorPosition().row === 3'
            ' && document.querySelector(".layout").classList.contains("view-source");'))
        # The comment and its proposal mark the same line, which takes the mark once, so it
        # goes with them.
        assert browser.execute_script(
            f'{editor} return (editor.session.$decorations[3].match(/source-comment-line/g) || []).length;') == 1
        assert browser.execute_script(
            f'{editor} return editor.isFocused();') is False
        # K goes between a comment and its words. From the list it takes the keys into the
        # source at the ringed comment's words, and K there, Ctrl+Alt+K without Vim keys,
        # brings them back: to the comment under the cursor, or off any comment to the list as
        # it was. Ctrl+Alt+K goes from the list as K does, and a paper note, with no words in
        # the source, takes the keys to the editor as they stand.
        def editor_k():
            browser.actions("key", "keyboard").key_down(chrome.MOD).key_down("\ue00a").key_down("k") \
                .key_up("k").key_up("\ue00a").key_up(chrome.MOD).perform()

        in_editor = f'{editor} return editor.isFocused();'
        press("K")
        wait_until(lambda: browser.execute_script(in_editor)
                   and browser.execute_script(f'{editor} return editor.getCursorPosition().row;') == 3)
        browser.execute_script(f"{editor} editor.moveCursorTo(0, 0);")
        editor_k()
        wait_until(lambda: browser.execute_script('return document.activeElement.id') == "comments-list")
        assert ringed() == source
        press("j")
        assert ringed() == third
        editor_k()
        wait_until(lambda: browser.execute_script(in_editor))
        assert browser.execute_script(f'{editor} return editor.getCursorPosition().row;') == 0
        browser.execute_script(f"{editor} editor.moveCursorTo(3, 2);")
        editor_k()
        wait_until(lambda: ringed() == source)
        press("j")
        assert ringed() == third
        press("k")

        # r and e put the cursor in the reply and in the last thing written, and Escape drops
        # either, the keys going on.
        press("r")
        assert browser.execute_script(
            'return document.activeElement.matches("#comments-list .is-focused .cmt-form-input")') is True
        press(escape)
        assert browser.execute_script('return document.querySelector("#comments-list .cmt-form")') is None
        press("e")
        assert browser.execute_script(
            'return document.activeElement.matches("#comments-list .is-focused .entry-edit-input")') is True
        press(escape)
        assert browser.execute_script('return document.querySelector("#comments-list .cmt-form")') is None

        # A suggestion is applied by a doubled a: one a, or two a second apart, does nothing.
        press("a")
        time.sleep(1.3)
        press("a")
        time.sleep(0.5)
        assert "suggestion" in get_json(f"{base}/comments/{source}")
        press("a", "a")
        wait_until(lambda: "suggestion" not in get_json(f"{base}/comments/{source}"))
        assert (tmp_path / "paper.tex").read_text(encoding="utf-8").count("Hello there.") == 1
        # The editor takes the changed file in, and leaves the keys with the list.
        wait_until(lambda: browser.execute_script(f'{editor} return editor.getValue().includes("Hello there.");'))
        assert browser.execute_script(
            f'{editor} return editor.isFocused();') is False

        # x picks the ringed comment. v holds a range that the moving keys stretch, and x
        # picks the range, or lets it go when it is all picked. Escape lets a range go and
        # changes nothing, and * picks all or lets all go.
        def picked():
            return browser.execute_script(
                'return [...document.querySelectorAll("#comments-list .cmt")]'
                '  .filter((card) => card.querySelector(".comment-pick").checked).map((card) => card.dataset.commentId)')

        def ranged():
            return browser.execute_script(
                'return [...document.querySelectorAll("#comments-list .cmt.in-range")].map((card) => card.dataset.commentId)')

        press("x")
        assert picked() == [source]
        press("v", "j", "j")
        assert ranged() == [source, third, fourth]
        press("x")
        assert [picked(), ranged()] == [[source, third, fourth], []]
        press("v", "k", "x")
        assert picked() == [source]
        press("v", "k", escape)
        assert [picked(), ranged(), ringed()] == [[source], [], source]
        press("*")
        assert picked() == [first, source, third, fourth]
        press("*")
        assert picked() == []

        # R resolves the ringed comment, and the one now in its place takes the ring. Held
        # down, R does no more.
        press("j", "R")
        wait_until(lambda: status(third) == "resolved" and ringed() == fourth)
        browser.execute_script('document.body.dispatchEvent(new KeyboardEvent("keydown",'
                               ' {key: "R", repeat: true, bubbles: true, cancelable: true}))')
        time.sleep(0.5)
        assert status(fourth) == "open"
        # f moves to the next view, unanswered, archived and then resolved, where R reopens a
        # resolved comment, and F moves back.
        press("f", "f", "f")
        wait_until(lambda: browser.execute_script(
            'return document.querySelector("#comment-filter").value === "resolved"'
            ' && document.querySelectorAll("#comments-list .cmt").length === 1'))
        press("j", "R")
        wait_until(lambda: status(third) == "open")
        press("F", "F", "F")
        wait_until(lambda: browser.execute_script(
            'return document.querySelector("#comment-filter").value === "open"'
            ' && document.querySelectorAll("#comments-list .cmt").length === 4'))
        # With comments picked, R resolves them rather than the ringed one.
        press("g", "g", "x", "j", "R")
        wait_until(lambda: status(first) == "resolved")
        assert status(source) == "open"
        # Over a range, R acts on the range at once, and a comment picked outside it stays
        # picked. In the resolved view R over a range reopens it.
        wait_until(lambda: picked() == [])
        press("G", "x")
        press("g", "g", "v", "j", "R")
        wait_until(lambda: status(source) == "resolved" and status(third) == "resolved")
        assert status(fourth) == "open"
        wait_until(lambda: picked() == [fourth])
        # The list shows the two gone, the ring handed to the one left, before the next key.
        wait_until(lambda: ringed() == fourth)
        press("x")
        assert picked() == []
        # With no comment ringed in a view, v holds the range from the first.
        press("f", "f", "f")
        wait_until(lambda: browser.execute_script(
            'return document.querySelectorAll("#comments-list .cmt").length === 3'))
        assert ringed() is None
        press("v", "G", "R")
        wait_until(lambda: status(first) == "open" and status(source) == "open" and status(third) == "open")
        press("F", "F", "F")
        wait_until(lambda: browser.execute_script(
            'return document.querySelector("#comment-filter").value === "open"'
            ' && document.querySelectorAll("#comments-list .cmt").length === 4'))

        # A list asked for while an earlier one is on its way stands: the earlier answer, come
        # back late, is dropped rather than drawn over it.
        browser.execute_script("""window.realFetch = window.fetch;
          window.fetch = (url, init) => new Promise((resolve) => setTimeout(() => resolve(window.realFetch(url, init)),
            String(url).includes("status=resolved") ? 1200 : 0));""", sandbox=None)
        press("f", "f", "f", "F", "F", "F")
        time.sleep(2)
        browser.execute_script("window.fetch = window.realFetch;", sandbox=None)
        assert browser.execute_script(
            'return [document.querySelector("#comment-filter").value,'
            ' document.querySelectorAll("#comments-list .cmt").length]') == ["open", 4]

        # dd deletes once the reader says yes, and a d not doubled is dropped.
        browser.execute_script("const page = window.wrappedJSObject || window; page.asked = [];"
                               "page.confirm = (message) => page.asked.push(message) && false;", sandbox=None)
        ringed_before = ringed()
        press("d", "j")
        assert ringed() != ringed_before
        press("d", "d")
        assert browser.execute_script("return (window.wrappedJSObject || window).asked;", sandbox=None) \
            == [f"Permanently delete {ringed()}?"]

        # The list's keys rest while another tab is shown, and t and T move between tabs.
        before = ringed()
        press("t")
        assert browser.execute_script('return document.querySelector(".tab-btn.active").dataset.tab') == "compile"
        press("j")
        assert ringed() == before
        press("T", "T")
        assert browser.execute_script('return document.querySelector(".tab-btn.active").dataset.tab') == "sections"
        press("t")
        assert browser.execute_script('return document.querySelector(".tab-btn.active").dataset.tab') == "comments"

        # ? lists the keys from the keys themselves, which rest under it until it closes.
        press("?")
        assert browser.execute_script('return document.querySelector("#help-dialog").open') is True
        listed = browser.execute_script('return document.querySelector("#help-dialog").textContent')
        assert "aaApply its suggestion to the file" in listed
        assert "With comments selected, R, A and ss act on the selection." in listed
        press("j")
        assert ringed() == before
        press(escape)
        assert browser.execute_script('return document.querySelector("#help-dialog").open') is False
        # A view chosen in the list atop gives the keys back to the comments, which the list
        # kept before.
        browser.execute_script('const f = document.querySelector("#comment-filter"); f.focus();'
                               ' f.value = "all"; f.dispatchEvent(new Event("change"));')
        wait_until(lambda: browser.execute_script(
            'return document.querySelectorAll("#comments-list .cmt").length === 4'))
        assert browser.execute_script('return document.activeElement.id') == "comments-list"
        press("g", "g")
        assert ringed() == browser.execute_script(
            'return document.querySelector("#comments-list .cmt").dataset.commentId')
        # A click on a card puts the ring on it and gives the list the keys, from the editor too.
        browser.execute_script(f"{editor} editor.focus();")
        browser.find_element("css selector", f"#comments-list [data-comment-id='{source}'] .cmt-status").click()
        assert ringed() == source
        assert browser.execute_script('return document.activeElement.id') == "comments-list"
        press("j")
        assert ringed() == first
        # c opens a paper note.
        press("c")
        assert browser.execute_script('return document.querySelector("#compose-dialog").open') is True
        assert browser.execute_script('return document.querySelector("#compose-anchor").textContent') \
            == "Paper-level comment"
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


@needs_browser
def test_archived_threads_have_their_own_view_and_picked_archive_action(tmp_path: Path) -> None:
    """Archive is the third visible status: its view lists kept threads apart, and the
    archive-box action moves only picked threads there."""
    import pymupdf

    (tmp_path / "paper.tex").write_text(PAPER, encoding="utf-8")
    with pymupdf.open() as pdf:
        pdf.new_page().insert_text((72, 72), "Hello world.")
        pdf.save(tmp_path / "paper.pdf")
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(f"main: paper.tex\nport: {port}\n", encoding="utf-8")

    shared = SharedProjectServer(load_config(config_path))
    browser = None
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{port}"
        wait_until(lambda: get_json(f"{base}/paper") is not None)
        kept = post_json(f"{base}/comments", {"anchor": {"kind": "paper"}, "text": "keep me"})["id"]
        working = post_json(f"{base}/comments", {"anchor": {"kind": "paper"}, "text": "work on me"})["id"]
        untouched = post_json(f"{base}/comments", {"anchor": {"kind": "paper"}, "text": "leave me"})["id"]
        post_json(f"{base}/comments/{kept}/archive", {})

        browser = chrome.launch()
        browser.set_window_rect(x=0, y=0, width=1500, height=1000)
        browser.navigate(base)
        show_view(browser, "open")

        def shown(status, expected):
            # The view is asked for and then waited for by its content: the cards of the
            # view before it stand until the new ones arrive, and both views may hold one.
            browser.execute_script(f"""
              const filter = document.querySelector("#comment-filter");
              filter.value = "{status}";
              filter.dispatchEvent(new Event("change", {{bubbles: true}}));
            """)
            return wait_until(lambda: browser.execute_script(
                'const ids = Array.from(document.querySelectorAll("[data-comment-id]"))'
                '  .map((card) => card.dataset.commentId);'
                f'return JSON.stringify([...ids].sort()) === {json.dumps(json.dumps(sorted(expected), separators=(",", ":")))} ? ids : false;'))

        # The tab of comments written here offers these views, open first, and no hidden one.
        assert browser.execute_script(
            'return Array.from(document.querySelectorAll("#comment-filter option"))'
            '.map((o) => [o.value, o.textContent]);'
        ) == [["open", "open"], ["unanswered", "unanswered"], ["archived", "archived"], ["resolved", "resolved"], ["all", "all"]]
        assert shown("open", [working, untouched]) == [working, untouched]
        assert shown("archived", [kept]) == [kept]

        def expanded_actions(comment_id):
            browser.execute_script(f'document.querySelector("[data-comment-id=\'{comment_id}\'] .cmt-head").click();')
            return wait_until(lambda: browser.execute_script(f'''
              const card = document.querySelector("[data-comment-id='{comment_id}']");
              const buttons = Array.from(card.querySelectorAll(".cmt-actions button")).map((b) => b.textContent);
              return buttons.length ? [card.querySelector(".cmt-status").textContent, buttons] : false;
            '''))

        assert expanded_actions(kept) == ["[archived]", ["Reply privately", "Reopen", "Resolve", "Delete"]]

        # One button atop the list resolves or reopens, with its word beside its icon. With
        # nothing picked it offers what the view's comments take, greyed out: Reopen in the
        # archived view, Resolve in the open one.
        slot = '''const button = document.querySelector("#resolve-picked-btn");
          return [button.getAttribute("aria-label"), button.querySelector(".wide-label").textContent, button.disabled,
                  button.querySelector(".icon-reopen").getBoundingClientRect().width > 0];'''
        assert browser.execute_script(slot) == ["Reopen", "Reopen", True, True]

        # An open card calls the action Archive, and the archive-box button moves only the
        # picked thread while leaving the other open thread alone.
        assert shown("open", [working, untouched]) == [working, untouched]
        assert browser.execute_script(slot) == ["Resolve", "Resolve", True, False]
        assert expanded_actions(working) == ["[open]", ["Reply privately", "Resolve", "Archive", "Delete"]]
        pick = lambda comment_id: browser.execute_script(
            f'document.querySelector("[data-comment-id=\'{comment_id}\'] .comment-pick").click();')
        pick(working)
        assert browser.execute_script(slot) == ["Resolve 1", "Resolve", False, False]
        assert browser.execute_script('''
          const button = document.querySelector("#archive-picked-btn");
          return [button.disabled, button.getAttribute("aria-label"), button.title];
        ''') == [False, "Archive 1", "Archive the selected comments"]
        browser.find_element("css selector", "#archive-picked-btn").click()
        wait_until(lambda: get_json(f"{base}/comments/{working}")["status"] == "archived")
        wait_until(lambda: browser.execute_script(
            f'return document.querySelectorAll("[data-comment-id]").length === 1'
            f' && document.querySelector("[data-comment-id=\'{untouched}\']") !== null;'))
        assert get_json(f"{base}/comments/{untouched}")["status"] == "open"
        assert set(shown("archived", [working, kept])) == {working, kept}

        # Picked, an archived thread reopens from the same button, which greys out once done.
        status = lambda comment_id: get_json(f"{base}/comments/{comment_id}")["status"]
        pick(kept)
        assert browser.execute_script(slot) == ["Reopen 1", "Reopen", False, True]
        browser.find_element("css selector", "#resolve-picked-btn").click()
        wait_until(lambda: status(kept) == "open")
        wait_until(lambda: browser.execute_script(slot) == ["Reopen", "Reopen", True, True])
        # A mix of open and closed picked is resolved, as R does: the open one closes, and the
        # archived one stays picked and as it was, for the button to reopen next.
        shown("all", [kept, working, untouched])
        pick(untouched)
        pick(working)
        assert browser.execute_script(slot) == ["Resolve 1", "Resolve", False, False]
        browser.find_element("css selector", "#resolve-picked-btn").click()
        wait_until(lambda: status(untouched) == "resolved")
        assert status(working) == "archived"
        wait_until(lambda: browser.execute_script(slot) == ["Reopen 1", "Reopen", False, True])
        # The resolved view offers Reopen too, greyed out while nothing is picked.
        shown("resolved", [untouched])
        assert browser.execute_script(slot) == ["Reopen", "Reopen", True, True]
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


@needs_browser
def test_undo_puts_the_last_change_of_status_back(tmp_path: Path) -> None:
    """A change of status made on the page, by key, from the row or on a card, is said in a
    line above the list with Undo, which u presses too and which puts each comment back to the
    status it had. Only the last change is undone: the next takes the line's place, views and
    tabs leave it be, and the close button or a reload takes it away."""
    import pymupdf

    (tmp_path / "paper.tex").write_text(PAPER, encoding="utf-8")
    with pymupdf.open() as pdf:
        pdf.new_page().insert_text((72, 72), "Hello world.")
        pdf.save(tmp_path / "paper.pdf")
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(f"main: paper.tex\nport: {port}\n", encoding="utf-8")
    shared = SharedProjectServer(load_config(config_path))
    browser = None
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{port}"
        wait_until(lambda: get_json(f"{base}/paper") is not None)
        add = lambda text: post_json(f"{base}/comments", {"anchor": {"kind": "paper"}, "text": text})["id"]
        first, second, third, done, kept = (add(text) for text in ("One.", "Two.", "Three.", "Done.", "Kept."))
        post_json(f"{base}/comments/{done}/resolve", {})
        post_json(f"{base}/comments/{kept}/archive", {})
        resolved_at = get_json(f"{base}/comments/{done}")["resolved"]
        statuses = lambda *ids: [get_json(f"{base}/comments/{cid}")["status"] for cid in ids]
        script = lambda code: browser.execute_script(code)
        click = lambda selector: browser.execute_script("document.querySelector(arguments[0]).click()",
                                                        script_args=[selector])
        line = lambda: script('return document.querySelector("#undo-line").offsetHeight > 0'
                              ' ? document.querySelector("#undo-text").textContent : null')
        listed = lambda: sorted(script(
            'return [...document.querySelectorAll("#comments-list [data-comment-id]")].map((c) => c.dataset.commentId)'))
        pick = lambda cid: click(f"[data-comment-id='{cid}'] .comment-pick")

        browser = chrome.launch()
        browser.navigate(base)
        show_view(browser, "open")
        wait_until(lambda: listed() == sorted([first, second, third]))
        assert line() is None
        # R resolves the ringed comment, the line says so, and u opens it again.
        script("document.activeElement.blur();")
        type_keys(browser, ["j", "R"])
        wait_until(lambda: line() == "Resolved 1 comment.")
        assert statuses(first) == ["resolved"]
        assert "(u)" in script('return document.querySelector("#undo-btn").title')
        type_keys(browser, ["u"])
        wait_until(lambda: statuses(first) == ["open"] and line() is None)
        type_keys(browser, ["?"])
        wait_until(lambda: script('return document.querySelector("#help-dialog").open'))
        assert "Undo the last status change" in script('return document.querySelector("#keys-list").textContent')
        script('document.querySelector("#help-dialog").close()')
        # Three resolved from the row, and Undo opens each again.
        wait_until(lambda: listed() == sorted([first, second, third]))
        click("#pick-all-btn")
        click("#resolve-picked-btn")
        wait_until(lambda: line() == "Resolved 3 comments.")
        assert statuses(first, second, third) == ["resolved"] * 3
        click("#undo-btn")
        wait_until(lambda: statuses(first, second, third) == ["open"] * 3 and line() is None)
        # Resolved again, the line stays in another view. A reopen of one resolved and one
        # archived takes its place, stays through a tab change, and Undo puts each back to the
        # status it had, leaving the change before it as it is.
        wait_until(lambda: listed() == sorted([first, second, third]))
        click("#pick-all-btn")
        click("#resolve-picked-btn")
        wait_until(lambda: line() == "Resolved 3 comments.")
        show_view(browser, "all")
        wait_until(lambda: listed() == sorted([first, second, third, done, kept]))
        assert line() == "Resolved 3 comments."
        pick(done)
        pick(kept)
        assert script('return document.querySelector("#resolve-picked-btn").getAttribute("aria-label")') == "Reopen 2"
        click("#resolve-picked-btn")
        wait_until(lambda: line() == "Reopened 2 comments.")
        assert statuses(done, kept) == ["open", "open"]
        click('.tab-btn[data-tab="sections"]')
        click('.tab-btn[data-tab="comments"]')
        assert line() == "Reopened 2 comments."
        click("#undo-btn")
        wait_until(lambda: statuses(done, kept) == ["resolved", "archived"] and line() is None)
        assert statuses(first, second, third) == ["resolved"] * 3
        # The comment resolved again has the moment it was resolved at before.
        assert get_json(f"{base}/comments/{done}")["resolved"] == resolved_at
        # A comment deleted after the change cannot be put back: Undo restores the other and
        # says how many no longer exist, with nothing left to undo.
        pick(done)
        pick(kept)
        click("#resolve-picked-btn")
        wait_until(lambda: line() == "Reopened 2 comments.")
        urllib.request.urlopen(urllib.request.Request(f"{base}/comments/{kept}", method="DELETE"), timeout=5).close()
        click("#undo-btn")
        wait_until(lambda: statuses(done) == ["resolved"]
                   and line() == "1 comment could not be restored because it no longer exists.")
        assert get_json(f"{base}/comments/{done}")["resolved"] == resolved_at
        assert script('return document.querySelector("#undo-btn").hidden') is True
        click("#undo-close")
        # The close button takes the line away and changes nothing.
        pick(first)
        click("#resolve-picked-btn")
        wait_until(lambda: line() == "Reopened 1 comment.")
        click("#undo-close")
        assert line() is None and statuses(first) == ["open"]
        # A card's Archive is said too, and a reload takes the line away.
        click(f"[data-comment-id='{second}'] .cmt-head")
        wait_until(lambda: script(f'return document.querySelector("[data-comment-id=\'{second}\'] .cmt-reopen") !== null'))
        click(f"[data-comment-id='{second}'] .cmt-archive")
        wait_until(lambda: line() == "Archived 1 comment.")
        browser.refresh()
        show_view(browser, "all")
        wait_until(lambda: len(listed()) == 4)
        assert line() is None and statuses(second) == ["archived"]
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


@needs_browser
def test_undo_puts_threads_back_on_overleaf_without_asking(tmp_path: Path, monkeypatch) -> None:
    """Two threads from Overleaf resolved at one press, once the reviewer says yes, are resolved
    there, and Undo reopens them there without asking. A thread Overleaf refuses to resolve is
    left out of the line, and one it refuses to put back stays on the line, which says how many
    and why, until Undo puts it back."""
    import asyncio
    import threading
    from aiohttp import web
    from aiohttp.test_utils import TestServer
    from tests.test_overleaf_live import BODY, FIGURE, MAIN, PROJECT_ID, FakeRealtime, on_the_words, said
    from tex_mcp_web import overleaf

    loop = asyncio.new_event_loop()
    threading.Thread(target=loop.run_forever, daemon=True).start()
    fake = FakeRealtime()
    fake.threads = {"t1": {"messages": [said("Ann", "One.")]}, "t2": {"messages": [said("Ann", "Two.")]}}
    fake.ranges += [on_the_words("t1"), on_the_words("t2", "Hi")]
    realtime = TestServer(fake.app, loop=loop)
    asyncio.run_coroutine_threadsafe(realtime.start_server(), loop).result(10)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config-home"))
    monkeypatch.delenv(overleaf.COOKIE_ENV, raising=False)
    overleaf.save_cookie(fake.cookie)
    # The folder holds what Overleaf holds, so the threads come in.
    (tmp_path / "main.tex").write_text(MAIN, encoding="utf-8")
    (tmp_path / "tex").mkdir()
    (tmp_path / "tex" / "body.tex").write_text(BODY, encoding="utf-8")
    (tmp_path / "a.png").write_bytes(FIGURE)
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(f"main: main.tex\nport: {port}\n"
                           f"overleaf: http://127.0.0.1:{realtime.port}/project/{PROJECT_ID}\n", encoding="utf-8")
    shared = SharedProjectServer(load_config(config_path))
    browser = None
    script = lambda code: browser.execute_script(code)
    click = lambda selector: browser.execute_script("document.querySelector(arguments[0]).click()",
                                                    script_args=[selector])
    line = lambda: script('return document.querySelector("#undo-line").offsetHeight > 0'
                          ' ? document.querySelector("#undo-text").textContent : null')
    resolved = lambda: sorted(fake.threads[thread].get("resolved", False) for thread in ("t1", "t2"))
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{port}"
        wait_until(lambda: get_json(f"{base}/paper") is not None)
        browser = chrome.launch()
        browser.navigate(base)
        wait_until(lambda: post_json(f"{base}/overleaf/comments", {}) is not None, timeout=20)
        click('.tab-btn[data-tab="overleaf-comments"]')
        show_view(browser, "open")
        wait_until(lambda: script('return document.querySelectorAll("#comments-list [data-comment-id]").length') == 2)
        script("window.asked = []; window.confirm = (words) => window.asked.push(words) > 0;"
               " window.said = []; window.alert = (words) => { window.said.push(words); };")
        pick_all = lambda: script('const all = document.querySelector("#pick-all-btn"); if (!all.checked) all.click();')
        statuses = lambda: sorted(comment["status"] for comment in get_json(f"{base}/comments")["comments"])
        check = fake._check_write

        def refuse_after_one():
            taken = len(fake.written)

            def second_refused(request):
                check(request)
                if len(fake.written) > taken:
                    raise web.HTTPInternalServerError()

            fake._check_write = second_refused

        # Overleaf takes the first of two threads resolved and refuses the second: the line
        # counts the one resolved, and Undo reopens it.
        refuse_after_one()
        pick_all()
        click("#resolve-picked-btn")
        wait_until(lambda: line() == "Resolved 1 thread.")
        assert resolved() == [False, True] and statuses() == ["open", "resolved"]
        wait_until(lambda: [words.startswith("Could not save: ") for words in script("return window.said")] == [True])
        fake._check_write = check
        click("#undo-btn")
        wait_until(lambda: resolved() == [False, False] and line() is None)
        # Both resolved, after the reviewer says yes.
        taken = len(fake.written)
        wait_until(lambda: script('return document.querySelectorAll("#comments-list [data-comment-id]").length') == 2)
        pick_all()
        click("#resolve-picked-btn")
        wait_until(lambda: line() == "Resolved 2 threads.")
        assert script("return window.asked") == ["Resolve 2 threads on Overleaf, for everyone in the project?"] * 2
        assert sorted(fake.written[taken:]) == [("resolve", "t1", "d-main"), ("resolve", "t2", "d-main")]
        assert resolved() == [True, True]
        # Overleaf takes the first thread put back and refuses the second.
        taken = len(fake.written)
        refuse_after_one()
        click("#undo-btn")
        wait_until(lambda: (line() or "").startswith("1 thread could not be undone: "))
        assert resolved() == [False, True] and len(fake.written) == taken + 1
        assert statuses() == ["open", "resolved"]
        fake._check_write = check
        click("#undo-btn")
        wait_until(lambda: resolved() == [False, False] and line() is None)
        assert [what for what, *_ in fake.written[taken:]] == ["reopen", "reopen"]
        wait_until(lambda: statuses() == ["open", "open"])
        assert len(script("return window.asked")) == 2 and len(script("return window.said")) == 1
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()
        asyncio.run_coroutine_threadsafe(realtime.close(), loop).result(10)
        loop.call_soon_threadsafe(loop.stop)


@needs_browser
def test_split_puts_the_translation_where_settings_says(tmp_path: Path, monkeypatch) -> None:
    """The ⋯ menu's item names the language and is checked while the translation shows. The
    translation sits under the Preview in Preview, under the editor in Source, and in Split
    where Settings puts it; each place keeps its grip's share and the choice survives a
    reload. A narrow window stacks every pane."""
    import pymupdf

    (tmp_path / "paper.tex").write_text(PAPER, encoding="utf-8")
    with pymupdf.open() as pdf:
        pdf.new_page().insert_text((72, 72), "Hello world.")
        pdf.save(tmp_path / "paper.pdf")
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(
        f"main: paper.tex\nport: {port}\ntranslation:\n  language: Korean\n", encoding="utf-8")

    shared = SharedProjectServer(load_config(config_path))
    browser = None
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{port}"
        wait_until(lambda: get_json(f"{base}/paper") is not None)
        browser = chrome.launch()
        browser.set_window_rect(x=0, y=0, width=1500, height=1000)
        browser.navigate(base)

        def boxes():
            return browser.execute_script("""
              const out = {};
              for (const [name, id] of [["preview", "pdf-pane"], ["source", "source-pane"],
                                        ["translation", "translation-pane"]]) {
                const element = document.getElementById(id);
                if (getComputedStyle(element).display === "none") continue;
                const box = element.getBoundingClientRect();
                out[name] = [box.left, box.top, box.right, box.bottom].map(Math.round);
              }
              return out;
            """)

        def choose(place):
            browser.execute_script(f'document.querySelector("[data-place-choice={place}]").click();')
            return wait_until(lambda: (lambda shown: shown if len(shown) >= 2 else False)(boxes()))

        def view(name):
            browser.execute_script(f'document.querySelector(".view-tab[data-view={name}]").click();')

        # The item in the ⋯ menu names the language, and its check mark follows the pane.
        item = '''const item = document.querySelector("#translation-btn");
          return [item.getClientRects().length > 0, item.textContent, item.getAttribute("role"),
                  item.getAttribute("aria-checked"), getComputedStyle(item, "::after").content];'''
        wait_until(lambda: browser.execute_script(item)[1] == "Translation: Korean")
        browser.execute_script('document.querySelector("#more-btn").click();')
        assert browser.execute_script(item) == [True, "Translation: Korean", "menuitemcheckbox", "false", "none"]
        assert set(boxes()) == {"preview"}
        browser.find_element("css selector", "#translation-btn").click()
        shown = wait_until(lambda: (lambda b: b if "translation" in b else False)(boxes()))
        assert shown["translation"][1] > shown["preview"][3]           # under the Preview
        assert shown["translation"][0] == shown["preview"][0]
        # A language with no command: the pane says the command is not set and how to set it.
        wait_until(lambda: browser.execute_script('return document.querySelector("#translation-body p")?.textContent')
                   == "translation.command is not set, so nothing translates the source yet.")
        assert browser.execute_script('return document.querySelector("#more-menu").hidden') is True
        browser.execute_script('document.querySelector("#more-btn").click();')
        assert browser.execute_script(item)[3:] == ["true", '"✓"']
        browser.find_element("css selector", "#translation-btn").click()
        wait_until(lambda: set(boxes()) == {"preview"})
        assert browser.execute_script(item)[3:] == ["false", "none"]
        browser.execute_script('document.querySelector("#translation-btn").click();')
        wait_until(lambda: "translation" in boxes())

        view("source")
        shown = wait_until(lambda: (lambda b: b if "source" in b else False)(boxes()))
        assert set(shown) == {"source", "translation"}
        assert shown["translation"][1] > shown["source"][3]

        # Settings offers the four places, the remembered one marked.
        view("split")
        browser.execute_script('document.querySelector("#settings-btn").click();')
        wait_until(lambda: browser.execute_script('return document.querySelector("#settings-dialog").open'))
        assert browser.execute_script('''return [...document.querySelectorAll("[data-place-choice]")].map((choice) =>
          [choice.getClientRects().length > 0, choice.textContent, choice.getAttribute("aria-checked")]);''') == [
            [True, "Under the Preview", "true"], [True, "Under the Source", "false"],
            [True, "Beside the Source", "false"], [True, "In place of the Source", "false"]]
        shown = choose("preview")
        assert shown["translation"][1] > shown["preview"][3]
        assert shown["source"][0] > shown["preview"][2] and shown["source"][0] > shown["translation"][2]
        assert shown["source"][3] == shown["translation"][3]           # Source spans both rows

        shown = choose("source")
        assert shown["translation"][1] > shown["source"][3]
        assert shown["translation"][0] == shown["source"][0] > shown["preview"][2]
        assert shown["preview"][3] == shown["translation"][3]

        shown = choose("column")
        assert shown["preview"][2] < shown["source"][0] < shown["source"][2] < shown["translation"][0]
        assert shown["preview"][1] == shown["source"][1] == shown["translation"][1]

        # The translation grip's share in this place moves by a key and stays this place's.
        before = shown["translation"][0]
        browser.execute_script("""
          const grip = document.querySelector("#translation-grip");
          grip.dispatchEvent(new KeyboardEvent("keydown", {key: "ArrowLeft", bubbles: true}));
        """)
        moved = wait_until(lambda: (lambda b: b if b["translation"][0] < before - 10 else False)(boxes()))
        assert browser.execute_script(
            'return document.querySelector("#translation-grip").getAttribute("aria-orientation");'
        ) == "vertical"

        shown = choose("replace")
        assert set(shown) == {"preview", "translation"}
        assert shown["translation"][0] > shown["preview"][2]
        # The choice is Split's: Preview keeps the translation under its pane.
        view("pdf")
        shown = wait_until(lambda: (lambda b: b if set(b) == {"preview", "translation"}
                                    and b["translation"][1] > b["preview"][3] else False)(boxes()))
        view("split")

        choose("column")
        browser.execute_script('document.querySelector("#settings-dialog").close();')
        browser.refresh()
        shown = wait_until(lambda: (lambda b: b if len(b) == 3 else False)(boxes()))
        assert browser.execute_script(
            'return document.querySelector("[aria-checked=true][data-place-choice]").dataset.placeChoice;') == "column"
        assert shown["translation"][0] == moved["translation"][0]

        # A narrow window stacks the three panes in the order the place reads.
        browser.set_window_rect(x=0, y=0, width=900, height=1000)
        shown = wait_until(lambda: (lambda b: b if b["source"][1] > b["preview"][3] else False)(boxes()))
        assert shown["preview"][3] < shown["source"][1] < shown["source"][3] < shown["translation"][1]
        assert browser.execute_script(
            'return document.querySelector("#split-grip").getAttribute("aria-orientation");'
        ) == "horizontal"
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


@needs_browser
def test_the_more_menu_opens_overleaf_and_its_comments_have_their_own_tab(tmp_path: Path) -> None:
    """The top bar and the more menu open the Overleaf dialog, which asks for the
    project's link first. Comments from Overleaf are in the leaf Comments tab, apart from
    the comments written here."""
    import pymupdf

    from tex_mcp_web.comments import (CommentStore, OverleafDraft, PaperAnchor, ResolvedSource,
                                      SourceRangeAnchor, capture_source_selector)
    from tex_mcp_web.mcp_server import _draft_ranges

    (tmp_path / "paper.tex").write_text(PAPER, encoding="utf-8")
    with pymupdf.open() as pdf:
        pdf.new_page().insert_text((72, 72), "Hello world.")
        pdf.save(tmp_path / "paper.pdf")
    # Threads on Overleaf earlier: their comments here, and the ledger naming them. The first
    # waits for the reviewer, who answered the second from here and the third on Overleaf,
    # and opened the fourth from a draft here.
    kept = CommentStore(tmp_path / ".tex-mcp-web" / "comments.json")
    brought = kept.add(PaperAnchor(), "Say hello properly.", name="A. Reviewer")
    answered = kept.add(PaperAnchor(), "Which words?", name="A. Reviewer")
    kept.sent_to_overleaf(answered.id, "These.", "", None)
    answered_there = kept.add(PaperAnchor(), "Is this clear?", name="A. Reviewer")
    kept.reply(answered_there.id, "Yes, see the intro.", "human", name="Me Myself")

    def draft(text):
        ranges, texts = _draft_ranges(tmp_path, ["paper.tex:3-3"])
        return kept.add_overleaf_thread(
            SourceRangeAnchor(file="paper.tex", line_start=3, line_end=3), OverleafDraft(text, ranges),
            ResolvedSource(file="paper.tex", line_start=3, line_end=3),
            capture_source_selector(tmp_path / "paper.tex", 3, 3), texts)

    opened_here = draft("Opened from here.")
    kept.sent_to_overleaf(opened_here.id, "Opened from here.", "", opened_here.overleaf_draft)
    (tmp_path / ".tex-mcp-web" / "overleaf-imported.json").write_text(json.dumps(
        {"t1": {"comment": brought.id, "messages": 1, "seen": ["#0"]},
         "t2": {"comment": answered.id, "entries": {}}, "t3": {"comment": answered_there.id, "entries": {}},
         "t4": {"comment": opened_here.id, "entries": {}}}),
        encoding="utf-8")
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(f"main: paper.tex\nport: {port}\n", encoding="utf-8")
    shared = SharedProjectServer(load_config(config_path))
    browser = None
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{port}"
        wait_until(lambda: get_json(f"{base}/paper") is not None)
        browser = chrome.launch()
        browser.navigate(base)
        wait_until(lambda: browser.execute_script('return document.querySelector("#comments-list") !== null'))
        # Unconnected, the top bar still offers Overleaf, and its button opens the dialog.
        top = 'const b = document.querySelector("#overleaf-live-btn"); return [b.hidden, b.textContent];'
        assert browser.execute_script(top) == [False, "Connect Overleaf"]
        browser.execute_script('document.querySelector("#overleaf-live-btn").click()')
        wait_until(lambda: browser.execute_script('return document.querySelector("#settings-dialog").open'))
        browser.execute_script('document.querySelector("#settings-dialog").close()')
        # On a phone the row has no room for it or for the gear, and the ⋯ menu offers Settings.
        size = browser.execute_script("return [innerWidth, innerHeight]")
        drawn = lambda selector: browser.execute_script(f'return getComputedStyle(document.querySelector("{selector}")).display')
        assert drawn("#settings-btn") != "none" and drawn("#settings-menu-btn") == "none"
        browser.set_window_rect(width=480, height=800)
        wait_until(lambda: drawn("#overleaf-live-btn") == "none" and drawn("#settings-btn") == "none")
        browser.execute_script('document.querySelector("#more-btn").click()')
        assert browser.execute_script('return document.querySelector("#more-menu").hidden') is False
        assert drawn("#settings-menu-btn") != "none"
        browser.execute_script('document.querySelector("#settings-menu-btn").click()')
        wait_until(lambda: browser.execute_script('return document.querySelector("#settings-dialog").open'))
        assert browser.execute_script('return document.querySelector("#more-menu").hidden') is True
        browser.execute_script('document.querySelector("#settings-dialog").close()')
        browser.set_window_rect(width=size[0], height=size[1])
        wait_until(lambda: drawn("#overleaf-live-btn") != "none" and drawn("#settings-btn") != "none")
        browser.execute_script('document.querySelector("#settings-btn").click()')
        wait_until(lambda: browser.execute_script('return document.querySelector("#settings-dialog").open'))
        # With no project named, Settings asks for its link before anything else.
        wait_until(lambda: browser.execute_script(
            'return !document.querySelector("#overleaf-link-row").hidden'
            ' && document.querySelector("#overleaf-connected").hidden'
            ' && document.querySelector("#overleaf-mode").hidden'))
        # A paper with threads from Overleaf shows their tab, though it names no project.
        leaf_tab = '.tab-btn[data-tab="overleaf-comments"]'
        wait_until(lambda: browser.execute_script(f"return !document.querySelector('{leaf_tab}').hidden"))
        browser.execute_script('document.querySelector("#settings-dialog").close()')
        post_suggested(base, shared, {"anchor": {"kind": "source_range", "file": "paper.tex", "line_start": 4,
                                                 "line_end": 4, "column_start": 0, "column_end": 5},
                                      "text": "Written here."}, "Hello", "Hi")
        listed = 'return document.querySelector("#comments-list").textContent'
        count = lambda selector: browser.execute_script(f'return document.querySelector("{selector}").textContent')
        show_view(browser, "open")
        wait_until(lambda: "Written here." in browser.execute_script(listed))
        assert "Say hello properly." not in browser.execute_script(listed)
        # Each tab's number counts what is unanswered in it: here the suggestion to apply, and
        # among the threads from Overleaf the two whose last message there is someone else's,
        # as far as the page knows before it hears who the reviewer is on Overleaf.
        assert count("#comments-tab-count") == "1" and count("#overleaf-tab-count") == "2"
        # However narrow the panel, its four tabs and their counts show: the words give way.
        for width in (520, 240):
            assert browser.execute_script(f'''
              document.querySelector(".layout").style.setProperty("--tex-mcp-sidebar-width", "{width}px");
              const bar = document.querySelector(".sidebar-tabs").getBoundingClientRect();
              const tabs = [...document.querySelectorAll(".tab-btn:not([hidden])")];
              return tabs.length === 4 && tabs.every((tab) => {{
                const box = tab.getBoundingClientRect();
                const count = tab.querySelector(".tab-count:not(.hidden)")?.getBoundingClientRect() ?? box;
                return box.left >= bar.left && box.right <= bar.right + 0.5 && count.right <= box.right + 0.5;
              }});''') is True
        browser.execute_script('document.querySelector(".layout").style.removeProperty("--tex-mcp-sidebar-width")')
        # The tab left takes its cards with it at once, so nothing picked or pressed before the
        # new tab's list comes acts on the tab that was left.
        assert browser.execute_script(f"""document.querySelector('{leaf_tab}').click();
          return [document.querySelectorAll('#comments-list .cmt').length,
                  document.querySelector('#comments-list').textContent];""") == [0, "Loading…"]
        # The tab opens on open, which lists every open thread and marks the ones that wait for
        # the reviewer's answer on Overleaf, and not the one answered from here.
        wait_until(lambda: browser.execute_script('return document.querySelector("#comment-filter").value') == "open")
        wait_until(lambda: "Say hello properly." in browser.execute_script(listed)
                   and "Which words?" in browser.execute_script(listed))
        unanswered_mark = lambda cid: browser.execute_script(
            f'return document.querySelector("[data-comment-id=\'{cid}\'] .cmt-unanswered") !== null')
        assert unanswered_mark(brought.id) and not unanswered_mark(answered.id)
        # The unanswered view holds the threads whose last message on Overleaf is someone
        # else's. Who the reviewer is on Overleaf comes with the page's place in the project.
        show_view(browser, "unanswered")
        wait_until(lambda: "Say hello properly." in browser.execute_script(listed))
        assert "Written here." not in browser.execute_script(listed)
        assert browser.execute_script('const f = document.querySelector("#comment-filter");'
                                      ' return [f.value, f.options[1].value, f.options[1].hidden,'
                                      ' document.querySelector("#comment-filter-name").textContent];') \
            == ["unanswered", "unanswered", False, "unanswered"]
        assert "Which words?" not in browser.execute_script(listed)
        assert "Is this clear?" in browser.execute_script(listed)
        import asyncio
        from tex_mcp_web.overleaf_live import LivePresence
        ended = LivePresence(f"https://www.overleaf.com/project/{'0' * 24}", lambda: None, lambda: None)
        ended.me = "Me Myself"
        asyncio.run_coroutine_threadsafe(shared.server.broadcast(
            {"type": "overleaf_live", **ended.snapshot()}), shared.loop).result(5)
        wait_until(lambda: "Is this clear?" not in browser.execute_script(listed))
        assert "Say hello properly." in browser.execute_script(listed)
        browser.execute_script('const f = document.querySelector("#comment-filter"); f.value = "open";'
                               ' f.dispatchEvent(new Event("change"));')
        wait_until(lambda: "Which words?" in browser.execute_script(listed) and "Is this clear?" in browser.execute_script(listed))
        # Its message goes by the name Overleaf gives the writer, with the leaf, and is
        # answered rather than edited.
        theirs = f"[data-comment-id='{brought.id}']"
        assert browser.execute_script(f'return document.querySelector("{theirs} .cmt-preview").textContent') \
            == "A. Reviewer  Say hello properly."
        browser.execute_script(f'document.querySelector("{theirs} .cmt-head").click()')
        wait_until(lambda: browser.execute_script(f'return document.querySelector("{theirs} .thread-meta") !== null'))
        assert browser.execute_script(f'''
          const meta = document.querySelector("{theirs} .thread-meta");
          const [who, when] = meta.firstChild.textContent.split(" · ");
          return [who, /^\\d\\d-\\d\\d \\d\\d:\\d\\d$/.test(when), meta.querySelector(".entry-overleaf").title,
                  meta.querySelector(".cmt-edit") === null];
        ''') == ["A. Reviewer", True, "Written on Overleaf, for everyone in the project", True]
        assert browser.execute_script('return document.querySelector("#tab-comments").classList.contains("active")')
        # Overleaf has no archive, so the tab offers none, and its filter has no archived view,
        # not even a hidden one, which Safari would still list.
        assert browser.execute_script('return document.querySelector("#archive-picked-btn").hidden') is True
        assert browser.execute_script(
            'return document.querySelector(\'#comment-filter option[value="archived"]\')') is None
        # A thread the agent drafted for Overleaf waits in this tab, with nothing said in it
        # yet: its first message is the draft, and it is sent or deleted.
        drafted = draft("Feedback and answer.")
        card = f"[data-comment-id='{drafted.id}']"
        wait_until(lambda: browser.execute_script(f'return document.querySelector("{card} .overleaf-reply-input")?.value')
                   == "Feedback and answer.")
        # The lines it describes are named where they are now: lines put in above them, even
        # ones starting as they do, move them, as they move a comment.
        label = f'return document.querySelector("{card} .cmt-overleaf .edit").textContent'
        assert browser.execute_script(label) == "paper.tex:3-3"
        (tmp_path / "paper.tex").write_text(PAPER.replace("\\section", "\\relax\n\\relax\n\\section"), encoding="utf-8")
        wait_until(lambda: browser.execute_script(label) == "paper.tex:5-5", timeout=15)
        assert "New public thread on Overleaf" in browser.execute_script(f'return document.querySelector("{card}").textContent')
        # It has no message yet, so the tab's number counts only the thread that waits for an answer.
        assert count("#overleaf-tab-count") == "1"
        browser.execute_script(f'document.querySelector("{card} .cmt-head").click()')
        wait_until(lambda: browser.execute_script(f'return document.querySelector("{card} .cmt-actions") !== null'))
        assert browser.execute_script(
            f'return [...document.querySelectorAll("{card} .cmt-actions button")].map((b) => b.textContent)') == ["Reply privately", "Delete"]
        # i puts the cursor in the thread's box for Overleaf, and Escape leaves it with its words.
        browser.execute_script(
            f'document.querySelector("{card} .cmt-overleaf-head").dispatchEvent(new MouseEvent("mousedown", {{bubbles: true}}))')
        type_keys(browser, ["i"])
        assert browser.execute_script(f'return document.activeElement.matches("{card} .overleaf-reply-input")') is True
        type_keys(browser, [""])
        assert browser.execute_script('return document.activeElement.id') == "comments-list"
        assert browser.execute_script(f'return document.querySelector("{card} .overleaf-reply-input").value') \
            == "Feedback and answer."
        # On a thread from Overleaf, whose box for Overleaf stands above, r puts the cursor in
        # the reply that stays here, and what is typed goes there, the list drawn again or not.
        browser.execute_script(
            f'document.querySelector("{theirs} .cmt-head").dispatchEvent(new MouseEvent("mousedown", {{bubbles: true}}))')
        leaf_box = f'return document.querySelector("{theirs} .overleaf-reply-input").value'
        before = browser.execute_script(leaf_box)
        type_keys(browser, ["r"])
        here = f"{theirs} .cmt-form.mode-reply .cmt-form-input"
        assert browser.execute_script(f'return document.activeElement.matches("{here}")') is True
        type_keys(browser, [*"Only for"])
        post_json(f"{base}/comments", {"anchor": {"kind": "paper"}, "text": "Another note."})
        time.sleep(1.5)
        type_keys(browser, [*" you."])
        assert browser.execute_script(f'return document.querySelector("{here}").value') == "Only for you."
        assert browser.execute_script(leaf_box) == before
        type_keys(browser, [""])
        # The leaf tab's views, open first. The drafts view holds what is not yet sent to
        # Overleaf: the thread drafted, and not the one already opened from here.
        assert browser.execute_script(
            'return [...document.querySelectorAll("#comment-filter option")].map((o) => o.textContent);') \
            == ["open", "unanswered", "drafts", "suggested edits", "hidden", "resolved", "all"]
        browser.execute_script('const f = document.querySelector("#comment-filter"); f.value = "drafts";'
                               ' f.dispatchEvent(new Event("change"));')
        listed_ids = 'return [...document.querySelectorAll("[data-comment-id]")].map((c) => c.dataset.commentId);'
        wait_until(lambda: browser.execute_script(listed_ids) == [drafted.id])
        # The drafted thread takes a reply here, about its draft, and stays in the drafts view.
        card = f'document.querySelector(\'[data-comment-id="{drafted.id}"]\')'
        browser.execute_script(f'if (!{card}.querySelector(".cmt-reply")) {card}.querySelector(".cmt-head").click()')
        wait_until(lambda: browser.execute_script(f'return {card}?.querySelector(".cmt-reply") !== null'))
        browser.execute_script(f'{card}.querySelector(".cmt-reply").click()')
        wait_until(lambda: browser.execute_script(
            f'return {card}?.querySelector(".cmt-form-input:not(.overleaf-reply-input)") !== null'))
        browser.execute_script(
            f'const box = {card}.querySelector(".cmt-form-input:not(.overleaf-reply-input)"); box.value = "Shorter, please.";'
            'box.dispatchEvent(new Event("input", {bubbles: true}));'
            f'{card}.querySelector(".cmt-form-submit").click();')
        wait_until(lambda: browser.execute_script(f'return {card}?.textContent.includes("Shorter, please.") ?? false'))
        assert browser.execute_script(listed_ids) == [drafted.id]
        assert "New public thread on Overleaf" in browser.execute_script(f"return {card}.textContent")
        # What the reviewer typed over the agent's draft stays when the agent drafts again, and
        # the card offers the new draft, which Use new draft puts in the box.
        type_over = (f'const box = {card}.querySelector(".overleaf-reply-input"); box.value = "Typed over.";'
                     'box.dispatchEvent(new Event("input", {bubbles: true}));')
        browser.execute_script(type_over)
        kept.draft_overleaf(drafted.id, kept.get(drafted.id).updated, OverleafDraft("Feedback and answer. Shorter."), {})
        wait_until(lambda: browser.execute_script(
            f'return {card}?.querySelector(".overleaf-newer blockquote")?.textContent ?? ""') == "Feedback and answer. Shorter.")
        assert browser.execute_script(f'return {card}.querySelector(".overleaf-reply-input").value') == "Typed over."
        browser.execute_script(f'{card}.querySelector(".overleaf-use").click()')
        assert browser.execute_script(f'return [{card}.querySelector(".overleaf-reply-input").value, {card}.querySelector(".overleaf-newer")]') \
            == ["Feedback and answer. Shorter.", None]
        # Reject draft takes the draft, with what was typed over it, off the card. The thread
        # says what was turned down, in an entry with no Edit, and stays one for Overleaf.
        edits = f'return {card}.querySelectorAll(".cmt-edit").length'
        before = browser.execute_script(edits)
        browser.execute_script(
            f'const box = {card}.querySelector(".overleaf-reply-input"); box.value = "Typed over.";'
            'box.dispatchEvent(new Event("input", {bubbles: true}));'
            f'{card}.querySelector(".overleaf-reject").click();')
        wait_until(lambda: browser.execute_script(
            f'return {card} !== null && {card}.querySelector(".overleaf-reject") === null'
            f' && {card}.textContent.includes("Rejected draft for Overleaf.")'))
        assert browser.execute_script(
            f'return [{card}.querySelector(".overleaf-reply-input").value,'
            f' {card}.textContent.includes("New public thread on Overleaf"), {card}.textContent.includes("Feedback and answer.")]') \
            == ["", True, True]
        assert browser.execute_script(edits) == before
        assert kept.get(drafted.id).overleaf_draft is None and kept.get(drafted.id).for_overleaf
        # The other tab has no hidden view from the moment it is chosen, not from when its
        # comments arrive.
        browser.execute_script('const f = document.querySelector("#comment-filter"); f.value = "hidden";'
                               ' f.dispatchEvent(new Event("change"));')
        assert browser.execute_script(
            'document.querySelector(\'.tab-btn[data-tab="comments"]\').click();'
            ' const f = document.querySelector("#comment-filter");'
            ' return [f.value, [...f.options].map((o) => o.value),'
            ' document.querySelector("#comment-filter-name").textContent.startsWith("open")];') \
            == ["open", ["open", "unanswered", "archived", "resolved", "all"], True]
        show_view(browser, "open")
        wait_until(lambda: "Written here." in browser.execute_script(listed))
        assert "Feedback and answer." not in browser.execute_script(
            'return [...document.querySelectorAll(".overleaf-reply-input")].map((b) => b.value).join("|")')
        assert browser.execute_script('return document.querySelector("#archive-picked-btn").hidden') is False
        # A reply the reviewer sent to Overleaf carries Edit and Delete, which act there, as
        # an entry written here carries them, and someone else's message carries neither.
        browser.execute_script('document.querySelector(\'.tab-btn[data-tab="overleaf-comments"]\').click()')
        show_view(browser, "open")
        mine = f'document.querySelector(\'[data-comment-id="{answered.id}"]\')'
        wait_until(lambda: browser.execute_script(f'return {mine} !== null'))
        browser.execute_script(f'if (!{mine}.querySelector(".thread-meta")) {mine}.querySelector(".cmt-head").click()')
        wait_until(lambda: browser.execute_script(f'return {mine}?.querySelectorAll(".thread-meta").length === 2'))
        assert browser.execute_script(
            f'return [...{mine}.querySelectorAll(".thread-meta")].map((meta) =>'
            ' [...meta.querySelectorAll("button")].map((button) => button.className))') \
            == [[], ["cmt-edit", "entry-delete"]]
        # They look as the Edit of an entry written here does.
        assert browser.execute_script(
            f'const look = (node) => {{ const s = getComputedStyle(node);'
            ' return [s.textDecorationLine, s.borderTopWidth, s.backgroundColor, s.fontSize]; };'
            f' return [".cmt-edit", ".entry-delete"].map((name) => look({mine}.querySelector(name)));') \
            == [["underline", "0px", "rgba(0, 0, 0, 0)", "12.04px"]] * 2
        # Each entry says who reads it: public on Overleaf, written there or sent there, and
        # private in a comment written here, where the line still fits a narrow panel with
        # its Edit and Delete.
        marks = lambda card: browser.execute_script(
            f'return [...{card}.querySelectorAll(".thread-meta .entry-overleaf")].map((mark) => mark.textContent)')
        assert marks(mine) == ["public", "public"]
        browser.execute_script('document.querySelector(\'.tab-btn[data-tab="comments"]\').click()')
        show_view(browser, "open")
        here = 'document.querySelector("#comments-list .cmt")'
        wait_until(lambda: browser.execute_script(f'return {here} !== null'))
        browser.execute_script(f'if (!{here}.querySelector(".thread-meta")) {here}.querySelector(".cmt-head").click()')
        wait_until(lambda: browser.execute_script(f'return {here}?.querySelector(".thread-meta .entry-delete") != null'))
        assert set(marks(here)) == {"private"}
        browser.execute_script('document.querySelector(".layout").style.setProperty("--tex-mcp-sidebar-width", "240px")')
        assert browser.execute_script(
            f'const card = {here}.getBoundingClientRect();'
            f' return [...{here}.querySelectorAll(".thread-meta")].every((meta) => [...meta.children].every((part) =>'
            ' part.getBoundingClientRect().right <= card.right + 0.5 && part.getBoundingClientRect().left >= card.left));') is True
        browser.execute_script('document.querySelector(".layout").style.removeProperty("--tex-mcp-sidebar-width")')
        # Resolve on several picked threads from Overleaf would resolve them there, for
        # everyone: the press asks first, with their number, and a no leaves all as they were.
        browser.execute_script(f"document.querySelector('{leaf_tab}').click()")
        show_view(browser, "open")
        # The other tab's threads stay listed until the tab's own are read.
        wait_until(lambda: browser.execute_script(
            f'return document.querySelector(\'#comments-list [data-comment-id="{brought.id}"]\') !== null'
            ' && document.querySelectorAll("#comments-list [data-comment-id]").length > 1'))
        browser.execute_script("window.asked = []; window.confirm = (words) => { window.asked.push(words); return false; };")
        if not browser.execute_script('return document.querySelector("#pick-all-btn").checked'):
            browser.execute_script('document.querySelector("#pick-all-btn").click()')
        picked = browser.execute_script('return document.querySelector("#resolve-picked-btn").dataset.ids.split(" ").length')
        assert picked > 1
        browser.execute_script('document.querySelector("#resolve-picked-btn").click()')
        assert browser.execute_script("return window.asked") == [
            f"Resolve {picked} threads on Overleaf, for everyone in the project?"]
        assert browser.execute_script(
            'return document.querySelector("#resolve-picked-btn").dataset.ids.split(" ").length') == picked
        assert browser.execute_script(
            'return [...document.querySelectorAll("#comments-list [data-comment-id]")].length') >= picked
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


@needs_browser
def test_the_more_menu_updates_the_install_and_says_what_is_left(tmp_path: Path, monkeypatch) -> None:
    """The ⋯ menu names the version that runs and offers Update only when a newer release is
    out. A click installs it, and a band stays across the page: first to reconnect the
    agent, since the server keeps its code, or under the relay that the server starts it by
    itself, and once a new version's server answers, to reload the page. An install that
    cannot update itself says to ask the agent."""
    import asyncio

    import pymupdf

    from tex_mcp_web import __version__
    from tex_mcp_web.shared import relay
    from tex_mcp_web.shared.update import Update, UpdateError

    (tmp_path / "paper.tex").write_text(PAPER, encoding="utf-8")
    with pymupdf.open() as pdf:
        pdf.new_page().insert_text((72, 72), "Hello world.")
        pdf.save(tmp_path / "paper.pdf")
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(f"main: paper.tex\nport: {port}\n", encoding="utf-8")
    shared = SharedProjectServer(load_config(config_path))
    newest = {"version": None}
    ran = []

    async def latest(self):
        return newest["version"], None

    async def run(self):
        ran.append(True)
        monkeypatch.setattr(Update, "on_disk", lambda self: "99.0.0")
        return "99.0.0"

    monkeypatch.setattr(Update, "news", latest)
    monkeypatch.setattr(Update, "run", run)
    monkeypatch.setattr(Update, "way", lambda self: None)
    browser = None
    script = lambda code: browser.execute_script(code)
    shown = lambda selector: script(f'return !document.querySelector("{selector}").hidden')
    said = lambda: script('return document.querySelector("#update-alert-text").textContent')

    def asked_again():
        """The page's socket is closed, as when the agent connects again, and the page asks
        the server that answers which version runs."""
        async def close():
            for socket in list(shared.server.websockets):
                await socket.close()
        asyncio.run_coroutine_threadsafe(close(), shared.loop).result(5)

    try:
        shared.ensure()
        base = f"http://127.0.0.1:{port}"
        wait_for_build(shared)
        browser = chrome.launch()
        browser.navigate(base)
        # With no newer release the menu names the version and offers no update.
        wait_until(lambda: script('return document.querySelector("#version-line").textContent')
                   == f"tex-mcp-web v{__version__}")
        assert not shown("#update-btn") and not shown("#update-alert")
        drawn = lambda selector: script(f'return getComputedStyle(document.querySelector("{selector}")).display')
        assert drawn("#update-btn") == "none" and drawn("#update-alert") == "none"
        # A release as new as the one running, or older, is no update either.
        newest["version"] = __version__
        asked_again()
        wait_until(lambda: len(shared.server.websockets) == 1, timeout=10)
        assert not shown("#update-btn")
        newest["version"] = "99.0.0"
        asked_again()
        wait_until(lambda: shown("#update-btn"), timeout=10)
        assert script('return document.querySelector("#update-btn").textContent') == "Update to v99.0.0"
        assert drawn("#update-btn") != "none"
        # An install that cannot update itself runs nothing and says who can.
        script('document.querySelector("#update-btn").click()')
        wait_until(lambda: said() == "v99.0.0 is out. Ask your agent to update tex-mcp-web.")
        assert ran == [] and shown("#update-alert-how")
        # An update that ran and brought nothing newer says so, and does not go on saying
        # that it is updating.
        async def nothing_newer(self):
            ran.append(False)
            return __version__

        monkeypatch.setattr(Update, "way", lambda self: "checkout")
        monkeypatch.setattr(Update, "run", nothing_newer)
        asked_again()
        wait_until(lambda: script('return document.querySelector("#update-btn").dataset.selfUpdate') == "true", timeout=10)
        script('document.querySelector("#update-btn").click()')
        wait_until(lambda: said() == f"This install is still v{__version__} after the update."
                                     " Ask your agent to update tex-mcp-web.")
        assert ran.pop() is False and shown("#update-btn") and drawn("#update-alert") != "none"
        monkeypatch.setattr(Update, "run", run)
        # One that can is updated by the click. The server keeps its code, so the band asks
        # for the agent to connect again, and the menu offers no second update.
        monkeypatch.setattr(Update, "way", lambda self: "checkout")
        asked_again()
        wait_until(lambda: script('return document.querySelector("#update-btn").dataset.selfUpdate') == "true", timeout=10)
        script('document.querySelector("#update-btn").click()')
        wait_until(lambda: said() == "Updated to v99.0.0. Reconnect tex-mcp in your agent to start using it.")
        assert ran == [True] and not shown("#update-btn") and not shown("#update-reload-btn")
        assert script('return document.querySelector("#update-alert-how").href').endswith("docs/reviewing.md#updating")
        # A server the relay runs starts the new code by itself between the agent's calls.
        monkeypatch.setattr(relay, "relayed", True)
        asked_again()
        wait_until(lambda: said() == "Updated to v99.0.0. tex-mcp starts it by itself between your agent's calls.",
                   timeout=10)
        assert not shown("#update-alert-how")
        monkeypatch.setattr(relay, "relayed", False)
        # The server that answers after the agent connected again runs the new version: the
        # page, loaded from the old one, asks to be reloaded.
        monkeypatch.setattr(shared.server.update, "version", "99.0.0")
        asked_again()
        wait_until(lambda: said() == "tex-mcp-web v99.0.0 is now running. Reload this page to use it.", timeout=10)
        assert shown("#update-reload-btn") and not shown("#update-alert-how")
        script('document.querySelector("#update-reload-btn").click()')
        wait_until(lambda: script('return document.querySelector("#update-alert")?.hidden === true'
                                  ' && document.querySelector("#version-line").textContent') == "tex-mcp-web v99.0.0",
                   timeout=10)
        assert not shown("#update-btn")
        # A failed update says why, and the button stays for another try.
        monkeypatch.setattr(shared.server.update, "version", __version__)
        monkeypatch.setattr(Update, "on_disk", lambda self: __version__)

        async def failed(self):
            raise UpdateError("fatal: Not possible to fast-forward")

        monkeypatch.setattr(Update, "run", failed)
        browser.navigate(base)
        wait_until(lambda: shown("#update-btn"), timeout=10)
        script('document.querySelector("#update-btn").click()')
        wait_until(lambda: said() == "The update failed.\nfatal: Not possible to fast-forward")
        assert shown("#update-btn") and script('return document.querySelector("#update-btn").disabled') is False
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


@chrome.not_in_safari("no download folder can be set for a test")
@needs_browser
def test_the_more_menu_downloads_the_pdf_and_a_section_comment_keeps_its_heading(tmp_path: Path) -> None:
    """Download PDF in the more menu saves the PDF, under its own name while no Overleaf
    project is named. With no translation configured the menu offers it all the same, with
    no check mark, and Settings has no place for it. + comment in the Sections tab lands on
    the heading it was pressed on, though another heading has the same title."""
    import pymupdf

    (tmp_path / "paper.tex").write_text(
        "\\documentclass{article}\n\\begin{document}\n"
        "\\section{Methods}\n\\subsection{Setup}\nFirst.\n"
        "\\section{Experiments}\n\\subsection{Setup}\nSecond.\n\\end{document}\n", encoding="utf-8")
    with pymupdf.open() as pdf:
        pdf.new_page().insert_text((72, 72), "Hello world.")
        pdf.save(tmp_path / "paper.pdf")
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(f"main: paper.tex\nport: {port}\n", encoding="utf-8")
    shared = SharedProjectServer(load_config(config_path))
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    browser = None
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{port}"
        wait_for_build(shared)
        browser = chrome.launch(downloads)
        browser.navigate(base)
        wait_until(lambda: browser.execute_script('return document.querySelectorAll(".paper-section").length') == 4)
        browser.execute_script('document.querySelector("#more-btn").click()')
        assert browser.execute_script('return document.querySelector("#download-pdf-btn").disabled') is False
        browser.execute_script('document.querySelector("#download-pdf-btn").click()')
        assert browser.execute_script('return document.querySelector("#more-menu").hidden') is True
        saved = downloads / "paper.pdf"
        wait_until(lambda: saved.is_file() and not list(downloads.glob("*.crdownload")))
        with urllib.request.urlopen(f"{base}/pdf", timeout=3) as response:
            assert saved.read_bytes() == response.read()

        # No translation is configured: the item reads Translation… with no check mark and opens
        # the pane all the same, and Settings shows no place to put it.
        script = browser.execute_script
        script('document.querySelector("#more-btn").click()')
        assert script('''const item = document.querySelector("#translation-btn");
          return [item.getClientRects().length > 0, item.textContent, item.getAttribute("role"),
                  item.getAttribute("aria-checked"), getComputedStyle(item, "::after").content];''') == \
            [True, "Translation…", "menuitem", None, "none"]
        browser.find_element("css selector", "#translation-btn").click()
        wait_until(lambda: script('return document.querySelector("#translation-pane").getBoundingClientRect().height > 0'))
        # The pane says what translation is and how to set it up.
        help_lines = 'return [...document.querySelectorAll("#translation-body p")].map((p) => p.textContent)'
        wait_until(lambda: len(script(help_lines)) == 3)
        assert script(help_lines)[1] == "Ask your agent: set up translation to <your language>"
        script('document.querySelector("#more-btn").click()')
        assert script('return getComputedStyle(document.querySelector("#translation-btn"), "::after").content') == "none"
        script('document.querySelector("#more-btn").click()')
        script('document.querySelector("#settings-btn").click()')
        wait_until(lambda: script('return document.querySelector("#settings-dialog").open'))
        assert script('return [...document.querySelectorAll("#settings-form h4")].filter((h) => h.getClientRects().length'
                      ' && !h.closest("#share-place")).map((h) => h.textContent)')[-1] == "Editor cursor position"
        assert script('return document.querySelector("[data-place-choice]").getClientRects().length') == 0
        script('document.querySelector("#settings-dialog").close()')

        browser.execute_script('document.querySelectorAll(".paper-section")[3].querySelector(".comment-section-btn").click()')
        wait_until(lambda: browser.execute_script('return document.querySelector("#compose-dialog").open'))
        browser.execute_script('''
          document.querySelector("#compose-text").value = "Which setup is this?";
          document.querySelector("#compose-form").requestSubmit();
        ''')
        made = wait_until(lambda: next((c for c in get_json(f"{base}/comments")["comments"]
                                        if c["thread"][0]["text"] == "Which setup is this?"), None))
        # The second Setup, to the end of the file, not the first one at line 4.
        assert (made["resolved_source"]["line_start"], made["resolved_source"]["line_end"]) == (7, 9)
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


@needs_browser
def test_the_overleaf_dialog_keeps_the_cookie_and_reads_overleaf_itself(tmp_path: Path, monkeypatch) -> None:
    """With the project named in the config, the dialog takes the reviewer's session cookie
    once, keeps it in their own config folder for them alone, never shows it again, and
    brings the project's comments in from Overleaf with one button. The paper's folder is a
    git clone of the project: the dialog says where it stands against Overleaf's branch,
    pulls and pushes, and downloads comments only once the folder has Overleaf's commits."""
    import pymupdf
    import http.server
    import stat
    import threading

    project = "0123456789abcdef01234567"
    cookie = "s%3Asecret.value"
    threads = {"t1": {"messages": [{"user": {"first_name": "A.", "last_name": "Reviewer"},
                                    "content": "Say hello properly."}]}}
    ranges = [{"id": "d1", "ranges": {"comments": [{"op": {"c": "Hello world.", "p": PAPER.index("Hello"), "t": "t1"}}]}}]

    class Overleaf(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if f"overleaf_session2={cookie}" not in self.headers.get("Cookie", ""):
                self.send_response(302)
                self.send_header("Location", "/login")
                self.end_headers()
                return
            routes = {f"/project/{project}/threads": threads, f"/project/{project}/ranges": ranges,
                      f"/project/{project}/entities": {"entities": [{"path": "/paper.tex", "type": "doc"}]}}
            if self.path in routes:
                body, kind = json.dumps(routes[self.path]).encode(), "application/json"
            elif self.path == f"/Project/{project}/doc/d1/download":
                body, kind = PAPER.encode(), "text/plain"
            else:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Disposition", 'attachment; filename="paper.tex"')
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    overleaf_server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Overleaf)
    threading.Thread(target=overleaf_server.serve_forever, daemon=True).start()
    config_home = tmp_path / "config-home"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config_home))
    monkeypatch.delenv("TEX_MCP_WEB_OVERLEAF_COOKIE", raising=False)

    def git(folder, *args):
        subprocess.run(["git", "-C", str(folder), "-c", "user.name=Someone", "-c", "user.email=someone@example.com",
                        *args], check=True, capture_output=True)

    # Overleaf's repository, a co-author's clone with one commit more, and the paper's folder.
    remote = tmp_path / "git" / project
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
    coauthor = tmp_path / "coauthor"
    subprocess.run(["git", "clone", "-q", str(remote), str(coauthor)], check=True, capture_output=True)
    (coauthor / "paper.tex").write_text(PAPER, encoding="utf-8")
    git(coauthor, "add", "paper.tex")
    git(coauthor, "commit", "-q", "-m", "first")
    git(coauthor, "push", "-q", "origin", "HEAD:main")
    paper = tmp_path / "paper"
    subprocess.run(["git", "clone", "-q", "-o", "overleaf", str(remote), str(paper)], check=True)
    (coauthor / "notes.tex").write_text("A note.\n", encoding="utf-8")
    git(coauthor, "add", "notes.tex")
    git(coauthor, "commit", "-q", "-m", "there")
    git(coauthor, "push", "-q", "origin", "HEAD:main")
    with pymupdf.open() as pdf:
        pdf.new_page().insert_text((72, 72), "Hello world.")
        pdf.save(paper / "paper.pdf")
    port = available_port()
    config_path = paper / ".tex-mcp-web.yaml"
    config_path.write_text(f"main: paper.tex\nport: {port}\n"
                           f"overleaf: http://127.0.0.1:{overleaf_server.server_port}/project/{project}\n",
                           encoding="utf-8")
    shared = SharedProjectServer(load_config(config_path))
    browser = None
    shown = lambda selector: browser.execute_script(f'return !document.querySelector("{selector}").hidden')
    status = lambda: browser.execute_script('return document.querySelector("#overleaf-status").textContent')
    text = lambda selector: browser.execute_script(f'return document.querySelector("{selector}").textContent')
    why = lambda: browser.execute_script(
        'const note = document.querySelector("#overleaf-sync-why"); return note && !note.hidden ? note.textContent : ""')
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{port}"
        wait_until(lambda: get_json(f"{base}/paper") is not None)
        browser = chrome.launch()
        browser.navigate(base)
        wait_until(lambda: browser.execute_script('return document.querySelector("#comments-list") !== null'))
        # Without the cookie the leaf tab says what is missing, and the sentence opens Settings.
        browser.execute_script('document.querySelector(\'.tab-btn[data-tab="overleaf-comments"]\').click()')
        wait_until(lambda: why() == "Save your Overleaf cookie in Settings to sync comments and send replies.")
        browser.execute_script('document.querySelector("#overleaf-sync-why button")?.click()')
        wait_until(lambda: browser.execute_script('return document.querySelector("#settings-dialog").open'))
        browser.execute_script('document.querySelector(\'.tab-btn[data-tab="comments"]\').click()')
        browser.execute_script('document.querySelector("#settings-btn").click()')
        wait_until(lambda: shown("#overleaf-direct"))
        assert shown("#overleaf-cookie-row") and not shown("#overleaf-signed")
        # Comments are synced with the cookie, so the button waits for it.
        assert browser.execute_script('return document.querySelector("#overleaf-sync-comments-btn").disabled') is True
        assert browser.execute_script('return document.querySelector("#overleaf-project").textContent').endswith(project)
        # Named in the config, the project shows as connected.
        assert shown("#overleaf-connected") and not shown("#overleaf-link-row")
        # By hand is the way a paper follows Overleaf until live is chosen, and in a git clone it
        # says Pull and Push move the commits.
        assert shown("#overleaf-mode")
        assert browser.execute_script('return document.querySelector(\'#overleaf-mode input[value="hand"]\').checked') is True
        hand_note = browser.execute_script('return document.querySelector("#overleaf-mode-hand-note").textContent')
        assert "git pull or commit & push" in hand_note and "Comments tab" in hand_note
        # The note shows the sync button's drawing, the only thing that button shows, and the
        # leaf the tab it is in shows.
        assert browser.execute_script('return document.querySelectorAll("#overleaf-mode-hand-note svg").length') == 3

        field = browser.find_element("css selector", "#overleaf-cookie")
        field.send_keys(cookie)
        type_keys(browser, ["<Enter>"])
        wait_until(lambda: status() == "Cookie saved.")
        assert browser.execute_script('return document.querySelector("#settings-dialog").open') is True
        assert not shown("#overleaf-cookie-row") and shown("#overleaf-signed")
        assert browser.execute_script('return document.querySelector("#overleaf-cookie").value') == ""
        assert cookie not in browser.execute_script("return document.documentElement.outerHTML")
        kept = config_home / "tex-mcp-web" / "overleaf-cookie"
        assert kept.read_text(encoding="utf-8").strip() == f"overleaf_session2={cookie}"
        # Windows has no such modes: the file is the user's alone by where it is.
        assert os.name != "posix" or stat.S_IMODE(kept.stat().st_mode) == 0o600

        # Overleaf has a commit the folder lacks: Pull shows in the top bar with the count, and
        # comments wait for it.
        said = lambda: browser.execute_script('return document.querySelector("#overleaf-git-state").textContent')
        disabled = lambda selector: browser.execute_script(f'return document.querySelector("{selector}").disabled')
        hidden = lambda selector: browser.execute_script(f'return document.querySelector("{selector}").hidden')
        wait_until(lambda: said().startswith("This folder is 1 commit behind Overleaf"))
        assert disabled("#overleaf-sync-comments-btn") and hidden("#git-push-btn") and not hidden("#git-pull-btn")
        assert text("#git-pull-btn") == "git pull1"
        browser.execute_script('document.querySelector("#git-pull-btn").click()')
        wait_until(lambda: said().startswith("This folder is at Overleaf's commit"))
        assert (paper / "notes.tex").exists() and status() == "git pull done."
        assert not disabled("#overleaf-sync-comments-btn") and hidden("#git-pull-btn") and hidden("#git-push-btn")
        # Behind Overleaf again, the leaf tab says why its comments wait, and git pull in a
        # terminal clears it as the button does, with nothing pressed on the page.
        browser.execute_script('document.querySelector(\'.tab-btn[data-tab="overleaf-comments"]\').click()')
        git(paper, "reset", "-q", "--hard", "HEAD~1")
        wait_until(lambda: why().startswith("This folder is 1 commit behind Overleaf. Comments sync after you run git pull"))
        assert disabled("#overleaf-sync-comments-btn")
        assert browser.execute_script('return document.querySelector("#overleaf-sync-comments-btn").title') == why()
        git(paper, "pull", "-q")
        wait_until(lambda: why() == "" and not disabled("#overleaf-sync-comments-btn"), timeout=15)
        assert said().startswith("This folder is at Overleaf's commit")
        # A commit on Overleaf that changes no file is taken in by itself: nothing to pull,
        # and no comment held back.
        git(coauthor, "commit", "-q", "--allow-empty", "-m", "nothing")
        git(coauthor, "push", "-q", "origin", "HEAD:main")
        git(paper, "fetch", "-q")
        # The page reads the folder's standing again when a source file is written.
        (paper / "paper.tex").write_text((paper / "paper.tex").read_text(encoding="utf-8"), encoding="utf-8", newline="")
        wait_until(lambda: git(paper, "rev-parse", "HEAD") == git(coauthor, "rev-parse", "HEAD"), timeout=15)
        assert why() == "" and not disabled("#overleaf-sync-comments-btn") and hidden("#git-pull-btn")
        browser.execute_script('document.querySelector(\'.tab-btn[data-tab="comments"]\').click()')

        # The sync button sits in the leaf Comments tab, with the threads it brings.
        wait_until(lambda: hidden("#overleaf-sync-comments-btn"), timeout=5)
        assert why() == ""
        browser.execute_script('document.querySelector(\'.tab-btn[data-tab="overleaf-comments"]\').click()')
        wait_until(lambda: not hidden("#overleaf-sync-comments-btn"))
        browser.execute_script('document.querySelector("#overleaf-sync-comments-btn").click()')
        wait_until(lambda: status().startswith("Synced: 1 new comments"))
        show_view(browser, "open")
        wait_until(lambda: browser.execute_script(
            'return document.querySelector("#comments-list").textContent.includes("Say hello properly.")'))

        # An edit made here and not committed: commit & push shows in the top bar once the
        # file changes, and asks first, with the file, a message the reviewer may change and
        # what goes to everyone in the project.
        git(paper, "config", "user.name", "Someone")
        git(paper, "config", "user.email", "someone@example.com")
        browser.execute_script('document.querySelector("#settings-dialog").close()')
        (paper / "paper.tex").write_text(PAPER + "% more\n", encoding="utf-8")
        wait_until(lambda: not hidden("#git-push-btn") and not disabled("#git-push-btn"), timeout=15)
        assert text("#git-push-btn") == "commit & push1"
        assert text("#overleaf-git-uncommitted").endswith(": paper.tex")
        browser.execute_script('document.querySelector("#git-push-btn").click()')
        wait_until(lambda: browser.execute_script('return document.querySelector("#commit-dialog").open'))
        assert text("#commit-files") == "paper.tex"
        assert re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d",
                            browser.execute_script('return document.querySelector("#commit-message").value'))
        assert text("#commit-sends") == "Then git push sends 1 commit to Overleaf, for everyone in the project."
        browser.execute_script('document.querySelector("#commit-message").value = "Tidy the ending"')
        browser.execute_script('document.querySelector("#commit-form").requestSubmit()')
        on_overleaf = lambda: subprocess.run(["git", "-C", str(remote), "log", "-1", "--format=%s"], check=True,
                                             capture_output=True, text=True).stdout.strip()
        wait_until(lambda: hidden("#git-push-btn") and on_overleaf() == "Tidy the ending", timeout=15)
        assert said().startswith("This folder is at Overleaf's commit") and hidden("#overleaf-git-uncommitted")
        browser.execute_script('document.querySelector("#settings-btn").click()')
        wait_until(lambda: shown("#overleaf-mode"))
        assert text("#overleaf-git-way") == "This folder is a git clone of the Overleaf project."

        # Live may be chosen here too, asked once, and By hand chosen back: each is kept in
        # the config.
        choose = lambda mode: browser.execute_script(
            f'document.querySelector(\'#overleaf-mode input[value="{mode}"]\').click()')
        browser.execute_script("(window.wrappedJSObject || window).confirm = () => true;", sandbox=None)
        choose("live")
        wait_until(lambda: status() == "Files now sync live with Overleaf.")
        assert "overleaf_sync: true" in config_path.read_text(encoding="utf-8")
        live_note = browser.execute_script('return document.querySelector("#overleaf-mode-live-note").textContent')
        assert "appear here automatically" in live_note and "go with commit & push" in live_note
        assert shown("#overleaf-git") and text("#overleaf-git-way") == "This folder is a git clone of the Overleaf project."
        choose("hand")
        wait_until(lambda: status() == "Files now sync with Overleaf by hand.")
        assert "overleaf_sync" not in config_path.read_text(encoding="utf-8")

        # Disconnected and connected again, the folder shows at once that Overleaf has a commit
        # it lacks.
        git(coauthor, "pull", "-q")
        (coauthor / "more.tex").write_text("More.\n", encoding="utf-8")
        git(coauthor, "add", "more.tex")
        git(coauthor, "commit", "-q", "-m", "more")
        git(coauthor, "push", "-q", "origin", "HEAD:main")
        browser.execute_script('document.querySelector("#overleaf-disconnect-btn").click()')
        wait_until(lambda: status() == "Disconnected." and hidden("#git-pull-btn"))
        browser.execute_script('document.querySelector("#overleaf-link").value = arguments[0];'
                               'document.querySelector("#overleaf-connect-btn").click()',
                               [f"http://127.0.0.1:{overleaf_server.server_port}/project/{project}"])
        wait_until(lambda: not hidden("#git-pull-btn") and text("#git-pull-btn") == "git pull1", timeout=15)

        # A reading of Overleaf's branch that fails says why in the leaf tab, where comments
        # wait on it. The clone's address for Overleaf leads nowhere for it. Overleaf's
        # repository itself is not moved away: a reading the page began may still be in it,
        # and Windows does not move a folder a running program is in.
        browser.execute_script('document.querySelector("#settings-dialog").close()')
        browser.execute_script('document.querySelector(\'.tab-btn[data-tab="overleaf-comments"]\').click()')
        git(paper, "remote", "set-url", "overleaf", str(tmp_path / "nowhere" / project))
        browser.execute_script('document.querySelector("#settings-btn").click()')
        wait_until(lambda: why().startswith("Could not read Overleaf's branch: "), timeout=15)
        git(paper, "remote", "set-url", "overleaf", str(remote))

        # A cookie Overleaf turns away is asked for again, though Overleaf's word may reach the
        # page before the answer to the save does.
        browser.execute_script('document.querySelector("#overleaf-cookie").value = "s%3Aturned.away";'
                               'document.querySelector("#overleaf-cookie-save").click()')
        wait_until(lambda: status() == "Cookie saved." and shown("#overleaf-cookie-row") and shown("#overleaf-signed")
                   and text("#overleaf-signed-text") == "Overleaf rejected this cookie. Paste a new one.", timeout=15)
    finally:
        overleaf_server.shutdown()
        if browser is not None:
            browser.quit()
        shared.stop()


@needs_browser
def test_a_file_that_differs_from_overleaf_waits_for_a_choice_on_the_page(tmp_path: Path, monkeypatch) -> None:
    """With overleaf_sync, a file that differs from Overleaf's at the start is listed with
    a choice; choosing Overleaf's text writes it, and the panel says the file is in step."""
    import asyncio
    import threading
    from aiohttp.test_utils import TestServer
    from tests.test_overleaf_sync import BODY, MAIN, PROJECT_ID, FakeOverleaf
    from tex_mcp_web import overleaf

    loop = asyncio.new_event_loop()
    threading.Thread(target=loop.run_forever, daemon=True).start()
    fake = FakeOverleaf()
    site = TestServer(fake.app, loop=loop)
    asyncio.run_coroutine_threadsafe(site.start_server(), loop).result(10)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config-home"))
    monkeypatch.delenv(overleaf.COOKIE_ENV, raising=False)
    overleaf.save_cookie(fake.cookie)
    (tmp_path / "tex").mkdir()
    (tmp_path / "main.tex").write_text(MAIN + "\n% only here", encoding="utf-8")
    (tmp_path / "tex" / "body.tex").write_text(BODY, encoding="utf-8")
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(f"main: main.tex\nport: {port}\n"
                           f"overleaf: http://127.0.0.1:{site.port}/project/{PROJECT_ID}\noverleaf_sync: true\n",
                           encoding="utf-8")
    shared = SharedProjectServer(load_config(config_path))
    browser = None
    text = lambda selector: browser.execute_script(f'return document.querySelector("{selector}").textContent')
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{port}"
        wait_until(lambda: get_json(f"{base}/paper") is not None)
        browser = chrome.launch()
        browser.navigate(base)
        wait_until(lambda: browser.execute_script(
            'return document.querySelector(\'#overleaf-sync-files [data-path="main.tex"]\') !== null'), timeout=20)
        assert "needs a decision" in text("#overleaf-sync-head")
        # Files kept the same both ways bring new threads in by themselves: nothing to press.
        assert browser.execute_script('return document.querySelector("#overleaf-sync-comments-btn").hidden') is True
        assert browser.execute_script(
            'return document.querySelector("#overleaf-live-btn").classList.contains("trouble")') is True
        assert "1 waiting" in text("#overleaf-live-label")
        # The file that waits is said across the top of the page, with its choices, without
        # opening the Overleaf panel.
        assert browser.execute_script('return document.querySelector("#overleaf-sync-alert").hidden') is False
        assert browser.execute_script(
            'return document.querySelector("#overleaf-sync-alert").getBoundingClientRect().height') > 20
        assert "Out of sync with Overleaf: main.tex" in text("#overleaf-sync-alert")
        assert [b for b in browser.execute_script(
            'return [...document.querySelectorAll("#overleaf-sync-alert button")].map((b) => b.textContent)')] == [
            "Open the file", "Use Overleaf's version", "Send this file's version"]
        assert (tmp_path / "main.tex").read_text(encoding="utf-8") == MAIN + "\n% only here"
        # A thread written on Overleaf meanwhile waits for every file to be settled, and the leaf
        # tab says so.
        fake.threads["t9"] = {"messages": [{"id": "m-0", "user": {"first_name": "Co"}, "content": "Is this right?"}]}
        fake.comment("d-body", "t9", "Body text.")
        asyncio.run_coroutine_threadsafe(fake.broadcast("new-comment", "t9", {}), loop).result(10)
        browser.execute_script('document.querySelector(\'.tab-btn[data-tab="overleaf-comments"]\').click()')
        wait_until(lambda: browser.execute_script(
            'const note = document.querySelector("#overleaf-sync-why"); return note && !note.hidden ? note.textContent : ""')
            == "1 new Overleaf thread will appear once every file is in sync.", timeout=15)
        browser.execute_script("(window.wrappedJSObject || window).confirm = () => true;", sandbox=None)
        browser.execute_script("document.querySelector('#overleaf-sync-alert .overleaf-sync-overleaf').click()")
        wait_until(lambda: (tmp_path / "main.tex").read_text(encoding="utf-8") == MAIN, timeout=15)
        wait_until(lambda: "2 files in sync with Overleaf" in text("#overleaf-sync-head"), timeout=15)
        assert browser.execute_script('return document.querySelector("#overleaf-sync-alert").hidden') is True
        assert "waiting" not in text("#overleaf-live-label")
        assert fake.docs["d-main"]["text"] == MAIN
        assert list((tmp_path / ".tex-mcp-web" / "overleaf-sync" / "kept").glob("main.tex.here.*"))
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()
        asyncio.run_coroutine_threadsafe(site.close(), loop).result(10)
        loop.call_soon_threadsafe(loop.stop)


@needs_browser
def test_a_folder_without_git_gets_and_sends_by_hand_from_the_top_bar(tmp_path: Path, monkeypatch) -> None:
    """By hand in a folder that is no git clone, the top bar's two buttons are Get and Send,
    with the leaf, shown when there are edits to move, each counting the files it moves."""
    import asyncio
    import threading
    from aiohttp.test_utils import TestServer
    from tests.test_overleaf_sync import BODY, FIGURE, MAIN, PROJECT_ID, FakeOverleaf
    from tex_mcp_web import overleaf

    loop = asyncio.new_event_loop()
    threading.Thread(target=loop.run_forever, daemon=True).start()
    fake = FakeOverleaf()
    site = TestServer(fake.app, loop=loop)
    asyncio.run_coroutine_threadsafe(site.start_server(), loop).result(10)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config-home"))
    monkeypatch.delenv(overleaf.COOKIE_ENV, raising=False)
    overleaf.save_cookie(fake.cookie)
    (tmp_path / "tex").mkdir()
    (tmp_path / "main.tex").write_text(MAIN, encoding="utf-8")
    (tmp_path / "tex" / "body.tex").write_text(BODY, encoding="utf-8")
    (tmp_path / "fig").mkdir()
    (tmp_path / "fig" / "plot.png").write_bytes(FIGURE)
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(f"main: main.tex\nport: {port}\n"
                           f"overleaf: http://127.0.0.1:{site.port}/project/{PROJECT_ID}\n", encoding="utf-8")
    shared = SharedProjectServer(load_config(config_path))
    browser = None
    text = lambda selector: browser.execute_script(f'return document.querySelector("{selector}").textContent')
    hidden = lambda selector: browser.execute_script(f'return document.querySelector("{selector}").hidden')
    click = lambda selector: browser.execute_script(f'document.querySelector("{selector}").click()')
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{port}"
        wait_until(lambda: get_json(f"{base}/paper") is not None)
        browser = chrome.launch()
        browser.navigate(base)
        wait_until(lambda: "is in sync with Overleaf" in text("#overleaf-git-state"), timeout=20)
        assert hidden("#git-pull-btn") and hidden("#git-push-btn")
        click("#settings-btn")
        assert text("#overleaf-git-way") == "This folder syncs with Overleaf by hand, with Get and Send."
        hand_note = text("#overleaf-mode-hand-note")
        assert "Get or" in hand_note and "Send, which appear in the top bar" in hand_note
        assert browser.execute_script('return document.querySelectorAll("#overleaf-mode-hand-note svg").length') == 7
        browser.execute_script('document.querySelector("#settings-dialog").close()')

        asyncio.run_coroutine_threadsafe(fake.coauthor("d-body", [{"p": 0, "i": "New. "}]), loop).result(10)
        (tmp_path / "main.tex").write_text(MAIN.replace("fast", "quick"), encoding="utf-8")
        click("#settings-btn")
        wait_until(lambda: not hidden("#git-pull-btn") and not hidden("#git-push-btn"), timeout=15)
        browser.execute_script('document.querySelector("#settings-dialog").close()')
        assert text("#git-pull-btn") == "Get1" and text("#git-push-btn") == "Send1"
        assert not hidden("#git-pull-btn .by-hand-mark")
        # Comments wait until nothing is left to Get or Send, as at a git commit.
        browser.execute_script('document.querySelector(\'.tab-btn[data-tab="overleaf-comments"]\').click()')
        assert browser.execute_script('return document.querySelector("#overleaf-sync-comments-btn").disabled') is True
        click("#git-pull-btn")
        wait_until(lambda: (tmp_path / "tex" / "body.tex").read_text(encoding="utf-8") == "New. " + BODY, timeout=15)
        wait_until(lambda: hidden("#git-pull-btn"), timeout=15)
        assert fake.docs["d-main"]["text"] == MAIN
        browser.execute_script("(window.wrappedJSObject || window).confirm = () => true;", sandbox=None)
        click("#git-push-btn")
        wait_until(lambda: fake.docs["d-main"]["text"] == MAIN.replace("fast", "quick"), timeout=15)
        wait_until(lambda: hidden("#git-push-btn") and "is in sync with Overleaf" in text("#overleaf-git-state"), timeout=15)
        wait_until(lambda: browser.execute_script(
            'return document.querySelector("#overleaf-sync-comments-btn").disabled') is False, timeout=15)
        # A Send that takes a while: its button waits and says Sending, however often the top
        # bar is drawn again meanwhile, so it cannot be pressed a second time.
        (tmp_path / "tex" / "intro.tex").write_text("New.\n", encoding="utf-8")
        click("#settings-btn")
        wait_until(lambda: not hidden("#git-push-btn") and text("#git-push-btn") == "Send1", timeout=15)
        browser.execute_script('document.querySelector("#settings-dialog").close()')
        fake.hold_uploads = asyncio.Event()
        browser.execute_script("""
          const button = document.querySelector("#git-push-btn");
          window.sendButton = { drawn: 0, offered: 0 };
          new MutationObserver((records) => {
            window.sendButton.drawn += records.filter((record) => record.attributeName === "title").length;
            if (!button.disabled && !button.hidden) window.sendButton.offered += 1;
          }).observe(button, { attributes: true });
        """)
        click("#git-push-btn")
        # Drawn when pressed, and again when the server says a Send is under way.
        wait_until(lambda: browser.execute_script("return window.sendButton.drawn") >= 2, timeout=15)
        waiting = browser.execute_script("""
          const button = document.querySelector("#git-push-btn");
          return [button.disabled, button.textContent, button.classList.contains("busy"),
                  document.querySelector("#git-pull-btn").disabled, window.sendButton.offered];
        """)
        assert waiting == [True, "Sending1", True, True, 0]
        click("#git-push-btn")
        loop.call_soon_threadsafe(fake.hold_uploads.set)
        wait_until(lambda: hidden("#git-push-btn") and "is in sync with Overleaf" in text("#overleaf-git-state"), timeout=15)
        assert [doc["name"] for doc in fake.docs.values()].count("intro.tex") == 1
        assert browser.execute_script("return window.sendButton.offered") == 0
        assert not browser.execute_script('return document.querySelector("#git-push-btn").classList.contains("busy")')
        # Disconnected, the top bar offers Connect Overleaf again, without a reload.
        assert hidden("#overleaf-live-btn")
        click("#settings-btn")
        click("#overleaf-disconnect-btn")
        wait_until(lambda: text("#overleaf-status") == "Disconnected.")
        browser.execute_script('document.querySelector("#settings-dialog").close()')
        wait_until(lambda: not hidden("#overleaf-live-btn") and text("#overleaf-live-label") == "Connect Overleaf")
        assert hidden("#git-pull-btn") and hidden("#git-push-btn")
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()
        asyncio.run_coroutine_threadsafe(site.close(), loop).result(10)
        loop.call_soon_threadsafe(loop.stop)


@needs_browser
def test_the_page_shows_who_is_on_overleaf_where_their_cursor_is_and_what_they_changed(
        tmp_path: Path, monkeypatch) -> None:
    """With the project named and the cookie kept, an open page sits in the Overleaf project:
    a face per collaborator in the top bar, their file and line in its list, their cursor
    drawn in the editor on that file, and a note above a file they changed."""
    import asyncio
    import pymupdf
    import threading
    from aiohttp.test_utils import TestServer
    from tests.test_overleaf_live import FIGURE, PROJECT_ID, FakeRealtime, event
    from tex_mcp_web import overleaf

    loop = asyncio.new_event_loop()
    threading.Thread(target=loop.run_forever, daemon=True).start()
    fake = FakeRealtime()
    realtime = TestServer(fake.app, loop=loop)
    asyncio.run_coroutine_threadsafe(realtime.start_server(), loop).result(10)
    push = lambda frame: asyncio.run_coroutine_threadsafe(fake.push(frame), loop).result(10)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config-home"))
    monkeypatch.delenv(overleaf.COOKIE_ENV, raising=False)
    overleaf.save_cookie(fake.cookie)
    (tmp_path / "tex").mkdir()
    (tmp_path / "main.tex").write_text(
        "\\documentclass{article}\n\\begin{document}\nHello world.\n\\input{tex/body}\n\\end{document}\n",
        encoding="utf-8")
    (tmp_path / "tex" / "body.tex").write_text("Body text.\nMore body text here.\n", encoding="utf-8")
    # Overleaf holds the same text and figure, so Get and Send have nothing to move.
    fake.texts = {"d-main": (tmp_path / "main.tex").read_text(encoding="utf-8"),
                  "d-body": (tmp_path / "tex" / "body.tex").read_text(encoding="utf-8")}
    (tmp_path / "a.png").write_bytes(FIGURE)
    with pymupdf.open() as pdf:
        pdf.new_page().insert_text((72, 72), "Hello world.")
        pdf.save(tmp_path / "main.pdf")
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(f"main: main.tex\nport: {port}\n"
                           f"overleaf: http://127.0.0.1:{realtime.port}/project/{PROJECT_ID}\n", encoding="utf-8")
    shared = SharedProjectServer(load_config(config_path))
    browser = None
    text = lambda selector: browser.execute_script(f'return document.querySelector("{selector}").textContent')

    def draft(comment_id, *reply):
        """Draft a reply on the thread as it stands. The server may be writing what it just
        read from Overleaf to the same thread, and the draft is then made on what it wrote."""
        def made():
            try:
                store.draft_overleaf(comment_id, store.get(comment_id).updated, *reply)
            except ValueError:
                return False
            return True
        wait_until(made, timeout=5)

    try:
        shared.ensure()
        base = f"http://127.0.0.1:{port}"
        wait_until(lambda: get_json(f"{base}/paper") is not None)
        browser = chrome.launch()
        browser.navigate(base)
        # A face in the top bar, with no button around it; the dialog lists where each one is.
        wait_until(lambda: text("#overleaf-live-faces") == "CA")
        assert browser.execute_script('return document.querySelector("#overleaf-live-btn").hidden') is True
        assert browser.execute_script('return document.querySelector(".overleaf-face").title') == \
            "Co Author is on Overleaf at tex/body.tex:2. Click to go to that line."
        assert "Co Author" in text("#overleaf-live-users") and "tex/body.tex:2" in text("#overleaf-live-users")
        browser.execute_script('document.querySelector(".overleaf-face").click()')
        wait_until(lambda: browser.execute_script(
            'return document.querySelector(".overleaf-cursor")?.dataset.user || ""') == "Co Author")
        assert browser.execute_script("return document.querySelector('#source-file').textContent") == "tex/body.tex"
        caret_top = lambda: browser.execute_script("return parseFloat(document.querySelector('.overleaf-cursor').style.top)")
        first_top = caret_top()

        # The cursor moves to another file: gone from this one; back here a line lower, it follows.
        push(event("clientTracking.clientUpdated", {"id": "co-1", "user_id": "u-co", "name": "Co Author",
                                                    "doc_id": "d-main", "row": 2, "column": 0}))
        wait_until(lambda: browser.execute_script("return document.querySelector('.overleaf-cursor') === null"))
        push(event("clientTracking.clientUpdated", {"id": "co-1", "user_id": "u-co", "name": "Co Author",
                                                    "doc_id": "d-body", "row": 0, "column": 2}))
        wait_until(lambda: browser.execute_script("return document.querySelector('.overleaf-cursor') !== null"))
        assert caret_top() < first_top

        push(event("otUpdateApplied", {"doc": "d-body", "op": [{"p": 0, "i": "x"}], "v": 3,
                                       "meta": {"source": "co-1", "user_id": "u-co", "ts": 1}}))
        wait_until(lambda: not browser.execute_script('return document.querySelector("#overleaf-file-notice").hidden'))
        assert text("#overleaf-file-notice").startswith("Co Author edited this file on Overleaf")
        assert "tex/body.tex" in text("#overleaf-live-changes")

        # A comment written on Overleaf is counted on the sync button in the leaf Comments tab,
        # and comes in from it.
        browser.execute_script('document.querySelector(\'.tab-btn[data-tab="overleaf-comments"]\').click()')
        fake.threads["t1"] = {"messages": [{"user": {"first_name": "Ann"}, "content": "Came in when asked."}]}
        fake.ranges.append({"id": "c1", "op": {"c": "documentclass", "p": 1, "t": "t1"}})
        push(event("new-comment", "t1", {}))
        wait_until(lambda: browser.execute_script(
            'return document.querySelector("#overleaf-sync-comments-btn").title') == "Sync comments from Overleaf (1 new)", timeout=15)
        assert text("#overleaf-sync-comments-btn .count") == "1"
        # However narrow the panel, the row over the threads stays one line inside it, with no
        # control over another: the buttons it has no room for wait behind the dots. At the
        # panel's own width the sync button and Call agent are in the row, at 560px Resolve
        # still shows its word, and at the narrowest Resolve and Send are still in the row,
        # Resolve as its icon.
        fits = '''
          const row = document.querySelector(".filter-row");
          const box = row.getBoundingClientRect();
          const shown = [...row.querySelectorAll("select, input, .icon-btn:not(.sort-icon)")]
            .filter((node) => node.offsetWidth > 0 && !node.closest(".comment-rare-group"));
          const items = shown.map((node) => node.getBoundingClientRect());
          const apart = (a, b) => a.right <= b.left + 0.5 || b.right <= a.left + 0.5;
          return box.height < 40 && items.every((a, i) => a.left >= box.left - 0.5 && a.right <= box.right + 0.5
              && items.every((b, j) => i === j || apart(a, b))) && shown.map((node) => node.id);'''
        def in_row(*ids):
            shown = browser.execute_script(fits)
            return shown and set(ids) <= set(shown)

        wait_until(lambda: in_row("comment-filter", "pick-all-btn", "resolve-picked-btn", "send-picked-btn",
                                  "overleaf-sync-comments-btn", "call-agent-btn"), timeout=5)
        for width in (560, 240):
            browser.execute_script(
                f'document.querySelector(".layout").style.setProperty("--tex-mcp-sidebar-width", "{width}px")')
            wait_until(lambda: in_row("comment-filter", "comment-rare-btn" if width == 240 else "fold-all-btn",
                                      "pick-all-btn", "resolve-picked-btn", "send-picked-btn"), timeout=5)
            resolve_word = ('return getComputedStyle(document.querySelector("#resolve-picked-btn .wide-label"))'
                            '.display !== "none"')
            assert browser.execute_script(resolve_word) is (width == 560)
            if width == 560:
                # The word Call agent shows after a press gives way before Resolve's does.
                browser.execute_script('document.querySelector("#call-agent-btn").click()')
                wait_until(lambda: text("#call-agent-word") == "Queued", timeout=5)
                assert in_row("resolve-picked-btn", "call-agent-btn") and browser.execute_script(resolve_word)
                wait_until(lambda: text("#call-agent-word") == "", timeout=5)
        browser.execute_script('document.querySelector(".layout").style.removeProperty("--tex-mcp-sidebar-width")')
        assert not browser.execute_script('return document.body.textContent.includes("Came in when asked.")')
        # The button atop the comment list syncs them in place, with no dialog.
        click = lambda selector: browser.execute_script(f'document.querySelector("{selector}").click()')
        wait_until(lambda: not browser.execute_script('return document.querySelector("#overleaf-sync-comments-btn").disabled'))
        click("#overleaf-sync-comments-btn")
        show_view(browser, "unanswered")
        wait_until(lambda: browser.execute_script(
            'return document.body.textContent.includes("Came in when asked.")'), timeout=15)
        assert browser.execute_script('return document.querySelector("#settings-dialog").open') is False
        assert text("#overleaf-sync-comments-btn .count") == ""

        # The agent's draft waits under the thread, even folded; a plain reply stays here.
        from tex_mcp_web.comments import CommentStore, DraftRange, OverleafDraft, ResolvedSource, capture_source_selector

        store = CommentStore(tmp_path / ".tex-mcp-web" / "comments.json")
        brought = store.list()[0]
        draft(brought.id, OverleafDraft("Drafted for Ann."), {})
        wait_until(lambda: browser.execute_script(
            'const box = document.querySelector(".overleaf-reply-input"); return box ? box.value : ""')
            == "Drafted for Ann.", timeout=15)
        click("[data-comment-id] .cmt-head")
        write = lambda selector, words: browser.execute_script(
            f'const box = document.querySelector("{selector}"); box.value = arguments[0];'
            'box.dispatchEvent(new Event("input", {bubbles: true}));', [words])
        wait_until(lambda: browser.execute_script('return document.querySelector(".cmt-reply") !== null'))
        click(".cmt-reply")
        wait_until(lambda: browser.execute_script('return document.querySelector(".cmt-form-input:not(.overleaf-reply-input)") !== null'))
        write(".cmt-form-input:not(.overleaf-reply-input)", "Stays here.")
        click(".cmt-form-submit")
        wait_until(lambda: browser.execute_script('return document.body.textContent.includes("Stays here.")'), timeout=15)
        assert fake.written == []
        # The box is gone once its reply is sent, and the keys are the list's again.
        wait_until(lambda: browser.execute_script(
            'return document.querySelector(".cmt-form-input:not(.overleaf-reply-input)") === null'
            ' && document.activeElement.id === "comments-list"'))
        assert "private" in text("[data-comment-id] .cmt-thread .entry-overleaf.here")
        # The reviewer edits the draft and sends it, to everyone in the project. Sending and
        # syncing take a moment, here made longer, and their buttons show the work under way
        # until the list shows what it did.
        browser.execute_script("""const real = window.fetch;
          window.fetch = (url, init) => new Promise((resolve) => setTimeout(() => resolve(real(url, init)),
            /\\/reply$|\\/overleaf\\/comments$/.test(String(url)) ? 800 : 0));""", sandbox=None)
        busy = lambda selector: browser.execute_script(
            f'return document.querySelector("{selector}")?.classList.contains("busy") ?? false')
        write(".overleaf-reply-input", "Drafted for Ann, and checked.")
        click(".overleaf-send")
        # The reviewer has decided: the thread leaves the unanswered ones at the press, before
        # Overleaf has the reply, and the tab counts it no more.
        wait_until(lambda: not browser.execute_script(
            'return document.querySelector("#comments-list").textContent.includes("Came in when asked.")'), timeout=0.6)
        assert fake.written == []
        assert browser.execute_script('return document.querySelector("#overleaf-tab-count").classList.contains("hidden")')
        wait_until(lambda: fake.written == [("reply", "t1", "Drafted for Ann, and checked.")], timeout=15)
        # Answered, it leaves the unanswered threads, and stays among the open ones.
        wait_until(lambda: not browser.execute_script(
            'return document.querySelector("#comments-list").textContent.includes("Came in when asked.")'), timeout=15)
        browser.execute_script('const f = document.querySelector("#comment-filter"); f.value = "open";'
                               ' f.dispatchEvent(new Event("change"));')
        wait_until(lambda: "public" in text("[data-comment-id] .cmt-thread .entry-overleaf.sent"), timeout=15)
        assert browser.execute_script('return document.querySelector(".overleaf-reply-input").value') == ""

        # A reply Overleaf refuses brings its thread back to the drafts view, which it leaves at
        # the press, opened, with its words and the reason. The thread's last message on Overleaf
        # is the reviewer's, so the tab counts nothing.
        draft(brought.id, OverleafDraft("Refused once."), {})
        show_view(browser, "drafts")
        wait_until(lambda: browser.execute_script(
            'return document.querySelector(".overleaf-reply-input")?.value || ""') == "Refused once.", timeout=15)
        browser.execute_script("""window.before = window.fetch;
          window.fetch = (url, init) => /\\/reply$/.test(String(url))
            ? new Promise((resolve) => setTimeout(() => resolve(new Response(
                JSON.stringify({error: "Overleaf said no."}), {status: 502})), 800))
            : window.before(url, init);""", sandbox=None)
        click(".overleaf-send")
        wait_until(lambda: browser.execute_script(
            'return document.querySelector(".overleaf-reply-input") === null'), timeout=0.6)
        wait_until(lambda: text(".overleaf-reply-note") == "Overleaf said no.", timeout=15)
        assert browser.execute_script('return document.querySelector(".overleaf-reply-input").value') == "Refused once."
        assert text("#overleaf-tab-count") == "0" and len(fake.written) == 1
        assert browser.execute_script('return document.querySelector("#overleaf-tab-count").classList.contains("hidden")')
        browser.execute_script("window.fetch = window.before;", sandbox=None)
        show_view(browser, "open")

        # Picked threads send their replies together. One whose file is not the same here as
        # on Overleaf waits for a question at the end: answered no, it stays picked with the
        # reason on its card, while the other goes. Answered yes, it goes anyway.
        fake.threads["t2"] = {"messages": [{"user": {"first_name": "Ann"}, "content": "A second one."}]}
        fake.ranges.append({"id": "c2", "op": {"c": "Hello", "p": (tmp_path / "main.tex").read_text().index("Hello"),
                                               "t": "t2"}})
        push(event("new-comment", "t2", {}))
        wait_until(lambda: text("#overleaf-sync-comments-btn .count") == "1", timeout=15)
        wait_until(lambda: not browser.execute_script('return document.querySelector("#overleaf-sync-comments-btn").disabled'))
        click("#overleaf-sync-comments-btn")
        assert busy("#overleaf-sync-comments-btn")
        wait_until(lambda: browser.execute_script(
            'return document.body.textContent.includes("A second one.")'), timeout=15)
        wait_until(lambda: not busy("#overleaf-sync-comments-btn"))
        second = next(c for c in store.list() if "A second one." in c.thread[0].text)
        main = tmp_path / "main.tex"
        main.write_text(main.read_text().replace("Hello world.", "Hello world, reworded."))
        draft(brought.id, OverleafDraft("Both go, the first."), {})
        draft(second.id, OverleafDraft("Both go, the second.", [DraftRange(
            "Hello world, reworded.", ResolvedSource("main.tex", 3, 3), capture_source_selector(main, 3, 3))]),
            {"main.tex": main.read_text()})
        wait_until(lambda: browser.execute_script(
            'return [...document.querySelectorAll(".overleaf-reply-input")].map((box) => box.value).sort().join("|")')
            == "Both go, the first.|Both go, the second.", timeout=15)
        # Only the new thread's last message is someone else's.
        assert text("#overleaf-tab-count") == "1"
        assert browser.execute_script('return document.querySelector("#send-picked-btn").disabled') is True
        for cid in (brought.id, second.id):
            click(f"[data-comment-id='{cid}'] .comment-pick")
        assert text("#send-picked-btn .count") == "2"
        browser.execute_script("const page = window.wrappedJSObject || window; page.asked = [];"
                               "page.confirm = (message) => page.asked.push(message) === 1;", sandbox=None)
        click("#send-picked-btn")
        assert busy("#send-picked-btn") and busy(f"[data-comment-id='{brought.id}'] .overleaf-send")
        wait_until(lambda: browser.execute_script(
            f'return document.querySelector("[data-comment-id=\'{second.id}\'] .overleaf-reply-note")?.textContent || ""')
            .startswith("main.tex is not the same here as on Overleaf"), timeout=15)
        assert not busy("#send-picked-btn")
        assert fake.written[1:] == [("reply", "t1", "Both go, the first.")]
        assert browser.execute_script("return (window.wrappedJSObject || window).asked", sandbox=None)[1:] == [
            "main.tex is not the same here as on Overleaf, so a reply may describe an edit Overleaf does not have yet. "
            "Send it anyway?"]
        assert text("#send-picked-btn .count") == "1"
        assert browser.execute_script(
            f'return document.querySelector("[data-comment-id=\'{second.id}\'] .overleaf-reply-input").value') \
            == "Both go, the second."
        browser.execute_script("(window.wrappedJSObject || window).confirm = () => true;", sandbox=None)
        click("#send-picked-btn")
        wait_until(lambda: fake.written[-1] == ("reply", "t2", "Both go, the second."), timeout=15)
        # Overleaf has the reply before the page has its answer, and until then the picked
        # threads' cards are busy, their Send pressed in vain.
        wait_until(lambda: not busy("#send-picked-btn"), timeout=15)
        # Sent alone from its card, such a reply asks the same before it goes.
        draft(second.id, OverleafDraft("Once more.", [DraftRange(
            "Hello world, reworded.", ResolvedSource("main.tex", 3, 3), capture_source_selector(main, 3, 3))]),
            {"main.tex": main.read_text()})
        wait_until(lambda: browser.execute_script(
            f'return document.querySelector("[data-comment-id=\'{second.id}\'] .overleaf-reply-input")?.value || ""')
            == "Once more.", timeout=15)
        browser.execute_script("const page = window.wrappedJSObject || window; page.asked = [];"
                               "page.confirm = (message) => page.asked.push(message) > 0;", sandbox=None)
        click(f"[data-comment-id='{second.id}'] .overleaf-send")
        wait_until(lambda: fake.written[-1] == ("reply", "t2", "Once more."), timeout=15)
        assert browser.execute_script("return (window.wrappedJSObject || window).asked", sandbox=None) == [
            "main.tex is not the same here as on Overleaf, so this reply may describe an edit Overleaf does not have yet. "
            "Send it anyway?"]

        # Sent, the replies wait for the reviewer no more, and the tab's number goes.
        wait_until(lambda: browser.execute_script(
            'return document.querySelector("#overleaf-tab-count").classList.contains("hidden")'))
        # Resolve on a thread's card resolves it on Overleaf, for everyone, and then here.
        # Reopen brings it back the same way. Overleaf has no archive, so neither does the tab.
        assert browser.execute_script('return document.querySelector("#archive-picked-btn").hidden') is True
        # Its card is still open from the reply written on it.
        wait_until(lambda: browser.execute_script(
            f'return document.querySelector("[data-comment-id=\'{brought.id}\'] .cmt-resolve") !== null'))
        assert browser.execute_script(
            f'return document.querySelector("[data-comment-id=\'{brought.id}\'] .cmt-archive")') is None
        click(f"[data-comment-id='{brought.id}'] .cmt-resolve")
        wait_until(lambda: fake.written[-1] == ("resolve", "t1", "d-main"), timeout=15)
        wait_until(lambda: store.get(brought.id).status == "resolved")
        browser.execute_script('const f = document.querySelector("#comment-filter"); f.value = "resolved";'
                               ' f.dispatchEvent(new Event("change"));')
        wait_until(lambda: browser.execute_script(
            f'return document.querySelector("[data-comment-id=\'{brought.id}\'] .cmt-reopen") !== null'), timeout=15)
        click(f"[data-comment-id='{brought.id}'] .cmt-reopen")
        wait_until(lambda: fake.written[-1] == ("reopen", "t1", "d-main"), timeout=15)
        wait_until(lambda: store.get(brought.id).status == "open")

        # When comments cannot be read, the page says so.
        fake.cookie = "s%3Arotated"
        push(event("new-comment", "t1", {}))
        wait_until(lambda: "not syncing" in text("#overleaf-live-status"), timeout=15)
        assert browser.execute_script(
            'return document.querySelector("#overleaf-live-btn").classList.contains("trouble")') is True
        assert browser.execute_script('return document.querySelector("#overleaf-live-btn").hidden') is False
        assert text("#overleaf-live-label") == "Comments not syncing"

        # Disconnected, the collaborators' faces and Send go with the session.
        wait_until(lambda: text("#overleaf-live-faces") == "CA"
                   and not browser.execute_script('return document.querySelector("#git-push-btn").hidden'))
        click("#overleaf-disconnect-btn")
        wait_until(lambda: text("#overleaf-status") == "Disconnected.")
        wait_until(lambda: text("#overleaf-live-faces") == "" and browser.execute_script(
            'return document.querySelector("#git-pull-btn").hidden && document.querySelector("#git-push-btn").hidden'))
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()
        asyncio.run_coroutine_threadsafe(realtime.close(), loop).result(10)
        loop.call_soon_threadsafe(loop.stop)


@needs_browser
def test_the_page_shows_the_reviewers_cursor_on_overleaf_until_settings_hides_it(tmp_path: Path, monkeypatch) -> None:
    """Show my cursor, where the page starts, tells Overleaf where the editor's cursor is;
    Hidden takes it off Overleaf and tells nothing more; Show again tells it again."""
    import asyncio
    import pymupdf
    import threading
    from aiohttp.test_utils import TestServer
    from tests.test_overleaf_live import MAIN, PROJECT_ID, FakeRealtime, positions
    from tex_mcp_web import overleaf

    loop = asyncio.new_event_loop()
    threading.Thread(target=loop.run_forever, daemon=True).start()
    fake = FakeRealtime()
    realtime = TestServer(fake.app, loop=loop)
    asyncio.run_coroutine_threadsafe(realtime.start_server(), loop).result(10)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config-home"))
    monkeypatch.delenv(overleaf.COOKIE_ENV, raising=False)
    overleaf.save_cookie(fake.cookie)
    (tmp_path / "main.tex").write_text(MAIN, encoding="utf-8")
    with pymupdf.open() as pdf:
        pdf.new_page().insert_text((72, 72), "Hi there.")
        pdf.save(tmp_path / "main.pdf")
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(f"main: main.tex\nport: {port}\n"
                           f"overleaf: http://127.0.0.1:{realtime.port}/project/{PROJECT_ID}\n", encoding="utf-8")
    shared = SharedProjectServer(load_config(config_path))
    browser = None
    editor = '(window.wrappedJSObject || window).ace.edit("source-editor")'
    click = lambda selector: browser.execute_script(f'document.querySelector("{selector}").click()')
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{port}"
        wait_until(lambda: get_json(f"{base}/paper") is not None)
        browser = chrome.launch()
        browser.navigate(base)
        click(".view-tab[data-view=source]")
        wait_until(lambda: positions(fake))
        browser.execute_script(f"{editor}.gotoLine(3, 2);")
        wait_until(lambda: positions(fake)[-1] == {"row": 2, "column": 2, "doc_id": "d-main"})
        click("#settings-btn")
        assert browser.execute_script("return document.querySelector('#overleaf-cursor').hidden") is False
        assert browser.execute_script("return document.querySelector('#overleaf-cursor input[value=show]').checked") is True
        before = len(fake.sent)
        click("#overleaf-cursor input[value=hidden]")
        wait_until(lambda: len(fake.handshakes) == 2)
        browser.execute_script(f"{editor}.gotoLine(1, 0);")
        time.sleep(1.5)
        assert positions(fake, before) == []
        click("#overleaf-cursor input[value=show]")
        wait_until(lambda: positions(fake, before) == [{"row": 0, "column": 0, "doc_id": "d-main"}])
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()
        asyncio.run_coroutine_threadsafe(realtime.close(), loop).result(10)
        loop.call_soon_threadsafe(loop.stop)


@needs_browser
def test_suggested_edits_from_overleaf_have_their_own_view_and_marks_in_the_editor(
        tmp_path: Path, monkeypatch) -> None:
    """Edits a co-author made on Overleaf with track changes on wait in the leaf tab's suggested
    edits view, counted on the tab, each card with who, when, its words and Accept and Reject.
    The editor marks the inserted words and where words were deleted, and a card shows its place."""
    import asyncio
    import threading
    from aiohttp.test_utils import TestServer
    from tests.test_overleaf_live import FIGURE, PROJECT_ID, FakeRealtime
    from tex_mcp_web import overleaf

    loop = asyncio.new_event_loop()
    threading.Thread(target=loop.run_forever, daemon=True).start()
    fake = FakeRealtime()
    realtime = TestServer(fake.app, loop=loop)
    asyncio.run_coroutine_threadsafe(realtime.start_server(), loop).result(10)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config-home"))
    monkeypatch.delenv(overleaf.COOKIE_ENV, raising=False)
    overleaf.save_cookie(fake.cookie)
    main = "\\documentclass{article}\n\\begin{document}\nHello world.\n\\end{document}\n"
    (tmp_path / "main.tex").write_text(main, encoding="utf-8")
    (tmp_path / "tex").mkdir()
    (tmp_path / "tex" / "body.tex").write_text("Body text.\n", encoding="utf-8")
    (tmp_path / "a.png").write_bytes(FIGURE)
    fake.texts = {"d-main": main, "d-body": "Body text.\n"}
    # A co-author wrote "world" over "there".
    at = main.index("world")
    stamp = {"user_id": "u-co", "ts": "2026-11-13T00:49:00.000Z"}
    fake.changes["d-main"] = [{"id": "s1", "op": {"p": at, "i": "world"}, "metadata": stamp},
                              {"id": "s2", "op": {"p": at + 5, "d": "there"}, "metadata": stamp}]
    # Track changes is on for the reviewer too.
    fake.track_state = {"u-me": True}
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(f"main: main.tex\nport: {port}\n"
                           f"overleaf: http://127.0.0.1:{realtime.port}/project/{PROJECT_ID}\n", encoding="utf-8")
    shared = SharedProjectServer(load_config(config_path))
    browser = None
    script = lambda code: browser.execute_script(code)
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{port}"
        wait_until(lambda: get_json(f"{base}/paper") is not None)
        browser = chrome.launch()
        browser.navigate(base)
        # Counted on the leaf tab, with no thread there.
        wait_until(lambda: script('return document.querySelector("#overleaf-tab-count").textContent') == "1",
                   timeout=15)
        # Settings says the page's edits go as suggestions, and says nothing of git push in a
        # folder that is no git clone of the project.
        wait_until(lambda: script('return document.querySelector("#overleaf-tracking").hidden') is False)
        assert script('return document.querySelector("#overleaf-tracking-git").hidden') is True
        script('document.querySelector(\'.tab-btn[data-tab="overleaf-comments"]\').click()')
        assert "suggested edits (1)" in script(
            'return [...document.querySelectorAll("#comment-filter option")].map((o) => o.textContent).join("|")')
        script('const f = document.querySelector("#comment-filter"); f.value = "changes";'
               'f.dispatchEvent(new Event("change"))')
        wait_until(lambda: script('return document.querySelector(".suggested-edit") !== null'))
        card = script('return document.querySelector(".suggested-edit").innerText')
        assert "Co Author" in card and "main.tex:3" in card and "there" in card and "world" in card
        # Resolve and Send give way to Accept and Reject in the row.
        wait_until(lambda: script('return [document.querySelector("#resolve-picked-btn").hidden,'
                                  ' document.querySelector("#accept-picked-btn").hidden]') == [True, False])
        # The card shows its place in the source, where the editor marks it.
        script('document.querySelector(".suggested-edit .cmt-head").click()')
        wait_until(lambda: script('return document.querySelector("#source-file")?.textContent') == "main.tex")
        wait_until(lambda: script('return [document.querySelectorAll(".source-suggested-insert").length,'
                                  ' document.querySelectorAll(".source-suggested-delete").length]') == [1, 1])
        assert browser.execute_script('return ace.edit("source-editor").getCursorPosition()',
                                      sandbox=None) == {"row": 2, "column": 6}
        # The tab's search finds it by its words, inserted or deleted, by who suggested it and
        # by when.
        found = lambda query: browser.execute_script(
            'const box = document.querySelector("#comment-search"); box.value = arguments[0];'
            ' box.dispatchEvent(new Event("input"));', script_args=[query])
        for query, finds in (("there", True), ("world", True), ('from:"co author"', True), ("from:me", False),
                             ("after:2026-01-01", True), ("before:2026-01-01", False), ("elsewhere", False)):
            found(query)
            wait_until(lambda: script('return document.querySelector("#comments-list .suggested-edit") !== null') == finds
                       and (finds or "No comments match" in script('return document.querySelector("#comments-list").textContent')))
        found("")
        wait_until(lambda: script('return document.querySelector("#comments-list .suggested-edit") !== null'))
        # Accepted on Overleaf, it leaves the view and the editor. The tab has nothing left at
        # all, and says how to start a thread.
        script('document.querySelector(".suggested-edit .change-accept").click()')
        wait_until(lambda: fake.written == [("accept", "d-main", ["s1", "s2"])])
        wait_until(lambda: script('return [...document.querySelectorAll("#comments-list .placeholder")]'
                                  '.map((line) => line.textContent)') == [
            "No suggested edits on Overleaf.",
            "To start a thread for Overleaf, select words in the Source with the leaf beside Comment pressed."])
        wait_until(lambda: script('return document.querySelectorAll(".source-suggested-insert").length') == 0)
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()
        asyncio.run_coroutine_threadsafe(realtime.close(), loop).result(10)
        loop.call_soon_threadsafe(loop.stop)


@needs_browser
def test_the_leaf_beside_comment_starts_a_thread_for_overleaf(tmp_path: Path, monkeypatch) -> None:
    """With the leaf pressed beside + Comment, a comment on source text starts a thread for
    Overleaf, in two boxes, either of which will do. The top one is the thread's first
    message, posted at once; the one below is a private note, which waits for the agent, and
    alone has the agent draft that message, as the thread waits in the leaf tab's drafts view. A
    first message Overleaf refuses stays on the thread's card as its draft, saying why."""
    import asyncio
    import threading
    from aiohttp.test_utils import TestServer
    from tests.test_overleaf_sync import BODY, FIGURE, MAIN, PROJECT_ID, FakeOverleaf
    from tex_mcp_web import overleaf
    from tex_mcp_web.comments import OverleafDraft

    loop = asyncio.new_event_loop()
    threading.Thread(target=loop.run_forever, daemon=True).start()
    fake = FakeOverleaf()
    site = TestServer(fake.app, loop=loop)
    asyncio.run_coroutine_threadsafe(site.start_server(), loop).result(10)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config-home"))
    monkeypatch.delenv(overleaf.COOKIE_ENV, raising=False)
    overleaf.save_cookie(fake.cookie)
    # The fourth line is here only, not on Overleaf yet.
    (tmp_path / "main.tex").write_text(MAIN.replace("fast.\n", "fast.\nOnly here.\n"), encoding="utf-8")
    (tmp_path / "tex").mkdir()
    (tmp_path / "tex" / "body.tex").write_text(BODY, encoding="utf-8")
    (tmp_path / "fig").mkdir()
    (tmp_path / "fig" / "plot.png").write_bytes(FIGURE)
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(f"main: main.tex\nport: {port}\n"
                           f"overleaf: http://127.0.0.1:{site.port}/project/{PROJECT_ID}\n", encoding="utf-8")
    shared = SharedProjectServer(load_config(config_path))
    browser = None
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{port}"
        wait_until(lambda: get_json(f"{base}/paper") is not None)
        browser = chrome.launch()
        browser.set_window_rect(x=0, y=0, width=1500, height=900)
        browser.navigate(base)
        script = lambda code, *args: browser.execute_script(code, script_args=list(args), sandbox=None)
        script('document.querySelector("[data-view=source]").click()')
        wait_until(lambda: script('return !document.querySelector("#source-leaf-btn").hidden'), timeout=20)
        wait_until(lambda: script('return Boolean(window.ace) && ace.edit("source-editor").getValue().includes("Only here.")'))
        wait_until(lambda: shared.server.overleaf_live is not None and shared.server.overleaf_live.status == "live",
                   timeout=20)
        leaf_title = 'return document.querySelector("#source-leaf-btn").title'
        assert script(leaf_title) == ("Overleaf threads are off: a new comment from the Source is a private comment. "
                                      "Click to start public threads on Overleaf instead.")
        script('document.querySelector("#source-leaf-btn").click()')
        assert script('return document.querySelector("#source-leaf-btn").getAttribute("aria-pressed")') == "true"
        assert script(leaf_title) == ("Overleaf threads are on: a new comment from the Source starts a public thread "
                                      "on Overleaf. Click to make new comments private.")
        store = shared.server.comments
        boxes = '[...document.querySelectorAll("#compose-form textarea")].filter((box) => box.offsetParent !== null)'

        def compose(row: int) -> None:
            script('const e = ace.edit("source-editor"); const Range = ace.require("ace/range").Range;'
                   ' e.selection.setRange(new Range(arguments[0], 0, arguments[0], 10));', row)
            wait_until(lambda: not script('return document.querySelector("#source-comment-btn").disabled'))
            script('document.querySelector("#source-comment-btn").click()')
            wait_until(lambda: script('return document.querySelector("#compose-dialog").open'))

        def fill(message: str, note: str) -> None:
            script('const [top, bottom] = [document.querySelector("#compose-message"), document.querySelector("#compose-text")];'
                   ' top.value = arguments[0]; bottom.value = arguments[1];'
                   ' for (const box of [top, bottom]) box.dispatchEvent(new Event("input", {bubbles: true}));',
                   message, note)

        def started():
            known = {comment.id for comment in made}
            return wait_until(lambda: next((comment for comment in store.list() if comment.id not in known), None))

        made = []
        compose(2)
        # Two boxes, the public message above, where the cursor starts, with what becomes of it
        # said under it, and the private note below.
        assert script(f'return [document.querySelector("#compose-title").textContent, {boxes}.map((box) => box.id),'
                      ' document.querySelector(".compose-public-note").textContent,'
                      f' {boxes}.some((box) => box.required)]') == [
            "New public thread on Overleaf", ["compose-message", "compose-text"],
            "Posted to Overleaf at once, for everyone in the project.", False]
        wait_until(lambda: script('return document.activeElement.id') == "compose-message")
        # The message's box is the larger, and the note's starts at half its rows. A box grows
        # with what is typed up to the height the page allows it, scrolls past that, and is as
        # it started once emptied.
        assert script(f'return {boxes}.map((box) => box.rows)') == [6, 3]
        start, grown, cap, scrolls, emptied = script('''
          const box = document.querySelector("#compose-message");
          const start = box.offsetHeight;
          box.value = "a line\\n".repeat(80);
          box.dispatchEvent(new Event("input", {bubbles: true}));
          const grown = box.offsetHeight, scrolls = box.scrollHeight > box.clientHeight;
          box.value = "";
          box.dispatchEvent(new Event("input", {bubbles: true}));
          return [start, grown, parseFloat(getComputedStyle(box).maxHeight), scrolls, box.offsetHeight];''')
        assert start < grown and abs(grown - cap) < 1 and scrolls and emptied == start
        # Both empty, nothing is posted.
        script('document.querySelector("#compose-form").requestSubmit()')
        time.sleep(0.5)
        assert script('return document.querySelector("#compose-dialog").open') is True and store.list() == []

        # The note alone waits for the agent's draft in the leaf tab's drafts view, private.
        fill("", "ask if the placer is fast enough, politely")
        script('document.querySelector("#compose-form").requestSubmit()')
        note_only = started()
        made.append(note_only)
        assert note_only.for_overleaf and note_only.overleaf_draft is None
        assert [entry.text for entry in note_only.waiting()] == ["ask if the placer is fast enough, politely"]
        wait_until(lambda: script('return document.querySelector(".tab-btn.active")?.dataset.tab') == "overleaf-comments")
        wait_until(lambda: script('return document.querySelector("#comment-filter").value') == "drafts")
        card = f'document.querySelector(\'[data-comment-id="{note_only.id}"]\')'
        wait_until(lambda: script(f'return {card}?.textContent.includes("New public thread on Overleaf") ?? false'))
        script(f'{card}.querySelector(".cmt-head").click()')
        wait_until(lambda: script(f'return {card}.querySelector(".entry-overleaf.here") !== null'))
        assert script(f'return {card}.querySelector(".thread-text").textContent') == "ask if the placer is fast enough, politely"
        assert fake.threads == {}

        # The message alone, sent with the control key and Enter from its box, opens the thread
        # on Overleaf at once, and nothing in it waits for the agent.
        compose(2)
        fill("Is the placer fast enough here?", "")
        script('document.querySelector("#compose-message").dispatchEvent(new KeyboardEvent("keydown",'
               ' {key: "Enter", ctrlKey: true, bubbles: true, cancelable: true}))')
        message_only = started()
        made.append(message_only)
        wait_until(lambda: len(fake.threads) == 1)
        assert [m["content"] for m in next(iter(fake.threads.values()))["messages"]] == ["Is the placer fast enough here?"]
        sent = wait_until(lambda: (kept := store.get(message_only.id)).thread and kept)
        assert [(entry.text, entry.overleaf is not None) for entry in sent.thread] == [("Is the placer fast enough here?", True)]
        assert sent.overleaf_draft is None and sent.waiting(on_overleaf=True) == []
        assert script('return document.querySelector("#compose-dialog").open') is False

        # Both: the thread opens with the message, and the note stays in it, private, waiting
        # for the agent.
        compose(2)
        fill("Could this sentence be shorter?", "keep an eye on her answer")
        script('document.querySelector("#compose-submit").click()')
        both = started()
        made.append(both)
        wait_until(lambda: len(fake.threads) == 2)
        sent = wait_until(lambda: (kept := store.get(both.id)) and len(kept.thread) == 2 and kept)
        assert [(entry.text, entry.overleaf is not None) for entry in sent.thread] == [
            ("keep an eye on her answer", False), ("Could this sentence be shorter?", True)]
        assert [entry.text for entry in sent.waiting(on_overleaf=True)] == ["keep an eye on her answer"]
        card = f'document.querySelector(\'[data-comment-id="{both.id}"]\')'
        wait_until(lambda: script(f'return {card}?.textContent.includes("Could this sentence be shorter?") ?? false'))
        script(f'{card}.querySelector(".cmt-head").click()')
        wait_until(lambda: script(f'return {card}?.querySelector(".entry-overleaf.sent") !== null'
                                  f' && {card}.querySelector(".entry-overleaf.here") !== null'))

        # On words Overleaf does not have yet, the message is refused: it stays on the card,
        # opened, as the thread's draft, saying why, and nothing reaches Overleaf.
        compose(3)
        fill("Is this new line right?", "")
        script('document.querySelector("#compose-submit").click()')
        refused = started()
        card = f'document.querySelector(\'[data-comment-id="{refused.id}"]\')'
        wait_until(lambda: script(f'return {card}?.querySelector(".overleaf-reply-note")?.textContent ?? ""')
                   == "The lines this thread is on are not in main.tex on Overleaf yet.")
        assert script(f'return {card}.querySelector(".overleaf-reply-input").value') == "Is this new line right?"
        kept = store.get(refused.id)
        assert kept.thread == [] and kept.overleaf_draft.text == "Is this new line right?"
        assert len(fake.threads) == 2
        # Refused with a note, the note is in the thread all the same, waiting for the agent.
        made.append(refused)
        compose(3)
        fill("Should this line stay?", "ask her once it is on Overleaf")
        script('document.querySelector("#compose-submit").click()')
        refused = started()
        card = f'document.querySelector(\'[data-comment-id="{refused.id}"]\')'
        wait_until(lambda: script(f'return {card}?.querySelector(".overleaf-reply-note")?.textContent ?? ""')
                   == "The lines this thread is on are not in main.tex on Overleaf yet.")
        assert script(f'return {card}.querySelector(".overleaf-reply-input").value') == "Should this line stay?"
        kept = store.get(refused.id)
        assert [entry.text for entry in kept.thread] == ["ask her once it is on Overleaf"]
        assert kept.overleaf_draft.text == "Should this line stay?"
        assert [entry.text for entry in kept.waiting()] == ["ask her once it is on Overleaf"]
        assert len(fake.threads) == 2
        # The message is the reviewer's own, which nothing offers to reject as the agent's draft.
        assert script(f'return {card}.querySelector(".overleaf-reject")') is None
        # The agent's wording for it comes into the thread as its private reply, which answers
        # the note. The box keeps the message as the reviewer wrote it, with what they typed since.
        script(f'const box = {card}.querySelector(".overleaf-reply-input"); box.value = "Should this line stay as it is?";'
               ' box.dispatchEvent(new Event("input", {bubbles: true}));')
        store.draft_overleaf(refused.id, kept.updated, OverleafDraft("Could you check whether this line should stay?"), {})
        wait_until(lambda: script(f'return {card}.textContent.includes("Could you check whether this line should stay?")'))
        assert script(f'return [{card}.querySelector(".overleaf-reply-input").value,'
                      f' {card}.querySelector(".overleaf-reject"), {card}.querySelector(".overleaf-newer")]') == [
            "Should this line stay as it is?", None, None]
        kept = store.get(refused.id)
        assert kept.overleaf_draft.text == "Should this line stay?" and kept.waiting() == []

        # The next comment from the editor goes the same way until the leaf is let go, and then
        # the dialog is the private comment's, with its one box, at the rows of the larger.
        script('document.querySelector("#source-leaf-btn").click()')
        assert script('return document.querySelector("#source-leaf-btn").getAttribute("aria-pressed")') == "false"
        compose(2)
        assert script(f'return [document.querySelector("#compose-title").textContent, {boxes}.map((box) => box.id),'
                      ' document.querySelector("#compose-text").required, document.querySelector("#compose-text").rows]') == [
            "New private comment", ["compose-text"], True, 6]
        script('document.querySelector("#compose-cancel").click()')
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()
        asyncio.run_coroutine_threadsafe(site.close(), loop).result(10)
        loop.call_soon_threadsafe(loop.stop)


@needs_browser
def test_a_page_with_its_token_on_opens_from_its_link_and_then_from_its_plain_address(
        tmp_path: Path, monkeypatch) -> None:
    """With page_token on, a browser opens the page once from its link. The token leaves the
    address bar, and the cookie the browser keeps carries the page's requests and its live
    connection, so the plain address, as a bookmark holds it, opens the page from then on."""
    from tex_mcp_web import page_token

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config-home"))
    (tmp_path / "paper.tex").write_text(PAPER, encoding="utf-8")
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(f"main: paper.tex\nport: {port}\npage_token: true\n", encoding="utf-8")
    shared = SharedProjectServer(load_config(config_path))
    browser = None

    def request(path: str, payload: dict | None = None) -> int:
        call = urllib.request.Request(f"http://127.0.0.1:{port}{path}", headers={
            "Content-Type": "application/json", **page_token.headers()},
            data=None if payload is None else json.dumps(payload).encode())
        try:
            with urllib.request.urlopen(call, timeout=5) as response:
                return response.status
        except urllib.error.HTTPError as error:
            return error.code

    try:
        shared.ensure()
        wait_until(lambda: request("/paper") == 200)
        browser = chrome.launch()
        browser.navigate(f"http://127.0.0.1:{port}/")
        assert "opens from its link" in browser.execute_script("return document.body.textContent")
        browser.navigate(page_token.link(port, True))
        show_view(browser, "open")
        wait_until(lambda: browser.execute_script("return document.querySelector('#comments-list') !== null"))
        assert browser.execute_script("return location.href") == f"http://127.0.0.1:{port}/"
        # The live connection is taken on the cookie, and a comment written elsewhere reaches
        # the page over it.
        wait_until(lambda: len(shared.server.websockets) == 1)
        assert request("/comments", {"anchor": {"kind": "paper"}, "text": "Seen through the cookie."}) == 201
        wait_until(lambda: browser.execute_script(
            "return document.body.textContent.includes('Seen through the cookie.')"), timeout=15)
        browser.navigate(f"http://127.0.0.1:{port}/")
        show_view(browser, "open")
        wait_until(lambda: browser.execute_script(
            "return document.body.textContent.includes('Seen through the cookie.')"), timeout=15)
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


@needs_browser
def test_keys_typed_in_the_pdf_viewers_own_boxes_stay_there(tmp_path: Path) -> None:
    """The PDF viewer draws its search and zoom boxes in its own shadow root. A letter typed
    there is the box's, not a comment key's, and a backslash does not fold the panel."""
    import pymupdf

    (tmp_path / "paper.tex").write_text(PAPER, encoding="utf-8")
    with pymupdf.open() as pdf:
        pdf.new_page().insert_text((72, 72), "Hello world.")
        pdf.save(tmp_path / "paper.pdf")
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(f"main: paper.tex\nport: {port}\n", encoding="utf-8")
    shared = SharedProjectServer(load_config(config_path))
    browser = None
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{port}"
        wait_for_build(shared)
        for text in ("First note.", "Second note."):
            post_json(f"{base}/comments", {"anchor": {"kind": "paper"}, "text": text})
        browser = chrome.launch()
        browser.set_window_rect(x=0, y=0, width=1400, height=900)
        browser.navigate(base)
        show_view(browser, "open")
        wait_until(lambda: browser.execute_script('return document.querySelectorAll("[data-comment-id]").length === 2'))
        ringed = lambda: browser.execute_script(
            'return document.querySelector("[data-comment-id].is-focused")?.dataset.commentId ?? null')
        browser.execute_script('document.querySelector("#comments-list").focus()')
        type_keys(browser, ["j"])
        first = wait_until(ringed)
        # The viewer's Search opens its box, which takes the focus.
        root = 'document.querySelector("embedpdf-container").shadowRoot'
        wait_until(lambda: browser.execute_script(f'return {root}.querySelector(\'button[aria-label="Search"]\') !== null',
                                                  sandbox=None))
        browser.execute_script(f'{root}.querySelector(\'button[aria-label="Search"]\').click()', sandbox=None)
        search = f'{root}.querySelector(\'input[placeholder="Search"]\')'
        wait_until(lambda: browser.execute_script(f"return {search}?.offsetWidth > 0", sandbox=None))
        browser.execute_script(f"{search}.focus()", sandbox=None)
        wait_until(lambda: browser.execute_script(f"return {root}.activeElement === {search}", sandbox=None))
        type_keys(browser, ["j", "k", "\\"])
        assert browser.execute_script(f"return {search}.value", sandbox=None) == "jk\\"
        assert ringed() == first
        assert browser.execute_script('return document.querySelector(".layout").classList.contains("sidebar-collapsed")') is False
        # Back in the list, the keys move through the comments again.
        browser.execute_script('document.querySelector("#comments-list").focus()')
        type_keys(browser, ["j"])
        wait_until(lambda: ringed() not in (None, first))
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


@needs_browser
def test_go_to_definition_follows_input_ref_and_cite(tmp_path: Path) -> None:
    """gd with Vim keys, or F12, goes from \\input to the file, from \\ref to the \\label it
    names, and from \\cite to the .bib entry, the name under the cursor in a list; Ctrl+T or
    Ctrl+O, or Shift+F12, goes back to where the jump started."""
    import pymupdf

    (tmp_path / "sec").mkdir()
    (tmp_path / "paper.tex").write_text(
        "\\documentclass{article}\n\\begin{document}\n\\input{sec/a}\n"
        "See \\cref{sec:other,sec:a} and \\cite{k0,k1}.\n\\bibliography{refs}\n\\end{document}\n",
        encoding="utf-8")
    (tmp_path / "sec" / "a.tex").write_text("\\section{A}\n\n\\label{sec:a}\nText.\n", encoding="utf-8")
    (tmp_path / "refs.bib").write_text("@book{k0,\n title={Zero}}\n\n@article{k1,\n title={One}}\n", encoding="utf-8")
    with pymupdf.open() as pdf:
        pdf.new_page().insert_text((72, 72), "Hello.")
        pdf.save(tmp_path / "paper.pdf")
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(f"main: paper.tex\nport: {port}\n", encoding="utf-8")
    shared = SharedProjectServer(load_config(config_path))
    browser = None
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{port}"
        wait_until(lambda: get_json(f"{base}/paper") is not None)
        browser = chrome.launch()
        browser.navigate(base)
        browser.execute_script('document.querySelector("[data-view=source]").click()')
        editor = '(window.wrappedJSObject || window).ace.edit("source-editor")'
        wait_until(lambda: browser.execute_script(f"return {editor}.getValue().includes('\\\\input');"))
        where = f'return [document.querySelector("#source-file").textContent, {editor}.getCursorPosition().row + 1];'

        def go(file, row, column):
            # The file panel opens the file. The editor gets its text when the fetch returns,
            # which puts the cursor at the top: a cursor placed before that is lost.
            browser.execute_script('if (!document.querySelector(".layout").classList.contains("files-open"))'
                                   ' document.querySelector("#files-btn").click();')
            entry = f'document.querySelector(\'#files-tree .files-entry[title="{file}"]\')'
            wait_until(lambda: browser.execute_script(f"return {entry} !== null"))
            browser.execute_script(f"{entry}.click();")
            text = (tmp_path / file).read_bytes().decode("utf-8")
            wait_until(lambda: browser.execute_script(f"return {editor}.getValue();") == text)
            browser.execute_script(f"{editor}.focus(); {editor}.gotoLine({row}, {column});")
            browser.actions("key", "keyboard").key_down("\ue03c").key_up("\ue03c").perform()

        go("paper.tex", 3, 3)                       # on \input{sec/a}
        assert wait_until(lambda: (now := browser.execute_script(where)) == ["sec/a.tex", 1] and now)
        go("paper.tex", 4, 26)                      # on sec:a in \cref{sec:other,sec:a}
        assert wait_until(lambda: (now := browser.execute_script(where)) == ["sec/a.tex", 3] and now)
        go("paper.tex", 4, 40)                      # on k1 in \cite{k0,k1}
        assert wait_until(lambda: (now := browser.execute_script(where)) == ["refs.bib", 4] and now)
        # Shift+F12 goes back along the jumps, to where each one started.
        browser.actions("key", "keyboard").key_down("\ue008").key_down("\ue03c") \
            .key_up("\ue03c").key_up("\ue008").perform()
        assert wait_until(lambda: (now := browser.execute_script(where)) == ["paper.tex", 4] and now)
        assert browser.execute_script(f"return {editor}.getCursorPosition().column;") == 40
        # With Vim keys, gd goes and Ctrl+T comes back.
        browser.execute_script('document.querySelector("#source-vim-btn").click()')
        wait_until(lambda: browser.execute_script(f"return Boolean({editor}.$vimModeHandler);"))
        browser.execute_script(f"{editor}.focus(); {editor}.gotoLine(3, 3);")
        browser.actions("key", "keyboard").key_down("g").key_up("g").key_down("d").key_up("d").perform()
        assert wait_until(lambda: (now := browser.execute_script(where)) == ["sec/a.tex", 1] and now)
        browser.actions("key", "keyboard").key_down("\ue009").key_down("t") \
            .key_up("t").key_up("\ue009").perform()
        assert wait_until(lambda: (now := browser.execute_script(where)) == ["paper.tex", 3] and now)
        # Ctrl+O comes back as well, since Windows browsers keep Ctrl+T for a new tab.
        browser.actions("key", "keyboard").key_down("g").key_up("g").key_down("d").key_up("d").perform()
        assert wait_until(lambda: (now := browser.execute_script(where)) == ["sec/a.tex", 1] and now)
        browser.actions("key", "keyboard").key_down("\ue009").key_down("o") \
            .key_up("o").key_up("\ue009").perform()
        assert wait_until(lambda: (now := browser.execute_script(where)) == ["paper.tex", 3] and now)
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


@needs_browser
def test_translation_numbers_its_source_lines_and_follows_the_editor(tmp_path: Path, monkeypatch) -> None:
    """Each source line's translation shows on a line of its own beside the line's number, the
    paragraph under the editor's cursor is marked and brought into view, Sync scrolls the
    translation with the editor and is kept, and so is the type size."""
    import pymupdf

    def translated(command, prompt, cwd, system):
        blocks = json.loads(prompt.split("Paragraphs (JSON):\n", 1)[1])
        return json.dumps({"t": {pid: ["T " + line for line in lines] for pid, lines in blocks.items()}})

    monkeypatch.setattr("tex_mcp_web.translate.run_command", translated)
    paragraphs = "\n\n".join(f"Paragraph number {n} has words\nacross two lines." for n in range(40))
    (tmp_path / "paper.tex").write_text(
        "\\documentclass{article}\n\\begin{document}\n\n" + paragraphs + "\n\n\\end{document}\n", encoding="utf-8")
    with pymupdf.open() as pdf:
        pdf.new_page().insert_text((72, 72), "Hello world.")
        pdf.save(tmp_path / "paper.pdf")
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(
        f"main: paper.tex\nport: {port}\ntranslation:\n  language: Korean\n  command: llm-tool --model mid\n",
        encoding="utf-8")

    shared = SharedProjectServer(load_config(config_path))
    browser = None
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{port}"
        wait_until(lambda: get_json(f"{base}/paper") is not None)
        browser = chrome.launch()
        browser.set_window_rect(x=0, y=0, width=1500, height=1000)
        browser.navigate(base)

        wait_until(lambda: browser.execute_script(
            'return document.querySelector("#translation-btn").textContent;') == "Translation: Korean")
        browser.execute_script("""
          document.querySelector("#translation-btn").click();
          document.querySelector(".view-tab[data-view=split]").click();
        """)
        wait_until(lambda: browser.execute_script("""
          const items = document.querySelectorAll(".translation-para");
          return items.length === 40 && !items[39].classList.contains("pending");
        """))
        # Korean lines break between words, not inside them.
        assert browser.execute_script("""
          const body = document.querySelector("#translation-body");
          return [body.lang, getComputedStyle(body.querySelector(".translation-text")).wordBreak];
        """) == ["ko", "keep-all"]

        labels = browser.execute_script("""
          return [...document.querySelectorAll(".translation-line")].slice(0, 4).map((x) => x.textContent);
        """)
        assert labels == ["4", "5", "7", "8"]
        assert browser.execute_script("""
          return [...document.querySelector(".translation-para").querySelectorAll(".translation-text")]
            .map((x) => x.textContent);
        """) == ["T Paragraph number 0 has words", "T across two lines."]
        # A paragraph's title, and a line's, says what a click on it does.
        assert browser.execute_script("""
          const item = document.querySelector(".translation-para");
          return [item.title, item.querySelectorAll(".translation-row")[1].title];
        """) == ["Open paper.tex:4-5 in the editor", "Open paper.tex:5 in the editor"]
        # The pane's head says what translates, in small dim type, with the whole command as its title.
        assert browser.execute_script("""
          const tool = document.querySelector("#translation-tool");
          const style = getComputedStyle(tool), root = getComputedStyle(document.documentElement);
          const fine = parseFloat(root.getPropertyValue("--text-fine")) * parseFloat(root.fontSize);
          return [tool.textContent, tool.title, Math.abs(parseFloat(style.fontSize) - fine) < 0.05,
                  style.color === getComputedStyle(document.querySelector("#translation-page")).color];
        """) == ["llm-tool \u00b7 mid", "llm-tool --model mid", True, True]

        def marked():
            return browser.execute_script("""
              const item = document.querySelector(".translation-para.at-cursor");
              if (!item) return null;
              const body = document.querySelector("#translation-body").getBoundingClientRect();
              const box = item.getBoundingClientRect();
              return [`${item.dataset.start}\u2013${item.dataset.end}`, box.top >= body.top && box.bottom <= body.bottom];
            """)

        def go_to(line):
            browser.execute_script(
                f'(window.wrappedJSObject || window).ace.edit("source-editor").gotoLine({line}, 0);')

        wait_until(lambda: browser.execute_script(
            'return Boolean((window.wrappedJSObject || window).ace)'))
        go_to(119)                                                     # far down the file
        wait_until(lambda: marked() == ["118\u2013119", True])
        go_to(5)                                                       # back up
        wait_until(lambda: marked() == ["4\u20135", True])
        go_to(6)                                                       # the blank line between
        wait_until(lambda: marked() is None)

        # With Sync checked, the line at the top of the editor comes to the top of the translation.
        top_line = """
          const editor = (window.wrappedJSObject || window).ace.edit("source-editor");
          const body = document.querySelector("#translation-body").getBoundingClientRect();
          const row = [...document.querySelectorAll(".translation-row")]
            .find((item) => item.getBoundingClientRect().bottom > body.top + 9);
          return [editor.getFirstVisibleRow() + 1, Number(row.dataset.line)];
        """
        scroll = ('(window.wrappedJSObject || window).ace.edit("source-editor")'
                  '.scrollToLine(arguments[0], false, false, () => {});')
        browser.execute_script(scroll, script_args=[70])
        wait_until(lambda: browser.execute_script(top_line)[0] == 71)
        assert browser.execute_script(top_line)[1] < 60                # Sync is off: the translation stays
        browser.execute_script('document.querySelector("#translation-sync").click();')
        wait_until(lambda: browser.execute_script(top_line) == [71, 71])
        browser.execute_script(scroll, script_args=[74])
        wait_until(lambda: browser.execute_script(top_line) == [75, 76])   # 75 is the blank line between

        def size():
            return browser.execute_script(
                'return parseFloat(getComputedStyle(document.querySelector(".translation-para")).fontSize);')

        before = size()
        browser.execute_script("""
          const larger = document.querySelector("#translation-font-larger-btn");
          larger.click(); larger.click();
        """)
        assert size() == before + 2
        browser.execute_script('document.querySelector("#translation-font-smaller-btn").click();')
        assert size() == before + 1
        browser.refresh()
        wait_until(lambda: browser.execute_script(
            'return document.querySelectorAll(".translation-para").length === 40;'))
        assert size() == before + 1
        assert browser.execute_script('return document.querySelector("#translation-sync").checked;') is True

        # The server started again and the command's program is not there: the head says so,
        # on its one line, and the translations made before still show.
        head = 'return document.querySelector(".translation-head").offsetHeight;'
        tall = browser.execute_script(head)
        shared.server.translator = None
        browser.execute_script('document.querySelector("#translation-file").dispatchEvent(new Event("change"));')
        status = 'return document.querySelector("#translation-status").textContent;'
        wait_until(lambda: browser.execute_script(status)
                   == "The translation command failed: llm-tool was not found on the server's PATH, "
                      "which is the shorter PATH it was registered with. Showing saved translations.")
        assert browser.execute_script(head) == tall
        assert browser.execute_script(
            'return document.querySelector(".translation-text").textContent;'
        ) == "T Paragraph number 0 has words"
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


@needs_browser
def test_a_paragraph_with_nothing_to_read_shows_empty_lines_and_is_not_marked_as_waiting(
        tmp_path: Path, monkeypatch) -> None:
    """A paragraph the translator answers with empty lines, of one line or of several, is
    translated: it shows its line numbers with nothing beside them, and only a paragraph
    without a translation is marked as waiting for one."""
    import pymupdf

    def translated(command, prompt, cwd, system):
        blocks = json.loads(prompt.split("Paragraphs (JSON):\n", 1)[1])
        return json.dumps({"t": {pid: ["" if line.startswith("\\") else "T " + line for line in lines]
                                 for pid, lines in blocks.items()}})

    monkeypatch.setattr("tex_mcp_web.translate.run_command", translated)
    (tmp_path / "paper.tex").write_text(
        "\\documentclass{article}\n\\begin{document}\n\nThe first paragraph has words.\n\n"
        "\\input{parts/first}\n\\input{parts/second}\n\n\\bibliography{refs/main,refs/more}\n\n\\end{document}\n",
        encoding="utf-8")
    with pymupdf.open() as pdf:
        pdf.new_page().insert_text((72, 72), "Hello world.")
        pdf.save(tmp_path / "paper.pdf")
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(
        f"main: paper.tex\nport: {port}\ntranslation:\n  language: Korean\n  command: llm-tool --model mid\n",
        encoding="utf-8")

    shared = SharedProjectServer(load_config(config_path))
    browser = None
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{port}"
        wait_until(lambda: get_json(f"{base}/paper") is not None)
        browser = chrome.launch()
        browser.set_window_rect(x=0, y=0, width=1500, height=1000)
        browser.navigate(base)
        wait_until(lambda: browser.execute_script(
            'return document.querySelector("#translation-btn").textContent;') == "Translation: Korean")
        browser.execute_script("""
          document.querySelector("#translation-btn").click();
          document.querySelector(".view-tab[data-view=split]").click();
        """)
        shown = """
          return [...document.querySelectorAll(".translation-para")].map((item) => [item.className,
            [...item.querySelectorAll(".translation-row")].map((row) => row.textContent)]);
        """
        wait_until(lambda: browser.execute_script(shown) == [
            ["translation-para by-line", ["4T The first paragraph has words."]],
            ["translation-para by-line", ["6", "7"]],
            ["translation-para by-line", ["9"]]])
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


@needs_browser
def test_the_translation_says_what_it_waits_for_until_there_is_a_pdf(tmp_path: Path, monkeypatch) -> None:
    """With no PDF yet the translation has no page to follow. It says that it waits for the
    PDF, and after a failed build says so and opens Problems. A file chosen in it is
    translated all the same, and once a build makes a PDF it follows the PDF's page."""
    import asyncio
    import threading

    from tex_mcp_web import server as server_module
    from tex_mcp_web.compiler import CompileMessage, CompileResult, compile_tex

    def translated(command, prompt, cwd, system):
        blocks = json.loads(prompt.split("Paragraphs (JSON):\n", 1)[1])
        return json.dumps({"t": {pid: ["T " + line for line in lines] for pid, lines in blocks.items()}})

    monkeypatch.setattr("tex_mcp_web.translate.run_command", translated)
    gate = threading.Event()
    builds = []

    async def first_build_fails(main_file, compiler, work_dir):
        """The first build ends when the test opens the gate, and fails. The rest are real."""
        builds.append(main_file)
        if len(builds) > 1:
            return await compile_tex(main_file=main_file, compiler=compiler, work_dir=work_dir)
        while not gate.is_set():
            await asyncio.sleep(0.05)
        return CompileResult(success=False, errors=[
            CompileMessage(file="paper.tex", line=4, message="Undefined control sequence.", type="error")])

    monkeypatch.setattr(server_module, "compile_tex", first_build_fails)
    (tmp_path / "paper.tex").write_text(
        "\\documentclass{article}\n\\begin{document}\n\nThe first paragraph.\n\nThe second paragraph.\n\n"
        "\\end{document}\n", encoding="utf-8")
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(
        f"main: paper.tex\nport: {port}\ntranslation:\n  language: Korean\n  command: llm-tool --model mid\n",
        encoding="utf-8")
    shared = SharedProjectServer(load_config(config_path))
    browser = None
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{port}"
        wait_until(lambda: builds)
        browser = chrome.launch()
        browser.set_window_rect(x=0, y=0, width=1500, height=1000)
        browser.navigate(base)
        script = browser.execute_script
        wait_until(lambda: script('return document.querySelector("#translation-btn").textContent;')
                   == "Translation: Korean")
        script('document.querySelector("#translation-btn").click();')
        pane = lambda: script('return document.querySelector("#translation-body").textContent;')
        page = lambda: script('return document.querySelector("#translation-page").textContent;')
        wait_until(lambda: pane() == "The translation will appear when the PDF is ready.")

        # The build fails: the pane says so, and its button opens Problems.
        gate.set()
        wait_until(lambda: pane() == "The build failed. The translation will appear after a successful build. "
                                     "Show Problems")
        script('document.querySelector("#translation-body button").click();')
        wait_until(lambda: script(
            'return document.querySelector(".tab-btn[data-tab=compile]").classList.contains("active");'))

        # A file chosen in the pane needs no PDF.
        choose = '''const select = document.querySelector("#translation-file");
          select.value = arguments[0]; select.dispatchEvent(new Event("change"));'''
        wait_until(lambda: script('return [...document.querySelectorAll("#translation-file option")]'
                                  '.some((option) => option.value === "paper.tex");'))
        script(choose, script_args=["paper.tex"])
        wait_until(lambda: script('return [...document.querySelectorAll(".translation-text")]'
                                  '.map((item) => item.textContent);')
                   == ["T The first paragraph.", "T The second paragraph."])
        assert page() == ""
        script(choose, script_args=[""])
        wait_until(lambda: pane().startswith("The build failed."))

        # A build that makes a PDF gives the pane its page and the file the page comes from.
        script('document.querySelector("#compile-btn").click();')
        wait_until(lambda: page() == "p. 1" and script(
            'return document.querySelectorAll(".translation-para.on-page").length;') == 2, timeout=60)
    finally:
        gate.set()
        if browser is not None:
            browser.quit()
        shared.stop()


@needs_browser
def test_the_translation_pane_chooses_a_model_by_name_and_retranslates_after_saying_how_many(
        tmp_path: Path, monkeypatch) -> None:
    """The pane lists the models of the user's own file by name, the one in use chosen. Choosing
    another writes its name there, and new paragraphs go to it while those translated before
    stay. A translation kept in one piece shows as one block until Retranslate, which says how
    many paragraphs it sends before it sends them. A model that names no entry says so in the
    pane, and the list still chooses one."""
    import pymupdf

    from tex_mcp_web import translate
    from tex_mcp_web.config import user_config_file
    from tex_mcp_web.translate import split_paragraphs

    sent = []

    def translated(command, prompt, cwd, system):
        blocks = json.loads(prompt.split("Paragraphs (JSON):\n", 1)[1])
        sent.append((command[-1], len(blocks)))
        return json.dumps({"t": {pid: [command[-1] + " " + line for line in lines] for pid, lines in blocks.items()}})

    monkeypatch.setattr(translate, "run_command", translated)
    monkeypatch.setattr(translate, "find_program", lambda command: command[0])
    user = user_config_file()
    user.parent.mkdir(parents=True)
    models = ("translation:\n  model: mid   # in use\n  models:\n    - name: mid\n      command: llm-tool --model mid\n"
              "    - name: small\n      command: llm-tool --model small\n")
    user.write_text(models, encoding="utf-8")
    source = ("\\documentclass{article}\n\\begin{document}\n\nThe first paragraph has words\nover two lines.\n\n"
              "The second paragraph has words\nover two lines too.\n\n\\end{document}\n")
    (tmp_path / "paper.tex").write_text(source, encoding="utf-8")
    kept = split_paragraphs(source, "paper.tex")[0]
    (tmp_path / ".tex-mcp-web").mkdir()
    (tmp_path / ".tex-mcp-web" / "translations-korean.json").write_text(json.dumps(
        {kept.key: {"text": "Kept in one piece.", "at": "2026-01-01T00:00:00+00:00"}}), encoding="utf-8")
    with pymupdf.open() as pdf:
        pdf.new_page().insert_text((72, 72), "Hello world.")
        pdf.save(tmp_path / "paper.pdf")
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(f"main: paper.tex\nport: {port}\ntranslation:\n  language: Korean\n", encoding="utf-8")
    shared = SharedProjectServer(load_config(config_path))
    browser = None
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{port}"
        wait_until(lambda: get_json(f"{base}/paper") is not None)
        browser = chrome.launch()
        browser.set_window_rect(x=0, y=0, width=1500, height=1000)
        browser.navigate(base)
        script = browser.execute_script
        wait_until(lambda: script('return document.querySelector("#translation-btn").textContent;')
                   == "Translation: Korean")
        script('document.querySelector("#translation-btn").click();'
               'document.querySelector(".view-tab[data-view=split]").click();')
        shown = """return [...document.querySelectorAll(".translation-para")].map((item) =>
          [...item.querySelectorAll(".translation-text")].map((text) => text.textContent));"""
        wait_until(lambda: script(shown) == [["Kept in one piece."], ["mid The second paragraph has words",
                                                                      "mid over two lines too."]])
        picker = """const select = document.querySelector("#translation-model");
          return [select.hidden, [...select.options].map((option) => option.textContent), select.value,
                  document.querySelector("#translation-tool").hidden];"""
        wait_until(lambda: script(picker) == [False, ["mid", "small"], "mid", True])

        choose = """const select = document.querySelector("#translation-model");
          select.value = arguments[0]; select.dispatchEvent(new Event("change"));"""
        script(choose, script_args=["small"])
        wait_until(lambda: user.read_text(encoding="utf-8") == models.replace("model: mid ", "model: small "))
        (tmp_path / "paper.tex").write_text(
            source.replace("\\end{document}", "A third paragraph comes last.\n\n\\end{document}"), encoding="utf-8")
        wait_until(lambda: script(shown)[2:] == [["small A third paragraph comes last."]])
        assert script(shown)[:2] == [["Kept in one piece."], ["mid The second paragraph has words",
                                                              "mid over two lines too."]]
        assert sent == [("mid", 1), ("small", 1)]

        # Retranslate says how many it sends, and sends nothing until the reader agrees.
        again = 'document.querySelector("#translation-again-btn")'
        assert script(f"return {again}.textContent;") == "Retranslate"
        script("window.asked = []; window.confirm = (words) => { window.asked.push(words); return false; };"
               f"{again}.click();")
        assert script("return window.asked;") == [
            "Send all 3 paragraphs of paper.tex to llm-tool \u00b7 small to translate them again, line by line?"]
        script(f"window.confirm = (words) => window.asked.push(words) > 0; {again}.click();")
        wait_until(lambda: script(shown) == [["small The first paragraph has words", "small over two lines."],
                                             ["small The second paragraph has words", "small over two lines too."],
                                             ["small A third paragraph comes last."]])
        assert sent[2:] == [("small", 3)]

        # A model that names no entry says so, and the list chooses one that is there.
        user.write_text(models.replace("model: mid ", "model: large "), encoding="utf-8")
        script('document.querySelector("#translation-file").dispatchEvent(new Event("change"));')
        wait_until(lambda: script('return document.querySelector("#translation-body").textContent;').endswith(
            "translation.model is large, which is not the name of an entry in translation.models"))
        wait_until(lambda: script(picker)[:3] == [False, ["mid", "small"], ""])
        script(choose, script_args=["mid"])
        wait_until(lambda: len(script(shown)) == 3)
        assert "model: mid " in user.read_text(encoding="utf-8")
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


@needs_browser
def test_the_editor_completes_labels_citations_environments_files_and_commands(tmp_path: Path) -> None:
    """Typing in the editor opens what fits there: labels after \\ref, bib entries after
    \\cite (a title's words find them), environments after \\begin and \\end, files after
    \\input and \\includegraphics, commands after a backslash, the paper's own among them.
    Enter takes the choice, but after a command typed whole it starts the next line."""
    import pymupdf

    (tmp_path / "paper.tex").write_text(
        "\\documentclass{article}\n\\newcommand{\\cpp}[1]{#1 CPP}\n\\begin{document}\n"
        "\\input{sec/a}\n\n\\end{document}\n", encoding="utf-8")
    (tmp_path / "sec").mkdir()
    (tmp_path / "sec" / "a.tex").write_text("\\section{A}\\label{sec:a}\nWords.\\label{fig:flow}\n", encoding="utf-8")
    (tmp_path / "refs.bib").write_text(
        "@article{kim23, title = {Paper Trails for Reading}, author = {Kim, A. and Lee, B.}, year = 2023}\n"
        "@article{zed19, title = {Another Study}, author = {Zed, C.}, year = 2019}\n", encoding="utf-8")
    (tmp_path / "fig").mkdir()
    (tmp_path / "fig" / "flow.pdf").write_bytes(b"%PDF-1.4")
    with pymupdf.open() as pdf:
        pdf.new_page().insert_text((72, 72), "Hello world.")
        pdf.save(tmp_path / "paper.pdf")
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(f"main: paper.tex\nport: {port}\n", encoding="utf-8")
    shared = SharedProjectServer(load_config(config_path))
    browser = None
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{port}"
        wait_until(lambda: get_json(f"{base}/paper") is not None)
        browser = chrome.launch()
        browser.set_window_rect(x=0, y=0, width=1400, height=900)
        browser.navigate(base)
        browser.execute_script('document.querySelector(".view-tab[data-view=source]").click();')
        editor = '(window.wrappedJSObject || window).ace.edit("source-editor")'
        wait_until(lambda: browser.execute_script(
            f'return Boolean((window.wrappedJSObject || window).ace) && {editor}.getValue().includes("input{{sec/a}}")'))

        def type_at_end_of(row, text):
            browser.execute_script(f"""
              const editor = {editor};
              editor.focus();
              editor.navigateTo({row}, editor.session.getLine({row}).length);
              for (const ch of arguments[0]) editor.execCommand("insertstring", ch);
            """, script_args=[text])

        def type_here(text):
            browser.execute_script(f"""
              const editor = {editor};
              for (const ch of arguments[0]) editor.execCommand("insertstring", ch);
            """, script_args=[text])

        def shown():
            return browser.execute_script(f"""
              const completer = {editor}.completer;
              if (!completer || !completer.popup || !completer.popup.isOpen) return null;
              return completer.completions.filtered.map((item) => item.caption);
            """)

        def line(row):
            return browser.execute_script(f"return {editor}.session.getLine({row});")

        def enter():
            browser.actions("key", "keyboard").key_down("\ue007").key_up("\ue007").perform()

        def new_line_after(row):
            browser.execute_script(f"""
              const editor = {editor};
              editor.navigateTo({row}, editor.session.getLine({row}).length);
              editor.insert("\\n");
            """)
            return row + 1

        row = new_line_after(3)                                         # under \\input{sec/a}
        type_at_end_of(row, "Here \\label{sec:typed} see \\ref{")
        # A list opened before the paper's lists have come takes them in when they come.
        listed = wait_until(lambda: (now := shown()) and {"sec:a", "fig:flow", "sec:typed"} <= set(now) and now,
                            seen=shown)
        type_here("flo")
        assert wait_until(lambda: (now := shown()) and now[0] == "fig:flow" and now)
        enter()
        assert wait_until(lambda: line(row).endswith("\\ref{fig:flow}") and line(row))

        row = new_line_after(row)
        type_at_end_of(row, "\\cite{Reading")
        assert wait_until(lambda: (now := shown()) and now[0].startswith("kim23") and now)
        enter()
        assert wait_until(lambda: line(row) == "\\cite{kim23}" and line(row))

        row = new_line_after(row)
        type_at_end_of(row, "\\begin{itemi")
        assert wait_until(lambda: (now := shown()) and now[0] == "itemize" and now)
        enter()
        wait_until(lambda: line(row + 2) == "\\end{itemize}")
        assert line(row) == "\\begin{itemize}"
        assert browser.execute_script(f"return {editor}.getCursorPosition().row;") == row + 1

        type_at_end_of(row + 1, "\\item")
        wait_until(lambda: shown() is None)                             # the list the backslash opened has closed
        enter()                                                         # a command typed whole
        wait_until(lambda: browser.execute_script(f"return {editor}.getCursorPosition().row;") == row + 2)
        assert line(row + 1).strip() == "\\item"
        type_at_end_of(row + 2, "\\end{")
        assert wait_until(lambda: (now := shown()) and now[0] == "itemize" and now)
        browser.execute_script(f"{editor}.completer.detach();")

        row = new_line_after(row + 4)
        type_at_end_of(row, "\\textb")
        assert wait_until(lambda: (now := shown()) and now[0] == "\\textbf" and now)
        enter()
        assert wait_until(lambda: line(row) == "\\textbf{}" and line(row))
        assert browser.execute_script(f"return {editor}.getCursorPosition().column;") == len("\\textbf{")

        row = new_line_after(row)
        type_at_end_of(row, "\\cp")
        assert wait_until(lambda: (now := shown()) and now[0] == "\\cpp" and now)
        enter()
        assert wait_until(lambda: line(row) == "\\cpp{}" and line(row))

        row = new_line_after(row)
        type_at_end_of(row, "\\includegraphics{")
        assert wait_until(lambda: (now := shown()) and now == ["fig/flow.pdf"] and now)
        enter()
        assert wait_until(lambda: line(row) == "\\includegraphics{fig/flow.pdf}" and line(row))

        row = new_line_after(row)
        type_at_end_of(row, "\\input{")
        assert wait_until(lambda: (now := shown()) and set(now) == {"paper", "sec/a"} and now)
        browser.execute_script(f"{editor}.completer.detach();")

        row = new_line_after(row)
        type_at_end_of(row, "Plain words, more")                       # prose opens nothing
        time.sleep(0.5)
        assert shown() is None
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()



# A socket that connects but is held, as one that has not connected yet: the page's opening of
# it waits, and what the server sends meanwhile is dropped, its type kept in window.dropped.
HOLD_SOCKET = """
const Real = window.WebSocket;
window.dropped = [];
window.WebSocket = class extends Real {
  set onopen(handler) {
    super.onopen = (event) => { window.releaseSocket = () => { window.releaseSocket = null; handler.call(this, event); }; };
  }
  get onopen() { return super.onopen; }
  set onmessage(handler) {
    super.onmessage = (event) => {
      if (window.releaseSocket !== null) window.dropped.push(JSON.parse(event.data).type);
      else handler.call(this, event);
    };
  }
  get onmessage() { return super.onmessage; }
};
"""


@needs_browser
@chrome.not_in_safari("a script cannot run before the page's own")
def test_a_reply_written_before_the_page_first_hears_its_server_is_shown(tmp_path: Path) -> None:
    """The page's socket opens after its first readings and the PDF viewer, so a reply the agent
    writes in between reaches no page. Opening the socket reads the comments again."""
    (tmp_path / "paper.tex").write_text(PAPER, encoding="utf-8")
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(f"main: paper.tex\nport: {port}\n", encoding="utf-8")
    shared = SharedProjectServer(load_config(config_path))
    browser = None
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{port}"
        wait_for_build(shared)
        asked = post_json(f"{base}/comments", {"anchor": {"kind": "paper"}, "text": "Is the bound tight?"})["id"]
        browser = chrome.launch()
        browser.driver.execute_cdp_cmd("Page.addScriptToEvaluateOnNewDocument", {"source": HOLD_SOCKET})
        browser.navigate(base)
        card = f'document.querySelector(\'[data-comment-id="{asked}"]\')'
        wait_until(lambda: browser.execute_script(f"return {card} !== null && typeof window.releaseSocket === 'function'"))
        shared.server.comments.reply(asked, "It is.", author="agent")
        wait_until(lambda: any(kind.startswith("comment") for kind in browser.execute_script("return window.dropped")))
        assert browser.execute_script(f'return {card}.querySelector(".cmt-unanswered")') is None
        browser.execute_script("window.releaseSocket()")
        wait_until(lambda: browser.execute_script(f'return {card}.querySelector(".cmt-unanswered") !== null'))
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


# The comment panel alone, on a document of the page's server emptied for it, so its calls go to
# that server: the panel's own markup, a Settings that sends nothing by key, a bell, and a count of
# the comments the page was told were posted. The answers to a reply and to a new comment wait
# until the test lets each go, by window.held.reply() and window.held.comment().
PANEL_ALONE = """
  document.documentElement.innerHTML = '<head></head><body><div class="layout"><div id="tab-comments"></div></div>'
    + '<dialog id="compose-dialog"></dialog></body>';
  const fetched = window.fetch;
  window.held = {};
  window.answered = {};
  window.fetch = (url, init) => {
    const kind = init?.method !== "POST" ? null : /\\/reply$/.test(url) ? "reply" : /\\/comments$/.test(url) ? "comment" : null;
    if (kind === null) return fetched(url, init);
    return new Promise((resolve) => {
      window.held[kind] = () => {
        const answer = fetched(url, init);
        answer.then(() => { window.answered[kind] = true; });
        resolve(answer);
      };
    });
  };
  window.posted = 0;
  return import("/static/shared/comment-panel.js").then(({ createCommentPanel }) => {
    window.panel = createCommentPanel({
      base: () => "",  // The routes are at the top, and this page is not.
      settings: { prefix: "panelAlone", sendOn: () => {}, sendKeyName: () => "Enter", keyLetters: () => true },
      bell: { call: async () => ({ delivered: true }) },
      compose: { posted: () => { window.posted += 1; } },
    });
    window.panel.attach();
    return window.panel.refreshComments();
  });
"""


@needs_browser
def test_an_answer_that_comes_after_the_panel_was_reset_changes_nothing_it_shows_now(tmp_path: Path) -> None:
    """A page that shows another document in the list's place resets the panel. A reply or a new
    comment posted on the one before whose answer comes back after that is saved there, and marks
    nothing on the one shown now: the line above the list does not say that comments reach the
    agent at the bell, and the page is not told a comment was posted."""
    (tmp_path / "paper.tex").write_text(PAPER, encoding="utf-8")
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(f"main: paper.tex\nport: {port}\n", encoding="utf-8")
    shared = SharedProjectServer(load_config(config_path))
    browser = None
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{port}"
        wait_until(lambda: get_json(f"{base}/paper") is not None)
        asked = post_json(f"{base}/comments", {"anchor": {"kind": "paper"}, "text": "Is the bound tight?"})["id"]
        browser = chrome.launch()
        browser.navigate(f"{base}/static/shared/look.css")
        script = browser.execute_script
        script(PANEL_ALONE)
        card = f'document.querySelector(\'#comments-list [data-comment-id="{asked}"]\')'
        wait_until(lambda: script(f"return {card} !== null"))
        note = 'const note = document.querySelector("#call-agent-why"); return note.hidden ? null : note.textContent'
        # The comment waits for the agent, and nothing was posted on the page yet.
        assert script(note) is None
        # A reply, and a new comment, each posted and its answer held.
        script(f'{card}.querySelector(".cmt-head").click(); {card}.querySelector(".cmt-reply").click();'
               f' const box = {card}.querySelector(".cmt-form-input"); box.value = "Tighter, please.";'
               ' box.dispatchEvent(new Event("input")); document.querySelector(".cmt-form-submit").click();')
        script('window.panel.openCompose({ kind: "paper" }, "Paper"); document.querySelector("#compose-text").value = "Cut §2.";'
               ' document.querySelector("#compose-form").requestSubmit();')
        wait_until(lambda: script("return typeof window.held.reply === 'function' && typeof window.held.comment === 'function'"))
        # The panel shows another document, read afresh; then both answers come back.
        script("window.panel.reset(); return window.panel.refreshComments();")
        script("window.held.reply(); window.held.comment();")
        wait_until(lambda: script("return window.answered.reply && window.answered.comment"))
        script("return new Promise((resolve) => setTimeout(resolve, 500)).then(() => window.panel.refreshComments());")
        assert script(note) is None
        assert script("return window.posted") == 0
        # Both were saved where they were written.
        comments = get_json(f"{base}/comments")["comments"]
        assert [entry["text"] for entry in next(c for c in comments if c["id"] == asked)["thread"]] == \
            ["Is the bound tight?", "Tighter, please."]
        assert any(c["thread"][0]["text"] == "Cut §2." for c in comments)
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="sharing needs Linux")
def test_a_shared_page_names_each_writer_and_lets_the_owner_choose_whom_it_is_shared_with(tmp_path: Path, monkeypatch) -> None:
    import os
    import types

    from tex_mcp_web.shared import accounts

    owner, mate = os.getuid(), 5001
    names = {owner: "boss", mate: "mate"}
    looking = {"uid": owner}
    monkeypatch.setattr(accounts, "peer_uid", lambda peer, proc_net=None, sockname=None: looking["uid"])
    monkeypatch.setattr(accounts, "name_of", lambda uid: names.get(uid, str(uid)))
    monkeypatch.setattr(accounts, "uid_of", lambda name: {v: k for k, v in names.items()}[name])
    monkeypatch.setattr(accounts, "people", lambda me, shared, proc=None: [
        {"name": "mate", "online": True, "tools": False, "shared": shared is not None and mate in shared}])
    (tmp_path / "paper.tex").write_text(PAPER, encoding="utf-8")
    port = available_port()
    config_path = tmp_path / ".tex-mcp-web.yaml"
    config_path.write_text(f"main: paper.tex\nport: {port}\nshare: []\n", encoding="utf-8")
    shared = SharedProjectServer(load_config(config_path))
    browser = None
    try:
        shared.ensure()
        base = f"http://127.0.0.1:{port}"
        wait_until(lambda: get_json(f"{base}/paper") is not None)
        post_json(f"{base}/comments", {"anchor": {"kind": "paper"}, "text": "From the owner."})
        browser = chrome.launch()
        browser.navigate(base)
        # The owner ticks mate in Settings, Share, which shares the page with them at once.
        wait_until(lambda: browser.execute_script(
            'return document.querySelector("#share-place input[value=mate]") !== null'))
        assert browser.execute_script('return document.querySelector(".share-note").textContent') == "logged in"
        browser.execute_script('document.querySelector("#share-place input[value=mate]").click()')
        wait_until(lambda: (yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}).get("share") == ["mate"])
        # A shared page has no Overleaf, for its owner as well.
        assert browser.execute_script(
            'return getComputedStyle(document.querySelector("#overleaf-connect")).display') == "none"
        # mate opens the page, comments, and sees their name and the owner's page, not its Overleaf part.
        looking["uid"] = mate
        browser.navigate(base)
        wait_until(lambda: browser.execute_script('return document.body.classList.contains("shared-teammate")'))
        post_json(f"{base}/comments", {"anchor": {"kind": "paper"}, "text": "From mate."})
        show_view(browser, "open")
        wait_until(lambda: browser.execute_script('return document.querySelectorAll("[data-comment-id]").length === 2'))
        assert browser.execute_script('return document.querySelector(".share-whose").textContent') \
            == "This is boss's page, shared with you (mate)."
        assert browser.execute_script(
            'return getComputedStyle(document.querySelector("#overleaf-connect")).display') == "none"
        said = browser.execute_script('''return [...document.querySelectorAll("[data-comment-id]")].map((card) =>
          card.textContent)''')
        assert any("mate" in text and "From mate." in text for text in said)
        assert any("boss" in text and "From the owner." in text for text in said), said
        # from:me finds what mate wrote, and from:boss what the owner wrote, in the page's own
        # modules, which know who is looking.
        found = browser.execute_script('''const [comments] = arguments;
          const page = document.querySelector("script[type=module]").src;
          return import(new URL("shared/comment-search.js", page)).then(({ parseSearch, meetsSearch }) =>
            ["from:me", "from:boss"].map((query) => comments.filter((comment) => meetsSearch(comment, parseSearch(query, 2026), {
              me: () => "", words: () => [], files: () => [], said: (each) => each.thread }))
              .map((comment) => comment.thread[0].text)));''', script_args=[get_json(f"{base}/comments")["comments"]])
        assert found == [["From mate."], ["From the owner."]]
    finally:
        if browser is not None:
            browser.quit()
        shared.stop()
