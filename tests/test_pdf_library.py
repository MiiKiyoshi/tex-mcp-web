"""PyMuPDF as the server loads it, in an interpreter of its own: the tests load it whole."""

from __future__ import annotations

import json
import os
import subprocess
import sys

CODE = """
import json, sys
import {first}
from tex_mcp_web import server
from tex_mcp_web.pdf_library import pymupdf
print(json.dumps({{"heavy": [name for name in ("numpy", "onnxruntime") if name in sys.modules],
                  "left": [name for name, module in sys.modules.items() if module is None],
                  "heights": bool(pymupdf.TOOLS.unset_quad_corrections()),
                  "writer": hasattr(pymupdf, "pymupdf4llm")}}))
"""


def loaded(first: str) -> dict:
    done = subprocess.run([sys.executable, "-c", CODE.format(first=first)], capture_output=True, check=True,
                          encoding="utf-8", env=dict(os.environ))
    # Nothing else is printed: an MCP server's output belongs to the agent.
    return json.loads(done.stdout)


def test_the_server_starts_without_the_page_analysis_of_pymupdf() -> None:
    """Its models start a thread for every core, and nothing here uses them. What they would have
    failed to import works again afterwards."""
    now = loaded("json")
    assert now["heavy"] == [] and "pymupdf.layout" not in now["left"] and "pymupdf4llm" not in now["left"]


def test_lines_are_as_high_as_in_a_pymupdf_loaded_whole() -> None:
    """The places kept with the comments were read with the setting the Markdown writer makes."""
    now, whole = loaded("json"), loaded("pymupdf")
    assert now["heights"] == whole["heights"] == whole["writer"]
