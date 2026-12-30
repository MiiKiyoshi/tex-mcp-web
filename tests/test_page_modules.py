"""The head of a page names every module the page loads, read from the modules themselves."""

from __future__ import annotations

import re
from pathlib import Path

from tex_mcp_web.shared.page_modules import module_links


def write(folder: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text(text, encoding="utf-8")


def named(links: str) -> list[str]:
    assert re.fullmatch(r'(<link rel="modulepreload" href="static/v1/[^"]+">\n)*', links)
    return re.findall(r'href="static/v1/([^"]+)"', links)


def test_each_module_is_named_once_however_deep_it_is_imported(tmp_path: Path) -> None:
    write(tmp_path, {
        "viewer.js": 'import { knead } from "./page/dough.js";\nimport {\n  bake,\n  cool,\n} from "./shared/oven.js";\n',
        "page/dough.js": 'import "../shared/flour.js";\nexport { rise } from "./yeast.js";\n',
        "page/yeast.js": "export const rise = 1;\n",
        "shared/oven.js": "import * as flour from '../shared/flour.js';\n",
        "shared/flour.js": "export const sift = 1;\n",
    })
    assert named(module_links(tmp_path, "v1", "viewer.js")) == [
        "viewer.js", "page/dough.js", "shared/oven.js", "shared/flour.js", "page/yeast.js"]


def test_a_bundles_imports_are_found_and_what_only_looks_like_one_is_not(tmp_path: Path) -> None:
    write(tmp_path, {
        "viewer.js": """import{a as b}from"./one.js";import"./two.js";const later=()=>import("./later.js");
// import { c } from "./comment.js";
 * import { d } from "./example.js";
export const crumb = "./crumb.js";
const text = 'it came from "./letter.js"';
""",
        "one.js": "", "two.js": "",
    })
    assert named(module_links(tmp_path, "v1", "viewer.js")) == ["viewer.js", "one.js", "two.js"]


def test_the_modules_are_read_again_once_the_files_have_changed(tmp_path: Path) -> None:
    write(tmp_path, {"viewer.js": 'import "./one.js";', "one.js": "", "two.js": ""})
    assert module_links(tmp_path, "v1", "viewer.js").count("one.js") == 1
    write(tmp_path, {"viewer.js": 'import "./two.js";'})
    links = module_links(tmp_path, "v2", "viewer.js")
    assert "static/v2/two.js" in links and "one.js" not in links
