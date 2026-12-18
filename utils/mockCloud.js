// utils/mockCloud.js
// Server side of the Mock Test page's "Google Sheet" storage.
//  - the real Apps Script URL and Admin PIN stay HERE (never sent to a browser)
//  - every student is mapped to ONE hidden Sheet account derived from the SITE account (the student never types a name / PIN)
//  - fast: papers + leaderboard are cached in memory, a student's saved state is cached, saves are queued per student
//    (the newest state wins) and never more than a few calls run against Apps Script at once
const crypto = require('crypto');
const zlib = require('zlib');
const axios = require('axios');
const store = require('./mockPage');

const NAME_SUFFIX_RE = /~[0-9a-f]{8}$/;
const BOOT_TTL = 45 * 1000;                 // papers + leaderboard are re-read from the Sheet at most this often
const BOOT_STALE_OK = 10 * 60 * 1000;       // an older copy is still shown at once while a fresh one loads in the background
const STATE_TTL = 10 * 60 * 1000;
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

// ------------------------------------------------------------------ papers + leaderboard (shared by everybody)
const boot = { raw: null, at: 0, promise: null, pub: null };

function refreshBoot() {
    if (!boot.promise) {
        boot.promise = scriptCall('GET', { query: 'action=bootstrap' }).then((r) => {
            if (!r.json || !r.json.ok || !Array.isArray(r.json.leaderboard)) throw new Error((r.json && r.json.error) || 'Apps Script जुन्या Version वर आहे - नवीन Version Deploy करा.');
            boot.raw = r.json; boot.at = Date.now(); boot.pub = null;
        }).finally(() => { boot.promise = null; });
    }
    return boot.promise;
}

function publicBoot() {
    if (!boot.pub) {
        const raw = boot.raw;
        const body = {
            ok: true,
            customPapers: raw.customPapers || [],
            leaderboard: (raw.leaderboard || []).map((r) => Object.assign({}, r, { displayName: publicName(r.displayName) })),
            serverTime: new Date().toISOString()
        };
        const text = JSON.stringify(body);
        boot.pub = { text, gz: zlib.gzipSync(Buffer.from(text, 'utf8'), { level: 5 }), etag: '"b' + crypto.createHash('sha1').update(text.replace(/"serverTime":"[^"]*"/, '')).digest('hex').slice(0, 16) + '"' };
    }
    return boot.pub;
}

async function getBootstrap() {
    const age = Date.now() - boot.at;
    if (boot.raw && age < BOOT_TTL) return publicBoot();
    if (boot.raw && age < BOOT_STALE_OK) { refreshBoot().catch((e) => console.warn('mock bootstrap refresh:', e.message)); return publicBoot(); }
    await refreshBoot();
    return publicBoot();
}

// after a save the cached leaderboard is patched the same way the Apps Script does it (no extra Sheet read needed)
function patchLeaderboard(ident, summary) {
    if (!boot.raw) return;
    const now = new Date().toISOString();
    const rows = (boot.raw.leaderboard || []).filter((r) => r.userKey !== ident.userKey);
    (summary || []).forEach((r) => {
        const right = Number(r.right || 0), wrong = Number(r.wrong || 0), tukka = Number(r.tukka || 0), skip = Number(r.skip || 0), recall = Number(r.recall || 0);
        const attempted = right + wrong + tukka;
        if (attempted === 0 && skip === 0 && recall === 0) return;
        rows.push({
            userKey: ident.userKey, displayName: ident.apiName, paperId: String(r.id || ''), paperTitle: String(r.title || r.id || ''),
            total: Number(r.total || 0), right, wrong, tukka, skip, net: Number(r.net || 0),
            accuracy: attempted > 0 ? (((right + tukka) / attempted) * 100).toFixed(1) : '0.0', recall, updatedAt: now,
            timerNet: (r.timerNet !== undefined && r.timerNet !== null && r.timerNet !== '') ? String(r.timerNet) : ''
        });
    });
    boot.raw.leaderboard = rows; boot.pub = null;
}

// ------------------------------------------------------------------ one student's saved state
const states = new Map();        // userKey -> { state, at }
const lastHash = new Map();      // userKey -> hash of the last state that reached the Sheet
const authFlights = new Map();

function remember(key, state) {
    states.delete(key); states.set(key, { state, at: Date.now() });
    if (states.size > 2000) states.delete(states.keys().next().value);
}

async function auth(ident) {
    const c = states.get(ident.userKey);
    if (c && Date.now() - c.at < STATE_TTL) return { created: false, userState: c.state };
    if (authFlights.has(ident.userKey)) return authFlights.get(ident.userKey);
    const p = (async () => {
        const r = await scriptCall('POST', { body: { action: 'auth', displayName: ident.apiName, pin: ident.pin } });
        if (!r.json || !r.json.ok) throw new Error((r.json && r.json.error) || 'Login अयशस्वी.');
        const st = r.json.userState || {};
        remember(ident.userKey, st);
        return { created: !!r.json.created, userState: st };
    })().finally(() => authFlights.delete(ident.userKey));
    authFlights.set(ident.userKey, p);
    return p;
}

// warm-up while the student is still on the home screen: the Mock Test then opens without waiting for the Sheet
function warm(ident) {
    getBootstrap().catch(() => { });
    auth(ident).catch(() => { });
}

// ---- saving: per student only the NEWEST state is written; waiters are answered when it reached the Sheet
const saves = new Map();   // userKey -> { running, pending: { ident, state, summary, waiters } }

async function writeWithRetry(ident, state, summary) {
    let last;
    for (let i = 0; i < 3; i++) {
        try {
            const r = await scriptCall('POST', { body: { action: 'saveProgress', userKey: ident.userKey, pin: ident.pin, userState: state, summary } });
            if (r.json && r.json.ok) return { ok: true, savedAt: r.json.savedAt };
            last = (r.json && r.json.error) || 'Save अयशस्वी.';
            if (/PIN|अनधिकृत/.test(last)) break;       // retrying will not help
        } catch (e) { last = e.message; }
        await new Promise((res) => setTimeout(res, 800 * (i + 1)));
    }
    return { ok: false, error: last || 'Save अयशस्वी.' };
}

async function pump(key) {
    const s = saves.get(key);
    s.running = true;
    while (s.pending) {
        const job = s.pending; s.pending = null;
        const text = JSON.stringify(job.state);
        const hash = crypto.createHash('sha1').update(text).digest('hex');
        let result;
        if (lastHash.get(key) === hash) result = { ok: true, savedAt: new Date().toISOString(), unchanged: true };
        else {
            result = await writeWithRetry(job.ident, job.state, job.summary);
            if (result.ok) lastHash.set(key, hash);
        }
        job.waiters.forEach((w) => w(result));
    }
    s.running = false;
    saves.delete(key);
}

function saveProgress(ident, userState, summary) {
    if (!userState || typeof userState !== 'object' || Array.isArray(userState)) return Promise.resolve({ ok: false, error: 'Invalid data.' });
    if (JSON.stringify(userState).length > MAX_STATE_CHARS) return Promise.resolve({ ok: false, error: 'Progress data खूप मोठा आहे.' });
    const clean = Array.isArray(summary) ? summary.slice(0, 500).map((r) => ({
        id: String(r && r.id || '').slice(0, 120), title: String(r && r.title || '').slice(0, 200),
        total: Number(r && r.total || 0), right: Number(r && r.right || 0), wrong: Number(r && r.wrong || 0), tukka: Number(r && r.tukka || 0),
        skip: Number(r && r.skip || 0), net: String(r && r.net != null ? r.net : '0.00').slice(0, 20), recall: Number(r && r.recall || 0),
        timerNet: (r && r.timerNet !== undefined && r.timerNet !== null) ? String(r.timerNet).slice(0, 20) : ''
    })) : null;
    remember(ident.userKey, userState);            // write-through: the next page load already sees it
    if (clean) patchLeaderboard(ident, clean);
    return new Promise((resolve) => {
        let s = saves.get(ident.userKey);
        if (!s) { s = { running: false, pending: null }; saves.set(ident.userKey, s); }
        const waiters = s.pending ? s.pending.waiters : [];
        waiters.push(resolve);
        s.pending = { ident, state: userState, summary: clean, waiters };
        if (!s.running) pump(ident.userKey).catch((e) => { console.error('mock save pump:', e); });
    });
}

// on redeploy: give queued saves a few seconds to finish
async function flushAll(maxMs = 5000) {
    const t0 = Date.now();
    while (saves.size && Date.now() - t0 < maxMs) await new Promise((r) => setTimeout(r, 100));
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
    const st = await store.getSettings();
    if (!st.adminPin) return { ok: false, error: 'Admin PIN सेट नाही (Admin → 🧪 Mock Page मध्ये टाका).' };
    const r = await scriptCall('POST', { body: { action: 'savePaper', adminPin: st.adminPin, paper } });
    if (!r.json || !r.json.ok) return { ok: false, error: (r.json && r.json.error) || 'Save अयशस्वी.' };
    if (boot.raw) {                                 // show it at once, without another Sheet read
        const list = (boot.raw.customPapers || []).filter((x) => x.id !== paper.id); list.push(paper);
        boot.raw.customPapers = list; boot.pub = null;
    }
    return { ok: true, savedAt: r.json.savedAt };
}
async function deletePaper(paperId) {
    if (!paperId) return { ok: true };              // the page only "tests" the PIN with an empty id
    const st = await store.getSettings();
    if (!st.adminPin) return { ok: false, error: 'Admin PIN सेट नाही (Admin → 🧪 Mock Page मध्ये टाका).' };
    const r = await scriptCall('POST', { body: { action: 'deletePaper', adminPin: st.adminPin, paperId: String(paperId).slice(0, 100) } });
    if (!r.json || !r.json.ok) return { ok: false, error: (r.json && r.json.error) || 'Delete अयशस्वी.' };
    if (boot.raw) { boot.raw.customPapers = (boot.raw.customPapers || []).filter((x) => x.id !== paperId); boot.pub = null; }
    return { ok: true, savedAt: r.json.savedAt };
}

// admin (or students, if allowed): somebody's solved paper, read only
async function viewUser(userKey) {
    const r = await scriptCall('GET', { query: 'action=viewUser&userKey=' + encodeURIComponent(String(userKey || '').slice(0, 60)) });
    if (r.json && r.json.ok) r.json.displayName = publicName(r.json.displayName);
    return r.json;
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

// ------------------------------------------------------------------ admin: connection test + reset
async function testConnection() {
    const t0 = Date.now();
    boot.at = 0; boot.pub = null;
    await refreshBoot();
    return { papers: (boot.raw.customPapers || []).length, leaderboardRows: (boot.raw.leaderboard || []).length, ms: Date.now() - t0 };
}
function resetCaches() { boot.raw = null; boot.at = 0; boot.pub = null; states.clear(); lastHash.clear(); }

module.exports = { identity, maskName, publicName, getBootstrap, auth, warm, saveProgress, savePaper, deletePaper, viewUser, legacyImport, testConnection, resetCaches, flushAll, patchLeaderboard };
