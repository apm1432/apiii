# Telegram admin bot: 🐙 GitHub Push (ZIP -> one commit)

New button in the admin menu (`/menu`): **🐙 GitHub Push**. Admin only (same `ADMIN_TG_ID` check as the rest of the bot).

## Flow
1. **Add Token** - send a GitHub Personal Access Token (classic: scope `repo`; fine-grained: *Contents: Read and write*).
   The bot deletes your token message, checks it (`GET /user`) and stores it **encrypted (AES-256-GCM)** in `AppSetting`
   (key `githubPushToken`; key = `GITHUB_TOKEN_SECRET` || `SETTINGS_SECRET` || `JWT_SECRET`). Change / remove it any time.
2. **Select Repo** - buttons list the repos that token can push to (paged, 🔒 = private). Or type `owner/name`.
3. **Send ZIP** - send the `.zip` as a document (Telegram bots can download up to **20 MB**).
4. The bot unpacks it in memory and compares every file with the repo's default branch (git blob SHA-1, so it is exact):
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
- `tests/githubpush.test.js` (new) - `node tests/githubpush.test.js` (mock GitHub API in-process, no network/DB): diff, wrapper, exec bit, CRLF, binary, 5000 files in 1 commit, 5001 refused, stale preview, full Telegram flow.

## Optional env
`GITHUB_PUSH_MAX_FILES` (default 5000) · `GITHUB_TOKEN_SECRET` (encryption key for the stored token; falls back to `SETTINGS_SECRET`/`JWT_SECRET`).
