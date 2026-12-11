// run: node tests/githubstore.test.js   (AppSetting is stubbed - no database needed)
const assert = require('assert');
const path = require('path');
const crypto = require('crypto');

const docs = new Map();
const stub = {
    findOne: k => ({ lean: async () => docs.get(k.key) || null }),
    updateOne: async (k, u) => { docs.set(k.key, { key: k.key, value: u.$set.value }); },
    deleteOne: async k => { docs.delete(k.key); }
};
const modPath = require.resolve(path.join(__dirname, '../models/AppSetting.js'));
require.cache[modPath] = { id: modPath, filename: modPath, loaded: true, exports: stub };
process.env.JWT_SECRET = 'unit-test-secret';
delete process.env.GITHUB_TOKEN_SECRET; delete process.env.SETTINGS_SECRET;

const { mongoStore } = require('../utils/githubPushBot');

(async () => {
    const st = mongoStore();
    await st.upsert('Alice', 'ghp_' + 'x'.repeat(36));
    await st.upsert('bob', 'ghp_' + 'y'.repeat(36));
    await st.upsert('alice', 'ghp_' + 'z'.repeat(36));            // same login (any case) replaces the token
    assert.ok(!/ghp_/.test(JSON.stringify([...docs.values()])), 'tokens must be encrypted at rest');
    let list = await st.list();
    assert.deepStrictEqual(list.map(a => a.login).sort(), ['alice', 'bob']);
    assert.strictEqual(list.find(a => a.login === 'alice').token, 'ghp_' + 'z'.repeat(36));
    await st.remove('BOB');
    assert.deepStrictEqual((await st.list()).map(a => a.login), ['alice']);

    process.env.JWT_SECRET = 'another-secret';                     // key changed -> unreadable, not a crash
    assert.deepStrictEqual(await st.list(), []);
    process.env.JWT_SECRET = 'unit-test-secret';

    docs.clear();                                                  // old single-token record gets imported
    const key = crypto.createHash('sha256').update('unit-test-secret').digest();
    const iv = crypto.randomBytes(12);
    const c = crypto.createCipheriv('aes-256-gcm', key, iv);
    const ct = Buffer.concat([c.update('ghp_' + 'o'.repeat(36), 'utf8'), c.final()]);
    docs.set('githubPushToken', { key: 'githubPushToken', value: { enc: [iv, c.getAuthTag(), ct].map(b => b.toString('base64')).join('.'), login: 'olduser' } });
    assert.deepStrictEqual(await st.list(), [{ login: 'olduser', token: 'ghp_' + 'o'.repeat(36) }]);
    await st.upsert('newone', 'ghp_' + 'n'.repeat(36));
    assert.deepStrictEqual((await st.list()).map(a => a.login).sort(), ['newone', 'olduser']);
    console.log('ok  store: encrypted at rest, upsert/remove, wrong key is safe, old single token imported');
})().catch(e => { console.error('FAILED:', e); process.exit(1); });
