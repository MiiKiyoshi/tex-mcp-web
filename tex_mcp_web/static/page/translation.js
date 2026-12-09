// One source file's paragraphs in the language `translation: language:` names in the
// configuration, with the ones typeset on the current PDF page marked. The server
// translates a paragraph only the first time its text is seen, so paging, switching files
// and recompiling cost nothing except for changed paragraphs. The file is the one chosen
// in the panel, else the editor's file (Source/Split), else the file SyncTeX places most on
// the current page. The ⋯ menu's item opens the panel with or without a configured
// language; without one the item has no check mark, the panel translates nothing, and
// Settings offers no place for the translation. The language is undefined until the paper is
// read.
//
// A paragraph whose translation has a line for each source line shows each beside its line's
// number; any other shows as one block beside the paragraph's lines. Retranslate sends every
// paragraph of the file again, after a question that says how many. With Sync checked, which
// the browser keeps, the translation scrolls with the editor. When the user's own config file
// lists models, the head chooses among them by name, and the server looks the command up there.
//
// createTranslation takes wait, the milliseconds before it asks again for paragraphs still being
// translated; workspace's view(), apply(), translationShown(), showTranslation(on) and
// offerTranslation(on), of the layout the pane is in, which holds whether it shows; source (file(), started(), cursorRow()
// and ace()) and pdf (loaded(), currentPage()), which it follows; showInSource(file,
// line), which shows a paragraph's lines in the Source (places.js); digest(), the PDF's digest;
// failed(), whether the last build failed; and showProblems(). It gives attach(),
// applyLanguage(language), schedule(delay), followCursor(), for the editor's cursor,
// followScroll(), for the editor drawn again, followFile(), for a file the editor opens, and
// buildEnded(), after which a paper with no PDF says why in the pane.

import { $, h, placeholder } from "../shared/dom.js";
import { responseError } from "../shared/comment-api.js";

// Codes of the languages whose lines break differently from English, by the name the
// configuration gives a language.
const TRANSLATION_LANGS = { korean: "ko", japanese: "ja", chinese: "zh" };

export function createTranslation({ wait, workspace, source, pdf, showInSource, digest, failed, showProblems }) {
  // shown is the answer the pane shows, and syncedTop the editor's scroll that Sync last followed.
  const translation = { language: undefined, page: 0, file: null, timer: null, shown: null, syncedTop: null };

  function setTranslation(on) {
    workspace.showTranslation(on);
    showTranslation();
  }

  function applyTranslationLanguage(language) {
    if (language === translation.language) return;
    translation.language = language;
    translation.file = null;
    $("#translation-btn").textContent = language ? `Translation: ${language}` : "Translation…";
    $("#translation-btn").setAttribute("role", language ? "menuitemcheckbox" : "menuitem");
    workspace.offerTranslation(Boolean(language));
    $("#translation-language").textContent = language || "Translation";
    showTranslation();
  }

  function translationShown() {
    return workspace.translationShown();
  }

  function translating() {
    return translationShown() && Boolean(translation.language);
  }

  function showTranslation() {
    const item = $("#translation-btn");
    if (translation.language) item.setAttribute("aria-checked", String(translationShown()));
    else item.removeAttribute("aria-checked");
    workspace.apply();
    if (translating()) {
      syncTranslationFiles().catch((error) => console.error(error));
      loadModels().catch((error) => console.error(error));
      scheduleTranslation(0);
    } else if (translationShown() && translation.language === null) {
      fetch("/translations").then((response) => response.json()).then(showTranslationHelp)
        .catch((error) => console.error(error));
    }
  }

  // The head with nothing of a file's translation in it.
  function clearHead() {
    for (const id of ["#translation-page", "#translation-status", "#translation-tool"]) $(id).textContent = "";
    $("#translation-again-btn").hidden = true;
    translation.shown = null;
  }

  // What the pane says while there is no PDF to follow: that it waits for one, or after a
  // failed build, that a build has to succeed first.
  function showTranslationWait() {
    clearHead();
    translation.file = null;
    $("#translation-body").replaceChildren(failed()
      ? h("p", { class: "placeholder" }, "The build failed. The translation will appear after a successful build. ",
        h("button", { type: "button", onclick: showProblems }, "Show Problems"))
      : placeholder("The translation will appear when the PDF is ready."));
  }

  // What the pane says while translation is not set up, in the words /translations gives.
  function showTranslationHelp(data) {
    clearHead();
    $("#translation-body").replaceChildren(...data.help.map((line) => h("p", { text: line })));
  }

  // Why nothing translates, when the config does not say which command does, in the server's
  // sentence. The model list stays, so a model that names no entry can be chosen anew.
  function showTranslationProblem(sentence) {
    clearHead();
    translation.file = null;
    $("#translation-body").replaceChildren(h("p", { text: sentence }));
    loadModels().catch((error) => console.error(error));
  }

  // A line on the head that the reader may need whole: cut short there, whole in its title.
  function sayInHead(text) {
    $("#translation-status").textContent = text;
    $("#translation-status").title = text;
  }

  async function syncTranslationFiles() {
    const response = await fetch("/sources");
    if (!response.ok) return;
    const files = (await response.json()).files.filter((file) => file.endsWith(".tex"));
    const select = $("#translation-file");
    const chosen = select.value;
    select.replaceChildren(h("option", { value: "", text: "Auto" }),
      ...files.map((file) => h("option", { value: file, text: file })));
    select.value = files.includes(chosen) ? chosen : "";
  }

  function scheduleTranslation(delay = 800) {
    if (!translating()) return;
    clearTimeout(translation.timer);
    translation.timer = setTimeout(() => loadTranslation().catch((error) => console.error(error)), delay);
  }


  async function loadTranslation() {
    if (!translating()) return;
    const chosen = $("#translation-file").value || (workspace.view() !== "pdf" ? source.file() : null);
    // The Preview's page marks its paragraphs, and with no file chosen, picks the file. With
    // no PDF yet a chosen file is translated without marks, and with none chosen the pane
    // says what it waits for. A PDF the Preview is still loading asks again once laid out.
    if (!pdf.loaded()) {
      if (digest()) return;
      if (!chosen) {
        showTranslationWait();
        return;
      }
    }
    const page = pdf.loaded() ? pdf.currentPage() : null;
    const params = new URLSearchParams();
    if (page !== null) params.set("page", String(page));
    if (chosen) params.set("file", chosen);
    const request = params.toString();
    translation.request = request;
    const response = await fetch(`/translations?${request}`);
    if (translation.request !== request) return;
    if (!response.ok) {
      // A 400 is a config that does not say which command translates, said in the body. A
      // file or a page the server cannot place goes on the head's line.
      if (response.status === 400) showTranslationProblem(await responseError(response));
      else sayInHead(await responseError(response));
      return;
    }
    const data = await response.json();
    if (data.help) {
      translation.file = null;
      showTranslationHelp(data);
      return;
    }
    translation.shown = data;
    $("#translation-tool").textContent = data.translator;
    $("#translation-tool").title = data.command;
    $("#translation-model").title = data.command;
    $("#translation-again-btn").hidden = data.status !== "ready" || data.again === 0;
    const body = $("#translation-body");
    // The language's code lets the browser break its lines as that language does: Korean
    // between words, not inside them.
    body.lang = TRANSLATION_LANGS[data.language.toLowerCase()] ?? "";
    const sameFile = data.file === translation.file;
    const pageChanged = page !== translation.page;
    const keepScroll = body.scrollTop;
    translation.file = data.file;
    translation.page = page;
    $("#translation-page").textContent = page === null ? "" : `p. ${page}`;
    // The head's one line: what runs, or why the command failed, the translations kept showing.
    sayInHead(data.status === "pending" ? "Translating…"
      : data.status === "error" ? `Translation failed: ${data.error}`
      : data.error ? `The translation command failed: ${data.error}. Showing saved translations.` : "");
    const items = data.paragraphs.map((paragraph) => translationItem(data.file, paragraph));
    body.replaceChildren(...items);
    markTranslationCursor();
    const first = items.find((item) => item.classList.contains("on-page"));
    if ((!sameFile || pageChanged) && first) body.scrollTop = Math.max(0, first.offsetTop - 8);
    else if (sameFile) body.scrollTop = keepScroll;
    else body.scrollTop = 0;
    // A file shown anew follows the editor at once while Sync is checked.
    if (!sameFile) {
      translation.syncedTop = null;
      followSourceScroll();
    }
    if (data.status === "pending") translation.timer = setTimeout(() => scheduleTranslation(0), wait);
    // A command that failed is tried again now and then, and the line goes once it works.
    else if (data.error) translation.timer = setTimeout(() => scheduleTranslation(0), 60000);
  }

  // One paragraph: line by line, each source line's translation beside its number, a click on
  // it showing that line; or one block beside the paragraph's lines.
  function translationItem(file, paragraph) {
    const attributes = {
      class: ["translation-para", paragraph.lines ? "by-line" : "", paragraph.text == null ? "pending" : "",
        paragraph.on_page ? "on-page" : ""].filter(Boolean).join(" "),
      title: `Open ${file}:${paragraph.line_start}-${paragraph.line_end} in the editor`,
      data: { start: paragraph.line_start, end: paragraph.line_end },
      onclick: () => showInSource(file, paragraph.line_start),
    };
    if (paragraph.lines) {
      return h("div", attributes, ...paragraph.lines.map(({ line, text }) => h("div", {
        class: "translation-row",
        title: `Open ${file}:${line} in the editor`,
        data: { line },
        onclick: (event) => {
          event.stopPropagation();
          showInSource(file, line);
        },
      }, h("span", { class: "translation-line", text: String(line) }), h("span", { class: "translation-text", text }))));
    }
    return h("div", attributes, h("span", {
      class: "translation-line",
      text: paragraph.line_start === paragraph.line_end
        ? String(paragraph.line_start) : `${paragraph.line_start}–${paragraph.line_end}`,
    }), h("span", { class: "translation-text", text: paragraph.text ?? "Translating…" }));
  }

  // The paragraph holding the editor's cursor, while the two show the same file.
  function markTranslationCursor() {
    const line = source.started() && translation.file === source.file()
      ? source.cursorRow() + 1 : null;
    let marked = null;
    for (const item of $("#translation-body").children) {
      const here = line !== null && Number(item.dataset.start) <= line && line <= Number(item.dataset.end);
      item.classList.toggle("at-cursor", here);
      if (here) marked = item;
    }
    return marked;
  }

  // A file the editor opened, which the translation follows while the Source shows it.
  function followSourceFile() {
    if (workspace.view() !== "pdf") scheduleTranslation(300);
  }

  function followSourceCursor() {
    if (!translating()) return;
    const item = markTranslationCursor();
    if (item === null) return;
    const body = $("#translation-body");
    const above = item.offsetTop < body.scrollTop;
    const below = item.offsetTop + item.offsetHeight > body.scrollTop + body.clientHeight;
    if (above || below) body.scrollTop = Math.max(0, item.offsetTop - 8);
  }

  // With Sync checked, the translation scrolls with the editor while the two show the same
  // file: the line at the top of the editor, or the first line after it that has a
  // translation, comes to the top. A paragraph shown as one block comes as far into view as
  // that line is into the paragraph.
  function followSourceScroll() {
    if (!translating() || !$("#translation-sync").checked || !source.started()) return;
    if (translation.file !== source.file()) return;
    const editor = source.ace();
    const top = editor.renderer.getScrollTop();
    if (top === translation.syncedTop) return;
    translation.syncedTop = top;
    // The top screen row, wrapped lines counted, as the file's line it shows.
    const row = Math.floor(top / (editor.renderer.lineHeight || 1));
    const line = editor.session.screenToDocumentPosition(row, 0).row + 1;
    const body = $("#translation-body");
    const items = [...body.children].filter((item) => item.dataset.end);
    const item = items.find((each) => line <= Number(each.dataset.end)) ?? items.at(-1);
    if (!item) return;
    const rows = [...item.querySelectorAll(".translation-row")];
    if (rows.length) {
      const at = rows.find((each) => Number(each.dataset.line) >= line) ?? rows.at(-1);
      body.scrollTop = Math.max(0, at.offsetTop - 8);
      return;
    }
    const start = Number(item.dataset.start);
    const into = Math.max(0, Math.min(1, (line - start) / (Number(item.dataset.end) - start + 1)));
    body.scrollTop = Math.max(0, item.offsetTop - 8 + into * item.offsetHeight);
  }

  // The translation's type size, kept for next time, stepped as the editor's is.
  function translationFontSize() {
    let stored = 0;
    try { stored = Number(localStorage.getItem("texMcpTranslationFontSize")); } catch { /* the default */ }
    return stored >= 10 && stored <= 28 ? stored : 14;
  }

  function stepTranslationFontSize(step) {
    const size = Math.min(28, Math.max(10, translationFontSize() + step));
    try { localStorage.setItem("texMcpTranslationFontSize", String(size)); } catch { /* per-viewer only */ }
    $("#translation-body").style.fontSize = `${size}px`;
  }

  // The models of the user's own config file, by name, the one in use chosen in place of the
  // command's name. While none of them is in use the list chooses none, and the head names
  // the command that runs. Without models the head names the command alone.
  async function loadModels() {
    const response = await fetch("/translation/models");
    const data = response.ok ? await response.json() : { models: [], model: null };
    const select = $("#translation-model");
    select.replaceChildren(...data.models.map((name) => h("option", { value: name, text: name })));
    select.value = data.model ?? "";
    select.hidden = data.models.length === 0;
    $("#translation-tool").hidden = data.model !== null;
  }

  // A model chosen goes to the server by its name alone. Kept translations stay, and the
  // paragraphs not yet translated go to that model.
  async function chooseModel(name) {
    const response = await fetch("/translation/model", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name }),
    });
    const refused = response.ok ? null : await responseError(response);
    await loadModels();
    if (refused === null) scheduleTranslation(0);
    else sayInHead(refused);
  }

  // Retranslate: every paragraph of the file sent again, to come back line by line, once the
  // reader agrees to the number the server gave.
  async function translateAgain() {
    const data = translation.shown;
    if (!data) return;
    const what = data.again === 1 ? "the paragraph" : `all ${data.again} paragraphs`;
    if (!confirm(`Send ${what} of ${data.file} to ${data.translator} to translate `
      + `${data.again === 1 ? "it" : "them"} again, line by line?`)) return;
    const response = await fetch("/translations/again", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ file: data.file }),
    });
    if (response.ok) scheduleTranslation(0);
    else sayInHead(await responseError(response));
  }

  function attach() {
    $("#translation-btn").addEventListener("click", () => setTranslation(!translationShown()));
    $("#translation-file").addEventListener("change", () => scheduleTranslation(0));
    $("#translation-model").addEventListener("change", (event) =>
      chooseModel(event.target.value).catch((error) => console.error(error)));
    $("#translation-again-btn").addEventListener("click", () => translateAgain().catch((error) => console.error(error)));
    try { $("#translation-sync").checked = localStorage.getItem("texMcpTranslationSync") === "1"; } catch { /* off */ }
    $("#translation-sync").addEventListener("change", (event) => {
      try { localStorage.setItem("texMcpTranslationSync", event.target.checked ? "1" : "0"); } catch { /* per-viewer only */ }
      translation.syncedTop = null;
      followSourceScroll();
    });
    $("#translation-body").style.fontSize = `${translationFontSize()}px`;
    $("#translation-font-smaller-btn").addEventListener("click", () => stepTranslationFontSize(-1));
    $("#translation-font-larger-btn").addEventListener("click", () => stepTranslationFontSize(1));
    if (translationShown()) showTranslation();
  }

  function buildEnded() {
    if (!digest()) scheduleTranslation(0);
  }

  return {
    attach,
    buildEnded,
    applyLanguage: applyTranslationLanguage,
    schedule: scheduleTranslation,
    followCursor: followSourceCursor,
    followScroll: followSourceScroll,
    followFile: followSourceFile,
  };
}
