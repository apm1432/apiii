// run: node tests/mock.test.js   (no database needed)
const assert = require('assert');
const store = require('../utils/mockPage');
const { identity, publicName } = (() => { const c = require('../utils/mockCloud'); return c; })();

const url = 'https://script.google.com/macros/s/AKfycbzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789/exec';
const page = '<!DOCTYPE html><html><head><title>T &amp; U</title></head><body>' + 'x'.repeat(600) +
  '<script>const APPS_SCRIPT_CODE = "const ADMIN_PIN = \'4321\';\\nfunction doGet(){}";\nconst DEFAULT_CLOUD_URL = \'' + url + '\';</script></body></html>';
const t = store.transform(page);
assert.ok(t.report.urlFound && t.report.pinFound && t.report.scriptCodeRemoved && t.report.defaultUrlSet);
assert.strictEqual(t.cloudUrl, url); assert.strictEqual(t.adminPin, '4321'); assert.strictEqual(t.title, 'T & U');
assert.ok(!/AKfycb|4321|doGet/.test(t.html), 'secrets removed');
assert.ok(t.html.includes('mock-cloud.invalid') && t.html.includes('mock-shim:early') && t.html.includes('mock-shim:late'));
assert.strictEqual(store.transform(t.html).version, t.version, 'uploading the transformed page again changes nothing');
assert.throws(() => store.transform('<p>short</p>'));

// the page bundled in the project (defaults/mock-test.html): no login form, no secrets, and uploading it never overwrites the saved URL / PIN
const bundled = require('fs').readFileSync(require('path').join(__dirname, '..', 'defaults', 'mock-test.html'), 'utf8');
const tb = store.transform(bundled);
assert.ok(!tb.report.urlFound && !tb.report.pinFound && tb.report.scriptCodeRemoved && tb.report.defaultUrlSet, 'bundled page: nothing to move, template removed');
assert.strictEqual(tb.cloudUrl, null); assert.strictEqual(tb.adminPin, null);
assert.ok(!/id="userLoginForm"|id="loginPinInput"|btnDoUserLogin/.test(bundled), 'bundled page has no login form');
assert.ok(!/AKfycb/.test(tb.html), 'no Sheet URL in the bundled page');

assert.strictEqual(publicName('rah***~3f9a2c1d'), 'rah***');
assert.strictEqual(publicName('Akshay'), 'Akshay');
(async () => {
  // identity needs the secret -> use the env secret so no database is touched
  process.env.MOCK_SECRET = 'x'.repeat(32);
  const a = await identity({ _id: 'u1', email: 'Rahul.Patil@gmail.com' });
  const b = await identity({ _id: 'u2', email: 'rahul.patil@gmail.com' });
  assert.notStrictEqual(a.userKey, b.userKey);
  assert.ok(/^rah\*\*\*~[0-9a-f]{8}$/.test(a.userKey) && !/patil/.test(a.userKey));
  assert.strictEqual((await identity({ _id: 'u1', email: 'x@y.z' })).pin, a.pin, 'pin depends on the account only');
  console.log('mock tests ok');
})();

// a page that was saved earlier (old shim inside) gets the CURRENT shim when it is loaded again, and nothing is injected twice
const old = t.html.replace(/\/\*mock-shim:late\*\/[\s\S]*?<\/script>/, '/*mock-shim:late*/ var OLD=1;</script>');
const re = store.injectShim(old);
assert.ok(!re.includes('var OLD=1') && (re.match(/mock-shim:early/g) || []).length === 1 && (re.match(/mock-shim:late/g) || []).length === 1);
assert.ok(/ctx\.isAdmin\) css \+= '#btnOpenAddPaper,#addPaperModal/.test(require('../utils/mockShim').LATE), 'students: add / delete paper controls are switched off');
