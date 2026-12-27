"""PyMuPDF without its page analysis, for every module that reads a PDF.

Since version 2, importing pymupdf also loads its layout models and its Markdown writer, and with
them numpy and onnxruntime, which start a thread for every core each. Nothing here uses either, and
on a machine with many cores they were most of a server's memory and of the time it took to start.
pymupdf goes on without a part whose import fails, so the two fail while it is imported, and only
then: a later import of either works as usual. A version that loads them on first use, as 2.3 does,
loads them as soon as its attributes "layout" or "pymupdf4llm" are asked for, so neither is here.
"""

import sys

_LEFT_OUT = [name for name in ("pymupdf.layout", "pymupdf4llm") if name not in sys.modules]
for _name in _LEFT_OUT:
    sys.modules[_name] = None  # type: ignore[assignment]
try:
    import pymupdf
finally:
    for _name in _LEFT_OUT:
        sys.modules.pop(_name, None)

# The Markdown writer also sets how pymupdf reads the height of a line, which the places kept with
# the comments were read by, and quiets its messages. A pymupdf that loads it as it is imported is
# set the same here; vars() tells, where hasattr() would load it.
if "pymupdf4llm" in vars(pymupdf):
    pymupdf.TOOLS.unset_quad_corrections(True)
    pymupdf.TOOLS.mupdf_display_errors(False)
    pymupdf.TOOLS.mupdf_display_warnings(False)

__all__ = ["pymupdf"]
