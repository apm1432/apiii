# Mock Test: Google Sheet -> MongoDB

- Papers, progress and leaderboard are now stored in MongoDB (models/MockPaper.js, models/MockState.js).
- Old data is copied from the saved Apps Script URL: papers + leaderboard on first use, progress in the background / on first open. The Sheet is never changed.
- Repeat by hand: Admin > Mock Page > 2 (check / import button). Existing MongoDB records are not overwritten; a paper deleted here comes back if the Sheet still has it.
- Old name+PIN import still checks the PIN with the Sheet, so keep it deployed.
- Admin now sees the real reason of a database error, and it is logged.

## Update
- MongoDB: retries until connected, reconnects after about 2 minutes of failed pings.
- Google Sheet is the secondary backup for Mock Test data only (needs Apps Script URL + Admin PIN).
- utils/mockExtras.js: Mock 1,2,3 names, 2 confirmations, attempted marks, Solve & Tag leaderboard.
