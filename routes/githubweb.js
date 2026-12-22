'use strict';
// Web "Manage -> GitHub Push". Admin only + password unlock. GitHub tokens never leave the server.
const express = require('express');
const crypto = require('crypto');
const buffer = require('buffer');
const bcrypt = require('bcryptjs');
const multer = require('multer');
const axios = require('axios');
const rateLimit = require('express-rate-limit');
const { authMiddleware } = require('../middleware/auth');
const User = require('../models/User');
const PushLog = require('../models/PushLog');
const gh = require('../utils/githubPush');
const { mongoStore } = require('../utils/githubPushBot');

const router = express.Router();
const store = mongoStore();
const TTL = 20 * 60 * 1000, UNLOCK_TTL = 15 * 60 * 1000, MAX_UP = 50 * 1024 * 1024;
const unlocks = new Map(), fails = new Map(), jobs = new Map(), progress = new Map(), busy = new Set();   // jobs: userId -> uploaded files + plans

function notify(text) {
    const t = String(process.env.TELEGRAM_BOT_TOKENS || '').split(',')[0].replace(/['"\s]/g, ''), chat = String(process.env.ADMIN_TG_ID || '').replace(/['"\s]/g, '').split(',')[0];
    if (t && chat) axios.post(`https://api.telegram.org/bot${t}/sendMessage`, { chat_id: chat, text: text.slice(0, 3900) }, { timeout: 10000 }).catch(() => {});
}
const bad = (msg, status = 400) => Object.assign(new Error(msg), { status, safe: true });
const wrap = fn => async (req, res) => {
    try { res.json({ success: true, ...(await fn(req)) }); }
    catch (e) {
        if (!e.safe && !e.isGitHub) console.error('[githubweb]', e.message);
        res.status(e.safe ? e.status : 400).json({ success: false, code: e.code, message: e.safe || e.isGitHub ? e.message : 'Request failed' });
    }
};
function drop(uid) {
    const j = jobs.get(uid);
    if (!j) return;
    clearTimeout(j.timer);
    for (const b of j.buffers) b.fill(0);
    jobs.delete(uid);
}

router.use(rateLimit({ windowMs: 5 * 60 * 1000, limit: 120, skip: r => r.path === '/progress', message: { success: false, message: 'Too many requests. Wait 5 minutes.' } }));
router.use(authMiddleware);
router.use(async (req, res, next) => {
    const u = await User.findById(req.user.id).select('isAdmin email password');
    if (!u || !u.isAdmin) return res.status(403).json({ success: false, message: 'Admin access required.' });
    req.admin = u; req.uid = String(u._id);
    next();
});

// Step-up: password again. 5 wrong = locked 30 min.
router.post('/unlock', wrap(async req => {
    const f = fails.get(req.uid) || { n: 0, until: 0 };
    if (f.until > Date.now()) throw bad('Locked for 30 minutes (too many wrong passwords).', 429);
    const pw = req.body && req.body.password;
    // count before the slow compare, so parallel guesses cannot all slip through
    f.n++; if (f.n >= 5) { f.until = Date.now() + 30 * 60 * 1000; f.n = 0; }
    fails.set(req.uid, f);
    const ok = typeof pw === 'string' && pw.length <= 200 && await bcrypt.compare(pw, req.admin.password);
    if (!ok) {
        if (f.until) notify(`🚨 GitHub panel locked: 5 wrong passwords for ${req.admin.email} (IP ${req.ip})`);
        throw bad('Wrong password.');
    }
    fails.delete(req.uid);
    const key = crypto.randomBytes(32).toString('hex');
    unlocks.set(req.uid, { key, sid: req.user.sid, until: Date.now() + UNLOCK_TTL });
    notify(`🔓 GitHub panel opened by ${req.admin.email} (IP ${req.ip})`);
    return { key };
}));
router.use((req, res, next) => {
    const u = unlocks.get(req.uid);
    if (!u || u.until < Date.now() || u.sid !== req.user.sid || req.get('X-GH-Unlock') !== u.key)
        return res.status(403).json({ success: false, code: 'LOCKED', message: 'Enter your password again.' });
    next();
});

async function account(login) {
    const a = (await store.list()).find(x => x.login === login);
    if (!a) throw bad('Account not found.');
    return a;
}
const repoName = r => { if (typeof r !== 'string' || !/^[\w.-]+\/[\w.-]+$/.test(r)) throw bad('Bad repo name.'); return r; };
async function load(token, repo, branch) {
    const b = branch || (await gh.getRepo(token, repo)).default_branch;
    const head = await gh.getHead(token, repo, b);
    if (!head) throw bad(`${repo}: branch "${b}" not found or repo is empty.`);
    const remote = await gh.getRemoteTree(token, repo, head.treeSha);
    return { branch: b, head, remote };
}

router.get('/accounts', wrap(async () => ({ accounts: (await store.list()).map(a => a.login) })));
router.post('/accounts', wrap(async req => {
    const t = String((req.body && req.body.token) || '').trim();
    if (!/^[A-Za-z0-9_]{20,255}$/.test(t)) throw bad('This does not look like a GitHub token.');
    const u = await gh.getUser(t);
    await store.upsert(u.login, t);
    notify(`➕ ${req.admin.email} added/updated GitHub account @${u.login} from the web`);
    return { login: u.login };
}));
router.get('/repos', wrap(async req => ({ repos: await gh.listRepos((await account(req.query.account)).token) })));
router.get('/repo', wrap(async req => {
    const { token } = await account(req.query.account), repo = repoName(req.query.repo);
    const info = await gh.getRepo(token, repo);
    const x = await load(token, repo, req.query.branch || info.default_branch);
    return { branch: x.branch, branches: await gh.listBranches(token, repo, info.default_branch), dirs: [...x.remote.dirs], files: [...x.remote.files.keys()] };
}));

router.get('/progress', wrap(async req => ({ progress: progress.get(req.uid) || {} })));
router.delete('/upload', wrap(async req => { drop(req.uid); return {}; }));

// one push/revert at a time per admin
const exclusive = fn => async req => {
    if (busy.has(req.uid)) throw bad('A push or revert is already running.');
    busy.add(req.uid);
    try { return await fn(req); } finally { busy.delete(req.uid); }
};
async function parallel(list, fn) {           // 3 repos at the same time
    let i = 0;
    await Promise.all([0, 1, 2].map(async () => { while (i < list.length) { const n = i++; await fn(list[n], n); } }));
}

const upload = multer({ storage: multer.memoryStorage(), limits: { fileSize: MAX_UP, files: 100, fields: 2, fieldSize: 100000 } }).array('files', 100);
router.post('/upload', (req, res, next) => {
    if (Number(req.get('content-length') || 0) > MAX_UP + 1024 * 1024) return res.status(413).json({ success: false, message: 'Max 50 MB.' });
    upload(req, res, e => e ? res.status(400).json({ success: false, message: e.message }) : next());
}, wrap(async req => {
    const list = req.files || [];
    if (!list.length) throw bad('No files.');
    if (list.reduce((n, f) => n + f.size, 0) > MAX_UP) throw bad('Max 50 MB.');
    drop(req.uid);
    const isZip = list.length === 1 && /\.zip$/i.test(list[0].originalname);
    let files, wrapper = null;
    if (isZip) {
        try { ({ files, wrapper } = await gh.parseZip(list[0].buffer)); } catch (e) { throw bad(e.message); }
    } else {
        files = list.map(f => {
            const name = Buffer.from(f.originalname, 'latin1').toString('utf8').split(/[\\/]/).pop();
            const d = f.buffer;
            return { segs: [name], size: d.length, exec: false, sha: gh.gitBlobSha(d), isText: !!d.length && !d.includes(0) && buffer.isUtf8(d), entry: { getData: () => d } };
        });
    }
    const source = list.length === 1 ? Buffer.from(list[0].originalname, 'latin1').toString('utf8') : `${list.length} files`;
    const job = { source, files, wrapper, isZip, buffers: list.map(f => f.buffer), plans: null, timer: setTimeout(() => drop(req.uid), TTL) };
    job.timer.unref();
    jobs.set(req.uid, job);
    return { isZip, wrapper, files: files.map((f, i) => ({ id: i, path: f.segs.join('/'), size: f.size })) };
}));

function cleanPath(p) {
    const s = String(p).replace(/\\/g, '/').split('/').map(x => x.trim()).filter(x => x && x !== '.');
    if (!s.length || s.some(x => x === '..' || x.toLowerCase() === '.git')) throw bad(`Unsafe path: ${p}`);
    return s;
}

// body: { account, targets:[{repo,branch}], items:[{id, folders:[..]}], wrap:'auto'|'remove'|'keep', deleteMissing }
router.post('/preview', wrap(async req => {
    const b = req.body || {}, job = jobs.get(req.uid);
    if (!job) throw bad('Upload expired. Choose the files again.');
    const { token, login } = await account(b.account);
    if (!Array.isArray(b.targets) || !b.targets.length || b.targets.length > 100) throw bad('Select 1 to 100 repos.');
    if (!Array.isArray(b.items) || !b.items.length) throw bad('Tick at least one file.');
    const plans = [], out = [];
    for (const t of b.targets) {
        const repo = repoName(t.repo);
        try {
            const x = await load(token, repo, t.branch);
            const strip = job.isZip && job.wrapper && (b.wrap === 'remove' || (b.wrap !== 'keep' && gh.suggestStrip({ files: job.files, wrapper: job.wrapper }, x.remote)));
            const all = new Set(job.files.map(f => (strip ? f.segs.slice(1) : f.segs).join('/')));
            const chosen = new Map();
            for (const it of b.items) {
                const f = job.files[it.id];
                if (!f) throw bad('Unknown file.');
                const paths = job.isZip ? [(strip ? f.segs.slice(1) : f.segs)]
                    : (Array.isArray(it.folders) && it.folders.length ? it.folders : ['']).slice(0, 20).map(d => cleanPath((d ? d + '/' : '') + f.segs[0]));
                for (const segs of paths) {
                    const key = segs.join('/');
                    if (chosen.has(key)) throw bad(`Two files go to the same place: ${key}`);
                    chosen.set(key, { ...f, segs });
                }
            }
            const del = job.isZip && b.deleteMissing === true;
            const plan = gh.buildPlan({ files: [...chosen.values()], wrapper: null }, x.remote, { stripWrapper: false, deleteMissing: del });
            // unticked files are still part of the ZIP: never delete them
            plan.deleted = plan.deleted.filter(p => !all.has(p));
            plan.pushCount = plan.added.length + plan.changed.length + plan.deleted.length;
            plan.tooMany = plan.pushCount > gh.MAX_PUSH_FILES;
            plans.push({ repo, branch: x.branch, head: x.head, plan });
            out.push({
                repo, branch: x.branch, unchanged: plan.unchanged, conflicts: plan.conflicts, lookalikes: plan.lookalikes,
                added: plan.added.map(f => f.path), changed: plan.changed.map(f => f.path), deleted: plan.deleted, tooMany: plan.tooMany
            });
        } catch (e) { out.push({ repo, error: e.message }); }
    }
    job.plans = { id: crypto.randomBytes(8).toString('hex'), account: login, list: plans };
    return { planId: job.plans.id, repos: out };
}));

router.post('/push', wrap(exclusive(async req => {
    const b = req.body || {}, job = jobs.get(req.uid);
    if (!job || !job.plans || job.plans.id !== b.planId) throw bad('Preview expired. Preview again.');
    const { account: login, list: all } = job.plans;
    if (all.some(p => p.plan.deleted.length) && b.confirmDelete !== true) throw bad('Confirm the deletion first.');
    job.plans = null;                                  // one preview = one push
    const { token } = await account(login);
    const list = all.filter(p => p.plan.pushCount && !p.plan.tooMany);
    const message = String(b.message || '').trim().slice(0, 500) || 'Update via web panel';
    const names = p => [...p.plan.added, ...p.plan.changed].map(x => x.path).concat(p.plan.deleted.map(d => 'DELETED ' + d));
    // saved BEFORE pushing, so a crash still leaves a record
    const log = await PushLog.create({ userId: req.uid, account: login, source: job.source, message, items: list.map(p => ({ repo: p.repo, branch: p.branch, status: 'pending', beforeTree: p.head.treeSha, files: names(p) })) });
    const state = Object.fromEntries(list.map(p => [p.repo, { phase: 'waiting', done: 0, total: p.plan.pushCount }]));
    progress.set(req.uid, state);
    clearTimeout(job.timer);
    const results = [];
    try {
        await parallel(list, async (p, i) => {
            let set;
            try {
                const head = await gh.getHead(token, p.repo, p.branch);
                if (!head || head.commitSha !== p.head.commitSha) throw new Error('Repo changed since preview. Preview again.');
                const r = await gh.pushPlan({ token, repo: p.repo, branch: p.branch, head, plan: p.plan, message, onProgress: x => Object.assign(state[p.repo], x) });
                state[p.repo].phase = 'done';
                results.push({ repo: p.repo, ok: true, url: r.url });
                set = { status: 'ok', url: r.url, afterTree: r.treeSha };
                notify(`🚀 Web push by ${req.admin.email}\n${p.repo} (${p.branch})\n${r.url}`);
            } catch (e) {
                state[p.repo].phase = 'failed';
                results.push({ repo: p.repo, ok: false, error: e.message });
                set = { status: 'failed', error: e.message };
            }
            await PushLog.updateOne({ _id: log._id }, { $set: Object.fromEntries(Object.entries(set).map(([k, v]) => [`items.${i}.${k}`, v])) })
                .catch(e => console.error('[githubweb] log', e.message));
        });
    } finally { if (jobs.get(req.uid) === job) drop(req.uid); }   // wipes ZIP/files from memory
    return { results };
})));

// ---- last 8 pushes (from DB) and revert across all repos ----
const recent = uid => PushLog.find({ userId: uid, 'items.status': 'ok' }).sort({ createdAt: -1 }).limit(8);
router.get('/pushes', wrap(async req => ({
    pushes: (await recent(req.uid)).map(l => ({ id: String(l._id), at: l.createdAt, source: l.source, message: l.message,
        items: l.items.map(i => ({ repo: i.repo, status: i.status, url: i.url, files: i.files.length })) }))
})));
// body: { ids:[push ids], repos:[names] (optional = all), confirm }
router.post('/revert', wrap(exclusive(async req => {
    const b = req.body || {}, ids = Array.isArray(b.ids) ? b.ids.map(String) : [];
    const logs = (await recent(req.uid)).filter(l => ids.includes(String(l._id)));   // newest first
    if (!ids.length || logs.length !== ids.length) throw bad('History changed. Open it again.');
    const only = Array.isArray(b.repos) ? new Set(b.repos.map(String)) : null;
    const groups = new Map();
    for (const log of logs) for (const it of log.items) {
        if (it.status !== 'ok' || (only && !only.has(it.repo))) continue;
        const k = [log.account, it.repo, it.branch].join(' ');
        if (!groups.has(k)) groups.set(k, { account: log.account, repo: it.repo, branch: it.branch, list: [] });
        groups.get(k).list.push(it);
    }
    if (!groups.size) throw bad('Select at least one repo.');
    const state = {}, results = [];
    if (b.confirm === true) progress.set(req.uid, state);
    await parallel([...groups.values()], async g => {
        const s = state[g.repo] = { phase: 'commit', done: 0, total: 1 };
        try {
            const { token } = await account(g.account);
            const head = await gh.getHead(token, g.repo, g.branch);
            if (!head) throw new Error('Branch not found.');
            const files = async sha => (await gh.getRemoteTree(token, g.repo, sha)).files;
            const steps = [];
            for (const it of g.list) steps.push({ paths: it.files.map(p => p.replace(/^DELETED /, '')), before: await files(it.beforeTree), after: await files(it.afterTree) });
            const plan = gh.planRevert(await files(head.treeSha), steps);
            if (plan.conflicts.length) throw new Error(`Changed later, revert the newer push first: ${plan.conflicts.slice(0, 5).join(', ')}`);
            if (b.confirm !== true) return results.push({ repo: g.repo, ok: true, info: `${plan.entries.length} file(s) revert होतील` });
            const r = plan.entries.length ? await gh.commitEntries({ token, repo: g.repo, branch: g.branch, head, entries: plan.entries, message: 'Revert push via web panel' }) : {};
            for (const it of g.list) { it.status = 'reverted'; it.revertUrl = r.url; it.revertedAt = new Date(); }
            s.phase = 'done'; s.done = 1;
            results.push({ repo: g.repo, ok: true, url: r.url, info: 'आधीच जुन्या स्थितीत' });
        } catch (e) { s.phase = 'failed'; results.push({ repo: g.repo, ok: false, error: e.message }); }
    });
    if (b.confirm === true) {
        for (const log of logs) await log.save();
        notify(`⏪ ${req.admin.email} reverted\n${results.map(r => `${r.ok ? '✅' : '❌'} ${r.repo}`).join('\n')}`);
    }
    return { results };
})));

router.get('/history', wrap(async req => {
    const { token } = await account(req.query.account), repo = repoName(req.query.repo);
    const branch = req.query.branch || (await gh.getRepo(token, repo)).default_branch;
    return { commits: await gh.listCommits(token, repo, branch, 6) };
}));
// without confirm:true -> preview only
router.post('/restore', wrap(async req => {
    const b = req.body || {}, { token } = await account(b.account), repo = repoName(b.repo), n = Number(b.n);
    const commits = await gh.listCommits(token, repo, b.branch, 6);
    if (!Number.isInteger(n) || n < 1 || n > 5 || !commits[n]) throw bad('Cannot undo that many commits.');
    if (commits[0].sha !== b.expected) throw bad('Branch changed. Open history again.');
    const head = await gh.getHead(token, repo, b.branch);
    if (!head || head.commitSha !== b.expected) throw bad('Branch changed. Open history again.');
    if (b.confirm !== true) {
        const d = gh.diffTrees(await gh.getRemoteTree(token, repo, head.treeSha), await gh.getRemoteTree(token, repo, commits[n].tree));
        return { reverted: d.reverted, restored: d.restored, removed: d.removed };
    }
    const r = await gh.restoreToTree({ token, repo, branch: b.branch, head, treeSha: commits[n].tree, message: `Restore: undo last ${n} commit(s) via web panel` });
    notify(`⏪ ${req.admin.email} undid ${n} commit(s) on ${repo} (${b.branch})\n${r.url}`);
    return { url: r.url };
}));

module.exports = router;
