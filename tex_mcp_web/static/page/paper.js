// The paper as the server last described it at /paper: its main file, named in the top bar, its
// sections, its translation language and whether a build runs, and the digest of the last
// build's PDF, which names the PDF the Preview loads and the one a comment on it is placed on.
// createPaper takes nothing. It gives refresh(), current(), the paper as last read, digest(),
// setDigest(digest), for a build that ends with a new PDF, fetchPdf(digest), which fetches a PDF
// just built before the build has ended, pdfFetched(), settled once that is over, pdfUrl(), where
// the Preview loads the PDF from, and read(listener), which hands in a function called with the
// paper each time it is read.

import { $ } from "../shared/dom.js";
import { responseError } from "../shared/comment-api.js";
import { createListeners } from "../shared/listeners.js";

export function createPaper() {
  const read = createListeners();
  const state = {
    paper: null,
    pdfDigest: null,
    // The PDF fetched last by fetchPdf: its digest, the fetch and, once that is over, its address.
    fetched: { digest: null, over: null, url: null },
  };

  async function refreshPaper() {
    const response = await fetch("/paper");
    if (!response.ok) throw new Error(await responseError(response));
    state.paper = await response.json();
    state.pdfDigest = state.paper.pdf_digest;
    $("#main-file").textContent = state.paper.main_file;
    read.tell(state.paper);
  }

  // A PDF of some megabytes takes seconds on a slow network, and the server reads the new one for
  // about as long before the build ends. One that cannot be fetched is loaded as any other is.
  function fetchPdf(digest) {
    if (state.fetched.url) URL.revokeObjectURL(state.fetched.url);
    const fetched = { digest, over: null, url: null };
    state.fetched = fetched;
    fetched.over = (async () => {
      const response = await fetch(`/pdf?v=${encodeURIComponent(digest)}`);
      if (!response.ok) return;
      const pdf = await response.blob();
      if (state.fetched === fetched) fetched.url = URL.createObjectURL(pdf);
    })().catch((error) => console.error(error));
  }

  function pdfUrl() {
    const { digest, url } = state.fetched;
    if (url && digest === state.pdfDigest) return url;
    return `/pdf?v=${encodeURIComponent(state.pdfDigest ?? Date.now().toString())}`;
  }

  return {
    refresh: refreshPaper,
    fetchPdf,
    pdfFetched: () => state.fetched.over,
    pdfUrl,
    current: () => state.paper,
    digest: () => state.pdfDigest,
    setDigest: (digest) => { state.pdfDigest = digest; },
    read: read.add,
  };
}
