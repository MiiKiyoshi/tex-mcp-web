"""LaTeX compiler wrapper with error/warning parsing."""

import asyncio
import re
import shutil
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from .pdf_library import pymupdf
from .synctex import has_synctex_record


@dataclass
class CompileMessage:
    """A compiler error or warning with source location and context.

    Attributes:
        file: Source file name (relative to work directory).
        line: Line number (1-indexed), or None if unknown.
        message: Human-readable error/warning text.
        type: Either "error" or "warning".
        context: Optional list of surrounding source lines for context.
            The error line is marked with >>> ... <<< markers.
    """

    file: str
    line: int | None
    message: str
    type: Literal["error", "warning"]
    context: list[str] | None = None


@dataclass
class CompileResult:
    """Result of a TeX/Markdown compilation run.

    Attributes:
        success: Whether compilation succeeded (exit code 0 and PDF exists).
        errors: List of error messages parsed from compiler output.
        warnings: List of warning messages parsed from compiler output.
        output_file: Path to generated PDF, or None if compilation failed.
        timestamp: UTC time when compilation finished.
        duration_seconds: Wall-clock time for compilation.
        log_output: Full compiler stdout/stderr for debugging.
        pages_changed: PDF pages whose extracted text changed in the daemon.
        layout: Where the body ends and which paragraphs end in a short line
            (see layout.check), for a PDF built from TeX.
    """

    success: bool
    errors: list[CompileMessage] = field(default_factory=list)
    warnings: list[CompileMessage] = field(default_factory=list)
    output_file: Path | None = None
    timestamp: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    duration_seconds: float = 0.0
    log_output: str = ""
    pages_changed: list[int] = field(default_factory=list)
    layout: dict = field(default_factory=dict)
    # The main file is not in the folder, so nothing was built.
    no_main: bool = False


# Patterns for parsing LaTeX log output
WARNING_PATTERN = re.compile(
    r"^(?:LaTeX|Package|Class)\s+(?:\w+\s+)?Warning:\s*(?P<msg>.+?)$",
    re.MULTILINE | re.IGNORECASE,
)
LINE_WARNING_PATTERN = re.compile(
    r"(?P<msg>.+?)\s+on\s+input\s+line\s+(?P<line>\d+)",
    re.IGNORECASE,
)
UNDERFULL_OVERFULL_PATTERN = re.compile(
    r"^(?P<type>Underfull|Overfull)\s+\\[hv]box\s+.+?at\s+lines?\s+(?P<line>\d+)",
    re.MULTILINE,
)
# MiKTeX ends each program's output with a reminder such as "major issue: So far, you have
# not checked for MiKTeX updates.", which says nothing about the paper.
MIKTEX_UPDATE_REMINDER = re.compile(
    r"^[^\n]*\bissue: So far,[^\n]*\bchecked for[^\n]*\bupdates\b[^\n]*(?:\n|$)",
    re.MULTILINE | re.IGNORECASE,
)

# Whitelist of allowed compilers for security
ALLOWED_COMPILERS = frozenset({
    "auto",
    "latexmk",
    "pdflatex",
    "xelatex",
    "lualatex",
    "pandoc",
})


def _detect_compiler(main_file: Path) -> str:
    """Detect the appropriate compiler based on file extension."""
    ext = main_file.suffix.lower()
    if ext in (".md", ".markdown", ".txt"):
        return "pandoc"
    return "latexmk"


def _get_compiler_command(
    compiler: str,
    main_file: Path,
    work_dir: Path,
    *,
    force_rebuild: bool = False,
) -> list[str]:
    """Build the compiler command."""
    # Validate compiler against whitelist for security
    if compiler not in ALLOWED_COMPILERS:
        raise ValueError(f"Unknown compiler: {compiler}")

    if compiler == "auto":
        compiler = _detect_compiler(main_file)

    main_file_relative = main_file.relative_to(work_dir) if main_file.is_absolute() else main_file

    # Defence-in-depth: reject paths that look like flags or path-traversal.
    # A malicious .tex-mcp-web.yaml could set main: "--shell-escape paper.tex"
    # which latexmk would parse as a flag, enabling \write18 RCE via a
    # supply-chain compromise of the config file.
    rel_str = str(main_file_relative)
    if rel_str.startswith("-"):
        raise ValueError(f"main file path may not start with '-': {rel_str!r}")
    if ".." in main_file_relative.parts:
        raise ValueError(f"main file path may not contain '..': {rel_str!r}")

    if compiler == "pandoc":
        return [
            "pandoc",
            str(main_file_relative),
            "-o",
            output_pdf(main_file, work_dir).name,
        ]
    elif compiler == "latexmk":
        command = [
            "latexmk",
            "-pdf",
            "-interaction=nonstopmode",
            "-synctex=1",
            "-file-line-error",
            # The PDF is built beside the main file, where the page looks for it, also when
            # the paper's .latexmkrc sets $out_dir to another folder.
            "-outdir=.",
        ]
        if force_rebuild:
            command.append("-g")
        command.append(str(main_file_relative))
        return command
    elif compiler in ("pdflatex", "xelatex", "lualatex"):
        return [
            compiler,
            "-interaction=nonstopmode",
            "-synctex=1",
            "-file-line-error",
            str(main_file_relative),
        ]
    else:
        raise ValueError(f"Unknown compiler: {compiler}")


def _unwrap_log(log_output: str) -> str:
    """Rejoin log lines that TeX hard-wrapped at max_print_line (79 chars).

    Without this, messages like "... \\author macro! on\ninput line 96."
    are cut at the wrap point and lose their tail.
    """
    lines = log_output.splitlines()
    out: list[str] = []
    buf = ""
    for line in lines:
        buf += line
        if len(line) < 79:
            out.append(buf)
            buf = ""
    if buf:
        out.append(buf)
    return "\n".join(out)


def _parse_errors(log_output: str, main_file: str) -> list[CompileMessage]:
    """Parse errors from LaTeX log output."""
    errors = []

    # Look for standard LaTeX errors (! Error message)
    for match in re.finditer(r"^!\s*(.+?)$", log_output, re.MULTILINE):
        msg = match.group(1).strip()
        # Try to find the line number from context
        line = None
        context = log_output[max(0, match.start() - 200) : match.end() + 200]
        line_match = re.search(r"l\.(\d+)", context)
        if line_match:
            line = int(line_match.group(1))

        errors.append(CompileMessage(file=main_file, line=line, message=msg, type="error"))

    # Look for file:line:error format
    for match in re.finditer(r"^([^\s:]+\.tex):(\d+):\s*(.+?)$", log_output, re.MULTILINE):
        errors.append(
            CompileMessage(
                file=match.group(1),
                line=int(match.group(2)),
                message=match.group(3).strip(),
                type="error",
            )
        )

    return errors


def _parse_warnings(log_output: str, main_file: str) -> list[CompileMessage]:
    """Parse warnings from LaTeX log output."""
    warnings = []

    # Standard LaTeX/Package warnings
    for match in WARNING_PATTERN.finditer(log_output):
        msg = match.group("msg").strip()
        line = None
        line_match = LINE_WARNING_PATTERN.search(msg)
        if line_match:
            line = int(line_match.group("line"))
            msg = line_match.group("msg").strip()

        warnings.append(CompileMessage(file=main_file, line=line, message=msg, type="warning"))

    # Underfull/Overfull box warnings
    for match in UNDERFULL_OVERFULL_PATTERN.finditer(log_output):
        warnings.append(
            CompileMessage(
                file=main_file,
                line=int(match.group("line")),
                message=f"{match.group('type')} box",
                type="warning",
            )
        )

    return warnings


def _parse_pandoc_errors(stderr: str) -> list[CompileMessage]:
    """Parse errors from pandoc stderr output."""
    if not stderr.strip():
        return []
    return [CompileMessage(file="", line=None, message=stderr.strip()[:200], type="error")]


def _pdf_validation_error(pdf_path: Path) -> str | None:
    """Return why *pdf_path* cannot be served, or ``None`` for a real PDF page."""
    if not pdf_path.is_file():
        return "Output PDF was not produced"
    try:
        with pymupdf.open(pdf_path) as document:
            if document.page_count < 1:
                return "Output PDF has no pages"
            document.load_page(0)
    except Exception as error:
        return f"Output PDF could not be parsed: {error}"
    return None


def output_pdf(main_file: Path, work_dir: Path) -> Path:
    """Where a build of *main_file* leaves its PDF. Every compiler runs in *work_dir*: a TeX
    engine names its PDF after the main file, and pandoc is told the same name."""
    return work_dir / (main_file.stem + ".pdf")


def earlier_pdf(main_file: Path, work_dir: Path) -> Path | None:
    """The PDF an earlier build left where the next build writes it, when it is one that
    compile_tex would report as built; None otherwise."""
    pdf_path = output_pdf(main_file, work_dir)
    return pdf_path if _pdf_validation_error(pdf_path) is None else None


def _compiler_output_tail(output: str, limit: int = 2000) -> str:
    """Keep the useful end of otherwise unparsed compiler output."""
    output = output.strip()
    if len(output) <= limit:
        return output
    return "…" + output[-limit:]


def enrich_error_context(
    messages: list[CompileMessage], work_dir: Path, window: int = 5
) -> None:
    """Attach surrounding source lines to each message that has a file and line.

    For each message, reads +/-*window* lines around the error line from the
    source file on disk and stores them in ``message.context``.  The error
    line itself is marked with ``>>> ... <<<`` markers.

    Args:
        messages: List of :class:`CompileMessage` to enrich (modified in place).
        work_dir: Working directory used to resolve relative file paths.
        window: Number of context lines above and below the error line.
    """
    # Cache file contents to avoid re-reading the same file for multiple errors
    file_cache: dict[str, list[str]] = {}

    for msg in messages:
        if not msg.file or msg.line is None:
            continue

        # Resolve the source file path
        file_path = work_dir / msg.file
        if not file_path.is_file():
            continue

        # Read and cache file lines
        cache_key = str(file_path)
        if cache_key not in file_cache:
            try:
                text = file_path.read_text(encoding="utf-8", errors="replace")
                file_cache[cache_key] = text.splitlines()
            except OSError:
                continue

        lines = file_cache[cache_key]
        total = len(lines)

        # msg.line is 1-based
        error_idx = msg.line - 1
        if error_idx < 0 or error_idx >= total:
            continue

        start = max(0, error_idx - window)
        end = min(total, error_idx + window + 1)

        context_lines: list[str] = []
        for i in range(start, end):
            if i == error_idx:
                context_lines.append(f">>> {lines[i]} <<<")
            else:
                context_lines.append(lines[i])

        msg.context = context_lines


async def _communicate(process: "asyncio.subprocess.Process") -> tuple[bytes, bytes | None]:
    """Collect output, killing the compiler when the caller is cancelled.

    A shutdown during a build would otherwise leave latexmk running and its
    pipes to be closed after the event loop is gone.
    """
    try:
        return await process.communicate()
    except asyncio.CancelledError:
        process.kill()
        await process.wait()
        raise


_FDB_SOURCE_RE = re.compile(r'^\s+"((?:[^"\\]|\\.)*)"\s+\S+\s+\S+\s+\S+\s+"((?:[^"\\]|\\.)*)"\s*$')


def source_dependencies(main_file: Path, work_dir: Path) -> list[Path]:
    """Source files the last latexmk run read, from its own dependency record.

    latexmk writes ``<main>.fdb_latexmk`` on every run (its ``-recorder`` default).
    A source line there is ``  "path" mtime size md5 "generator"``; generated files
    name the rule that made them (``"pdflatex"``, ``"bibtex main"``), sources carry an
    empty generator. Paths are as latexmk saw them, relative to the run directory or
    absolute; only files under ``work_dir`` are returned. No record means no sources.
    """
    record = work_dir / (main_file.stem + ".fdb_latexmk")
    try:
        lines = record.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    root = work_dir.resolve()
    found: list[Path] = []
    for line in lines:
        match = _FDB_SOURCE_RE.match(line)
        if match is None or match.group(2) != "":
            continue
        path = (root / match.group(1).replace('\\"', '"')).resolve()
        if root in path.parents and path not in found:
            found.append(path)
    return found


async def compile_tex(
    main_file: Path,
    compiler: str = "latexmk",
    work_dir: Path | None = None,
) -> CompileResult:
    """Compile a TeX or markdown file asynchronously.

    Args:
        main_file: Path to main .tex/.md/.txt file.
        compiler: Compiler to use (auto, latexmk, pdflatex, xelatex, lualatex, pandoc).
        work_dir: Working directory for compilation. Defaults to main_file's parent.

    Returns:
        CompileResult with success status, errors, warnings, and output info.
    """
    if work_dir is None:
        work_dir = main_file.parent

    if not main_file.is_file():
        return CompileResult(
            success=False,
            errors=[CompileMessage(file=main_file.name, line=None,
                                   message=f"{main_file.name} is not in this folder", type="error")],
            no_main=True,
        )

    # Resolve "auto" to actual compiler
    resolved_compiler = compiler
    if compiler == "auto":
        resolved_compiler = _detect_compiler(main_file)

    start_time = datetime.now(timezone.utc)
    is_pandoc = resolved_compiler == "pandoc"
    pdf_path = output_pdf(main_file, work_dir)
    # latexmk calls a PDF up to date though it was built outside without SyncTeX.
    force_rebuild = resolved_compiler == "latexmk" and (
        _pdf_validation_error(pdf_path) is not None
        or not has_synctex_record(pdf_path)
    )

    try:
        cmd = _get_compiler_command(
            compiler,
            main_file,
            work_dir,
            force_rebuild=force_rebuild,
        )
    except ValueError as exc:
        return CompileResult(
            success=False,
            errors=[
                CompileMessage(
                    file=str(main_file),
                    line=None,
                    message=str(exc),
                    type="error",
                )
            ],
        )

    # Check if compiler exists, once the file's name is known to be no flag: that
    # check does not depend on what is installed.
    cmd_name = resolved_compiler.split()[0] if " " in resolved_compiler else resolved_compiler
    if shutil.which(cmd_name) is None:
        return CompileResult(
            success=False,
            errors=[
                CompileMessage(
                    file=str(main_file),
                    line=None,
                    message=f"Compiler '{resolved_compiler}' not found in PATH",
                    type="error",
                )
            ],
        )

    try:
        if is_pandoc:
            process = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=work_dir,
                # Not the server's own input, which is the pipe the agent talks to it through.
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await _communicate(process)
            log_output = stdout.decode("utf-8", errors="replace")
            stderr_text = stderr.decode("utf-8", errors="replace")
        else:
            process = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=work_dir,
                # Not the server's own input, which is the pipe the agent talks to it through.
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            stdout, _ = await _communicate(process)
            log_output = stdout.decode("utf-8", errors="replace")
            stderr_text = ""
        # Errors and warnings are read from the output without MiKTeX's update reminder.
        said = MIKTEX_UPDATE_REMINDER.sub("", log_output)

        end_time = datetime.now(timezone.utc)

        pdf_error = _pdf_validation_error(pdf_path)
        success = process.returncode == 0 and pdf_error is None

        if is_pandoc:
            errors = _parse_pandoc_errors(stderr_text) if not success else []
            warnings = []
        else:
            unwrapped = _unwrap_log(said)
            errors = _parse_errors(unwrapped, str(main_file.name))
            # latexmk runs the engine until the references settle, and each pass prints the
            # warnings it met, a reference not yet defined among them. The warnings that stand
            # are the last pass's, which its log file holds.
            final_log = work_dir / f"{main_file.stem}.log"
            if final_log.is_file() and final_log.stat().st_mtime >= start_time.timestamp():
                standing = _unwrap_log(final_log.read_text(encoding="utf-8", errors="replace"))
            else:
                standing = unwrapped
            warnings = _parse_warnings(standing, str(main_file.name))

        if process.returncode != 0 and not errors:
            raw_output = "\n".join(part for part in (said, stderr_text) if part)
            tail = _compiler_output_tail(raw_output)
            message = f"Compiler exited with status {process.returncode}"
            if tail:
                message += f":\n{tail}"
            errors.append(
                CompileMessage(
                    file=str(main_file.name),
                    line=None,
                    message=message,
                    type="error",
                )
            )
        if pdf_error is not None:
            errors.append(
                CompileMessage(
                    file=pdf_path.name,
                    line=None,
                    message=pdf_error,
                    type="error",
                )
            )

        # Enrich errors and warnings with surrounding source lines
        enrich_error_context(errors, work_dir)
        enrich_error_context(warnings, work_dir)

        return CompileResult(
            success=success,
            errors=errors,
            warnings=warnings,
            output_file=pdf_path if pdf_error is None else None,
            timestamp=end_time,
            duration_seconds=(end_time - start_time).total_seconds(),
            log_output=log_output,
        )

    except Exception as e:
        return CompileResult(
            success=False,
            errors=[
                CompileMessage(
                    file=str(main_file),
                    line=None,
                    message=f"Compilation failed: {e}",
                    type="error",
                )
            ],
        )


def check_compiler_available(compiler: str, main_file: Path | None = None) -> bool:
    """Check if a compiler is available in PATH.

    Args:
        compiler: Compiler name or "auto".
        main_file: Main file path (needed to resolve "auto").
    """
    if compiler == "auto":
        if main_file is None:
            # Can't resolve auto without main_file; assume latexmk
            compiler = "latexmk"
        else:
            compiler = _detect_compiler(main_file)
    cmd = compiler.split()[0] if " " in compiler else compiler
    return shutil.which(cmd) is not None
