// The workspace shows the Preview, Source and the translation as the view asks: one pane,
// or two or three side by side or stacked, each pair parted by a grip dragged to share the
// room between them. A layout is a pane's name or [direction, first, second, grip]: "row"
// puts the two side by side and "col" stacks them. Preview and Source put the translation
// under their pane; Split puts it where Settings says. At 950px wide or less every
// pair is stacked, as Split always stacked its two panes there.
//
// The view tabs choose the view, and the browser keeps it, with whether the translation's pane
// shows and the room each grip shares out, for next time. Which view a place of the paper is
// shown in is places.js's to choose.
// createWorkspace takes source's init() and resize() and pdf's zoomMode() and refit(zoomMode). It
// gives attach(), restore(), view(), show(view), apply(refit), shows(pane), translationShown()
// and showTranslation(on), of the translation's pane, and split(), how the panel's grips hold a
// split stacked above the panel.

import { $, $$ } from "../shared/dom.js";
import { createArrangement } from "./arrangement.js";

const WORKSPACE_PANES = { preview: "#pdf-pane", source: "#source-pane", translation: "#translation-pane" };
const WORKSPACE_GRIPS = { split: "#split-grip", tgrip: "#translation-grip" };
const TRANSLATION_PLACES = ["preview", "source", "column", "replace"];
// Where the translation goes outside a Split with the Preview, chosen in Settings.
const TRANSLATION_DOCKS = ["bottom", "left", "right"];

function stackLayout(node) {
  return typeof node === "string" ? node : ["col", stackLayout(node[1]), stackLayout(node[2]), node[3]];
}

function layoutNode(node, grip) {
  if (typeof node === "string") return null;
  if (node[3] === grip) return node;
  return layoutNode(node[1], grip) ?? layoutNode(node[2], grip);
}

function layoutPanes(node) {
  return typeof node === "string" ? [node] : [...layoutPanes(node[1]), ...layoutPanes(node[2])];
}

// The screen box two panes and their grip share: the union of their panes' boxes.
function layoutBox(node) {
  const boxes = layoutPanes(node).map((pane) => $(WORKSPACE_PANES[pane]).getBoundingClientRect());
  const left = Math.min(...boxes.map((box) => box.left));
  const top = Math.min(...boxes.map((box) => box.top));
  return {
    left,
    top,
    width: Math.max(...boxes.map((box) => box.right)) - left,
    height: Math.max(...boxes.map((box) => box.bottom)) - top,
  };
}

function translationKept() {
  try { return localStorage.getItem("texMcpTranslation") === "1"; } catch { return false; }
}

function splitPreviewKept() {
  try { return localStorage.getItem("texMcpSplitPreview") !== "0"; } catch { return true; }
}

export function createWorkspace({ source, pdf }) {
  // The view shown, whether the translation's pane shows, and how a split stacked above the panel
  // is held (attachWorkspaceLayout).
  const state = { view: "pdf", translation: translationKept(), preview: splitPreviewKept(), split: null };
  const stackedWorkspace = matchMedia("(max-width: 950px)");
  const workspaceLayout = { place: "preview", dock: "bottom", split: 0.5, shares: {}, tree: "preview" };

  // Whether the translation goes where Settings docks it: every view but a Split that shows
  // the Preview, which has places of its own.
  function docked() {
    return state.view !== "split" || !state.preview;
  }

  function dockedBeside(pane) {
    switch (workspaceLayout.dock) {
      case "left": return ["row", "translation", pane, "tgrip"];
      case "right": return ["row", pane, "translation", "tgrip"];
      default: return ["col", pane, "translation", "tgrip"];
    }
  }

  function layoutTree() {
    const translated = state.translation;
    if (state.view === "pdf") return translated ? dockedBeside("preview") : "preview";
    if (docked()) {
      if (!translated) return "source";
      if (state.view === "split" && workspaceLayout.place === "replace") return "translation";
      return dockedBeside("source");
    }
    if (!translated) return ["row", "preview", "source", "split"];
    switch (workspaceLayout.place) {
      case "source": return ["row", "preview", ["col", "source", "translation", "tgrip"], "split"];
      case "column": return ["row", "preview", ["row", "source", "translation", "tgrip"], "split"];
      case "replace": return ["row", "preview", "translation", "split"];
      default: return ["row", ["col", "preview", "translation", "tgrip"], "source", "split"];
    }
  }

  // The split's share is the one Split always kept, for the Preview's side. The translation
  // grip keeps a share per view, and in Split per place: the first pane's part of the two.
  function shareKey() {
    if (!docked()) return workspaceLayout.place;
    const view = state.view === "split" ? "split-alone" : state.view;
    return workspaceLayout.dock === "bottom" ? view : `${view}-${workspaceLayout.dock}`;
  }

  function shareOf(grip) {
    if (grip === "split") return workspaceLayout.split;
    const saved = workspaceLayout.shares[shareKey()];
    if (Number.isFinite(saved)) return saved;
    if (docked() && workspaceLayout.dock === "left") return 0.36;
    return state.view === "split" && workspaceLayout.place === "column" ? 0.5 : 0.64;
  }

  function setShare(grip, value) {
    const share = Math.max(0.15, Math.min(0.85, value));
    if (grip === "split") workspaceLayout.split = share;
    else workspaceLayout.shares[shareKey()] = share;
    applyLayout(false);
  }

  function keepLayout() {
    try {
      localStorage.setItem("texMcpSplitRatio", String(workspaceLayout.split));
      localStorage.setItem("texMcpTranslationPlace", workspaceLayout.place);
      localStorage.setItem("texMcpTranslationDock", workspaceLayout.dock);
      localStorage.setItem("texMcpTranslationShares", JSON.stringify(workspaceLayout.shares));
    } catch { /* per-viewer only */ }
  }

  // The CSS grid of a layout: track sizes, with "grip" for a grip's 10px band, and the area
  // each cell belongs to. Of two panes side by side, the one with a single row spans the
  // rows of the other; stacked panes are the same with rows and columns swapped.
  function layoutGrid(node) {
    if (typeof node === "string") return { cols: [1], rows: [1], areas: [[node]] };
    const [direction, first, second, grip] = node;
    const flip = (grid) => ({
      cols: grid.rows,
      rows: grid.cols,
      areas: grid.cols.map((_, column) => grid.areas.map((row) => row[column])),
    });
    let a = layoutGrid(first);
    let b = layoutGrid(second);
    if (direction === "col") {
      a = flip(a);
      b = flip(b);
    }
    const share = shareOf(grip);
    const rows = a.rows.length >= b.rows.length ? a.rows : b.rows;
    const rowOf = (grid, index) => grid.areas[grid.rows.length === 1 ? 0 : index];
    const scale = (tracks, by) => tracks.map((size) => (size === "grip" ? size : size * by));
    const grid = {
      cols: [...scale(a.cols, share), "grip", ...scale(b.cols, 1 - share)],
      rows,
      areas: rows.map((_, index) => [...rowOf(a, index), grip, ...rowOf(b, index)]),
    };
    return direction === "col" ? flip(grid) : grid;
  }

  function layoutShows(pane) {
    return layoutPanes(workspaceLayout.tree).includes(pane);
  }

  function refitWorkspace() {
    source.resize();
    const zoomMode = pdf.zoomMode();
    pdf.refit(zoomMode);
  }

  function applyLayout(refit = true) {
    if (!stackedWorkspace.matches) {
      const shown = shownPanes();
      arrangement.apply(shown);
      workspaceLayout.tree = layoutTree();
      for (const [name, selector] of Object.entries(WORKSPACE_PANES)) $(selector).classList.toggle("off", !shown.has(name));
      for (const selector of Object.values(WORKSPACE_GRIPS)) $(selector).classList.add("off");
      $("#split-preview-btn").setAttribute("aria-checked", String(state.preview));
      renderArrangements();
      source.resize();
      if (refit) requestAnimationFrame(refitWorkspace);
      return;
    }
    arrangement.clear();
    const tree = stackLayout(layoutTree());
    workspaceLayout.tree = tree;
    const grid = layoutGrid(tree);
    const track = (size) => (size === "grip" ? "10px" : `minmax(0, ${size}fr)`);
    const workspace = $("#workspace");
    workspace.style.gridTemplateColumns = grid.cols.map(track).join(" ");
    workspace.style.gridTemplateRows = grid.rows.map(track).join(" ");
    workspace.style.gridTemplateAreas = grid.areas.map((row) => `"${row.join(" ")}"`).join(" ");
    const shown = new Set(grid.areas.flat());
    for (const [name, selector] of Object.entries({ ...WORKSPACE_PANES, ...WORKSPACE_GRIPS })) {
      $(selector).classList.toggle("off", !shown.has(name));
    }
    for (const grip of Object.keys(WORKSPACE_GRIPS)) {
      const node = layoutNode(tree, grip);
      if (!node) continue;
      const element = $(WORKSPACE_GRIPS[grip]);
      element.setAttribute("aria-orientation", node[0] === "row" ? "vertical" : "horizontal");
      element.setAttribute("aria-valuenow", String(Math.round(shareOf(grip) * 100)));
      element.setAttribute("aria-controls", layoutPanes(node).map((pane) => WORKSPACE_PANES[pane].slice(1)).join(" "));
    }
    renderArrangements();
    $("#split-preview-btn").setAttribute("aria-checked", String(state.preview));
    source.resize();
    if (refit) requestAnimationFrame(refitWorkspace);
  }

  async function setWorkspaceView(view) {
    const zoomMode = pdf.zoomMode();
    state.view = view;
    const layout = $(".layout");
    layout.classList.remove("view-pdf", "view-source", "view-split");
    layout.classList.add(`view-${view}`);
    for (const button of $$(".view-tab")) {
      button.classList.toggle("active", button.dataset.view === view);
    }
    localStorage.setItem("workspaceView", view);
    applyLayout(false);
    if (view !== "pdf") await source.init();
    requestAnimationFrame(() => {
      source.resize();
      pdf.refit(zoomMode);
    });
  }

  function attachWorkspaceGrip(grip) {
    const element = $(WORKSPACE_GRIPS[grip]);
    const shareAt = (x, y) => {
      const node = layoutNode(workspaceLayout.tree, grip);
      if (!node) return;
      const box = layoutBox(node);
      const across = node[0] === "row";
      const position = across ? x - box.left : y - box.top;
      setShare(grip, (position - 5) / Math.max(1, (across ? box.width : box.height) - 10));
    };
    element.addEventListener("pointerdown", (event) => {
      if (event.button !== 0) return;
      event.preventDefault();
      try { element.setPointerCapture(event.pointerId); } catch { /* synthetic or lost pointer */ }
      element.classList.add("dragging");
      const move = (moved) => shareAt(moved.clientX, moved.clientY);
      const done = () => {
        element.classList.remove("dragging");
        element.removeEventListener("pointermove", move);
        element.removeEventListener("pointerup", done);
        element.removeEventListener("lostpointercapture", done);
        keepLayout();
        refitWorkspace();
      };
      element.addEventListener("pointermove", move);
      element.addEventListener("pointerup", done);
      element.addEventListener("lostpointercapture", done);
    });
    element.addEventListener("keydown", (event) => {
      const node = layoutNode(workspaceLayout.tree, grip);
      if (!node) return;
      const across = node[0] === "row";
      const decrease = across ? "ArrowLeft" : "ArrowUp";
      const increase = across ? "ArrowRight" : "ArrowDown";
      if (![decrease, increase, "Home", "End"].includes(event.key)) return;
      event.preventDefault();
      setShare(grip, event.key === "Home" ? 0.15 : event.key === "End" ? 0.85
        : shareOf(grip) + (event.key === decrease ? -0.05 : 0.05));
      keepLayout();
      refitWorkspace();
    });
  }

  // On a wide screen the five panes stand where Settings arranges them (arrangement.js).
  const arrangement = createArrangement({
    changed: (done) => {
      applyLayout(false);
      if (done) requestAnimationFrame(refitWorkspace);
    },
  });

  function renderArrangements() {
    const frame = $('.arrange[data-arrange="layout"]');
    if (frame) arrangement.render(frame);
  }

  function shownPanes() {
    const layout = $(".layout");
    const shown = new Set();
    if (state.view === "pdf" || (state.view === "split" && state.preview)) shown.add("preview");
    if (state.view !== "pdf") shown.add("source");
    if (state.translation) shown.add("translation");
    if (layout.classList.contains("files-open")) shown.add("files");
    if (!layout.classList.contains("sidebar-collapsed")) shown.add("comments");
    return shown;
  }

  function attachWorkspaceLayout() {
    try {
      const split = Number(localStorage.getItem("texMcpSplitRatio"));
      if (split) workspaceLayout.split = split;
      const place = localStorage.getItem("texMcpTranslationPlace");
      if (TRANSLATION_PLACES.includes(place)) workspaceLayout.place = place;
      const dock = localStorage.getItem("texMcpTranslationDock");
      if (TRANSLATION_DOCKS.includes(dock)) workspaceLayout.dock = dock;
      const shares = JSON.parse(localStorage.getItem("texMcpTranslationShares") || "{}");
      if (shares && typeof shares === "object") workspaceLayout.shares = shares;
    } catch { /* per-viewer only */ }
    // With the panes stacked, the comments' bar under them changes the height the split
    // divides, and a share kept through that drag carried the split's bar up the screen
    // with it. The drag holds the bar where it was by moving the share instead.
    state.split = {
      holdable: () => stackedWorkspace.matches && layoutNode(workspaceLayout.tree, "split") !== null,
      centerY: () => {
        const box = $("#split-grip").getBoundingClientRect();
        return box.top + box.height / 2;
      },
      holdAt: (y) => {
        const box = layoutBox(layoutNode(workspaceLayout.tree, "split"));
        setShare("split", (y - box.top - 5) / Math.max(1, box.height - 10));
      },
      keep: keepLayout,
    };
    for (const grip of Object.keys(WORKSPACE_GRIPS)) attachWorkspaceGrip(grip);
    $("#split-preview-btn").addEventListener("click", () => {
      state.preview = !state.preview;
      try { localStorage.setItem("texMcpSplitPreview", state.preview ? "1" : "0"); } catch { /* per-viewer only */ }
      applyLayout();
      if (layoutShows("source")) source.init().catch((error) => console.error(error));
    });
    for (const button of $$(".view-tab")) {
      button.addEventListener("click", () => {
        setWorkspaceView(button.dataset.view).catch((error) => alert(error.message));
      });
    }
    stackedWorkspace.addEventListener("change", () => applyLayout());
    // The Files panel and the sidebar open and close by the layout's classes; the arrangement
    // follows them.
    let opened = "";
    new MutationObserver(() => {
      const layout = $(".layout");
      const now = `${layout.classList.contains("files-open")}${layout.classList.contains("sidebar-collapsed")}`;
      if (now === opened) return;
      opened = now;
      applyLayout();
    }).observe($(".layout"), { attributes: true, attributeFilter: ["class"] });
    $("#arrange-reset-btn").addEventListener("click", () => arrangement.reset());
    applyLayout();
  }

  async function restore() {
    const savedView = localStorage.getItem("workspaceView");
    if (["source", "split"].includes(savedView)) await setWorkspaceView(savedView);
  }

  function showTranslation(on) {
    state.translation = on;
    try { localStorage.setItem("texMcpTranslation", on ? "1" : "0"); } catch { /* per-viewer only */ }
    applyLayout();
  }

  return {
    attach: attachWorkspaceLayout,
    restore,
    view: () => state.view,
    show: setWorkspaceView,
    apply: applyLayout,
    shows: layoutShows,
    translationShown: () => state.translation,
    showTranslation,
    split: () => state.split,
  };
}
