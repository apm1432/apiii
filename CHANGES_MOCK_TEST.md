# Mock Test page (admin uploads ONE html page, students open it from the home screen)

## What students see
- Home screen: a **🧪 Mock Test** button (public/mocktest.js). It opens the page inside the app (full screen, "← Back" and the phone Back button work).
- The page uses the **logged-in site account**. Its own name + PIN login is switched off; nobody can use another person's account.
- Progress is saved to the Google Sheet under a hidden per-student key (derived from the site account), through our server.
- Leaderboard shows only the first 3 letters of the e-mail name (`rah***`). Seeing another student's solved paper is admin-only (switch in the panel).

## What the admin does (🧪 Mock Page button on the home screen)
1. Choose / paste the html file -> **Page सेव्ह करा**. The server moves the Google Sheet URL and Admin PIN out of the file, removes the embedded Apps Script code,
   and injects two small scripts (utils/mockShim.js). Uploading a newer version of the page later replaces it; papers/progress in the Sheet stay.
2. (Only if the file had no URL) type the Apps Script URL + Admin PIN in the panel. **Connection तपासा** checks it.
3. Options: show/hide for students, only paid students, allow peer view.
Site admins need no Admin Password inside the page: Add Paper works directly and goes through the server.

## Security
- No public URL: `GET /api/mock/page` needs the login token in the Authorization header (a link / address-bar visit gets 401) and the page is shown in an iframe.
- The Sheet URL, Admin PIN and each student's Sheet password never reach a browser; the page's calls go to `/api/mock/cloud`, which always uses the identity of the login token.
- Only admins can add / delete papers. Old name+PIN import is rate limited (5 tries / 15 min) and never creates Sheet accounts.

## Speed
- Page is cached in the browser (Cache API) and prefetched on the home screen; the window stays alive after Back (instant re-open, running exam not lost).
- Server caches papers + leaderboard (45 s, stale copy served at once), keeps each student's saved state in memory, queues saves (newest wins, max 3 Sheet calls at a time).

## Old progress
- Papers in the Sheet are untouched. Old name+PIN progress: in the page open "👤 <name>" -> **📥 जुना Progress आणा** and enter the old name + PIN once;
  it is merged into the site account (old data is never deleted).

## Files
utils/mockShim.js, utils/mockPage.js, utils/mockCloud.js, routes/mock.js, public/mocktest.js, public/mockadmin.js, tests/mock.test.js,
server.js (parsers, routes, flush on stop), nginx.conf (body size), public/index.html, public/examadmin.js.

## Environment (all optional)
`MOCK_SECRET` (>=16 chars) keeps the hidden Sheet passwords stable even if the database is replaced - recommended.
`MOCK_CLOUD_URL`, `MOCK_ADMIN_PIN` are only fallbacks; the panel / uploaded page win.


## Update: login-free page bundled by default (defaults/mock-test.html)
- `defaults/mock-test.html` is the Mock Test page WITHOUT its own login (no name / PIN form, no logout, no login pop-up). The account is always the
  logged-in site account (the shim fills it in), so every score, answer and leaderboard entry belongs to that user - no separate account.
- It has **no Sheet URL and no Admin PIN inside** (the embedded Apps Script template only has the placeholder `SET YOUR PIN HERE`, which the server
  never mistakes for a real PIN, so uploading this file can never overwrite the URL / PIN you saved).
- Fresh database: the bundled page is used automatically (`utils/mockPage.js` -> `loadBundledDefault()`), the Mock Test button works at once.
  Admin > 🧪 Mock Page > **HTML फाईल निवडा** > **Page सेव्ह करा** replaces it (stored in the database, wins over the bundled file).
  "Page काढा" removes it for good (the bundled page does not come back on its own). To go back to the bundled page: upload `defaults/mock-test.html` again.
- Google Sheet URL + Admin PIN: type them in Admin > 🧪 Mock Page > 2️⃣ (saved on the server; **Connection तपासा** checks them), or set the env vars
  `MOCK_CLOUD_URL` / `MOCK_ADMIN_PIN`. Changing them later takes effect immediately (caches are reset), no new upload needed.
- A newer HTML later: upload it in the same panel. If that file still contains an Apps Script URL / ADMIN_PIN they are moved to the server (and replace the saved ones).

## Update: only site admins can add / delete papers
- Lock 1 (server, the real one): `POST /api/mock/cloud` `savePaper` / `deletePaper` is refused for every non-admin (admin = `isAdmin` in the User collection, read from the
  login token - the page / a typed PIN cannot change it). A refused request never reaches the Google Sheet. Tested in `tests/mock.routes.test.js`.
- Lock 2 (page): for students the Add Paper button, the paper list with the delete buttons and the whole Add Paper window are removed, the page's own add / delete
  code is switched off, and importing a progress JSON no longer brings papers in. Admins see everything and need no Admin Password.
- The shim is re-injected every time the saved page is loaded (`injectShim` in utils/mockPage.js), so this change reaches a page that was uploaded earlier - no re-upload needed.
- Tests: `node tests/mock.test.js` and `node tests/mock.routes.test.js`.
