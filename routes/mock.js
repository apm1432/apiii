// Mock Test page.
//   studentRouter  -> /api/mock        (logged-in students)
//   adminRouter    -> /api/admin/mock  (logged-in ADMIN only: upload the page, Sheet URL, switches)
//
// The page itself is never a public file. It is sent only to GET /api/mock/page, which needs the login token in the
// Authorization HEADER (a plain browser address-bar visit cannot send it), and the site shows it inside the app.
const express = require('express');
const rateLimit = require('express-rate-limit');
const User = require('../models/User');
const { authMiddleware } = require('../middleware/auth');
const store = require('../utils/mockPage');
const cloud = require('../utils/mockCloud');

const studentRouter = express.Router();
const adminRouter = express.Router();

const perUser = (limit, windowMs, message) => rateLimit({
    windowMs, limit, message: { success: false, ok: false, error: message, message },
    keyGenerator: (req) => 'u:' + String((req.user && req.user.id) || 'anon'),
    validate: { keyGeneratorIpFallback: false, ip: false }
});
const pageLimiter = perUser(40, 60 * 1000, 'Too many requests. Please slow down.');
const meLimiter = perUser(60, 60 * 1000, 'Too many requests. Please slow down.');
const cloudLimiter = perUser(300, 60 * 1000, 'Too many requests. Please slow down.');
const adminLimiter = perUser(60, 60 * 1000, 'Too many requests. Please slow down.');

const paidNow = (u) => !!(u.isAdmin || (u.isSubscribed && u.subscriptionExpiry && new Date() <= new Date(u.subscriptionExpiry)));
const fail = (res, status, message, extra) => res.status(status).json(Object.assign({ success: false, ok: false, error: message, message }, extra || {}));

// last known account, used when MongoDB is temporarily down
const userCache = new Map();
async function findUser(id) {
    try {
        if (require('mongoose').connection.readyState === 0 && userCache.has(id)) return userCache.get(id);
        const u = await User.findById(id).select('email isAdmin isSubscribed subscriptionExpiry').lean();
        if (u) { userCache.set(id, u); if (userCache.size > 5000) userCache.delete(userCache.keys().next().value); } else userCache.delete(id);
        return u;
    } catch (e) { if (userCache.has(id)) return userCache.get(id); throw e; }
}

// loads the account and applies the admin's switches ("enabled", "only paid users")
async function student(req, res, next) {
    try {
        const u = await findUser(req.user.id);
        if (!u) return fail(res, 401, 'User not found');
        const st = await store.getSettings();
        req.dbUser = u; req.mockSettings = st;
        if (!u.isAdmin && !st.enabled) return fail(res, 403, 'Mock Test सध्या बंद आहे.', { code: 'MOCK_OFF' });
        if (!u.isAdmin && st.requirePaid && !paidNow(u)) return fail(res, 403, 'Mock Test साठी active subscription आवश्यक आहे.', { code: 'SUBSCRIPTION_REQUIRED' });
        next();
    } catch (e) { console.error('mock student:', e); fail(res, 500, 'Server Error'); }
}

// only an explicit  Authorization: Bearer ...  header is accepted (no ?token= in the URL)
function headerTokenOnly(req, res, next) {
    const h = req.header('Authorization');
    if (!h || !h.startsWith('Bearer ')) return fail(res, 401, 'Access Denied. Open Mock Test from the app.');
    next();
}

function sendBuffered(req, res, { buf, gz, etag, type }) {
    res.set({ 'Content-Type': type, 'ETag': etag, 'Cache-Control': 'no-store', 'Vary': 'Authorization, Accept-Encoding' });
    if (req.headers['if-none-match'] === etag) return res.status(304).end();
    if (gz && /\bgzip\b/.test(String(req.headers['accept-encoding'] || ''))) { res.set('Content-Encoding', 'gzip'); return res.send(gz); }
    return res.send(buf);
}

// ------------------------------------------------------------------ student: is there a Mock Test for me?
studentRouter.get('/info', authMiddleware, meLimiter, async (req, res) => {
    try {
        const u = await findUser(req.user.id);
        if (!u) return fail(res, 401, 'User not found');
        const [page, st] = await Promise.all([store.getPage(), store.getSettings()]);
        res.set('Cache-Control', 'no-store');
        res.json({
            success: true, available: !!page && (st.enabled || !!u.isAdmin), isAdmin: !!u.isAdmin,
            allowed: !!u.isAdmin || !st.requirePaid || paidNow(u), requirePaid: !!st.requirePaid,
            version: page ? page.meta.version : null, title: page ? (page.meta.title || 'Mock Test') : null
        });
    } catch (e) { console.error('mock:', e); fail(res, 500, 'Server Error'); }
});

// who am I inside the Mock Test page (cheap, no Google call) + start warming the caches
studentRouter.get('/me', authMiddleware, meLimiter, student, async (req, res) => {
    try {
        const ident = await cloud.identity(req.dbUser);
        cloud.warm(ident);
        res.set('Cache-Control', 'no-store');
        res.json({ success: true, uid: ident.uid, userKey: ident.userKey, displayName: ident.displayName, isAdmin: !!req.dbUser.isAdmin, peerView: !!req.mockSettings.peerView });
    } catch (e) { console.error('mock me:', e); fail(res, 500, 'Server Error'); }
});

// the page itself
studentRouter.get('/page', headerTokenOnly, authMiddleware, pageLimiter, student, async (req, res) => {
    try {
        const page = await store.getPage();
        if (!page) return fail(res, 404, 'Mock Test page अजून add केलेले नाही.');
        res.set('X-Mock-Version', page.meta.version);
        sendBuffered(req, res, { buf: page.buf, gz: page.gz, etag: '"' + page.meta.version + '"', type: 'text/html; charset=utf-8' });
    } catch (e) { console.error('mock page:', e); fail(res, 500, 'Server Error'); }
});

// ------------------------------------------------------------------ student: the Google Sheet, through us
studentRouter.get('/cloud', headerTokenOnly, authMiddleware, cloudLimiter, student, async (req, res) => {
    try {
        const action = String(req.query.action || 'bootstrap');
        if (action === 'bootstrap') {
            const pub = await cloud.getBootstrap();
            return sendBuffered(req, res, { buf: Buffer.from(pub.text, 'utf8'), gz: pub.gz, etag: pub.etag, type: 'application/json; charset=utf-8' });
        }
        if (action === 'viewUser') {
            if (!req.dbUser.isAdmin && !req.mockSettings.peerView) return res.json({ ok: false, error: 'दुसऱ्या विद्यार्थ्याचा पेपर फक्त Admin पाहू शकतो.' });
            res.set('Cache-Control', 'no-store');
            return res.json(await cloud.viewUser(req.query.userKey));
        }
        res.json({ ok: false, error: 'Unknown action.' });
    } catch (e) {
        console.error('mock cloud GET:', e.message);
        res.json({ ok: false, error: 'डेटा वाचता आला नाही. थोड्या वेळाने पुन्हा प्रयत्न करा.' });
    }
});

studentRouter.post('/cloud', headerTokenOnly, authMiddleware, cloudLimiter, student, async (req, res) => {
    res.set('Cache-Control', 'no-store');
    try {
        const b = req.body || {};
        const action = String(b.action || '');
        const isAdmin = !!req.dbUser.isAdmin;
        // identity ALWAYS comes from the login token - whatever name / PIN / userKey the page sends is ignored
        const ident = await cloud.identity(req.dbUser);

        if (action === 'auth') {
            const r = await cloud.auth(ident);
            return res.json({ ok: true, apiVersion: 2, created: r.created, userKey: ident.userKey, displayName: ident.displayName, userState: r.userState });
        }
        if (action === 'saveProgress') {
            return res.json(await cloud.saveProgress(ident, b.userState, b.summary));
        }
        if (action === 'legacyImport') {
            return res.json(await cloud.legacyImport(ident, b.name, b.pin));
        }
        if (action === 'savePaper' || action === 'deletePaper') {
            if (!isAdmin) return res.json({ ok: false, error: 'फक्त Admin पेपर Add / Delete करू शकतो.' });
            return res.json(action === 'savePaper' ? await cloud.savePaper(b.paper) : await cloud.deletePaper(b.paperId));
        }
        res.json({ ok: false, error: 'Unknown action: ' + action.slice(0, 40) });
    } catch (e) {
        console.error('mock cloud POST:', e.message);
        res.json({ ok: false, error: 'सेव्ह झाले नाही. डेटा तुमच्या फोनमध्ये सुरक्षित आहे, पुन्हा प्रयत्न होईल.' });
    }
});

// ------------------------------------------------------------------ admin
async function adminOnly(req, res, next) {
    try {
        const user = await User.findById(req.user.id).select('isAdmin email').lean();
        if (!user || !user.isAdmin) return fail(res, 403, 'Forbidden. Admin access required.');
        req.adminEmail = user.email;
        next();
    } catch (e) { console.error('mock:', e); fail(res, 500, 'Server Error'); }
}
adminRouter.use(authMiddleware, adminOnly, adminLimiter);

const hint = (u) => u ? ('…' + u.slice(-6)) : '';
async function statusBody() {
    const [page, st] = await Promise.all([store.getPage(), store.getSettings()]);
    return {
        success: true,
        page: page ? page.meta : null,
        settings: { enabled: !!st.enabled, requirePaid: !!st.requirePaid, peerView: !!st.peerView, cloudUrlSet: !!st.cloudUrl, cloudUrlHint: hint(st.cloudUrl), adminPinSet: !!st.adminPin }
    };
}

adminRouter.get('/status', async (req, res) => {
    try { res.set('Cache-Control', 'no-store'); res.json(await statusBody()); } catch (e) { console.error('mock status:', e); fail(res, 500, 'Server Error: ' + String(e.message).slice(0, 200)); }
});

// upload / replace the page
adminRouter.post('/page', async (req, res) => {
    try {
        const { name, html } = req.body || {};
        if (typeof html !== 'string') return fail(res, 400, 'HTML missing.');
        let t;
        try { t = store.transform(html); } catch (e) { return fail(res, 400, e.message); }
        const meta = await store.savePage({ name, html: t.html, version: t.version, title: t.title, updatedBy: req.adminEmail });
        // the Sheet URL / Admin PIN that was inside the page move to the server (only if the page had them)
        const patch = {};
        if (t.cloudUrl) patch.cloudUrl = t.cloudUrl;
        if (t.adminPin) patch.adminPin = t.adminPin;
        if (Object.keys(patch).length) { await store.saveSettings(patch); cloud.resetCaches(); }
        res.json(Object.assign(await statusBody(), { saved: meta, report: t.report }));
    } catch (e) { console.error('mock admin page:', e); fail(res, 500, 'Server Error'); }
});

adminRouter.delete('/page', async (req, res) => {
    try { await store.removePage(); res.json(await statusBody()); } catch (e) { console.error('mock:', e); fail(res, 500, 'Server Error'); }
});

adminRouter.post('/settings', async (req, res) => {
    try {
        const b = req.body || {};
        const patch = {};
        for (const k of ['enabled', 'requirePaid', 'peerView']) if (typeof b[k] === 'boolean') patch[k] = b[k];
        if (b.cloudUrl !== undefined && b.cloudUrl !== null && String(b.cloudUrl).trim() !== '') {
            const u = String(b.cloudUrl).trim();
            if (!/^https:\/\/script\.google\.com\/[A-Za-z0-9_\/.-]+$/.test(u) || u.length > 400) return fail(res, 400, 'Google Apps Script Web App URL चुकीचा आहे (https://script.google.com/macros/s/.../exec).');
            patch.cloudUrl = u;
        }
        if (b.clearCloudUrl === true) patch.cloudUrl = '';
        if (b.adminPin !== undefined && b.adminPin !== null && String(b.adminPin).trim() !== '') {
            const p = String(b.adminPin).trim();
            if (p.length < 3 || p.length > 60 || /[\u0000-\u001f]/.test(p)) return fail(res, 400, 'Admin PIN 3-60 अक्षरांचा असावा.');
            patch.adminPin = p;
        }
        await store.saveSettings(patch);
        if (patch.cloudUrl !== undefined || patch.adminPin !== undefined) cloud.resetCaches();
        res.json(await statusBody());
    } catch (e) { console.error('mock admin settings:', e); fail(res, 500, 'Server Error'); }
});

adminRouter.post('/test', async (req, res) => {
    try { res.json({ success: true, ok: true, result: await cloud.testConnection() }); }
    catch (e) { res.json({ success: false, ok: false, message: e.code === 'NO_CLOUD' ? e.message : ('Connection failed: ' + String(e.message || '').slice(0, 200)) }); }
});

module.exports = { studentRouter, adminRouter };
