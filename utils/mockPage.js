// utils/mockPage.js
// The "Mock Test" page: ONE html file that the admin uploads from the admin panel.
//  - transform(): makes the uploaded page safe to hand to students (Sheet URL + Admin PIN removed, shim injected)
//  - the transformed page, the settings (Sheet URL, Admin PIN, switches) and a private secret live in the AppSetting collection
//  - nothing from here is ever served as a normal static file: only GET /api/mock/page (login + Authorization header needed)
const crypto = require('crypto');
const zlib = require('zlib');
const fs = require('fs');
const path = require('path');
const { EARLY, LATE } = require('./mockShim');
const EXTRAS = require('./mockExtras');

const PLACEHOLDER_URL = 'https://mock-cloud.invalid/exec';   // .invalid never resolves; the shim sends such calls to our server
const MAX_HTML = 12 * 1024 * 1024;
const SCRIPT_URL_RE = /https:\/\/script\.google\.com\/[A-Za-z0-9_\/.-]*?\/s\/[A-Za-z0-9_-]{20,}\/exec/g;

// ------------------------------------------------------------------ transform
// returns the index of the closing quote of the JS string literal that starts at i, or -1
function scanString(src, i) {
    const q = src[i];
    for (let j = i + 1; j < src.length; j++) {
        const c = src[j];
        if (c === '\\') { j++; continue; }
        if (c === q) return j;
    }
    return -1;
}

// puts (or replaces) the two shim scripts in an already-transformed page
function injectShim(page) {
    let html = page.replace(/<script>\/\*mock-shim:(?:early|late|extras)\*\/[\s\S]*?<\/script>/g, '');
    html = html.replace(/<head[^>]*>/i, (tag) => tag + '<script>' + EARLY + '</script>');
    const idx = html.toLowerCase().lastIndexOf('</body>');
    return html.slice(0, idx) + '<script>' + LATE + '</script><script>' + EXTRAS + '</script>' + html.slice(idx);
}

function transform(raw) {
    if (typeof raw !== 'string' || raw.length < 500) throw new Error('This does not look like a full HTML page (too short).');
    if (raw.length > MAX_HTML) throw new Error('HTML file is too large (max 12 MB).');
    let html = raw.replace(/^\uFEFF/, '');
    const report = { urlFound: false, urlsReplaced: 0, pinFound: false, scriptCodeRemoved: false, defaultUrlSet: false, warnings: [] };
    let cloudUrl = null, adminPin = null;

    // a page that was uploaded before already contains our two scripts -> take them out, they are added again below
    html = html.replace(/<script>\/\*mock-shim:(?:early|late|extras)\*\/[\s\S]*?<\/script>/g, '');

    if (!/<head[^>]*>/i.test(html) || !/<\/body>/i.test(html)) throw new Error('The page needs a <head> and a </body> tag.');

    // 1) the Apps Script source code that the page shows ("copy code") contains the Admin PIN -> take the PIN, remove the code
    const m = /\b(?:const|let|var)\s+APPS_SCRIPT_CODE\s*=\s*/.exec(html);
    if (m) {
        const i = m.index + m[0].length;
        const q = html[i];
        if (q === '"' || q === "'" || q === '`') {
            const end = scanString(html, i);
            if (end > i) {
                const lit = html.slice(i, end + 1);
                const pm = /ADMIN_PIN\s*=\s*\\?['"]([^'"\\\s]{3,40})\\?['"]/.exec(lit);
                if (pm) { adminPin = pm[1]; report.pinFound = true; }
                html = html.slice(0, i) + '""' + html.slice(end + 1);
                report.scriptCodeRemoved = true;
            }
        }
    }
    // any other place where an ADMIN_PIN value is written in clear text
    html = html.replace(/(ADMIN_PIN\s*=\s*\\?['"])[^'"\\]+(\\?['"])/g, '$1***$2');

    // 2) the Google Sheet (Apps Script) URL -> kept on the server only
    const urls = html.match(SCRIPT_URL_RE) || [];
    if (urls.length) {
        cloudUrl = urls[0];
        report.urlFound = true;
        report.urlsReplaced = urls.length;
        html = html.replace(SCRIPT_URL_RE, PLACEHOLDER_URL);
    }
    // the page starts with cloud sync ON (it checks "is there a cloud url?")
    const before = html;
    html = html.replace(/((?:const|let|var)\s+DEFAULT_CLOUD_URL\s*=\s*)(['"])[^'"\n]*\2/, (all, a, qt) => a + qt + PLACEHOLDER_URL + qt);
    report.defaultUrlSet = html !== before || /DEFAULT_CLOUD_URL\s*=\s*['"]https:\/\/mock-cloud\.invalid/.test(html);
    if (!report.defaultUrlSet) report.warnings.push('DEFAULT_CLOUD_URL was not found in the page - cloud sync will stay off unless the page enables it itself.');
    if (!report.urlFound) report.warnings.push('No Google Apps Script URL was found in this file (fine if it is already saved in the panel).');

    // 3) the two scripts
    html = injectShim(html);

    // safety net: nothing secret may survive
    if (/script\.google\.com\/[A-Za-z0-9_\/.-]*\/s\/[A-Za-z0-9_-]{20,}/.test(html)) throw new Error('A Google Apps Script URL is still present in the page - upload refused.');

    const t = /<title[^>]*>([\s\S]*?)<\/title>/i.exec(html);
    const title = t ? t[1].replace(/&amp;/g, '&').replace(/\s+/g, ' ').trim().slice(0, 120) : '';
    const version = crypto.createHash('sha1').update(html).digest('hex').slice(0, 16);
    return { html, version, title, cloudUrl, adminPin, report };
}

// ------------------------------------------------------------------ storage (AppSetting key/value)
const KEY_PAGE = 'mock.page', KEY_SETTINGS = 'mock.settings', KEY_SECRET = 'mock.secret';
const model = () => require('../models/AppSetting');
async function dbGet(key) { const d = await model().findOne({ key }).lean(); return d ? d.value : null; }
async function dbSet(key, value) { await model().findOneAndUpdate({ key }, { $set: { value } }, { upsert: true }); }

let pageMem;            // undefined = not loaded yet, null = no page, object = { meta, html, buf, gz }
let settingsMem = null;
let secretPromise = null;

function pack(v) {
    const buf = Buffer.from(v.html, 'utf8');
    return { meta: { name: v.name, title: v.title, version: v.version, size: buf.length, updatedAt: v.updatedAt, updatedBy: v.updatedBy }, buf, gz: zlib.gzipSync(buf, { level: 6 }) };
}
// The page that ships inside the project (defaults/mock-test.html). It is used ONLY on a fresh database (no page was ever saved or removed):
// the Mock Test button works right after the first deploy. As soon as the admin uploads a page it is stored in the database and wins;
// "Page काढा" keeps the database record, so the bundled page does not come back by itself.
function loadBundledDefault() {
    try {
        const file = path.join(__dirname, '..', 'defaults', 'mock-test.html');
        if (!fs.existsSync(file)) return null;
        const t = transform(fs.readFileSync(file, 'utf8'));
        return pack({ name: 'mock-test.html (bundled default)', html: t.html, version: t.version, title: t.title, updatedAt: fs.statSync(file).mtime.toISOString(), updatedBy: 'bundled default' });
    } catch (e) { console.error('mock default page:', e.message); return null; }
}
async function getPage() {
    if (pageMem === undefined) {
        const doc = await model().findOne({ key: KEY_PAGE }).lean();
        if (!doc) pageMem = loadBundledDefault();                              // fresh install
        else if (doc.value && doc.value.html) {                                  // saved page: always carries the CURRENT shim
            const html = injectShim(doc.value.html);
            pageMem = pack(Object.assign({}, doc.value, { html, version: crypto.createHash('sha1').update(html).digest('hex').slice(0, 16) }));
        } else pageMem = null;                                                   // removed by the admin
    }
    return pageMem;
}
async function savePage({ name, html, version, title, updatedBy }) {
    const v = { name: String(name || 'mock-test.html').slice(0, 120), html, version, title, updatedAt: new Date().toISOString(), updatedBy: updatedBy || '' };
    await dbSet(KEY_PAGE, v);
    pageMem = pack(v);
    return pageMem.meta;
}
async function removePage() { await dbSet(KEY_PAGE, null); pageMem = null; }

const DEFAULTS = { enabled: true, requirePaid: false, peerView: false, cloudUrl: '', adminPin: '' };
async function getSettings() {
    if (!settingsMem) {
        const v = (await dbGet(KEY_SETTINGS)) || {};
        settingsMem = Object.assign({}, DEFAULTS, v);
    }
    // the environment variables are only a fallback (the admin panel / an uploaded page win)
    return Object.assign({}, settingsMem, {
        cloudUrl: settingsMem.cloudUrl || process.env.MOCK_CLOUD_URL || '',
        adminPin: settingsMem.adminPin || process.env.MOCK_ADMIN_PIN || ''
    });
}
async function saveSettings(patch) {
    const cur = Object.assign({}, DEFAULTS, (await dbGet(KEY_SETTINGS)) || {});
    const next = Object.assign(cur, patch);
    await dbSet(KEY_SETTINGS, next);
    settingsMem = next;
    return getSettings();
}
// private secret used to derive every student's hidden Sheet password. MOCK_SECRET (env) keeps it stable even if the database is replaced.
function getSecret() {
    if (!secretPromise) {
        secretPromise = (async () => {
            if (process.env.MOCK_SECRET && process.env.MOCK_SECRET.length >= 16) return process.env.MOCK_SECRET;
            let s = await dbGet(KEY_SECRET);
            if (!s) { s = crypto.randomBytes(32).toString('hex'); await dbSet(KEY_SECRET, s); }
            return s;
        })().catch((e) => { secretPromise = null; throw e; });
    }
    return secretPromise;
}

module.exports = { transform, injectShim, getPage, savePage, removePage, getSettings, saveSettings, getSecret, PLACEHOLDER_URL };
