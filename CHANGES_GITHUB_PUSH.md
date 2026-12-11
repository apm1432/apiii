# Telegram admin bot: 🐙 GitHub Push (ZIP -> one commit)

New button in the admin menu (`/menu`): **🐙 GitHub Push**. Admin only (same `ADMIN_TG_ID` check as the rest of the bot).

## Flow
1. **Add Account** - send a GitHub Personal Access Token (classic: scope `repo`; fine-grained: *Contents: Read and write*).
   The bot deletes your token message, checks it (`GET /user`) and stores it **encrypted (AES-256-GCM)** in `AppSetting`
   (key `githubPushAccounts`; encryption key = `GITHUB_TOKEN_SECRET` || `SETTINGS_SECRET` || `JWT_SECRET`).
   A token saved by the earlier single-token version (`githubPushToken`) is imported automatically.
   **Multiple accounts**: add as many tokens as you like (one per GitHub account). Sending a token of an account that is already
   saved just replaces its token.
2. **👥 Accounts** - tap an account to work with it (✅ = active), 🗑 removes it (asks first). With 2+ accounts the bot asks which one
   to use; with exactly one it is used automatically. Switching account resets the selected repo. The repo list, the preview and the
   push always use the active account (the preview shows `👤 Account: @name`).
3. **Select Repo** - buttons list the repos that account can push to (paged, 🔒 = private). Or type `owner/name`.
4. **Send ZIP** (document, max **20 MB**). The bot unpacks it in memory and compares every file with the repo's default branch (git blob SHA-1, so it is exact):
   ```
   📁 Wrapper folder apiii-main/ -> removed ✅
   🆕 New files (added): 12
   ♻️ Existing files replaced: 30
   ⏭ Identical (not touched): 100
   📌 In repo but not in ZIP (kept): 40
   📤 Will push: 42 file(s) in 1 commit
   ```
   Buttons: **✅ Confirm & Push** · ❌ Cancel · 📄 File list (full list as .txt) · ✏️ Commit message ·
   📁 Wrapper remove/keep · 🗑 Delete missing files ON/OFF.
5. **Confirm** -> everything is uploaded and ONE commit is made. Progress is shown live; the result has a link to the commit.

## ⏪ Undo / Restore (last 5 commits)
`GitHub Push` -> **⏪ Undo / Restore commits** (also offered as **⏪ Undo this push** right after a push).
1. Shows the 5 newest commits of the default branch (sha, message, age, author) and one button per step: **Undo last 1 … 5 commits**.
2. Tap one -> preview before anything happens: which commits are undone, which commit the repo goes back to, and
   `♻️ files back to older content` / `🆕 deleted files brought back` / `🗑 files removed (added by those commits)` / `⏭ unchanged`
   (+ 📄 File list as .txt). A warning appears if some of those commits were made by someone else.
3. **✅ Confirm Restore** -> ONE new commit on top of the branch whose tree is exactly the older state
   (`Restore: undo last N commit(s) (back to abc1234) via Telegram bot`). History is kept and nothing is force-pushed, so a restore can be
   undone again with the same menu. Because the old tree is reused there is no file-count limit.
4. If the branch moved after the list / preview was loaded, nothing is restored and a fresh list is shown.
Undo works on whatever the last commits are (also commits not made by this bot) and uses the active account's token.

## ZIP clean-up on the server
- The ZIP is **only in RAM, never written to disk**.
- It is **zero-filled and dropped** right after: a successful push, ❌ Cancel / Close, a failed push, a failed analysis, a new ZIP being sent,
  changing account / repo, and automatically **20 minutes** after an abandoned preview (`GITHUB_PUSH_ZIP_TTL_MS`).
- After a failed push the ZIP is gone too - send it again to retry.
- The copy of the ZIP message in your Telegram chat is not touched (the bot cannot and should not remove your chat history).

## Rules
- **Wrapper folder**: if every file sits inside one single top-level folder (GitHub's `repo-main/`, Windows/macOS zips) it is removed. Toggle it if that guess is wrong.
- **Ignored**: `__MACOSX/`, `.DS_Store`, `Thumbs.db`, anything under `.git/`, symlinks, files over 100 MB.
- **Identical files are not pushed** (no empty/noise commits). If nothing differs the bot says so and offers no Confirm button.
- **Files only in the repo are kept** unless you switch on *Delete missing files* (then they are listed as deleted before you confirm).
- **File modes**: an existing file keeps its repo mode (so `start.sh` stays executable even if the ZIP came from Windows). New files are `100755` only if the ZIP marks them executable.
- **Limit**: up to `GITHUB_PUSH_MAX_FILES` (default **5000**) added + replaced + deleted files per commit. More -> the preview refuses and asks for a smaller ZIP.
- **Never force-pushes**. If someone pushes between preview and Confirm, the preview is refreshed instead of pushing stale numbers.
  If anything fails before the last step the branch is untouched.
- Pushes to the repo's **default branch**. Empty repos (no commit yet) need a first commit on GitHub (e.g. a README).

## How 5000 files fit in one commit
Git Data API: text files go inline into `POST /git/trees` (250 per request, chained with `base_tree`), only binary / empty files need a
`POST /git/blobs` (4 in parallel), then a single `POST /git/commits` + `PATCH /git/refs` (`force:false`). 5000 files = ~20 tree requests.
Rate-limit / 5xx responses are retried with back-off.

## Files
- `utils/githubPush.js` (new) - GitHub API + ZIP reading + diff plan + push.
- `utils/githubPushBot.js` (new) - Telegram buttons / messages / state, token storage.
- `admin_bot.js` - 4 small hooks: require, menu button, message hook, `gh_*` callback hook.
- `package.json` / `package-lock.json` - new dependency `adm-zip`.
- `tests/githubpush.test.js` (new) - `node tests/githubpush.test.js` (mock GitHub API in-process, no network/DB): diff, wrapper, exec bit, CRLF, binary, 5000 files in 1 commit, 5001 refused, stale preview, full Telegram flow, multiple accounts, undo/restore, ZIP wipe + expiry.
- `tests/githubstore.test.js` (new) - encrypted account storage, upsert/remove, import of the old single token.

## Optional env
`GITHUB_PUSH_MAX_FILES` (default 5000) · `GITHUB_PUSH_ZIP_TTL_MS` (default 1200000 = 20 min) · `GITHUB_TOKEN_SECRET` (encryption key for the stored token; falls back to `SETTINGS_SECRET`/`JWT_SECRET`).
