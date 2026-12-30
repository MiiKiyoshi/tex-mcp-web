"""aiohttp web server for tex-mcp-web.

Single paper, no workspace abstraction.  Three responsibilities:

1. Watch the project directory and recompile on .tex/.bib changes.
2. Serve the resulting PDF + a thin viewer with an annotation layer.
3. Expose a JSON API for comments, paper state, errors, and SyncTeX
   resolution (used by the browser viewer and the MCP server).

The browser also exposes watched UTF-8 source files through a small editor;
external agent edits and browser saves share the same watcher and compiler.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import functools
import gzip
import hashlib
import hmac
import json
import logging
import os
import re
import shlex
import stat
import sys
import tempfile
import time
from collections.abc import Awaitable, Callable, Iterable
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml
from aiohttp import WSCloseCode, web

from .comments import (
    WRITER,
    AreaAnchor,
    Comment,
    CommentStore,
    OverleafDraft,
    PageSelection,
    PdfTextIndex,
    PaperAnchor,
    ResolvedSource,
    SectionAnchor,
    SourceRangeAnchor,
    SourceSelector,
    SuggestedEdit,
    TextSelectionAnchor,
    ThreadEntry,
    anchor_from_dict,
    capture_source_selector,
    canonicalize_pdf_selection,
    locate_pdf_quote,
    area_digest,
    pdf_digest,
    locate_fragments,
    source_offset,
)
from .compiler import CompileResult, compile_tex, earlier_pdf, output_pdf, source_dependencies
from .config import (DEFAULT_CONFIG_NAME, Config, get_main_file, get_watch_dir, load_config, translation_command,
                     translation_models)
from .structure import (
    AmbiguousSection,
    DocumentStructure,
    _files_reachable_from,
    _relative,
    find_section,
    parse_structure,
    reading_places,
    section_end,
)
from .synctex import (
    SyncTeXData,
    find_synctex_file,
    has_synctex_record,
    parse_synctex,
    printed_words,
    selection_to_source_range,
    source_lines_to_boxes,
    source_to_page,
)
from . import overleaf
from . import overleaf_git
from . import page_token
from . import __version__
from . import overleaf_ot
from .shared import accounts, shared_file
from .shared.calls import Calls
from .shared.files_panel import FilesPanel
from .shared.own_pages import only_its_own_pages
from .shared.page_modules import module_links
from .shared.update import Update
from .tool import TOOL
from .overleaf_live import FILES, TRACKED, LivePresence
from .overleaf_sync import HandSync, NotConnected, ProjectSync, Uploads
from .completion import bib_entries, defined_commands, defined_environments, labels
from .translate import (Translator, TranslationStore, command_label, load_glossary, split_paragraphs,
                        paper_context, store_name)
from .watcher import Watcher, is_watched_source, matches_patterns

logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).parent / "static"
# The part of the PDF viewer that reads the PDF, which the viewer loads by import() for every paper.
PDF_ENGINE = "embedpdf/direct-engine-BA2WfEti.js"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _comment_to_dict(c: Comment) -> dict[str, Any]:
    d = c.to_dict()
    # It holds words of the reviewer's that the agent has not answered, so the page can
    # remind them to call the agent.
    if c.waiting():
        d["awaits_agent"] = True
    if c.overleaf_draft is not None:
        # The lines each range a draft describes is on now, or its file alone while it is
        # not found, and whether those lines were edited after the draft was written.
        d["overleaf_draft"]["ranges"] = [
            {"range": r.source.file, "stale": True} if r.stale
            else {"range": r.label, **({"edited": True} if r.selector.exact != r.drafted else {})}
            for r in c.overleaf_draft.ranges]
    return d


def _result_to_dict(r: CompileResult | None) -> dict[str, Any] | None:
    if r is None:
        return None
    return {
        "success": r.success,
        "errors": [dataclasses.asdict(e) for e in r.errors],
        "warnings": [dataclasses.asdict(w) for w in r.warnings],
        "output_file": str(r.output_file) if r.output_file else None,
        "timestamp": r.timestamp.isoformat() if r.timestamp else None,
        "duration_seconds": r.duration_seconds,
        "pages_changed": r.pages_changed,
        "layout": r.layout,
        "no_main": r.no_main,
    }


# The files sent compressed, by suffix, with their types: a third of their size, and half of the PDF
# viewer's. Pictures and fonts are compressed as they are.
COMPRESSED = {".js": "application/javascript", ".css": "text/css", ".wasm": "application/wasm"}


@functools.lru_cache(maxsize=256)
def _gzipped(path: Path, state: str) -> bytes:
    """The file at *path*, whose *state* names its time and size, compressed."""
    return gzip.compress(path.read_bytes(), 6)


def _mark(path: Path) -> tuple[int, int] | None:
    """The file's modification time and size, or None when there is no such file."""
    try:
        info = path.stat()
    except OSError:
        return None
    return info.st_mtime_ns, info.st_size


def _eof_line(path: Path, fallback: int) -> int:
    """Total line count of *path*, or *fallback* on failure."""
    try:
        return len(path.read_text(encoding="utf-8", errors="replace").splitlines())
    except OSError:
        return fallback


def _overleaf_place(entry: dict[str, Any]) -> dict[str, Any]:
    """Where a comment is on Overleaf, as the ledger keeps it while its words are not here."""
    return {key: entry.get(key) for key in ("pathname", "line", "anchored_text", "offset", "text_sha")}


def _place_name(place: dict[str, Any]) -> str:
    path = str(place.get("pathname") or "").lstrip("/") or "an unknown file"
    return f"{path}:{place['line']}" if isinstance(place.get("line"), int) else path


def _suggestion_groups(changes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Suggested edits as Overleaf's review panel shows them, in the order the text reads: a
    deletion just after one person's insertion is one change of words, the deleted words
    replaced by the inserted ones, and every other edit stands alone. Positions are in the
    document's text, which holds the inserted words and not the deleted ones."""
    ordered = sorted(changes, key=lambda change: (change["at"], change["kind"] == "insert"))
    groups: list[dict[str, Any]] = []
    for change in ordered:
        last = groups[-1] if groups else None
        if (change["kind"] == "delete" and last is not None and not last["deleted"] and change["user_id"]
                and last["user_id"] == change["user_id"] and last["end"] == change["at"]):
            last["ids"].append(change["id"])
            last["deleted"] = change["text"]
            last["ts"] = max(last["ts"], change["ts"])
            continue
        inserted = change["text"] if change["kind"] == "insert" else ""
        groups.append({"ids": [change["id"]], "at": change["at"], "end": change["at"] + len(inserted),
                       "inserted": inserted, "deleted": "" if inserted else change["text"],
                       "user_id": change["user_id"], "name": change["name"], "ts": change["ts"]})
    return groups


def _place_suggestions(theirs: str, here: str, groups: list[dict[str, Any]]) -> list[tuple[int, int] | None]:
    """Where each group of suggested edits in Overleaf's text *theirs* is in the file's text
    *here*: its span, carried through the smallest edit between the two texts as a comment is,
    or None when the text around it differs, as it does when the file lacks Overleaf's edit or
    changed the words."""
    if theirs == here:
        return [(group["at"], group["end"]) for group in groups]
    margin = 24
    ranges = []
    for index, group in enumerate(groups):
        start, end = max(0, group["at"] - margin), min(len(theirs), group["end"] + margin)
        ranges.append({"t": f"c{index}", "p": overleaf_ot.js_len(theirs[:group["at"]]),
                       "n": overleaf_ot.js_len(theirs[group["at"]:group["end"]])})
        ranges.append({"t": f"w{index}", "p": overleaf_ot.js_len(theirs[:start]),
                       "n": overleaf_ot.js_len(theirs[start:end])})
    moved = {r["t"]: r for r in overleaf_ot.move_comments(ranges, overleaf_ot.diff(theirs, here, ranges))}
    placed: list[tuple[int, int] | None] = []
    for index, group in enumerate(groups):
        start, end = max(0, group["at"] - margin), min(len(theirs), group["end"] + margin)
        window = moved[f"w{index}"]
        around = here[overleaf_ot.py_index(here, window["p"]):overleaf_ot.py_index(here, window["p"] + window["n"])]
        if around != theirs[start:end]:
            placed.append(None)
            continue
        span = moved[f"c{index}"]
        placed.append((overleaf_ot.py_index(here, span["p"]), overleaf_ot.py_index(here, span["p"] + span["n"])))
    return placed


def _line_column(text: str, offset: int) -> tuple[int, int]:
    before = text[:offset]
    return before.count("\n") + 1, len(before) - (before.rfind("\n") + 1)


def _parse_source_range(spec: str) -> tuple[str, int, int]:
    """Parse ``FILE:LSTART-LEND`` (or ``FILE:LINE``).  Raises ValueError."""
    try:
        file, lines = spec.rsplit(":", 1)
        ls_str, _, le_str = lines.partition("-")
        ls = int(ls_str)
        le = int(le_str) if le_str else ls
    except (ValueError, IndexError):
        raise ValueError("source must be FILE:LSTART-LEND")
    return file, ls, le


def _clamp_dpi(value: str | int) -> int:
    """Parse and clamp a DPI value to a sane render range.

    Rendering at unbounded DPI is a denial-of-service vector
    (``?dpi=10000`` allocates a multi-gigabyte pixmap).  Clamp to a
    range that covers screen viewing (~96–150) up to high-detail
    extraction (~600).
    """
    n = int(value) if not isinstance(value, int) else value
    return max(36, min(n, 600))


def derive_suggestion(
    watch_dir: Path, source: ResolvedSource | None, edits: list[tuple[str, str]]
) -> SuggestedEdit:
    """Build a suggestion from fragments the agent quoted out of the source a comment sits in.

    The agent sends only what changes. Each piece is checked against the file now, so
    what the reviewer is offered is measured against the source rather than against
    what the agent remembered of it.
    """
    # Any comment whose place in the source is known can carry one: a source range, or
    # PDF text and sections through the source they resolve to. A whole-paper note
    # names no file.
    if source is None:
        raise ValueError("a suggestion needs a comment whose place in the source is known")
    try:
        text = (watch_dir / source.file).read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        raise ValueError(f"source cannot be read: {source.file}") from error
    # Each piece has to be findable in the file the comment sits in. The comment's own
    # range says which thread this belongs to, not how far the rewrite may reach: a
    # reviewer underlines a phrase to point at something, and what it asks for is
    # regularly wider than what they underlined.
    locate_fragments(text, edits)
    if all(old == new for old, new in edits):
        raise ValueError("the edits leave the source as it is")
    return SuggestedEdit(file=source.file, changes=list(edits))


def _carry_across(position: int, spans: list[tuple[int, int, str]]) -> int:
    """Where *position* lands once every span before it has been replaced."""
    delta = 0
    for start, end, replacement in spans:
        if end <= position:
            delta += len(replacement) - (end - start)
    return position + delta


def read_anchored_source(watch_dir: Path, comment: Comment) -> str | None:
    """Return what the file holds at a comment's anchored source range.

    This is the text the agent quotes fragments out of, so it is read from the file
    rather than from the selector captured when the comment was written.
    """
    source = comment.resolved_source
    if source is None or not isinstance(comment.anchor, SourceRangeAnchor):
        return None
    try:
        text = (watch_dir / source.file).read_text(encoding="utf-8")
        start, end = _resolved_source_span(text, source)
    except (OSError, UnicodeError, ValueError):
        return None
    return text[start:end]


def _source_coordinate(text: str, offset: int) -> tuple[int, int]:
    """Return a 1-based line and UTF-16 column for a Python text offset."""
    if offset < 0 or offset > len(text):
        raise ValueError("Source position is out of bounds")
    before = text[:offset]
    return (
        before.count("\n") + 1,
        len(before.rsplit("\n", 1)[-1].encode("utf-16-le")) // 2,
    )


def _resolved_source_span(text: str, source: ResolvedSource) -> tuple[int, int]:
    """Return the exact Python offsets covered by a resolved source range."""
    if source.column_start is not None:
        if source.column_end is None:
            raise ValueError("Source range has incomplete columns")
        start = source_offset(text, source.line_start, source.column_start)
        end = source_offset(text, source.line_end, source.column_end)
    else:
        lines = text.split("\n")
        if source.line_end < source.line_start or source.line_end > len(lines):
            raise ValueError("Source range is out of bounds")
        start = source_offset(text, source.line_start, 0)
        end_column = len(lines[source.line_end - 1].encode("utf-16-le")) // 2
        end = source_offset(text, source.line_end, end_column)
    if end <= start:
        raise ValueError("Source range is empty or out of bounds")
    return start, end


def _parse_bbox(spec: str) -> tuple[float, float, float, float]:
    """Parse ``x1,y1,x2,y2`` in PDF points."""
    try:
        parts = [float(p) for p in spec.split(",")]
    except ValueError:
        raise ValueError("bbox must be x1,y1,x2,y2 (PDF points)")
    if len(parts) != 4:
        raise ValueError("bbox must have exactly 4 values")
    return parts[0], parts[1], parts[2], parts[3]


def resolve_section_to_source(
    structure: DocumentStructure, watch_dir: Path, title: str | None, label: str | None,
    near: tuple[str, int] | None = None,
) -> ResolvedSource | None:
    """Look up a section in *structure* and return a fully-resolved source range.

    Returns None when no matching section exists.  When the section runs to
    end-of-file (``line_end < 0`` from :func:`find_section`), reads the file
    to compute the true EOF line. *near* tells apart headings with one title.
    """
    match = find_section(structure, title=title, label=label, near=near)
    if match is None:
        return None
    file, line_start, line_end = match
    if line_end < 0:
        line_end = _eof_line(watch_dir / file, line_start)
    return ResolvedSource(file=file, line_start=line_start, line_end=line_end)


def resolve_text_selection_to_source(
    pdf_path: Path,
    selection: PageSelection,
    watch_dir: Path,
) -> ResolvedSource | None:
    """Return a source range only when every selected PDF line reverse-syncs."""
    match = selection_to_source_range(
        pdf_path,
        selection.page,
        selection.rects,
        watch_dir,
    )
    if match is None:
        return None
    file, line_start, line_end = match
    return ResolvedSource(file=file, line_start=line_start, line_end=line_end)


def structure_to_dict(
    structure: DocumentStructure, watch_dir: Path
) -> dict[str, list[dict[str, Any]]]:
    """JSON-serializable view of :class:`DocumentStructure`.

    Sections only — labels / citations / inputs are deliberately omitted;
    The coding agent can search those directly.
    """
    sections: list[dict[str, Any]] = []
    for s in structure.sections:
        line_end = section_end(structure, s)
        if line_end < 0:
            line_end = _eof_line(watch_dir / s.file, s.line)
        sections.append(
            {
                "level": s.level,
                "number": s.number,
                "title": s.title,
                "file": s.file,
                "line": s.line,
                "line_end": line_end,
                "label": s.label,
            }
        )
    return {"sections": sections}


def load_synctex_for_main(main_file: Path) -> SyncTeXData | None:
    """Find and parse the .synctex.gz next to *main_file*'s rendered PDF.

    Returns None if no PDF/SyncTeX exists yet (first compile hasn't run,
    or the compiler doesn't produce SyncTeX, e.g. pandoc).  Useful for
    out-of-process callers (the MCP server) that need to do PDF-region
    resolution without owning the daemon's state.
    """
    pdf_path = main_file.with_suffix(".pdf")
    if not pdf_path.exists():
        return None
    synctex_path = find_synctex_file(pdf_path)
    if synctex_path is None:
        return None
    return parse_synctex(synctex_path)


# ---------------------------------------------------------------------------
# Server
# ---------------------------------------------------------------------------



def _config_value(value: Any) -> str:
    """*value* as a config line writes it: ``true`` for True, and a string as it is, or quoted
    when YAML would read it as something else, as a name with # or ': ' in it."""
    if value is True:
        return "true"
    try:
        if yaml.safe_load(f"key: {value}") == {"key": value}:
            return str(value)
    except yaml.YAMLError:
        pass
    return json.dumps(value, ensure_ascii=False)


def _set_config_keys(path: Path, changes: dict[str, Any]) -> None:
    """Set or remove top-level ``key: value`` lines of a config, leaving every other line,
    comment and order as it was. A value None removes the key; True is written ``true``. A
    value the config would not read back as it was given is refused, and nothing is written.
    The file is read and written as bytes, so its line endings stay as they were, and a line
    added ends as the file's first line does."""
    lines = path.read_bytes().decode("utf-8").splitlines(keepends=True)
    ending = (lines[0][len(lines[0].rstrip("\r\n")):] if lines else "") or "\n"
    for key, value in changes.items():
        pattern = re.compile(rf"^{re.escape(key)}\s*:")
        found = [i for i, line in enumerate(lines) if pattern.match(line)]
        text = None if value is None else f"{key}: {_config_value(value)}{ending}"
        for i in reversed(found[1:]):
            del lines[i]
        if found:
            if text is None:
                del lines[found[0]]
            else:
                lines[found[0]] = text
        elif text is not None:
            if lines and not lines[-1].endswith("\n"):
                lines[-1] += ending
            lines.append(text)
    new = "".join(lines)
    read = yaml.safe_load(new) or {}     # still a config before it replaces the old one
    for key, value in changes.items():
        if read.get(key) != value:
            raise ValueError(f"{key} would read back as {read.get(key)!r}, not {value!r}")
    temp = path.with_name(path.name + ".tmp")
    temp.write_bytes(new.encode("utf-8"))
    # The agent's processes read the config on every tool call.
    shared_file.replace(temp, path)


def _set_section_key(path: Path, section: str, key: str, value: Any) -> None:
    """Set ``key: value`` in the block of a config's top-level *section*, as _set_config_keys
    sets a top-level key: the value on the key's line is replaced, the comment after it kept,
    or the line is added first in the block, and every other line stays as it was. A section
    written on one line, as ``section: {...}``, is refused, and so is a change that would
    read back as more than that value changed. Nothing is written then. The file is read and
    written as bytes, so its line endings stay as they were."""
    original = path.read_bytes().decode("utf-8")
    lines = original.splitlines(keepends=True)
    head = re.compile(rf"^{re.escape(section)}\s*:(.*)$")
    found = [i for i, line in enumerate(lines) if head.match(line.rstrip("\r\n"))]
    if len(found) != 1:
        raise ValueError(f"{path} has no single {section}: to set {section}.{key} in")
    if head.match(lines[found[0]].rstrip("\r\n")).group(1).split("#")[0].strip():
        raise ValueError(f"{path} writes {section} on one line, so {section}.{key} cannot be set in it. "
                         f"Write {section} as a block of lines.")
    start = end = found[0] + 1
    while end < len(lines) and (not lines[end].strip() or lines[end][0] in " \t#"):
        end += 1
    children = [line for line in lines[start:end] if line.strip() and not line.lstrip().startswith("#")]
    indent = re.match(r"[ \t]*", children[0]).group(0) if children else "  "
    line_of_key = re.compile(rf"^({re.escape(indent)}{re.escape(key)}\s*:\s*)(.*?)(\s+#.*)?$")
    at = [i for i in range(start, end) if line_of_key.match(lines[i].rstrip("\r\n"))]
    text = _config_value(value)
    if at:
        line = lines[at[0]].rstrip("\r\n")
        parts = line_of_key.match(line)
        lines[at[0]] = parts.group(1) + text + (parts.group(3) or "") + lines[at[0]][len(line):]
    else:
        ending = lines[found[0]][len(lines[found[0]].rstrip("\r\n")):] or "\n"
        lines.insert(start, f"{indent}{key}: {text}{ending}")
    new = "".join(lines)
    before = yaml.safe_load(original)
    if yaml.safe_load(new) != {**before, section: {**(before.get(section) or {}), key: value}}:
        raise ValueError(f"{path} would not read back with {section}.{key} {value} and the rest as it was")
    temp = path.with_name(path.name + ".tmp")
    temp.write_bytes(new.encode("utf-8"))
    shared_file.replace(temp, path)


# Why the file panel turns rename and move off while the files sync with Overleaf.
FILES_RENAME_OFF = ("Rename and move are off while this folder syncs with Overleaf by hand or live, since Overleaf "
                    "would take a renamed file for a deleted one and a new one.")


class TexMcpWebServer:
    """Single-paper watch + serve + comment store."""

    def __init__(self, config: Config):
        self.config = config
        self.watch_dir = get_watch_dir(config)
        self.main_file = get_main_file(config)
        # The token exists before the first request, so the tools on this machine send it then.
        if config.page_token:
            page_token.ensure_token()
        # The accounts the page is shared with, by uid, None while it is not shared (accounts.py).
        self.shared = config.shared_uids()
        # The account each open page is looked at from, on a shared page.
        self.ws_accounts: dict[web.WebSocketResponse, str | None] = {}

        self.last_result: CompileResult | None = None
        self.synctex_data: SyncTeXData | None = None
        # The translation panel's translator; built on the first request for it and
        # again when the configured language or instructions change.
        self.translator: Translator | None = None
        self.structure: DocumentStructure | None = None
        self.compiling = False
        self.pdf_digest: str | None = None
        # The bytes of the PDF an earlier build left, which the page shows from the start
        # until a build of this session succeeds. The compiler rewrites that file in place
        # while it runs, so the page is served these instead.
        self._earlier_pdf: bytes | None = None
        # The digest of the PDF built last, which pages may ask for before pdf_digest names it.
        self._built_digest: str | None = None
        self._compile_task: asyncio.Task[CompileResult] | None = None
        # The build that follows the running one, asked for after a file it reads changed.
        self._next_compile: asyncio.Task[CompileResult] | None = None
        # The time and size of each file the running build reads, as they were when it began.
        self._compile_marks: dict[Path, tuple[int, int] | None] = {}
        # Per-page text hashes from the previous compile, for change
        # detection.  Empty after process startup; populated on each
        # successful build.
        self._prev_page_hashes: list[str] = []

        self.comments = CommentStore(self.watch_dir / ".tex-mcp-web" / "comments.json")
        # The reviewer's Call agent presses, kept beside the comments so that a press
        # outlives a server restart.
        self.review = Calls(self.watch_dir / ".tex-mcp-web", DEFAULT_CONFIG_NAME, lambda: self.config.agents,
                            lambda press: self._review_line(press), lambda message: self.broadcast(message),
                            self._pressed)
        # On a shared page, the teammate who made each of the last presses, by press number.
        self.pressers: dict[int, str] = {}
        # The ⋯ menu's Update of this install.
        self.update = Update(TOOL, __version__, lambda: self.config.update_check)
        self.websockets: set[web.WebSocketResponse] = set()
        self.overleaf_live: LivePresence | None = None
        # Threads put back on their words on Overleaf, by thread, and the puts under way.
        self._overleaf_rehighlighted: dict[str, str] = {}
        self._overleaf_rehighlight_tasks: set[asyncio.Task] = set()
        self._overleaf_live_stop: asyncio.TimerHandle | None = None
        self._overleaf_live_push: asyncio.TimerHandle | None = None
        # The wait for the last file of a paper that comes from Overleaf into an empty folder.
        self._paper_arrival: asyncio.TimerHandle | None = None
        # Where the editor's cursor is, (path, row, column), as the page whose cursor moved
        # last told it, and that page: the reviewer's cursor on Overleaf.
        self._cursor: tuple[str, int, int] | None = None
        self._cursor_page: web.WebSocketResponse | None = None
        # The countdown that takes that cursor off Overleaf once its place is nobody's.
        self._cursor_gone: asyncio.TimerHandle | None = None
        # One look at a time at whether the session should be open: two at once would each
        # find none open and open one.
        self._overleaf_live_turn = asyncio.Lock()
        self._overleaf_import = asyncio.Lock()
        # One git command at a time on the paper's folder: a fetch under a merge would
        # report a state that is about to change.
        self._overleaf_git = asyncio.Lock()
        # Open threads on Overleaf not yet brought in, as the last reading counted them.
        self._overleaf_waiting = 0
        # Whether every file kept the same both ways was in step when last looked at.
        self._overleaf_was_in_step = False
        self.overleaf_sync: ProjectSync | None = None
        # The files brought together with Overleaf by Get and Send, in a folder that is no
        # git clone of the project and does not follow it live.
        self.overleaf_hand: HandSync | None = None
        # Where a git clone stood against Overleaf's branch when last read.
        self._overleaf_git_now: dict[str, Any] | None = None
        # Texts the page may save over, by file and revision, for a save made over an
        # edit from Overleaf to be brought together with it.
        self._source_texts: dict[str, dict[str, str]] = {}
        self._overleaf_reads = 0
        self._overleaf_reader: asyncio.Future | None = None
        self._overleaf_deleted: set[str] = set()
        # The suggested edits on Overleaf by document, with the text they are in, as last read,
        # and the reading that waits for edits made as suggestions to settle.
        self._overleaf_tracked: dict[str, dict[str, Any]] = {}
        self._overleaf_tracked_read: asyncio.TimerHandle | None = None
        # The reading of the files brought together by hand that waits for changes to the
        # project's files on Overleaf to settle.
        self._overleaf_files_read: asyncio.TimerHandle | None = None
        self.watcher: Watcher | None = None
        self._runner: web.AppRunner | None = None
        self._store_watch: asyncio.Task[None] | None = None
        self._initial_compile: asyncio.Task[CompileResult] | None = None
        self._earlier_synctex: asyncio.Task[None] | None = None

        self.app = self._build_app()

    # ----- routes -----

    @web.middleware
    async def _only_with_its_token(self, request: web.Request,
                                   handler: Callable[[web.Request], Awaitable[web.StreamResponse]]):
        """With page_token on, the page answers a request that carries the reviewer's token:
        the cookie a browser keeps once it opened the page's link, or the header a tool on this
        machine sends. The link sets the cookie and goes on to the same page without the token,
        so the address bar, and a bookmark made from it, hold the plain address."""
        if not self.config.page_token or self.shared is not None:
            # A page shared with other accounts knows each by its connection, and a teammate
            # holds no token of the owner's.
            return await handler(request)
        token = page_token.ensure_token().encode()
        given = request.headers.get(page_token.HEADER) or request.cookies.get(page_token.COOKIE) or ""
        if hmac.compare_digest(given.encode(), token):
            return await handler(request)
        if request.method == "GET" and hmac.compare_digest(request.query.get("token", "").encode(), token):
            rest = request.rel_url.with_query({key: value for key, value in request.rel_url.query.items()
                                               if key != "token"})
            opened = web.HTTPSeeOther(str(rest))
            opened.set_cookie(page_token.COOKIE, token.decode(), httponly=True, samesite="Strict", path="/",
                              max_age=400 * 24 * 3600)
            raise opened
        raise web.HTTPForbidden(text="This review page opens from its link, which `tex-mcp-web link` prints "
                                     "in the paper's folder.")

    # What acts as the owner, with the owner's Overleaf sign-in or on the owner's install, or
    # changes what the owner's machine runs, by method and path. A teammate on a shared page is
    # refused it; everything else, Call agent and the source included, is theirs as well.
    OWNER_ONLY = (
        (("POST", "PUT", "DELETE"), "/overleaf"),
        (("GET",), "/overleaf/"),
        (("POST",), "/update"),
        (("POST",), "/translation/model"),
        (("POST",), "/translations/again"),
        (("GET", "POST"), "/share"),
    )

    SHARED_NO_OVERLEAF = ("This page is shared with other accounts on this machine, so it does nothing on "
                          "Overleaf: work together on Overleaf itself, or stop sharing to use it here.")

    @web.middleware
    async def _owners_own(self, request: web.Request,
                          handler: Callable[[web.Request], Awaitable[web.StreamResponse]]):
        """Refuse a teammate what acts as the owner (OWNER_ONLY)."""
        if not accounts.is_owner(request) and any(
                ("GET" if request.method == "HEAD" else request.method) in methods and (request.path == prefix or request.path.startswith(prefix.rstrip("/") + "/"))
                for methods, prefix in self.OWNER_ONLY):
            raise web.HTTPForbidden(text=f"Only {accounts.name_of(accounts.owner())}, whose page this is, can do this.")
        if self.shared is not None and request.path.startswith("/overleaf/") and request.method not in ("GET", "HEAD"):
            return web.json_response({"error": self.SHARED_NO_OVERLEAF}, status=409)
        # What the request writes in the comments goes under its writer's account.
        token = WRITER.set(request.get("account"))
        try:
            return await handler(request)
        finally:
            WRITER.reset(token)

    @web.middleware
    async def _compressed(self, request: web.Request,
                          handler: Callable[[web.Request], Awaitable[web.StreamResponse]]):
        """Send a long JSON answer compressed: a hundred threads are 170 KB, and a tenth of that so."""
        response = await handler(request)
        if (isinstance(response, web.Response) and response.content_type == "application/json"
                and len(response.body or b"") > 4096 and "gzip" in request.headers.get("Accept-Encoding", "")):
            response.enable_compression(web.ContentCoding.gzip)
        return response

    async def _handle_account(self, request: web.Request) -> web.Response:
        """Who is looking: the account, or null on a page that is not shared, the owner's name,
        whether the one looking is the owner, whether the page is shared, and whether it can be:
        on Linux, from a paper with a configuration to write share into."""
        return web.json_response({"account": request.get("account"), "owner": accounts.name_of(accounts.owner()),
                                  "owner_view": accounts.is_owner(request), "sharing": self.shared is not None,
                                  "can_share": sys.platform.startswith("linux") and self.config.config_path is not None})

    async def _handle_share_accounts(self, request: web.Request) -> web.Response:
        """The people the owner can share the page with (accounts.people)."""
        return web.json_response(await asyncio.to_thread(accounts.people, accounts.owner(), self.shared))

    async def _handle_share(self, request: web.Request) -> web.Response:
        """Share the page with the accounts named, written into the configuration as share,
        which applies at once."""
        data, err = await self._read_json(request)
        if err is not None:
            return err
        names = data.get("accounts") if isinstance(data, dict) else None
        if not isinstance(names, list):
            return web.json_response({"error": "accounts must be a list of account names"}, status=400)
        path = self.config.config_path
        if path is None:
            return web.json_response({"error": f"this paper has no {DEFAULT_CONFIG_NAME}"}, status=409)
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        raw["share"] = names
        try:
            Config.from_dict(raw, path)
            _set_config_keys(path, {"share": names})
        except ValueError as error:
            return web.json_response({"error": str(error)}, status=400)
        await self.apply_config()
        return web.json_response({"share": self.config.share})

    def _build_app(self) -> web.Application:
        app = web.Application(client_max_size=8 * 1024 * 1024,
                              middlewares=[only_its_own_pages("tex-mcp-web"),
                                           accounts.only_shared(accounts.owner(), lambda: self.shared),
                                           self._only_with_its_token, self._owners_own, self._compressed])
        app.router.add_get("/account", self._handle_account)
        app.router.add_get("/share/accounts", self._handle_share_accounts)
        app.router.add_post("/share", self._handle_share)
        app.router.add_get("/", self._handle_root)
        app.router.add_get("/static/{name:.*}", self._handle_static)
        app.router.add_get("/ws", self._handle_ws)
        app.router.add_get("/pdf", self._handle_pdf)
        app.router.add_get("/pdf/download", self._handle_pdf_download)
        app.router.add_get("/paper", self._handle_paper)
        app.router.add_get("/sources", self._handle_sources)
        app.router.add_get("/source", self._handle_source)
        app.router.add_put("/source", self._handle_save_source)
        app.router.add_post("/compile", self._handle_compile)
        app.router.add_get("/comments", self._handle_list_comments)
        app.router.add_post("/comments", self._handle_create_comment)
        app.router.add_get(r"/comments/{id}", self._handle_get_comment)
        app.router.add_post(
            r"/comments/{id}/apply-suggestion",
            self._handle_apply_suggestion,
        )
        app.router.add_post(r"/comments/{id}/reject-{what:suggestion|draft}", self._handle_reject)
        app.router.add_post(r"/comments/{id}/reply", self._handle_reply_comment)
        app.router.add_post("/comments/status", self._handle_set_status)
        app.router.add_post(r"/comments/{id}/resolve", self._handle_resolve_comment)
        app.router.add_post(r"/comments/{id}/reopen", self._handle_reopen_comment)
        app.router.add_post(r"/comments/{id}/archive", self._handle_archive_comment)
        app.router.add_post(r"/comments/{id}/edit", self._handle_edit_comment_entry)
        app.router.add_post(r"/comments/{id}/delete-entry", self._handle_delete_comment_entry)
        app.router.add_delete(r"/comments/{id}", self._handle_delete_comment)
        app.router.add_get("/synctex/source-to-pdf", self._handle_synctex_forward)
        app.router.add_post("/synctex/pdf-to-source", self._handle_synctex_backward)
        app.router.add_post("/synctex/source-to-pdf-words", self._handle_source_to_pdf_words)
        app.router.add_get("/translations", self._handle_translations)
        app.router.add_post("/translations/again", self._handle_translate_again)
        app.router.add_get("/translation/models", self._handle_translation_models)
        app.router.add_post("/translation/model", self._handle_translation_model)
        app.router.add_get("/completions", self._handle_completions)
        app.router.add_post("/goto", self._handle_goto)
        app.router.add_get("/image", self._handle_image)
        app.router.add_get("/reference-preview", self._handle_reference_preview)
        app.router.add_get("/overleaf", self._handle_overleaf)
        app.router.add_post("/overleaf/cookie", self._handle_overleaf_cookie)
        app.router.add_delete("/overleaf/cookie", self._handle_overleaf_cookie)
        app.router.add_post("/overleaf/comments", self._handle_overleaf_comments)
        app.router.add_post("/overleaf/changes/read", self._handle_overleaf_changes_read)
        app.router.add_post(r"/overleaf/changes/{action:accept|reject}", self._handle_overleaf_changes)
        app.router.add_post(r"/overleaf/git/{action:fetch|state|pull|push}", self._handle_overleaf_git)
        app.router.add_post(r"/overleaf/files/{action:read|get|send}", self._handle_overleaf_files)
        app.router.add_get("/overleaf/upstream", self._handle_overleaf_upstream)
        app.router.add_post("/overleaf/upstream", self._handle_overleaf_upstream)
        app.router.add_get("/overleaf/live", self._handle_overleaf_live)
        app.router.add_post("/overleaf/sync", self._handle_overleaf_sync)
        app.router.add_post("/overleaf/connect", self._handle_overleaf_connect)
        app.on_cleanup.append(lambda _app: self._stop_overleaf_live())
        self.review.add_routes(app)
        self.update.add_routes(app)
        FilesPanel(self.watch_dir, lambda message: self.broadcast(message), noun="paper",
                   trash=Path(".tex-mcp-web") / "trash", listed=self._paper_file,
                   source=lambda: lambda path: is_watched_source(path, self.watch_dir, self.config.watch, self.config.ignore),
                   named=lambda: {self.config.main: "the main file the paper is built from"},
                   rename_off=lambda: FILES_RENAME_OFF if self._files_synced() else None,
                   named_moving=self._main_moving).add_routes(app)
        return app

    # ----- compile + watch -----

    async def do_compile(self) -> CompileResult:
        """Build the paper. A request while a build runs is answered by that build when the
        files it reads are as they were when it began. When one has changed since, the build
        may have read it before the change, and the request is answered by the build that
        follows, which every such request shares. The page hears which of the two it is."""
        active = self._compile_task
        if active is not None and not active.done():
            follow = self._next_compile
            if follow is None and not self._sources_changed():
                await self.broadcast({"type": "compile_requested", "follows": False})
                return await asyncio.shield(active)
            if follow is None:
                follow = self._next_compile = asyncio.create_task(self._compile_after(active))
            await self.broadcast({"type": "compile_requested", "follows": True})
            return await asyncio.shield(follow)

        self._compile_marks = self._source_marks()
        task = asyncio.create_task(self._compile_once())
        self._compile_task = task
        try:
            return await asyncio.shield(task)
        finally:
            if self._compile_task is task:
                self._compile_task = None

    async def _compile_after(self, running: asyncio.Task[CompileResult]) -> CompileResult:
        """The build that follows *running*, started once it has ended."""
        await asyncio.wait({running})
        self._next_compile = None
        return await self.do_compile()

    def _source_marks(self) -> dict[Path, tuple[int, int] | None]:
        """The time and size of each file a build reads, which change when the file does:
        the main file, the .tex files it brings in, those the last latexmk run read, and
        the config, which names the main file and the compiler."""
        files = [self.main_file, *_files_reachable_from(self.main_file, self.watch_dir),
                 *source_dependencies(self.main_file, self.watch_dir)]
        if self.config.config_path is not None:
            files.append(self.config.config_path)
        return {path: _mark(path) for path in files}

    def _sources_changed(self) -> bool:
        """Whether a file the last build to begin reads has changed since it began. A file
        a build reads for the first time comes in through an edit to one it read before."""
        return any(_mark(path) != mark for path, mark in self._compile_marks.items())

    def _read_by_last_build(self, path: Path) -> bool:
        """Whether the last build to begin read the file at *path*, a resolved path, as it is
        now."""
        return any(read.resolve() == path and mark == _mark(path) for read, mark in self._compile_marks.items())

    async def _compile_once(self) -> CompileResult:
        self.compiling = True
        self._built_digest = None
        await self.broadcast({"type": "compiling", "status": True})
        changed_pages: list[int] = []
        try:
            self.last_result = await compile_tex(
                main_file=self.main_file,
                compiler=self.config.compiler,
                work_dir=self.watch_dir,
            )
            if self.last_result.success and self.last_result.output_file:
                # The pages fetch the new PDF while what follows is read from it.
                self._built_digest = pdf_digest(self.last_result.output_file)
                await self.broadcast({"type": "built", "pdf_digest": self._built_digest})
            # Reload SyncTeX
            if self.last_result.output_file and self.main_file.suffix.lower() == ".tex":
                synctex_path = find_synctex_file(self.last_result.output_file)
                if synctex_path:
                    # Off the loop, as a long paper's takes a second, and the page is used meanwhile.
                    self.synctex_data = await asyncio.to_thread(parse_synctex, synctex_path)
            # Refresh structure
            self.structure = parse_structure(self.watch_dir, self.main_file)
            # Compute per-page text hashes and diff against the
            # previous compile.  Gives the agent a cheap "what
            # changed visually" signal without rendering everything.
            if self.last_result.success and self.last_result.output_file:
                from . import imaging
                # The run's dependency record is authoritative for what to watch; a
                # failed run leaves the last good set in place.
                if self.watcher is not None:
                    self.watcher.set_roots(self.source_roots())
                # Read before the PDF is named as the one to comment on: from then on the
                # build is as good as over, and a selection is taken.
                if self.main_file.suffix.lower() == ".tex":
                    from . import layout
                    try:
                        self.last_result.layout = await asyncio.to_thread(
                            layout.check, self.last_result.output_file, self.watch_dir)
                    except Exception:  # a PDF this cannot read still compiled
                        logger.exception("Layout check failed")
                self.pdf_digest = pdf_digest(self.last_result.output_file)
                self._earlier_pdf = None
                self.comments.refresh_anchors(
                    self.watch_dir,
                    self.last_result.output_file,
                    sections_resolver=lambda title, label, near: resolve_section_to_source(
                        self.structure, self.watch_dir, title, label, near
                    ),
                    text_resolver=lambda selection: resolve_text_selection_to_source(
                        self.last_result.output_file,
                        selection,
                        self.watch_dir,
                    ),
                )
                new_hashes = imaging.page_text_hashes(self.last_result.output_file)
                changed_pages = imaging.diff_page_hashes(
                    self._prev_page_hashes, new_hashes
                )
                self._prev_page_hashes = new_hashes

            self.last_result.pages_changed = changed_pages
            logger.info(
                "Compile %s in %.2fs%s",
                "succeeded" if self.last_result.success else "failed",
                self.last_result.duration_seconds,
                f" (pages changed: {changed_pages})" if changed_pages else "",
            )
        finally:
            self.compiling = False
            await self.broadcast({"type": "compiling", "status": False})
            msg: dict[str, Any] = {
                "type": "compiled",
                "result": _result_to_dict(self.last_result),
                "pdf_digest": self.pdf_digest,
                "pages_changed": changed_pages,
                # A file the build reads changed while it ran, and no build follows to take it.
                "sources_ahead": self._next_compile is None and self._sources_changed(),
            }
            await self.broadcast(msg)
        return self.last_result

    async def apply_config(self) -> None:
        """Take up an edited .tex-mcp-web.yaml. The port and the paper's folder stay
        what the server started with: the page, the listen script and the comment store
        are bound to them."""
        config = load_config(self.config.config_path)
        if config.port != self.config.port:
            raise ValueError(
                f"port changed from {self.config.port} to {config.port}. "
                "The new port applies when the agent restarts"
            )
        if get_watch_dir(config).resolve() != self.watch_dir.resolve():
            raise ValueError("dir changed. The new folder applies when the agent restarts")
        rebuild = (config.main, config.compiler) != (self.config.main, self.config.compiler)
        if config.page_token:
            page_token.ensure_token()
        self.config = config
        self.shared = config.shared_uids()
        await self._close_unshared()
        self.main_file = get_main_file(config)
        if self.watcher is not None:
            self.watcher.update_patterns(config.watch, config.ignore)
            self.watcher.set_roots(self.source_roots())
        await self.broadcast({"type": "lanes", "lanes": self.review.page_lanes()})
        await self.broadcast({"type": "config_reloaded"})
        await self._sync_overleaf_live()
        # A new main file or compiler makes a different PDF, which the page would
        # otherwise go on showing the old one of.
        if rebuild:
            await self.do_compile()

    async def on_file_change(self, changed_path: str) -> None:
        if (self.config.config_path is not None
                and Path(changed_path).resolve() == self.config.config_path.resolve()):
            try:
                await self.apply_config()
            except (OSError, TypeError, ValueError, yaml.YAMLError) as error:
                await self.broadcast({"type": "config_error", "error": str(error)})
            return
        try:
            path = Path(changed_path).resolve()
            relative = path.relative_to(self.watch_dir.resolve()).as_posix()
            data = path.read_bytes() if path.is_file() else None
            revision = hashlib.sha256(data).hexdigest() if data is not None else None
            if data is not None and self.overleaf_sync is not None and self.overleaf_sync.owns(relative):
                self._remember_source(relative, revision, data.decode("utf-8", errors="replace"))
            self.comments.refresh_source_anchors(self.watch_dir)
            # Whether the PDF lacks the change. The watcher says a file changed once its
            # changes settle, which may be after a build that read the change began or even
            # ended. While a build runs, the build says as it ends.
            ahead = not self.compiling and not self._read_by_last_build(path)
            await self.broadcast(
                {"type": "source_changed", "path": relative, "revision": revision, "ahead": ahead}
            )
            await self._place_overleaf_comments_in(relative)
            # A suggested edit's place in the file moves with the file.
            if any(str(held["pathname"]).lstrip("/") == relative for held in self._overleaf_tracked.values()):
                await self.broadcast({"type": "comments_changed"})
        except (OSError, ValueError):
            pass
        finally:
            if self.overleaf_sync is not None:
                self.overleaf_sync.poke()
            if self.overleaf_hand is not None:
                self.overleaf_hand.local_changed()

    # ----- websocket -----

    def _no_overleaf_here(self) -> web.Response | None:
        """A refusal of what would act on Overleaf on a shared page, which has none
        (SHARED_NO_OVERLEAF): a teammate would act as the owner, with the owner's cookie and
        name. None on a page that is not shared."""
        if self.shared is None:
            return None
        return web.json_response({"error": self.SHARED_NO_OVERLEAF}, status=409)

    async def _close_unshared(self) -> None:
        """Close the pages the page would no longer answer: with share set, each but the owner's
        and those of the accounts listed, including pages opened before it was set, whose
        account is not known; with share gone under a page token, each teammate's."""
        owner = accounts.name_of(accounts.owner())
        allowed = {*(self.config.share or []), owner}
        for ws, account in list(self.ws_accounts.items()):
            if (account not in allowed if self.shared is not None
                    else self.config.page_token and account is not None and account != owner):
                self.websockets.discard(ws)
                self.ws_accounts.pop(ws, None)
                await ws.close(code=WSCloseCode.POLICY_VIOLATION, message=b"no longer shared")

    async def broadcast(self, msg: dict) -> None:
        if not self.websockets:
            return
        for ws in list(self.websockets):
            try:
                await ws.send_json(msg)
            except Exception:
                self.websockets.discard(ws)
                # Best-effort close so the underlying socket releases its
                # fd / task; a flaky reconnect loop would otherwise leak.
                try:
                    await ws.close()
                except Exception:
                    pass

    def page_state(self) -> dict:
        """The state a page is sent as its socket opens. It counts the presses of the bell made
        before it, review_calls, so that a page hearing it after the answer to a later press
        knows it says nothing of that press."""
        return {
            "type": "state",
            "compiling": self.compiling,
            "result": _result_to_dict(self.last_result),
            "pdf_digest": self.pdf_digest,
            "review_waiters": self.review.waiters,
            "review_queued": self.review.queued,
            "review_calls": self.review.calls,
            "lanes": self.review.page_lanes(),
        }

    async def _handle_ws(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(heartbeat=30)  # heartbeat handles ping/pong
        await ws.prepare(request)
        self.websockets.add(ws)
        self.ws_accounts[ws] = request.get("account")
        await ws.send_json(self.page_state())
        if self.overleaf_live is not None:
            await ws.send_json({"type": "overleaf_live", **self.overleaf_live.snapshot()})
        await self._sync_overleaf_live()
        self._watch_cursor()
        try:
            async for message in ws:
                # The page says where its editor's cursor is, or that Settings hides it.
                if message.type == web.WSMsgType.TEXT:
                    said = json.loads(message.data)
                    # The cursor shows on Overleaf as the owner's: a teammate's stays here.
                    if said.get("type") == "cursor" and accounts.is_owner(request):
                        await self._overleaf_cursor(ws, said)
        finally:
            self.websockets.discard(ws)
            self.ws_accounts.pop(ws, None)
            await self._overleaf_cursor(ws, None)
            # A handler cancelled as its page goes must still schedule the session's stop.
            await asyncio.shield(self._sync_overleaf_live())
        return ws

    # ----- Overleaf: who is in the project -----

    # Seconds the connection outlives the last page, so a reload does not drop it.
    OVERLEAF_LIVE_GRACE = 30
    # Seconds the reviewer's cursor stays on Overleaf once its place is nobody's, so that a
    # reload, or a look at a file that is not on Overleaf, does not join the project anew.
    OVERLEAF_CURSOR_GONE = 10
    # Seconds before reading comments after news of them, twice: the thread is announced
    # before the words it is on are stored.
    OVERLEAF_COMMENT_SETTLE = 2
    # Seconds of quiet after an edit made as a suggestion, someone's typing, before the
    # suggested edits are read.
    OVERLEAF_TRACKED_SETTLE = 3
    # Seconds of quiet after a change to the project's files on Overleaf, such as each file a
    # Send adds, before the files brought together by hand are read.
    OVERLEAF_FILES_SETTLE = 2
    # Seconds between looks at comments.json for changes another process made.
    COMMENT_STORE_POLL = 1.0
    # The page's own waits (WAITS in viewer.js), in milliseconds, given to it in place of its
    # defaults: tests make them short.
    PAGE_WAITS: dict[str, int] = {}

    async def _sync_overleaf_live(self, restart: bool = False) -> None:
        """Keep the Overleaf session open while a page is: the reviewer looking at
        the paper is the reviewer in the project. It needs the config's overleaf: and the
        reviewer's cookie; a new cookie or link starts it again."""
        async with self._overleaf_live_turn:
            await self._sync_overleaf_live_now(restart)

    async def _sync_overleaf_live_now(self, restart: bool) -> None:
        wanted = bool(self.websockets) and bool(self.config.overleaf) and overleaf.read_cookie() is not None
        syncing = wanted and self.config.overleaf_sync and await self._overleaf_live_misplaced() is None
        live = self.overleaf_live
        if live is not None and (restart or live.link != self.config.overleaf or not self.config.overleaf
                                 or overleaf.read_cookie() is None
                                 or (wanted and (live.sync is not None) != syncing)):
            await self._stop_overleaf_live()
            live = None
        if wanted:
            if self._overleaf_live_stop is not None:
                self._overleaf_live_stop.cancel()
                self._overleaf_live_stop = None
            if live is None:
                if syncing:
                    self.overleaf_sync = ProjectSync(self.watch_dir, self._overleaf_live_changed,
                                                     written=self._overleaf_written, adding=self._overleaf_adding)
                    await self.overleaf_sync.start()
                self.overleaf_live = LivePresence(self.config.overleaf, overleaf.read_cookie,
                                                  self._overleaf_live_changed, comments=self._overleaf_comment_news,
                                                  sync=self.overleaf_sync)
                self.overleaf_live.place(self._cursor)
                if self.overleaf_sync is not None:
                    self.overleaf_sync.tracking = self.overleaf_live.tracking
                # Without a git clone the uploaded files, figures and the like, follow Overleaf
                # whole by Overleaf's own routes too, live or by Get and Send.
                if await self._overleaf_git_link() is None:
                    uploads = Uploads(self.watch_dir, self.overleaf_live.tree, lambda: self.config.overleaf,
                                      overleaf.read_cookie, written=self._overleaf_written)
                    if self.overleaf_sync is not None:
                        self.overleaf_sync.uploads = uploads
                    else:
                        self.overleaf_hand = HandSync(self.watch_dir, self._overleaf_live_changed,
                                                      self.overleaf_live.editor, written=self._overleaf_written,
                                                      adding=self._overleaf_adding)
                        self.overleaf_hand.uploads = uploads
                        self.overleaf_hand.tracking = self.overleaf_live.tracking
                        self.overleaf_live.files = self.overleaf_hand
                await self.overleaf_live.start()
                # The file panel offers no rename or move while files follow Overleaf.
                if self._files_synced():
                    await self.broadcast({"type": "files_changed"})
        elif live is not None and self._overleaf_live_stop is None:
            loop = asyncio.get_running_loop()
            self._overleaf_live_stop = loop.call_later(
                self.OVERLEAF_LIVE_GRACE, lambda: asyncio.ensure_future(self._stop_overleaf_live(idle=True)))

    async def _overleaf_cursor(self, page: web.WebSocketResponse, said: dict | None) -> None:
        """The reviewer's cursor on Overleaf, from what the page *page* says: where its editor's
        cursor is ({"path", "row", "column"}), or that Settings hides it ({"hidden": true}),
        which takes it off Overleaf. None when the page goes, which ends what it told, if it
        told last. A place left nobody's, by that or by a cursor in a file that is not on
        Overleaf, goes after OVERLEAF_CURSOR_GONE seconds (see _watch_cursor)."""
        if said is not None and said.get("hidden"):
            self._cursor = self._cursor_page = None
            async with self._overleaf_live_turn:
                if self.overleaf_live is not None:
                    await self.overleaf_live.hide()
            self._watch_cursor()
            return
        if said is not None:
            self._cursor, self._cursor_page = (str(said["path"]), int(said["row"]), int(said["column"])), page
        elif self._cursor_page is page:
            self._cursor = self._cursor_page = None
        else:
            return
        if self.overleaf_live is not None:
            self.overleaf_live.place(self._cursor)
        self._watch_cursor()

    def _watch_cursor(self) -> None:
        """Start the countdown that takes the reviewer's cursor off Overleaf once the place it
        was last sent to is nobody's, unless it already runs, and stop it once a page tells a
        place on Overleaf again. Only that stops it: a cursor moving in a file that is not on
        Overleaf leaves it running."""
        live = self.overleaf_live
        if live is None or not live.stranded():
            if self._cursor_gone is not None:
                self._cursor_gone.cancel()
                self._cursor_gone = None
            return
        if self._cursor_gone is None:
            self._cursor_gone = asyncio.get_running_loop().call_later(
                self.OVERLEAF_CURSOR_GONE, lambda: asyncio.ensure_future(self._take_cursor_away(live)))

    async def _take_cursor_away(self, live: LivePresence) -> None:
        """Take the reviewer's cursor off Overleaf if its place is still nobody's, in the session
        it was sent in. With no page open the session's own end takes it, and a page that opens
        starts the countdown again."""
        self._cursor_gone = None
        async with self._overleaf_live_turn:
            if live is self.overleaf_live and live.stranded() and self.websockets:
                await live.hide()

    async def _stop_overleaf_live(self, idle: bool = False) -> None:
        if idle and self.websockets:
            self._overleaf_live_stop = None
            return
        if self._overleaf_live_stop is not None:
            self._overleaf_live_stop.cancel()
            self._overleaf_live_stop = None
        if self._cursor_gone is not None:
            self._cursor_gone.cancel()
            self._cursor_gone = None
        self._overleaf_reads = 0
        self._overleaf_was_in_step = False
        self._overleaf_deleted.clear()
        self._overleaf_tracked = {}
        if self._overleaf_tracked_read is not None:
            self._overleaf_tracked_read.cancel()
            self._overleaf_tracked_read = None
        if self._overleaf_files_read is not None:
            self._overleaf_files_read.cancel()
            self._overleaf_files_read = None
        reader, self._overleaf_reader = self._overleaf_reader, None
        if reader is not None:
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)
        synced = self._files_synced()
        live, self.overleaf_live = self.overleaf_live, None
        self.overleaf_hand = None
        if live is not None:
            await live.stop()
            live.files = None
        sync, self.overleaf_sync = self.overleaf_sync, None
        if sync is not None:
            await sync.stop()
        # The pages hear that the session ended, and that no files follow Overleaf any more,
        # live or by hand, so the file panel offers rename and move again.
        if live is not None:
            await self.broadcast({"type": "overleaf_live", **live.snapshot()})
        if synced:
            await self.broadcast({"type": "files_changed"})

    def _overleaf_live_changed(self) -> None:
        """Changes come in bursts (a typist's cursor); the page hears of them a little later,
        once. Threads that waited while a file kept the same both ways was out of step come
        in once every file is in step."""
        in_step = self._overleaf_in_step()
        if in_step and not self._overleaf_was_in_step and self._overleaf_waiting:
            self._overleaf_comment_news("", [])
        self._overleaf_was_in_step = in_step
        if self._overleaf_live_push is not None:
            return

        def push() -> None:
            self._overleaf_live_push = None
            if self.overleaf_live is not None:
                asyncio.ensure_future(self.broadcast({"type": "overleaf_live", **self.overleaf_live.snapshot()}))

        self._overleaf_live_push = asyncio.get_running_loop().call_later(0.2, push)

    def _overleaf_comment_news(self, name: str, args: list) -> None:
        """Comments changed on Overleaf, or the session opened after a time away: read them.
        A session opened also reads where the files brought together by hand stand, and so do
        changes to the project's files once they settle. Suggested edits come as someone types,
        and are read with the comments once the typing settles."""
        if name == TRACKED:
            if self._overleaf_tracked_read is not None:
                self._overleaf_tracked_read.cancel()
            self._overleaf_tracked_read = asyncio.get_running_loop().call_later(
                self.OVERLEAF_TRACKED_SETTLE, lambda: self._overleaf_comment_news("", []))
            return
        if name == "joined" and self.overleaf_hand is not None:
            asyncio.ensure_future(self._read_overleaf_files())
        if name == FILES and self.overleaf_hand is not None:
            if self._overleaf_files_read is not None:
                self._overleaf_files_read.cancel()
            self._overleaf_files_read = asyncio.get_running_loop().call_later(
                self.OVERLEAF_FILES_SETTLE, lambda: asyncio.ensure_future(self._read_overleaf_files()))
        if name == "delete-thread" and args:
            self._overleaf_deleted.add(str(args[0]))
            if self.overleaf_sync is not None:
                self.overleaf_sync.forget_thread(str(args[0]))
        self._overleaf_reads = 2
        if self._overleaf_reader is None or self._overleaf_reader.done():
            self._overleaf_reader = asyncio.ensure_future(self._follow_overleaf_comments())

    async def _follow_overleaf_comments(self) -> None:
        while self._overleaf_reads > 0:
            self._overleaf_reads -= 1
            await asyncio.sleep(self.OVERLEAF_COMMENT_SETTLE)
            await self._read_overleaf_comments()

    async def _read_overleaf_comments(self) -> None:
        live, cookie = self.overleaf_live, overleaf.read_cookie()
        if live is None or cookie is None:
            return
        trouble = ""
        try:
            async with self._overleaf_import:
                data = await overleaf.fetch_export(live.link, cookie)
                deleted, self._overleaf_deleted = self._overleaf_deleted, set()
                # With files kept the same both ways a new thread comes in by itself, at a
                # moment every file is in step, and waits for that moment otherwise. Without,
                # it waits for Sync comments.
                new = self._overleaf_in_step()
                await self._bring_in_overleaf(data, deleted, new=new)
                await self._take_tracked(data)
            # Every file came into step while this reading counted threads as waiting.
            if not new and self._overleaf_waiting and self._overleaf_in_step():
                self._overleaf_comment_news("", [])
        except overleaf.OverleafError as error:
            trouble = str(error)
        if live.comments_trouble != trouble:
            live.comments_trouble = trouble
            self._overleaf_live_changed()

    async def _take_tracked(self, data: dict[str, Any]) -> None:
        """The suggested edits a reading found, which the page shows once they differ."""
        tracked = data.get("tracked") or {}
        if tracked != self._overleaf_tracked:
            self._overleaf_tracked = tracked
            await self.broadcast({"type": "comments_changed"})

    def _tracked_view(self) -> list[dict[str, Any]]:
        """The suggested edits on Overleaf for the page, by file in the order the paper reads
        them: who suggested what and when, the line on Overleaf, and the characters in the file
        here, or no place when the text around them is not here as on Overleaf."""
        shown = []
        for doc, held in sorted(self._overleaf_tracked.items(), key=lambda item: item[1]["pathname"]):
            path = str(held["pathname"]).lstrip("/")
            groups = _suggestion_groups(held["changes"])
            try:
                here = (self.watch_dir / path).read_text(encoding="utf-8")
                places = _place_suggestions(held["text"], here, groups)
            except (OSError, UnicodeDecodeError, ValueError):
                here, places = "", [None] * len(groups)
            for group, place in zip(groups, places):
                start = end = None
                if place is not None:
                    line_start, column_start = _line_column(here, place[0])
                    line_end, column_end = _line_column(here, place[1])
                    start = {"line_start": line_start, "column_start": column_start,
                             "line_end": line_end, "column_end": column_end}
                shown.append({"id": f"tc-{group['ids'][0]}", "doc": doc, "ids": group["ids"], "file": path,
                              "line": _line_column(held["text"], group["at"])[0],
                              "inserted": group["inserted"], "deleted": group["deleted"],
                              "user_id": group["user_id"], "name": group["name"],
                              "at": group["ts"], "here": start})
        return shown

    def _suggested_lines(self) -> list[str]:
        """The suggested edits on Overleaf in a line each, for the agent: where each is in the
        file here, who suggested it and what it changes."""
        def cut(words: str) -> str:
            return repr(words if len(words) <= 80 else words[:77] + "...")

        lines = []
        for shown in self._tracked_view():
            what = (f"changed {cut(shown['deleted'])} to {cut(shown['inserted'])}"
                    if shown["inserted"] and shown["deleted"]
                    else f"added {cut(shown['inserted'])}" if shown["inserted"] else f"deleted {cut(shown['deleted'])}")
            where = (f"{shown['file']}:{shown['here']['line_start']}" if shown["here"] is not None
                     else f"{shown['file']}:{shown['line']} on Overleaf, not in the file here yet")
            lines.append(f"{where} {shown['name'] or 'someone'} {what}")
        return lines

    async def _handle_overleaf_changes_read(self, request: web.Request) -> web.Response:
        """Read Overleaf's suggested edits again, as the page asks when the reviewer comes back
        to it. Overleaf tells the session of an edit only in a file the session has open, so an
        edit suggested in another file comes to no session but one that follows every file live."""
        if self.overleaf_live is None:
            return web.json_response({"error": "The page is not connected to Overleaf right now."}, status=409)
        self._overleaf_comment_news("", [])
        return web.json_response({"ok": True})

    async def _handle_overleaf_changes(self, request: web.Request) -> web.Response:
        """Accept or reject suggested edits on Overleaf, for everyone in the project."""
        action = request.match_info["action"]
        data, err = await self._read_json(request)
        if err is not None:
            return err
        doc, changes = str(data.get("doc", "")), [str(change) for change in data.get("ids") or []]
        live, cookie = self.overleaf_live, overleaf.read_cookie()
        if not changes:
            return web.json_response({"error": "no suggested edit was named"}, status=400)
        if live is None or cookie is None:
            return web.json_response({"error": "The page is not connected to Overleaf right now."}, status=409)
        try:
            # A reading under way ends first, so what it read before this cannot bring the
            # edits back, and one after reads what this left.
            async with self._overleaf_import:
                if action == "accept":
                    why = await live.reviewable(doc)
                    if why is None:
                        await overleaf.accept_changes(live.link, cookie, doc, changes)
                else:
                    why = await live.reject(doc, changes)
                if why is None:
                    # Gone from the list at once. The next reading says what Overleaf holds.
                    held = self._overleaf_tracked.get(doc)
                    if held is not None:
                        held["changes"] = [change for change in held["changes"] if change["id"] not in changes]
                        if not held["changes"]:
                            del self._overleaf_tracked[doc]
        except overleaf.SignedOut as error:
            return web.json_response({"error": f"{error} (the cookie has expired or is wrong)"}, status=401)
        except overleaf.OverleafError as error:
            return web.json_response({"error": str(error)}, status=502)
        except (ConnectionError, asyncio.TimeoutError):
            return web.json_response({"error": "The connection to Overleaf closed before it answered. "
                                               "Try again."}, status=502)
        if why is not None:
            return web.json_response({"error": why}, status=409)
        # Overleaf is read again soon, and a file brought together by hand counts the edit a
        # rejection made there to Get.
        self._overleaf_comment_news(TRACKED, [])
        if action == "reject" and self.overleaf_hand is not None:
            asyncio.ensure_future(self._read_overleaf_files())
        await self.broadcast({"type": "comments_changed"})
        return web.json_response({"ok": True})

    async def _overleaf_written(self, path: str) -> None:
        """A file written with an edit from Overleaf: the page is told at once."""
        await self.on_file_change(str(self.watch_dir / path))
        if self.last_result is not None and self.last_result.no_main:
            self._await_arrived_paper()

    # Seconds without a file from Overleaf after which a paper that came from it is built.
    OVERLEAF_ARRIVAL_SETTLE = 1.0

    def _await_arrived_paper(self) -> None:
        if self._paper_arrival is not None:
            self._paper_arrival.cancel()
        self._paper_arrival = asyncio.get_running_loop().call_later(
            self.OVERLEAF_ARRIVAL_SETTLE, lambda: asyncio.ensure_future(self._build_arrived_paper()))

    async def _build_arrived_paper(self) -> None:
        """A folder that got its paper from Overleaf builds it once, when every document and
        uploaded file is here. While the main file the config names is not among them,
        Overleaf's main document takes its place in the config."""
        self._paper_arrival = None
        live, follower = self.overleaf_live, self.overleaf_sync or self.overleaf_hand
        if live is None or follower is None or self.last_result is None or not self.last_result.no_main:
            return
        coming = (not self._overleaf_in_step() if self.overleaf_sync is not None
                  else self.overleaf_hand.busy())
        if coming or (follower.uploads is not None and not follower.uploads.all_here()):
            self._await_arrived_paper()
            return
        main, config_path = live.main_path(), self.config.config_path
        if self.main_file.exists():
            await self.do_compile()
        elif config_path is not None and main and main.endswith(".tex") and (self.watch_dir / main).is_file():
            _set_config_keys(config_path, {"main": main})
            await self.apply_config()

    async def _handle_overleaf_sync(self, request: web.Request) -> web.Response:
        """The reviewer's choice for a file that stopped: which text stands."""
        follower = self.overleaf_sync or self.overleaf_hand
        if follower is None:
            return web.json_response({"error": "no file here is synced with Overleaf"}, status=409)
        data, err = await self._read_json(request)
        if err is not None:
            return err
        try:
            error = await follower.decide(str(data.get("path", "")), str(data.get("choice", "")))
        except NotConnected as error:
            return web.json_response({"error": str(error)}, status=409)
        except overleaf.SignedOut as error:
            return web.json_response({"error": f"{error} (the cookie has expired or is wrong)"}, status=401)
        except overleaf.OverleafError as error:
            return web.json_response({"error": str(error)}, status=502)
        if error:
            return web.json_response({"error": error}, status=400)
        return web.json_response({"ok": True})

    def _remember_source(self, relative: str, revision: str, text: str) -> None:
        texts = self._source_texts.setdefault(relative, {})
        texts.pop(revision, None)
        texts[revision] = text
        while len(texts) > 20:
            texts.pop(next(iter(texts)))

    async def _handle_overleaf_live(self, request: web.Request) -> web.Response:
        snapshot = (self.overleaf_live.snapshot() if self.overleaf_live is not None else
                    {"status": "off", "message": "", "project": self.config.overleaf, "users": [], "changes": [],
                     "comments_trouble": ""})
        return web.json_response(snapshot, headers={"Cache-Control": "no-store"})

    # ----- API: Call agent -----

    def _take_picked(self, press: dict[str, Any]) -> None:
        """With overleaf_picked, the threads from Overleaf picked on the page go with a press."""
        if self.config.overleaf_picked:
            overleaf.pick(self.watch_dir, press.get("picked"))

    def _pressed(self, body: dict[str, Any]) -> None:
        """Take up a press: what was picked on Overleaf, and on a shared page who pressed, when
        it was not the owner, for the line the agent wakes to."""
        writer = WRITER.get()
        if writer is not None and writer != accounts.name_of(accounts.owner()):
            self.pressers[self.review.calls + 1] = writer
            for old in sorted(self.pressers)[:-50]:
                del self.pressers[old]
        self._take_picked(body)

    def _review_line(self, press: int | None = None) -> str:
        # The line counts what a wake-up is for: the open threads read_comments(new=True)
        # gives, with words for the agent it has neither answered nor carried before. A
        # count of open threads sent an agent to read one it had answered.
        from .mcp_server import _on_overleaf, cursor_moment

        edge = cursor_moment(self.watch_dir)
        brought = _on_overleaf(self.watch_dir)
        chosen = overleaf.picked(self.watch_dir) if self.config.overleaf_picked else set()
        waiting = sum(bool(comment.waiting(None, True) if comment.id in chosen
                           else comment.waiting(edge, comment.id in brought, not self.config.overleaf_picked))
                      for comment in self.comments.list(status="open"))
        number = self.review.calls if press is None else press
        return (f"[review] reviewer called (press #{number}): "
                + (f"{waiting} new comments" if waiting else "no new comments")
                + " -- read them with read_comments(new=True)"
                + (f" -- pressed by {self.pressers[number]}" if number in self.pressers else ""))

    async def _overleaf_status(self) -> dict[str, Any]:
        """The paper's Overleaf project and where the reviewer's cookie comes from; never
        the cookie itself. Read from this machine alone: what Overleaf's branch holds is
        read by /overleaf/git/fetch."""
        ledger = self._overleaf_ledger()
        brought = [known["comment"] for known in ledger.values()]
        link = await self._overleaf_git_link()
        return {"project": self.config.overleaf, "cookie": overleaf.cookie_source(),
                "sync": self.config.overleaf_sync,
                # Whether the files follow Overleaf live while a page is open: chosen, signed
                # in, and the folder is where Overleaf's files are.
                "live": bool(self.config.overleaf and self.config.overleaf_sync and overleaf.cookie_source()
                             and await self._overleaf_live_misplaced() is None),
                "settable": self.config.config_path is not None,
                # The git remote the paper's folder follows Overleaf by, or None.
                "git": link.remote if link is not None else None,
                "waiting": self._overleaf_waiting,
                # Every comment brought in from Overleaf, which the page may leave out of view
                # and offers to reply to there, and where on Overleaf those not yet on their
                # words are.
                "imported": brought,
                "unplaced": {known["comment"]: _place_name(known["place"]) for known in ledger.values()
                             if "place" in known},
                # The edits made on Overleaf with track changes on, waiting to be accepted or rejected.
                "suggested": self._tracked_view()}

    async def _handle_overleaf(self, request: web.Request) -> web.Response:
        return web.json_response(await self._overleaf_status(), headers={"Cache-Control": "no-store"})

    async def _overleaf_git_link(self) -> overleaf_git.Link | None:
        if not self.config.overleaf:
            return None
        return await overleaf_git.link_of(self.watch_dir, overleaf.project_of(self.config.overleaf)[1])

    async def _overleaf_live_misplaced(self) -> str | None:
        """Why the files cannot follow Overleaf live here, or None. In a git clone of the
        project, Overleaf's files are the clone's from its top, so the paper's folder must be
        that top for the two to name a file alike."""
        link = await self._overleaf_git_link()
        where = await overleaf_git.prefix(link) if link is not None else ""
        return (f"this folder is {where.rstrip('/')} inside a git clone of the project, so its file paths "
                "don't match Overleaf's. Open the clone's top folder to use live sync."
                if where else None)

    async def _handle_overleaf_git(self, request: web.Request) -> web.Response:
        """Where the paper's folder stands against Overleaf's branch, read afresh, or the
        same after a pull or a push the reviewer asked for. state reads it without asking
        Overleaf, after a file changed here. A push given a message and files commits the
        changes to those files first. While the files are also kept the same with Overleaf,
        git takes them as Overleaf has them (see overleaf_git), a read takes Overleaf's
        commits in when it only has to move forward, and a pull or a push waits until every
        file is in step."""
        link = await self._overleaf_git_link()
        if link is None:
            return web.json_response({"error": "this folder is not a git clone of the Overleaf project"},
                                     status=409)
        action = request.match_info["action"]
        commit = None
        if action == "push" and request.can_read_body:
            data, err = await self._read_json(request)
            if err is not None:
                return err
            if (not isinstance(data, dict) or not isinstance(data.get("message"), str) or not data["message"].strip()
                    or not isinstance(data.get("files"), list) or not all(isinstance(f, str) for f in data["files"])):
                return web.json_response({"error": "a commit takes a message and the files to commit"}, status=400)
            commit = data["message"].strip(), data["files"]
        followed = None
        if self.overleaf_sync is not None:
            if self._overleaf_in_step():
                followed = [doc.path for doc in self.overleaf_sync.docs.values() if doc.status == "synced"]
            elif action not in ("fetch", "state"):
                apart = self._overleaf_apart()
                return web.json_response({"error": f"Out of sync with Overleaf: {', '.join(apart)}. "
                                          "Wait for sync or choose a version first."
                                          if apart else "The files are still being read from Overleaf. Try again in a moment."},
                                         status=409)
        since = time.time()
        committed = False
        async with self._overleaf_git:
            try:
                if action == "fetch" and followed is not None:
                    now = await overleaf_git.follow(link, followed)
                elif action == "fetch":
                    await overleaf_git.fetch(link)
                    now = await overleaf_git.state(link)
                elif action == "state":
                    # Overleaf's branch as last read, so nothing seen on Overleaf is let go.
                    return web.json_response(await overleaf_git.state(link, followed or ()))
                else:
                    if commit is not None:
                        await overleaf_git.commit(link, *commit, followed or ())
                        committed = True
                    now = await (overleaf_git.pull if action == "pull" else overleaf_git.push)(link, followed)
            except overleaf_git.GitError as error:
                # A commit made before a push that did not go through stays, and goes with the next.
                return web.json_response({"error": ("Committed here. " if committed else "") + str(error)}, status=409)
        return web.json_response(self._seen_overleaf_git(now, since))

    async def _read_overleaf_git(self, link: overleaf_git.Link) -> dict[str, Any]:
        """Overleaf's branch fetched afresh, and where the folder stands against it."""
        since = time.time()
        await overleaf_git.fetch(link)
        return self._seen_overleaf_git(await overleaf_git.state(link), since)

    def _seen_overleaf_git(self, now: dict[str, Any], since: float) -> dict[str, Any]:
        """Keep where the folder stands against Overleaf's branch, read from *since* on, and
        let go of the edits seen on Overleaf before then that the folder holds."""
        self._overleaf_git_now = now
        if self.overleaf_live is not None:
            self.overleaf_live.brought_in(now["incoming"], since)
        return now

    async def _read_overleaf_hand(self, read: Callable[[], Awaitable[dict]]) -> dict:
        """Where the files stand against Overleaf's documents after *read*, a read, a Get or a
        Send by hand, with the edits seen on Overleaf before it that the files hold let go."""
        since = time.time()
        now = await read()
        if self.overleaf_live is not None:
            self.overleaf_live.brought_in(now["get"] + now["choose"], since)
        return now

    async def _overleaf_upstream(self, fresh: bool) -> dict[str, Any]:
        """Where the folder stands against Overleaf, in few words, for the agent: by git, by
        hand or live, and only what is not yet the same. Fresh reads Overleaf again, otherwise
        it is what was last read."""
        if not self.config.overleaf:
            return {"by": "none"}
        link = await self._overleaf_git_link()
        answer: dict[str, Any] = {}
        if self.overleaf_sync is not None:
            answer["by"] = "live"
            if apart := self._overleaf_apart():
                answer["apart"] = apart
        if link is not None:
            answer.setdefault("by", "git")
            answer["git"] = True
            now = self._overleaf_git_now
            if fresh or now is None:
                async with self._overleaf_git:
                    now = await self._read_overleaf_git(link)
            answer.update({key: now[key] for key in ("behind", "ahead", "uncommitted") if now[key]})
            return answer
        if self.overleaf_sync is not None:
            return answer
        hand = self.overleaf_hand
        if hand is None or (not fresh and not hand.read_once):
            return {"by": "hand", "unread": "no review page is in the Overleaf project, which By hand reads through"}
        now = await self._read_overleaf_hand(hand.read) if fresh else hand.state()
        return {"by": "hand", **{key: now[key] for key in ("get", "send", "choose") if now[key]}}

    async def _handle_overleaf_upstream(self, request: web.Request) -> web.Response:
        try:
            answer = await self._overleaf_upstream(fresh=request.method == "POST")
            if suggested := self._suggested_lines():
                answer["suggested"] = suggested
            return web.json_response(answer)
        except overleaf_git.GitError as error:
            return web.json_response({"error": str(error)}, status=409)
        except NotConnected as error:
            return web.json_response({"by": "hand", "unread": str(error)})
        except (ConnectionError, asyncio.TimeoutError):
            return web.json_response({"error": "The connection to Overleaf closed before it answered. Try again."},
                                     status=502)

    def _files_synced(self) -> bool:
        """Whether the paper's files sync with Overleaf by hand or live, where Overleaf would take
        a renamed file for a deleted one and a new one."""
        return self.overleaf_sync is not None or self.overleaf_hand is not None

    def _paper_file(self, path: str) -> bool:
        """Whether the file panel lists *path*: a file the watch or overleaf_add patterns name
        and none of the paper's compiled output, told whatever the case of its letters, since a
        disk that ignores case takes Paper.pdf for paper.pdf."""
        patterns, built = self._overleaf_adding()
        if path.casefold() in {name.casefold() for name in built}:
            return False
        return matches_patterns(path, self.watch_dir, [*self.config.watch, *patterns])

    def _main_moving(self, moves: dict[str, str]) -> Callable[[], Awaitable[None]]:
        """The file panel is about to rename or move the main file as *moves* says: once it has,
        the paper's settings name it there and are taken up, as when they are saved. Without a
        settings file there is nowhere to name it, and the move is refused."""
        main = moves[self.config.main]
        if self.config.config_path is None:
            raise web.HTTPConflict(text=f"{self.config.main} is the paper's main file, and the paper has no "
                                        "settings file to name it in once it moves")

        async def name_it() -> None:
            try:
                _set_config_keys(self.config.config_path, {"main": main})
                await self.on_file_change(str(self.config.config_path))
            except (OSError, ValueError, yaml.YAMLError) as error:
                raise web.HTTPInternalServerError(text=f"could not name {main} as the main file: {error}") from None
        return name_it

    def _overleaf_adding(self) -> tuple[list[str], set[str]]:
        """The patterns of files only here that Send adds to Overleaf, and the paper's own
        compiled output, which it never adds: the PDF a build leaves at the top of the paper's
        folder, wherever the main file is, and the SyncTeX record beside it."""
        pdf = output_pdf(self.main_file, self.watch_dir)
        return list(self.config.overleaf_add), {pdf.name, f"{pdf.stem}.synctex.gz"}

    async def _read_overleaf_files(self) -> None:
        hand = self.overleaf_hand
        try:
            if hand is not None:
                await self._read_overleaf_hand(hand.read)
        except (NotConnected, ConnectionError, asyncio.TimeoutError) as error:
            logger.info("Overleaf files: %s", error)

    async def _handle_overleaf_files(self, request: web.Request) -> web.Response:
        """Where the files stand against Overleaf's documents, read afresh, or the same after a
        Get or a Send the reviewer asked for, in a folder brought together with Overleaf by hand."""
        hand = self.overleaf_hand
        if hand is None:
            return web.json_response({"error": "this folder syncs with Overleaf through git or live sync, not Get and Send"},
                                     status=409)
        action = request.match_info["action"]
        try:
            now = await self._read_overleaf_hand(hand.read if action == "read" else hand.get if action == "get"
                                                 else hand.send)
        except NotConnected as error:
            return web.json_response({"error": str(error)}, status=409)
        except overleaf.SignedOut as error:
            return web.json_response({"error": f"{error} (the cookie has expired or is wrong)"}, status=401)
        except overleaf.OverleafError as error:
            return web.json_response({"error": str(error)}, status=502)
        except (ConnectionError, asyncio.TimeoutError):
            return web.json_response({"error": "The connection to Overleaf closed before it answered. Try again."},
                                     status=502)
        return web.json_response(now)

    async def _handle_overleaf_connect(self, request: web.Request) -> web.Response:
        """Name the paper's Overleaf project from the page, or forget it, and turn keeping
        the files the same on or off. Each is written into .tex-mcp-web.yaml, so the file
        stays the one place that says them. A project named
        here must be on overleaf.com (or this machine): the reviewer's cookie goes to it."""
        path = self.config.config_path
        if path is None:
            return web.json_response({"error": "this paper has no .tex-mcp-web.yaml to save the setting in"}, status=409)
        try:
            body = await request.json()
            if not isinstance(body, dict):
                raise ValueError("send {project, sync}")
            changes: dict[str, Any] = {}
            if "project" in body:
                changes["overleaf"] = overleaf.config_link(body["project"]) if body["project"] else None
            project = changes["overleaf"] if "overleaf" in changes else self.config.overleaf
            if "sync" in body:
                if not isinstance(body["sync"], bool):
                    raise ValueError("sync must be true or false")
                if body["sync"] and project is None:
                    raise ValueError("connect a project first")
                if body["sync"] and (misplaced := await self._overleaf_live_misplaced()):
                    raise ValueError(misplaced)
                changes["overleaf_sync"] = body["sync"] or None
            if project is None:          # no project: nothing may send to one
                changes.update(overleaf=None, overleaf_sync=None)
        except ValueError as error:
            return web.json_response({"error": str(error)}, status=400)
        try:
            _set_config_keys(path, changes)
            await self.apply_config()
        except (OSError, TypeError, ValueError, yaml.YAMLError) as error:
            return web.json_response({"error": f"could not save {path.name}: {error}"}, status=500)
        return web.json_response(await self._overleaf_status())

    async def _handle_overleaf_cookie(self, request: web.Request) -> web.Response:
        """Keep the reviewer's Overleaf session cookie, or forget it. Kept in their own
        config folder, so it serves every paper they open."""
        if request.method == "DELETE":
            overleaf.forget_cookie()
        else:
            try:
                body = await request.json()
                overleaf.save_cookie(str((body or {}).get("cookie", "")))
            except (ValueError, AttributeError) as error:
                return web.json_response({"error": str(error) or "paste the cookie's value"}, status=400)
        await self._sync_overleaf_live(restart=True)
        return web.json_response(await self._overleaf_status())

    def _overleaf_apart(self) -> list[str]:
        """The files kept the same both ways that are not the same as on Overleaf now."""
        if self.overleaf_sync is None:
            return []
        uploads = self.overleaf_sync.uploads
        return sorted([doc.path for doc in self.overleaf_sync.docs.values()
                       if doc.status not in ("synced", "unsupported") or doc.pending or doc.inflight is not None]
                      + (uploads.paths("get", "send", "differs") if uploads is not None else []))

    def _overleaf_in_step(self) -> bool:
        """Files are kept the same both ways, and every one is the same as on Overleaf."""
        return self.overleaf_sync is not None and bool(self.overleaf_sync.docs) and not self._overleaf_apart()

    async def _handle_overleaf_comments(self, request: web.Request) -> web.Response:
        """Bring in the comments of the project the config names, read from Overleaf with
        the reviewer's cookie. A folder whose files are kept the same both ways takes them
        only with every file in step, and otherwise a git clone only at the commit Overleaf
        is at: a thread is on words, and only the same text puts it exactly where Overleaf
        has it."""
        if not self.config.overleaf:
            return web.json_response(
                {"error": "set overleaf: <project link> in .tex-mcp-web.yaml"}, status=409)
        cookie = overleaf.read_cookie()
        if cookie is None:
            return web.json_response({"error": "paste your Overleaf session cookie first"}, status=401)
        link = await self._overleaf_git_link() if self.overleaf_sync is None else None
        if link is not None:
            async with self._overleaf_git:
                try:
                    now = await self._read_overleaf_git(link)
                except overleaf_git.GitError as error:
                    return web.json_response({"error": str(error)}, status=409)
            # Commits that change no file leave the comments on the text Overleaf has.
            if now["apart"]:
                count = now["behind"] or now["ahead"]
                commits = f"{count} commit{'' if count == 1 else 's'}"
                return web.json_response({"error": f"This folder is {commits} behind Overleaf. Press git pull first."
                                          if now["behind"] else f"This folder is {commits} ahead of Overleaf. "
                                          "Press commit & push first, so comments match the text on Overleaf."}, status=409)
        elif self.overleaf_sync is not None:
            # Files kept the same both ways stand in for the commit: every one in step first.
            apart = self._overleaf_apart()
            if apart:
                return web.json_response({"error": f"Out of sync with Overleaf: {', '.join(apart)}. "
                                                   "Wait for sync or choose a version first."}, status=409)
        elif self.overleaf_hand is not None:
            # Files brought together by hand stand in for the commit: nothing left to Get or
            # Send, read afresh as a git clone reads Overleaf's branch.
            try:
                now = await self._read_overleaf_hand(self.overleaf_hand.read)
            except NotConnected as error:
                return web.json_response({"error": str(error)}, status=409)
            except (ConnectionError, asyncio.TimeoutError):
                return web.json_response({"error": "The connection to Overleaf closed before it answered. "
                                                   "Try again."}, status=502)
            if now["get"] or now["choose"]:
                return web.json_response({"error": f"Overleaf has new edits to "
                                                   f"{', '.join(now['get'] + now['choose'])}. Press Get first."}, status=409)
            if now["send"]:
                return web.json_response({"error": f"Edits here are not on Overleaf yet: {', '.join(now['send'])}. "
                                                   "Press Send first, so comments match the text on Overleaf."},
                                         status=409)
        try:
            async with self._overleaf_import:
                data = await overleaf.fetch_export(self.config.overleaf, cookie)
                await self._take_tracked(data)
                return web.json_response(await self._bring_in_overleaf(data, new=True))
        except overleaf.SignedOut as error:
            return web.json_response({"error": f"{error} (the cookie has expired or is wrong)"}, status=401)
        except overleaf.OverleafError as error:
            return web.json_response({"error": str(error)}, status=502)

    def _overleaf_ledger(self) -> dict[str, dict[str, Any]]:
        return overleaf.ledger(self.watch_dir)

    def _save_overleaf_ledger(self, ledger: dict[str, dict[str, Any]]) -> None:
        path = overleaf.ledger_path(self.watch_dir)
        path.parent.mkdir(parents=True, exist_ok=True)
        # Written whole and then put in place: the agent's processes read it meanwhile.
        staging = path.with_name(path.name + ".new")
        staging.write_text(json.dumps(ledger, indent=1), encoding="utf-8")
        shared_file.replace(staging, path)

    async def _overleaf_lacks(self, checks: list[dict[str, str]]) -> tuple[str | None, str]:
        """Whether the words a new thread's draft describes are on Overleaf: why not, or None
        with the commit Overleaf's branch is at ("" for a folder that does not follow it by
        git). Files kept the same with Overleaf say what it holds; otherwise a git clone
        reads Overleaf's branch afresh."""
        link = await self._overleaf_git_link() if self.overleaf_sync is None else None
        if link is not None:
            async with self._overleaf_git:
                try:
                    now = await self._read_overleaf_git(link)
                    for check in checks:
                        if not await overleaf_git.holds(link, now["branch"], check["file"], check["text"]):
                            committed = await overleaf_git.holds(link, "HEAD", check["file"], check["text"])
                            gone = None if committed else self._changed_since_drafted(check)
                            return gone or (f"The edit to {check['file']} this reply describes is "
                                            + ("committed but not on Overleaf." if committed else "not committed.")
                                            + " Press commit & push first."), ""
                except overleaf_git.GitError as error:
                    return f"Overleaf's branch could not be read: {error}", ""
            return None, now["there"]
        if self.overleaf_hand is not None:
            for check in checks:
                try:
                    there = await self.overleaf_hand.text_of(check["file"])
                except (ConnectionError, asyncio.TimeoutError):
                    there = None
                if there is None or check["text"] not in there:
                    return (self._changed_since_drafted(check)
                            or f"The edit to {check['file']} this reply describes is not on Overleaf. Press Send first."), ""
            return None, ""
        for check in checks:
            doc = next((doc for doc in self.overleaf_sync.docs.values() if doc.path == check["file"]), None) \
                if self.overleaf_sync is not None else None
            if doc is None or doc.status != "synced" or check["text"] not in doc.server:
                return (self._changed_since_drafted(check)
                        or f"The edit to {check['file']} this reply describes is not on Overleaf"
                        + ("." if self.overleaf_sync is not None else ", and this folder does not sync with "
                           "Overleaf: it is not a git clone of the project, and live sync is off."),
                        "")
        return None, ""

    async def _overleaf_differs(self, files: list[str]) -> tuple[list[str], str]:
        """Which of *files* are not the same here as on Overleaf, with the commit Overleaf's
        branch is at ("" for a folder that does not follow it by git). In a git clone a file
        is the same when the folder has it as Overleaf's branch, read afresh, does, so with
        nothing to commit or git push and nothing to git pull. Files kept the same live say
        what Overleaf holds, and by hand Overleaf's own text is read."""
        link = await self._overleaf_git_link() if self.overleaf_sync is None else None
        if link is not None:
            async with self._overleaf_git:
                now = await self._read_overleaf_git(link)
                return [file for file in files if not await overleaf_git.same(link, now["branch"], file)], now["there"]
        if self.overleaf_sync is not None:
            docs = {doc.path: doc for doc in self.overleaf_sync.docs.values()}
            return [file for file in files if file not in docs or docs[file].status != "synced"
                    or docs[file].server != self._text_here(file)], ""
        if self.overleaf_hand is None:
            return list(files), ""
        apart = []
        for file in files:
            try:
                there = await self.overleaf_hand.text_of(file)
            except (ConnectionError, asyncio.TimeoutError):
                there = None
            if there is None or there != self._text_here(file):
                apart.append(file)
        return apart, ""

    def _text_here(self, file: str) -> str | None:
        path = self.watch_dir / file
        return path.read_text(encoding="utf-8") if path.is_file() else None

    def _changed_since_drafted(self, check: dict[str, str]) -> str | None:
        """Why a reply cannot go when the file here no longer holds the words it describes:
        they changed after the draft was written, so the reply may not say what they hold.
        None while the file holds them."""
        path = self.watch_dir / check["file"]
        if path.is_file() and check["text"] in path.read_text(encoding="utf-8"):
            return None
        return (f"The lines of {check['file']} this reply describes changed after it was drafted. "
                "Ask the agent to draft it again.")

    async def _send_to_overleaf(self, cid: str, reply: str,
                                anyway: bool) -> tuple[web.Response | None, str, OverleafDraft | None]:
        """Send the reviewer's reply to the Overleaf thread a comment came from, or open the
        thread a comment with no entries was drafted as, before anything changes here, so
        that what Overleaf does not take is not shown as said. Nothing goes while a range the
        draft describes is not found here (stale), since its lines cannot be named. A new thread goes once the
        words its draft describes are on Overleaf. A reply whose draft names files not the
        same here as on Overleaf goes only *anyway*, since it may describe an edit Overleaf
        does not have yet: the refusal names those files. Answers a refusal, or None with
        the commit Overleaf's branch was at and the draft the reply came from, if any: the
        agent may write another while the reply goes. Readings wait meanwhile: one begun
        before this would bring the reply in again as someone else's."""
        if (refused := self._no_overleaf_here()) is not None:
            return refused, "", None
        cookie = overleaf.read_cookie()
        if cookie is None:
            return web.json_response({"error": "paste your Overleaf session cookie first"}, status=401), "", None
        comment = self.comments.get(cid)
        draft = comment.overleaf_draft if comment is not None else None
        checks = draft.checks if draft is not None else []
        lost = next((r.source.file for r in draft.ranges if r.stale), None) if draft is not None else None
        if lost is not None:
            return web.json_response({"error": f"The lines of {lost} this reply describes are not found here any "
                                               "more. Ask the agent to draft it again."}, status=409), "", None
        async with self._overleaf_import:
            ledger = self._overleaf_ledger()
            thread = next((key for key, known in ledger.items() if known["comment"] == cid), None)
            # A thread drafted for Overleaf, or started for it by the reviewer, not yet opened
            # there, opens with what is sent, whatever was said about it here.
            opening = thread is None and comment is not None and (comment.overleaf_draft is not None
                                                                   or comment.for_overleaf)
            if thread is None and not opening:
                return web.json_response({"error": "this comment did not come from Overleaf"}, status=409), "", None
            if not self.config.overleaf:
                return web.json_response({"error": "set overleaf: <project link> in .tex-mcp-web.yaml first"}, status=409), "", None
            try:
                if opening:
                    lacking, commit = await self._overleaf_lacks(checks)
                else:
                    apart, commit = await self._overleaf_differs(sorted({check["file"] for check in checks}))
                    lacking = None if anyway or not apart else (
                        f"{', '.join(apart)} {'is' if len(apart) == 1 else 'are'} not the same here as on "
                        "Overleaf, so this reply may describe an edit Overleaf does not have yet.")
            except overleaf_git.GitError as error:
                lacking, apart = f"Overleaf's branch could not be read: {error}", []
            except NotConnected as error:
                lacking, apart = str(error), []
            if lacking is not None:
                return web.json_response({"error": lacking, "apart": [] if opening else apart}, status=409), "", None
            try:
                if opening:
                    refused, thread, draft = await self._open_on_overleaf(comment, reply, cookie)
                    if refused is not None:
                        return web.json_response({"error": refused}, status=409), "", None
                    ledger[thread] = {"comment": cid, "entries": {}}
                else:
                    await overleaf.post_reply(self.config.overleaf, cookie, thread, reply)
            except overleaf.SignedOut as error:
                return web.json_response({"error": f"{error} (the cookie has expired or is wrong)"}, status=401), "", None
            except overleaf.OverleafError as error:
                return web.json_response({"error": str(error)}, status=502), "", None
            except (ConnectionError, asyncio.TimeoutError):
                return web.json_response({"error": "The connection to Overleaf closed before it answered. "
                                                   "Send again."}, status=502), "", None
            ledger[thread].setdefault("sent", []).append(reply)
            self._save_overleaf_ledger(ledger)
        return None, commit, draft

    async def _open_on_overleaf(self, comment: Comment, text: str,
                                cookie: tuple[str, str]) -> tuple[str | None, str, OverleafDraft | None]:
        """Open on Overleaf the thread a comment was drafted as: on the lines it sits on here,
        found in Overleaf's file nearest the line they are on here, with *text* as its first
        message. Its id is kept with the draft first, so a send that stops halfway finishes
        that thread when sent again. Why not, or None, with the thread's id and the draft it
        opens with."""
        source = comment.resolved_source
        words = None if comment.stale else read_anchored_source(self.watch_dir, comment)
        if source is None or not words or not words.strip():
            return "The lines this thread is on are not in the file here any more.", "", None
        if self.overleaf_live is None:
            return "The page is not connected to Overleaf right now. Send again in a moment.", "", None
        # A first message the reviewer wrote with no draft from the agent is kept as the draft,
        # where the thread's id goes before anything is sent.
        if comment.overleaf_draft is None:
            comment = self.comments.draft_overleaf(comment.id, comment.updated, OverleafDraft(text, mine=True), {})
        thread = comment.overleaf_draft.thread or overleaf.new_thread_id()
        if comment.overleaf_draft.thread is None:
            self.comments.name_overleaf_thread(comment.id, thread)
        refused = await self.overleaf_live.comment(
            source.file, words, source.line_start, thread,
            lambda: overleaf.open_thread(self.config.overleaf, cookie, thread, text))
        return refused, thread, comment.overleaf_draft

    async def _bring_in_overleaf(self, data: dict[str, Any], deleted: Iterable[str] = (), *,
                                 new: bool) -> dict[str, int]:
        """Overleaf's threads, kept here as Overleaf has them. A thread here follows its thread
        there: new messages come in with the name Overleaf gives their writer, a message
        deleted or reworded there is deleted or reworded here, it is open or resolved as it
        is there, and it sits where Overleaf has it (see _place_overleaf_comment). A thread
        deleted there is deleted here, and one
        deleted here comes back. Entries written here stay in their thread. A thread not yet
        here comes in only when *new* says so, the reviewer having asked or every file kept
        the same both ways being in step: otherwise it is counted as waiting. A reply the reviewer sent from here is known by its words, once,
        since Overleaf does not say which message it made. The ledger is written however this
        ends, so what did come in does not come in again."""
        ledger = self._overleaf_ledger()
        for follower in (self.overleaf_sync, self.overleaf_hand):
            if follower is not None:
                follower.resolved_threads = {str(key) for key, thread in data["threads"].items()
                                             if isinstance(thread, dict) and thread.get("resolved")}
        counts = {"added": 0, "replies": 0, "resolved": 0, "unplaced": 0}
        waiting: set[str] = set()
        was_waiting = self._overleaf_waiting

        def said(message: dict[str, Any]) -> str:
            return str(message.get("content", "")).strip()

        def by(message: dict[str, Any]) -> str:
            return (message.get("user") or {}).get("name") or "someone"

        def keys(messages: list[dict[str, Any]]) -> list[str]:
            return [str(message.get("id") or f"#{index}") for index, message in enumerate(messages)]

        def entries_of(comment: Comment, known: dict[str, Any], current: list[str],
                       messages: list[dict[str, Any]]) -> dict[str, str]:
            """Overleaf's messages and the entries here holding them, by message. A ledger
            written before it kept this finds the messages it had seen by their words; one
            not found is still known, with no entry, so it does not come in twice."""
            if "entries" in known:
                return known["entries"]
            found: dict[str, str] = {}
            seen = set(known.get("seen", current[:known.get("messages", 0)]))
            for key, message in zip(current, messages):
                if key not in seen:
                    continue
                words = said(message)
                # Such a ledger is older than entries carrying a name, when a message brought
                # in began with its writer's name.
                held = next((entry for entry in comment.thread if entry.author == "human"
                             and entry.id not in found.values()
                             and entry.text in (f"[Overleaf · {by(message)}] {words}", words)), None)
                found[key] = held.id if held is not None else ""
            return found

        async def update(entry: dict[str, Any], thread: dict[str, Any], messages: list[dict[str, Any]],
                         known: dict[str, Any], comment: Comment) -> None:
            await self._place_overleaf_comment(comment, known, entry)
            comment = self.comments.get(comment.id) or comment
            self._rehighlight_on_overleaf(comment, entry)
            current = keys(messages)
            held = entries_of(comment, known, current, messages)
            sent = known.get("sent", [])
            changed = False
            # Deleted there, deleted here; the thread's opening goes only with the thread.
            for key in [key for key in held if key not in current]:
                entry_id = held.pop(key)
                if entry_id and comment.thread[0].id != entry_id:
                    comment = self.comments.remove_entry(comment.id, entry_id)
                    changed = True
            for key, message in zip(current, messages):
                words = said(message)
                if key in held:
                    entry = next((entry for entry in comment.thread if entry.id == held[key]), None)
                    if entry is not None and (entry.text, entry.name) != (words, by(message)):
                        comment = self.comments.rewrite_entry(comment.id, entry.id, words, by(message))
                        changed = True
                    continue
                if words in sent:
                    sent.remove(words)
                    entry = next((entry for entry in comment.thread if entry.overleaf is not None
                                  and entry.text == words and entry.id not in held.values()), None)
                    held[key] = entry.id if entry is not None else ""
                    # Overleaf names who sent it, which this page did not know.
                    if entry is not None:
                        comment = self.comments.rewrite_entry(comment.id, entry.id, words, by(message))
                        changed = True
                    continue
                comment = self.comments.reply(comment.id, said(message), "human", name=by(message))
                held[key] = comment.thread[-1].id
                counts["replies"] += 1
                changed = True
                # A hidden thread shows again when someone else writes in it, so their message
                # is not missed. The reviewer's name is known while the page is in the project;
                # until then any new message shows it.
                if comment.hidden is not None and by(message) != (self.overleaf_live.me if self.overleaf_live else ""):
                    comment = self.comments.set_hidden(comment.id, False)
            known["entries"] = held
            known.pop("seen", None)
            known.pop("messages", None)
            closed = bool(thread.get("resolved"))
            if closed and comment.status != "resolved":
                comment = self.comments.resolve(comment.id, summary="", author="human")
                changed = True
            elif not closed and comment.status != "open":
                comment = self.comments.reopen(comment.id)
                changed = True
            if changed:
                await self.broadcast({"type": "comment_updated", "comment": _comment_to_dict(comment)})

        try:
            for entry in data["comments"]:
                if not isinstance(entry, dict):
                    continue
                thread_id = str(entry.get("thread_id", ""))
                thread = data["threads"].get(thread_id)
                if not isinstance(thread, dict):
                    continue
                messages = [m for m in thread.get("messages") or []
                            if isinstance(m, dict) and str(m.get("content", "")).strip()]
                if not messages:
                    continue
                if thread_id in ledger:
                    comment = self.comments.get(ledger[thread_id]["comment"])
                    if comment is not None:
                        await update(entry, thread, messages, ledger[thread_id], comment)
                        continue
                    # Deleted here while Overleaf has it: it comes back as Overleaf has it.
                    del ledger[thread_id]
                if thread.get("resolved"):
                    counts["resolved"] += 1
                    continue
                if not new:
                    waiting.add(thread_id)
                    continue
                anchor, resolved, selector, where, _ = self._overleaf_anchor(entry)
                counts["unplaced"] += where is not None
                comment = self.comments.add(anchor=anchor, text=said(messages[0]), author="human",
                                            resolved_source=resolved, source_selector=selector,
                                            base_text=self._base_text(anchor, resolved), name=by(messages[0]))
                current = keys(messages)
                held = {current[0]: comment.thread[0].id}
                for key, message in zip(current[1:], messages[1:]):
                    comment = self.comments.reply(comment.id, said(message), "human", name=by(message))
                    held[key] = comment.thread[-1].id
                ledger[thread_id] = {"comment": comment.id, "entries": held}
                if where is not None:
                    ledger[thread_id]["place"] = _overleaf_place(entry)
                counts["added"] += 1
                await self.broadcast({"type": "comment_added", "comment": _comment_to_dict(comment)})
            # A thread Overleaf no longer has was deleted there, whether or not a page was
            # open to hear it go, and goes here too. A reading with no threads at all says
            # nothing either way.
            on_overleaf = set(data["threads"]) | {str(entry.get("thread_id", "")) for entry in data["comments"]
                                                  if isinstance(entry, dict)}
            gone = set(deleted) | ({key for key in ledger if key not in on_overleaf} if data["threads"] else set())
            for thread_id in gone:
                known = ledger.pop(thread_id, None)
                if known is not None and self.comments.delete(known["comment"]):
                    await self.broadcast({"type": "comment_deleted", "id": known["comment"]})
        finally:
            self._save_overleaf_ledger(ledger)
            self._overleaf_waiting = len(waiting)
        if self._overleaf_waiting != was_waiting:
            await self.broadcast({"type": "overleaf_waiting", "count": self._overleaf_waiting})
        return counts

    def _rehighlight_on_overleaf(self, comment: Comment, entry: dict[str, Any]) -> None:
        """A thread Overleaf keeps on no words, its words having been deleted there, is put
        back on the words it has here: here it keeps a place, there its highlight is gone.
        Overleaf moves a thread it already has onto the words a comment edit names. Once for
        the same words, and after this reading, since the edit goes through the sync."""
        thread = str(entry.get("thread_id", ""))
        sent = self._overleaf_rehighlighted
        if str(entry.get("anchored_text") or "").strip():
            sent.pop(thread, None)
            return
        live, source = self.overleaf_live, comment.resolved_source
        if live is None or source is None or comment.status != "open" or not thread:
            return
        words = (read_anchored_source(self.watch_dir, comment) or "").strip()
        if not words or sent.get(thread) == words:
            return
        sent[thread] = words

        async def nothing() -> None:
            return None

        async def put() -> None:
            try:
                refused = await live.comment(source.file, words, source.line_start, thread, nothing)
            except Exception as error:      # a lost connection: the next reading tries again
                refused = str(error)
            if refused is not None:
                sent.pop(thread, None)
                logger.info("Overleaf thread %s not put back on its words: %s", thread, refused)

        task = asyncio.get_running_loop().create_task(put())
        self._overleaf_rehighlight_tasks.add(task)
        task.add_done_callback(self._overleaf_rehighlight_tasks.discard)

    async def _place_overleaf_comment(self, comment: Comment, known: dict[str, Any], entry: dict[str, Any]) -> None:
        """Keep an open comment from Overleaf where Overleaf has it. One on words here moves
        only to where Overleaf puts it exactly, in a file holding Overleaf's text: elsewhere
        this file's own edits keep it on its words. One whose words were not in the file
        when it came in tries again, the ledger keeping where it is on Overleaf until then."""
        if comment.status != "open":
            known.pop("place", None)
            return
        anchor, resolved, selector, where, exact = self._overleaf_anchor(entry)
        if comment.anchor.kind != "paper":
            known.pop("place", None)
            if exact and anchor.to_dict() != comment.anchor.to_dict():
                moved = self.comments.place(comment.id, anchor, resolved, selector, self._base_text(anchor, resolved))
                await self.broadcast({"type": "comment_updated", "comment": _comment_to_dict(moved)})
            return
        if where is not None:
            known["place"] = _overleaf_place(entry)
            return
        known.pop("place", None)
        placed = self.comments.place(comment.id, anchor, resolved, selector, self._base_text(anchor, resolved))
        await self.broadcast({"type": "comment_updated", "comment": _comment_to_dict(placed)})

    async def _place_overleaf_comments_in(self, relative: str) -> None:
        """A file changed: comments from Overleaf waiting for words in it look again. Most
        changes have none waiting, and those do not wait for a reading or a send to finish."""
        def waits(known: dict[str, Any]) -> bool:
            return str((known.get("place") or {}).get("pathname", "")).lstrip("/") == relative

        if not any(waits(known) for known in self._overleaf_ledger().values()):
            return
        async with self._overleaf_import:
            ledger = self._overleaf_ledger()
            waiting = [known for known in ledger.values() if waits(known)]
            if not waiting:
                return
            for known in waiting:
                comment = self.comments.get(known["comment"])
                if comment is None:
                    known.pop("place")
                else:
                    await self._place_overleaf_comment(comment, known, known["place"])
            self._save_overleaf_ledger(ledger)

    def _overleaf_anchor(self, entry: dict[str, Any]) -> tuple[Any, Any, Any, str | None, bool]:
        """Where an Overleaf comment sits here, and whether that is exact. A file whose text
        has the hash Overleaf's has holds the same text, so the comment goes where Overleaf
        has it, character for character. Otherwise it goes on its words in the file, the
        occurrence nearest the line Overleaf gives, and a comment on no words takes that
        whole line. Words not in the file put it on the paper, with the place it has on
        Overleaf: the line by number may hold other words here."""
        path = str(entry.get("pathname") or "").lstrip("/")
        line = entry.get("line") if isinstance(entry.get("line"), int) else None
        where = f"{path}:{line}" if line else path or "an unknown place"
        words = str(entry.get("anchored_text") or "")
        try:
            file = self._resolve_source_path(path)
            text = file.read_text(encoding="utf-8")
        except (web.HTTPException, OSError, UnicodeError):
            return PaperAnchor(), None, None, where, False
        relative = file.relative_to(self.watch_dir.resolve()).as_posix()
        lines = text.split("\n")

        def place(offset: int) -> tuple[int, int]:
            before = text[:offset]
            return before.count("\n") + 1, len(before.rsplit("\n", 1)[-1].encode("utf-16-le")) // 2

        offset = entry.get("offset")
        exact = (bool(words) and isinstance(offset, int)
                 and entry.get("text_sha") == hashlib.sha256(text.encode("utf-8")).hexdigest()
                 and text[offset:offset + len(words)] == words)
        found = [match.start() for match in re.finditer(re.escape(words), text)] if words.strip() else []
        if exact or found:
            start = offset if exact else min(found, key=lambda at: abs(place(at)[0] - (line or 1)))
            (line_start, column_start), (line_end, column_end) = place(start), place(start + len(words))
            anchor = SourceRangeAnchor(file=relative, line_start=line_start, line_end=line_end,
                                       column_start=column_start, column_end=column_end)
        elif not words.strip() and line and 1 <= line <= len(lines):
            anchor = SourceRangeAnchor(file=relative, line_start=line, line_end=line)
        else:
            return PaperAnchor(), None, None, where, False
        resolved, selector = self._resolve_anchor(anchor)
        if selector is None:
            return PaperAnchor(), None, None, where, False
        return anchor, resolved, selector, None, exact

    # ----- static / PDF -----

    @staticmethod
    def static_tag() -> str:
        """The state of all the files the page loads, by name, time and size, as one path
        segment: another as soon as any of them changes, comes or goes.

        It rides in the path rather than in a query: a browser that had the stylesheet
        kept serving it from its cache across restarts, and a query bumped by hand was
        bumped for one file and forgotten for another. A browser keeps what it got under
        this tag for good, so a file put back to an older time must move it too.
        """
        files = []
        for folder, _, names in os.walk(STATIC_DIR):
            for name in names:
                state = os.stat(os.path.join(folder, name))
                files.append((folder, name, state.st_mtime_ns, state.st_size))
        return f"v{int(hashlib.sha256(repr(sorted(files)).encode()).hexdigest()[:12], 16)}"

    async def _handle_root(self, request: web.Request) -> web.Response:
        # The page names every address from where it is, so a proxy may show it under a path of its own.
        tag = self.static_tag()
        page = (STATIC_DIR / "index.html").read_text(encoding="utf-8").replace('"static/', f'"static/{tag}/')
        head = await asyncio.to_thread(module_links, STATIC_DIR, tag, "viewer.js", PDF_ENGINE)
        if self.PAGE_WAITS:
            head += f"<script>window.texMcpWaits = {json.dumps(self.PAGE_WAITS)};</script>\n"
        # The PDF and the viewer's engine are most of what the page waits for, so they come while the
        # scripts still load. Only Chrome and the browsers made from it are told: Safari, and every
        # browser of an iPad, does not use what a link fetched so and fetches it a second time.
        if "Chrome/" in request.headers.get("User-Agent", ""):
            ahead = [f"static/{tag}/embedpdf/pdfium.wasm"]
            if self.pdf_digest is not None:
                ahead.append(f"pdf?v={self.pdf_digest}")
            head += "".join(f'<link rel="preload" as="fetch" crossorigin href="{address}">\n' for address in ahead)
        return web.Response(text=page.replace("</head>", f"{head}</head>", 1),
                            content_type="text/html", charset="utf-8",
                            headers={"Cache-Control": "no-store"})

    async def _handle_static(self, request: web.Request) -> web.StreamResponse:
        # The tag names a moment rather than a directory: the file beneath it is the one
        # in the static directory, whatever tag was asked for.
        asked = request.match_info["name"]
        target = (STATIC_DIR / re.sub(r"^v\d+/", "", asked)).resolve()
        if not target.is_relative_to(STATIC_DIR.resolve()) or not target.is_file():
            raise web.HTTPNotFound()
        # Under the tag of the files as they are now, the browser need not ask again. A page
        # loaded before an update asks under the old tag, and gets a file that is not the tag's.
        kept = asked.startswith(self.static_tag() + "/")
        headers = {"Cache-Control": "private, max-age=31536000, immutable" if kept else "no-cache"}
        kind = COMPRESSED.get(target.suffix)
        if kind is None or "gzip" not in request.headers.get("Accept-Encoding", ""):
            return web.FileResponse(target, headers=headers)
        state = target.stat()
        etag = f"{state.st_mtime_ns:x}-{state.st_size:x}-gzip"
        headers |= {"ETag": f'"{etag}"', "Vary": "Accept-Encoding"}
        if any(known.value == etag for known in request.if_none_match or ()):
            return web.Response(status=304, headers=headers)
        body = await asyncio.to_thread(_gzipped, target, etag)
        return web.Response(body=body, content_type=kind, headers={**headers, "Content-Encoding": "gzip"})

    def _pdf_response(self, headers: dict[str, str]) -> web.StreamResponse:
        """The PDF that pdf_digest names: an earlier build's, from the bytes kept of it, or
        the last build's file."""
        if self._earlier_pdf is not None:
            return web.Response(body=self._earlier_pdf, content_type="application/pdf", headers=headers)
        if self.last_result is None or self.last_result.output_file is None:
            return web.json_response({"error": "no PDF available"}, status=404)
        return web.FileResponse(self.last_result.output_file, headers=headers)

    async def _handle_pdf(self, request: web.Request) -> web.StreamResponse:
        # The browser keeps the PDF and asks whether the file is still the same, by its time and
        # size, so a page opened again does not wait for megabytes it has. It asks each time: a
        # build writes over the file, so the digest in the address may be another PDF's by then.
        headers = {"Cache-Control": "private, no-cache"}
        # A page fetching the PDF just built is not given the earlier one, which stands until the
        # server has read the new one.
        if self._earlier_pdf is not None and self._built_digest and request.query.get("v") == self._built_digest:
            return web.FileResponse(self.last_result.output_file, headers=headers)
        return self._pdf_response(headers)

    async def _handle_pdf_download(self, request: web.Request) -> web.StreamResponse:
        """The PDF as a file to keep, named as Overleaf names it: after the project, with
        every character but a letter or a digit turned to _. A paper without an Overleaf
        project keeps the PDF's own name."""
        from urllib.parse import quote

        project = self.overleaf_live.project_name if self.overleaf_live is not None else ""
        name = ("".join(c if c.isalpha() or c.isdecimal() else "_" for c in project) + ".pdf"
                if project else output_pdf(self.main_file, self.watch_dir).name)
        plain = "".join(c if c.isascii() and c.isprintable() and c not in '"\\' else "_" for c in name)
        return self._pdf_response({
            "Cache-Control": "no-store",
            "Content-Disposition": f"attachment; filename=\"{plain}\"; filename*=UTF-8''{quote(name, safe='')}"})

    # ----- API: paper / compile -----

    async def _handle_paper(self, request: web.Request) -> web.Response:
        if self.structure is None:
            self.structure = parse_structure(self.watch_dir, self.main_file)

        return web.json_response(
            {
                # Which config file this server runs from: peers sharing the port compare it.
                "config_path": (str(self.config.config_path.resolve())
                                if self.config.config_path is not None else None),
                "main_file": self.config.main,
                "watch_dir": str(self.watch_dir),
                "compiling": self.compiling,
                "last_compile": _result_to_dict(self.last_result),
                "pdf_digest": self.pdf_digest,
                "translation_language": self.config.translation_language,
                **structure_to_dict(self.structure, self.watch_dir),
                "comments": self._comment_summary(),
            }
        )

    def _resolve_source_path(self, raw_path: str | None) -> Path:
        """Resolve an existing editable source file inside the configured paper."""
        if not raw_path:
            raise web.HTTPBadRequest(text="path is required")
        relative = Path(raw_path)
        if relative.is_absolute() or ".." in relative.parts:
            raise web.HTTPBadRequest(text="path must be relative to the paper")
        try:
            path = (self.watch_dir / relative).resolve(strict=True)
            path.relative_to(self.watch_dir.resolve())
        except FileNotFoundError as error:
            raise web.HTTPNotFound(text=f"source not found: {raw_path}") from error
        except (OSError, ValueError) as error:
            raise web.HTTPForbidden(text="source must stay inside the paper") from error
        if not path.is_file():
            raise web.HTTPNotFound(text=f"source not found: {raw_path}")
        if not is_watched_source(
            path,
            self.watch_dir,
            self.config.watch,
            self.config.ignore,
        ):
            raise web.HTTPForbidden(text="source is not included by the watch rules")
        return path

    @staticmethod
    def _read_source(path: Path) -> tuple[str, str]:
        data = path.read_bytes()
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as error:
            raise web.HTTPUnsupportedMediaType(
                text="source must be UTF-8 text"
            ) from error
        return text, hashlib.sha256(data).hexdigest()

    @staticmethod
    def _replace_source(path: Path, encoded: bytes) -> None:
        """Atomically replace one source file while preserving its mode."""
        mode = stat.S_IMODE(path.stat().st_mode)
        staging: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                "wb",
                dir=path.parent,
                prefix=f".{path.name}-",
                suffix=".tmp",
                delete=False,
            ) as handle:
                handle.write(encoded)
                staging = Path(handle.name)
            staging.chmod(mode)
            # TeX and the agent's tools read the sources meanwhile.
            shared_file.replace(staging, path)
        finally:
            if staging is not None:
                with contextlib.suppress(FileNotFoundError):
                    staging.unlink()

    def _source_files(self) -> list[str]:
        """The editable sources, relative to the paper, as the watch rules pick them."""
        files: list[str] = []
        for path in self.watch_dir.rglob("*"):
            try:
                resolved = path.resolve(strict=True)
                relative = resolved.relative_to(self.watch_dir.resolve()).as_posix()
            except (FileNotFoundError, OSError, ValueError):
                continue
            if resolved.is_file() and is_watched_source(
                resolved,
                self.watch_dir,
                self.config.watch,
                self.config.ignore,
            ):
                files.append(relative)
        return sorted(set(files))

    async def _handle_sources(self, request: web.Request) -> web.Response:
        return web.json_response({"main_file": self.config.main, "files": self._source_files()})

    GRAPHICS = (".pdf", ".png", ".jpg", ".jpeg", ".eps", ".svg")

    def _completions(self) -> dict:
        """What the source editor offers: labels, bib entries, defined commands and
        environments from the sources, and the files \\input and \\includegraphics take.
        Picture paths are relative to the main file's folder, as LaTeX reads them."""
        root = self.watch_dir.resolve()
        sources = self._source_files()
        found: dict = {"labels": [], "citations": [], "commands": [], "environments": []}
        for relative in sources:
            try:
                text = (root / relative).read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            if relative.endswith(".bib"):
                found["citations"] += bib_entries(text, relative)
            elif relative.endswith(".tex"):
                found["labels"] += labels(text, relative)
                found["commands"] += defined_commands(text)
                found["environments"] += defined_environments(text)
        found["commands"] = list({c["name"]: c for c in found["commands"]}.values())
        found["environments"] = list(dict.fromkeys(found["environments"]))
        found["tex_files"] = [path for path in sources if path.endswith(".tex")]
        found["bib_files"] = [path for path in sources if path.endswith(".bib")]
        base = self.main_file.resolve().parent
        output = self.main_file.resolve().with_suffix(".pdf")
        graphics = []
        for path in sorted(root.rglob("*")):
            relative = path.relative_to(root)
            if (path.suffix.lower() not in self.GRAPHICS or path == output or not path.is_file()
                    or any(part.startswith(".") for part in relative.parts)
                    or matches_patterns(relative, root, self.config.ignore)):
                continue
            try:
                graphics.append(path.relative_to(base).as_posix())
            except ValueError:
                continue
            if len(graphics) >= 2000:
                break
        found["graphics"] = graphics
        return found

    async def _handle_completions(self, request: web.Request) -> web.Response:
        found = await asyncio.to_thread(self._completions)
        return web.json_response(found, headers={"Cache-Control": "no-store"})

    async def _handle_source(self, request: web.Request) -> web.Response:
        path = self._resolve_source_path(request.query.get("path"))
        text, revision = self._read_source(path)
        relative = path.relative_to(self.watch_dir.resolve()).as_posix()
        if self.overleaf_sync is not None and self.overleaf_sync.owns(relative):
            self._remember_source(relative, revision, text)
        return web.json_response(
            {
                "path": path.relative_to(self.watch_dir.resolve()).as_posix(),
                "text": text,
                "revision": revision,
            },
            headers={"Cache-Control": "no-store"},
        )

    async def _handle_save_source(self, request: web.Request) -> web.Response:
        path = self._resolve_source_path(request.query.get("path"))
        data, error = await self._read_json(request)
        if error is not None:
            return error
        if (
            not isinstance(data, dict)
            or not isinstance(data.get("text"), str)
            or not isinstance(data.get("revision"), str)
        ):
            return web.json_response(
                {"error": "text and revision are required"}, status=400
            )

        current_text, current_revision = self._read_source(path)
        relative = path.relative_to(self.watch_dir.resolve()).as_posix()
        text, merged = data["text"], False
        if data["revision"] != current_revision:
            # A file kept in step with Overleaf changes under the page as others type:
            # what the page changed since it opened the file goes in among their edits.
            base = self._source_texts.get(relative, {}).get(data["revision"])
            if base is None or self.overleaf_sync is None or not self.overleaf_sync.owns(relative):
                return web.json_response(
                    {"error": "source changed after it was opened", "revision": current_revision},
                    status=409,
                )
            mine, _ = overleaf_ot.transform_x(overleaf_ot.diff(base, text), overleaf_ot.diff(base, current_text))
            text, merged = overleaf_ot.apply(current_text, mine), True

        encoded = text.encode("utf-8")
        self._replace_source(path, encoded)
        revision = hashlib.sha256(encoded).hexdigest()
        if self.overleaf_sync is not None and self.overleaf_sync.owns(relative):
            self._remember_source(relative, revision, text)
            self.overleaf_sync.poke()
        self.comments.refresh_source_anchors(self.watch_dir)
        answer = {"path": relative, "revision": revision}
        if merged:
            answer["text"] = text
        return web.json_response(answer)

    def _comment_summary(self) -> dict[str, int]:
        open_comments = self.comments.list(status="open")
        return {
            "open": len(open_comments),
            "resolved": len(self.comments.list(status="resolved")),
            "archived": len(self.comments.list(status="archived")),
            "stale": sum(1 for c in open_comments if c.stale),
        }

    async def _handle_compile(self, request: web.Request) -> web.Response:
        result = await self.do_compile()
        return web.json_response(_result_to_dict(result))

    # ----- API: comments -----

    async def _handle_list_comments(self, request: web.Request) -> web.Response:
        status = request.query.get("status")
        if status not in ("open", "resolved", "archived"):
            status = None  # type: ignore[assignment]
        comments = self.comments.list(status=status)  # type: ignore[arg-type]
        # The leaf tab lists Overleaf's threads in the order the paper reads them, as
        # Overleaf's review panel does: they come in many at once, in the order Overleaf
        # hands them out, and so do the threads drafted for it. A thread on no line of the
        # paper goes last. The comments written here keep the order they were written in.
        brought = {known["comment"] for known in self._overleaf_ledger().values()}
        chains = {_relative(path, self.watch_dir): chain
                  for path, chain in reading_places(self.main_file, self.watch_dir).items()}

        def place(comment: Comment) -> tuple[Any, ...]:
            if comment.id not in brought and comment.overleaf_draft is None:
                return ()
            source = comment.resolved_source
            if source is None:
                return (2,)
            at = (source.line_start, source.column_start or 0)
            chain = chains.get(source.file)
            return (0, *chain, at) if chain is not None else (1, source.file, at)

        comments.sort(key=place)
        return web.json_response(
            {"comments": [_comment_to_dict(c) for c in comments]}
        )

    async def _handle_get_comment(self, request: web.Request) -> web.Response:
        cid = request.match_info["id"]
        c = self.comments.get(cid)
        if c is None:
            return web.json_response({"error": f"no comment {cid}"}, status=404)
        return web.json_response(_comment_to_dict(c))

    async def _handle_create_comment(self, request: web.Request) -> web.Response:
        data, err = await self._read_json(request)
        if err is not None:
            return err

        anchor_d = data.get("anchor")
        text = str(data.get("text", "")).strip()
        # A thread for Overleaf may come with its first message there, which the page sends
        # next, and then *text*, the reviewer's note for the agent, may be empty.
        draft = str(data.get("draft", "")).strip()
        if not anchor_d or not (text or draft):
            return web.json_response(
                {"error": "anchor and text are required"}, status=400
            )
        # A compile writes the PDF in place, so until it ends the file is neither the PDF
        # the selection was made on nor the next one, which the page has yet to load. The
        # reason tells the page that a new selection will do, once the build ends or now.
        if anchor_d.get("kind") in ("text_selection", "area") and self.compiling:
            return web.json_response(
                {"error": "the PDF is being rebuilt. Select again once it reloads", "reason": "rebuilding"},
                status=409,
            )
        try:
            # A box carries what its pixels show now, read from the PDF it was drawn on.
            if anchor_d.get("kind") == "area":
                if self.last_result is None or self.last_result.output_file is None:
                    return web.json_response({"error": "no PDF available"}, status=409)
                region = area_digest(self.last_result.output_file, int(anchor_d["page"]),
                                     tuple(float(value) for value in anchor_d["bbox"]))
                anchor_d = {**anchor_d, "region": region}
            anchor = anchor_from_dict(anchor_d)
            # The Sections tab names the heading it was pressed on, which tells apart headings with one title.
            near = ((str(data["heading"]["file"]), int(data["heading"]["line"]))
                    if isinstance(anchor, SectionAnchor) and "heading" in data else None)
        except (ValueError, KeyError, TypeError) as exc:
            return web.json_response(
                {"error": f"invalid comment input: {exc}"}, status=400
            )

        if isinstance(anchor, SourceRangeAnchor) and "source_revision" in data:
            _, revision = self._read_source(self._resolve_source_path(anchor.file))
            if data["source_revision"] != revision:
                return web.json_response({"error": "Source changed after this text was selected; reload and select again"}, status=409)
        if isinstance(anchor, TextSelectionAnchor):
            if not anchor.quote.strip():
                return web.json_response(
                    {"error": "text selection requires a quote"}, status=400
                )
            if self.pdf_digest is None or anchor.pdf_digest != self.pdf_digest:
                return web.json_response(
                    {"error": "the PDF changed after this text was selected", "reason": "rebuilt"}, status=409
                )
            if self.last_result is None or self.last_result.output_file is None:
                return web.json_response({"error": "no PDF available"}, status=409)
            canonical = canonicalize_pdf_selection(
                self.last_result.output_file, anchor.quote, hint=anchor.selection
            )
            if canonical is None:
                return web.json_response(
                    {"error": "selected text could not be verified in the current PDF"},
                    status=422,
                )
            anchor.quote, anchor.selection = canonical
        if isinstance(anchor, AreaAnchor):
            if self.pdf_digest is None or anchor.pdf_digest != self.pdf_digest:
                return web.json_response(
                    {"error": "the PDF changed after this area was selected", "reason": "rebuilt"}, status=409
                )

        try:
            resolved, source_selector = self._resolve_anchor(anchor, near)
        except AmbiguousSection as exc:
            return web.json_response({"error": f"{exc}. Comment from the heading in the Sections tab."}, status=409)
        if isinstance(anchor, SourceRangeAnchor) and source_selector is None:
            return web.json_response({"error": "Source selection is out of bounds"}, status=400)
        # A thread for Overleaf sits on source lines, as Overleaf puts a thread on words.
        for_overleaf = data.get("overleaf") is True
        if for_overleaf and (not self.config.overleaf or not isinstance(anchor, SourceRangeAnchor)):
            return web.json_response({"error": "a thread for Overleaf must be on source lines, in a paper with an "
                                               "Overleaf project"}, status=400)
        if draft and not for_overleaf:
            return web.json_response({"error": "a first message for Overleaf starts a thread for Overleaf"}, status=400)
        if draft:
            # The first message is kept as the thread's draft until it is sent, and the note
            # comes after it, so that sending it leaves the note waiting for the agent.
            comment = self.comments.add_overleaf_thread(
                anchor, OverleafDraft(draft, mine=True), resolved, source_selector,
                {resolved.file: self._base_text(anchor, resolved)}, for_overleaf=True)
            if text:
                comment = self.comments.reply(comment.id, text, author="human")
        else:
            comment = self.comments.add(
                anchor=anchor,
                text=text,
                author="human",
                resolved_source=resolved,
                source_selector=source_selector,
                base_text=self._base_text(anchor, resolved),
                for_overleaf=for_overleaf,
            )
        await self.broadcast({"type": "comment_added", "comment": _comment_to_dict(comment)})
        return web.json_response(_comment_to_dict(comment), status=201)

    def _base_text(self, anchor: Any, resolved: ResolvedSource | None) -> str | None:
        """The text a source-range comment's words or a section comment's heading were just
        found in, which later edits carry it from, as Overleaf carries a comment from the
        moment it is made."""
        if not isinstance(anchor, (SourceRangeAnchor, SectionAnchor)) or resolved is None:
            return None
        return self._resolve_source_path(resolved.file).read_text(encoding="utf-8")

    def _resolve_anchor(
        self, anchor: Any, near: tuple[str, int] | None = None
    ) -> tuple[ResolvedSource | None, SourceSelector | None]:
        """Resolve one new anchor and capture its exact source selector. *near* is the
        ``(file, line)`` of the heading the reviewer chose, for a section anchor."""
        from .comments import ResolveContext

        if isinstance(anchor, PaperAnchor):
            return None, None

        # A box resolves to the source of what sits at its middle, as a figure's
        # \includegraphics line does.
        if isinstance(anchor, AreaAnchor):
            if self.last_result is None or self.last_result.output_file is None:
                return None, None
            return resolve_text_selection_to_source(
                self.last_result.output_file,
                PageSelection(anchor.page, anchor.bbox, [anchor.bbox]),
                self.watch_dir,
            ), None

        if isinstance(anchor, TextSelectionAnchor):
            if self.last_result is None or self.last_result.output_file is None:
                return None, None
            resolved = resolve_text_selection_to_source(
                self.last_result.output_file,
                anchor.selection,
                self.watch_dir,
            )
            if resolved is None:
                return None, None
            selector = capture_source_selector(
                self.watch_dir / resolved.file,
                resolved.line_start,
                resolved.line_end,
            )
            return resolved, selector

        # The headings as the files hold them now, the text the comment's base records.
        if isinstance(anchor, SectionAnchor):
            return resolve_section_to_source(
                parse_structure(self.watch_dir, self.main_file), self.watch_dir,
                anchor.title, anchor.label, near), None

        ctx = ResolveContext(
            watch_dir=self.watch_dir,
            structure=self.structure,
            synctex=self.synctex_data,
        )
        resolved = anchor.resolve_source(ctx)
        if resolved is None:
            return None, None

        selector = capture_source_selector(
            self.watch_dir / resolved.file, resolved.line_start, resolved.line_end,
            column_start=resolved.column_start, column_end=resolved.column_end,
        )
        return resolved, selector

    async def _read_json(self, request: web.Request) -> tuple[dict[str, Any] | None, web.Response | None]:
        """Decode the request JSON body or return a 400 error response."""
        try:
            return await request.json(), None
        except json.JSONDecodeError:
            return None, web.json_response({"error": "invalid JSON"}, status=400)

    async def _mutate_comment(
        self,
        cid: str,
        action: Callable[[], Comment],
        acknowledge_only: bool = False,
    ) -> web.Response:
        """Run *action* (a no-arg call into the store), broadcast, return the updated comment."""
        try:
            updated = action()
        except KeyError:
            return web.json_response({"error": f"no comment {cid}"}, status=404)
        await self.broadcast({"type": "comment_updated", "comment": _comment_to_dict(updated)})
        if acknowledge_only:
            return web.json_response({"id": updated.id, "status": updated.status})
        return web.json_response(_comment_to_dict(updated))

    async def _handle_edit_comment_entry(self, request: web.Request) -> web.Response:
        cid = request.match_info["id"]
        data, err = await self._read_json(request)
        if err is not None:
            return err
        try:
            index = int(data["index"])
            text = str(data["text"])
        except (KeyError, TypeError, ValueError):
            return web.json_response({"error": "index and text are required"}, status=400)
        comment = self.comments.get(cid)
        refused = self._not_theirs(request, comment, index)
        if refused is not None:
            return refused
        if comment is not None and 0 <= index < len(comment.thread) and text.strip() and (
                comment.thread[index].name is not None or comment.thread[index].overleaf is not None):
            return await self._change_own_on_overleaf(cid, index, text.strip())
        try:
            return await self._mutate_comment(
                cid,
                lambda: self.comments.edit_entry(cid, index, text, author="human"),
            )
        except (IndexError, ValueError) as error:
            return web.json_response({"error": str(error)}, status=400)

    def _not_theirs(self, request: web.Request, comment: Comment | None, index: int) -> web.Response | None:
        """On a shared page, a 403 for a teammate changing an entry that is not theirs: one
        another account wrote, or one on Overleaf, which goes there under the owner's name."""
        if self.shared is None or comment is None or not 0 <= index < len(comment.thread):
            return None
        entry = comment.thread[index]
        owner = accounts.is_owner(request)
        # The owner keeps the entries written before the page was shared, which name no one.
        others = entry.account != request.get("account") and not (owner and entry.account is None)
        if others or (not owner and (entry.name is not None or entry.overleaf is not None)):
            return web.json_response({"error": "you can only change your own messages"}, status=403)
        return None

    async def _handle_delete_comment_entry(self, request: web.Request) -> web.Response:
        """Delete a message the reviewer wrote: one on Overleaf there and then here, and one
        written here from its thread. A thread's first message goes with its thread. What
        the agent wrote and the records of applying and rejecting stay."""
        cid = request.match_info["id"]
        data, err = await self._read_json(request)
        if err is not None:
            return err
        try:
            index = int(data["index"])
        except (KeyError, TypeError, ValueError):
            return web.json_response({"error": "index is required"}, status=400)
        comment = self.comments.get(cid)
        entry = comment.thread[index] if comment is not None and 0 <= index < len(comment.thread) else None
        if entry is None:
            return web.json_response({"error": f"no such entry in {cid}"}, status=404)
        refused = self._not_theirs(request, comment, index)
        if refused is not None:
            return refused
        if entry.name is not None or entry.overleaf is not None:
            return await self._change_own_on_overleaf(cid, index, None)
        if entry.author != "human" or entry.applied or entry.rejected:
            return web.json_response({"error": "you can only delete your own messages"}, status=409)
        if index == 0:
            self.comments.delete(cid)
            await self.broadcast({"type": "comment_deleted", "id": cid})
            return web.json_response({"deleted": cid})
        updated = self.comments.remove_entry(cid, entry.id)
        await self.broadcast({"type": "comment_updated", "comment": _comment_to_dict(updated)})
        return web.json_response(_comment_to_dict(updated))

    async def _change_own_on_overleaf(self, cid: str, index: int, text: str | None) -> web.Response:
        """Reword a message the reviewer wrote on Overleaf, sent from here or written there
        under their name, or with no *text* delete it: on Overleaf first, for everyone in the
        project, and then here, so that what Overleaf does not take is not shown as done. A
        thread's first message is deleted with its thread, as on Overleaf. A message sent a
        moment ago is not yet known by the id Overleaf gave it, so Overleaf is read first."""
        if (refused := self._no_overleaf_here()) is not None:
            return refused
        comment = self.comments.get(cid)
        entry = comment.thread[index] if comment is not None and 0 <= index < len(comment.thread) else None
        if entry is None:
            return web.json_response({"error": f"no such entry in {cid}"}, status=404)
        me = self.overleaf_live.me if self.overleaf_live is not None else ""
        if entry.overleaf is None and (entry.name is None or entry.name != me):
            return web.json_response({"error": "you can only edit your own messages on Overleaf; "
                                               "reply instead"}, status=409)
        cookie = overleaf.read_cookie()
        if cookie is None:
            return web.json_response({"error": "paste your Overleaf session cookie first"}, status=401)
        if not self.config.overleaf:
            return web.json_response({"error": "set overleaf: <project link> in .tex-mcp-web.yaml first"}, status=409)
        link, wanted = self.config.overleaf, entry.id

        def place() -> tuple[Comment | None, ThreadEntry | None, str | None, str | None]:
            comment = self.comments.get(cid)
            entry = comment.thread[index] if comment is not None and 0 <= index < len(comment.thread) else None
            thread, known = next(((key, known) for key, known in self._overleaf_ledger().items()
                                  if known["comment"] == cid), (None, {}))
            message = next((key for key, held in known.get("entries", {}).items()
                            if entry is not None and held == entry.id and not key.startswith("#")), None)
            return comment, entry, thread, message

        try:
            async with self._overleaf_import:
                comment, entry, thread, message = place()
                if comment is None or entry is None or entry.id != wanted:
                    return web.json_response({"error": "the thread has changed; try again"}, status=409)
                if thread is None:
                    return web.json_response({"error": "this comment did not come from Overleaf"}, status=409)
                if message is None:
                    await self._bring_in_overleaf(await overleaf.fetch_export(link, cookie), new=False)
                    comment, entry, thread, message = place()
                    if entry is None or entry.id != wanted or thread is None or message is None:
                        return web.json_response({"error": "Overleaf does not show this message yet. Try again in "
                                                           "a moment."}, status=409)
                first = entry.id == comment.thread[0].id
                if text is not None:
                    await overleaf.edit_message(link, cookie, thread, message, text)
                    comment = self.comments.rewrite_entry(cid, entry.id, text, entry.name)
                elif first:
                    await overleaf.delete_thread(link, cookie, thread)
                    ledger = self._overleaf_ledger()
                    ledger.pop(thread, None)
                    self._save_overleaf_ledger(ledger)
                    for follower in (self.overleaf_sync, self.overleaf_hand):
                        if follower is not None and hasattr(follower, "forget_thread"):
                            follower.forget_thread(thread)
                    self.comments.delete(cid)
                    await self.broadcast({"type": "comment_deleted", "id": cid})
                    return web.json_response({"deleted": cid})
                else:
                    await overleaf.delete_message(link, cookie, thread, message)
                    ledger = self._overleaf_ledger()
                    ledger[thread]["entries"].pop(message, None)
                    self._save_overleaf_ledger(ledger)
                    comment = self.comments.remove_entry(cid, entry.id)
        except overleaf.SignedOut as error:
            return web.json_response({"error": f"{error} (the cookie has expired or is wrong)"}, status=401)
        except overleaf.OverleafError as error:
            return web.json_response({"error": str(error)}, status=502)
        except (ConnectionError, asyncio.TimeoutError):
            return web.json_response({"error": "The connection to Overleaf closed before it answered. "
                                               "Try again."}, status=502)
        await self.broadcast({"type": "comment_updated", "comment": _comment_to_dict(comment)})
        return web.json_response(_comment_to_dict(comment))

    def _write_comment_suggestion(self, comment: Comment) -> list[str]:
        """Write a thread's proposal into its file and name the lines it changed.

        Each piece is looked for again here, so a source that moved under the proposal
        refuses it instead of writing something the reviewer did not see.
        """
        suggestion = comment.suggestion
        if suggestion is None:
            raise ValueError("this comment has no suggestion")

        path = self._resolve_source_path(suggestion.file)
        text, _ = self._read_source(path)
        spans = locate_fragments(text, suggestion.changes)
        updated_text = text
        # Back to front, so an earlier swap cannot move a later one's offsets.
        for start, end, replacement in reversed(spans):
            updated_text = updated_text[:start] + replacement + updated_text[end:]
        if updated_text == text:
            raise ValueError("the suggestion makes no change to the source")

        # The comment is anchored to text this edit may have just rewritten. Carrying its
        # range across the edit keeps it attached; leaving it would mark the reviewer's
        # own comment stale the moment they accepted what it asked for.
        source = comment.resolved_source
        if source is not None and source.file == suggestion.file:
            try:
                start, end = _resolved_source_span(text, source)
            except (UnicodeError, ValueError):
                start = end = None
            if start is not None:
                # A piece that swallowed the anchored text leaves no offset to shift to,
                # so the anchor takes in what replaced it.
                swallowed = [s for s in spans if s[0] < end and s[1] > start]
                low = min([start] + [s[0] for s in swallowed])
                high = max([end] + [s[1] for s in swallowed])
                moved_start, moved_end = _carry_across(low, spans), _carry_across(high, spans)
                line_start, column_start = _source_coordinate(updated_text, moved_start)
                line_end, column_end = _source_coordinate(updated_text, moved_end)
                comment.resolved_source = ResolvedSource(
                    file=source.file,
                    line_start=line_start, line_end=line_end,
                    column_start=column_start, column_end=column_end,
                )
                comment.source_selector = SourceSelector(
                    exact=updated_text[moved_start:moved_end],
                    prefix=updated_text[max(0, moved_start - 80):moved_start],
                    suffix=updated_text[moved_end:moved_end + 80],
                )
                # The range is in the text just written: the next refresh records that text.
                comment.base = None
                comment.stale = False

        self._replace_source(path, updated_text.encode("utf-8"))
        return [
            f"{suggestion.file}:{text.count(chr(10), 0, start) + 1}"
            f"-{text.count(chr(10), 0, end) + 1}"
            for start, end, _ in spans
        ]

    async def _handle_apply_suggestion(self, request: web.Request) -> web.Response:
        cid = request.match_info["id"]
        data, err = await self._read_json(request)
        if err is not None:
            return err
        if (
            not isinstance(data, dict)
            or not isinstance(data.get("updated"), str)
            or not data["updated"]
        ):
            return web.json_response({"error": "updated stamp is required"}, status=400)
        try:
            updated = self.comments.apply_suggestion(
                cid,
                data["updated"],
                self._write_comment_suggestion,
            )
        except KeyError:
            return web.json_response({"error": f"no comment {cid}"}, status=404)
        except ValueError as error:
            return web.json_response({"error": str(error)}, status=409)
        except OSError:
            return web.json_response(
                {"error": "source changed while the suggestion was being applied"},
                status=409,
            )
        # The file just changed under every anchor in it. Reattaching here rather than
        # waiting for the watcher keeps the next read from quoting a moved range.
        self.comments.refresh_source_anchors(self.watch_dir)
        updated = self.comments.get(cid) or updated
        await self.broadcast({"type": "comment_updated", "comment": _comment_to_dict(updated)})
        return web.json_response(_comment_to_dict(updated))

    async def _handle_reject(self, request: web.Request) -> web.Response:
        """The reviewer turns down the agent's suggestion or its draft for Overleaf. Nothing
        goes to Overleaf: the draft was never there."""
        cid = request.match_info["id"]
        data, err = await self._read_json(request)
        if err is not None:
            return err
        if not isinstance(data, dict) or not isinstance(data.get("updated"), str) or not data["updated"]:
            return web.json_response({"error": "updated stamp is required"}, status=400)
        try:
            if request.match_info["what"] == "suggestion":
                updated = self.comments.reject_suggestion(cid, data["updated"])
            else:
                brought = {known["comment"] for known in self._overleaf_ledger().values()}
                updated = self.comments.reject_draft(cid, data["updated"], new_thread=cid not in brought)
        except KeyError:
            return web.json_response({"error": f"no comment {cid}"}, status=404)
        except ValueError as error:
            return web.json_response({"error": str(error)}, status=409)
        await self.broadcast({"type": "comment_updated", "comment": _comment_to_dict(updated)})
        return web.json_response(_comment_to_dict(updated))

    async def _handle_reply_comment(self, request: web.Request) -> web.Response:
        cid = request.match_info["id"]
        data, err = await self._read_json(request)
        if err is not None:
            return err
        text = (data.get("text") or "").strip()
        if not text:
            return web.json_response({"error": "text is required"}, status=400)
        if data.get("overleaf"):
            # The lines the draft describes, where the files have them now, are what is sent
            # and recorded, not where the last change the watcher reported left them.
            self.comments.refresh_source_anchors(self.watch_dir)
            refused, commit, draft = await self._send_to_overleaf(cid, text, bool(data.get("anyway")))
            if refused is not None:
                return refused
            return await self._mutate_comment(cid, lambda: self.comments.sent_to_overleaf(cid, text, commit, draft))
        return await self._mutate_comment(
            cid,
            lambda: self.comments.reply(
                cid,
                text=text,
                author="human",
                edits=data.get("edits") or [],
            ),
        )

    def _follows_overleaf(self, cid: str) -> web.Response | None:
        """A thread from Overleaf is as Overleaf has it, which has no archive and deletes a
        thread only there, so it is not archived or deleted here."""
        if any(known["comment"] == cid for known in self._overleaf_ledger().values()):
            return web.json_response({"error": "this thread comes from Overleaf, which has no archive: "
                                               "resolve it, or delete it on Overleaf"}, status=409)
        return None

    async def _set_on_overleaf(self, threads: dict[str, str], resolved: bool,
                               times: dict[str, str] | None = None) -> web.Response | None:
        """Resolve or reopen threads from Overleaf there first, as the reviewer, and each one
        Overleaf takes here too. *threads* maps a thread on Overleaf to its comment here, and
        *times* gives a comment resolved here the moment it had, by its id. What Overleaf
        refuses, and every thread after it, stays as it was on both, and the refusal is
        returned. None once Overleaf has taken them all."""
        if (refused := self._no_overleaf_here()) is not None:
            return refused
        async with self._overleaf_import:
            cookie = overleaf.read_cookie()
            if cookie is None:
                return web.json_response({"error": "paste your Overleaf session cookie first"}, status=401)
            if not self.config.overleaf:
                return web.json_response({"error": "set overleaf: <project link> in .tex-mcp-web.yaml first"}, status=409)
            try:
                async for thread in overleaf.set_resolved(self.config.overleaf, cookie, list(threads), resolved):
                    for follower in (self.overleaf_sync, self.overleaf_hand):
                        if follower is not None and resolved:
                            follower.resolved_threads.add(thread)
                        elif follower is not None:
                            follower.resolved_threads.discard(thread)
                    if resolved:
                        self.comments.resolve(threads[thread], summary="", author="human",
                                              at=(times or {}).get(threads[thread]))
                    else:
                        self.comments.reopen(threads[thread], author="human")
            except overleaf.SignedOut as error:
                return web.json_response({"error": f"{error} (the cookie has expired or is wrong)"}, status=401)
            except overleaf.OverleafError as error:
                return web.json_response({"error": str(error)}, status=502)
        return None

    async def _resolve_on_overleaf(self, cid: str, resolved: bool) -> web.Response | None:
        """Resolve or reopen a thread from Overleaf there first, then here. None for a thread
        written here."""
        thread = next((key for key, known in self._overleaf_ledger().items() if known["comment"] == cid), None)
        if thread is None:
            return None
        if (refused := await self._set_on_overleaf({thread: cid}, resolved)) is not None:
            return refused
        return await self._mutate_comment(cid, lambda: self.comments.get(cid), acknowledge_only=True)

    async def _handle_set_status(self, request: web.Request) -> web.Response:
        """Give the picked comments one status in one call, and the page one notice. The
        threads from Overleaf that are resolved or reopened go there first, together, as each
        would alone. "hidden" hides threads from Overleaf on the page only, and "open" shows
        hidden ones again: neither reaches Overleaf unless a thread was resolved there, as
        when an undo puts a resolved thread back to hidden. An undo that resolves comments
        again gives each the moment it was resolved at before, by id (resolved)."""
        data, err = await self._read_json(request)
        if err is not None:
            return err
        ids, status, times = data.get("ids"), data.get("status"), data.get("resolved", {})
        if not isinstance(ids, list) or not all(isinstance(cid, str) for cid in ids):
            return web.json_response({"error": "ids must be a list of comment ids"}, status=400)
        if status not in ("open", "resolved", "archived", "hidden"):
            return web.json_response({"error": "status must be open, resolved, archived or hidden"}, status=400)
        try:
            if not isinstance(times, dict) or (times and status != "resolved") or not set(times) <= set(ids):
                raise ValueError
            for moment in times.values():
                datetime.fromisoformat(moment)
        except (TypeError, ValueError):
            return web.json_response({"error": "resolved must map ids being resolved to the ISO times "
                                               "they were resolved at before"}, status=400)
        present = {comment.id: comment for comment in self.comments.list()}
        if missing := [cid for cid in ids if cid not in present]:
            return web.json_response({"error": f"no comment {', '.join(missing)}"}, status=404)
        followed = {known["comment"]: thread for thread, known in self._overleaf_ledger().items()}
        if followed.keys() & set(ids) and status == "archived":
            return self._follows_overleaf(next(cid for cid in ids if cid in followed))
        if status == "hidden" and (here := [cid for cid in ids if cid not in followed]):
            return web.json_response({"error": f"only a thread from Overleaf can be hidden, not {', '.join(here)}"},
                                     status=409)
        # Overleaf hears of a thread resolved, or of one reopened that is not open there.
        threads = {followed[cid]: cid for cid in ids
                   if cid in followed and (status == "resolved" or present[cid].status != "open")}
        refused = await self._set_on_overleaf(threads, status == "resolved", times) if threads else None
        if refused is None:
            for cid in ids:
                if cid in followed:
                    if status in ("open", "hidden"):
                        self.comments.set_hidden(cid, status == "hidden")
                    continue
                if status == "resolved":
                    self.comments.resolve(cid, summary="", author="human", at=times.get(cid))
                elif status == "open":
                    self.comments.reopen(cid, author="human")
                else:
                    self.comments.archive(cid, author="human")
        await self.broadcast({"type": "comments_changed"})
        return refused if refused is not None else web.json_response({"ids": ids, "status": status})

    async def _handle_resolve_comment(self, request: web.Request) -> web.Response:
        cid = request.match_info["id"]
        if (answered := await self._resolve_on_overleaf(cid, True)) is not None:
            return answered
        data, err = await self._read_json(request)
        if err is not None:
            return err
        summary = (data.get("summary") or "").strip()
        return await self._mutate_comment(
            cid,
            lambda: self.comments.resolve(
                cid,
                summary=summary,
                edits=data.get("edits") or [],
                author="human",
            ),
            acknowledge_only=True,
        )

    async def _handle_reopen_comment(self, request: web.Request) -> web.Response:
        cid = request.match_info["id"]
        if (answered := await self._resolve_on_overleaf(cid, False)) is not None:
            return answered
        data, err = await self._read_json(request)
        if err is not None:
            return err
        return await self._mutate_comment(
            cid,
            lambda: self.comments.reopen(cid, author="human"),
            acknowledge_only=True,
        )

    async def _handle_archive_comment(self, request: web.Request) -> web.Response:
        cid = request.match_info["id"]
        if (refused := self._follows_overleaf(cid)) is not None:
            return refused
        return await self._mutate_comment(
            cid,
            lambda: self.comments.archive(cid, author="human"),
            acknowledge_only=True,
        )

    async def _handle_delete_comment(self, request: web.Request) -> web.Response:
        cid = request.match_info["id"]
        if (refused := self._follows_overleaf(cid)) is not None:
            return refused
        # On a shared page a thread goes only with every message a person wrote in it theirs.
        comment = self.comments.get(cid)
        for index, entry in enumerate(comment.thread if comment is not None else []):
            if entry.author == "human" and (refused := self._not_theirs(request, comment, index)) is not None:
                return refused
        if not self.comments.delete(cid):
            return web.json_response({"error": f"no comment {cid}"}, status=404)
        await self.broadcast({"type": "comment_deleted", "id": cid})
        return web.json_response({"deleted": cid})

    # ----- SyncTeX -----

    async def _handle_translations(self, request: web.Request) -> web.Response:
        """Every prose paragraph of one source file, in the configured language.

        ``?file=`` names the file; with only ``?page=N`` it is the file that
        SyncTeX places most on that page. ``on_page`` marks the paragraphs
        typeset on ``page``. Paragraphs already translated come from the store, with
        ``text`` the translation in one piece and ``lines`` each source line's number and
        translation when it shows line by line, else null; the rest start one background job
        and come back with ``text: null``. ``again`` is how many paragraphs Retranslate sends,
        each text once. With none missing, nothing runs the command, so its program is looked
        for, and ``error`` says when it is gone, above the translations kept.
        ``translator`` names the command that translates, and ``command`` gives it whole.
        With no language or no command set, the status says which, and ``help`` says what
        translation is and how to set it up. A user's file that does not say which command
        runs is a 400 whose ``error`` says why.
        """
        language = self.config.translation_language
        try:
            command = None if language is None else translation_command(self.config)
        except ValueError as error:
            return web.json_response({"error": str(error)}, status=400)
        if command is None:
            return web.json_response({"language": language,
                                      "status": "no-language" if language is None else "no-command",
                                      "help": self._translation_help(language)})
        raw_page = request.query.get("page")
        try:
            page = int(raw_page) if raw_page is not None else None
        except ValueError:
            return web.json_response({"error": "page must be a number"}, status=400)
        raw_file = request.query.get("file")
        if raw_file is None and page is None:
            return web.json_response({"error": "file or page is required"}, status=400)
        lines: dict[str, set[int]] = {}
        if page is not None and self.synctex_data is not None:
            for _, position in self.synctex_data.pdf_to_source.get(page, []):
                lines.setdefault(position.file, set()).add(position.line)
        if raw_file is None:
            if not lines:
                return web.json_response({"error": "no SyncTeX data for this page"}, status=404)
            raw_file = max(sorted(lines), key=lambda f: len(lines[f]))
        try:
            path = self._resolve_source_path(raw_file)
        except web.HTTPException as error:
            return web.json_response({"error": error.text}, status=error.status)
        file = path.relative_to(self.watch_dir.resolve()).as_posix()
        translator = self._translator(language, command)
        text, _ = self._read_source(path)
        paragraphs = split_paragraphs(text, file)
        on_page = lines.get(file, set())
        missing = translator.missing(paragraphs)
        if not missing:
            translator.check()
        failed = bool(missing) and translator.error is not None and not translator.busy()
        shown = [translator.store.shown(p) for p in paragraphs]
        body = {
            "language": language,
            "translator": command_label(command),
            "command": shlex.join(command),
            "file": file,
            "status": "error" if failed else "pending" if missing else "ready",
            "error": translator.error,
            "again": len({p.key for p in paragraphs}),
            "paragraphs": [{"line_start": p.line_start, "line_end": p.line_end,
                            "on_page": any(p.line_start <= line <= p.line_end for line in on_page),
                            "text": text,
                            "lines": None if lines is None else [{"line": number, "text": line}
                                                                 for number, line in zip(p.numbers, lines)]}
                           for p, (text, lines) in zip(paragraphs, shown)],
        }
        if missing:
            translator.start(paragraphs, paper_context(text))   # an error clears when this retry succeeds
        return web.json_response(body)

    async def _handle_translate_again(self, request: web.Request) -> web.Response:
        """Retranslate: every paragraph of ``{file}`` sent once more, to come back line by line,
        after the page said how many. ``{sent}`` is how many texts go. The translations kept
        show until the new ones arrive."""
        language = self.config.translation_language
        try:
            body = await request.json()
            raw_file = body.get("file") if isinstance(body, dict) else None
            if not isinstance(raw_file, str):
                raise ValueError("send {file}, the source file whose paragraphs to translate again")
            command = None if language is None else translation_command(self.config)
            if command is None:
                raise ValueError("translation is not set up")
        except ValueError as error:
            return web.json_response({"error": str(error)}, status=400)
        try:
            path = self._resolve_source_path(raw_file)
        except web.HTTPException as error:
            return web.json_response({"error": error.text}, status=error.status)
        source = self._read_source(path)[0]
        paragraphs = split_paragraphs(source, path.relative_to(self.watch_dir.resolve()).as_posix())
        translator = self._translator(language, command)
        sent = translator.again(paragraphs)
        translator.start(paragraphs, paper_context(source))
        return web.json_response({"sent": sent})

    async def _handle_translation_models(self, request: web.Request) -> web.Response:
        """The models the translation pane chooses among: ``{models, model}``, the names of the
        entries of translation.models in the user's own file, and the one in use, or None
        while none of them is. No command line is given. A paper whose own file sets
        translation.command translates with that, and lists none."""
        if self.config.translation_command is not None:
            return web.json_response({"models": [], "model": None})
        try:
            models, model = translation_models()
        except ValueError as error:
            return web.json_response({"error": str(error)}, status=400)
        names = [entry["name"] for entry in models]
        return web.json_response({"models": names, "model": model if model in names else None})

    async def _handle_translation_model(self, request: web.Request) -> web.Response:
        """Choose the model that translates by its name, ``{name}`` and nothing else: the name
        of an entry of translation.models in the user's own file, whose translation.model is
        set to it, every other line of the file as it was. No route takes a command line, a
        program or a model to build one from, so the page runs only what the user's file
        lists. Kept translations stay, and new ones go to the chosen command."""
        from .config import user_config_file

        try:
            body = await request.json()
        except ValueError:
            body = None
        if not isinstance(body, dict) or set(body) != {"name"} or not isinstance(body["name"], str):
            return web.json_response({"error": "send only {name}, the name of an entry of translation.models"},
                                     status=400)
        name = body["name"]
        if self.config.translation_command is not None:
            paper = self.config.config_path.name if self.config.config_path is not None else DEFAULT_CONFIG_NAME
            return web.json_response({"error": f"this paper's {paper} sets translation.command, which translates it"},
                                     status=409)
        try:
            models, _ = translation_models()
            if name not in [entry["name"] for entry in models]:
                raise ValueError(f"{name} is not the name of an entry in translation.models")
            _set_section_key(user_config_file(), "translation", "model", name)
        except (ValueError, yaml.YAMLError) as error:
            return web.json_response({"error": str(error)}, status=400)
        except OSError as error:
            return web.json_response({"error": f"could not save {user_config_file()}: {error}"}, status=500)
        return web.json_response({"model": name})

    def _translator(self, language: str, command: list[str]) -> Translator:
        """The translator for the configured language, which translates with *command* and the
        configured instructions: another command or other instructions are taken by the same
        translator, whose job keeps the paragraphs it is sending, and one store holds the
        language's translations. The store is kept beside the comments; the reference term
        list it keeps as written is the one guide() reads, beside the configuration file."""
        instructions = self.config.translation_instructions
        current = self.translator
        if current is not None and current.language == language:
            current.use(command, instructions)
        else:
            state = self.watch_dir / ".tex-mcp-web"
            config_dir = (self.config.config_path.resolve().parent
                          if self.config.config_path is not None else self.watch_dir)
            current = self.translator = Translator(
                TranslationStore(state / store_name(language)),
                load_glossary(config_dir / ".tex-mcp-web" / "terms.md"), state,
                language=language, instructions=instructions, command=command)
        return current

    def _translation_help(self, language: str | None) -> list[str]:
        """What the translation pane says while translation is not set up: with no language,
        what translation is; with a language, that no command is set, or that none of the
        models the user's file lists is chosen. Then how to set it up, by asking the agent or
        by hand."""
        from .config import user_config_file

        paper = self.config.config_path or ".tex-mcp-web.yaml"
        command = (f"or in {user_config_file()} for every paper, to any command that reads the "
                   "text on its standard input and prints the translation.")
        if language is None:
            return ["Translation shows each paragraph of the source in your language, beside the text. "
                    "Each paragraph is translated once and kept.",
                    "Ask your agent: set up translation to <your language>",
                    f"By hand: set translation.language in {paper}. Set translation.command there, {command}"]
        try:
            listed = bool(translation_models()[0])
        except ValueError:
            listed = False
        if listed:
            # The user's file lists models and none is chosen yet: the list is in the pane's head.
            return ["No model is chosen, so nothing translates the source yet.",
                    "Choose one in the list above."]
        return ["translation.command is not set, so nothing translates the source yet.",
                f"Ask your agent: set up translation to {language}",
                f"By hand: set translation.command in {paper}, {command}"]

    async def _handle_synctex_backward(self, request: web.Request) -> web.Response:
        """Selected PDF lines -> the source lines they come from: {page, rects, pdf_digest}
        -> {file, line_start, line_end}, as a comment on the same selection resolves."""
        try:
            data = await request.json()
            selection = PageSelection.from_dict({**data, "bbox": data["rects"][0]})
            digest = str(data["pdf_digest"])
        except (ValueError, KeyError, TypeError, IndexError) as exc:
            return web.json_response({"error": f"invalid selection: {exc}"}, status=400)
        refused = self._without_synctex()
        if refused is not None:
            return refused
        if digest != self.pdf_digest:
            return web.json_response({"error": "the PDF changed after this text was selected"}, status=409)
        resolved = resolve_text_selection_to_source(
            self.last_result.output_file, selection, self.watch_dir)
        if resolved is None:
            return web.json_response(
                {"error": "SyncTeX cannot map these lines to a single source file, "
                          "as with a bibliography built from the .bib"}, status=404)
        return web.json_response(
            {"file": resolved.file, "line_start": resolved.line_start, "line_end": resolved.line_end})

    def _without_synctex(self) -> web.Response | None:
        """The answer when the PDF has no SyncTeX record of its own, as one built outside
        the review server without -synctex=1 has: a lookup then finds nothing anywhere."""
        if self.last_result is None or self.last_result.output_file is None:
            return web.json_response({"error": "no PDF available"}, status=409)
        pdf = self.last_result.output_file
        if not has_synctex_record(pdf):
            return web.json_response({"error": (
                f"{pdf.name} was built without SyncTeX, so it has no source locations. "
                "Press Compile to build it with SyncTeX, then try again")}, status=409)
        return None

    async def _handle_source_to_pdf_words(self, request: web.Request) -> web.Response:
        """Selected source text -> where the PDF prints it: {file, line_start, line_end,
        text} -> {page, bbox, rects, whole}. SyncTeX names the lines' boxes, and the printed
        words are found in them. Words printed another way, such as a citation, find the
        longest run of two or more printed words, or else the lines' boxes are the answer,
        and whole is false."""
        try:
            data = await request.json()
            source = self._resolve_source_path(str(data["file"]))
            line_start, line_end = int(data["line_start"]), int(data["line_end"])
            text = str(data["text"])
        except (ValueError, KeyError, TypeError) as exc:
            return web.json_response({"error": f"invalid selection: {exc}"}, status=400)
        refused = self._without_synctex()
        if refused is not None:
            return refused
        pdf = self.last_result.output_file
        boxes = await asyncio.get_running_loop().run_in_executor(
            None, source_lines_to_boxes, pdf, source, line_start, line_end)
        if not boxes:
            return web.json_response(
                {"error": "SyncTeX found none of these lines in the PDF"}, status=404)
        page = boxes[0][0]
        rects = [box for number, box in boxes if number == page]
        hint = PageSelection(page, (min(r[0] for r in rects) - 2, min(r[1] for r in rects) - 2,
                                    max(r[2] for r in rects) + 2, max(r[3] for r in rects) + 2), rects)
        words = printed_words(text)

        # The PDF's text is read once for every run tried, and off the event loop: read
        # again for each of the hundreds of runs a line of commands can try, it held every
        # other request for seconds, and they all came back at once.
        def find() -> tuple[PageSelection | None, bool]:
            index = PdfTextIndex(pdf)
            try:
                found = index.locate(words, hint=hint) if words else None
                whole = found is not None
                split = words.split()
                for size in range(len(split) - 1, 1, -1):
                    if found is not None:
                        break
                    for first in range(len(split) - size + 1):
                        found = index.locate(" ".join(split[first:first + size]), hint=hint)
                        if found is not None:
                            break
                return found, whole
            finally:
                index.close()

        found, whole = await asyncio.get_running_loop().run_in_executor(None, find)
        found = found or hint
        return web.json_response({"page": found.page, "bbox": list(found.bbox),
                                  "rects": [list(rect) for rect in found.rects], "whole": whole})

    async def _handle_synctex_forward(self, request: web.Request) -> web.Response:
        """source -> PDF: ?file=...&line=N -> {page, x, y, width, height}"""
        if self.synctex_data is None:
            return web.json_response({"error": "no SyncTeX data"}, status=404)
        file = request.query.get("file")
        try:
            line = int(request.query.get("line", "0"))
        except ValueError:
            return web.json_response({"error": "invalid line"}, status=400)
        if not file:
            return web.json_response({"error": "file is required"}, status=400)
        pos = source_to_page(self.synctex_data, file, line)
        if pos is None:
            return web.json_response({"error": "no match"}, status=404)
        return web.json_response(
            {
                "page": pos.page,
                "x": pos.x,
                "y": pos.y,
                "width": pos.width,
                "height": pos.height,
            }
        )

    async def _handle_goto(self, request: web.Request) -> web.Response:
        """Tell the viewer to scroll/highlight a target.

        Body keys (use exactly one of section/label/line/page/quote):
            section  section title (case-insensitive title match)
            label    \\label{...} value
            line + file  source line number in *file*
            page     PDF page number
            quote    exact rendered PDF text

        Returns 200 with ``{page}`` when SyncTeX resolved a page, or 200
        with ``{file, line, page: null}`` when a section/label matched a
        source location but SyncTeX is unavailable (caller can still
        report or open in editor).  404 only when nothing matches.
        """
        data, err = await self._read_json(request)
        if err is not None:
            return err

        section = data.get("section")
        label = data.get("label")
        line = data.get("line")
        page = data.get("page")
        file = data.get("file")
        quote = data.get("quote")

        # Direct page request.
        if page is not None:
            target_page = int(page)
            await self.broadcast({"type": "goto", "page": target_page})
            return web.json_response({"page": target_page})

        # Resolve section/label to a source range.
        resolved_file: str | None = None
        resolved_line: int | None = None

        if section or label:
            if self.structure is None:
                self.structure = parse_structure(self.watch_dir, self.main_file)
            try:
                match = find_section(
                    self.structure,
                    title=section if section else None,
                    label=label if label else None,
                )
            except AmbiguousSection as exc:
                return web.json_response({"error": f"{exc}. Go to its label or its line."}, status=409)
            if match:
                resolved_file, resolved_line, _ = match
        elif line and file:
            resolved_file, resolved_line = str(file), int(line)

        # An unmatched free-form target is an exact rendered quote. This lets
        # goto("some PDF text") work without adding a second MCP parameter.
        quote_text = str(quote or (section if resolved_file is None else "")).strip()
        if quote_text:
            if self.last_result is None or self.last_result.output_file is None:
                return web.json_response(
                    {"error": "quote navigation requires a compiled PDF"}, status=404
                )
            selection = locate_pdf_quote(self.last_result.output_file, quote_text)
            if selection is None:
                return web.json_response(
                    {"error": "quote is missing or ambiguous in the current PDF"},
                    status=404,
                )
            payload = {
                "type": "goto",
                "page": selection.page,
                "quote": quote_text,
                "bbox": list(selection.bbox),
                "rects": [list(rect) for rect in selection.rects],
            }
            await self.broadcast(payload)
            return web.json_response({key: value for key, value in payload.items() if key != "type"})

        if resolved_file is None or resolved_line is None:
            return web.json_response({"error": "could not resolve target"}, status=404)

        # Try to map to a PDF page via SyncTeX.
        target_page = None
        target_bbox = None
        if self.synctex_data is not None:
            pos = source_to_page(self.synctex_data, resolved_file, resolved_line)
            if pos:
                target_page = pos.page
                target_bbox = [
                    pos.x,
                    pos.y,
                    pos.x + max(pos.width, 6.0),
                    pos.y + max(pos.height, 12.0),
                ]

        # Broadcast whatever we know — viewer scrolls if there's a page.
        await self.broadcast(
            {
                "type": "goto",
                "page": target_page,
                "file": resolved_file,
                "line": resolved_line,
                "bbox": target_bbox,
            }
        )
        return web.json_response(
            {
                "page": target_page,
                "file": resolved_file,
                "line": resolved_line,
                "bbox": target_bbox,
            }
        )

    # ----- image -----

    async def _handle_image(self, request: web.Request) -> web.Response:
        """Render a PDF page or region as PNG.

        Query params (use exactly one of page / source / comment):
            page=N                          full page
            page=N&bbox=x1,y1,x2,y2         region in PDF points
            source=FILE:LSTART-LEND         SyncTeX-resolved region
            comment=cid                     anchor of an existing comment
            dpi=N                           render DPI (default 150, clamped to [36, 600])
            margin=N                        region margin in PDF points (default 12)

        Rendering runs on a worker thread so the event loop stays free
        for WebSocket heartbeats and concurrent /compile requests.
        """
        from . import imaging

        if self.last_result is None or self.last_result.output_file is None:
            return web.json_response(
                {"error": "no PDF; compile first"}, status=404
            )

        try:
            dpi = _clamp_dpi(request.query.get("dpi", "150"))
            margin = float(request.query.get("margin", "12"))
        except ValueError:
            return web.json_response({"error": "invalid dpi or margin"}, status=400)

        pdf_path = self.last_result.output_file
        try:
            page, bbox = self._resolve_image_target(request)
            if bbox is None:
                png = await asyncio.to_thread(imaging.render_page, pdf_path, page, dpi)
            else:
                png = await asyncio.to_thread(
                    imaging.render_region, pdf_path, page, bbox, dpi, margin
                )
        except (ValueError, imaging.ImagingError) as exc:
            return web.json_response({"error": str(exc)}, status=400)

        return web.Response(
            body=png,
            content_type="image/png",
            headers={"Cache-Control": "no-store"},
        )

    async def _handle_reference_preview(self, request: web.Request) -> web.Response:
        """Return the bibliography entry targeted by a clicked PDF link."""
        from . import imaging

        if self.last_result is None or self.last_result.output_file is None:
            return web.json_response({"error": "no PDF; compile first"}, status=404)

        try:
            source_page = int(request.query["page"])
            source_bbox = _parse_bbox(request.query["bbox"])
        except (KeyError, ValueError):
            return web.json_response(
                {"error": "page and bbox are required"}, status=400
            )

        try:
            target_page, target_bbox = await asyncio.to_thread(
                imaging.resolve_reference_region,
                self.last_result.output_file,
                source_page,
                source_bbox,
            )
            text = await asyncio.to_thread(
                imaging.extract_region_text,
                self.last_result.output_file,
                target_page,
                target_bbox,
            )
        except imaging.ImagingError as exc:
            return web.json_response({"error": str(exc)}, status=404)

        return web.json_response(
            {"text": text},
            headers={"Cache-Control": "no-store"},
        )

    def _resolve_image_target(
        self, request: web.Request
    ) -> tuple[int, tuple[float, float, float, float] | None]:
        """Parse /image query params into (page, optional bbox).

        Raises ValueError with a user-facing message on invalid input.
        """
        from . import imaging

        page_str = request.query.get("page")
        bbox_str = request.query.get("bbox")
        source_str = request.query.get("source")
        comment_id = request.query.get("comment")

        try:
            page = int(page_str) if page_str else None
        except ValueError:
            raise ValueError("page must be an integer")
        bbox = _parse_bbox(bbox_str) if bbox_str else None
        source = _parse_source_range(source_str) if source_str else None

        return imaging.resolve_image_target(
            synctex=self.synctex_data,
            comment_lookup=self.comments.get,
            page=page,
            bbox=bbox,
            source=source,
            comment_id=comment_id,
            watch_dir=self.watch_dir,
        )

    # ----- lifecycle -----

    async def _watch_comment_store(self) -> None:
        """Broadcast when another process (the MCP server) edits comments.json.

        The store is shared cross-process via the file; WS events only
        fire for mutations that came through this daemon's HTTP routes.
        Poll the file's mtime so agent-side resolves show up in the
        browser without a manual refresh.
        """
        last: int | None = None
        while True:
            try:
                mtime = self.comments.path.stat().st_mtime_ns
            except OSError:
                mtime = None
            if last is not None and mtime != last:
                await self.broadcast({"type": "comments_changed"})
            last = mtime
            await asyncio.sleep(self.COMMENT_STORE_POLL)

    async def setup(self, port: int) -> None:
        """Keep the records out of git, bind the port, start watching, take up the PDF an
        earlier build left, if any, and kick off the first compile.

        The port binds before compiling so a caller that waits for readiness
        is not blocked by a LaTeX run.
        """
        await overleaf_git.keep_records_out(self.watch_dir)
        self._runner = web.AppRunner(self.app)
        await self._runner.setup()
        await web.TCPSite(self._runner, "127.0.0.1", port).start()
        logger.info("tex-mcp-web serving on http://127.0.0.1:%d", port)
        loop = asyncio.get_running_loop()
        self.watcher = Watcher(
            watch_dir=self.watch_dir,
            watch_patterns=self.config.watch,
            ignore_patterns=self.config.ignore,
            on_change=self.on_file_change,
            roots=self.source_roots(),
            config_path=self.config.config_path,
        )
        self.watcher.start(loop)
        self._store_watch = asyncio.create_task(self._watch_comment_store())
        # A PDF an earlier build left shows while the first build runs, which for a long
        # paper or a TeX install that is slow to start takes a while.
        earlier = earlier_pdf(self.main_file, self.watch_dir)
        if earlier is not None:
            self._earlier_pdf = earlier.read_bytes()
            self.last_result = CompileResult(success=True, output_file=earlier)
            self.pdf_digest = pdf_digest(earlier)
            if self.main_file.suffix.lower() == ".tex" and (synctex_path := find_synctex_file(earlier)):
                self._earlier_synctex = asyncio.create_task(self._read_earlier_synctex(synctex_path))
        # The first build runs from here on, before its task first runs, so that a request
        # answered in between does not take the earlier PDF for this build's.
        self.compiling = True
        self._initial_compile = asyncio.create_task(self.do_compile())

    async def _read_earlier_synctex(self, synctex_path: Path) -> None:
        """The SyncTeX record of the PDF an earlier build left, read off the loop: a long
        paper's takes seconds to parse, and the page is served meanwhile. A build that has
        read its own record by then keeps it."""
        data = await asyncio.to_thread(parse_synctex, synctex_path)
        if self.synctex_data is None:
            self.synctex_data = data

    def source_roots(self) -> list[Path]:
        """Directories the paper's sources live in: the main file's, those of the
        .tex files reachable from it through \\input and \\include, and those of every
        project-local source the last latexmk run recorded (figures and .bib among
        them). Nothing else under the project is watched."""
        files = _files_reachable_from(self.main_file, self.watch_dir)
        files += source_dependencies(self.main_file, self.watch_dir)
        return [self.main_file.parent, *(path.parent for path in files)]

    def busy(self) -> bool:
        """Whether work is under way that a restart would cut: a build, a translation job, an
        exchange with Overleaf by git, by hand (a read, a Get or a Send) or live (an event taken
        in, or text sent and not yet taken there). Asked on the server's loop."""
        building = any(task is not None and not task.done()
                       for task in (self._initial_compile, self._next_compile, self._compile_task))
        return (building or (self.translator is not None and self.translator.busy())
                or self._overleaf_git.locked()
                or (self.overleaf_hand is not None and self.overleaf_hand.busy())
                or (self.overleaf_sync is not None and self.overleaf_sync.busy()))

    async def cleanup(self) -> None:
        self.review.close()
        # A page's socket stays open until one side closes it, and the runner's cleanup waits
        # for it; the page connects again, to the server that starts next.
        await asyncio.gather(*(ws.close(code=WSCloseCode.GOING_AWAY) for ws in list(self.websockets)))
        await self._stop_overleaf_live()
        # do_compile shields the build, so the build task is cancelled directly.
        # Awaiting the cancellation lets a running compiler subprocess close its
        # transport while the loop is still alive.
        for task in (self._store_watch, self._initial_compile, self._next_compile, self._compile_task,
                     self._earlier_synctex):
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        self._store_watch = None
        self._initial_compile = None
        self._next_compile = None
        self._compile_task = None
        self._earlier_synctex = None
        if self.watcher:
            self.watcher.stop()
            self.watcher = None
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None

    async def start(self, port: int) -> None:
        await self.setup(port)
        try:
            await asyncio.Event().wait()
        finally:
            await self.cleanup()


def run(config: Config, port: int) -> None:
    """Synchronous entry point: build server, run until KeyboardInterrupt."""
    server = TexMcpWebServer(config)
    try:
        asyncio.run(server.start(port))
    except KeyboardInterrupt:
        logger.info("Shutting down")
