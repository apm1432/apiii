// Gym tracker API (daily sets / progress). Uses the app's EXISTING mongoose connection (no extra pool, no extra package).
// Collection: gym_workout_logs.  Page: public/gym.html  ->  GET /gym
const express = require('express');
const mongoose = require('mongoose');
const rateLimit = require('express-rate-limit');

const router = express.Router();
router.use(express.json({ limit: '2mb' }));
router.use(rateLimit({ windowMs: 60 * 1000, limit: 240, standardHeaders: true, legacyHeaders: false, message: { ok: false, error: 'Too many requests' } }));

let indexed = false;
function col() {
    if (mongoose.connection.readyState !== 1) return null;
    const c = mongoose.connection.db.collection('gym_workout_logs');
    if (!indexed) { indexed = true; c.createIndex({ id: 1 }, { unique: true }).catch(() => {}); c.createIndex({ date: -1 }).catch(() => {}); }
    return c;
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

router.get('/logs', async (req, res) => {
    try {
        const c = col(); if (!c) return res.status(503).json({ ok: false, error: 'Database not ready' });
        const q = {};
        if (req.query.date) q.date = String(req.query.date);
        if (req.query.exerciseId) q.exerciseId = String(req.query.exerciseId);
        const logs = await c.find(q, { projection: { _id: 0 } }).sort({ date: -1, createdAt: 1 }).limit(20000).toArray();
        res.json({ ok: true, dbConnected: true, logs });
    } catch (e) { console.error('gym GET:', e.message); res.status(500).json({ ok: false, error: 'Database error' }); }
});

router.post('/logs', async (req, res) => {
    try {
        const c = col(); if (!c) return res.status(503).json({ ok: false, error: 'Database not ready' });
        const body = req.body || {};
        if (Array.isArray(body.logs)) {
            const docs = body.logs.slice(0, 5000).map(sanitizeLog).filter(d => d.exerciseId);
            if (docs.length) await c.bulkWrite(docs.map(d => ({ updateOne: { filter: { id: d.id }, update: { $set: d }, upsert: true } })), { ordered: false });
            return res.status(201).json({ ok: true, count: docs.length });
        }
        const doc = sanitizeLog(body);
        if (!doc.exerciseId) return res.status(400).json({ ok: false, error: 'exerciseId is required' });
        await c.updateOne({ id: doc.id }, { $set: doc }, { upsert: true });
        res.status(201).json({ ok: true, log: doc });
    } catch (e) { console.error('gym POST:', e.message); res.status(500).json({ ok: false, error: 'Database error' }); }
});

router.delete('/logs', async (req, res) => {
    try {
        const c = col(); if (!c) return res.status(503).json({ ok: false, error: 'Database not ready' });
        const id = req.query.id || (req.body && req.body.id);
        if (!id) return res.status(400).json({ ok: false, error: 'id query parameter is required' });
        await c.deleteOne({ id: String(id) });
        res.json({ ok: true, deletedId: String(id) });
    } catch (e) { console.error('gym DELETE:', e.message); res.status(500).json({ ok: false, error: 'Database error' }); }
});

module.exports = router;
