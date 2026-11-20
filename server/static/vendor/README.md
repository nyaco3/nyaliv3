# Self-hosted browser dependencies

Downloaded from the official npm registry, using pinned versions:

| Package | Version | Browser file(s) | License | Downloaded |
| --- | --- | --- | --- | --- |
| marked | 18.1.3 | marked.umd.js | MIT | 2026-11-04 |
| DOMPurify | 3.4.17 | purify.min.js | MPL-2.0 OR Apache-2.0 | 2026-11-04 |
| jsQR | 1.4.0 | jsQR.js | Apache-2.0 | 2026-11-04 |
| KaTeX | 0.19.1 | katex/katex.min.js, katex/katex.min.css, katex/fonts/*.woff2 | MIT | 2026-11-13 |

`manifest.json` records the official package tarball URL, registry SHA-512 integrity
and the extracted browser file SHA-256. The tarball integrity was verified before
extracting only the explicit JS/CSS/font and license files; no package scripts were run.
License texts are retained next to each file. Do not replace a file without
updating its pinned version, integrity metadata and compatibility/security tests.

KaTeX ships only the `.woff2` font files. The upstream `katex.min.css` also listed
`.woff`/`.ttf` fallbacks that are not vendored (they would 404 if ever requested), so the
local copy has those 40 `src` entries removed and keeps only the existing woff2 sources.
This is the one local modification; the upstream SHA-256 is kept in `manifest.json`
under `local_modifications` and `files` records the SHA-256 of the modified file. Math is rendered with `trust: false`, bounded `maxSize`/`maxExpand` and
length limits (see `js/wb/math.js`); KaTeX output is built into detached DOM nodes,
never from model-provided HTML.

The page no longer loads these scripts or Google Fonts from external CDNs.
Self-hosting is not a substitute for XSS review, maintaining the sanitizer or
carefully testing main-page CSP against App Block/GenUI behavior.
