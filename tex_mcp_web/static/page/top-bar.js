// The top bar: one row at every width, which gives way a step at a time while it would spill
// over, and it holds the ⋯ menu, Settings and Download PDF. attachTopBar takes showSettings, which
// opens Settings, and digest, the digest of the PDF there is to download, null while there is none.

import { keepBarFitted } from "../shared/bar-fit.js";
import { $, h } from "../shared/dom.js";
import { attachMenu } from "./menu.js";

// How the top bar gives way (shared/bar-fit.js), one step at a time while it would spill over,
// on a tablet held upright as on a phone: the main file's name goes, the buttons draw as icons
// with Settings in the ⋯ menu, the faces after the first go, the tabs and the buttons draw
// closer together, the first face goes too, the git buttons drop their counts, which their
// tooltips still give, and last the tabs' names and the build's status end in an ellipsis. A
// phone's bar starts with the first two taken (style.css), and its status gives up what the
// row lacks before any step. Settings lists who is in the project whatever the bar shows.
const TOPBAR_STEPS = ["no-file", "icons", "one-face", "tight", "faceless", "countless", "tabs-cut"];

export function attachTopBar({ showSettings, digest }) {
  keepBarFitted($(".topbar"), TOPBAR_STEPS);
  // Any choice in the top bar's ⋯ menu closes it.
  attachMenu($("#more-btn"), $("#more-menu"), {
    closes: (target) => target.closest("#more-menu button"),
    opening: () => { $("#download-pdf-btn").disabled = !digest(); },
  });
  $("#settings-btn").addEventListener("click", () => showSettings());
  $("#settings-menu-btn").addEventListener("click", () => showSettings());
  $("#download-pdf-btn").addEventListener("click", () => h("a", { href: "/pdf/download", download: "" }).click());
}
