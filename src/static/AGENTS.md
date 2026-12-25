# Static files (PWA)

Icons (`icon.svg` is the source; the PNGs are rendered from it),
`manifest.webmanifest`, `sw.js` and `offline.html`. `app/` holds the app's
`app.js` and `app.css` (see `templates/AGENTS.md`), loaded with
`?v=<version>` so a release replaces them. `amounts.js` reads and shows typed
amounts for both the app and the editor: read every typed amount with its
`parseAmount()`, which refuses what isn't clear in the user's number format,
never with `parseFloat`. The manifest and worker
are served from the root (`/manifest.webmanifest`, `/sw.js`, both public).

The worker only caches the offline page: never make it cache pages or
`/api/` responses, they hold financial data and are sent `no-store`.

Tests: `tests/test_pwa.py`, `tests/test_frontend.py` (the JavaScript).
