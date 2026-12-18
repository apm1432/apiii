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
