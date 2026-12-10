// run: node tests/githubpush.test.js   (no database, no network: a mock GitHub API runs inside this process)
const assert = require('assert');
const http = require('http');
const crypto = require('crypto');
const AdmZip = require('adm-zip');

const TOKEN = 'ghp_' + 'a'.repeat(36);

// ------------------------------------------------------------------ mock GitHub
const gitSha = buf => crypto.createHash('sha1').update(`blob ${buf.length}\0`).update(buf).digest('hex');
const stats = { blobs: 0, trees: 0, commits: 0, patches: 0 };
const repo = { branch: 'main', blobs: new Map(), trees: new Map(), commits: new Map(), head: null };

function putBlob(buf) { const s = gitSha(buf); repo.blobs.set(s, buf); return s; }
function putTree(map) { const s = crypto.createHash('sha1').update(JSON.stringify([...map.entries()].sort())).digest('hex'); repo.trees.set(s, new Map(map)); return s; }
function putCommit(tree, parents, message) { const s = crypto.createHash('sha1').update(tree + parents + message + Math.random()).digest('hex'); repo.commits.set(s, { tree, parents, message }); return s; }
function currentFiles() { return repo.trees.get(repo.commits.get(repo.head).tree); }

function seed(files) {                                   // files: { path: [Buffer, mode] }
    const m = new Map();
    for (const [p, [buf, mode]] of Object.entries(files)) m.set(p, { sha: putBlob(buf), mode });
    repo.head = putCommit(putTree(m), [], 'init');
}

const server = http.createServer((req, res) => {
    let body = '';
    req.on('data', c => body += c);
    req.on('end', () => {
        const send = (status, obj, headers = {}) => { res.writeHead(status, { 'content-type': 'application/json', ...headers }); res.end(JSON.stringify(obj)); };
        const url = new URL(req.url, 'http://x');
        if (url.pathname.startsWith('/zip/')) { res.writeHead(200); return res.end(server.zipBuf); }
        if (req.headers.authorization !== `Bearer ${TOKEN}`) return send(401, { message: 'Bad credentials' });
        const data = body ? JSON.parse(body) : null;
        const p = url.pathname;
        let m;
        if (p === '/user') return send(200, { login: 'tester' }, { 'x-oauth-scopes': 'repo' });
        if (p === '/user/repos') return send(200, [
            { full_name: 'me/site', private: true, default_branch: 'main', permissions: { push: true } },
            { full_name: 'me/readonly', private: false, default_branch: 'main', permissions: { push: false } },
            { full_name: 'me/old', private: false, default_branch: 'main', archived: true, permissions: { push: true } }
        ]);
        if (p === '/repos/me/site') return send(200, { full_name: 'me/site', default_branch: 'main', permissions: { push: true } });
        if (p === '/repos/me/site/git/ref/heads/main') return send(200, { object: { sha: repo.head } });
        if ((m = p.match(/^\/repos\/me\/site\/git\/commits\/(\w+)$/)) && req.method === 'GET') return send(200, { sha: m[1], tree: { sha: repo.commits.get(m[1]).tree } });
        if ((m = p.match(/^\/repos\/me\/site\/git\/trees\/(\w+)$/)) && req.method === 'GET') {
            const files = repo.trees.get(m[1]);
            const out = [];
            const dirs = new Set();
            for (const [path, v] of files) {
                out.push({ path, mode: v.mode, type: 'blob', sha: v.sha });
                const parts = path.split('/');
                for (let i = 1; i < parts.length; i++) dirs.add(parts.slice(0, i).join('/'));
            }
            for (const d of dirs) out.push({ path: d, mode: '040000', type: 'tree', sha: 'x' });
            return send(200, { sha: m[1], tree: out, truncated: false });
        }
        if (p === '/repos/me/site/git/blobs') {
            stats.blobs++;
            assert.strictEqual(data.encoding, 'base64');
            return send(201, { sha: putBlob(Buffer.from(data.content, 'base64')) });
        }
        if (p === '/repos/me/site/git/trees' && req.method === 'POST') {
            stats.trees++;
            const next = new Map(repo.trees.get(data.base_tree));
            for (const e of data.tree) {
                if (e.sha === null) { next.delete(e.path); continue; }
                const sha = e.content !== undefined ? putBlob(Buffer.from(e.content, 'utf8')) : e.sha;
                assert.ok(repo.blobs.has(sha), 'tree references unknown blob ' + e.path);
                next.set(e.path, { sha, mode: e.mode });
            }
            return send(201, { sha: putTree(next) });
        }
        if (p === '/repos/me/site/git/commits' && req.method === 'POST') {
            stats.commits++;
            assert.ok(repo.trees.has(data.tree));
            return send(201, { sha: putCommit(data.tree, data.parents, data.message) });
        }
        if (p === '/repos/me/site/git/refs/heads/main' && req.method === 'PATCH') {
            stats.patches++;
            assert.strictEqual(data.force, false, 'must never force push');
            if (repo.commits.get(data.sha).parents[0] !== repo.head) return send(422, { message: 'Update is not a fast forward' });
            repo.head = data.sha;
            return send(200, {});
        }
        return send(404, { message: 'Not Found ' + p });
    });
});

const zipOf = (files, wrapper) => {
    const z = new AdmZip();
    for (const [p, v] of Object.entries(files)) {
        const buf = Buffer.isBuffer(v) ? v : Buffer.from(v);
        z.addFile((wrapper ? wrapper + '/' : '') + p, buf);
    }
    return z;
};

(async () => {
    await new Promise(r => server.listen(0, r));
    process.env.GITHUB_API_URL = `http://127.0.0.1:${server.address().port}`;
    const gh = require('../utils/githubPush');
    const { createGithubPushFlow } = require('../utils/githubPushBot');

    // ================================================================ 1) engine: diff + one commit
    const png = Buffer.from([0x89, 0x50, 0x4e, 0x47, 0, 1, 2, 3, 255, 254]);
    seed({
        'README.md': [Buffer.from('hello\n'), '100644'],
        'start.sh': [Buffer.from('#!/bin/bash\necho old\n'), '100755'],
        'src/a.js': [Buffer.from('old a\n'), '100644'],
        'old.txt': [Buffer.from('only in repo\n'), '100644'],
        'img/keep.png': [png, '100644']
    });
    const z1 = zipOf({
        'README.md': 'hello\n',                              // identical
        'start.sh': '#!/bin/bash\necho NEW\n',               // changed (zip has no exec bit)
        'src/a.js': 'new a\r\nwindows line endings\r\n',     // changed
        'src/b.js': 'brand new\n',                           // new text
        'img/logo.png': png,                                 // new binary
        'empty.txt': Buffer.alloc(0),                        // new empty
        'ünï/çode.txt': 'unicode path\n'                      // new, unicode
    }, 'site-main');
    z1.addFile('__MACOSX/site-main/._x', Buffer.from('junk'));
    z1.addFile('site-main/.DS_Store', Buffer.from('junk'));
    z1.addFile('site-main/.git/config', Buffer.from('[core]'));

    const parsed = await gh.parseZip(z1.toBuffer());
    assert.strictEqual(parsed.wrapper, 'site-main', 'wrapper detected');
    assert.strictEqual(parsed.files.length, 7);
    assert.strictEqual(parsed.ignored.junk, 2);
    assert.strictEqual(parsed.ignored.git, 1);

    const head = await gh.getHead(TOKEN, 'me/site', 'main');
    const remote = await gh.getRemoteTree(TOKEN, 'me/site', head.treeSha);

    let plan = gh.buildPlan(parsed, remote, { stripWrapper: true, deleteMissing: false });
    assert.deepStrictEqual([plan.added.length, plan.changed.length, plan.unchanged, plan.deleted.length, plan.remoteOnly], [4, 2, 1, 0, 2]);
    assert.strictEqual(plan.changed.find(c => c.path === 'start.sh').mode, '100755', 'existing exec bit must be kept');

    const planKeep = gh.buildPlan(parsed, remote, { stripWrapper: false, deleteMissing: false });
    assert.strictEqual(planKeep.added.length, 7, 'wrapper kept -> everything is new under site-main/');

    plan = gh.buildPlan(parsed, remote, { stripWrapper: true, deleteMissing: true });
    assert.deepStrictEqual(plan.deleted.sort(), ['img/keep.png', 'old.txt']);

    const r = await gh.pushPlan({ token: TOKEN, repo: 'me/site', branch: 'main', head: { ...head }, plan, message: 'test commit' });
    assert.strictEqual(r.files, 8);
    assert.strictEqual(stats.commits, 1, 'exactly one commit');
    assert.strictEqual(stats.patches, 1);
    assert.strictEqual(stats.blobs, 2, 'only binary + empty file need a blob request');
    const after = currentFiles();
    assert.deepStrictEqual([...after.keys()].sort(), ['README.md', 'empty.txt', 'img/logo.png', 'src/a.js', 'src/b.js', 'start.sh', 'ünï/çode.txt']);
    assert.ok(repo.blobs.get(after.get('src/a.js').sha).equals(Buffer.from('new a\r\nwindows line endings\r\n')), 'CRLF must survive byte for byte');
    assert.ok(repo.blobs.get(after.get('img/logo.png').sha).equals(png));
    assert.strictEqual(after.get('start.sh').mode, '100755');
    assert.strictEqual(repo.commits.get(repo.head).message, 'test commit');
    console.log('ok  engine: diff, wrapper strip, exec bit, binary, CRLF, delete, one commit');

    // ================================================================ 2) 5000 files in ONE commit
    const big = {};
    for (let i = 0; i < 4950; i++) big[`pkg${i % 50}/file${i}.js`] = `// file ${i}\n` + 'x'.repeat(i % 300) + '\n';
    for (let i = 0; i < 50; i++) big[`assets/img${i}.png`] = Buffer.from([0x89, 0x50, i, 0, 255, i]);
    const zBig = zipOf(big, 'huge-main');
    const parsedBig = await gh.parseZip(zBig.toBuffer());
    const head2 = await gh.getHead(TOKEN, 'me/site', 'main');
    const remote2 = await gh.getRemoteTree(TOKEN, 'me/site', head2.treeSha);
    const planBig = gh.buildPlan(parsedBig, remote2, { stripWrapper: true, deleteMissing: false });
    assert.strictEqual(planBig.added.length, 5000);
    assert.strictEqual(planBig.tooMany, false);
    Object.assign(stats, { blobs: 0, trees: 0, commits: 0, patches: 0 });
    const t0 = Date.now();
    const rb = await gh.pushPlan({ token: TOKEN, repo: 'me/site', branch: 'main', head: head2, plan: planBig, message: 'big' });
    assert.strictEqual(rb.files, 5000);
    assert.strictEqual(stats.commits, 1);
    assert.strictEqual(stats.blobs, 50);
    assert.ok(currentFiles().size >= 5000 + 7);
    console.log(`ok  5000 files -> 1 commit (${stats.trees} tree requests, ${stats.blobs} blob requests, ${Date.now() - t0} ms)`);

    // 5001 must be refused
    const huge = {};
    for (let i = 0; i < 5001; i++) huge[`n/${i}.txt`] = String(i);
    const parsedHuge = await gh.parseZip(zipOf(huge, 'h-main').toBuffer());
    const head3 = await gh.getHead(TOKEN, 'me/site', 'main');
    const planHuge = gh.buildPlan(parsedHuge, await gh.getRemoteTree(TOKEN, 'me/site', head3.treeSha), { stripWrapper: true });
    assert.strictEqual(planHuge.tooMany, true);
    await assert.rejects(() => gh.pushPlan({ token: TOKEN, repo: 'me/site', branch: 'main', head: head3, plan: planHuge, message: 'x' }), /Too many files/);
    console.log('ok  5001 files refused');

    // ================================================================ 3) safety
    await assert.rejects(() => gh.parseZip(Buffer.from('not a zip')), /not a valid ZIP/);
    await assert.rejects(() => gh.getUser('ghp_wrong'), /invalid or expired/);
    const headX = await gh.getHead(TOKEN, 'me/site', 'main');
    const stale = { ...headX, commitSha: [...repo.commits.keys()][0] };       // old parent -> not a fast-forward
    const tinyPlan = gh.buildPlan(await gh.parseZip(zipOf({ 'zz.txt': 'z' }, 'w').toBuffer()), await gh.getRemoteTree(TOKEN, 'me/site', headX.treeSha), { stripWrapper: true });
    await assert.rejects(() => gh.pushPlan({ token: TOKEN, repo: 'me/site', branch: 'main', head: stale, plan: tinyPlan, message: 'x' }), /branch changed/);
    const mixed = gh.buildPlan(await gh.parseZip(zipOf({ 'src': 'a file where a folder is' }).toBuffer()), await gh.getRemoteTree(TOKEN, 'me/site', headX.treeSha), { stripWrapper: false });
    assert.strictEqual(mixed.conflicts.length, 1);
    console.log('ok  invalid zip / bad token / non fast-forward / file-vs-folder conflict');

    // ================================================================ 4) Telegram flow with a fake bot
    const log = [];
    let mid = 100;
    const bot = {
        sendMessage: async (chat, text, opts) => { log.push({ kind: 'send', text, kb: opts && opts.reply_markup && opts.reply_markup.inline_keyboard }); return { message_id: ++mid }; },
        editMessageText: async (text, opts) => { log.push({ kind: 'edit', text, kb: opts.reply_markup && opts.reply_markup.inline_keyboard }); return {}; },
        deleteMessage: async (chat, id) => { log.push({ kind: 'delete', id }); return true; },
        sendDocument: async (chat, buf, o, f) => { log.push({ kind: 'doc', text: buf.toString(), name: f.filename }); return {}; },
        getFileLink: async () => `${process.env.GITHUB_API_URL}/zip/f.zip`
    };
    let saved = null;
    const flow = createGithubPushFlow({
        getBot: () => bot,
        store: { load: async () => saved, save: async (token, login) => { saved = { token, login }; }, clear: async () => { saved = null; } }
    });
    const last = () => log[log.length - 1];
    const press = async data => flow.handleCallback({ message: { chat: { id: 1 }, message_id: 7 }, data });
    const kbHas = (kb, data) => (kb || []).some(row => row.some(b => b.callback_data === data));

    await press('gh_home');
    assert.ok(kbHas(last().kb, 'gh_addtoken'), 'no token -> Add Token button');
    await press('gh_addtoken');
    assert.strictEqual(await flow.handleMessage({ chat: { id: 1 }, message_id: 55, text: 'not a token!' }), true);
    assert.ok(/does not look like/.test(last().text));
    log.length = 0;
    assert.strictEqual(await flow.handleMessage({ chat: { id: 1 }, message_id: 56, text: TOKEN }), true);
    assert.ok(log.some(l => l.kind === 'delete' && l.id === 56), 'the message holding the token is deleted');
    assert.ok(/Token saved for <b>@tester/.test(last().text));
    assert.strictEqual(saved.token, TOKEN);

    await press('gh_repos_0');
    assert.ok(kbHas(last().kb, 'gh_repo_0'));
    assert.ok(!/readonly|me\/old/.test(JSON.stringify(last().kb)), 'archived / read-only repos are not offered');
    await press('gh_repo_0');
    assert.ok(/send the <b>ZIP file/.test(last().text));

    // a wrong token on a later API call -> asks for a new token
    const zPush = zipOf({ 'README.md': 'hello\n', 'src/b.js': 'brand new\n', 'src/c.js': 'c\n', 'zip-new.txt': 'n\n', 'start.sh': 'changed\n' }, 'repo-main');
    server.zipBuf = zPush.toBuffer();
    await flow.handleMessage({ chat: { id: 1 }, message_id: 60, document: { file_id: 'F1', file_name: 'repo-main.zip', file_size: server.zipBuf.length } });
    let pv = last().text;
    assert.ok(/Wrapper folder <code>repo-main\/<\/code> → <b>removed/.test(pv), pv);
    assert.ok(/New files \(added\): <b>2<\/b>/.test(pv) && /Existing files replaced: <b>1<\/b>/.test(pv) && /Identical \(not touched\): <b>2<\/b>/.test(pv), pv);
    assert.ok(kbHas(last().kb, 'gh_confirm') && kbHas(last().kb, 'gh_wrap') && kbHas(last().kb, 'gh_del'));

    await press('gh_del');
    assert.ok(/Deleted \(in repo, missing in ZIP\)/.test(last().text), 'delete toggle changes the numbers');
    await press('gh_del');
    await press('gh_wrap');
    assert.ok(/kept<\/b>/.test(last().text), 'wrapper toggle');
    await press('gh_wrap');
    await press('gh_list');
    assert.strictEqual(last().kind, 'doc');
    assert.ok(/== NEW \(2\) ==/.test(last().text) && /== REPLACED \(1\) ==/.test(last().text));

    await press('gh_msg');
    await flow.handleMessage({ chat: { id: 1 }, message_id: 61, text: 'my custom message' });
    assert.ok(/my custom message/.test(last().text));

    // somebody else pushes between preview and confirm -> preview is refreshed, nothing is pushed
    const before = stats.commits;
    const m2 = new Map(currentFiles()); m2.set('intruder.txt', { sha: putBlob(Buffer.from('i')), mode: '100644' });
    repo.head = putCommit(putTree(m2), [repo.head], 'someone else');
    await press('gh_confirm');
    assert.ok(/preview refreshed/.test(last().text));
    assert.strictEqual(stats.commits, before, 'no commit on a stale preview');

    await press('gh_confirm');
    assert.ok(/Pushed!/.test(last().text), last().text);
    assert.ok(/3 file\(s\) in <b>1 commit/.test(last().text), last().text);
    assert.strictEqual(repo.commits.get(repo.head).message, 'my custom message');
    assert.ok(currentFiles().has('src/c.js') && currentFiles().has('intruder.txt'), 'untouched files stay');
    console.log('ok  telegram flow: token -> repo -> zip -> preview -> toggles -> stale refresh -> confirm -> pushed');

    server.close();
    console.log('\nALL GITHUB PUSH TESTS PASSED');
})().catch(e => { console.error('FAILED:', e); process.exit(1); });
