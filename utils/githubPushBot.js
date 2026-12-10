'use strict';
// Telegram flow for "🐙 GitHub Push" (admin only - admin_bot.js already filters by ADMIN_TG_ID before calling us).
//
//   🐙 GitHub Push -> add token -> pick repo -> send ZIP -> preview (new / replace / identical) -> ✅ Confirm -> 1 commit
//
// Callback data all starts with "gh_". The token is stored encrypted (AES-256-GCM) in the AppSetting collection.

const crypto = require('crypto');
const axios = require('axios');
const gh = require('./githubPush');

const PAGE_SIZE = 8;
const MAX_TG_DOWNLOAD = 20 * 1024 * 1024;        // Telegram Bot API: bots can download files up to 20 MB
const SETTING_KEY = 'githubPushToken';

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
    return {
        async load() {
            const row = await AppSetting.findOne({ key: SETTING_KEY }).lean();
            if (!row || !row.value || !row.value.enc) return null;
            const token = decrypt(row.value.enc);
            return token ? { token, login: row.value.login || '' } : null;
        },
        async save(token, login) {
            await AppSetting.updateOne({ key: SETTING_KEY }, { $set: { value: { enc: encrypt(token), login } } }, { upsert: true });
        },
        async clear() { await AppSetting.deleteOne({ key: SETTING_KEY }); }
    };
}

// ---- the flow ------------------------------------------------------------------------------------------------
function createGithubPushFlow({ getBot, store } = {}) {
    store = store || mongoStore();
    const sessions = new Map();                        // chatId -> { repos, repo, awaiting, analysis, busy }
    const S = chatId => { if (!sessions.has(chatId)) sessions.set(chatId, {}); return sessions.get(chatId); };

    let cached;                                        // undefined = not loaded yet, null = no token
    async function getAccount() {
        if (cached === undefined) { try { cached = await store.load(); } catch (e) { cached = null; } }
        return cached;
    }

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
        const acc = await getAccount();
        if (!acc) {
            return show(chatId, messageId,
                `🐙 <b>GitHub Push</b>\n\nNo GitHub token saved yet.\n\nTap <b>Add Token</b>, then send your Personal Access Token.\n• Classic token: scope <code>repo</code>\n• Fine-grained token: repository access + <b>Contents: Read and write</b>`,
                [[{ text: '🔑 Add Token', callback_data: 'gh_addtoken' }], [{ text: '🔙 Back to Menu', callback_data: 'main_menu' }]]);
        }
        const kb = [[{ text: '📂 Select Repo', callback_data: 'gh_repos_0' }]];
        if (s.repo) kb.push([{ text: '📦 Send ZIP & Push', callback_data: 'gh_zip' }]);
        kb.push([{ text: '🔑 Change Token', callback_data: 'gh_addtoken' }, { text: '🗑 Remove Token', callback_data: 'gh_rmtoken' }]);
        kb.push([{ text: '🔙 Back to Menu', callback_data: 'main_menu' }]);
        return show(chatId, messageId,
            `🐙 <b>GitHub Push</b>\n\n👤 Account: <b>@${esc(acc.login)}</b>\n📂 Repo: ${s.repo ? `<b>${esc(s.repo.full_name)}</b>` : '<i>not selected</i>'}`, kb);
    }

    async function showRepos(chatId, messageId, page, refresh) {
        const s = S(chatId);
        const acc = await getAccount();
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

    async function showRepoReady(chatId, messageId) {
        const s = S(chatId);
        s.awaiting = 'zip';
        s.analysis = null;
        return show(chatId, messageId,
            `📂 Repo: <b>${esc(s.repo.full_name)}</b>\n\n📦 Now send the <b>ZIP file</b> here (as a document, max 20 MB).\n\nIf the ZIP has a wrapper folder (like <code>repo-main/</code>) it is removed automatically — you will see the details before anything is pushed.`,
            [[{ text: '📂 Change Repo', callback_data: 'gh_repos_0' }], [{ text: '🔙 Back', callback_data: 'gh_home' }]]);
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

    async function loadRemote(token, fullName) {
        const repo = await gh.getRepo(token, fullName);
        if (repo.archived) throw new Error('This repository is archived (read-only).');
        if (repo.permissions && repo.permissions.push === false) throw new Error('This token has no write access to the repository.');
        const branch = repo.default_branch;
        const head = await gh.getHead(token, fullName, branch);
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
        const acc = await getAccount();
        if (!acc) { await send(chatId, '🔑 First add a GitHub token.', [[{ text: '🐙 GitHub Push', callback_data: 'gh_home' }]]); return true; }
        if (!s.repo) { await send(chatId, '📂 First select a repository.', [[{ text: '📂 Select Repo', callback_data: 'gh_repos_0' }]]); return true; }
        if (s.busy) { await bot.sendMessage(chatId, '⏳ Another push is still running.'); return true; }
        if (doc.file_size && doc.file_size > MAX_TG_DOWNLOAD) {
            await bot.sendMessage(chatId, `❌ ZIP is ${fmtBytes(doc.file_size)}. Telegram bots can download files only up to 20 MB — split it into smaller ZIPs.`);
            return true;
        }

        s.busy = true;
        s.awaiting = null;
        const statusId = await send(chatId, '⏳ Downloading ZIP…');
        try {
            const url = await bot.getFileLink(doc.file_id);
            const res = await axios.get(url, { responseType: 'arraybuffer', timeout: 120000, maxContentLength: MAX_TG_DOWNLOAD + 1024 * 1024 });
            const zipBuf = Buffer.from(res.data);

            await show(chatId, statusId, '⏳ Unpacking & comparing with the repository…', []);
            const parsed = await gh.parseZip(zipBuf);
            const { branch, head, remote } = await loadRemote(acc.token, s.repo.full_name);

            s.analysis = {
                zipName: name, zipBytes: zipBuf.length, parsed, branch, head, remote,
                options: { stripWrapper: true, deleteMissing: false }
            };
            s.commitMessage = null;
            recompute(s);
            await showPreview(chatId, statusId);
        } catch (e) {
            console.error('[github push] analyze failed:', e.message);
            s.analysis = null;
            await showError(chatId, statusId, e);
        } finally {
            s.busy = false;
        }
        return true;
    }

    // ---- pushing ----
    async function doPush(chatId, messageId) {
        const s = S(chatId);
        const acc = await getAccount();
        if (!acc || !s.analysis) return show(chatId, messageId, '⚠️ Session expired. Send the ZIP again.', [[{ text: '🐙 GitHub Menu', callback_data: 'gh_home' }]]);
        if (s.busy) return;
        s.busy = true;
        try {
            const a = s.analysis;
            // Has the branch moved since the preview? Then refresh the preview instead of pushing stale numbers.
            const head = await gh.getHead(acc.token, s.repo.full_name, a.branch);
            if (!head || head.commitSha !== a.head.commitSha) {
                await show(chatId, messageId, '🔄 The repository changed since the preview — refreshing…', []);
                const fresh = await loadRemote(acc.token, s.repo.full_name);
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
                `✅ <b>Pushed!</b>\n\n📂 ${esc(s.repo.full_name)} · <code>${esc(a.branch)}</code>\n${summary}\n📤 ${result.files} file(s) in <b>1 commit</b>\n🔗 <a href="${esc(result.url)}">${esc(result.commitSha.slice(0, 7))}</a>`,
                [[{ text: '📦 Push another ZIP', callback_data: 'gh_zip' }], [{ text: '🐙 GitHub Menu', callback_data: 'gh_home' }]]);
            s.analysis = null;
            s.commitMessage = null;
        } catch (e) {
            console.error('[github push] push failed:', e.message);
            await showError(chatId, messageId, new Error(`${e.message}\n\nNothing was changed on GitHub (the branch only moves at the very last step).`));
        } finally {
            s.busy = false;
        }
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
                    '🔑 <b>Send your GitHub token now</b> (as a normal message).\n\nI will delete your message right after reading it.\n• Classic token: scope <code>repo</code>\n• Fine-grained: <b>Contents: Read and write</b> on the repos you want',
                    [[{ text: '🔙 Cancel', callback_data: 'gh_home' }]]);
                return true;
            }
            if (data === 'gh_rmtoken') {
                await store.clear(); cached = null; sessions.delete(chatId);
                await showHome(chatId, messageId);
                return true;
            }
            let m;
            if ((m = data.match(/^gh_repos_(\d+|r)$/))) {
                await showRepos(chatId, messageId, m[1] === 'r' ? 0 : parseInt(m[1], 10), m[1] === 'r');
                return true;
            }
            if ((m = data.match(/^gh_repo_(\d+)$/))) {
                const r = s.repos && s.repos[parseInt(m[1], 10)];
                if (!r) { await showRepos(chatId, messageId, 0, true); return true; }
                s.repo = { full_name: r.full_name };
                await showRepoReady(chatId, messageId);
                return true;
            }
            if (data === 'gh_repotype') {
                s.awaiting = 'repo';
                await show(chatId, messageId, '✍️ Send the repo as <code>owner/name</code> (e.g. <code>apm1432/apiii</code>).', [[{ text: '🔙 Back', callback_data: 'gh_repos_0' }]]);
                return true;
            }
            if (data === 'gh_zip') {
                if (!s.repo) { await showRepos(chatId, messageId, 0, false); return true; }
                await showRepoReady(chatId, messageId);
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
                s.analysis = null; s.commitMessage = null;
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
                await store.save(text, user.login);
                cached = { token: text, login: user.login };
                s.repos = null; s.repo = null; s.analysis = null;
                s.awaiting = null;
                await show(chatId, wait.message_id, `✅ Token saved for <b>@${esc(user.login)}</b>.\n🧹 Your message with the token was deleted from this chat.`, [[{ text: '📂 Select Repo', callback_data: 'gh_repos_0' }]]);
            } catch (e) {
                await show(chatId, wait.message_id, `❌ ${esc(e.message)}\n\nSend a valid token, or go back.`, [[{ text: '🔙 Cancel', callback_data: 'gh_home' }]]);
            }
            return true;
        }

        if (s.awaiting === 'repo') {
            const acc = await getAccount();
            const name = text.replace(/^https?:\/\/github\.com\//i, '').replace(/\.git$/i, '').replace(/\/+$/, '');
            if (!acc) { s.awaiting = null; return false; }
            if (!/^[\w.-]+\/[\w.-]+$/.test(name)) { await bot.sendMessage(chatId, '❌ Format must be owner/name, e.g. apm1432/apiii'); return true; }
            try {
                const repo = await gh.getRepo(acc.token, name);
                if (repo.permissions && repo.permissions.push === false) throw new Error('This token has no write access to that repository.');
                s.repo = { full_name: repo.full_name };
                await showRepoReady(chatId, null);
            } catch (e) {
                await send(chatId, `❌ ${esc(e.message)}`, [[{ text: '🔙 Back', callback_data: 'gh_repos_0' }]]);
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
        handleMessage
    };
}

module.exports = { createGithubPushFlow };
