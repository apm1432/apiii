// run: node tests/mock.routes.test.js   (no database needed)
// Only a site ADMIN may add / delete Mock Test papers; a student's request is refused and never reaches Google Sheet.
const assert = require('assert');
const express = require('express');
const stub = (rel, exports) => { const f = require.resolve(rel); require.cache[f] = { id: f, filename: f, loaded: true, exports }; };

const users = { admin1: { _id: 'admin1', email: 'boss@x.com', isAdmin: true }, stud1: { _id: 'stud1', email: 'rahul@x.com', isAdmin: false } };
stub('../models/User', { findById: (id) => ({ select: () => ({ lean: async () => users[id] || null }) }) });
stub('../middleware/auth', { authMiddleware: (req, res, next) => { req.user = { id: req.header('x-test-user') }; next(); } });
const sheetCalls = [];
stub('../utils/mockCloud', {
  identity: async (u) => ({ uid: String(u._id), userKey: 'k' + u._id, displayName: 'n', pin: 'p' }),
  warm() {}, resetCaches() {},
  savePaper: async (p) => { sheetCalls.push(['savePaper', p && p.id]); return { ok: true }; },
  deletePaper: async (id) => { sheetCalls.push(['deletePaper', id]); return { ok: true }; }
});
stub('../utils/mockPage', { getSettings: async () => ({ enabled: true, requirePaid: false, peerView: false }), getPage: async () => null });

const routes = require('../routes/mock');
const app = express();
app.use(express.json());
app.use('/api/mock', routes.studentRouter);
const server = app.listen(0, async () => {
  const base = 'http://127.0.0.1:' + server.address().port + '/api/mock/cloud';
  const post = async (user, body) => (await fetch(base, { method: 'POST', headers: { 'Content-Type': 'application/json', 'Authorization': 'Bearer t', 'x-test-user': user }, body: JSON.stringify(body) })).json();
  try {
    for (const action of ['savePaper', 'deletePaper']) {
      const s = await post('stud1', { action, paper: { id: 'p1' }, paperId: 'p1', adminPin: '2026' });   // even a student who sends a PIN is refused
      assert.strictEqual(s.ok, false, 'student must be refused: ' + action);
    }
    assert.deepStrictEqual(sheetCalls, [], 'nothing reached the Sheet for a student');
    assert.strictEqual((await post('admin1', { action: 'savePaper', paper: { id: 'p1' } })).ok, true);
    assert.strictEqual((await post('admin1', { action: 'deletePaper', paperId: 'p1' })).ok, true);
    assert.deepStrictEqual(sheetCalls, [['savePaper', 'p1'], ['deletePaper', 'p1']]);
    console.log('mock route tests ok');
  } catch (e) { console.error(e); process.exitCode = 1; }
  server.close(); setTimeout(() => process.exit(process.exitCode || 0), 100);
});
