// The file panel on the left: the paper's folder as a tree, opened by the folder button in the
// top bar, which the browser keeps open or closed for next time. On a wide screen the panel is a
// column of its own. On a narrow or upright one style.css lays it over the workspace, and it
// closes once a file is chosen. A source file opens in the editor, an image in a preview over
// the page, and any other file in a tab of its own. Each row's ⋯ (or a right click) renames, moves to the trash, deletes for good or
// downloads it, and the head's ⋯ makes a file or a folder or uploads files. Files and folders dropped from the
// computer upload into the folder they land on, and a row dragged onto a folder moves there.
//
// createFiles takes openSource(file), which opens a source file in the editor and says whether
// it did, refreshSources(), after the files change, and resized(), after the panel opens or
// closes. It gives attach() and refresh().

import { $, h } from "../shared/dom.js";
import { responseError } from "../shared/comment-api.js";

const SOURCE_TYPES = /\.(tex|bib|sty|cls|bst|bbx|cbx|txt|md)$/i;
const IMAGE_TYPES = /\.(png|jpe?g|gif|svg|webp)$/i;
const DRAG_TYPE = "application/x-tex-mcp-path";

export function createFiles({ openSource, refreshSources, resized }) {
  const state = { entries: [], open: openFolders(), menu: null };

  function openFolders() {
    try { return new Set(JSON.parse(localStorage.getItem("texMcpFilesOpen") || "[]")); } catch { return new Set(); }
  }

  function keepOpenFolders() {
    try { localStorage.setItem("texMcpFilesOpen", JSON.stringify([...state.open])); } catch { /* per-viewer only */ }
  }

  function parentOf(path) {
    const at = path.lastIndexOf("/");
    return at < 0 ? "" : path.slice(0, at);
  }

  function nameOf(path) {
    return path.slice(path.lastIndexOf("/") + 1);
  }

  function rawUrl(path) {
    return `/files/raw?path=${encodeURIComponent(path)}`;
  }

  async function post(url, body) {
    const response = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    if (!response.ok) throw new Error(await responseError(response));
    return response.json();
  }

  function report(error) {
    console.error(error);
    alert(error.message);
  }

  async function changed() {
    await refresh();
    refreshSources();
  }

  // ----- the tree -----

  // Outline icons by kind, drawn as the file browser of tmux-mobile draws them.
  const ICONS = {
    folder: '<path d="M2 6a2 2 0 0 1 2-2h5l2 2h9a2 2 0 0 1 2 2v11a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2Z"/>',
    open: '<path d="M2 11V6a2 2 0 0 1 2-2h5l2 2h8a2 2 0 0 1 2 2v3M4 11h18l-3 10H2Z"/>',
    code: '<path d="m8 8-4 4 4 4m8-8 4 4-4 4m-3-11-2 14"/>',
    document: '<path d="M14 2H5v20h14V7Zm0 0v5h5M8 12h8m-8 4h6"/>',
    table: '<rect x="3" y="4" width="18" height="16" rx="2"/><path d="M3 10h18M9 4v16m6-10v10M3 15h18"/>',
    image: '<rect x="3" y="3" width="18" height="18" rx="2"/><circle cx="8" cy="8" r="1.5"/><path d="m3 17 6-6 4 4 3-3 5 5"/>',
    markdown: '<path d="M3 18V6l5 6 5-6v12m3-5 3 4 3-4m-3 3V6"/>',
    pdf: '<path d="M14 2H5v20h14V7Zm0 0v5h5M8 13h2.5a1.5 1.5 0 0 1 0 3H8v-5m0 5v2"/>',
    chevron: '<path d="m9 5 7 7-7 7"/>',
    search: '<circle cx="10.5" cy="10.5" r="6.5"/><path d="m16 16 5 5"/>',
  };

  function icon(kind) {
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    for (const [name, value] of Object.entries({ viewBox: "0 0 24 24", fill: "none", stroke: "currentColor",
      "stroke-width": "1.5", "stroke-linecap": "round", "stroke-linejoin": "round", "aria-hidden": "true" })) {
      svg.setAttribute(name, value);
    }
    svg.innerHTML = ICONS[kind] ?? ICONS.document;
    return svg;
  }

  function kindOf(entry) {
    if (entry.dir) return "folder";
    const suffix = entry.path.toLowerCase().split(".").pop();
    if (/^(tex|bib|sty|cls|bst|py|sh|tcl|js|json|ya?ml)$/.test(suffix)) return "code";
    if (/^(csv|tsv|xlsx?)$/.test(suffix)) return "table";
    if (IMAGE_TYPES.test(entry.path)) return "image";
    if (/^(md|markdown)$/.test(suffix)) return "markdown";
    return suffix === "pdf" ? "pdf" : "document";
  }

  function sizeOf(bytes) {
    if (bytes == null) return "";
    if (bytes < 1024) return `${bytes} B`;
    return bytes < 1024 ** 2 ? `${(bytes / 1024).toFixed(1)} KB` : `${(bytes / 1024 ** 2).toFixed(1)} MB`;
  }

  async function refresh() {
    if (!$(".layout").classList.contains("files-open")) return;
    const response = await fetch("/files");
    if (!response.ok) return;
    const data = await response.json();
    state.entries = data.entries;
    $("#files-root").textContent = data.root || "Files";
    render();
  }

  function render() {
    const children = new Map();
    for (const entry of state.entries) {
      const parent = parentOf(entry.path);
      if (!children.has(parent)) children.set(parent, []);
      children.get(parent).push(entry);
    }
    const query = $("#files-search").value.trim().toLocaleLowerCase();
    // With a search, a folder shows when anything under it matches, and opens to show it.
    const matches = (entry) => nameOf(entry.path).toLocaleLowerCase().includes(query)
      || (entry.dir && (children.get(entry.path) ?? []).some(matches));
    const nodes = (folder, depth) => (children.get(folder) ?? [])
      .filter((entry) => !query || matches(entry))
      .map((entry) => node(entry, depth, query ? entry.dir : state.open.has(entry.path), nodes));
    const top = nodes("", 0);
    $("#files-count").textContent = String((children.get("") ?? []).length);
    const tree = $("#files-tree");
    const scroll = tree.scrollTop;
    tree.replaceChildren(...(top.length ? top
      : [h("p", { class: "files-empty", text: query ? "No file names match." : "This folder is empty." })]));
    tree.scrollTop = scroll;
  }

  function node(entry, depth, expanded, nodes) {
    const kind = kindOf(entry);
    const row = h("div", {
      class: "files-row",
      draggable: "true",
      data: { path: entry.path, dir: entry.dir ? "1" : "" },
      oncontextmenu: (event) => {
        event.preventDefault();
        openMenu(entry, row);
      },
    });
    if (entry.dir) {
      row.append(h("button", {
        class: "files-toggle", type: "button", "aria-expanded": String(expanded),
        "aria-label": `${expanded ? "Collapse" : "Expand"} ${nameOf(entry.path)}`,
        onclick: () => choose(entry),
      }, icon("chevron")));
    } else {
      row.append(h("span", { class: "files-spacer" }));
    }
    const glyph = h("span", { class: "files-icon" }, icon(entry.dir ? (expanded ? "open" : "folder") : kind));
    row.append(
      h("button", {
        class: `files-entry kind-${kind}`, type: "button", title: entry.path, role: "treeitem",
        "aria-level": String(depth + 1), ...(entry.dir ? { "aria-expanded": String(expanded) } : {}),
        onclick: () => choose(entry),
      }, glyph, h("span", { class: "files-name", text: nameOf(entry.path) }),
      entry.link ? h("span", { class: "files-link", title: "Symbolic link", text: "↗" }) : null,
      entry.dir ? null : h("small", { class: "files-size", text: sizeOf(entry.size) })),
      h("button", {
        class: "files-more", type: "button", "aria-label": `${nameOf(entry.path)} menu`, "aria-haspopup": "menu",
        onclick: (event) => openMenu(entry, event.currentTarget),
      }, "⋯"));
    const wrapper = h("div", { class: "files-node", role: "none" }, row);
    if (entry.dir && expanded) {
      const inside = nodes(entry.path, depth + 1);
      wrapper.append(h("div", { class: "files-children", role: "group" },
        ...(inside.length ? inside : [h("p", { class: "files-note", text: "Empty folder" })])));
    }
    return wrapper;
  }

  async function choose(entry) {
    if (entry.dir) {
      if (state.open.has(entry.path)) state.open.delete(entry.path);
      else state.open.add(entry.path);
      keepOpenFolders();
      render();
      return;
    }
    if (overWorkspace()) setOpen(false);
    if (SOURCE_TYPES.test(entry.path)) {
      try {
        if (await openSource(entry.path)) return;
      } catch (error) {
        console.error(error);
      }
    }
    if (IMAGE_TYPES.test(entry.path) || /\.pdf$/i.test(entry.path)) showImage(entry.path);
    else window.open(rawUrl(entry.path), "_blank", "noopener");
  }

  function showImage(path) {
    // A PDF shows in the browser's own viewer, a picture as itself; a click outside closes it.
    const pdf = /\.pdf$/i.test(path);
    const overlay = h("div", { class: "files-preview", onclick: (event) => {
      if (event.target === overlay || event.target.closest(".files-preview-close")) overlay.remove();
    } },
    pdf ? h("iframe", { src: rawUrl(path), title: path }) : h("img", { src: rawUrl(path), alt: path }),
    h("span", {}, path, " ", h("button", { class: "files-preview-close", type: "button", text: "Close" })));
    document.body.append(overlay);
  }

  // ----- a row's ⋯ -----

  function closeMenu() {
    state.menu?.remove();
    state.menu = null;
  }

  function openMenu(entry, anchor) {
    closeMenu();
    if (entry.root) {
      const item = (text, action) => h("button", {
        type: "button", role: "menuitem", text,
        onclick: () => {
          closeMenu();
          Promise.resolve(action()).catch(report);
        },
      });
      return placeMenu(h("div", { class: "files-menu", role: "menu" },
        item("New file…", () => create("", false)),
        item("New folder…", () => create("", true)),
        item("Upload…", () => upload("")),
        item("Refresh", () => refresh())), anchor);
    }
    const item = (text, action) => h("button", {
      type: "button", role: "menuitem", text,
      onclick: () => {
        closeMenu();
        action().catch(report);
      },
    });
    const menu = h("div", { class: "files-menu", role: "menu" },
      item("Rename…", () => rename(entry)),
      entry.dir ? item("New file here…", () => create(entry.path, false)) : null,
      entry.dir ? item("New folder here…", () => create(entry.path, true)) : null,
      entry.dir ? item("Upload here…", async () => upload(entry.path)) : null,
      entry.dir ? null : item("Download", async () => download(entry.path)),
      item("Delete", () => remove(entry)),
      item("Delete permanently", () => remove(entry, true)));
    placeMenu(menu, anchor);
  }

  function placeMenu(menu, anchor) {
    const box = anchor.getBoundingClientRect();
    Object.assign(menu.style, { left: `${box.left}px`, top: `${box.bottom + 2}px` });
    document.body.append(menu);
    state.menu = menu;
  }

  async function rename(entry) {
    const to = prompt(`New name or path for ${entry.path}`, entry.path);
    if (!to || to.trim() === entry.path) return;
    await post("/files/rename", { from: entry.path, to: to.trim() });
    await changed();
  }

  async function create(folder, dir) {
    const name = prompt(dir ? "New folder name" : "New file name (e.g. section.tex)");
    if (!name?.trim()) return;
    const path = folder ? `${folder}/${name.trim()}` : name.trim();
    await post("/files/new", { path, dir });
    if (folder) state.open.add(folder);
    keepOpenFolders();
    await changed();
  }

  async function remove(entry, permanent = false) {
    const what = entry.dir ? `the folder ${entry.path} and everything in it` : entry.path;
    const asked = permanent ? `Delete ${what} for good? This cannot be undone.`
      : `Delete ${what}? It goes to .tex-mcp-web/trash in the paper, which is emptied after 7 days.`;
    if (!confirm(asked)) return;
    await post("/files/delete", { path: entry.path, permanent });
    await changed();
  }

  function download(path) {
    const link = h("a", { href: rawUrl(path), download: nameOf(path) });
    document.body.append(link);
    link.click();
    link.remove();
  }

  // ----- uploads -----

  function upload(folder) {
    const input = $("#files-upload-input");
    input.onchange = () => {
      const files = [...input.files].map((file) => ({ file, path: file.name }));
      input.value = "";
      if (files.length) send(folder, files).catch(report);
    };
    input.click();
  }

  async function send(folder, files, replace = false) {
    const form = new FormData();
    form.append("dir", folder);
    if (replace) form.append("replace", "1");
    for (const { file, path } of files) {
      form.append("path", path);
      form.append("file", file, nameOf(path));
    }
    const response = await fetch("/files/upload", { method: "POST", body: form });
    if (response.status === 409 && !replace) {
      const why = await responseError(response);
      if (confirm(`${why}. Replace the files that are already there?`)) await send(folder, files, true);
      return;
    }
    if (!response.ok) throw new Error(await responseError(response));
    if (folder) state.open.add(folder);
    keepOpenFolders();
    await changed();
  }

  // The files of a drop, with the paths inside a dropped folder.
  async function droppedFiles(transfer) {
    const entries = [...transfer.items].map((item) => item.webkitGetAsEntry?.()).filter(Boolean);
    if (!entries.length) return [...transfer.files].map((file) => ({ file, path: file.name }));
    const found = [];
    const walk = async (entry, prefix) => {
      if (entry.isFile) {
        const file = await new Promise((resolve, reject) => entry.file(resolve, reject));
        found.push({ file, path: `${prefix}${entry.name}` });
        return;
      }
      const reader = entry.createReader();
      let batch;
      do {
        batch = await new Promise((resolve, reject) => reader.readEntries(resolve, reject));
        for (const child of batch) await walk(child, `${prefix}${entry.name}/`);
      } while (batch.length);
    };
    for (const entry of entries) await walk(entry, "");
    return found;
  }

  // The folder a drop at *target* lands in: a folder row, the folder of a file row, else the top.
  function dropFolder(target) {
    const at = target.closest?.(".files-row");
    if (!at) return "";
    return at.dataset.dir ? at.dataset.path : parentOf(at.dataset.path);
  }

  function attachDrops() {
    const tree = $("#files-panel");
    let marked = null;
    const mark = (element) => {
      marked?.classList.remove("drop-here");
      marked = element;
      marked?.classList.add("drop-here");
    };
    tree.addEventListener("dragstart", (event) => {
      const at = event.target.closest?.(".files-row");
      if (!at) return;
      event.dataTransfer.setData(DRAG_TYPE, at.dataset.path);
      event.dataTransfer.effectAllowed = "move";
    });
    tree.addEventListener("dragover", (event) => {
      const types = [...event.dataTransfer.types];
      if (!types.includes(DRAG_TYPE) && !types.includes("Files")) return;
      event.preventDefault();
      event.dataTransfer.dropEffect = types.includes(DRAG_TYPE) ? "move" : "copy";
      const folder = dropFolder(event.target);
      mark(folder ? tree.querySelector(`.files-row[data-path="${CSS.escape(folder)}"]`) : tree);
    });
    tree.addEventListener("dragleave", (event) => {
      if (!tree.contains(event.relatedTarget)) mark(null);
    });
    tree.addEventListener("drop", (event) => {
      event.preventDefault();
      mark(null);
      const folder = dropFolder(event.target);
      const moved = event.dataTransfer.getData(DRAG_TYPE);
      if (moved) {
        const to = folder ? `${folder}/${nameOf(moved)}` : nameOf(moved);
        if (to === moved || to.startsWith(`${moved}/`)) return;
        post("/files/rename", { from: moved, to }).then(() => {
          if (folder) state.open.add(folder);
          keepOpenFolders();
          return changed();
        }).catch(report);
        return;
      }
      droppedFiles(event.dataTransfer).then((files) => files.length && send(folder, files)).catch(report);
    });
  }

  // ----- the panel -----

  // Whether the panel lies over the workspace, as style.css places it on a narrow or upright screen.
  function overWorkspace() {
    return getComputedStyle($("#files-panel")).position === "absolute";
  }

  function setOpen(open) {
    $(".layout").classList.toggle("files-open", open);
    $("#files-btn").classList.toggle("active", open);
    $("#files-btn").setAttribute("aria-pressed", String(open));
    try { localStorage.setItem("texMcpFilesPanel", open ? "1" : "0"); } catch { /* per-viewer only */ }
    resized();
    if (open) refresh().catch((error) => console.error(error));
  }

  function attach() {
    $("#files-btn").addEventListener("click", () => setOpen(!$(".layout").classList.contains("files-open")));
    $("#files-root-more").addEventListener("click", (event) => openMenu({ root: true }, event.currentTarget));
    $("#files-search").addEventListener("input", render);
    $(".files-head .files-icon").append(icon("folder"));
    $(".files-search .files-icon").append(icon("search"));
    document.addEventListener("pointerdown", (event) => {
      if (state.menu && !state.menu.contains(event.target)) closeMenu();
    });
    attachDrops();
    let open = false;
    try { open = localStorage.getItem("texMcpFilesPanel") === "1"; } catch { /* closed */ }
    if (open) setOpen(true);
  }

  return { attach, refresh };
}
