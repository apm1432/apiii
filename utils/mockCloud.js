// utils/mockCloud.js
// Server side of the Mock Test page's storage.
//  - papers, progress and leaderboard live in MongoDB (models/MockPaper.js, models/MockState.js)
//  - the old Google Sheet (if its URL is saved) is only read, to copy the old data once
//  - every student is mapped to ONE hidden account derived from the SITE account (the student never types a name / PIN)
const crypto = require('crypto');
const zlib = require('zlib');
const axios = require('axios');
const store = require('./mockPage');

const NAME_SUFFIX_RE = /~[0-9a-f]{8}$/;
const MAX_STATE_CHARS = 3 * 1024 * 1024;

// ------------------------------------------------------------------ identity
const maskName = (local) => { const s = String(local || ''); return (s.length <= 3 ? s.slice(0, 1) : s.slice(0, 3)) + '***'; };
const publicName = (n) => String(n == null ? '' : n).replace(NAME_SUFFIX_RE, '');   // 'rah***~3f9a2c1d' -> 'rah***' (old name+PIN users have no suffix and stay as typed)

// site user -> hidden Sheet account. userKey = what the Sheet stores; pin = private (only the server knows it)
async function identity(user) {
    const secret = await store.getSecret();
    const id = String(user._id || user.id);
    const h = (label) => crypto.createHmac('sha256', secret).update(label + ':' + id).digest('hex');
    const local = String(user.email || '').split('@')[0].toLowerCase().replace(/[^a-z0-9._-]/g, '') || 'user';
    const shown = maskName(local);                       // only the first 3 letters of the e-mail name ever leave the server
    const apiName = shown + '~' + h('key').slice(0, 8);   // the Sheet key: masked name + private hash (the e-mail name is NOT stored in the Sheet)
    return { uid: id, userKey: apiName, apiName, pin: h('pin').slice(0, 24), displayName: shown };
}

// ------------------------------------------------------------------ talking to Apps Script
let running = 0;
const waiting = [];
function limited(fn) {                               // at most 3 calls at the same time (Apps Script serialises writes anyway)
    return new Promise((resolve, reject) => {
        const go = () => {
            running++;
            Promise.resolve().then(fn).then(resolve, reject).finally(() => { running--; const n = waiting.shift(); if (n) n(); });
        };
        if (running < 3) go(); else waiting.push(go);
    });
}

async function scriptCall(method, { query, body } = {}) {
    const st = await store.getSettings();
    if (!st.cloudUrl) { const e = new Error('Google Sheet URL अजून सेट नाही (Admin → 🧪 Mock Page).'); e.code = 'NO_CLOUD'; throw e; }
    const url = st.cloudUrl + (query ? (st.cloudUrl.includes('?') ? '&' : '?') + query : '');
    return limited(async () => {
        const res = await axios({
            method, url,
            data: body === undefined ? undefined : JSON.stringify(body),
            headers: body === undefined ? {} : { 'Content-Type': 'text/plain;charset=utf-8' },
            timeout: 28000, maxRedirects: 5, responseType: 'text', transformResponse: (x) => x,
            validateStatus: () => true, maxBodyLength: Infinity, maxContentLength: Infinity
        });
        let json;
        try { json = JSON.parse(res.data); } catch (e) { throw new Error('Google Sheet कडून चुकीचे उत्तर आले (HTTP ' + res.status + '). Apps Script Deploy तपासा.'); }
        return { json, text: res.data };
    });
}

// ------------------------------------------------------------------ storage (MongoDB). The Sheet is only READ, to copy old data once.
const Paper = require('../models/MockPaper');
const State = require('../models/MockState');
const AppSetting = require('../models/AppSetting');
const IMPORT_KEY = 'mock.imported';

let pub = null;                  // cached papers + leaderboard answer, cleared after every write
let version = 0;                 // a write that happens while the answer is being built must not be cached over
const dirty = () => { pub = null; version++; };

const hasSheet = async () => !!(await store.getSettings()).cloudUrl;

// ---- Google Sheet = secondary backup. MongoDB is used first; the Sheet only when MongoDB fails.
const mongoose = require('mongoose');
function db(work) {
    if (mongoose.connection.readyState !== 1) return Promise.reject(new Error('MongoDB disconnected'));
    let t;
    return Promise.race([work(), new Promise((_, no) => { t = setTimeout(() => no(new Error('MongoDB timeout')), 6000); })]).finally(() => clearTimeout(t));
}
async function orSheet(main, backup) {
    try { return await db(main); }
    catch (e) { if (!(await hasSheet())) throw e; console.warn('mock: using Sheet backup -', e.message); return backup(); }
}
async function post(body) {
    const r = await scriptCall('POST', { body });
    if (!r.json || !r.json.ok) throw new Error((r.json && r.json.error) || 'Sheet अयशस्वी.');
    return r.json;
}
const sheetAuth = (ident) => post({ action: 'auth', displayName: ident.apiName, pin: ident.pin });
async function sheetSave(ident, userState, summary) {
    await sheetAuth(ident);                       // creates the Sheet account if it is new
    await post({ action: 'saveProgress', userKey: ident.userKey, pin: ident.pin, userState, summary });
}
// background copies: one at a time (light on the server), only the newest one per key is kept
const queue = new Map();
let copying = null;
function backup(key, job) {
    queue.set(key, job);
    if (!copying) copying = (async () => {
        while (queue.size) {
            const [k, j] = queue.entries().next().value; queue.delete(k);
            try { if (await hasSheet()) await j(); } catch (e) { console.warn('mock backup', k, e.message); }
        }
        copying = null;
    })();
}
async function sheetPaper(body) {
    const { adminPin } = await store.getSettings();
    if (!adminPin) throw new Error('Admin PIN सेट नाही.');
    return post(Object.assign({ adminPin }, body));
}
// saves made while MongoDB was down: written to it when it is back
const pending = new Map();
mongoose.connection.on('reconnected', flushPending);
mongoose.connection.on('connected', flushPending);
async function flushPending() {
    for (const [userKey, set] of pending) {
        try { await State.updateOne({ userKey }, { $set: set }, { upsert: true }); pending.delete(userKey); dirty(); }
        catch (e) { console.warn('mock pending:', e.message); }
    }
}

// saved state of one account from the old Sheet. {} = the Sheet has no such account. Throws if the Sheet cannot be read.
async function sheetState(userKey) {
    const r = await scriptCall('GET', { query: 'action=viewUser&userKey=' + encodeURIComponent(userKey) });
    if (r.json && r.json.ok) return r.json.userState || {};
    if (r.json && /सापडला नाही/.test(String(r.json.error))) return {};
    throw new Error((r.json && r.json.error) || 'Sheet मधून progress वाचता आला नाही.');
}

// state from MongoDB; the first time it is copied from the Sheet. Never returns an empty state just because the Sheet failed.
async function loadState(userKey, displayName) {
    const doc = await State.findOne({ userKey }).lean();
    if (doc && doc.state !== null) return { created: false, userState: JSON.parse(doc.state) };
    const old = (await hasSheet()) ? await sheetState(userKey) : {};
    await State.updateOne({ userKey }, { $setOnInsert: { displayName } }, { upsert: true });
    await State.updateOne({ userKey, state: null }, { $set: { state: JSON.stringify(old) } });
    return { created: !doc && !Object.keys(old).length, userState: old };
}

// copies papers + leaderboard from the Sheet. Existing MongoDB records are never overwritten.
let importing = null;
function importFromSheet() {
    if (!importing) {
        importing = (async () => {
            const r = await scriptCall('GET', { query: 'action=bootstrap' });
            if (!r.json || !r.json.ok || !Array.isArray(r.json.leaderboard)) throw new Error((r.json && r.json.error) || 'Apps Script जुन्या Version वर आहे - नवीन Version Deploy करा.');
            for (const p of r.json.customPapers || []) {
                await Paper.updateOne({ paperId: p.id }, { $setOnInsert: { json: JSON.stringify(p) } }, { upsert: true });
            }
            const byUser = new Map();
            for (const row of r.json.leaderboard) {
                if (!byUser.has(row.userKey)) byUser.set(row.userKey, []);
                byUser.get(row.userKey).push(row);
            }
            for (const [userKey, rows] of byUser) {
                await State.updateOne({ userKey }, { $setOnInsert: { displayName: rows[0].displayName, rows } }, { upsert: true });
            }
            await AppSetting.updateOne({ key: IMPORT_KEY }, { $set: { value: new Date().toISOString() } }, { upsert: true });
            dirty();
            // students' saved answers: copied in the background (whoever is missed is copied when they open the page)
            (async () => {
                for (const [userKey, rows] of byUser) {
                    try { await loadState(userKey, rows[0].displayName); }
                    catch (e) { console.warn('mock import', userKey, e.message); }
                }
                console.log('mock import: progress copy finished');
            })();
        })().finally(() => { importing = null; });
    }
    return importing;
}

async function ensureImported() {
    if (await AppSetting.findOne({ key: IMPORT_KEY }).lean()) return;
    if (await hasSheet()) await importFromSheet();
}

function pack(customPapers, leaderboard) {
    const body = { ok: true, customPapers, leaderboard: leaderboard.map((r) => Object.assign({}, r, { displayName: publicName(r.displayName) })), serverTime: new Date().toISOString() };
    const text = JSON.stringify(body);
    return { text, gz: zlib.gzipSync(Buffer.from(text, 'utf8'), { level: 5 }), etag: '"b' + crypto.createHash('sha1').update(text.replace(/"serverTime":"[^"]*"/, '')).digest('hex').slice(0, 16) + '"' };
}
let sheetCopy = null;            // the Sheet is read at most once a minute while MongoDB is down
async function getBootstrap() {
    return orSheet(mongoBootstrap, async () => {
        if (!sheetCopy || Date.now() - sheetCopy.at > 60000) {
            const r = await scriptCall('GET', { query: 'action=bootstrap' });
            if (!r.json || !r.json.ok) throw new Error('Sheet वाचता आली नाही.');
            sheetCopy = { at: Date.now(), answer: pack(r.json.customPapers || [], r.json.leaderboard || []) };
        }
        return sheetCopy.answer;
    });
}
async function mongoBootstrap() {
    if (pub) return pub;
    await ensureImported();
    const v = version;
    const [papers, users] = await Promise.all([
        Paper.find().sort({ createdAt: 1 }).lean(),
        State.find().select('rows').lean()
    ]);
    const answer = pack(papers.map((p) => JSON.parse(p.json)), users.flatMap((u) => u.rows || []));
    if (v === version) pub = answer;
    return answer;
}

function leaderboardRows(ident, summary) {
    const now = new Date().toISOString();
    return summary.filter((r) => r.right + r.wrong + r.tukka + r.skip + r.recall !== 0).map((r) => {
        const attempted = r.right + r.wrong + r.tukka;
        return {
            userKey: ident.userKey, displayName: ident.apiName, paperId: r.id, paperTitle: r.title || r.id,
            total: r.total, right: r.right, wrong: r.wrong, tukka: r.tukka, skip: r.skip, net: Number(r.net || 0),
            accuracy: attempted > 0 ? (((r.right + r.tukka) / attempted) * 100).toFixed(1) : '0.0', recall: r.recall, updatedAt: now,
            timerNet: r.timerNet
        };
    });
}

// ------------------------------------------------------------------ one student's saved state
function auth(ident) {
    return orSheet(() => loadState(ident.userKey, ident.apiName), async () => {
        if (pending.has(ident.userKey)) return { created: false, userState: JSON.parse(pending.get(ident.userKey).state) };
        const a = await sheetAuth(ident);
        return { created: !!a.created, userState: a.userState || {} };
    });
}

// warm-up while the student is still on the home screen
function warm(ident) {
    getBootstrap().catch((e) => console.warn('mock warm:', e.message));
    auth(ident).catch((e) => console.warn('mock warm:', e.message));
}

const saves = new Set();         // saves still running (waited for on redeploy)

function saveProgress(ident, userState, summary) {
    if (!userState || typeof userState !== 'object' || Array.isArray(userState)) return Promise.resolve({ ok: false, error: 'Invalid data.' });
    const text = JSON.stringify(userState);
    if (text.length > MAX_STATE_CHARS) return Promise.resolve({ ok: false, error: 'Progress data खूप मोठा आहे.' });
    const set = { state: text, displayName: ident.apiName };
    let clean;
    if (Array.isArray(summary)) set.rows = leaderboardRows(ident, clean = summary.slice(0, 500).map((r) => ({
        id: String(r && r.id || '').slice(0, 120), title: String(r && r.title || '').slice(0, 200),
        total: Number(r && r.total || 0), right: Number(r && r.right || 0), wrong: Number(r && r.wrong || 0), tukka: Number(r && r.tukka || 0),
        skip: Number(r && r.skip || 0), net: String(r && r.net != null ? r.net : '0.00').slice(0, 20), recall: Number(r && r.recall || 0),
        timerNet: (r && r.timerNet !== undefined && r.timerNet !== null) ? String(r.timerNet).slice(0, 20) : ''
    })));
    const job = orSheet(async () => {
        await loadState(ident.userKey, ident.apiName);       // old Sheet progress must be copied before anything replaces it
        await State.updateOne({ userKey: ident.userKey }, { $set: set });
        pending.delete(ident.userKey);
        dirty();
        backup(ident.userKey, () => sheetSave(ident, userState, clean));
        return { ok: true, savedAt: new Date().toISOString() };
    }, async () => {
        await sheetSave(ident, userState, clean);
        pending.set(ident.userKey, set);
        return { ok: true, savedAt: new Date().toISOString() };
    });
    saves.add(job);
    job.catch(() => { }).finally(() => saves.delete(job));
    return job;
}

// on redeploy: give running saves a few seconds to finish
async function flushAll(maxMs = 5000) {
    await Promise.race([Promise.allSettled([...saves]).then(() => copying), new Promise((r) => setTimeout(r, maxMs).unref())]);
}

// ------------------------------------------------------------------ admin: papers
function checkPaper(p) {
    if (!p || typeof p !== 'object') return 'Paper is missing.';
    if (typeof p.id !== 'string' || !p.id.trim() || p.id.length > 100 || /[\u0000-\u001f]/.test(p.id)) return 'Paper id is not valid.';
    if (!Array.isArray(p.questions) || !p.questions.length || p.questions.length > 3000) return 'Paper needs 1-3000 questions.';
    if (JSON.stringify(p).length > 6 * 1024 * 1024) return 'Paper is too large.';
    return null;
}
async function savePaper(paper) {
    const err = checkPaper(paper); if (err) return { ok: false, error: err };
    await db(async () => { await ensureImported(); await Paper.updateOne({ paperId: paper.id }, { $set: { json: JSON.stringify(paper) } }, { upsert: true }); });
    dirty();
    backup('paper:' + paper.id, () => sheetPaper({ action: 'savePaper', paper }));
    return { ok: true, savedAt: new Date().toISOString() };
}
async function deletePaper(paperId) {
    if (!paperId) return { ok: true };              // the page only "tests" the PIN with an empty id
    const id = String(paperId).slice(0, 100);
    await db(async () => { await ensureImported(); await Paper.deleteOne({ paperId: id }); });
    dirty();
    backup('paper:' + id, () => sheetPaper({ action: 'deletePaper', paperId: id }));
    return { ok: true, savedAt: new Date().toISOString() };
}

// admin (or students, if allowed): somebody's solved paper, read only
async function viewUser(userKey) {
    const key = String(userKey || '').slice(0, 60);
    const doc = await State.findOne({ userKey: key }).lean();
    if (!doc) return { ok: false, error: 'युझर सापडला नाही.' };
    const { userState } = await loadState(key, doc.displayName);
    return { ok: true, userKey: key, displayName: publicName(doc.displayName), userState };
}

// ------------------------------------------------------------------ bring the OLD name + PIN progress into the site account
const legacyTries = new Map();   // uid -> [timestamps]
const normUserKey = (name) => String(name || '').trim().toLowerCase().replace(/\s+/g, '_').slice(0, 50);

async function legacyImport(ident, name, pin) {
    const now = Date.now();
    const tries = (legacyTries.get(ident.uid) || []).filter((t) => now - t < 15 * 60 * 1000);
    if (tries.length >= 5) return { ok: false, error: 'खूप प्रयत्न झाले. 15 मिनिटांनी पुन्हा प्रयत्न करा.' };
    tries.push(now); legacyTries.set(ident.uid, tries);
    name = String(name || '').trim().slice(0, 60); pin = String(pin || '').trim().slice(0, 60);
    if (!name || pin.length < 4) return { ok: false, error: 'जुने नाव आणि किमान 4 अंकी PIN टाका.' };
    if (NAME_SUFFIX_RE.test(normUserKey(name))) return { ok: false, error: 'हे site account चे नाव आहे - जुने नाव टाका.' };
    // 1) read-only check: the old account must exist (so this can never create new accounts in the Sheet)
    const v = await scriptCall('GET', { query: 'action=viewUser&userKey=' + encodeURIComponent(normUserKey(name)) });
    if (!v.json || !v.json.ok) return { ok: false, error: 'या नावाचे जुने account सापडले नाही.' };
    // 2) the PIN is checked by the Sheet itself
    const a = await scriptCall('POST', { body: { action: 'auth', displayName: name, pin } });
    if (!a.json || !a.json.ok) return { ok: false, error: 'जुना PIN चुकीचा आहे.' };
    legacyTries.delete(ident.uid);
    return { ok: true, userState: a.json.userState || {} };
}

// ------------------------------------------------------------------ admin: database check (+ copy from the Sheet, safe to repeat)
async function testConnection() {
    const t0 = Date.now();
    if (await hasSheet()) await importFromSheet();
    dirty();
    return { papers: await Paper.countDocuments(), leaderboardRows: JSON.parse((await getBootstrap()).text).leaderboard.length, ms: Date.now() - t0 };
}
function resetCaches() { dirty(); }

module.exports = { identity, maskName, publicName, getBootstrap, auth, warm, saveProgress, savePaper, deletePaper, viewUser, legacyImport, testConnection, resetCaches, flushAll };
