import json
import re
from types import SimpleNamespace
from pathlib import Path

import pytest

from tex_mcp_web.translate import (
    Paragraph,
    TranslationStore,
    Translator,
    build_request,
    load_glossary,
    paragraph_key,
    fit_lines,
    parse_reply,
    split_paragraphs,
    store_name,
    system_prompt,
)

SOURCE = """% ====
% A plan kept in a comment: never translated.
% ====

First paragraph has some words
that continue here. % inline note
\\begin{figure}[t]
\\end{figure}

\\label{sec:x}

Second paragraph with 50\\% savings and more words.
"""


def test_split_paragraphs_drops_comments_and_command_only_blocks():
    paragraphs = split_paragraphs(SOURCE, "tex/a.tex")
    assert [(p.line_start, p.line_end) for p in paragraphs] == [(5, 6), (12, 12)]
    assert "inline note" not in paragraphs[0].text
    assert "plan" not in paragraphs[0].text
    assert "50\\% savings" in paragraphs[1].text


def test_a_float_gives_only_its_caption_at_the_caption_lines():
    source = """Words before the float stay here.
\\begin{figure}[t]
    \\centering
    \\begin{tikzpicture}
        \\node at (0, 0) {left side: power in both rails};

        \\draw (0, 0) -- (1, 1) node {right side of the drawing};
    \\end{tikzpicture}
    \\caption[Short]{Euler paths of a {\\it NAND2} gate,
    % a note kept in a comment
    with more of the caption here.}
    \\label{fig:euler}
\\end{figure}
Words after the float stay here.

\\begin{table*}[t]
    \\caption{Results of the three benchmark runs.}
    \\begin{tabular}{l|c}
    words in a cell of the table & 12 \\\\
    \\end{tabular}
\\end{table*}
"""
    paragraphs = split_paragraphs(source, "a.tex")
    assert [(p.line_start, p.line_end) for p in paragraphs] == [(1, 1), (9, 11), (14, 14), (17, 17)]
    assert paragraphs[1].text == (
        "Euler paths of a {\\it NAND2} gate,\n    with more of the caption here.")
    assert paragraphs[3].text == "Results of the three benchmark runs."


def test_a_commented_float_marker_or_caption_is_not_one():
    source = """Some words of prose here.
% \\begin{figure}
More words of prose here.
% \\end{figure}

\\begin{figure}
% \\caption{An old caption kept in a comment.}
\\node {three words here};
\\end{figure}
"""
    paragraphs = split_paragraphs(source, "a.tex")
    assert [(p.line_start, p.line_end) for p in paragraphs] == [(1, 3)]


def test_an_unclosed_float_or_caption_keeps_the_words_around_it():
    assert [p.text for p in split_paragraphs("\\begin{figure}\nThree more words.\n", "a.tex")] == [
        "\\begin{figure}\nThree more words."]
    assert split_paragraphs("\\begin{figure}\n\\caption{Three more words.\n\\end{figure}\n", "a.tex") == []


def test_key_ignores_reflowed_whitespace():
    assert paragraph_key("a  b\nc") == paragraph_key("a b c")
    assert paragraph_key("a b c") != paragraph_key("a b d")


def test_build_request_and_parse_reply_round_trip():
    paragraphs = [Paragraph("f", 1, 1, "One two three."), Paragraph("f", 3, 3, "Four five six.")]
    prompt, ids = build_request(paragraphs, ["fusion cell"])
    assert ids == ["p1", "p2"]
    assert "fusion cell" in prompt and json.dumps("One two three.") in prompt
    reply = 'Here: {"t": {"p1": "하나 둘 셋.", "p2": " ", "p9": "x"}}'
    assert parse_reply(reply, ids) == {"p1": "하나 둘 셋."}
    with pytest.raises(ValueError):
        parse_reply("no json", ids)


def test_load_glossary_reads_term_names(tmp_path: Path):
    terms = tmp_path / "terms.md"
    terms.write_text("# Terms\n\n- standard cell (16)\n- runtime (15), also run time\n- diffusion break (6)\n", encoding="utf-8", newline="")
    assert load_glossary(terms) == ["standard cell", "runtime", "diffusion break"]
    assert load_glossary(tmp_path / "missing.md") == []


def test_only_changed_paragraphs_are_sent_again(tmp_path: Path):
    calls = []

    def runner(prompt, cwd):
        blocks = json.loads(prompt.split("Paragraphs (JSON):\n", 1)[1])
        calls.append(sorted("\n".join(lines) for lines in blocks.values()))
        return json.dumps({"t": {pid: ["KO:" + line for line in lines] for pid, lines in blocks.items()}})

    store = TranslationStore(tmp_path / "translations.json")
    translator = Translator(store, [], tmp_path, runner=runner)
    first = split_paragraphs("Alpha beta gamma.\n\nDelta epsilon zeta.\n", "a.tex")
    translator.translate(first)
    assert calls == [["Alpha beta gamma.", "Delta epsilon zeta."]]

    edited = split_paragraphs("Alpha beta gamma.\n\nDelta epsilon eta.\n", "a.tex")
    translator.translate(edited)
    assert calls[-1] == ["Delta epsilon eta."]
    assert len(calls) == 2

    translator.translate(edited)          # nothing new: no call
    assert len(calls) == 2
    reloaded = TranslationStore(tmp_path / "translations.json")
    assert reloaded.get(edited[1].key) == "KO:Delta epsilon eta."


def test_failed_call_records_error_and_retries_later(tmp_path: Path):
    attempts = []

    def runner(prompt, cwd):
        attempts.append(1)
        if len(attempts) == 1:
            raise RuntimeError("login expired")
        return json.dumps({"t": {"p1": "번역"}})

    translator = Translator(TranslationStore(tmp_path / "t.json"), [], tmp_path, runner=runner)
    paragraphs = split_paragraphs("Some words here.\n", "a.tex")
    translator.translate(paragraphs)
    assert translator.error == "login expired"
    assert translator.missing(paragraphs) == paragraphs
    translator.translate(paragraphs)
    assert translator.error is None and translator.missing(paragraphs) == []


def test_a_program_that_is_gone_is_found_without_running_the_command(tmp_path: Path, monkeypatch):
    """With every paragraph in the store, nothing would run the command: check() looks for its
    program, without running it, and says when it is gone, until a later check finds it."""
    from tex_mcp_web import translate

    store = TranslationStore(tmp_path / "t.json")
    paragraphs = split_paragraphs("Some words here.\n", "a.tex")
    store.put_many({paragraphs[0].key: "번역"})
    asked = []
    translator = Translator(store, [], tmp_path, runner=lambda prompt, cwd: asked.append(prompt),
                            command=["llm-tool", "--model", "mid"])
    monkeypatch.setattr(translate.shutil, "which", lambda name: None)
    translator.check()
    assert translator.error.startswith("llm-tool was not found on the server's PATH")
    monkeypatch.setattr(translate.shutil, "which", lambda name: f"/usr/bin/{name}")
    translator.check()
    assert translator.error is None and asked == []
    # An error from a run of the command is not check()'s to clear.
    translator.error = "llm-tool exited with 1"
    translator.check()
    assert translator.error == "llm-tool exited with 1"


def test_of_the_preamble_only_the_title_is_translated():
    """Packages and definitions before \\begin{document} are no prose: of them only the
    \\title, over one line or several, is sent, numbered by its own lines."""
    text = ("\\documentclass{article}\n\\usepackage[margin=2cm]{geometry}\n"
            "\\newcommand{\\note}[1]{a note about the text: #1}\n\n"
            "\\title{Keeping Tea Warm\n  in Four Kinds of Mug}\n\\author{A. Writer}\n\n"
            "\\begin{document}\n\\maketitle\n\nTea left on a desk cools within minutes.\n\\end{document}\n")
    paragraphs = split_paragraphs(text, "main.tex")
    assert [(p.line_start, p.line_end) for p in paragraphs] == [(5, 6), (12, 13)]
    assert paragraphs[0].text == "\\title{Keeping Tea Warm\n  in Four Kinds of Mug}"
    assert "geometry" not in " ".join(p.text for p in paragraphs)


def test_comment_line_inside_a_paragraph_does_not_split_it():
    paragraphs = split_paragraphs("Alpha beta gamma\n% a note\ndelta epsilon zeta.\n", "a.tex")
    assert [(p.line_start, p.line_end) for p in paragraphs] == [(1, 3)]
    assert paragraphs[0].text == "Alpha beta gamma\ndelta epsilon zeta."


def test_system_prompt_names_the_language_and_adds_instructions():
    prompt = system_prompt("Korean", "Keep cell names in English.\n\n  Write plainly. ")
    assert "into Korean" in prompt and "academic Korean" in prompt
    assert "- Keep cell names in English.\n- Write plainly.\n" in prompt
    assert prompt.endswith('{"t": {"<id>": ["<line 1>", "<line 2>", ...], ...}} covering every id.')
    assert "cell names" not in system_prompt("Korean")


def test_store_name_per_language():
    assert store_name("Korean") == "translations-korean.json"
    assert store_name("Brazilian Portuguese") == "translations-brazilian-portuguese.json"
    hashed = store_name("한국어")
    assert hashed.startswith("translations-") and hashed != store_name("日本語")


def _fake_run(monkeypatch, returncode=0, stdout="", stderr=""):
    """subprocess.run in the translation replaced by one that records each call."""
    from tex_mcp_web import translate

    calls = []

    def run(arguments, **options):
        calls.append((arguments, options))
        return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)

    monkeypatch.setattr(translate.subprocess, "run", run)
    return calls


def test_the_request_goes_to_the_commands_input_after_the_system_text(tmp_path, monkeypatch) -> None:
    import sys

    from tex_mcp_web.translate import run_command

    calls = _fake_run(monkeypatch, stdout="the answer")
    monkeypatch.setenv("CLAUDECODE", "1")
    assert run_command([sys.executable, "--flag"], "the paragraphs", tmp_path, "the rules") == "the answer"
    [(arguments, options)] = calls
    assert arguments[1:] == ["--flag"]
    assert options["input"] == "the rules\n\n--- Request ---\n\nthe paragraphs"
    assert options["stdin"] is None and options["cwd"] == tmp_path
    assert "CLAUDECODE" not in options["env"]                         # the session's own marker


def test_a_prompt_placeholder_takes_the_request_and_the_input_is_closed(tmp_path, monkeypatch) -> None:
    import subprocess
    import sys

    from tex_mcp_web.translate import run_command

    calls = _fake_run(monkeypatch, stdout="the answer")
    run_command([sys.executable, "ask", "--message={prompt}"], "the paragraphs", tmp_path, "the rules")
    [(arguments, options)] = calls
    assert arguments[1:] == ["ask", "--message=the rules\n\n--- Request ---\n\nthe paragraphs"]
    assert options["input"] is None and options["stdin"] is subprocess.DEVNULL


def test_a_failed_command_says_what_it_printed(tmp_path, monkeypatch) -> None:
    import sys

    from tex_mcp_web.translate import run_command

    _fake_run(monkeypatch, returncode=2, stdout="", stderr="  not logged in" + "x" * 400)
    with pytest.raises(RuntimeError) as failed:
        run_command([sys.executable], "words", tmp_path, "rules")
    assert str(failed.value) == ("not logged in" + "x" * 400)[:300]
    _fake_run(monkeypatch, returncode=1)
    with pytest.raises(RuntimeError, match="exited with 1"):
        run_command([sys.executable], "words", tmp_path, "rules")


def test_a_command_not_on_the_servers_path_is_named(tmp_path) -> None:
    from tex_mcp_web.translate import run_command

    with pytest.raises(RuntimeError, match="no-such-llm-tool was not found on the server's PATH"):
        run_command(["no-such-llm-tool", "--model", "mid"], "words", tmp_path, "rules")


def test_a_stand_in_command_translates_through_its_input_and_chatter_around_the_json(tmp_path) -> None:
    """A real child process: a script that reads the request on its input and wraps its
    answer in a line of its own and a code fence, as LLM tools do."""
    import sys

    script = tmp_path / "stand_in.py"
    script.write_text(
        "import json, sys\n"
        "request = sys.stdin.read()\n"
        "assert request.startswith('You translate paragraphs')\n"
        "blocks = json.loads(request.split('Paragraphs (JSON):\\n', 1)[1])\n"
        "print('Here is the translation:')\n"
        "print('```json')\n"
        "print(json.dumps({'t': {pid: ['KO ' + line for line in lines] for pid, lines in blocks.items()}}))\n"
        "print('```')\n", encoding="utf-8")
    translator = Translator(TranslationStore(tmp_path / "t.json"), [], tmp_path,
                            language="Korean", command=[sys.executable, str(script)])
    paragraphs = split_paragraphs("Alpha beta gamma.\n\nDelta epsilon zeta.\n", "a.tex")
    translator.translate(paragraphs)
    assert translator.error is None
    assert [translator.store.get(p.key) for p in paragraphs] == ["KO Alpha beta gamma.", "KO Delta epsilon zeta."]


def test_a_reply_without_json_shows_what_was_printed():
    with pytest.raises(ValueError, match="no JSON object in the reply: I cannot help"):
        parse_reply("I cannot help with that.", ["p1"])
    with pytest.raises(ValueError, match=re.escape("no JSON object in the reply: {not json}")):
        parse_reply("{not json}", ["p1"])
    with pytest.raises(ValueError, match="it printed nothing"):
        parse_reply("", ["p1"])
    assert parse_reply('Sure.\n```json\n{"t": {"p1": "번역"}}\n```', ["p1"]) == {"p1": "번역"}


def test_the_label_is_the_commands_first_word_and_the_model_it_names():
    from tex_mcp_web.translate import command_label

    assert command_label(["llm-tool", "-p", "--model", "mid"]) == "llm-tool · mid"
    assert command_label(["llm-tool", "--model=mid-2"]) == "llm-tool · mid-2"
    assert command_label(["llm-tool", "run", "-m", "provider/mid"]) == "llm-tool · provider/mid"
    assert command_label(["/opt/tools/bin/llm-tool", "-m", "mid"]) == "llm-tool · mid"
    assert command_label(["llm-tool", "run"]) == "llm-tool"
    assert command_label(["llm-tool", "--model"]) == "llm-tool"


def test_a_path_as_git_bash_gives_it_is_read_as_windows_names_it():
    """An agent on Windows works in Git Bash, where a program's path reads /c/Users/....
    Windows does not know that form, so the drive letter is put back before the program is
    looked for. Other names, and every name on other systems, are left as they are."""
    from tex_mcp_web.translate import _windows_path

    assert _windows_path("/c/Users/me/.local/bin/tool", windows=True) == "C:/Users/me/.local/bin/tool"
    assert _windows_path("C:/Users/me/tool.exe", windows=True) == "C:/Users/me/tool.exe"
    assert _windows_path("tool", windows=True) == "tool"
    assert _windows_path("/c/Users/me/tool", windows=False) == "/c/Users/me/tool"


def test_a_program_that_is_missing_is_told_by_how_it_was_named(tmp_path):
    """A program named by a path that leads nowhere does not exist: the PATH has no part in
    it. One named by a bare word was not found on the server's PATH. The label drops the
    folder and Windows' .exe."""
    from tex_mcp_web import translate

    with pytest.raises(RuntimeError, match="does not exist"):
        translate.run_command([str(tmp_path / "nowhere" / "llm")], "words", tmp_path, "rules")
    with pytest.raises(RuntimeError, match="was not found on the server's PATH"):
        translate.run_command(["no-such-program-here"], "words", tmp_path, "rules")
    assert translate.command_label(["C:\\Users\\me\\bin\\tool.exe", "-p", "--model", "small"]) == "tool · small"
    assert translate.command_label(["/usr/local/bin/tool", "-m", "small"]) == "tool · small"
    assert translate.command_label(["tool.EXE"]) == "tool"


def test_a_paragraph_is_translated_line_by_line():
    """Each source line gets its own line of translation, so the two line up; a reply with
    too few or too many lines is fitted to the source's count."""
    paragraph = split_paragraphs("One two three.\n% note\nFour five six.\n", "a.tex")[0]
    assert paragraph.numbers == (1, 3)
    prompt, ids = build_request([paragraph], [])
    assert json.dumps(["One two three.", "Four five six."]) in prompt
    assert parse_reply('{"t": {"p1": ["하나 둘 셋.", "넷 다섯 여섯."]}}', ids) == {"p1": "하나 둘 셋.\n넷 다섯 여섯."}
    assert fit_lines("a", 3) == "a\n\n" and fit_lines("a\nb\nc", 2) == "a\nb c"
