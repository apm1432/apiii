'use strict';
// Telegram flow for "🐙 GitHub Push" (admin only - admin_bot.js already filters by ADMIN_TG_ID before calling us).
//
//   🐙 GitHub Push -> add token -> pick repo -> send ZIP -> preview (new / replace / identical) -> ✅ Confirm -> 1 commit
//   ⏪ Undo / Restore -> last 5 commits -> "undo last N" -> preview of what changes -> ✅ Confirm -> 1 restore commit
//
// The ZIP lives only in RAM (never written to disk). It is wiped (zero-filled) as soon as the push is done / cancelled /
// fails, and automatically after GITHUB_PUSH_ZIP_TTL_MS (default 20 min) if a preview is abandoned.
//
// Callback data all starts with "gh_". Several GitHub accounts (tokens) can be saved; all tokens are stored encrypted
// (AES-256-GCM) in ONE AppSetting document. Each chat works with one "active" account at a time.

const crypto = require('crypto');
const axios = require('axios');
const gh = require('./githubPush');

const PAGE_SIZE = 8;
const MAX_TG_DOWNLOAD = 20 * 1024 * 1024;        // Telegram Bot API: bots can download files up to 20 MB
const SETTING_KEY = 'githubPushAccounts';
const OLD_SETTING_KEY = 'githubPushToken';          // single-token version -> imported automatically
const LOGIN_RE = '[A-Za-z0-9-]{1,39}';
const DEFAULT_ZIP_TTL_MS = parseInt(process.env.GITHUB_PUSH_ZIP_TTL_MS, 10) || 20 * 60 * 1000;

const esc = s => String(s == null ? '' : s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
const fmtBytes = n => n >= 1048576 ? `${(n / 1048576).toFixed(1)} MB` : n >= 1024 ? `${(n / 1024).toFixed(1)} KB` : `${n} B`;
const clip = (s, n) => s.length > n ? s.slice(0, n - 1) + '…' : s;

// ---- token storage (encrypted in MongoDB so it survives restarts) -------------------------------------------
function keyBytes() {
    return crypto.createHash('sha256')
        .update(String(process.env.GITHUB_TOKEN_SECRET || process.env.SETTINGS_SECRET || process.env.JWT_SECRET || process.env.TELEGRAM_BOT_TOKENS || 'mpscpyq-github-push'))
        .digest();
}
function encrypt(plain) {
    const iv = crypto.randomBytes(12);
    const c = crypto.createCipheriv('aes-256-gcm', keyBytes(), iv);
    const ct = Buffer.concat([c.update(plain, 'utf8'), c.final()]);
    return [iv, c.getAuthTag(), ct].map(b => b.toString('base64')).join('.');
}
function decrypt(blob) {
    try {
        const [iv, tag, ct] = String(blob).split('.').map(p => Buffer.from(p, 'base64'));
        const d = crypto.createDecipheriv('aes-256-gcm', keyBytes(), iv);
        d.setAuthTag(tag);
        return Buffer.concat([d.update(ct), d.final()]).toString('utf8');
    } catch (e) { return null; }
}

function mongoStore() {
    const AppSetting = require('../models/AppSetting');
    const readRows = async () => {
        const row = await AppSetting.findOne({ key: SETTING_KEY }).lean();
        if (row && row.value && Array.isArray(row.value.accounts)) return row.value.accounts;
        // first run after the upgrade: import the old single token
        const old = await AppSetting.findOne({ key: OLD_SETTING_KEY }).lean();
        if (old && old.value && old.value.enc && old.value.login) return [{ login: old.value.login, enc: old.value.enc }];
        return [];
    };
    const writeRows = rows => AppSetting.updateOne({ key: SETTING_KEY }, { $set: { value: { accounts: rows } } }, { upsert: true });
    return {
        async list() {
            const out = [];
            for (const r of await readRows()) { const token = decrypt(r.enc); if (token) out.push({ login: r.login, token }); }
            return out;
        },
        async upsert(login, token) {
            const rows = (await readRows()).filter(r => r.login.toLowerCase() !== login.toLowerCase());
            rows.push({ login, enc: encrypt(token) });
            await writeRows(rows);
        },
        async remove(login) {
            await writeRows((await readRows()).filter(r => r.login.toLowerCase() !== login.toLowerCase()));
        }
    };
}

// ---- the flow ------------------------------------------------------------------------------------------------
function createGithubPushFlow({ getBot, store, zipTtlMs } = {}) {
    store = store || mongoStore();
    const ttl = zipTtlMs || DEFAULT_ZIP_TTL_MS;
    const sessions = new Map();                        // chatId -> { repos, repo, awaiting, analysis, busy }
    const S = chatId => { if (!sessions.has(chatId)) sessions.set(chatId, {}); return sessions.get(chatId); };

    let accounts;                                      // [{login, token}] ; undefined = not loaded yet
    async function loadAccounts(force) {
        if (accounts === undefined || force) { try { accounts = await store.list(); } catch (e) { accounts = accounts || []; } }
        return accounts;
    }
    // The account this chat works with: the chosen one, or the only one. null = none saved / must choose.
    async function getActive(chatId) {
        const list = await loadAccounts();
        const s = S(chatId);
        let a = s.account && list.find(x => x.login === s.account);
        if (!a && list.length === 1) a = list[0];
        s.account = a ? a.login : null;
        return a || null;
    }
    // Releases a loaded ZIP: stops its expiry timer, zero-fills the bytes, drops every reference.
    function dropAnalysis(s) {
        const a = s.analysis;
        if (a) {
            if (a.timer) clearTimeout(a.timer);
            if (a.zipBuf) { try { a.zipBuf.fill(0); } catch (e) { /* already gone */ } }
        }
        s.analysis = null;
    }
    function resetWork(s) { s.branches = null; s.repos = null; s.repo = null; dropAnalysis(s); s.commitMessage = null; s.restore = null; s.history = null; }

    // ---- small telegram helpers ----
    async function show(chatId, messageId, text, keyboard) {
        const bot = getBot();
        const opts = { parse_mode: 'HTML', disable_web_page_preview: true, reply_markup: { inline_keyboard: keyboard || [] } };
        if (messageId) {
            try { await bot.editMessageText(text, { chat_id: chatId, message_id: messageId, ...opts }); return messageId; }
            catch (e) { if (/not modified/i.test(e.message || '')) return messageId; }
        }
        const m = await bot.sendMessage(chatId, text, opts);
        return m.message_id;
    }
    const send = (chatId, text, keyboard) => show(chatId, null, text, keyboard);

    // ---- screens ----
    async function showHome(chatId, messageId) {
        const s = S(chatId);
        s.awaiting = null;
        const list = await loadAccounts();
        if (!list.length) {
            return show(chatId, messageId,
                `🐙 <b>GitHub Push</b>\n\nNo GitHub account added yet.\n\nTap <b>Add Account</b>, then send a Personal Access Token.\n• Classic token: scope <code>repo</code>\n• Fine-grained token: repository access + <b>Contents: Read and write</b>\n\nYou can add several accounts and switch between them.`,
                [[{ text: '➕ Add Account', callback_data: 'gh_addtoken' }], [{ text: '🔙 Back to Menu', callback_data: 'main_menu' }]]);
        }
        const acc = await getActive(chatId);
        if (!acc) return showAccounts(chatId, messageId);        // several accounts and none chosen yet
        const kb = [[{ text: '📂 Select Repo', callback_data: 'gh_repos_0' }]];
        if (s.repo) { kb.push([{ text: '📦 Send ZIP & Push', callback_data: 'gh_zip' }]); kb.push([{ text: '⏪ Undo / Restore commits', callback_data: 'gh_hist' }]); }
        kb.push([{ text: `👥 Accounts (${list.length})`, callback_data: 'gh_accts' }, { text: '➕ Add Account', callback_data: 'gh_addtoken' }]);
        kb.push([{ text: '🔙 Back to Menu', callback_data: 'main_menu' }]);
        return show(chatId, messageId,
            `🐙 <b>GitHub Push</b>\n\n👤 Account: <b>@${esc(acc.login)}</b>\n📂 Repo: ${s.repo ? `<b>${esc(s.repo.full_name)}</b>` : '<i>not selected</i>'}`, kb);
    }

    async function showAccounts(chatId, messageId) {
        const s = S(chatId);
        s.awaiting = null;
        const list = await loadAccounts();
        if (!list.length) return showHome(chatId, messageId);
        const active = await getActive(chatId);
        const kb = list.map(a => [
            { text: `${active && active.login === a.login ? '✅' : '👤'} @${a.login}`, callback_data: `gh_a_${a.login}` },
            { text: '🗑', callback_data: `gh_rm_${a.login}` }
        ]);
        kb.push([{ text: '➕ Add Account', callback_data: 'gh_addtoken' }]);
        kb.push([{ text: '🔙 Back', callback_data: active ? 'gh_home' : 'main_menu' }]);
        return show(chatId, messageId,
            `👥 <b>GitHub accounts</b> (${list.length})\n\nTap an account to work with it. 🗑 removes its saved token.\n${active ? `Active: <b>@${esc(active.login)}</b>` : '<i>Choose an account to continue.</i>'}`, kb);
    }

    async function showRepos(chatId, messageId, page, refresh) {
        const s = S(chatId);
        const acc = await getActive(chatId);
        if (!acc) return showHome(chatId, messageId);
        if (!s.repos || refresh) {
            await show(chatId, messageId, '⏳ Loading your repositories…', []);
            try { s.repos = await gh.listRepos(acc.token); }
            catch (e) { return showError(chatId, messageId, e); }
        }
        const pages = Math.max(1, Math.ceil(s.repos.length / PAGE_SIZE));
        page = Math.min(Math.max(0, page), pages - 1);
        const slice = s.repos.slice(page * PAGE_SIZE, (page + 1) * PAGE_SIZE);
        const kb = slice.map((r, i) => [{ text: `${r.private ? '🔒' : '📁'} ${clip(r.full_name, 42)}`, callback_data: `gh_repo_${page * PAGE_SIZE + i}` }]);
        const nav = [];
        if (page > 0) nav.push({ text: '⬅️ Prev', callback_data: `gh_repos_${page - 1}` });
        nav.push({ text: `${page + 1}/${pages}`, callback_data: `gh_repos_${page}` });
        if (page < pages - 1) nav.push({ text: 'Next ➡️', callback_data: `gh_repos_${page + 1}` });
        kb.push(nav);
        kb.push([{ text: '✍️ Type owner/repo', callback_data: 'gh_repotype' }, { text: '🔄 Refresh', callback_data: 'gh_repos_r' }]);
        kb.push([{ text: '🔙 Back', callback_data: 'gh_home' }]);
        return show(chatId, messageId,
            `📂 <b>Select a repository</b>\n@${esc(acc.login)} · ${s.repos.length} repo(s) you can push to\n\nTap one:`, kb);
    }

    async function showBranches(chatId, messageId, page) {
        const s = S(chatId);
        const acc = await getActive(chatId);
        if (!acc) return showHome(chatId, messageId);
        if (!s.repo) return showRepos(chatId, messageId, 0, false);
        if (!s.branches) {
            await show(chatId, messageId, '⏳ Loading branches…', []);
            try {
                const repo = await gh.getRepo(acc.token, s.repo.full_name);
                s.branches = await gh.listBranches(acc.token, s.repo.full_name, repo.default_branch);
                s.defaultBranch = repo.default_branch;
            } catch (e) { return showError(chatId, messageId, e); }
        }
        const pages = Math.max(1, Math.ceil(s.branches.length / PAGE_SIZE));
        page = Math.min(Math.max(0, page), pages - 1);
        const slice = s.branches.slice(page * PAGE_SIZE, (page + 1) * PAGE_SIZE);
        const cur = s.repo.branch || s.defaultBranch;
        const kb = slice.map((b, i) => [{ text: `${b === cur ? '✅ ' : '🌿 '}${clip(b, 40)}${b === s.defaultBranch ? ' (default)' : ''}`, callback_data: `gh_brs_${page * PAGE_SIZE + i}` }]);
        const nav = [];
        if (page > 0) nav.push({ text: '⬅️ Prev', callback_data: `gh_br_${page - 1}` });
        nav.push({ text: `${page + 1}/${pages}`, callback_data: `gh_br_${page}` });
        if (page < pages - 1) nav.push({ text: 'Next ➡️', callback_data: `gh_br_${page + 1}` });
        kb.push(nav);
        kb.push([{ text: '✍️ Type branch name', callback_data: 'gh_brtype' }]);
        kb.push([{ text: '🔙 Back', callback_data: 'gh_zip' }]);
        return show(chatId, messageId, `🌿 <b>Select the branch to push to</b>\n📂 ${esc(s.repo.full_name)}\nCurrent: <b>${esc(cur || 'default')}</b>`, kb);
    }

    async function showRepoReady(chatId, messageId) {
        const s = S(chatId);
        s.awaiting = 'zip';
        dropAnalysis(s);
        return show(chatId, messageId,
            `📂 Repo: <b>${esc(s.repo.full_name)}</b>\n🌿 Branch: <b>${s.repo.branch ? esc(s.repo.branch) : 'default'}</b>\n\n📦 Now send the <b>ZIP file</b> here (as a document, max 20 MB).\n\nIf the ZIP has a wrapper folder (like <code>repo-main/</code>) it is removed automatically — you will see the details before anything is pushed.`,
            [[{ text: '🌿 Change Branch', callback_data: 'gh_br_0' }], [{ text: '⏪ Undo / Restore commits', callback_data: 'gh_hist' }], [{ text: '📂 Change Repo', callback_data: 'gh_repos_0' }], [{ text: '🔙 Back', callback_data: 'gh_home' }]]);
    }

    async function showError(chatId, messageId, e) {
        const authProblem = e && e.status === 401;
        const kb = [];
        if (authProblem) kb.push([{ text: '🔑 Change Token', callback_data: 'gh_addtoken' }]);
        kb.push([{ text: '🐙 GitHub Menu', callback_data: 'gh_home' }]);
        return show(chatId, messageId, `❌ ${esc((e && e.message) || e)}`, kb);
    }

    // ---- preview ----
    function defaultMessage(p) {
        const parts = [];
        if (p.added.length) parts.push(`${p.added.length} new`);
        if (p.changed.length) parts.push(`${p.changed.length} updated`);
        if (p.deleted.length) parts.push(`${p.deleted.length} deleted`);
        return `Update via Telegram bot: ${parts.join(', ') || 'no changes'}`;
    }

    function renderPreview(s) {
        const a = s.analysis;
        const p = a.plan;
        const L = [];
        L.push(`🐙 <b>${esc(s.repo.full_name)}</b> · branch <code>${esc(a.branch)}</code>`);
        L.push(`👤 Account: <b>@${esc(a.account)}</b>`);
        L.push(`📦 <code>${esc(clip(a.zipName, 60))}</code> — ${a.parsed.files.length} files, ${fmtBytes(a.zipBytes)}`);
        if (a.parsed.wrapper) {
            L.push(p.strip
                ? `📁 Wrapper folder <code>${esc(a.parsed.wrapper)}/</code> → <b>removed</b> ✅`
                : `📁 Wrapper folder <code>${esc(a.parsed.wrapper)}/</code> → <b>kept</b> (files go inside that folder)`);
        } else {
            L.push('📁 No wrapper folder found');
        }
        const ig = a.parsed.ignored;
        const ignoredN = ig.junk + ig.git + ig.symlink + ig.unsafe + ig.tooBig;
        if (ignoredN) L.push(`🚫 Ignored: ${ignoredN} (junk/.git/symlink/unsafe/over 100 MB)`);
        L.push('', '━━━━━━━━━━━━━━');
        L.push(`🆕 New files (added): <b>${p.added.length}</b>`);
        L.push(`♻️ Existing files replaced: <b>${p.changed.length}</b>`);
        L.push(`⏭ Identical (not touched): <b>${p.unchanged}</b>`);
        if (p.deleted.length) L.push(`🗑 Deleted (in repo, missing in ZIP): <b>${p.deleted.length}</b>`);
        else L.push(`📌 In repo but not in ZIP (kept): <b>${p.remoteOnly}</b>`);
        L.push('━━━━━━━━━━━━━━');
        L.push(`📤 Will push: <b>${p.pushCount}</b> file(s) in <b>1 commit</b>`);
        L.push(`💬 <i>${esc(clip(s.commitMessage || defaultMessage(p), 150))}</i>`);
        if (p.lookalikes && p.lookalikes.length) {
            L.push('', '⚠️ <b>Check the folder layout</b> — these are pushed as NEW files, but a file with the same name already exists in another folder (the existing one is NOT updated):');
            for (const x of p.lookalikes.slice(0, 5)) L.push(`• <code>${esc(x.path)}</code> ← repo has <code>${esc(x.similar.join(', '))}</code>`);
            if (p.lookalikes.length > 5) L.push(`…and ${p.lookalikes.length - 5} more`);
            L.push('Put the file in the same folder inside the ZIP (e.g. <code>wapi/smart_router.py</code>) and send it again.');
        }
        if (a.remote.truncated) L.push('', '⚠️ The repo is very large — GitHub returned a partial file list, so the counts above may be approximate.');
        if (p.conflicts.length) {
            L.push('', '⛔ <b>File/folder name conflict</b> — cannot push:');
            for (const c of p.conflicts.slice(0, 5)) L.push(`• <code>${esc(c)}</code>`);
            if (p.conflicts.length > 5) L.push(`…and ${p.conflicts.length - 5} more`);
        }
        if (p.tooMany) L.push('', `⛔ ${p.pushCount} files is more than the limit of ${gh.MAX_PUSH_FILES} per commit. Send a smaller ZIP.`);
        if (!p.pushCount && !p.conflicts.length) L.push('', '✅ Nothing to push — the repo already matches the ZIP.');

        const kb = [];
        const canPush = p.pushCount > 0 && !p.tooMany && !p.conflicts.length;
        if (canPush) kb.push([{ text: '✅ Confirm & Push', callback_data: 'gh_confirm' }, { text: '❌ Cancel', callback_data: 'gh_cancel' }]);
        else kb.push([{ text: '❌ Close', callback_data: 'gh_cancel' }]);
        kb.push([{ text: '📄 File list', callback_data: 'gh_list' }, { text: '✏️ Commit message', callback_data: 'gh_msg' }]);
        if (a.parsed.wrapper) kb.push([{ text: p.strip ? '📁 Wrapper: removed → keep it' : '📁 Wrapper: kept → remove it', callback_data: 'gh_wrap' }]);
        kb.push([{ text: a.options.deleteMissing ? '🗑 Delete missing files: ON (tap for OFF)' : '🗑 Delete missing files: OFF (tap for ON)', callback_data: 'gh_del' }]);
        return { text: L.join('\n'), kb };
    }

    function recompute(s) {
        const a = s.analysis;
        a.plan = gh.buildPlan(a.parsed, a.remote, a.options);
    }

    async function showPreview(chatId, messageId) {
        const s = S(chatId);
        const { text, kb } = renderPreview(s);
        return show(chatId, messageId, text, kb);
    }

    async function loadRemote(token, fullName, wantBranch) {
        const repo = await gh.getRepo(token, fullName);
        if (repo.archived) throw new Error('This repository is archived (read-only).');
        if (repo.permissions && repo.permissions.push === false) throw new Error('This token has no write access to the repository.');
        const branch = wantBranch || repo.default_branch;
        const head = await gh.getHead(token, fullName, branch);
        if (!head && wantBranch) throw new Error(`Branch "${branch}" was not found in ${fullName} (or the token cannot see it). Pick another branch with 🌿 Change Branch.`);
        if (!head) throw new Error(`The repository has no commits on "${branch}" yet. Create the first commit on GitHub (e.g. add a README), then try again.`);
        const remote = await gh.getRemoteTree(token, fullName, head.treeSha);
        return { branch, head, remote };
    }

    // ---- receiving the ZIP ----
    async function onDocument(msg) {
        const bot = getBot();
        const chatId = msg.chat.id;
        const s = S(chatId);
        const doc = msg.document;
        const name = doc.file_name || 'upload.zip';
        const isZip = /\.zip$/i.test(name) || /zip/i.test(doc.mime_type || '');
        if (!isZip) { await bot.sendMessage(chatId, '⚠️ Please send a <b>.zip</b> file.', { parse_mode: 'HTML' }); return true; }
        const acc = await getActive(chatId);
        if (!acc) { await send(chatId, '🔑 First add / choose a GitHub account.', [[{ text: '🐙 GitHub Push', callback_data: 'gh_home' }]]); return true; }
        if (!s.repo) { await send(chatId, '📂 First select a repository.', [[{ text: '📂 Select Repo', callback_data: 'gh_repos_0' }]]); return true; }
        if (s.busy) { await bot.sendMessage(chatId, '⏳ Another push is still running.'); return true; }
        if (doc.file_size && doc.file_size > MAX_TG_DOWNLOAD) {
            await bot.sendMessage(chatId, `❌ ZIP is ${fmtBytes(doc.file_size)}. Telegram bots can download files only up to 20 MB — split it into smaller ZIPs.`);
            return true;
        }

        s.busy = true;
        s.awaiting = null;
        dropAnalysis(s);                                  // a previous, unconfirmed ZIP is wiped first
        let zipBuf = null;
        const statusId = await send(chatId, '⏳ Downloading ZIP…');
        try {
            const url = await bot.getFileLink(doc.file_id);
            const res = await axios.get(url, { responseType: 'arraybuffer', timeout: 120000, maxContentLength: MAX_TG_DOWNLOAD + 1024 * 1024 });
            zipBuf = Buffer.isBuffer(res.data) ? res.data : Buffer.from(res.data);     // no second copy in RAM

            await show(chatId, statusId, '⏳ Unpacking & comparing with the repository…', []);
            const parsed = await gh.parseZip(zipBuf);
            const { branch, head, remote } = await loadRemote(acc.token, s.repo.full_name, s.repo.branch);

            s.analysis = {
                account: acc.login, zipName: name, zipBytes: zipBuf.length, zipBuf, parsed, branch, head, remote,
                options: { stripWrapper: gh.suggestStrip(parsed, remote), deleteMissing: false }
            };
            s.commitMessage = null;
            const mine = s.analysis;
            mine.timer = setTimeout(() => { if (s.analysis === mine && !s.busy) dropAnalysis(s); }, ttl);   // abandoned preview -> wipe
            if (mine.timer.unref) mine.timer.unref();
            recompute(s);
            await showPreview(chatId, statusId);
        } catch (e) {
            console.error('[github push] analyze failed:', e.message);
            dropAnalysis(s);
            if (zipBuf) { try { zipBuf.fill(0); } catch (err) { /* ignore */ } }
            await showError(chatId, statusId, e);
        } finally {
            s.busy = false;
        }
        return true;
    }

    // ---- pushing ----
    async function doPush(chatId, messageId) {
        const s = S(chatId);
        const acc = await getActive(chatId);
        if (!acc || !s.analysis || s.analysis.account !== acc.login) return show(chatId, messageId, '⚠️ Session expired. Send the ZIP again.', [[{ text: '🐙 GitHub Menu', callback_data: 'gh_home' }]]);
        if (s.busy) return;
        s.busy = true;
        try {
            const a = s.analysis;
            // Has the branch moved since the preview? Then refresh the preview instead of pushing stale numbers.
            const head = await gh.getHead(acc.token, s.repo.full_name, a.branch);
            if (!head || head.commitSha !== a.head.commitSha) {
                await show(chatId, messageId, '🔄 The repository changed since the preview — refreshing…', []);
                const fresh = await loadRemote(acc.token, s.repo.full_name, s.repo.branch);
                a.branch = fresh.branch; a.head = fresh.head; a.remote = fresh.remote;
                recompute(s);
                const { text, kb } = renderPreview(s);
                await show(chatId, messageId, '🔄 <b>The repo changed, preview refreshed. Please check and confirm again.</b>\n\n' + text, kb);
                return;
            }

            const p = a.plan;
            const message = s.commitMessage || defaultMessage(p);
            let last = 0;
            await show(chatId, messageId, `🚀 Pushing ${p.pushCount} file(s) to <b>${esc(s.repo.full_name)}</b> (${esc(a.branch)})…`, []);
            const result = await gh.pushPlan({
                token: acc.token, repo: s.repo.full_name, branch: a.branch, head: a.head, plan: p, message,
                onProgress: ({ phase, done, total }) => {
                    const now = Date.now();
                    if (now - last < 2500 && done < total) return;
                    last = now;
                    const t = phase === 'commit' ? '📝 Creating commit…' : `⬆️ Uploading ${done}/${total}…`;
                    show(chatId, messageId, `🚀 Pushing to <b>${esc(s.repo.full_name)}</b>\n${t}`, []).catch(() => {});
                }
            });
            const summary = `🆕 ${p.added.length} new · ♻️ ${p.changed.length} replaced` + (p.deleted.length ? ` · 🗑 ${p.deleted.length} deleted` : '');
            await show(chatId, messageId,
                `✅ <b>Pushed!</b>\n\n📂 ${esc(s.repo.full_name)} · <code>${esc(a.branch)}</code>\n👤 @${esc(acc.login)}\n${summary}\n📤 ${result.files} file(s) in <b>1 commit</b>\n🔗 <a href="${esc(result.url)}">${esc(result.commitSha.slice(0, 7))}</a>`,
                [[{ text: '📦 Push another ZIP', callback_data: 'gh_zip' }, { text: '⏪ Undo this push', callback_data: 'gh_hist' }], [{ text: '🐙 GitHub Menu', callback_data: 'gh_home' }]]);
            dropAnalysis(s);
            s.commitMessage = null;
        } catch (e) {
            console.error('[github push] push failed:', e.message);
            dropAnalysis(s);
            await showError(chatId, messageId, new Error(`${e.message}\n\nNothing was changed on GitHub (the branch only moves at the very last step).\nThe ZIP was wiped from the server - send it again to retry.`));
        } finally {
            s.busy = false;
        }
    }

    // ================================================================= Undo / Restore =================================================================
    const ago = iso => {
        if (!iso) return '';
        const m = Math.max(0, Math.round((Date.now() - new Date(iso).getTime()) / 60000));
        if (m < 1) return 'just now';
        if (m < 60) return `${m} min ago`;
        const h = Math.round(m / 60);
        return h < 48 ? `${h} h ago` : `${Math.round(h / 24)} d ago`;
    };
    const commitLine = (c, i) => `${i}. <code>${esc(c.sha.slice(0, 7))}</code> ${esc(clip(c.message, 55))} · ${esc(ago(c.date))} · @${esc(c.author)}`;

    async function showHistory(chatId, messageId, note) {
        const s = S(chatId);
        const acc = await getActive(chatId);
        if (!acc) return showHome(chatId, messageId);
        if (!s.repo) return showRepos(chatId, messageId, 0, false);
        s.restore = null;
        await show(chatId, messageId, '⏳ Loading recent commits…', []);
        try {
            const repo = await gh.getRepo(acc.token, s.repo.full_name);
            if (repo.archived) throw new Error('This repository is archived (read-only).');
            const branch = s.repo.branch || repo.default_branch;
            const commits = await gh.listCommits(acc.token, s.repo.full_name, branch, 6);
            if (commits.length < 2) {
                return show(chatId, messageId, `⏪ <b>${esc(s.repo.full_name)}</b> · <code>${esc(branch)}</code>\n\nOnly ${commits.length} commit(s) on this branch — there is nothing to go back to.`,
                    [[{ text: '🔙 Back', callback_data: 'gh_home' }]]);
            }
            s.history = { branch, commits, account: acc.login };
            const maxUndo = Math.min(5, commits.length - 1);
            const kb = [];
            for (let n = 1; n <= maxUndo; n++) kb.push([{ text: `↩️ Undo last ${n} commit${n > 1 ? 's' : ''}`, callback_data: `gh_undo_${n}` }]);
            kb.push([{ text: '🔙 Back', callback_data: 'gh_home' }]);
            return show(chatId, messageId,
                `${note ? note + '\n\n' : ''}⏪ <b>Undo / Restore</b>\n📂 <b>${esc(s.repo.full_name)}</b> · branch <code>${esc(branch)}</code> · 👤 @${esc(acc.login)}\n\n` +
                `Latest commits (1 = newest):\n${commits.slice(0, 5).map((c, i) => commitLine(c, i + 1)).join('\n')}\n\n` +
                `Pick how many to undo. You will see exactly which files change before anything happens.`, kb);
        } catch (e) {
            console.error('[github push] history failed:', e.message);
            return showError(chatId, messageId, e);
        }
    }

    function renderRestore(s) {
        const r = s.restore;
        const d = r.diff;
        const total = d.reverted.length + d.restored.length + d.removed.length;
        const L = [];
        L.push(`⏪ <b>Undo last ${r.n} commit${r.n > 1 ? 's' : ''}</b>`);
        L.push(`📂 <b>${esc(s.repo.full_name)}</b> · branch <code>${esc(r.branch)}</code> · 👤 @${esc(r.account)}`);
        L.push('', 'Commits that will be undone:');
        r.undone.forEach((c, i) => L.push(commitLine(c, i + 1)));
        L.push('', `Repo goes back to the state of <code>${esc(r.target.sha.slice(0, 7))}</code> — ${esc(clip(r.target.message, 60))}`);
        if (r.undone.some(c => c.author.toLowerCase() !== r.account.toLowerCase())) L.push('⚠️ Some of these commits were made by someone else.');
        L.push('', '━━━━━━━━━━━━━━');
        L.push(`♻️ Files back to older content: <b>${d.reverted.length}</b>`);
        L.push(`🆕 Deleted files brought back: <b>${d.restored.length}</b>`);
        L.push(`🗑 Files removed (added by those commits): <b>${d.removed.length}</b>`);
        L.push(`⏭ Unchanged: <b>${d.same}</b>`);
        L.push('━━━━━━━━━━━━━━');
        if (r.approx) L.push('⚠️ The repo is very large — counts may be approximate (the restore itself is exact).');
        if (!total) L.push('✅ Nothing would change — the files are already identical to that state.');
        else L.push('ℹ️ Done as ONE new commit on top (history is kept, nothing is force-pushed), so you can undo it again later.');
        const kb = [];
        if (total) kb.push([{ text: '✅ Confirm Restore', callback_data: 'gh_undoy' }, { text: '❌ Cancel', callback_data: 'gh_hist' }]);
        else kb.push([{ text: '🔙 Back', callback_data: 'gh_hist' }]);
        if (total) kb.push([{ text: '📄 File list', callback_data: 'gh_rlist' }]);
        return { text: L.join('\n'), kb };
    }

    async function showUndoPreview(chatId, messageId, n) {
        const s = S(chatId);
        const acc = await getActive(chatId);
        const h = s.history;
        if (!acc || !h || !h.commits[n] || h.account !== acc.login) return showHistory(chatId, messageId);
        await show(chatId, messageId, '⏳ Comparing the two states…', []);
        try {
            const head = await gh.getHead(acc.token, s.repo.full_name, h.branch);
            if (!head || head.commitSha !== h.commits[0].sha) {
                return showHistory(chatId, messageId, '🔄 <b>The branch changed since the list was loaded — fresh list below.</b>');
            }
            const target = h.commits[n];
            const cur = await gh.getRemoteTree(acc.token, s.repo.full_name, head.treeSha);
            const tgt = await gh.getRemoteTree(acc.token, s.repo.full_name, target.tree);
            s.restore = { n, branch: h.branch, account: acc.login, head, target, undone: h.commits.slice(0, n), diff: gh.diffTrees(cur, tgt), approx: cur.truncated || tgt.truncated };
            const { text, kb } = renderRestore(s);
            return show(chatId, messageId, text, kb);
        } catch (e) {
            console.error('[github push] restore preview failed:', e.message);
            return showError(chatId, messageId, e);
        }
    }

    async function doRestore(chatId, messageId) {
        const s = S(chatId);
        const acc = await getActive(chatId);
        const r = s.restore;
        if (!acc || !r || r.account !== acc.login) return show(chatId, messageId, '⚠️ Session expired. Open the history again.', [[{ text: '⏪ History', callback_data: 'gh_hist' }]]);
        if (s.busy) return;
        s.busy = true;
        try {
            const head = await gh.getHead(acc.token, s.repo.full_name, r.branch);
            if (!head || head.commitSha !== r.head.commitSha) {
                s.restore = null;
                await showHistory(chatId, messageId, '🔄 <b>The branch changed since the preview — nothing was restored. Fresh list below.</b>');
                return;
            }
            await show(chatId, messageId, `⏪ Restoring <b>${esc(s.repo.full_name)}</b> to <code>${esc(r.target.sha.slice(0, 7))}</code>…`, []);
            const message = `Restore: undo last ${r.n} commit${r.n > 1 ? 's' : ''} (back to ${r.target.sha.slice(0, 7)}) via Telegram bot`;
            const out = await gh.restoreToTree({ token: acc.token, repo: s.repo.full_name, branch: r.branch, head, treeSha: r.target.tree, message });
            const d = r.diff;
            await show(chatId, messageId,
                `✅ <b>Restored!</b>\n\n📂 ${esc(s.repo.full_name)} · <code>${esc(r.branch)}</code>\n👤 @${esc(acc.login)}\n` +
                `♻️ ${d.reverted.length} reverted · 🆕 ${d.restored.length} brought back · 🗑 ${d.removed.length} removed\n🔗 <a href="${esc(out.url)}">${esc(out.commitSha.slice(0, 7))}</a>`,
                [[{ text: '⏪ History', callback_data: 'gh_hist' }], [{ text: '🐙 GitHub Menu', callback_data: 'gh_home' }]]);
            s.restore = null; s.history = null;
        } catch (e) {
            console.error('[github push] restore failed:', e.message);
            await showError(chatId, messageId, new Error(`${e.message}\n\nNothing was changed on GitHub.`));
        } finally {
            s.busy = false;
        }
    }

    async function sendRestoreList(chatId) {
        const s = S(chatId);
        if (!s.restore) return;
        const r = s.restore;
        const out = [`${s.repo.full_name} (${r.branch}) - undo last ${r.n} commit(s), back to ${r.target.sha.slice(0, 7)}`, ''];
        const block = (title, rows) => { out.push(`== ${title} (${rows.length}) ==`); rows.forEach(x => out.push(x)); out.push(''); };
        block('BACK TO OLDER CONTENT', r.diff.reverted);
        block('BROUGHT BACK (deleted since)', r.diff.restored);
        block('REMOVED (added since)', r.diff.removed);
        await getBot().sendDocument(chatId, Buffer.from(out.join('\n'), 'utf8'), { caption: '📄 Restore preview' }, { filename: 'restore-preview.txt', contentType: 'text/plain' });
    }

    // ---- file list as a .txt document ----
    async function sendFileList(chatId) {
        const s = S(chatId);
        if (!s.analysis) return;
        const p = s.analysis.plan;
        const out = [`${s.repo.full_name} (${s.analysis.branch})  <-  ${s.analysis.zipName}`, ''];
        const block = (title, rows) => { out.push(`== ${title} (${rows.length}) ==`); rows.forEach(r => out.push(r)); out.push(''); };
        block('NEW', p.added.map(x => x.path));
        block('REPLACED', p.changed.map(x => x.path));
        if (p.deleted.length) block('DELETED', p.deleted);
        await getBot().sendDocument(chatId, Buffer.from(out.join('\n'), 'utf8'), { caption: `📄 ${p.pushCount} file(s) to push` }, { filename: 'push-preview.txt', contentType: 'text/plain' });
    }

    // ---- public: callbacks ----
    async function handleCallback(query) {
        const chatId = query.message.chat.id;
        const messageId = query.message.message_id;
        const data = query.data || '';
        const s = S(chatId);
        try {
            if (s.busy && data !== 'gh_home') { await getBot().sendMessage(chatId, '⏳ Please wait — a ZIP is being processed / pushed.'); return true; }

            if (data === 'gh_home') { await showHome(chatId, messageId); return true; }

            if (data === 'gh_addtoken') {
                s.awaiting = 'token';
                await show(chatId, messageId,
                    '🔑 <b>Send the GitHub token now</b> (as a normal message). It can be for a new or an existing account.\n\nI will delete your message right after reading it.\n• Classic token: scope <code>repo</code>\n• Fine-grained: <b>Contents: Read and write</b> on the repos you want',
                    [[{ text: '🔙 Cancel', callback_data: 'gh_home' }]]);
                return true;
            }
            if (data === 'gh_accts') { await showAccounts(chatId, messageId); return true; }
            let m;
            if ((m = data.match(new RegExp(`^gh_a_(${LOGIN_RE})$`)))) {          // choose account
                const list = await loadAccounts();
                const a = list.find(x => x.login === m[1]);
                if (!a) { await showAccounts(chatId, messageId); return true; }
                if (s.account !== a.login) { s.account = a.login; resetWork(s); }
                await showRepos(chatId, messageId, 0, false);
                return true;
            }
            if ((m = data.match(new RegExp(`^gh_rm_(${LOGIN_RE})$`)))) {          // ask before removing
                await show(chatId, messageId, `🗑 Remove <b>@${esc(m[1])}</b>?\n\nIts saved token is deleted from the bot. (The token itself stays valid on GitHub - revoke it there if you want.)`,
                    [[{ text: '✅ Yes, remove', callback_data: `gh_rmy_${m[1]}` }, { text: '❌ No', callback_data: 'gh_accts' }]]);
                return true;
            }
            if ((m = data.match(new RegExp(`^gh_rmy_(${LOGIN_RE})$`)))) {
                await store.remove(m[1]);
                await loadAccounts(true);
                if (s.account === m[1]) { s.account = null; resetWork(s); }
                await showAccounts(chatId, messageId);
                return true;
            }
            if ((m = data.match(/^gh_repos_(\d+|r)$/))) {
                await showRepos(chatId, messageId, m[1] === 'r' ? 0 : parseInt(m[1], 10), m[1] === 'r');
                return true;
            }
            if ((m = data.match(/^gh_repo_(\d+)$/))) {
                const r = s.repos && s.repos[parseInt(m[1], 10)];
                if (!r) { await showRepos(chatId, messageId, 0, true); return true; }
                s.repo = { full_name: r.full_name, branch: null };
                s.branches = null;
                await showRepoReady(chatId, messageId);
                return true;
            }
            if ((m = data.match(/^gh_br_(\d+)$/))) { await showBranches(chatId, messageId, parseInt(m[1], 10)); return true; }
            if ((m = data.match(/^gh_brs_(\d+)$/))) {
                const b = s.branches && s.branches[parseInt(m[1], 10)];
                if (!b) { s.branches = null; await showBranches(chatId, messageId, 0); return true; }
                s.repo.branch = (b === s.defaultBranch) ? null : b;
                await showRepoReady(chatId, messageId);
                return true;
            }
            if (data === 'gh_brtype') {
                s.awaiting = 'branch';
                await show(chatId, messageId, '✍️ Send the branch name (e.g. <code>hermes</code>).', [[{ text: '🔙 Back', callback_data: 'gh_br_0' }]]);
                return true;
            }
            if (data === 'gh_repotype') {
                s.awaiting = 'repo';
                await show(chatId, messageId, '✍️ Send the repo as <code>owner/name</code> (e.g. <code>apm1432/apiii</code>), or <code>owner/name@branch</code> to pick a branch.', [[{ text: '🔙 Back', callback_data: 'gh_repos_0' }]]);
                return true;
            }
            if (data === 'gh_zip') {
                if (!s.repo) { await showRepos(chatId, messageId, 0, false); return true; }
                await showRepoReady(chatId, messageId);
                return true;
            }

            if (data === 'gh_hist') { await showHistory(chatId, messageId); return true; }
            if ((m = data.match(/^gh_undo_([1-5])$/))) { await showUndoPreview(chatId, messageId, parseInt(m[1], 10)); return true; }
            if (data === 'gh_undoy' || data === 'gh_rlist') {
                if (!s.restore) { await show(chatId, messageId, '⚠️ Session expired. Open the history again.', [[{ text: '⏪ History', callback_data: 'gh_hist' }]]); return true; }
                if (data === 'gh_rlist') await sendRestoreList(chatId); else await doRestore(chatId, messageId);
                return true;
            }

            // everything below needs a loaded preview
            if (['gh_wrap', 'gh_del', 'gh_list', 'gh_msg', 'gh_confirm'].includes(data) && !s.analysis) {
                await show(chatId, messageId, '⚠️ Session expired. Send the ZIP again.', [[{ text: '🐙 GitHub Menu', callback_data: 'gh_home' }]]);
                return true;
            }
            if (data === 'gh_wrap') { s.analysis.options.stripWrapper = !s.analysis.options.stripWrapper; recompute(s); await showPreview(chatId, messageId); return true; }
            if (data === 'gh_del') { s.analysis.options.deleteMissing = !s.analysis.options.deleteMissing; recompute(s); await showPreview(chatId, messageId); return true; }
            if (data === 'gh_list') { await sendFileList(chatId); return true; }
            if (data === 'gh_msg') {
                s.awaiting = 'commitmsg';
                s.previewMessageId = messageId;
                await send(chatId, '✏️ Send the commit message (max 500 characters).');
                return true;
            }
            if (data === 'gh_confirm') {
                const p = s.analysis.plan;
                if (!p.pushCount || p.tooMany || p.conflicts.length) { await showPreview(chatId, messageId); return true; }
                await doPush(chatId, messageId);
                return true;
            }
            if (data === 'gh_cancel') {
                dropAnalysis(s); s.commitMessage = null;
                await showRepoReady(chatId, messageId);
                return true;
            }
        } catch (e) {
            console.error('[github push] callback error:', e.message);
            await showError(chatId, messageId, e);
        }
        return true;
    }

    // ---- public: messages (token text, repo name, commit message, ZIP document) ----
    // returns true when the message was consumed by this flow
    async function handleMessage(msg) {
        const bot = getBot();
        const chatId = msg.chat.id;
        const s = S(chatId);
        const text = (msg.text || '').trim();

        if (msg.document) {
            if (s.awaiting === 'zip' || s.repo) return onDocument(msg);
            if (/\.zip$/i.test(msg.document.file_name || '')) {
                await send(chatId, '📦 To push a ZIP to GitHub, open the GitHub menu first.', [[{ text: '🐙 GitHub Push', callback_data: 'gh_home' }]]);
                return true;
            }
            return false;
        }
        if (!s.awaiting || !text) return false;
        if (text.startsWith('/')) { s.awaiting = null; return false; }      // /menu etc. cancels the prompt

        if (s.awaiting === 'token') {
            try { await bot.deleteMessage(chatId, msg.message_id); } catch (e) { /* older than 48h / no permission */ }
            if (!/^[A-Za-z0-9_\-]{20,255}$/.test(text)) {
                await bot.sendMessage(chatId, '❌ That does not look like a GitHub token. Send only the token (starts with <code>ghp_</code> or <code>github_pat_</code>).', { parse_mode: 'HTML' });
                return true;
            }
            const wait = await bot.sendMessage(chatId, '⏳ Checking token…');
            try {
                const user = await gh.getUser(text);
                const existed = (await loadAccounts()).some(a => a.login.toLowerCase() === user.login.toLowerCase());
                await store.upsert(user.login, text);
                await loadAccounts(true);
                s.account = user.login;
                resetWork(s);
                s.awaiting = null;
                await show(chatId, wait.message_id,
                    `✅ ${existed ? 'Token updated' : 'Account added'}: <b>@${esc(user.login)}</b> (now active).\n🧹 Your message with the token was deleted from this chat.`,
                    [[{ text: '📂 Select Repo', callback_data: 'gh_repos_0' }], [{ text: '👥 Accounts', callback_data: 'gh_accts' }]]);
            } catch (e) {
                await show(chatId, wait.message_id, `❌ ${esc(e.message)}\n\nSend a valid token, or go back.`, [[{ text: '🔙 Cancel', callback_data: 'gh_home' }]]);
            }
            return true;
        }

        if (s.awaiting === 'repo') {
            const acc = await getActive(chatId);
            let name = text.replace(/^https?:\/\/github\.com\//i, '').replace(/\/+$/, '');
            let typedBranch = null;
            let bm;
            if ((bm = name.match(/^([^@\s]+)@(\S+)$/)) || (bm = name.match(/^([^\/\s]+\/[^\/\s]+)\/tree\/(\S+)$/))) { name = bm[1]; typedBranch = bm[2]; }
            name = name.replace(/\.git$/i, '');
            if (!acc) { s.awaiting = null; return false; }
            if (!/^[\w.-]+\/[\w.-]+$/.test(name)) { await bot.sendMessage(chatId, '❌ Format must be owner/name or owner/name@branch, e.g. apm1432/apiii@hermes'); return true; }
            try {
                const repo = await gh.getRepo(acc.token, name);
                if (repo.permissions && repo.permissions.push === false) throw new Error('This token has no write access to that repository.');
                s.repo = { full_name: repo.full_name, branch: (typedBranch && typedBranch !== repo.default_branch) ? typedBranch : null };
                s.branches = null;
                await showRepoReady(chatId, null);
            } catch (e) {
                await send(chatId, `❌ ${esc(e.message)}`, [[{ text: '🔙 Back', callback_data: 'gh_repos_0' }]]);
            }
            return true;
        }

        if (s.awaiting === 'branch') {
            const acc = await getActive(chatId);
            if (!acc || !s.repo) { s.awaiting = null; return false; }
            const b = text;
            if (!/^[\w.\-\/]{1,200}$/.test(b) || b.includes('..')) { await bot.sendMessage(chatId, '❌ That is not a valid branch name.'); return true; }
            try {
                const head = await gh.getHead(acc.token, s.repo.full_name, b);
                if (!head) throw new Error(`Branch "${b}" not found in ${s.repo.full_name}.`);
                const repo = await gh.getRepo(acc.token, s.repo.full_name);
                s.repo.branch = (b === repo.default_branch) ? null : b;
                s.awaiting = null;
                await showRepoReady(chatId, null);
            } catch (e) {
                await send(chatId, `❌ ${esc(e.message)}`, [[{ text: '🔙 Back', callback_data: 'gh_br_0' }]]);
            }
            return true;
        }

        if (s.awaiting === 'commitmsg') {
            s.awaiting = null;
            s.commitMessage = clip(text, 500);
            if (s.analysis) { const { text: t, kb } = renderPreview(s); await send(chatId, t, kb); }
            return true;
        }
        return false;
    }

    return {
        menuButton: { text: '🐙 GitHub Push', callback_data: 'gh_home' },
        handleCallback,
        handleMessage,
        _sessions: sessions                 // test hook only
    };
}

module.exports = { createGithubPushFlow, mongoStore };
