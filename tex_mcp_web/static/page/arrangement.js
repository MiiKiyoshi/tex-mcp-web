// Where the page's five panes stand on a wide screen: Files, Preview, Source, Translation and
// Comments, in columns side by side, each column holding one pane or a few stacked. Settings
// shows the columns as boxes, as displays are arranged: a box dropped at a column's left or
// right edge makes a column of its own there, and one dropped on the upper or lower half of a
// pane goes above or below it. Grips between the columns and between stacked panes share the
// room, and the browser keeps the arrangement and the shares.
//
// The panes a view does not show, a closed Files panel, a hidden sidebar or translation, leave
// their columns, and the rest share the room as they stand. Narrow screens keep the stacked
// layout workspace.js draws.
//
// createArrangement takes changed(), called after the arrangement or a share changes. It gives
// apply(shown), which lays out the set of pane names shown, clear(), render(frame) and reset().

import { $, $$, h } from "../shared/dom.js";

export const PANES = {
  files: { label: "Files", element: "#files-panel" },
  preview: { label: "Preview", element: "#pdf-pane" },
  source: { label: "Source", element: "#source-pane" },
  translation: { label: "Translation", element: "#translation-pane" },
  comments: { label: "Comments", element: "#sidebar" },
};

const DEFAULT = [
  { panes: ["files"], width: 0.14, heights: [1] },
  { panes: ["preview", "translation"], width: 0.34, heights: [0.64, 0.36] },
  { panes: ["source"], width: 0.3, heights: [1] },
  { panes: ["comments"], width: 0.22, heights: [1] },
];
const KEY = "texMcpArrangement";
const GRIP = 6;

function copy(columns) {
  return columns.map((column) => ({ ...column, panes: [...column.panes], heights: [...column.heights] }));
}

function normalize(values) {
  const sum = values.reduce((a, b) => a + b, 0) || 1;
  return values.map((value) => value / sum);
}

// A kept arrangement holds every pane once; anything else falls back to the default.
function kept() {
  try {
    const columns = JSON.parse(localStorage.getItem(KEY) || "null");
    const panes = columns?.flatMap((column) => column.panes) ?? [];
    if (panes.length === Object.keys(PANES).length && Object.keys(PANES).every((pane) => panes.includes(pane))
      && columns.every((column) => column.heights?.length === column.panes.length && column.width > 0)) {
      return columns;
    }
  } catch { /* the default */ }
  return copy(DEFAULT);
}

export function createArrangement({ changed }) {
  let columns = kept();
  let shownColumns = [];

  function keep() {
    try { localStorage.setItem(KEY, JSON.stringify(columns)); } catch { /* per-viewer only */ }
  }

  // The columns with only the panes shown, their widths and heights shared out again.
  function visible(shown) {
    const result = [];
    for (const column of columns) {
      const indexes = column.panes.map((pane, index) => (shown.has(pane) ? index : -1)).filter((index) => index >= 0);
      if (!indexes.length) continue;
      result.push({
        source: column,
        panes: indexes.map((index) => column.panes[index]),
        heights: normalize(indexes.map((index) => column.heights[index])),
        width: column.width,
      });
    }
    const widths = normalize(result.map((column) => column.width));
    result.forEach((column, index) => { column.width = widths[index]; });
    return result;
  }

  function clear() {
    const layout = $(".layout");
    layout.classList.remove("arranged");
    for (const name of ["gridTemplateColumns", "gridTemplateRows", "gridTemplateAreas"]) layout.style[name] = "";
    for (const grip of $$(".arranged-grip")) grip.remove();
  }

  // The grid: a track per column and a grip track between columns; rows cut at every stacked
  // pane's edge, with a grip row there, which the other columns' panes span.
  function apply(shown) {
    const layout = $(".layout");
    shownColumns = visible(shown);
    layout.classList.add("arranged");
    // Grips are kept by name, so one being dragged stays under the pointer as the grid changes.
    const unused = new Map($$(".arranged-grip").map((grip) => [grip.style.gridArea.split(" ")[0], grip]));
    const addGrip = (name, direction, where) => {
      if (unused.has(name)) {
        unused.delete(name);
        return;
      }
      makeGrip(name, direction, where);
    };
    const cuts = new Set([0, 1]);
    for (const column of shownColumns) {
      let at = 0;
      for (const height of column.heights.slice(0, -1)) cuts.add(Math.round((at += height) * 1e6) / 1e6);
    }
    const edges = [...cuts].sort((a, b) => a - b);
    const inner = edges.slice(1, -1);
    // Row tracks: segment, grip, segment, grip, ..., segment.
    const rows = [];
    edges.slice(1).forEach((edge, index) => {
      rows.push(`minmax(0, ${Math.max(0.001, edge - edges[index]).toFixed(6)}fr)`);
      if (index < inner.length) rows.push(`${GRIP}px`);
    });
    const rowCount = rows.length;
    const cols = [];
    const grid = Array.from({ length: rowCount }, () => []);
    shownColumns.forEach((column, columnIndex) => {
      cols.push(`minmax(0, ${column.width.toFixed(6)}fr)`);
      // Which pane or grip of this column each row belongs to.
      const bounds = [];
      let at = 0;
      column.heights.forEach((height) => bounds.push([at, (at += height)]));
      const rowOwner = [];
      for (let segment = 0; segment < edges.length - 1; segment++) {
        const middle = (edges[segment] + edges[segment + 1]) / 2;
        const owner = bounds.findIndex(([top, bottom]) => middle >= top && middle <= bottom);
        rowOwner.push(owner);
      }
      let row = 0;
      for (let segment = 0; segment < edges.length - 1; segment++) {
        grid[row].push(column.panes[rowOwner[segment]]);
        row++;
        if (segment < inner.length) {
          const cut = inner[segment];
          const index = bounds.findIndex(([, bottom], i) => i < bounds.length - 1 && Math.abs(bottom - cut) < 1e-6);
          if (index >= 0) {
            const name = `sg${columnIndex}x${index}`;
            grid[row].push(name);
            addGrip(name, "row", { column: columnIndex, index });
          } else {
            grid[row].push(column.panes[rowOwner[segment]]);
          }
          row++;
        }
      }
      if (columnIndex < shownColumns.length - 1) {
        cols.push(`${GRIP}px`);
        const name = `cg${columnIndex}`;
        for (const line of grid) line.push(name);
        addGrip(name, "column", { column: columnIndex });
      }
    });
    layout.style.gridTemplateColumns = cols.join(" ");
    layout.style.gridTemplateRows = rows.join(" ");
    layout.style.gridTemplateAreas = grid.map((line) => `"${line.join(" ")}"`).join(" ");
    for (const [name, pane] of Object.entries(PANES)) $(pane.element).style.gridArea = shown.has(name) ? name : "";
    for (const grip of unused.values()) grip.remove();
  }

  function makeGrip(name, direction, where) {
    const grip = h("div", {
      class: `arranged-grip ${direction}`,
      role: "separator",
      "aria-orientation": direction === "column" ? "vertical" : "horizontal",
      style: { gridArea: name },
    });
    grip.addEventListener("pointerdown", (event) => drag(event, grip, direction, where));
    $(".layout").append(grip);
  }

  // A grip's drag moves the edge between two columns, or two stacked panes, under the pointer.
  function drag(event, grip, direction, where) {
    if (event.button !== 0) return;
    event.preventDefault();
    try { grip.setPointerCapture(event.pointerId); } catch { /* synthetic or lost pointer */ }
    const box = $(".layout").getBoundingClientRect();
    const move = (moved) => {
      const shown = shownColumns[where.column];
      if (direction === "column") {
        const a = shownColumns[where.column];
        const b = shownColumns[where.column + 1];
        const before = shownColumns.slice(0, where.column).reduce((sum, column) => sum + column.width, 0);
        const pair = a.width + b.width;
        const at = Math.max(before + 0.05, Math.min(before + pair - 0.05, (moved.clientX - box.left) / box.width));
        const share = (at - before) / pair;
        const total = a.source.width + b.source.width;
        a.source.width = total * share;
        b.source.width = total * (1 - share);
      } else {
        const top = shown.heights.slice(0, where.index).reduce((sum, height) => sum + height, 0);
        const pair = shown.heights[where.index] + shown.heights[where.index + 1];
        const at = Math.max(top + 0.05, Math.min(top + pair - 0.05, (moved.clientY - box.top) / box.height));
        const share = (at - top) / pair;
        const sourceIndex = (pane) => shown.source.panes.indexOf(pane);
        const i = sourceIndex(shown.panes[where.index]);
        const j = sourceIndex(shown.panes[where.index + 1]);
        const total = shown.source.heights[i] + shown.source.heights[j];
        shown.source.heights[i] = total * share;
        shown.source.heights[j] = total * (1 - share);
      }
      changed();
    };
    const done = () => {
      grip.removeEventListener("pointermove", move);
      grip.removeEventListener("pointerup", done);
      grip.removeEventListener("lostpointercapture", done);
      keep();
      changed(true);
    };
    grip.addEventListener("pointermove", move);
    grip.addEventListener("pointerup", done);
    grip.addEventListener("lostpointercapture", done);
  }

  // ----- the picture in Settings -----

  function place(pane, target) {
    const next = copy(columns);
    for (const column of next) {
      const index = column.panes.indexOf(pane);
      if (index < 0) continue;
      column.panes.splice(index, 1);
      column.heights.splice(index, 1);
      column.heights = normalize(column.heights);
    }
    let at;
    const kept = next.filter((column) => column.panes.length);
    const targetColumn = target.column - next.slice(0, target.column).filter((column) => !column.panes.length).length;
    if (target.kind === "column") {
      at = Math.max(0, Math.min(kept.length, targetColumn + (target.side === "right" ? 1 : 0)));
      kept.splice(at, 0, { panes: [pane], width: 1 / (kept.length + 1), heights: [1] });
      const widths = normalize(kept.map((column) => column.width));
      kept.forEach((column, index) => { column.width = widths[index]; });
    } else {
      const column = kept[targetColumn];
      const index = column.panes.indexOf(target.pane) + (target.side === "below" ? 1 : 0);
      column.panes.splice(index, 0, pane);
      column.heights = column.panes.map(() => 1 / column.panes.length);
    }
    columns = kept;
    keep();
    changed(true);
  }

  function render(frame) {
    const boxes = [];
    let left = 0;
    columns.forEach((column, columnIndex) => {
      let top = 0;
      column.panes.forEach((pane, index) => {
        const box = h("div", {
          class: `arrange-box arrange-pane ${pane === "translation" ? "translation" : ""}`.trim(),
          text: PANES[pane].label,
          tabIndex: "0",
          role: "button",
          "aria-label": `${PANES[pane].label}: drag to move`,
          data: { pane, column: String(columnIndex) },
          style: {
            left: `calc(${left * 100}% + 3px)`, top: `calc(${top * 100}% + 3px)`,
            width: `calc(${column.width * 100}% - 6px)`, height: `calc(${column.heights[index] * 100}% - 6px)`,
          },
        });
        box.addEventListener("pointerdown", (event) => pick(event, frame, box, pane));
        boxes.push(box);
        top += column.heights[index];
      });
      left += column.width;
    });
    frame.replaceChildren(...boxes);
  }

  // Where a box dropped at (x, y) goes: by a column's edge, a column of its own; on a pane's
  // upper or lower half, above or below it. The target is drawn as a dashed box.
  function targetAt(frame, x, y, moving) {
    const frameBox = frame.getBoundingClientRect();
    const fx = (x - frameBox.left) / frameBox.width;
    const fy = (y - frameBox.top) / frameBox.height;
    let left = 0;
    for (let column = 0; column < columns.length; column++) {
      const width = columns[column].width;
      if (fx < left + width || column === columns.length - 1) {
        const inside = (fx - left) / width;
        if (inside < 0.25) return { kind: "column", column, side: "left", rect: [left, 0, 0.04, 1] };
        if (inside > 0.75) return { kind: "column", column, side: "right", rect: [left + width - 0.04, 0, 0.04, 1] };
        let top = 0;
        for (let index = 0; index < columns[column].panes.length; index++) {
          const height = columns[column].heights[index];
          const pane = columns[column].panes[index];
          if (fy < top + height || index === columns[column].panes.length - 1) {
            if (pane === moving) return null;
            const below = (fy - top) / height > 0.5;
            return { kind: "stack", column, pane, side: below ? "below" : "above",
              rect: [left, below ? top + height / 2 : top, width, height / 2] };
          }
          top += height;
        }
      }
      left += width;
    }
    return null;
  }

  function pick(event, frame, box, pane) {
    if (event.button !== 0) return;
    event.preventDefault();
    try { box.setPointerCapture(event.pointerId); } catch { /* synthetic or lost pointer */ }
    box.classList.add("dragging");
    const startX = event.clientX;
    const startY = event.clientY;
    let target = null;
    let mark = null;
    const move = (moved) => {
      box.style.transform = `translate(${moved.clientX - startX}px, ${moved.clientY - startY}px)`;
      target = targetAt(frame, moved.clientX, moved.clientY, pane);
      mark?.remove();
      mark = null;
      if (!target) return;
      const [left, top, width, height] = target.rect;
      mark = h("div", { class: "arrange-box target", style: {
        left: `${left * 100}%`, top: `${top * 100}%`, width: `${width * 100}%`, height: `${height * 100}%` } });
      frame.append(mark);
    };
    const done = () => {
      box.removeEventListener("pointermove", move);
      box.removeEventListener("pointerup", done);
      box.removeEventListener("lostpointercapture", done);
      mark?.remove();
      if (target) place(pane, target);
      else render(frame);
    };
    box.addEventListener("pointermove", move);
    box.addEventListener("pointerup", done);
    box.addEventListener("lostpointercapture", done);
  }

  function reset() {
    columns = copy(DEFAULT);
    keep();
    changed(true);
  }

  return { apply, clear, render, reset };
}
