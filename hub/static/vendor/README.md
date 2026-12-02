# Vendored front-end libraries

Bundled so the Ask widget works offline and never changes underneath you. Each library keeps its
own license (see ../../../THIRD_PARTY.md); marked is the jsDelivr UMD build of this exact version.

| file | package | version |
|---|---|---|
| `marked.min.js` | marked (UMD build, MIT) | 18.1.1 |
| `pdfjs/pdf.min.mjs`, `pdfjs/pdf.worker.min.mjs` | pdfjs-dist (Apache-2.0) | 6.5.438 |
| `katex/katex.min.js`, `katex/katex.min.css`, `katex/fonts/*.woff2` | katex (MIT; CSS trimmed to woff2 fonts) | 0.19.1 |
| `purify.min.js` | dompurify (Apache-2.0 / MPL-2.0) | 3.5.0 |
| `highlight.min.js`, `highlight-github-dark.min.css` | @highlightjs/cdn-assets (BSD-3-Clause) | 11.12.0 |

`../chat_markdown.js` (ours) renders chat answers: Markdown via marked, LaTeX math via KaTeX,
sanitized with DOMPurify, code highlighted with highlight.js.
