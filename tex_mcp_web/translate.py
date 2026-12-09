"""Reading aid: source paragraphs translated once and kept by their text.

The language is the one ``translation: {language: ...}`` names in the configuration, and
the command that translates is the one config.translation_command() finds: the command line
of any LLM tool that reads the request on its standard input, or where ``{prompt}`` stands in
its words, and prints the answer. A paragraph is translated only when its text has not been
translated into that language before, so a compile after an edit sends just the paragraphs
that changed.

A paragraph goes to the command as the list of its source lines, and the answer gives a list
of lines back. One with a line for each source line is kept line by line, with a key of the
lines it was made for, and shows beside them. Any other answer, and a translation kept for the
whole paragraph in one piece, shows as one block.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Sequence

from .shared import shared_file

logger = logging.getLogger(__name__)

# Paragraphs sent in one call; a page rarely holds more.
BATCH = 24
TIMEOUT = 600
# Glossary terms sent with a batch: only those its paragraphs use, at most this many.
GLOSSARY_LIMIT = 40
# Calls for a batch whose reply left paragraphs out, asking each time for those alone; one more
# when the replies gave none at all, which is mostly a model's one-off slip of the format.
TRIES = 2
TRIES_NOTHING_USABLE = 3
# Characters of the abstract sent with a batch as the paper's context, and the line that goes
# before the context in the request.
CONTEXT_LIMIT = 1200
CONTEXT_HEAD = "About the paper, for context only and not to be translated:"

SYSTEM_PROMPT = """You translate paragraphs of a research paper, written in LaTeX source, into {language} for the paper's own authors, who read the translation beside the PDF.
Rules:
- Fluent, natural academic {language}; faithful, no omissions, no additions.
- Keep the direction of comparisons, negation and the authors' degree of certainty.
- Keep technical terms, method names, metrics and acronyms as the paper writes them; never transliterate them. Translate the sentence around them naturally: a particle or ending attaches right after the term (in Korean: cache는, API를).
- Glossary terms listed in the request stay as written.
- Render LaTeX as readable text: drop formatting commands (\\textit, ~), write a citation as [*], name a reference such as Fig.~\\ref{{x}} by its kind (the figure), keep inline math as written without $ signs.
- Each paragraph comes as a JSON array of its source lines. Return an array with exactly as many strings, the i-th translating the i-th source line, so the translation lines up with the source line by line. Keep each line's own words on its line; where {language} word order forces a move, move as little as possible.
- A line that holds only LaTeX markup with nothing to read becomes an empty string.
{instructions}Return ONLY JSON: {{"t": {{"<id>": ["<line 1>", "<line 2>", ...], ...}}}} covering every id."""


def system_prompt(language: str, instructions: str | None = None) -> str:
    extra = "".join(f"- {line.strip()}\n" for line in (instructions or "").splitlines() if line.strip())
    return SYSTEM_PROMPT.format(language=language, instructions=extra)


def store_name(language: str) -> str:
    """``translations-<language>.json``; a name with no ASCII letters is hashed."""
    slug = re.sub(r"[^a-z0-9]+", "-", language.lower()).strip("-")
    return f"translations-{slug or hashlib.sha256(language.encode()).hexdigest()[:12]}.json"


@dataclass(frozen=True)
class Paragraph:
    file: str
    line_start: int
    line_end: int
    text: str
    # The source line of each of the text's lines; comment lines inside leave gaps.
    numbers: tuple[int, ...] = field(default=(), compare=False)

    @property
    def key(self) -> str:
        return paragraph_key(self.text)

    @property
    def lines_key(self) -> str:
        """The key of the text's lines: a line by line translation shows beside them only
        while the paragraph is broken into the same lines."""
        return paragraph_key(self.text.replace("\n", " \x00 "))


def paragraph_key(text: str) -> str:
    return hashlib.sha256(re.sub(r"\s+", " ", text).strip().encode("utf-8")).hexdigest()[:24]


_INLINE_COMMENT = re.compile(r"(?<!\\)%.*$")
_COMMAND = re.compile(r"\\[A-Za-z@]+\*?")


def _has_prose(text: str) -> bool:
    words = re.findall(r"[A-Za-z]{2,}", _COMMAND.sub(" ", text))
    return len(words) >= 3


_FLOAT = re.compile(r"\\begin\{(figure|table)(\*?)\}.*?\\end\{\1\2\}", re.DOTALL)
_CAPTION = re.compile(r"\\(?:sub)?caption\*?(?:\[[^\]]*\])?\{")
_COMMENT_LINE = "%"


def _argument_end(text: str, start: int) -> int | None:
    """Index of the brace closing the argument that opens just before *start*."""
    depth = 1
    index = start
    while index < len(text):
        if text[index] == "\\":
            index += 2
            continue
        if text[index] == "{":
            depth += 1
        elif text[index] == "}":
            depth -= 1
            if depth == 0:
                return index
        index += 1
    return None


def _captions_only(float_match: re.Match) -> str:
    """A figure or table blanked but for the words of its captions.

    The line breaks stay, so a caption keeps its source lines.
    """
    body = float_match.group(0)
    kept = [char if char == "\n" else " " for char in body]
    for caption in _CAPTION.finditer(body):
        end = _argument_end(body, caption.end())
        if end is not None:
            kept[caption.end():end] = body[caption.end():end]
    return "".join(kept)


def _title_of_preamble(lines: list[str]) -> list[str]:
    """*lines* with those before \\begin{document} made comment lines, all but the
    \\title's: packages and definitions are no prose to translate."""
    begin = next((i for i, line in enumerate(lines) if "\\begin{document}" in line), None)
    if begin is None:
        return lines
    kept, depth = [], 0
    for line in lines[:begin]:
        if depth == 0 and not line.lstrip().startswith("\\title"):
            kept.append("%" if line.strip() else line)
            continue
        depth += line.count("{") - line.count("}")
        kept.append(line)
    return kept + lines[begin:]


def split_paragraphs(text: str, file: str) -> list[Paragraph]:
    """Blank-line separated paragraphs with % comments removed.

    Lines that are only a comment are dropped, so notes kept in comments are never
    translated. Of a figure or table only the caption is read: a drawing's labels and a
    table's cells are not prose. Of the preamble, the lines before \\begin{document}, only
    the \\title is read. A paragraph without at least three words of prose (environment
    lines, \\label) is skipped.
    """
    paragraphs: list[Paragraph] = []
    current: list[tuple[int, str]] = []

    def flush() -> None:
        if current:
            body = "\n".join(line for _, line in current).strip()
            if _has_prose(body):
                paragraphs.append(Paragraph(file, current[0][0], current[-1][0], body,
                                            tuple(number for number, _ in current)))
            current.clear()

    uncommented = "\n".join(_COMMENT_LINE if raw.lstrip().startswith("%") else _INLINE_COMMENT.sub("", raw)
                            for raw in _title_of_preamble(text.split("\n")))
    for number, raw in enumerate(_FLOAT.sub(_captions_only, uncommented).split("\n"), start=1):
        if raw == _COMMENT_LINE:
            continue
        line = raw.rstrip()
        if not line.strip():
            flush()
            continue
        current.append((number, line))
    flush()
    return paragraphs


class TranslationStore:
    """One JSON file per language, ``{key: entry}`` by the paragraph's key. An entry is
    ``{"text": ..., "at": ...}``, a translation in one piece, or ``{"lines": [...],
    "lines_key": ..., "at": ...}``, one line for each source line of the paragraph's
    lines_key."""

    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()
        try:
            self._data: dict[str, dict] = json.loads(shared_file.read_text(path))
        except (OSError, ValueError):
            self._data = {}

    def get(self, key: str) -> dict[str, Any] | None:
        return self._data.get(key)

    def shown(self, paragraph: Paragraph) -> tuple[str | None, list[str] | None]:
        """The paragraph's translation as one text, and its lines when it shows line by line:
        made for the lines the paragraph has now. (None, None) while there is none."""
        entry = self._data.get(paragraph.key)
        if entry is None:
            return None, None
        if "lines" not in entry:
            return entry["text"], None
        lines = entry["lines"]
        return "\n".join(lines), lines if entry["lines_key"] == paragraph.lines_key else None

    def put_many(self, items: dict[str, dict[str, Any]]) -> None:
        """Keep each entry of *items*, ``{"text": ...}`` or ``{"lines": [...], "lines_key": ...}``,
        by its key, with the time."""
        if not items:
            return
        now = datetime.now(timezone.utc).isoformat()
        with self._lock:
            for key, entry in items.items():
                self._data[key] = {**entry, "at": now}
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._data, ensure_ascii=False, indent=1), encoding="utf-8")
            shared_file.replace(tmp, self.path)


def load_glossary(terms_md: Path) -> list[str]:
    """Term names from the reference term list (``- term (count), also ...``)."""
    try:
        lines = shared_file.read_text(terms_md).splitlines()
    except OSError:
        return []
    terms = []
    for line in lines:
        match = re.match(r"-\s+(.+?)\s+\(\d+\)", line)
        if match:
            terms.append(match.group(1))
    return terms


def _occurs(text: str, term: str) -> bool:
    """Whether *term* is in *text* as a word of its own, or with a plural's s or es; both
    lowercase."""
    if not term:
        return False
    for match in re.finditer(re.escape(term), text):
        if match.start() and text[match.start() - 1].isalnum():
            continue
        rest = text[match.end():]
        if rest.startswith("es") and not rest[2:3].isalnum():
            return True
        rest = rest.removeprefix("s")
        if not rest[:1].isalnum():
            return True
    return False


def _spaced(text: str) -> str:
    """*text* in lowercase, each run of spaces, line breaks and ties as one space."""
    return re.sub(r"[\s~]+", " ", text).strip().lower()


def glossary_on(glossary: list[str], paragraphs: list[Paragraph]) -> list[str]:
    """The terms of *glossary* that *paragraphs* use, also where the source breaks a term over
    two lines or ties its words: a long glossary does not lengthen every request, and a term a
    batch does not use cannot mislead its translation."""
    text = _spaced("\n".join(paragraph.text for paragraph in paragraphs))
    return [term for term in glossary if _occurs(text, _spaced(term))][:GLOSSARY_LIMIT]


_TITLE = re.compile(r"\\title\*?(?:\[[^\]]*\])?\{")
_ABSTRACT = re.compile(r"\\begin\{abstract\}(.*?)(?:\\end\{abstract\}|$)", re.DOTALL)


@dataclass(frozen=True)
class Context:
    """A part of the paper that tells a batch what the paper is about, and the source lines
    that hold it."""
    label: str
    text: str
    line_start: int
    line_end: int


def paper_context(source: str) -> list[Context]:
    """The paper's title and the start of its abstract, where the LaTeX *source* of a file
    holds them; empty when it holds neither."""
    text = "\n".join("" if line.lstrip().startswith("%") else _INLINE_COMMENT.sub("", line) for line in source.split("\n"))

    def part(label: str, start: int, end: int, words: str) -> Context:
        return Context(label, re.sub(r"\s+", " ", words).strip()[:CONTEXT_LIMIT],
                       text.count("\n", 0, start) + 1, text.count("\n", 0, end) + 1)

    parts = []
    title = _TITLE.search(text)
    end = _argument_end(text, title.end()) if title else None
    if title and end is not None:
        parts.append(part("Paper title", title.start(), end, text[title.end():end]))
    abstract = _ABSTRACT.search(text)
    if abstract and abstract.group(1).strip():
        parts.append(part("Paper abstract", abstract.start(), abstract.end(), abstract.group(1)))
    return parts


def build_request(paragraphs: list[Paragraph], glossary: list[str],
                  context: Sequence[Context] = ()) -> tuple[str, list[str]]:
    """The request for *paragraphs* of one file, and their ids in it. The parts of *context*
    go before them under CONTEXT_HEAD, except a part one of them holds: told that the paper's
    title and abstract are context only, a model leaves the paragraph that holds them
    untranslated, so a batch is told so only of words it is not to translate."""
    ids = [f"p{index + 1}" for index in range(len(paragraphs))]
    blocks = {pid: paragraph.text.split("\n") for pid, paragraph in zip(ids, paragraphs)}
    about = "".join(f"{part.label}: {part.text}\n" for part in context
                    if not any(paragraph.line_start <= part.line_end and part.line_start <= paragraph.line_end
                               for paragraph in paragraphs))
    prompt = f"{CONTEXT_HEAD}\n{about}\n" if about else ""
    used = glossary_on(glossary, paragraphs)
    if used:
        prompt += "Glossary (keep as written): " + ", ".join(used) + "\n\n"
    prompt += "Paragraphs (JSON):\n" + json.dumps(blocks, ensure_ascii=False)
    return prompt, ids


def _whole_object(reply: str) -> dict | None:
    """The JSON object the reply holds whole: in a code fence, from its first ``{``, or from
    its first ``{`` to its last ``}``."""
    decoder = json.JSONDecoder()
    start, end = reply.find("{"), reply.rfind("}")
    candidates = [body.strip().removeprefix("json").removeprefix("JSON").strip()
                  for body in reply.split("```")[1::2]]
    if start >= 0:
        candidates += [reply[start:], reply[start:end + 1]]
    for candidate in candidates:
        try:
            value, _ = decoder.raw_decode(candidate)
        except ValueError:
            continue
        if isinstance(value, dict):
            return value
    return None


def _entry(text: str, pid: str) -> Any:
    """The first whole value of ``"<pid>": ...`` in *text*, a reply whose JSON is broken
    elsewhere; None when it has none."""
    key = json.dumps(pid)
    decoder = json.JSONDecoder()
    for match in re.finditer(re.escape(key) + r"\s*:\s*", text):
        try:
            value, _ = decoder.raw_decode(text, match.end())
        except ValueError:
            continue
        if isinstance(value, (str, list)):
            return value
    return None


def parse_reply(reply: str, ids: list[str]) -> dict[str, list[str] | str]:
    """The translations of *ids* in the reply's ``{"t": {...}}``: each a list of lines, also
    one of empty lines, or a string where the reply gives one for the whole paragraph, and left
    out where the reply has no entry for it, an empty list or a blank string. A tool may wrap the object in a code fence or a line of its own. A reply
    whose JSON is broken somewhere still gives every entry that is whole, read one by one after
    its ``"t"``, so one bad entry does not cost the rest of the batch. Raises only when the
    reply has neither the object nor any such entry."""
    whole = _whole_object(reply)
    if whole is not None:
        translated = whole.get("t", whole)
        translated = translated if isinstance(translated, dict) else {}
        values = {pid: translated.get(pid) for pid in ids}
    else:
        at = reply.find('"t"')
        scope = reply[at:] if at >= 0 else reply
        values = {pid: _entry(scope, pid) for pid in ids}
        if all(value is None for value in values.values()):
            raise ValueError("no JSON object in the reply: " + (reply.strip()[:300] or "it printed nothing"))
    found: dict[str, list[str] | str] = {}
    for pid, value in values.items():
        value = [str(line).strip() for line in value] if isinstance(value, list) else str(value or "").strip()
        if value:
            found[pid] = value
    return found


def kept_entry(paragraph: Paragraph, translation: list[str] | str) -> dict[str, Any]:
    """The store's entry for *translation* of *paragraph*: line by line when it has a line
    for each source line, else one block."""
    if isinstance(translation, list) and len(translation) == paragraph.text.count("\n") + 1:
        return {"lines": translation, "lines_key": paragraph.lines_key}
    return {"text": "\n".join(translation) if isinstance(translation, list) else translation}


# Environment the review server inherits from the Claude Code session that started
# it; a child must not read the session's own effort or nesting markers.
_SESSION_ENV = ("CLAUDE_EFFORT", "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SSE_PORT")

# The word in a command's arguments that the request takes the place of.
PROMPT = "{prompt}"


def _windows_path(program: str, windows: bool = os.name == "nt") -> str:
    """*program* as Windows names it. Git Bash, the shell an agent works in there, gives a
    path as ``/c/Users/...``, which Windows itself does not know: its drive letter is put
    back as ``C:/Users/...``. Elsewhere, and for any other name, the program as given."""
    found = re.match(r"/([A-Za-z])/(.+)$", program) if windows else None
    return f"{found.group(1).upper()}:/{found.group(2)}" if found else program


def find_program(command: list[str]) -> str:
    """The program *command* names, as a path that can be run. Raises when there is none."""
    executable = shutil.which(_windows_path(command[0]))
    if executable is None:
        # A program named by its path is looked for there alone, and one named by a bare
        # word on the PATH the server was registered with, which is shorter than a shell's.
        if re.search(r"[/\\]", command[0]):
            raise RuntimeError(f"{command[0]} does not exist, or is not a program that can be run")
        raise RuntimeError(f"{command[0]} was not found on the server's PATH, "
                           "which is the shorter PATH it was registered with")
    return executable


def run_command(command: list[str], prompt: str, cwd: Path, system: str) -> str:
    """What *command* prints for one request: *system*, then *prompt*. The request goes to
    the command's standard input, or in place of ``{prompt}`` when its arguments hold it."""
    executable = find_program(command)
    request = f"{system}\n\n--- Request ---\n\n{prompt}"
    in_arguments = any(PROMPT in word for word in command[1:])
    env = {key: value for key, value in os.environ.items() if key not in _SESSION_ENV}
    completed = subprocess.run(
        [executable, *(word.replace(PROMPT, request) for word in command[1:])],
        cwd=cwd, env=env, input=None if in_arguments else request,
        stdin=subprocess.DEVNULL if in_arguments else None, capture_output=True, encoding="utf-8",
        timeout=TIMEOUT, check=False,
    )
    if completed.returncode != 0:
        raise RuntimeError((completed.stderr or completed.stdout).strip()[:300]
                           or f"{command[0]} exited with {completed.returncode}")
    return completed.stdout


def command_label(command: list[str]) -> str:
    """The command's program by its name, without its folder or Windows' ``.exe``, and the
    model it names with ``--model X``, ``--model=X`` or ``-m X``."""
    name = re.split(r"[/\\]", command[0])[-1]
    name = name[:-4] if name.lower().endswith(".exe") else name
    for index, word in enumerate(command[1:], start=1):
        if word.startswith("--model="):
            return f"{name} · {word.removeprefix('--model=')}"
        if word in ("--model", "-m") and index + 1 < len(command):
            return f"{name} · {command[index + 1]}"
    return name


class Translator:
    """Translates missing paragraphs in the background, one job at a time, with *command*,
    or with *runner* when one is given. A job reads the command and the instructions for each
    batch it sends, so those changed by use() take the next batch of a job already running."""

    def __init__(self, store: TranslationStore, glossary: list[str], workdir: Path,
                 runner: Callable[[str, Path], str] | None = None, *,
                 language: str = "English", instructions: str | None = None,
                 command: list[str] | None = None):
        self.store = store
        self.glossary = glossary
        self.workdir = workdir
        self.language = language
        self.instructions = instructions
        self.command = command
        self.system = system_prompt(language, instructions)
        self.runner = runner or (lambda prompt, cwd: run_command(self.command, prompt, cwd, self.system))
        self._lock = threading.Lock()
        self._pending: set[str] = set()
        # The paragraphs the reader asked to be translated again, by key, whose kept
        # translations show until the new ones arrive.
        self._again: set[str] = set()
        self.error: str | None = None
        # Whether *error* is check()'s, that the command's program is missing.
        self._no_program = False

    def use(self, command: list[str], instructions: str | None = None) -> None:
        """Translate with *command* and *instructions* from the next batch on. What the last
        command failed with is not said of another. Translations kept stay as they are."""
        if instructions != self.instructions:
            self.instructions = instructions
            self.system = system_prompt(self.language, instructions)
        if command != self.command:
            self.command = command
            self.error, self._no_program = None, False

    def missing(self, paragraphs: list[Paragraph]) -> list[Paragraph]:
        """The paragraphs to send, each text once: those with no translation kept, and those
        asked to be translated again."""
        seen: set[str] = set()
        out = []
        for paragraph in paragraphs:
            wanted = self.store.get(paragraph.key) is None or paragraph.key in self._again
            if wanted and paragraph.key not in seen:
                seen.add(paragraph.key)
                out.append(paragraph)
        return out

    def again(self, paragraphs: list[Paragraph]) -> int:
        """Ask for every one of *paragraphs* to be sent once more; the next translate() or
        start() sends them. Returns how many texts that is, each counted once."""
        keys = {paragraph.key for paragraph in paragraphs}
        with self._lock:
            self._again.update(keys)
        return len(keys)

    def busy(self) -> bool:
        with self._lock:
            return bool(self._pending)

    def translate(self, paragraphs: list[Paragraph], context: Sequence[Context] = ()) -> None:
        """Translate what is missing now, in the calling thread, each batch with the parts of
        *context* (paper_context() of the paragraphs' file) it does not hold itself."""
        with self._lock:
            todo = [p for p in self.missing(paragraphs) if p.key not in self._pending]
            self._pending.update(p.key for p in todo)
        try:
            problem = None
            for start in range(0, len(todo), BATCH):
                problem = self._batch(todo[start:start + BATCH], context) or problem
            self.error = problem
        except Exception as exc:  # reported to the panel; the next request retries
            logger.warning("translation failed: %s", exc)
            self.error = str(exc)
        finally:
            with self._lock:
                self._pending.difference_update(p.key for p in todo)

    def _batch(self, batch: list[Paragraph], context: Sequence[Context]) -> str | None:
        """Translate *batch*, keeping each translation as it comes. A reply that leaves
        paragraphs out, or gives nothing that can be read, is followed by a call for the
        paragraphs still missing alone. A paragraph answered with an empty line for each of its
        lines, such as one of \\input lines, has nothing to read: the second reply that says so
        is kept, and the paragraph is not asked for again. Returns why paragraphs are still
        missing, when the last reply brought none of them: the page then says so and asks again
        as for a command that failed, not at once. A call that fails raises: a missing program
        or an expired login fails again at once."""
        done: set[str] = set()
        # Paragraphs a reply of this job gave an empty line for each line of.
        empty: set[str] = set()
        kept: dict[str, dict[str, Any]] = {}
        tries, replied, problem = 0, False, None
        while tries < (TRIES_NOTHING_USABLE if replied and not done else TRIES):
            tries += 1
            left = [p for p in batch if p.key not in done]
            if not left:
                break
            prompt, ids = build_request(left, self.glossary, context)
            reply = self.runner(prompt, self.workdir)
            replied = True
            kept = {}
            try:
                found = parse_reply(reply, ids)
            except ValueError as exc:
                problem = str(exc)
                continue
            problem = None
            for pid, paragraph in zip(ids, left):
                if pid not in found:
                    continue
                entry = kept_entry(paragraph, found[pid])
                if "".join(found[pid]) or (paragraph.key in empty and "lines" in entry):
                    kept[paragraph.key] = entry
                elif "lines" in entry:
                    empty.add(paragraph.key)
            self.store.put_many(kept)
            done.update(kept)
            with self._lock:
                self._again.difference_update(kept)
        missing = sum(paragraph.key not in done for paragraph in batch)
        if missing and problem is None and not kept:
            problem = f"the reply had no translation for {missing} paragraph" + ("s" if missing > 1 else "")
        return problem

    def start(self, paragraphs: list[Paragraph], context: Sequence[Context] = ()) -> bool:
        """Start a background job for the missing paragraphs; False when none or busy."""
        if self.busy() or not self.missing(paragraphs):
            return False
        threading.Thread(target=self.translate, args=(paragraphs, context), daemon=True).start()
        return True

    def check(self) -> None:
        """Look for the command's program, without running it: while every paragraph shown was
        translated before, nothing runs the command, and this is how a program that is gone
        is found. *error* then says so, until a later check finds the program."""
        if self.command is None or self._pending:
            return
        try:
            find_program(self.command)
        except RuntimeError as exc:
            self.error, self._no_program = str(exc), True
        else:
            if self._no_program:
                self.error, self._no_program = None, False
