"""Tests for comment anchors, exact source selectors, and reattachment."""

import json
import secrets
from pathlib import Path

import pymupdf
import pytest

from tex_mcp_web.comments import (
    STORE_VERSION,
    AreaAnchor,
    CommentStore,
    OverleafDraft,
    PageSelection,
    PaperAnchor,
    ResolvedSource,
    SectionAnchor,
    SourceRangeAnchor,
    SourceSelector,
    TextSelectionAnchor,
    anchor_from_dict,
    canonicalize_pdf_selection,
    capture_source_selector,
    find_source_selector,
    locate_pdf_quote,
    area_digest,
    pdf_digest,
    swap_fragments,
)


def make_pdf(path: Path, text: str, y: float = 72) -> None:
    document = pymupdf.open()
    page = document.new_page()
    page.insert_textbox(pymupdf.Rect(72, y, 400, y + 120), text, fontsize=11)
    document.save(path)
    document.close()


def text_anchor(digest: str, quote: str = "selected text") -> TextSelectionAnchor:
    return TextSelectionAnchor(
        quote=quote,
        selection=PageSelection(
            page=2,
            bbox=(70.0, 100.0, 250.0, 130.0),
            rects=[(70.0, 100.0, 250.0, 112.0), (70.0, 118.0, 150.0, 130.0)],
        ),
        pdf_digest=digest,
    )


def test_text_selection_anchor_roundtrip():
    anchor = text_anchor("abc")
    assert anchor_from_dict(anchor.to_dict()) == anchor


def test_agent_comment_view_hides_storage_only_anchor_data(store: CommentStore):
    from tex_mcp_web.mcp_server import _agent_comment_to_dict, revision_of

    comment = store.add(text_anchor("digest", quote="selected text"), "tighten this")
    view = _agent_comment_to_dict(comment, store.path.parent)
    assert view == {
        "id": comment.id,
        "status": "open",
        "kind": "text_selection",
        "comment": "tighten this",
        "quote": "selected text",
        "page": 2,
        "rev": revision_of(comment.updated),
    }
    assert "selection" not in view
    assert "pdf_digest" not in view
    assert "rects" not in view


def test_agent_comment_view_exposes_source_without_pdf_coordinates(store: CommentStore):
    from tex_mcp_web.mcp_server import _agent_comment_to_dict

    comment = store.add(
        text_anchor("digest", quote="selected text"),
        "tighten this",
        resolved_source=ResolvedSource("tex/intro.tex", 8, 10),
    )

    view = _agent_comment_to_dict(comment, store.path.parent)
    # The same spelling an edits entry uses, not an object saying the same thing.
    assert view["source"] == "tex/intro.tex:8-10"
    assert "bbox" not in view


def test_agent_view_of_an_area_is_its_page_and_box_in_whole_points(store: CommentStore):
    from tex_mcp_web.mcp_server import _agent_comment_to_dict

    comment = store.add(AreaAnchor(2, (60.4, 70.6, 200.2, 99.5), "digest", "pixels"), "this panel")
    view = _agent_comment_to_dict(comment, store.path.parent)
    assert (view["kind"], view["page"], view["bbox"]) == ("area", 2, [60, 71, 200, 100])
    assert "pdf_digest" not in view and "region" not in view


def test_area_anchor_roundtrip():
    anchor = AreaAnchor(page=3, bbox=(10.5, 20.5, 100.0, 200.0), pdf_digest="abc", region="def")
    assert anchor_from_dict(anchor.to_dict()) == anchor


@pytest.mark.parametrize(
    "anchor",
    [
        SectionAnchor(title="Methods", label="sec:methods"),
        SourceRangeAnchor(file="intro.tex", line_start=3, line_end=5),
        PaperAnchor(),
    ],
)
def test_non_pdf_anchor_roundtrip(anchor):
    assert anchor_from_dict(anchor.to_dict()) == anchor


def test_unknown_anchor_fails():
    with pytest.raises(ValueError, match="Unknown anchor kind"):
        anchor_from_dict({"kind": "removed-anchor"})


def test_capture_source_selector_keeps_context_outside_selection(tmp_path: Path):
    source = tmp_path / "paper.tex"
    source.write_text("before 1\nbefore 2\nselected 1\nselected 2\nafter 1\nafter 2\n", encoding="utf-8", newline="")
    selector = capture_source_selector(source, 3, 4, context=2)
    assert selector == SourceSelector(
        exact="selected 1\nselected 2",
        prefix="before 1\nbefore 2",
        suffix="after 1\nafter 2",
    )


def test_capture_source_selector_rejects_invalid_range(tmp_path: Path):
    source = tmp_path / "paper.tex"
    source.write_text("one\n", encoding="utf-8", newline="")
    assert capture_source_selector(source, 0, 1) is None
    assert capture_source_selector(source, 1, 2) is None


def test_source_selector_follows_insertion_without_widening(tmp_path: Path):
    source = tmp_path / "paper.tex"
    source.write_text("before\nselected 1\nselected 2\nafter\n", encoding="utf-8", newline="")
    selector = capture_source_selector(source, 2, 3, context=1)
    source.write_text("new 1\nnew 2\nbefore\nselected 1\nselected 2\nafter\n", encoding="utf-8", newline="")
    assert find_source_selector(selector, source) == (4, 5)


def test_source_selector_uses_context_to_disambiguate(tmp_path: Path):
    source = tmp_path / "paper.tex"
    source.write_text("first\nsame\nafter first\nsecond\nsame\nafter second\n", encoding="utf-8", newline="")
    selector = SourceSelector(exact="same", prefix="second", suffix="after second")
    assert find_source_selector(selector, source) == (5, 5)


def test_source_selector_rejects_ambiguous_duplicate(tmp_path: Path):
    source = tmp_path / "paper.tex"
    source.write_text("same\nother\nsame\n", encoding="utf-8", newline="")
    selector = SourceSelector(exact="same", prefix="", suffix="")
    assert find_source_selector(selector, source) is None


def test_locate_pdf_quote_returns_per_line_rectangles(tmp_path: Path):
    pdf = tmp_path / "paper.pdf"
    quote = "A measurement-integrity design keeps official results separate from self reports."
    make_pdf(pdf, quote)
    selection = locate_pdf_quote(pdf, quote)
    assert selection is not None
    assert selection.page == 1
    assert selection.rects
    assert selection.bbox[0] >= 70


def test_locate_pdf_quote_reconstructs_line_end_hyphen(tmp_path: Path):
    pdf = tmp_path / "hyphenated.pdf"
    document = pymupdf.open()
    page = document.new_page()
    page.insert_text((72, 72), "where the field notes become ac-", fontsize=11)
    page.insert_text((72, 88), "curate enough to act on", fontsize=11)
    document.save(pdf)
    document.close()

    selection = locate_pdf_quote(
        pdf, "where the field notes become accurate enough to act on"
    )
    assert selection is not None
    assert len(selection.rects) == 2


def test_canonicalize_pdf_selection_uses_geometry_when_text_engines_disagree(
    tmp_path: Path,
):
    pdf = tmp_path / "formula.pdf"
    make_pdf(pdf, "S = 30 T + 50 P")
    left = locate_pdf_quote(pdf, "S = 30")
    right = locate_pdf_quote(pdf, "T + 50 P")
    assert left is not None
    assert right is not None
    hint = PageSelection(
        page=1,
        bbox=(left.bbox[0], left.bbox[1], right.bbox[2], right.bbox[3]),
        rects=[left.bbox, right.bbox],
    )

    canonical = canonicalize_pdf_selection(pdf, "S=30 T+50 P", hint)

    assert canonical is not None
    quote, selection = canonical
    assert quote == "S = 30 T + 50 P"
    assert selection.page == 1
    assert selection.rects


def test_canonicalize_pdf_selection_handles_separate_equation_number(
    tmp_path: Path,
):
    pdf = tmp_path / "numbered-formula.pdf"
    document = pymupdf.open()
    page = document.new_page()
    page.insert_text((72, 72), "S=30 dT + 50 dP,")
    page.insert_text((300, 72), "(1)")
    document.save(pdf)
    document.close()

    formula = locate_pdf_quote(pdf, "S=30 dT + 50 dP,")
    number = locate_pdf_quote(pdf, "(1)")
    assert formula is not None
    assert number is not None
    hint = PageSelection(
        page=1,
        bbox=(formula.bbox[0], formula.bbox[1], number.bbox[2], number.bbox[3]),
        rects=[formula.bbox, number.bbox],
    )

    canonical = canonicalize_pdf_selection(
        pdf,
        "S = 30 dT + 50 dP, (1)",
        hint,
    )

    assert canonical is not None
    quote, selection = canonical
    assert quote == "S=30 dT + 50 dP,\n(1)"
    assert selection.page == 1
    assert selection.rects


def test_canonicalize_pdf_selection_trims_text_below_loose_browser_rect(
    tmp_path: Path,
):
    pdf = tmp_path / "loose-formula-selection.pdf"
    document = pymupdf.open()
    page = document.new_page()
    page.insert_text((72, 72), "S=30 dT + 50 dP,")
    page.insert_text((300, 72), "(1)")
    page.insert_text((72, 84), "next line is outside the selection")
    document.save(pdf)
    document.close()

    formula = locate_pdf_quote(pdf, "S=30 dT + 50 dP,")
    number = locate_pdf_quote(pdf, "(1)")
    next_line = locate_pdf_quote(pdf, "next line is outside the selection")
    assert formula is not None
    assert number is not None
    assert next_line is not None
    loose_rect = (
        formula.bbox[0],
        formula.bbox[1],
        number.bbox[2],
        next_line.bbox[1] + 1,
    )
    hint = PageSelection(page=1, bbox=loose_rect, rects=[loose_rect])

    canonical = canonicalize_pdf_selection(
        pdf,
        "S = 30 dT + 50 dP, (1)",
        hint,
    )

    assert canonical is not None
    quote, _ = canonical
    assert quote == "S=30 dT + 50 dP,\n(1)"


def test_a_selection_spaced_otherwise_by_the_browser_is_found_where_it_was_made(
    tmp_path: Path,
):
    """The browser's reader puts a space between a subscript and the full stop after it
    where PyMuPDF reads none. The quote is found on its lines all the same, though the
    lines above and below reach into the selection's boxes, and not at other words
    of the page that read alike without their spaces."""
    pdf = tmp_path / "subscript.pdf"
    document = pymupdf.open()
    page = document.new_page()
    page.insert_text((72, 60), "The rate is r 1. Next comes the sum.", fontsize=10)
    page.insert_text((72, 96), "an earlier line of the paragraph. The value,", fontsize=10)
    page.insert_text((72, 108), "taken after the last step, is r1. Next comes", fontsize=10)
    page.insert_text((72, 120), "a later line of the paragraph.", fontsize=10)
    document.save(pdf)
    document.close()

    first = locate_pdf_quote(pdf, "The value,")
    second = locate_pdf_quote(pdf, "taken after the last step, is r1. N")
    assert first is not None and second is not None
    # The browser's boxes meet at whole points, each a line high, as these do.
    loose = [(first.bbox[0], 86, first.bbox[2], 98), (second.bbox[0], 98, second.bbox[2], 110)]
    hint = PageSelection(page=1, bbox=(second.bbox[0], 86, first.bbox[2], 110), rects=loose)
    canonical = canonicalize_pdf_selection(
        pdf, "The value, taken after the last step, is r1 . N", hint
    )
    assert canonical is not None
    quote, selection = canonical
    assert quote == "The value,\ntaken after the last step, is r1. N"
    assert len(selection.rects) == 2

    # The same letters stand higher on the page with another spacing. A selection made
    # there is found there, and one made lower is not moved up to it.
    upper = locate_pdf_quote(pdf, "is r 1. Next")
    lower = locate_pdf_quote(pdf, "is r1. Next")
    assert upper is not None and lower is not None
    for made, printed in ((upper, "is r 1. Next"), (lower, "is r1. Next")):
        canonical = canonicalize_pdf_selection(
            pdf, "is r1 . Next", PageSelection(page=1, bbox=made.bbox, rects=[made.bbox])
        )
        assert canonical is not None
        assert canonical[0] == printed
        assert abs(canonical[1].bbox[1] - made.bbox[1]) < 1


def test_locate_pdf_quote_rejects_duplicate_without_hint(tmp_path: Path):
    pdf = tmp_path / "paper.pdf"
    make_pdf(pdf, "duplicate phrase\n\nduplicate phrase")
    assert locate_pdf_quote(pdf, "duplicate phrase") is None


def test_the_store_parses_its_file_only_when_it_has_changed(tmp_path: Path, monkeypatch) -> None:
    """A long review's file is megabytes, and one request asks for many comments: the file
    is parsed once however many are asked for, and again after a write, this store's or
    another process's. What a read gives is the caller's own, not the store's copy."""
    import tex_mcp_web.comments as module

    store = CommentStore(tmp_path / "comments.json")
    ids = [store.add(PaperAnchor(), f"Note {n}.").id for n in range(5)]
    parsed = []
    real = module.json.loads
    monkeypatch.setattr(module.json, "loads", lambda text: parsed.append(1) or real(text))

    for _ in range(3):
        assert [store.get(comment_id).text for comment_id in ids] == [f"Note {n}." for n in range(5)]
        assert len(store.list(status="open")) == 5
    assert parsed == []                       # the store's own last write is what it holds

    got = store.get(ids[0])
    got.thread[0].text = "Changed in hand only."
    assert store.get(ids[0]).text == "Note 0."

    other = CommentStore(tmp_path / "comments.json")     # as the agent's process is
    before = len(parsed)
    other.reply(ids[1], "From the other process.", author="agent")
    assert [entry.text for entry in store.get(ids[1]).thread] == ["Note 1.", "From the other process."]
    seen = len(parsed)
    assert seen > before
    assert store.get(ids[2]).text == "Note 2." and len(store.list()) == 5
    assert len(parsed) == seen
    store.resolve(ids[2], "", author="human")
    assert [c.id for c in other.list(status="resolved")] == [ids[2]]
    # A change is built on the file as it is, read afresh under the lock, never on what
    # was parsed before: two stores writing in turn lose nothing of each other's.
    before = len(parsed)
    for n in range(6):
        (store if n % 2 else other).reply(ids[3], f"Turn {n}.", author="human")
    assert [entry.text for entry in store.get(ids[3]).thread] == ["Note 3."] + [f"Turn {n}." for n in range(6)]
    assert len(parsed) >= before + 6


@pytest.fixture
def store(tmp_path: Path) -> CommentStore:
    return CommentStore(tmp_path / "comments.json")


def test_store_crud(store: CommentStore):
    comment = store.add(PaperAnchor(), "review this")
    assert store.get(comment.id).text == "review this"
    replied = store.reply(comment.id, "reply", author="human")
    assert replied.thread[-1].text == "reply"
    resolved = store.resolve(comment.id, "done", edits=["paper.tex:1"])
    assert resolved.status == "resolved"
    assert resolved.thread[-1].author == "agent"
    assert resolved.thread[-1].edits == ["paper.tex:1"]
    assert store.delete(comment.id)
    assert store.get(comment.id) is None


def test_store_closes_without_a_thread_entry_when_no_message_is_given(
    store: CommentStore,
):
    comment = store.add(PaperAnchor(), "fix the wording")

    resolved = store.resolve(comment.id, summary="")
    assert resolved.status == "resolved"
    assert len(resolved.thread) == 1

    with_edits = store.resolve(comment.id, summary="", edits=["paper.tex:1"])
    assert with_edits.thread[-1].text == ""
    assert with_edits.thread[-1].edits == ["paper.tex:1"]

    with pytest.raises(ValueError, match="empty"):
        store.reply(comment.id, text="   ", author="agent")


def test_store_rejects_old_schema(tmp_path: Path):
    path = tmp_path / "comments.json"
    path.write_text(json.dumps({"version": 2, "comments": []}), encoding="utf-8", newline="")
    store = CommentStore(path)
    with pytest.raises(ValueError, match="unsupported comment store version"):
        store.list()


def test_source_range_refresh_follows_exact_lines(store: CommentStore, tmp_path: Path):
    source = tmp_path / "paper.tex"
    source.write_text("before\nselected one\nselected two\nafter\n", encoding="utf-8", newline="")
    selector = capture_source_selector(source, 2, 3, context=1)
    comment = store.add(
        SourceRangeAnchor(file="paper.tex", line_start=2, line_end=3),
        "review",
        resolved_source=ResolvedSource("paper.tex", 2, 3),
        source_selector=selector,
    )
    source.write_text("new\nbefore\nselected one\nselected two\nafter\n", encoding="utf-8", newline="")
    pdf = tmp_path / "paper.pdf"
    make_pdf(pdf, "unrelated")
    store.refresh_anchors(tmp_path, pdf)
    refreshed = store.get(comment.id)
    assert refreshed.resolved_source == ResolvedSource("paper.tex", 3, 4)
    assert not refreshed.stale


def test_an_area_stays_while_its_pixels_do(store: CommentStore, tmp_path: Path):
    """Every compile writes new bytes, so an area is stale only when what it covers changed."""
    pdf = tmp_path / "paper.pdf"
    make_pdf(pdf, "first")
    box = (60, 60, 200, 100)
    comment = store.add(AreaAnchor(1, box, pdf_digest(pdf), area_digest(pdf, 1, box)), "area")

    def compile_to(text: str, y: float = 72) -> list[str]:
        make_pdf(tmp_path / "replacement.pdf", text, y)
        document = pymupdf.open(tmp_path / "replacement.pdf")
        document.set_metadata({"title": f"build {secrets.token_hex(4)}"})
        document.save(pdf)
        document.close()
        return store.refresh_anchors(tmp_path, pdf)

    assert compile_to("first") == []
    assert not store.get(comment.id).stale
    assert store.get(comment.id).anchor.pdf_digest == pdf_digest(pdf)
    assert compile_to("second") == [comment.id]
    assert store.get(comment.id).stale
    assert compile_to("first") == []
    assert not store.get(comment.id).stale


def test_text_anchor_refreshes_pdf_rectangles(store: CommentStore, tmp_path: Path):
    quote = "exact rendered quote"
    pdf = tmp_path / "paper.pdf"
    make_pdf(pdf, quote, y=72)
    old_selection = locate_pdf_quote(pdf, quote)
    comment = store.add(
        TextSelectionAnchor(
            quote=quote,
            selection=old_selection,
            pdf_digest=pdf_digest(pdf),
        ),
        "text",
    )
    replacement = tmp_path / "replacement.pdf"
    make_pdf(replacement, quote, y=220)
    replacement.replace(pdf)
    store.refresh_anchors(tmp_path, pdf)
    refreshed = store.get(comment.id)
    assert not refreshed.stale
    assert refreshed.anchor.pdf_digest == pdf_digest(pdf)
    assert refreshed.anchor.selection.bbox[1] > old_selection.bbox[1]


def test_text_anchor_refresh_reuses_one_pdf_index(
    store: CommentStore, tmp_path: Path, monkeypatch
):
    pdf = tmp_path / "paper.pdf"
    make_pdf(pdf, "first rendered quote\nsecond rendered quote")
    for quote in ("first rendered quote", "second rendered quote"):
        selection = locate_pdf_quote(pdf, quote)
        assert selection is not None
        store.add(
            TextSelectionAnchor(
                quote=quote,
                selection=selection,
                pdf_digest=pdf_digest(pdf),
            ),
            "text",
        )

    original_open = pymupdf.open
    open_count = 0

    def counted_open(*args, **kwargs):
        nonlocal open_count
        open_count += 1
        return original_open(*args, **kwargs)

    monkeypatch.setattr("tex_mcp_web.comments.pymupdf.open", counted_open)
    store.refresh_anchors(tmp_path, pdf)

    assert open_count == 1


def test_text_anchor_captures_and_follows_resolved_source(
    store: CommentStore, tmp_path: Path
):
    source = tmp_path / "paper.tex"
    source.write_text("before\nselected source\nafter\n", encoding="utf-8", newline="")
    pdf = tmp_path / "paper.pdf"
    make_pdf(pdf, "rendered selection")
    selection = locate_pdf_quote(pdf, "rendered selection")
    comment = store.add(
        TextSelectionAnchor(
            quote="rendered selection",
            selection=selection,
            pdf_digest=pdf_digest(pdf),
        ),
        "text",
    )

    store.refresh_anchors(
        tmp_path,
        pdf,
        text_resolver=lambda _: ResolvedSource("paper.tex", 2, 2),
    )
    attached = store.get(comment.id)
    assert attached.resolved_source == ResolvedSource("paper.tex", 2, 2)
    assert attached.source_selector.exact == "selected source"

    source.write_text("new\nbefore\nselected source\nafter\n", encoding="utf-8", newline="")
    store.refresh_anchors(
        tmp_path,
        pdf,
        text_resolver=lambda _: pytest.fail("selector should reattach first"),
    )
    assert store.get(comment.id).resolved_source == ResolvedSource("paper.tex", 3, 3)


@pytest.mark.parametrize("start,end,expected", [((1, 3), (1, 6), "b c"),
                                             ((1, 3), (2, 2), "b cd\nne"),
                                             ((1, 0), (2, 0), "a😀b cd\n"),
                                             ((2, 0), (3, 0), "next\n")])
def test_character_selector_utf16_and_newlines(tmp_path, start, end, expected):
    from tex_mcp_web.comments import capture_source_selector, find_source_characters, ResolvedSource
    path = tmp_path / "paper.tex"
    path.write_text("a😀b cd\nnext\n", encoding="utf-8", newline="")
    selector = capture_source_selector(path, start[0], end[0], column_start=start[1], column_end=end[1])
    assert selector.exact == expected
    assert find_source_characters(selector, path, path.name) == ResolvedSource(path.name, start[0], end[0], start[1], end[1])
    path.write_text("inserted\n" + path.read_text(encoding="utf-8"), encoding="utf-8", newline="")
    found = find_source_characters(selector, path, path.name)
    assert (found.line_start, found.column_start, found.line_end, found.column_end) == (start[0] + 1, start[1], end[0] + 1, end[1])


def test_character_selector_does_not_guess_changed_or_ambiguous_text(tmp_path):
    from tex_mcp_web.comments import capture_source_selector, find_source_characters
    path = tmp_path / "paper.tex"
    path.write_text("before exact words after", encoding="utf-8", newline="")
    selector = capture_source_selector(path, 1, 1, column_start=7, column_end=18)
    path.write_text("before exact  words after", encoding="utf-8", newline="")
    assert find_source_characters(selector, path, path.name) is None
    path.write_text("before exact words after\nbefore exact words after", encoding="utf-8", newline="")
    assert find_source_characters(selector, path, path.name) is None


def test_character_selector_rejects_half_surrogate(tmp_path):
    from tex_mcp_web.comments import capture_source_selector
    path = tmp_path / "paper.tex"
    path.write_text("a😀b", encoding="utf-8", newline="")
    assert capture_source_selector(path, 1, 1, column_start=2, column_end=3) is None


SENTENCE = (
    "We present \\emph{TideNote}, a tool that sorts field notes by topic and checks the "
    "resulting summaries in terms of Plain Reading: clarity and length after final editing."
)


def test_swap_fragments_rewrites_only_the_quoted_parts():
    """The agent quotes what changes; everything it did not quote is carried over, so a
    three-word change costs three words and not the whole sentence twice."""
    rewritten = swap_fragments(SENTENCE, [
        ("sorts field notes by topic",
         "sorts the pages of field notes by topic rather than by date"),
        ("after final editing.",
         "after final editing; the name reflects that notes come in like a tide."),
    ])
    assert "rather than by date and checks" in rewritten
    assert rewritten.endswith("come in like a tide.")
    assert "in terms of Plain Reading" in rewritten      # untouched text is kept verbatim


def test_swap_fragments_applies_back_to_front_so_earlier_edits_do_not_move_later_ones():
    assert swap_fragments("one two three", [("one", "a much longer first word"), ("three", "3")]) == (
        "a much longer first word two 3")


def test_swap_fragments_refuses_what_it_cannot_place_exactly():
    with pytest.raises(ValueError, match="at least one edit"):
        swap_fragments(SENTENCE, [])
    with pytest.raises(ValueError, match="which text to replace"):
        swap_fragments(SENTENCE, [("", "x")])
    with pytest.raises(ValueError, match="not found in the source"):
        swap_fragments(SENTENCE, [("sorts field photos", "x")])
    # An ambiguous quote comes back with the lines it was found on, so it can be
    # extended on purpose rather than by guessing.
    with pytest.raises(ValueError, match="occurs 2 times, on lines 1, 1"):
        swap_fragments(SENTENCE, [("and", "x")])
    with pytest.raises(ValueError, match="same text"):
        swap_fragments(SENTENCE, [("sorts field", "x"), ("field notes", "y")])
    with pytest.raises(ValueError, match="leave the text as it is"):
        swap_fragments(SENTENCE, [("Plain Reading", "Plain Reading")])


def test_a_version_6_store_loses_its_before_and_after_proposals(tmp_path: Path):
    """Through version 6 a proposal was one before/after pair with no file beside it, so
    it cannot be read as the pieces it changes. The threads stay; the proposals do not."""
    path = tmp_path / "comments.json"
    path.write_text(json.dumps({"version": 6, "comments": [
        {"id": "c-1", "anchor": {"kind": "source_range", "file": "a.tex",
                                 "line_start": 1, "line_end": 1},
         "status": "open", "suggestion": {"old": "was", "new": "becomes"},
         "suggestion_applied": False,
         "thread": [{"id": "e-1", "author": "human", "at": "2026-01-01T00:00:00+00:00",
                     "text": "tighten this"}],
         "created": "2026-01-01T00:00:00+00:00", "updated": "2026-01-01T00:00:00+00:00"},
    ]}), encoding="utf-8", newline="")

    store = CommentStore(path)
    assert json.loads(path.read_text(encoding="utf-8"))["version"] == STORE_VERSION
    kept = store.get("c-1")
    assert kept.suggestion is None
    assert [entry.text for entry in kept.thread] == ["tighten this"]


def test_a_version_5_store_is_raised_and_its_reference_threads_become_archived(tmp_path: Path):
    """The status was called "reference" through version 5. Opening such a store rewrites
    it once, so threads set aside before the rename stay listed under the new name."""
    path = tmp_path / "comments.json"
    path.write_text(json.dumps({"version": 5, "comments": [
        {"id": "c-1", "anchor": {"kind": "paper"}, "status": "reference",
         "thread": [{"id": "e-1", "author": "human", "at": "2026-01-01T00:00:00+00:00", "text": "set aside"}],
         "created": "2026-01-01T00:00:00+00:00", "updated": "2026-01-01T00:00:00+00:00"},
        {"id": "c-2", "anchor": {"kind": "paper"}, "status": "open",
         "thread": [{"id": "e-2", "author": "human", "at": "2026-01-01T00:00:00+00:00", "text": "still open"}],
         "created": "2026-01-01T00:00:00+00:00", "updated": "2026-01-01T00:00:00+00:00"},
    ]}), encoding="utf-8", newline="")

    store = CommentStore(path)
    assert json.loads(path.read_text(encoding="utf-8"))["version"] == STORE_VERSION
    assert [c.id for c in store.list(status="archived")] == ["c-1"]
    assert [c.id for c in store.list(status="open")] == ["c-2"]
    assert store.get("c-1").thread[0].text == "set aside"   # the rewrite left the thread alone

    CommentStore(path)                                      # opening again changes nothing
    assert json.loads(path.read_text(encoding="utf-8"))["version"] == STORE_VERSION


def test_a_file_written_during_a_refresh_is_read_again_before_its_ranges_move(tmp_path: Path, monkeypatch):
    """A refresh places each range in its file as it reads it, and keeps that text as the one
    later edits carry the range from. A write that lands during the pass would leave a range
    found by its words in the new text named by the old one, where its lines hold other
    words. Such a pass leaves the store as it was and is taken again."""
    from tex_mcp_web.comments import DraftRange, OverleafDraft

    source = tmp_path / "a.tex"
    first = "one\ntwo\nthree\nfour\n"
    source.write_text(first, encoding="utf-8", newline="")
    store = CommentStore(tmp_path / "comments.json")
    # The comment is carried from the text it was made in, and the draft, with no text
    # known, is found by its words.
    noted = store.add(SourceRangeAnchor(file="a.tex", line_start=3, line_end=3), "this line",
                      resolved_source=ResolvedSource("a.tex", 3, 3),
                      source_selector=SourceSelector("three", "one\ntwo", "four"), base_text=first)
    asked = store.add(PaperAnchor(), "which line?")
    store.draft_overleaf(asked.id, store.get(asked.id).updated, OverleafDraft("That one.", [DraftRange(
        "three", ResolvedSource("a.tex", 3, 3), SourceSelector("three", "one\ntwo", "four"))]), {})

    def where() -> list[tuple[int, str]]:
        lines = source.read_text(encoding="utf-8").split("\n")
        held = [store.get(noted.id).resolved_source.line_start,
                store.get(asked.id).overleaf_draft.ranges[0].source.line_start]
        return [(line, lines[line - 1]) for line in held]

    follow = CommentStore._follow_edits
    writes = iter(["top\nstart\n" + first])

    def written_meanwhile(self, comments, texts):
        moved = follow(self, comments, texts)
        source.write_text(next(writes, source.read_text(encoding="utf-8")), encoding="utf-8", newline="")
        return moved

    source.write_text("start\n" + first, encoding="utf-8", newline="")
    monkeypatch.setattr(CommentStore, "_follow_edits", written_meanwhile)
    store.refresh_source_anchors(tmp_path)
    assert where() == [(5, "three"), (5, "three")]
    store.refresh_source_anchors(tmp_path)
    assert where() == [(5, "three"), (5, "three")]

    # Written during every pass: the store stays as it was, for the next refresh.
    before = store.path.read_text(encoding="utf-8")
    writes = iter(["a\n" * n + "top\nstart\n" + first for n in range(1, 4)])
    store.refresh_source_anchors(tmp_path)
    assert store.path.read_text(encoding="utf-8") == before
    monkeypatch.setattr(CommentStore, "_follow_edits", follow)
    store.refresh_source_anchors(tmp_path)
    assert where() == [(8, "three"), (8, "three")]


def test_a_version_7_store_keeps_its_drafts_ranges_found_again_by_their_words(tmp_path: Path):
    """Version 7 named the lines an Overleaf draft describes by fixed strings, and those
    lines may have moved since. Each range starts stale on them, shown with no line, until
    a refresh finds it by the words it held when drafted, and from then on edits carry it."""
    (tmp_path / "a.tex").write_text("New first line.\nOpening words.\nMiddle words.\n\nClosing words here.\n", encoding="utf-8", newline="")
    path = tmp_path / "comments.json"
    path.write_text(json.dumps({"version": 7, "comments": [
        {"id": "c-1", "anchor": {"kind": "paper"}, "status": "open",
         "thread": [{"id": "e-1", "author": "human", "at": "2026-01-01T00:00:00+00:00", "text": "which lines?"}],
         "overleaf_draft": {"text": "These.", "edits": ["a.tex:1-2", "a.tex:3", "a.tex:4-4"],
                            "checks": [{"file": "a.tex", "text": "Opening words.\nMiddle words."}]},
         "created": "2026-01-01T00:00:00+00:00", "updated": "2026-01-01T00:00:00+00:00"},
    ]}), encoding="utf-8", newline="")

    store = CommentStore(path)
    assert json.loads(path.read_text(encoding="utf-8"))["version"] == STORE_VERSION
    ranges = store.get("c-1").overleaf_draft.ranges
    assert [(r.label, r.drafted, r.stale) for r in ranges] == [
        ("a.tex:1-2", "Opening words.\nMiddle words.", True), ("a.tex:3-3", "", True), ("a.tex:4-4", "", True)]
    assert store.get("c-1").overleaf_draft.checks == [{"file": "a.tex", "text": "Opening words.\nMiddle words."}]

    store.refresh_source_anchors(tmp_path)
    ranges = store.get("c-1").overleaf_draft.ranges
    assert [(r.label, r.stale) for r in ranges] == [("a.tex:2-3", False), ("a.tex:3-3", True), ("a.tex:4-4", True)]
    (tmp_path / "a.tex").write_text("\\top\nNew first line.\nOpening words.\nMiddle words.\n\nClosing words here.\n", encoding="utf-8", newline="")
    store.refresh_source_anchors(tmp_path)
    assert store.get("c-1").overleaf_draft.ranges[0].label == "a.tex:3-4"


def test_a_version_8_store_dates_its_drafts_and_marks_suggestions_applied(tmp_path: Path):
    """Through version 8 a draft did not say when it was put on its thread, and a
    suggestion applied was recorded as the reviewer's words. Opening such a store dates
    each draft by its comment's last change and marks those records, so neither leaves
    its thread waiting for the agent. A word the reviewer wrote at that last change still
    waits."""
    path = tmp_path / "comments.json"
    entry = lambda key, author, at, text, **more: {"id": key, "author": author, "at": at, "text": text, **more}
    path.write_text(json.dumps({"version": 8, "comments": [
        {"id": "c-1", "anchor": {"kind": "paper"}, "status": "open",
         "thread": [entry("e-1", "human", "2026-01-01T00:00:00+00:00", "shorter?"),
                    entry("e-2", "agent", "2026-01-01T00:01:00+00:00", "like this", ),
                    entry("e-3", "human", "2026-01-01T00:02:00+00:00", "Applied suggestion.", edits=["a.tex:1-1"])],
         "created": "2026-01-01T00:00:00+00:00", "updated": "2026-01-01T00:02:00+00:00"},
        {"id": "c-2", "anchor": {"kind": "paper"}, "status": "open",
         "thread": [entry("e-4", "human", "2026-01-01T00:00:00+00:00", "why?", name="Ann")],
         "overleaf_draft": {"text": "Because.", "ranges": []},
         "created": "2026-01-01T00:00:00+00:00", "updated": "2026-01-01T00:03:00+00:00"},
        {"id": "c-3", "anchor": {"kind": "paper"}, "status": "open",
         "thread": [entry("e-5", "human", "2026-01-01T00:00:00+00:00", "where?", name="Ann"),
                    entry("e-6", "human", "2026-01-01T00:04:00+00:00", "and when?", name="Ann")],
         "overleaf_draft": {"text": "Here.", "ranges": []},
         "created": "2026-01-01T00:00:00+00:00", "updated": "2026-01-01T00:04:00+00:00"},
    ]}), encoding="utf-8", newline="")

    store = CommentStore(path)
    assert json.loads(path.read_text(encoding="utf-8"))["version"] == STORE_VERSION
    assert store.get("c-1").thread[-1].applied and store.get("c-1").waiting() == []
    assert store.get("c-2").overleaf_draft.at == "2026-01-01T00:03:00+00:00" and store.get("c-2").waiting() == []
    assert [e.text for e in store.get("c-3").waiting()] == ["and when?"]


def test_an_archived_thread_stays_readable_and_comes_back(store: CommentStore):
    """Archived is a third status beside open and resolved, for a thread worth reading
    again: it takes replies without changing, and goes back to either with one flip."""
    comment = store.add(PaperAnchor(), "keep this reasoning")
    kept = store.archive(comment.id)
    assert kept.status == "archived" and kept.resolved is None
    assert len(kept.thread) == 1                      # a status flip adds no entry
    assert [c.id for c in store.list(status="archived")] == [comment.id]
    assert store.list(status="open") == [] and store.list(status="resolved") == []

    replied = store.reply(comment.id, "one more thought", author="agent")
    assert replied.status == "archived" and len(replied.thread) == 2
    assert store.resolve(comment.id, summary="").status == "resolved"
    assert store.archive(comment.id).resolved is None      # resolved -> archived
    assert store.reopen(comment.id).status == "open"
    assert len(store.get(comment.id).thread) == 2      # the flips left the thread alone
    assert "archived" not in json.dumps(CommentStore(store.path).get(comment.id).to_dict()["status"])


# --- reattach by surrounding context after the selected text itself was edited ---

_CTX_BEFORE = "The paragraph before the comment talks about something else entirely.\n"
_CTX_AFTER = "\nThe paragraph after the comment also stays exactly as it was written.\n"


def _source_comment(store, source, start, end):
    selector = capture_source_selector(source, start[0], end[0], column_start=start[1], column_end=end[1])
    return store.add(
        SourceRangeAnchor(file="paper.tex", line_start=start[0], line_end=end[0],
                          column_start=start[1], column_end=end[1]),
        "review",
        resolved_source=ResolvedSource("paper.tex", start[0], end[0], start[1], end[1]),
        source_selector=selector,
    )


def test_edited_selection_reattaches_between_unchanged_context(store: CommentStore, tmp_path: Path):
    source = tmp_path / "paper.tex"
    source.write_text(_CTX_BEFORE + "This sentence shortens a cell." + _CTX_AFTER, encoding="utf-8", newline="")
    comment = _source_comment(store, source, (2, 0), (2, 30))
    source.write_text(_CTX_BEFORE + "This sentence reduces the cell width,\nand it adds a line." + _CTX_AFTER, encoding="utf-8", newline="")
    store.refresh_source_anchors(tmp_path)
    refreshed = store.get(comment.id)
    assert not refreshed.stale
    assert refreshed.reanchored
    assert refreshed.resolved_source == ResolvedSource("paper.tex", 2, 3, 0, 19)
    assert refreshed.source_selector.exact == "This sentence reduces the cell width,\nand it adds a line."
    # the new text is what the next edit is tracked from
    source.write_text("new first line\n" + source.read_text(encoding="utf-8"), encoding="utf-8", newline="")
    store.refresh_source_anchors(tmp_path)
    assert store.get(comment.id).resolved_source == ResolvedSource("paper.tex", 3, 4, 0, 19)


def test_deleted_selection_reattaches_as_empty_range(store: CommentStore, tmp_path: Path):
    source = tmp_path / "paper.tex"
    source.write_text(_CTX_BEFORE + "Delete me." + _CTX_AFTER, encoding="utf-8", newline="")
    comment = _source_comment(store, source, (2, 0), (2, 10))
    source.write_text(_CTX_BEFORE + _CTX_AFTER, encoding="utf-8", newline="")
    store.refresh_source_anchors(tmp_path)
    refreshed = store.get(comment.id)
    assert not refreshed.stale
    assert refreshed.reanchored
    assert refreshed.resolved_source == ResolvedSource("paper.tex", 2, 2, 0, 0)


def test_changed_context_still_goes_stale(store: CommentStore, tmp_path: Path):
    source = tmp_path / "paper.tex"
    source.write_text(_CTX_BEFORE + "Edit me." + _CTX_AFTER, encoding="utf-8", newline="")
    comment = _source_comment(store, source, (2, 0), (2, 8))
    source.write_text("Something totally different now.\nEdited.\nAnd a different ending too.\n", encoding="utf-8", newline="")
    store.refresh_source_anchors(tmp_path)
    assert store.get(comment.id).stale


def test_ambiguous_context_still_goes_stale(store: CommentStore, tmp_path: Path):
    source = tmp_path / "paper.tex"
    source.write_text(_CTX_BEFORE + "Edit me." + _CTX_AFTER, encoding="utf-8", newline="")
    comment = _source_comment(store, source, (2, 0), (2, 8))
    block = _CTX_BEFORE + "Edited." + _CTX_AFTER
    source.write_text(block + block, encoding="utf-8", newline="")
    store.refresh_source_anchors(tmp_path)
    assert store.get(comment.id).stale


def test_exact_match_does_not_mark_reanchored(store: CommentStore, tmp_path: Path):
    source = tmp_path / "paper.tex"
    source.write_text(_CTX_BEFORE + "Keep me." + _CTX_AFTER, encoding="utf-8", newline="")
    comment = _source_comment(store, source, (2, 0), (2, 8))
    source.write_text("inserted\n" + source.read_text(encoding="utf-8"), encoding="utf-8", newline="")
    store.refresh_source_anchors(tmp_path)
    refreshed = store.get(comment.id)
    assert not refreshed.stale and not refreshed.reanchored
    assert refreshed.resolved_source == ResolvedSource("paper.tex", 3, 3, 0, 8)


def test_edited_line_selection_reattaches_between_context_lines(store: CommentStore, tmp_path: Path):
    source = tmp_path / "paper.tex"
    source.write_text("alpha context line\nbeta context line\nold one\nold two\ngamma context line\ndelta context line\n", encoding="utf-8", newline="")
    selector = capture_source_selector(source, 3, 4, context=2)
    comment = store.add(SourceRangeAnchor(file="paper.tex", line_start=3, line_end=4), "review",
                        resolved_source=ResolvedSource("paper.tex", 3, 4), source_selector=selector)
    source.write_text("alpha context line\nbeta context line\nnew one\nnew two\nnew three\ngamma context line\ndelta context line\n", encoding="utf-8", newline="")
    store.refresh_source_anchors(tmp_path)
    refreshed = store.get(comment.id)
    assert not refreshed.stale and refreshed.reanchored
    assert refreshed.resolved_source == ResolvedSource("paper.tex", 3, 5)


def test_reanchored_flag_round_trips(store: CommentStore, tmp_path: Path):
    source = tmp_path / "paper.tex"
    source.write_text(_CTX_BEFORE + "Old words." + _CTX_AFTER, encoding="utf-8", newline="")
    comment = _source_comment(store, source, (2, 0), (2, 10))
    source.write_text(_CTX_BEFORE + "New words." + _CTX_AFTER, encoding="utf-8", newline="")
    store.refresh_source_anchors(tmp_path)
    assert CommentStore(store.path).get(comment.id).reanchored


# --- following the file's edits from the text the comment was last exact in, as Overleaf ---

def _followed(store, source, text, start, end):
    """A comment on characters of *text*, whose base text the store has recorded."""
    source.write_text(text, encoding="utf-8", newline="")
    comment = _source_comment(store, source, start, end)
    store.refresh_source_anchors(source.parent)
    assert store.get(comment.id).base is not None
    return comment


def _after(store, source, text, comment):
    source.write_text(text, encoding="utf-8", newline="")
    store.refresh_source_anchors(source.parent)
    moved = store.get(comment.id)
    return moved, moved.source_selector.exact


def test_a_comment_moves_with_text_inserted_before_it_even_where_its_words_repeat(store, tmp_path):
    source = tmp_path / "paper.tex"
    comment = _followed(store, source, "A cell. A cell.\n", (1, 8), (1, 14))
    moved, words = _after(store, source, "New. A cell. A cell.\n", comment)
    assert (moved.resolved_source, words, moved.stale, moved.reanchored) == (
        ResolvedSource("paper.tex", 1, 1, 13, 19), "A cell", False, False)


def test_words_written_over_or_inside_a_comment_take_it(store, tmp_path):
    source = tmp_path / "paper.tex"
    comment = _followed(store, source, "Keep this word here.\n", (1, 5), (1, 14))
    moved, words = _after(store, source, "Keep this other word here.\n", comment)
    assert words == "this other word" and moved.reanchored and not moved.stale
    moved, words = _after(store, source, "Keep these words here.\n", comment)
    assert words == "these words"
    # Text typed at either edge stays outside, as on Overleaf.
    moved, words = _after(store, source, "Keep (these words) here.\n", comment)
    assert words == "these words"


def test_a_comment_whose_words_are_all_deleted_stays_where_they_were(store, tmp_path):
    source = tmp_path / "paper.tex"
    text = "First sentence. Delete me. Last sentence.\n"
    comment = _followed(store, source, text, (1, 16), (1, 26))
    moved, words = _after(store, source, "First sentence. Last sentence.\n", comment)
    assert (moved.resolved_source, words, moved.stale) == (ResolvedSource("paper.tex", 1, 1, 16, 16), "", False)


def test_a_moved_paragraph_takes_its_comment_along(store, tmp_path):
    source = tmp_path / "paper.tex"
    one, two = "The first paragraph stays.\n", "The moved paragraph has the comment.\n"
    comment = _followed(store, source, one + "\n" + two, (3, 4), (3, 9))
    moved, words = _after(store, source, two + "\n" + one, comment)
    assert (moved.resolved_source, words) == (ResolvedSource("paper.tex", 1, 1, 4, 9), "moved")


def test_edits_made_while_no_server_ran_are_followed_from_the_kept_text(store, tmp_path):
    source = tmp_path / "paper.tex"
    block = _CTX_BEFORE + "Edit me." + _CTX_AFTER
    comment = _followed(store, source, block, (2, 0), (2, 8))
    # The same context twice: words alone cannot say which, the kept text can.
    source.write_text(block + _CTX_BEFORE + "Edited." + _CTX_AFTER, encoding="utf-8", newline="")
    again = CommentStore(store.path)
    again.refresh_source_anchors(tmp_path)
    moved = again.get(comment.id)
    assert (moved.resolved_source, moved.stale) == (ResolvedSource("paper.tex", 2, 2, 0, 8), False)


def test_a_line_comment_follows_its_lines(store, tmp_path):
    source = tmp_path / "paper.tex"
    source.write_text("one\ntwo\nthree\nfour\n", encoding="utf-8", newline="")
    comment = store.add(SourceRangeAnchor(file="paper.tex", line_start=2, line_end=3), "review",
                        resolved_source=ResolvedSource("paper.tex", 2, 3),
                        source_selector=capture_source_selector(source, 2, 3, context=2))
    store.refresh_source_anchors(tmp_path)
    source.write_text("zero\none\ntwo\nthree\nfour\n", encoding="utf-8", newline="")
    store.refresh_source_anchors(tmp_path)
    assert store.get(comment.id).resolved_source == ResolvedSource("paper.tex", 3, 4)
    source.write_text("zero\none\nfour\n", encoding="utf-8", newline="")
    store.refresh_source_anchors(tmp_path)
    gone = store.get(comment.id)
    assert (gone.resolved_source, gone.stale) == (ResolvedSource("paper.tex", 3, 3), False)


def test_a_comment_goes_stale_only_when_its_file_is_gone(store, tmp_path):
    source = tmp_path / "paper.tex"
    comment = _followed(store, source, "Some words.\n", (1, 5), (1, 10))
    source.unlink()
    store.refresh_source_anchors(tmp_path)
    assert store.get(comment.id).stale
    assert len(list((store.path.parent / "anchor-texts").glob("*.txt"))) == 1


def test_a_comment_placed_anew_follows_edits_from_the_text_it_was_placed_on(store, tmp_path):
    """A comment put on other words of a changed file, as a thread from Overleaf is placed,
    is moved by the next edit from the text it was placed on, not from the one before."""
    source = tmp_path / "paper.tex"
    comment = _followed(store, source, "AAAAA BBBBB CCCCC DDDDD.\n", (1, 6), (1, 11))
    placed = "CCCCC DDDDD AAAAA ZZZZZ.\n"
    source.write_text(placed, encoding="utf-8", newline="")
    at = placed.index("ZZZZZ")
    store.place(comment.id, store.get(comment.id).anchor, ResolvedSource("paper.tex", 1, 1, at, at + 5),
                capture_source_selector(source, 1, 1, column_start=at, column_end=at + 5), placed)
    store.refresh_source_anchors(tmp_path)
    assert store.get(comment.id).source_selector.exact == "ZZZZZ"
    moved, words = _after(store, source, "More. " + placed, comment)
    assert (moved.resolved_source, words) == (ResolvedSource("paper.tex", 1, 1, at + 6, at + 11), "ZZZZZ")


def test_a_reply_answers_its_thread_as_far_as_the_agent_had_been_handed_it(store: CommentStore):
    """A reply that says how far the agent had been handed the thread answers up to
    there, so the reviewer's word written after that and before the reply still waits.
    The reply that has it answers it. A reply that says nothing answers what stands
    before it, and the stamp is kept in the store."""
    asked = store.add(PaperAnchor(), "Ask")
    more = store.reply(asked.id, "More", author="human")
    early = store.reply(asked.id, "Answer", author="agent", read_until=asked.thread[-1].at)
    assert [entry.text for entry in early.waiting()] == ["More"]
    assert [entry.text for entry in CommentStore(store.path).get(asked.id).waiting()] == ["More"]
    late = store.reply(asked.id, "And that", author="agent", read_until=more.thread[-1].at)
    assert late.waiting() == []

    plain = store.add(PaperAnchor(), "Ask")
    store.reply(plain.id, "More", author="human")
    assert store.reply(plain.id, "Answer", author="agent").waiting() == []


def test_a_reply_sent_from_a_draft_answers_only_what_came_before_the_draft(store: CommentStore, monkeypatch):
    """The agent drafts a reply for Overleaf, the reviewer asks for something else in the thread,
    then sends the draft. The draft answered what came before it, and the reviewer's request
    written while it waited still waits for the agent. A reply sent with no draft answers what
    came before it."""
    clock = {"now": "2026-01-01T00:00:00+00:00"}
    monkeypatch.setattr("tex_mcp_web.comments._now", lambda: clock["now"])
    comment = store.add(PaperAnchor(), "why?", name="Ann")
    clock["now"] = "2026-01-01T00:01:00+00:00"
    store.draft_overleaf(comment.id, store.get(comment.id).updated, OverleafDraft("Because."), {})
    clock["now"] = "2026-01-01T00:02:00+00:00"
    store.reply(comment.id, "Also fix the caption.", author="human")
    clock["now"] = "2026-01-01T00:03:00+00:00"
    store.sent_to_overleaf(comment.id, "Because.", "", store.get(comment.id).overleaf_draft)
    assert store.get(comment.id).thread[-1].draft_at == "2026-01-01T00:01:00+00:00"
    assert [entry.text for entry in store.get(comment.id).waiting(on_overleaf=True)] == ["Also fix the caption."]
    # The record keeps it.
    assert [entry.text for entry in CommentStore(store.path).get(comment.id).waiting(on_overleaf=True)] == [
        "Also fix the caption."]
    # Typed without a draft, a sent reply answers what came before it.
    other = store.add(PaperAnchor(), "and where?", name="Ann")
    clock["now"] = "2026-01-01T00:04:00+00:00"
    store.reply(other.id, "Check the table too.", author="human")
    clock["now"] = "2026-01-01T00:05:00+00:00"
    store.sent_to_overleaf(other.id, "Here.", "", None)
    assert store.get(other.id).waiting(on_overleaf=True) == []


def test_the_agents_wording_never_replaces_a_message_the_reviewer_wrote(store: CommentStore, monkeypatch):
    """A first message for Overleaf that the reviewer wrote stays as they wrote it. The agent's
    wording for it comes into the thread as the agent's private reply, which answers the
    reviewer's note, and the reviewer's message has no draft of the agent's to reject. A draft
    the agent wrote is still replaced by its next one."""
    clock = {"now": "2026-01-01T00:00:00+00:00"}
    monkeypatch.setattr("tex_mcp_web.comments._now", lambda: clock["now"])
    comment = store.add(PaperAnchor(), "make it polite", for_overleaf=True)
    clock["now"] = "2026-01-01T00:01:00+00:00"
    store.draft_overleaf(comment.id, store.get(comment.id).updated, OverleafDraft("Is this right?", mine=True), {})
    clock["now"] = "2026-01-01T00:02:00+00:00"
    store.draft_overleaf(comment.id, store.get(comment.id).updated, OverleafDraft("Could you check this, please?"), {})
    kept = CommentStore(store.path).get(comment.id)
    assert (kept.overleaf_draft.text, kept.overleaf_draft.mine) == ("Is this right?", True)
    assert [(entry.author, entry.text) for entry in kept.thread] == [
        ("human", "make it polite"),
        ("agent", "Suggested wording for the message on Overleaf:\nCould you check this, please?")]
    assert kept.waiting() == []
    with pytest.raises(ValueError):
        store.reject_draft(comment.id, kept.updated, new_thread=True)
    # The agent's own draft is the agent's to redraft.
    other = store.add(PaperAnchor(), "draft a question", for_overleaf=True)
    store.draft_overleaf(other.id, store.get(other.id).updated, OverleafDraft("First wording."), {})
    store.draft_overleaf(other.id, store.get(other.id).updated, OverleafDraft("Second wording."), {})
    assert store.get(other.id).overleaf_draft.text == "Second wording."
    assert [entry.author for entry in store.get(other.id).thread] == ["human"]


def test_canonicalize_pdf_selection_finds_a_letter_whose_accent_the_browser_reads_after_it(
    tmp_path: Path,
):
    """An accent over a letter, as a bar or a hat in math, is a mark of its own in the PDF's
    text: PyMuPDF reads it before the letter and the browser's reader after it, with a space
    before the subscript."""
    pdf = tmp_path / "hat.pdf"
    make_pdf(pdf, "the height \u00afTi and the drift \u00afPi of each tide")
    whole = PageSelection(page=1, bbox=(72.0, 72.0, 400.0, 192.0), rects=[(72.0, 72.0, 400.0, 192.0)])

    canonical = canonicalize_pdf_selection(pdf, "T\u00af i and the drift P\u00af i of each", whole)

    assert canonical is not None
    assert canonical[0] == "\u00afTi and the drift \u00afPi of each"


def test_a_file_lock_is_held_against_another_handle_and_given_back(tmp_path) -> None:
    """The lock the server and the comment store take works on every system: a second
    taker is refused while it is held, and takes it once it is given back."""
    from tex_mcp_web.shared import filelock

    path = tmp_path / "server.lock"
    with path.open("a") as held, path.open("a") as other:
        filelock.lock(held, wait=False)
        with pytest.raises(BlockingIOError):
            filelock.lock(other, wait=False)
        filelock.unlock(held)
        filelock.lock(other, wait=False)
        filelock.unlock(other)


def test_a_process_that_is_gone_has_no_session_above_it() -> None:
    """The session lookup walks up from a process by what the system says of it, and one
    that is gone, or under no Claude Code process, has no monitor to find."""
    import subprocess
    import sys

    from tex_mcp_web.shared import plugin_monitor

    ended = subprocess.Popen([sys.executable, "-c", "pass"], stdin=subprocess.DEVNULL)
    ended.wait()
    assert plugin_monitor.session_of(ended.pid) is None


def test_a_parent_pid_taken_again_by_a_younger_process_ends_the_walk(monkeypatch) -> None:
    """Windows names a process's creator by pid after the creator has exited, and a younger
    process, even one below, can have that pid by then. Such a parent, here this test's own
    process above its parent, is no parent, or when both started within one tick of the clock,
    leads to a pid the walk has passed. Either way the walk ends instead of going round."""
    import os

    import psutil

    from tex_mcp_web.shared import plugin_monitor

    me, parent = os.getpid(), os.getppid()
    real_ppid = psutil.Process.ppid
    asked = []

    def ppid(process):
        asked.append(process.pid)
        assert len(asked) < 20, "the walk goes round"
        return me if process.pid == parent else real_ppid(process)

    monkeypatch.setattr(psutil.Process, "ppid", ppid)
    plugin_monitor.session_of(me)
    assert asked == [me, parent]


def test_the_monitor_looks_for_its_session_from_the_process_it_is_told(monkeypatch) -> None:
    """Where a monitor's own parents do not lead to Claude Code, its launcher names a process
    that does, and with no session above that one the monitor ends at once."""
    from tex_mcp_web.shared import monitor, plugin_monitor
    from tex_mcp_web.tool import TOOL

    asked = []
    monkeypatch.setattr(plugin_monitor, "session_of", lambda pid: asked.append(pid))
    monitor.main(TOOL, ["--from", "4242"])
    assert asked == [4242]


def test_a_rewritten_word_stays_when_the_same_word_is_elsewhere():
    """A word replaced where a comment sits keeps the comment there, though the same word
    still occurs once further on: that one was in the text all along and is not the
    comment's word moved."""
    from tex_mcp_web.comments import follow_edits

    base = "First, it alters the graph.\nLater, a shape also alters the rules.\n"
    now = "First, it changes the graph.\nLater, a shape also alters the rules.\n"
    start = base.index("alters")
    (resolved, selector, edited), = follow_edits(
        base, now, {"c": ResolvedSource("paper.tex", 1, 1, start, start + len("alters"))}).values()
    assert resolved.line_start == 1
    assert selector.exact == "changes"
    assert edited


def test_a_moved_paragraph_still_takes_its_comment():
    from tex_mcp_web.comments import follow_edits

    para = "A paragraph that the author moves to the end of the section."
    base = f"{para}\nOther text here.\nMore text.\n"
    now = f"Other text here.\nMore text.\n{para}\n"
    (resolved, selector, edited), = follow_edits(
        base, now, {"c": ResolvedSource("paper.tex", 1, 1, 0, len(para))}).values()
    assert selector.exact == para
    assert resolved.line_start == 3
    assert not edited
