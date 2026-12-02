# Vendored third-party web assets

The cockpit must work offline on the tailnet: no CDN is ever contacted at
runtime. Every third-party asset is committed here, pinned to an exact
version, and served by an explicit route in `agentos/server.py` with
`Cache-Control: public, max-age=31536000, immutable` — safe because the
loading URL carries the version (`?v=<version>`), so new bytes always get a
new URL.

## force-graph

- **Version:** 1.51.4 (pinned)
- **File:** `force-graph.min.js` (UMD build, exposes `window.ForceGraph`;
  d3-force bundled inside — no other files needed)
- **SHA-256:** `1008539bb9e171a0dc343453366451a1b3a6ded06028ef4f978608b658ba2d0a`
- **Source:** https://unpkg.com/force-graph@1.51.4/dist/force-graph.min.js
- **Upstream:** https://github.com/vasturiano/force-graph
- **License:** MIT — Copyright (c) 2018 Vasco Asturiano

  Permission is hereby granted, free of charge, to any person obtaining a
  copy of this software and associated documentation files (the "Software"),
  to deal in the Software without restriction, including without limitation
  the rights to use, copy, modify, merge, publish, distribute, sublicense,
  and/or sell copies of the Software, and to permit persons to whom the
  Software is furnished to do so, subject to the following conditions:

  The above copyright notice and this permission notice shall be included in
  all copies or substantial portions of the Software.

  THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
  IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
  FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
  AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
  LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING
  FROM, OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER
  DEALINGS IN THE SOFTWARE.

### Refresh procedure

1. `curl -sL https://unpkg.com/force-graph@<NEW>/dist/force-graph.min.js \
      -o agentos/web/vendor/force-graph.min.js`
2. Update the version in this file, the SHA-256
   (`shasum -a 256 agentos/web/vendor/force-graph.min.js`), and the
   `FORCE_GRAPH_SRC` `?v=` query in `agentos/web/app.js` (that busts the
   immutable cache).
3. Run the suite (`tests/test_graph_window.py` pins the file's presence) and
   eyeball the Graph tab via `tools/dev_cockpit.py`.
