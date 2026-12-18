// Gym tracker API (daily sets / progress). Uses the app's EXISTING mongoose connection (no extra pool, no extra package).
// Collections: gym_workout_logs (every log carries the owner's userId), gym_users (name + hashed 4-digit PIN).
// Page: public/gym.html  ->  GET /gym.  Every /logs call needs the gym login token (Authorization: Bearer ...).
const express = require('express');
const mongoose = require('mongoose');
const rateLimit = require('express-rate-limit');
const bcrypt = require('bcryptjs');
const jwt = require('jsonwebtoken');
const { JWT_SECRET } = require('../middleware/auth');

const router = express.Router();
router.use(express.json({ limit: '2mb' }));
// writes are limited harder than reads; total size is capped so nobody can flood the shared database with junk
const writeLimit = rateLimit({ windowMs: 60 * 1000, limit: 60, standardHeaders: true, legacyHeaders: false, message: { ok: false, error: 'Too many requests' } });
const MAX_DOCS = 50000;
async function full(c) { try { return (await c.estimatedDocumentCount()) >= MAX_DOCS; } catch (e) { return false; } }
router.use(rateLimit({ windowMs: 60 * 1000, limit: 240, standardHeaders: true, legacyHeaders: false, message: { ok: false, error: 'Too many requests' } }));

let indexed = false;
function col() {
    if (mongoose.connection.readyState !== 1) return null;
    const c = mongoose.connection.db.collection('gym_workout_logs');
    if (!indexed) {
        indexed = true;
        // the old index was unique on id alone; ids are now unique PER USER
        c.dropIndex('id_1').catch(() => {}).finally(() => {
            c.createIndex({ userId: 1, id: 1 }, { unique: true }).catch(() => {});
        });
        c.createIndex({ userId: 1, date: -1 }).catch(() => {});
    }
    return c;
}

let usersIndexed = false;
function usersCol() {
    if (mongoose.connection.readyState !== 1) return null;
    const c = mongoose.connection.db.collection('gym_users');
    if (!usersIndexed) { usersIndexed = true; c.createIndex({ nameKey: 1 }, { unique: true }).catch(() => {}); }
    return c;
}

// ------------------------------------------------------------------ accounts: simple name + 4 digit PIN
const MAX_USERS = 2000, MAX_LOGS_PER_USER = 20000;
const MAX_FAILS = 5, LOCK_MS = 15 * 60 * 1000;
const DUMMY_HASH = bcrypt.hashSync('0000', 8);
const msg = (res, code, error) => res.status(code).json({ ok: false, error });

function cleanName(v) {
    const name = String(v == null ? '' : v).normalize('NFC').replace(/\s+/g, ' ').trim();
    if (name.length < 2 || name.length > 20) return null;
    if (!/^[\p{L}\p{M}\p{N} ._-]+$/u.test(name)) return null;
    return { name, nameKey: name.toLowerCase() };
}
const validPin = (v) => /^\d{4}$/.test(String(v == null ? '' : v));
const signToken = (u) => jwt.sign({ typ: 'gym', uid: String(u._id), name: u.name }, JWT_SECRET, { expiresIn: '90d' });

const authLimit = rateLimit({ windowMs: 15 * 60 * 1000, limit: 30, standardHeaders: true, legacyHeaders: false, message: { ok: false, error: 'खूप प्रयत्न झाले. थोड्या वेळाने पुन्हा करा.' } });
const registerLimit = rateLimit({ windowMs: 60 * 60 * 1000, limit: 10, standardHeaders: true, legacyHeaders: false, message: { ok: false, error: 'खूप खाती बनवली. थोड्या वेळाने पुन्हा करा.' } });

router.post('/register', registerLimit, async (req, res) => {
    try {
        const uc = usersCol(); if (!uc) return msg(res, 503, 'Database not ready');
        const n = cleanName(req.body && req.body.name);
        if (!n) return msg(res, 400, 'नाव 2 ते 20 अक्षरांचे असावे (अक्षरे, अंक, स्पेस).');
        if (!validPin(req.body && req.body.pin)) return msg(res, 400, 'PIN बरोबर 4 अंकी असावा.');
        if ((await uc.estimatedDocumentCount()) >= MAX_USERS) return msg(res, 507, 'खात्यांची मर्यादा पूर्ण झाली.');
        const doc = { name: n.name, nameKey: n.nameKey, pinHash: await bcrypt.hash(String(req.body.pin), 10), fails: 0, lockUntil: 0, createdAt: new Date() };
        let r;
        try { r = await uc.insertOne(doc); }
        catch (e) { if (e && e.code === 11000) return msg(res, 409, 'हे नाव आधीच घेतले आहे. दुसरे नाव निवडा.'); throw e; }
        doc._id = r.insertedId;
        // optional: the owner's old (pre-login) logs become theirs the first time that name is registered
        const owner = String(process.env.GYM_OWNER_NAME || '').normalize('NFC').trim().toLowerCase();
        if (owner && owner === n.nameKey) {
            try { const c = col(); if (c) await c.updateMany({ userId: { $exists: false } }, { $set: { userId: String(doc._id) } }); } catch (e) { console.error('gym legacy claim:', e.message); }
        }
        res.status(201).json({ ok: true, token: signToken(doc), name: doc.name });
    } catch (e) { console.error('gym register:', e.message); msg(res, 500, 'Server error'); }
});

router.post('/login', authLimit, async (req, res) => {
    try {
        const uc = usersCol(); if (!uc) return msg(res, 503, 'Database not ready');
        const n = cleanName(req.body && req.body.name);
        const pin = String(req.body && req.body.pin != null ? req.body.pin : '');
        const bad = () => msg(res, 401, 'नाव किंवा PIN चुकीचा आहे.');
        if (!n || !validPin(pin)) { await bcrypt.compare('0000', DUMMY_HASH); return bad(); }
        const u = await uc.findOne({ nameKey: n.nameKey });
        if (!u) { await bcrypt.compare(pin, DUMMY_HASH); return bad(); }
        if (u.lockUntil && u.lockUntil > Date.now()) return msg(res, 429, `5 वेळा चुकीचा PIN. ${Math.ceil((u.lockUntil - Date.now()) / 60000)} मिनिटांनी पुन्हा प्रयत्न करा.`);
        if (!(await bcrypt.compare(pin, u.pinHash))) {
            const fails = (u.fails || 0) + 1;
            await uc.updateOne({ _id: u._id }, { $set: fails >= MAX_FAILS ? { fails: 0, lockUntil: Date.now() + LOCK_MS } : { fails } });
            return bad();
        }
        if (u.fails || u.lockUntil) await uc.updateOne({ _id: u._id }, { $set: { fails: 0, lockUntil: 0 } });
        res.json({ ok: true, token: signToken(u), name: u.name });
    } catch (e) { console.error('gym login:', e.message); msg(res, 500, 'Server error'); }
});

// every /logs call: only the owner of the token
function gymAuth(req, res, next) {
    const h = String(req.headers.authorization || '');
    const t = h.startsWith('Bearer ') ? h.slice(7) : '';
    if (!t) return msg(res, 401, 'Login required');
    try {
        const d = jwt.verify(t, JWT_SECRET);
        if (!d || d.typ !== 'gym' || !d.uid) return msg(res, 401, 'Login required');
        req.gymUid = String(d.uid); next();
    } catch (e) { msg(res, 401, 'Login required'); }
}

function sanitizeLog(b) {
    const reps = Math.max(1, Math.round(Number(b.reps) || 0));
    const plates = Math.max(0, Number(b.plates) || 0);
    const plateWeight = Math.max(0, Number(b.plateWeight) || 0);
    return {
        id: String(b.id || `log_${Date.now()}_${Math.random().toString(36).slice(2, 7)}`).slice(0, 80),
        date: String(b.date || new Date().toISOString().slice(0, 10)).slice(0, 10),
        dayId: String(b.dayId || 'mon').slice(0, 20),
        exerciseId: String(b.exerciseId || '').slice(0, 60),
        exerciseName: String(b.exerciseName || '').slice(0, 120),
        setNumber: Math.max(1, Math.round(Number(b.setNumber) || 1)),
        reps, plates, plateWeight,
        totalWeight: Math.round(plates * plateWeight * 100) / 100,
        createdAt: String(b.createdAt || new Date().toISOString()).slice(0, 40)
    };
}

router.get('/logs', gymAuth, async (req, res) => {
    try {
        const c = col(); if (!c) return res.status(503).json({ ok: false, error: 'Database not ready' });
        const q = { userId: req.gymUid };
        if (req.query.date) q.date = String(req.query.date);
        if (req.query.exerciseId) q.exerciseId = String(req.query.exerciseId);
        const logs = await c.find(q, { projection: { _id: 0, userId: 0 } }).sort({ date: -1, createdAt: 1 }).limit(20000).toArray();
        res.json({ ok: true, dbConnected: true, logs });
    } catch (e) { console.error('gym GET:', e.message); res.status(500).json({ ok: false, error: 'Database error' }); }
});

router.post('/logs', gymAuth, writeLimit, async (req, res) => {
    try {
        const c = col(); if (!c) return res.status(503).json({ ok: false, error: 'Database not ready' });
        if ((await full(c)) || (await c.countDocuments({ userId: req.gymUid })) >= MAX_LOGS_PER_USER) return res.status(507).json({ ok: false, error: 'Log limit reached' });
        const body = req.body || {};
        if (Array.isArray(body.logs)) {
            const docs = body.logs.slice(0, 500).map(sanitizeLog).filter(d => d.exerciseId).map(d => ({ ...d, userId: req.gymUid }));
            if (docs.length) await c.bulkWrite(docs.map(d => ({ updateOne: { filter: { userId: d.userId, id: d.id }, update: { $set: d }, upsert: true } })), { ordered: false });
            return res.status(201).json({ ok: true, count: docs.length });
        }
        const doc = { ...sanitizeLog(body), userId: req.gymUid };
        if (!doc.exerciseId) return res.status(400).json({ ok: false, error: 'exerciseId is required' });
        await c.updateOne({ userId: doc.userId, id: doc.id }, { $set: doc }, { upsert: true });
        const { userId, ...out } = doc; res.status(201).json({ ok: true, log: out });
    } catch (e) { console.error('gym POST:', e.message); res.status(500).json({ ok: false, error: 'Database error' }); }
});

router.delete('/logs', gymAuth, writeLimit, async (req, res) => {
    try {
        const c = col(); if (!c) return res.status(503).json({ ok: false, error: 'Database not ready' });
        const id = req.query.id || (req.body && req.body.id);
        if (!id) return res.status(400).json({ ok: false, error: 'id query parameter is required' });
        await c.deleteOne({ userId: req.gymUid, id: String(id) });
        res.json({ ok: true, deletedId: String(id) });
    } catch (e) { console.error('gym DELETE:', e.message); res.status(500).json({ ok: false, error: 'Database error' }); }
});

module.exports = router;
