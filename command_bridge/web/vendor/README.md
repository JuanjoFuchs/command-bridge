# Vendored browser libraries

The canvas page loads these from this folder (`/vendor/...`), never a CDN. magnus, 2026-11-06 16:07: "Serve
them from the repo. It removes the cause rather than handling each failure, and his canvas stops depending on
the internet, which matters on his phone over Tailscale."

Each folder is one npm package at a pinned version with its licence beside it. The bytes are upstream's,
`.gitattributes` keeps git from touching their line endings, and `MANIFEST.json` holds each file's SHA-256, which
`tests/test_canvas_never_waits_on_a_cdn.py` checks along with every path `canvas/page.py` names.

| Folder | npm package | Licence | Loaded |
|---|---|---|---|
| `mermaid-11.17.2` | `mermaid` | MIT | Every canvas load |
| `highlightjs-11.12.0` | `@highlightjs/cdn-assets` | BSD-3-Clause | Every canvas load |
| `marked-14.1.4` | `marked` | MIT, with the Markdown.pl notice | Every canvas load |
| `vega-5.33.1` | `vega` | BSD-3-Clause | Every canvas load |
| `vega-lite-5.23.0` | `vega-lite` | BSD-3-Clause | Every canvas load |
| `vega-embed-6.29.0` | `vega-embed` | BSD-3-Clause | Every canvas load |
| `iconify-logos-1.2.19` | `@iconify-json/logos` | CC0-1.0 | When a diagram names the pack |
| `iconify-mdi-1.2.3` | `@iconify-json/mdi` | Apache-2.0 | When a diagram names the pack |
| `iconify-simple-icons-1.2.101` | `@iconify-json/simple-icons` | CC0-1.0 | When a diagram names the pack |
| `qrcodegen-9a217d4` | none: `nayuki/QR-Code-generator` at commit `9a217d4` | MIT | The pair page, for the phone app's QR code |

`qrcodegen` is the one file here that is not npm's bytes: upstream ships it only as TypeScript, so
`qrcodegen.js` is `typescript-javascript/qrcodegen.ts` at that commit compiled with `tsc` 5.6 (`--target es2017`),
its MIT header kept; `LICENSE` is that header.

Where a licence file came from outside the npm package, which ships none: `vega`'s is `LICENSE` at its `v5.33.1`
tag; the icon packs' are the upstream repos' (`gilbarbara/logos`, `Templarian/MaterialDesign`,
`simple-icons/simple-icons`), and `iconify-mdi` also carries the Apache text its licence points to. CC0 on a logo
pack gives no trademark rights: the logos remain their owners' marks.

To bump one: replace its folder (new version in the name), update `MANIFEST.json` and the path in `canvas/page.py`.
A wrong path fails the test above.
