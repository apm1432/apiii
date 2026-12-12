# GitHub Push: choose the branch (e.g. a fork's `hermes` branch)

Before, the bot always pushed to the repo's default branch. Now:
- After selecting a repo, tap **🌿 Change Branch** -> list of branches (✅ current, "(default)" marked) or **✍️ Type branch name**.
- Or type the repo as `owner/name@hermes` (a `https://github.com/owner/name/tree/hermes` link also works).
- Preview, push and **Undo / Restore** all use the chosen branch. Default = repo's default branch. Changing repo resets the branch.
- A missing branch gives a clear error instead of a push.

Files: `utils/githubPush.js` (`listBranches`), `utils/githubPushBot.js`, `tests/githubpush.test.js`.

## 403 "Resource not accessible by personal access token"
That comes from GitHub, not the bot: fine-grained token must have the **fork added under "Repository access"**, owner = your account,
**Contents: Read and write** (+ **Workflows** if `.github/workflows` is touched, e.g. with "Delete missing files" ON).
After creating a new token, send it again with **Add Account**.
