<img src="docs/images/logo.png" alt="" width="96">

# tex-mcp-web

[![tests](https://github.com/MiiKiyoshi/tex-mcp-web/actions/workflows/tests.yml/badge.svg)](https://github.com/MiiKiyoshi/tex-mcp-web/actions/workflows/tests.yml)
[![license](https://img.shields.io/github/license/MiiKiyoshi/tex-mcp-web)](LICENSE)
[![release](https://img.shields.io/github/v/release/MiiKiyoshi/tex-mcp-web)](https://github.com/MiiKiyoshi/tex-mcp-web/releases/latest)
[![python](https://img.shields.io/python/required-version-toml?tomlFilePath=https://raw.githubusercontent.com/MiiKiyoshi/tex-mcp-web/main/pyproject.toml)](pyproject.toml)
[![glama](https://glama.ai/mcp/servers/MiiKiyoshi/tex-mcp-web/badges/score.svg)](https://glama.ai/mcp/servers/MiiKiyoshi/tex-mcp-web)

**Comment on your paper's PDF, and the coding agent that did the research fixes the LaTeX.**

It makes giving feedback easier, without limiting what the agent can do.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/overview-dark.png">
  <img alt="Two ways a paper is revised with a model today, and tex-mcp-web below them. In a chat window, a sentence is copied out of the paper and pasted in, the model asks which paragraph is meant, and the change has to be found again in the paper. A one-shot rewrite takes one passage and returns nicer words, and never sees the code, the runs and logs, what was decided or the rest of the paper. With tex-mcp-web, five numbered comments on the PDF ask for a number, for the spread in a table, for a legend that can be read, for a cut to the page limit and for an answer to a co-author. One press of Call agent sends them to the terminal of the session that ran the analysis and wrote the paper. It reads the comments and its own logs, edits the paper and the script that draws the figure, compiles, and answers each thread: new wording to apply or reject, with the same claim fixed in the abstract, a rebuilt table, a redrawn figure, the cut, and a reply drafted for Overleaf that only you send." src="docs/images/overview.png">
</picture>

tex-mcp-web adds a review page for LaTeX papers to Claude Code and Codex. You open the page in
a browser and comment on the PDF, and the agent edits the source. It runs on Windows, macOS and
Linux.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/review-dark.webp">
  <img alt="A sentence selected in the PDF gets a comment asking for a number, and a box drawn over a table on the second page gets a comment asking for horizontal rules. One press of Call agent sends both. The agent proposes new wording for the sentence as an old and a new line, and answers that it added rules to the table. Once the wording is applied and the paper compiled, the PDF shows the new sentence and the ruled table." src="docs/images/review.webp">
</picture>

Select words in the PDF, or draw a box over a figure or a table, and write what should change.

**Call agent**, the bell button above the comment list, sends all your comments at once. The
agent edits the source, builds the PDF again and answers each comment. For a change of wording
it shows the old and the new text, and you apply or reject it.

The agent is the session you already work in. It wrote the code and ran the experiments, so it
answers from that work, and nothing is copied into another tool.

## Quick start

1. Paste this into Claude Code or Codex, and restart the agent when it is done:

   ```
   Install tex-mcp-web by following https://raw.githubusercontent.com/MiiKiyoshi/tex-mcp-web/main/INSTALL.md
   ```

   The agent says what it will install and installs once you agree.

2. Say `do tex init` in the session where you work. The agent finds the paper in the folder
   and saves the settings once you agree. If the paper is on Overleaf, give the agent the
   project's link, and the page brings the files in.

3. Open the address the agent gives, comment on the PDF, and press **Call agent**.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/setup-dark.webp">
  <img alt="In a terminal, a coding agent that has analyzed temperature logs is told do tex init. It finds no paper in the folder and asks where the paper is, and On Overleaf is picked from its three options. It asks whether other people log in to the machine, takes the project's link, asks where the paper's files go, asks how files sync, where By hand is picked, and asks whether to show the paper in another language, where Off is picked. It saves the settings and lists four steps for the page. On the review page, which says the paper is not in the folder yet, the Overleaf cookie is saved in Settings and Get is pressed. The paper comes from Overleaf and the page shows its compiled PDF." src="docs/images/setup.webp">
</picture>

You need Python 3.10 or newer and a LaTeX installation with `latexmk`. The agent checks both
and asks before it installs anything.

The page is served from your own machine and answers only to it. Your comments are kept in the
paper's folder. The page contacts three places: Overleaf when you connect it, the translation
program when you set one, and the package index once a day for a newer release.

## Work with co-authors on Overleaf

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/overleaf-thread-dark.webp">
  <img alt="In a co-author's thread from Overleaf, the agent has misread the request and drafted a gushing reply. After a private reply corrects it, the agent fixes the sentence, the PDF shows the change, and the draft for Overleaf shrinks to one short line, which is sent with the keys ss. The thread is then no longer marked unanswered." src="docs/images/overleaf-thread.webp">
</picture>

`do tex init` asks for the project's link, and **Connect Overleaf**, the leaf button in the
page's top bar, takes the same link. The page asks once for your Overleaf sign-in cookie.

Your co-authors' comments then appear on the page. Under each comment you talk with the agent
in private, and the agent drafts the reply. Only the reply you send appears on Overleaf.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/overleaf-thread-split-dark.png">
  <img alt="The same thread on the review page and on Overleaf. The review page shows the co-author's comment, the conversation with the agent marked private and the sent reply marked public, while Overleaf shows only the comment and the sent reply." src="docs/images/overleaf-thread-split.png">
</picture>

The agent also turns a rough note into a new comment for your co-authors. Edits they suggest
on Overleaf are accepted or rejected here. A search finds one comment by its writer, its file
and its date. [Working with Overleaf](docs/overleaf.md) shows each of these, and how the files
stay in sync with Overleaf.

## Read the paper in your language

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/translation-dark.webp">
  <img alt="In the Preview, Translation: Korean is chosen from the ⋯ menu. The pane under the PDF shows Translating… and then each paragraph of the source in Korean, with the paragraphs on page 1 marked. On page 2, the marks move to the Results, the table caption and the Discussion. Clicking the Korean Results paragraph opens the source beside the PDF at those lines, and clicking a line of the Method in the source moves the highlight in the pane to the Method paragraph." src="docs/images/translation.webp">
</picture>

The page shows each paragraph in your language under the PDF. A click on a translated
paragraph opens its lines in the source, and the paragraph you edit stays highlighted. You
choose the program that translates, so you choose the model and the cost.
[Translation](docs/reviewing.md#translation) describes the setup.

## More

- **Page limit.** The agent sees where the text ends and how many lines are left, so it can
  shorten the paper to fit and check the result. The **Problems** tab beside the comments
  shows you the same, and [Problems](docs/reviewing.md#problems) describes it.
- **Writing rules.** The agent reads your rules from a file before it edits, in every paper
  whose settings name the file. [Configuration](docs/configuration.md) describes the two
  settings, `guideline` and `references`.
- **Keyboard.** Every step works without the mouse, and the page's source editor has Vim keys.
  [Comment keys](docs/reviewing.md#comment-keys) lists them.
- **Working together.** On a Linux server, **Share** in Settings lets accounts you choose
  open the page, comment and call your agent, and each comment names its writer's account.
  [Working with others on this machine](docs/reviewing.md#working-with-others-on-this-machine)
  describes it.
- **Files.** The folder button at the left of the top bar lists the paper's sources and figures.
  You upload, rename and delete them there, and a deleted file stays in a trash for seven days.
  [Files](docs/reviewing.md#files) describes it.
- **Tablet and phone.** The page works by touch.
  [Opening the page from another device](docs/reviewing.md#opening-the-page-from-another-device)
  also covers an agent that runs on a server.
- **Settings.** `do tex init` saves them in `.tex-mcp-web.yaml`.
  [Configuration](docs/configuration.md) describes every field.

> ⭐ **If this helps your writing, please give it a star.** It helps others find the project.

## See also

[html-mcp-web](https://github.com/MiiKiyoshi/html-mcp-web) reviews an AI agent's HTML slides or reports the same way, and exports finished slides as an editable PowerPoint deck.

## Acknowledgements

tex-mcp-web is a hard fork of [queelius/scholia at commit `e6c7454`](https://github.com/queelius/scholia/commit/e6c745400d2ad70fb43eca053e31183d48765f89) (version 0.6.1) and has been developed independently since then under the MIT license; see [`LICENSE`](LICENSE). The PDF viewer is [EmbedPDF](https://github.com/embedpdf/embed-pdf-viewer) with its PDFium WebAssembly engine, whose notices are in [`tex_mcp_web/static/embedpdf/LICENSE`](tex_mcp_web/static/embedpdf/LICENSE) and [`tex_mcp_web/static/embedpdf/LICENSE.pdfium`](tex_mcp_web/static/embedpdf/LICENSE.pdfium). The bundled viewer differs from the release in its zoom gesture, which is described in [Reviewing in detail](docs/reviewing.md#the-pdf), and in drawing the pages on canvases instead of through PNG files. Syntax highlighting and completion in the source editor use [Ace Editor builds 1.44.0](https://github.com/ajaxorg/ace-builds/tree/v1.44.0) under the BSD-3-Clause license, and its notice is in [`tex_mcp_web/static/ace/LICENSE`](tex_mcp_web/static/ace/LICENSE).

The server reads the compiled PDF with [PyMuPDF](https://github.com/pymupdf/PyMuPDF), which is installed as a separate package and is licensed under the GNU AGPL 3.0 or a commercial license from Artifex.

<!-- mcp-name: io.github.MiiKiyoshi/tex-mcp-web -->
