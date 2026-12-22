'use strict';
// GitHub push engine used by the Telegram admin bot (see utils/githubPushBot.js).
//
//   parseZip()    reads a ZIP in memory, hashes every file the way git does (blob sha1), skips junk
//   buildPlan()   compares the ZIP with the repo's current tree -> new / replaced / identical / (optional) deleted
//   pushPlan()    uploads everything and makes ONE commit with the Git Data API (up to GITHUB_PUSH_MAX_FILES files)
//
// Why the Git Data API and not "one PUT per file": one request per file = one commit per file and secondary rate limits.
// Here: text files go inline into the tree request, only binary files need a blob request, then a single commit.

const crypto = require('crypto');
const buffer = require('buffer');
const axios = require('axios');
const AdmZip = require('adm-zip');

const API = (process.env.GITHUB_API_URL || 'https://api.github.com').replace(/\/+$/, '');
const MAX_PUSH_FILES = parseInt(process.env.GITHUB_PUSH_MAX_FILES, 10) || 5000;   // files changed/added/deleted per commit
const MAX_ZIP_ENTRIES = 50000;                    // sanity cap for the ZIP itself
const MAX_UNCOMPRESSED = 300 * 1024 * 1024;       // zip-bomb guard
const MAX_FILE_BYTES = 100 * 1024 * 1024;         // GitHub refuses blobs above 100 MB
const TREE_CHUNK_FILES = 250;                     // entries per "create tree" request
const TREE_CHUNK_BYTES = 3 * 1024 * 1024;         // inline text per "create tree" request
const BLOB_CONCURRENCY = 4;

const sleep = ms => new Promise(r => setTimeout(r, ms));
const tick = () => new Promise(r => setImmediate(r));

// ---------------------------------------------------------------------------------------------
// GitHub REST helper (auth, retries on rate limits / 5xx, readable errors)
// ---------------------------------------------------------------------------------------------
function ghError(res, token) {
    const apiMsg = res.data && res.data.message ? String(res.data.message) : '';
    let msg;
    if (res.status === 401) msg = 'GitHub token is invalid or expired.';
    else if (res.status === 403) msg = `GitHub refused (403). The token needs the "repo" scope (classic) or "Contents: Read and write" (fine-grained) for this repo. ${apiMsg}`;
    else if (res.status === 404) msg = `Not found (404). The repo/branch does not exist or this token cannot see it. ${apiMsg}`;
    else if (res.status === 409 && /empty/i.test(apiMsg)) msg = 'This repository is empty. Create the first commit on GitHub (e.g. add a README), then try again.';
    else if (res.status === 422) msg = `GitHub rejected the request (422): ${apiMsg}`;
    else msg = `GitHub error ${res.status}: ${apiMsg}`;
    const err = new Error(String(msg).split(token).join('***').trim());
    err.status = res.status;
    err.isGitHub = true;
    err.apiMessage = apiMsg;
    return err;
}

async function request(token, method, path, data) {
    const url = /^https?:/i.test(path) ? path : API + path;
    const MAX_TRIES = 5;
    let lastErr;
    for (let attempt = 1; attempt <= MAX_TRIES; attempt++) {
        let res;
        try {
            res = await axios({
                method, url, data,
                headers: {
                    Authorization: `Bearer ${token}`,
                    Accept: 'application/vnd.github+json',
                    'X-GitHub-Api-Version': '2022-11-28',
                    'User-Agent': 'mpscpyq-admin-bot'
                },
                timeout: 90000,
                maxBodyLength: Infinity,
                maxContentLength: Infinity,
                validateStatus: () => true
            });
        } catch (e) {                                   // network problem -> retry
            lastErr = new Error(`Network error talking to GitHub: ${String(e.code || e.message).split(token).join('***')}`);
            if (attempt < MAX_TRIES) { await sleep(1500 * attempt); continue; }
            throw lastErr;
        }
        if (res.status >= 200 && res.status < 300) return res;

        const h = res.headers || {};
        const text = typeof res.data === 'string' ? res.data : JSON.stringify(res.data || '');
        const limited = res.status === 429 || (res.status === 403 && (h['retry-after'] || h['x-ratelimit-remaining'] === '0' || /rate limit|abuse|secondary/i.test(text)));
        if ((limited || res.status >= 500) && attempt < MAX_TRIES) {
            let wait = 0;
            if (h['retry-after']) wait = parseInt(h['retry-after'], 10) * 1000;
            else if (h['x-ratelimit-remaining'] === '0' && h['x-ratelimit-reset']) wait = Math.max(0, parseInt(h['x-ratelimit-reset'], 10) * 1000 - Date.now()) + 1000;
            if (!wait || isNaN(wait)) wait = Math.min(60000, 2000 * 2 ** attempt);
            await sleep(Math.min(wait, 120000));
            continue;
        }
        throw ghError(res, token);
    }
    throw lastErr || new Error('GitHub request failed');
}

const encPath = p => String(p).split('/').map(encodeURIComponent).join('/');

// ---------------------------------------------------------------------------------------------
// Account / repo / branch queries
// ---------------------------------------------------------------------------------------------
async function getUser(token) {
    const res = await request(token, 'GET', '/user');
    return { login: res.data.login, scopes: res.headers['x-oauth-scopes'] || null };
}

// Repos the token can push to (newest push first). Up to 1000 repos.
async function listRepos(token) {
    const out = [];
    for (let page = 1; page <= 10; page++) {
        const res = await request(token, 'GET', `/user/repos?per_page=100&page=${page}&sort=pushed&affiliation=owner,collaborator,organization_member`);
        const rows = Array.isArray(res.data) ? res.data : [];
        for (const r of rows) {
            if (r.archived || r.disabled) continue;
            if (r.permissions && r.permissions.push === false) continue;
            out.push({ full_name: r.full_name, private: !!r.private, default_branch: r.default_branch || 'main' });
        }
        if (rows.length < 100) break;
    }
    return out;
}

// Branch names of a repo (up to 300), default branch first.
async function listBranches(token, fullName, defaultBranch) {
    const out = [];
    for (let page = 1; page <= 3; page++) {
        const res = await request(token, 'GET', `/repos/${encPath(fullName)}/branches?per_page=100&page=${page}`);
        const rows = Array.isArray(res.data) ? res.data : [];
        for (const b of rows) out.push(b.name);
        if (rows.length < 100) break;
    }
    if (defaultBranch) { const i = out.indexOf(defaultBranch); if (i > 0) { out.splice(i, 1); out.unshift(defaultBranch); } }
    return out;
}

async function getRepo(token, fullName) {
    const res = await request(token, 'GET', `/repos/${encPath(fullName)}`);
    return res.data;
}

// -> { commitSha, treeSha } or null when the branch / repo has no commits yet
async function getHead(token, fullName, branch) {
    let ref;
    try {
        ref = await request(token, 'GET', `/repos/${encPath(fullName)}/git/ref/heads/${encPath(branch)}`);
    } catch (e) {
        if (e.status === 404 || e.status === 409) return null;
        throw e;
    }
    const commitSha = ref.data.object.sha;
    const commit = await request(token, 'GET', `/repos/${encPath(fullName)}/git/commits/${commitSha}`);
    return { commitSha, treeSha: commit.data.tree.sha };
}

// -> { files: Map(path -> {sha, mode}), dirs: Set, truncated }
async function getRemoteTree(token, fullName, treeSha) {
    const res = await request(token, 'GET', `/repos/${encPath(fullName)}/git/trees/${treeSha}?recursive=1`);
    const files = new Map();
    const dirs = new Set();
    for (const t of res.data.tree || []) {
        if (t.type === 'blob') files.set(t.path, { sha: t.sha, mode: t.mode });
        else if (t.type === 'tree') dirs.add(t.path);
    }
    return { files, dirs, truncated: !!res.data.truncated };
}

// ---------------------------------------------------------------------------------------------
// ZIP reading
// ---------------------------------------------------------------------------------------------
function gitBlobSha(buf) {
    return crypto.createHash('sha1').update(`blob ${buf.length}\0`).update(buf).digest('hex');
}

function looksLikeText(buf) {
    if (!buf.length) return false;                        // empty files go through the blob API
    if (buf.includes(0)) return false;
    if (typeof buffer.isUtf8 === 'function') return buffer.isUtf8(buf);
    return Buffer.from(buf.toString('utf8'), 'utf8').equals(buf);
}

// Reads the ZIP, validates paths, hashes the content. Does NOT keep the file contents in memory
// (entries are decompressed again while pushing), so a 20 MB ZIP stays ~20 MB in RAM.
async function parseZip(zipBuffer) {
    let zip, entries;
    try {
        zip = new AdmZip(zipBuffer);
        entries = zip.getEntries();
    } catch (e) {
        throw new Error('This is not a valid ZIP file (or it is corrupted).');
    }
    if (entries.length > MAX_ZIP_ENTRIES) throw new Error(`ZIP has ${entries.length} entries - the limit is ${MAX_ZIP_ENTRIES}.`);

    const byPath = new Map();
    const ignored = { junk: 0, git: 0, symlink: 0, unsafe: 0, tooBig: 0 };
    let declared = 0;
    let n = 0;

    for (const e of entries) {
        if (++n % 200 === 0) await tick();               // keep the bot responsive on big ZIPs
        if (e.isDirectory) continue;

        const segs = String(e.entryName).replace(/\\/g, '/').split('/').filter(s => s !== '' && s !== '.');
        if (!segs.length) continue;
        if (segs.includes('..') || /^[A-Za-z]:$/.test(segs[0])) { ignored.unsafe++; continue; }
        const last = segs[segs.length - 1];
        if (segs[0] === '__MACOSX' || last === '.DS_Store' || last === 'Thumbs.db') { ignored.junk++; continue; }
        if (segs.some(s => s.toLowerCase() === '.git')) { ignored.git++; continue; }

        const unixMode = (e.attr >>> 16) & 0xFFFF;
        const fileType = unixMode & 0o170000;
        if (fileType === 0o120000) { ignored.symlink++; continue; }
        const exec = fileType === 0o100000 && (unixMode & 0o111) !== 0;

        const size = e.header.size;
        if (size > MAX_FILE_BYTES) { ignored.tooBig++; continue; }
        declared += size;
        if (declared > MAX_UNCOMPRESSED) throw new Error(`ZIP is too large when unpacked (limit ${Math.round(MAX_UNCOMPRESSED / 1048576)} MB).`);

        let data;
        try { data = e.getData(); }
        catch (err) { throw new Error(`Cannot unpack "${segs.join('/')}" - the ZIP is corrupted or password protected.`); }
        if (!data) throw new Error(`Cannot unpack "${segs.join('/')}" - the ZIP is corrupted or password protected.`);

        byPath.set(segs.join('/'), { segs, size: data.length, exec, sha: gitBlobSha(data), isText: looksLikeText(data), entry: e });
    }

    const files = [...byPath.values()];
    if (!files.length) throw new Error('The ZIP has no usable files.');

    // "wrapper" = the single top-level folder GitHub / Windows / macOS put around everything (e.g. repo-main/)
    let wrapper = null;
    const tops = new Set(files.map(f => f.segs[0]));
    if (tops.size === 1 && files.every(f => f.segs.length >= 2)) wrapper = [...tops][0];

    return { files, wrapper, ignored, totalBytes: files.reduce((a, f) => a + f.size, 0) };
}

// ---------------------------------------------------------------------------------------------
// Plan = what the push will do
// ---------------------------------------------------------------------------------------------
// Should the single top-level ZIP folder be removed? A real wrapper (repo-main/) must go, but a folder that is really
// part of the repo (a ZIP holding only wapi/smart_router.py) must stay, otherwise the file lands in the repo root and
// the real file is never updated. Decided by looking at the repo: whichever choice matches more existing files wins;
// on a tie the folder is kept when it already exists in the repo.
function suggestStrip(parsed, remote) {
    if (!parsed.wrapper) return false;
    let withWrapper = 0, withoutWrapper = 0;
    for (const f of parsed.files) {
        if (remote.files.has(f.segs.join('/'))) withWrapper++;
        if (remote.files.has(f.segs.slice(1).join('/'))) withoutWrapper++;
    }
    if (withWrapper !== withoutWrapper) return withoutWrapper > withWrapper;
    return !(remote.dirs.has(parsed.wrapper) || remote.files.has(parsed.wrapper));
}

function buildPlan(parsed, remote, { stripWrapper = true, deleteMissing = false } = {}) {
    const strip = !!(stripWrapper && parsed.wrapper);
    const added = [];
    const changed = [];
    let unchanged = 0;
    const zipPaths = new Set();
    const conflicts = [];

    for (const f of parsed.files) {
        const path = (strip ? f.segs.slice(1) : f.segs).join('/');
        zipPaths.add(path);
        const r = remote.files.get(path);

        // a file can't replace a folder (or live inside a path that is a file)
        if (remote.dirs.has(path)) { conflicts.push(`${path} (is a folder in the repo)`); continue; }
        if (!r) {
            const parts = path.split('/');
            let clash = null;
            for (let i = 1; i < parts.length; i++) {
                const prefix = parts.slice(0, i).join('/');
                if (remote.files.has(prefix)) { clash = prefix; break; }
            }
            if (clash) { conflicts.push(`${path} (${clash} is a file in the repo)`); continue; }
            added.push({ path, size: f.size, file: f, mode: f.exec ? '100755' : '100644' });
        } else if (r.sha === f.sha) {
            unchanged++;                                  // same bytes -> not touched (mode differences are ignored on purpose)
        } else {
            // keep the repo's existing mode (a ZIP made on Windows has no exec bit and would silently chmod -x start.sh)
            const mode = (r.mode === '100644' || r.mode === '100755') ? r.mode : (f.exec ? '100755' : '100644');
            changed.push({ path, size: f.size, file: f, mode });
        }
    }

    // new files whose file name already exists in the repo in ANOTHER folder (e.g. smart_router.py in the root while the
    // repo has wapi/smart_router.py) = most likely a ZIP with the wrong folder layout -> the preview warns about it
    const byName = new Map();
    for (const p of remote.files.keys()) {
        const n = p.split('/').pop();
        if (!byName.has(n)) byName.set(n, []);
        byName.get(n).push(p);
    }
    const lookalikes = [];
    for (const a of added) {
        const others = byName.get(a.path.split('/').pop());
        if (others && others.length) lookalikes.push({ path: a.path, similar: others.slice(0, 3) });
    }

    const missing = [];
    for (const p of remote.files.keys()) if (!zipPaths.has(p)) missing.push(p);
    const deleted = deleteMissing ? missing : [];
    const pushCount = added.length + changed.length + deleted.length;

    return {
        strip, added, changed, unchanged, deleted,
        remoteOnly: missing.length,
        conflicts,
        lookalikes,
        pushCount,
        tooMany: pushCount > MAX_PUSH_FILES
    };
}

// ---------------------------------------------------------------------------------------------
// Push: one commit
// ---------------------------------------------------------------------------------------------
async function runPool(items, concurrency, worker) {
    let next = 0;
    let failed = false;
    const runners = Array.from({ length: Math.min(concurrency, items.length) }, async () => {
        while (!failed) {
            const i = next++;
            if (i >= items.length) return;
            try { await worker(items[i], i); }
            catch (e) { failed = true; throw e; }
        }
    });
    await Promise.all(runners);
}

async function pushPlan({ token, repo, branch, head, plan, message, onProgress }) {
    const progress = (phase, done, total) => { if (onProgress) { try { onProgress({ phase, done, total }); } catch (e) {} } };
    const base = `/repos/${encPath(repo)}/git`;
    const toPush = [...plan.added, ...plan.changed];
    const total = toPush.length + plan.deleted.length;
    if (!total) throw new Error('Nothing to push.');
    if (total > MAX_PUSH_FILES) throw new Error(`Too many files for one commit (${total} > ${MAX_PUSH_FILES}).`);

    // 1) binary / empty files -> blobs (parallel)
    const treeEntries = [];                               // entries that already have a sha
    const inlineText = [];                                // text files, sent inline in the tree request
    const needBlob = [];
    for (const it of toPush) (it.file.isText ? inlineText : needBlob).push(it);

    let done = 0;
    progress('upload', done, total);
    await runPool(needBlob, BLOB_CONCURRENCY, async it => {
        const data = it.file.entry.getData();
        const res = await request(token, 'POST', `${base}/blobs`, { content: data.toString('base64'), encoding: 'base64' });
        treeEntries.push({ path: it.path, mode: it.mode, type: 'blob', sha: res.data.sha });
        progress('upload', ++done, total);
    });

    // 2) trees: chained "create tree" calls, each with base_tree = the previous result
    let currentTree = head.treeSha;
    let chunk = [];
    let chunkBytes = 0;
    const flush = async () => {
        if (!chunk.length) return;
        const res = await request(token, 'POST', `${base}/trees`, { base_tree: currentTree, tree: chunk });
        currentTree = res.data.sha;
        chunk = [];
        chunkBytes = 0;
    };
    const add = async (entry, bytes) => {
        chunk.push(entry);
        chunkBytes += bytes;
        if (chunk.length >= TREE_CHUNK_FILES || chunkBytes >= TREE_CHUNK_BYTES) await flush();
    };

    for (const e of treeEntries) await add(e, 200);
    for (const it of inlineText) {
        const content = it.file.entry.getData().toString('utf8');
        await add({ path: it.path, mode: it.mode, type: 'blob', content }, Buffer.byteLength(content));
        progress('upload', ++done, total);
        if (done % 100 === 0) await tick();
    }
    for (const p of plan.deleted) {
        await add({ path: p, mode: '100644', type: 'blob', sha: null }, 200);
        progress('upload', ++done, total);
    }
    await flush();

    // 3) commit + move the branch (never forced)
    progress('commit', total, total);
    const commit = await request(token, 'POST', `${base}/commits`, { message, tree: currentTree, parents: [head.commitSha] });
    try {
        await request(token, 'PATCH', `${base}/refs/heads/${encPath(branch)}`, { sha: commit.data.sha, force: false });
    } catch (e) {
        if (e.status === 422) throw new Error('The branch changed on GitHub while uploading (someone pushed). Nothing was changed - send the ZIP again.');
        throw e;
    }
    return { commitSha: commit.data.sha, treeSha: currentTree, url: `https://github.com/${repo}/commit/${commit.data.sha}`, files: total };
}

// ---------------------------------------------------------------------------------------------
// Restore ("undo last N commits")
// ---------------------------------------------------------------------------------------------
// Newest first. -> [{ sha, message (first line), date, author, tree }]
async function listCommits(token, fullName, branch, count = 6) {
    const res = await request(token, 'GET', `/repos/${encPath(fullName)}/commits?sha=${encodeURIComponent(branch)}&per_page=${count}`);
    return (Array.isArray(res.data) ? res.data : []).map(c => ({
        sha: c.sha,
        message: String((c.commit && c.commit.message) || '').split('\n')[0],
        date: (c.commit && c.commit.author && c.commit.author.date) || null,
        author: (c.author && c.author.login) || (c.commit && c.commit.author && c.commit.author.name) || '?',
        tree: c.commit && c.commit.tree && c.commit.tree.sha
    }));
}

// What would change if the repo went from `current` to `target` (both from getRemoteTree)
function diffTrees(current, target) {
    const reverted = [];          // exists in both, content (or mode) differs -> goes back to the older version
    const restored = [];          // only in target -> was deleted later, comes back
    const removed = [];           // only in current -> was added later, disappears
    let same = 0;
    for (const [p, t] of target.files) {
        const c = current.files.get(p);
        if (!c) restored.push(p);
        else if (c.sha !== t.sha || c.mode !== t.mode) reverted.push(p);
        else same++;
    }
    for (const p of current.files.keys()) if (!target.files.has(p)) removed.push(p);
    return { reverted, restored, removed, same };
}

// Makes ONE new commit on top of the branch whose tree is exactly `treeSha` (an older state).
// History is kept and nothing is force-pushed, so a restore can itself be undone.
async function restoreToTree({ token, repo, branch, head, treeSha, message }) {
    const base = `/repos/${encPath(repo)}/git`;
    const commit = await request(token, 'POST', `${base}/commits`, { message, tree: treeSha, parents: [head.commitSha] });
    try {
        await request(token, 'PATCH', `${base}/refs/heads/${encPath(branch)}`, { sha: commit.data.sha, force: false });
    } catch (e) {
        if (e.status === 422) throw new Error('The branch changed on GitHub meanwhile (someone pushed). Nothing was changed - open the history again.');
        throw e;
    }
    return { commitSha: commit.data.sha, url: `https://github.com/${repo}/commit/${commit.data.sha}` };
}

// Undo only the files of the chosen pushes. steps = newest first: [{ paths, before, after }] (tree file maps)
function planRevert(current, steps) {
    const now = new Map(current), changes = new Map(), conflicts = new Set();
    const same = (x, y) => (x && x.sha) === (y && y.sha) && (x && x.mode) === (y && y.mode);
    for (const { paths, before, after } of steps) for (const p of paths) {
        const b = before.get(p), c = now.get(p);
        if (same(c, b)) continue;
        if (!same(c, after.get(p))) { conflicts.add(p); continue; }   // edited later: do not overwrite
        if (b) now.set(p, b); else now.delete(p);
        changes.set(p, b ? { path: p, mode: b.mode, type: 'blob', sha: b.sha } : { path: p, mode: '100644', type: 'blob', sha: null });
    }
    return { entries: [...changes.values()], conflicts: [...conflicts] };
}
async function commitEntries({ token, repo, branch, head, entries, message }) {
    let treeSha = head.treeSha;
    for (let i = 0; i < entries.length; i += TREE_CHUNK_FILES) {
        const res = await request(token, 'POST', `/repos/${encPath(repo)}/git/trees`, { base_tree: treeSha, tree: entries.slice(i, i + TREE_CHUNK_FILES) });
        treeSha = res.data.sha;
    }
    return restoreToTree({ token, repo, branch, head, treeSha, message });
}

module.exports = {
    planRevert, commitEntries,
    MAX_PUSH_FILES,
    getUser, listRepos, getRepo, listBranches, getHead, getRemoteTree,
    parseZip, buildPlan, suggestStrip, pushPlan,
    listCommits, diffTrees, restoreToTree,
    gitBlobSha
};
