// utils/mockShim.js
// Two small scripts that the server injects into the admin's Mock Test HTML page (see utils/mockPage.js):
//   EARLY  - first thing inside <head>, runs BEFORE the page's own script
//   LATE   - last thing inside <body>, runs AFTER the page's own script
//
// What they do (the uploaded page itself is not edited by hand):
//   * the page is opened inside the main site (iframe) and uses the logged-in SITE account - the page's own
//     "name + PIN" login is switched off,
//   * every call the page makes to the Google Apps Script ("Google Sheet") is sent to OUR server (/api/mock/cloud)
//     instead, so the real Sheet URL / Admin PIN are never present in the browser,
//   * the page's localStorage keys get a per-account prefix (two students on one phone never share progress),
//   * admin-only buttons (Add Paper) are shown only to site admins.
//
// Both strings start with a marker comment so a page that is uploaded a second time is not injected twice.

const EARLY = String.raw`/*mock-shim:early*/
(function () {
  'use strict';
  var ctx = null;
  try { ctx = (window.parent && window.parent !== window) ? window.parent.__MOCK_CTX__ : window.__MOCK_CTX__; } catch (e) { ctx = null; }
  window.__mockCtx = ctx || null;
  if (!ctx || !ctx.uid) { window.__mockBlocked = true; return; }

  var P = (window.parent && window.parent !== window) ? window.parent : null;
  function tok() {
    try { return P ? (P.localStorage.getItem('jwtToken') || '') : (ctx.token || ''); } catch (e) { return ctx.token || ''; }
  }

  // ---- 1) every localStorage key of this page is private to the logged-in site account
  try {
    var NS = 'mock:' + ctx.uid + ':';
    var SP = window.Storage.prototype, g = SP.getItem, s = SP.setItem, r = SP.removeItem;
    var LS = window.localStorage;
    SP.getItem = function (k) { return g.call(this, this === LS ? NS + k : k); };
    SP.setItem = function (k, v) { return s.call(this, this === LS ? NS + k : k, v); };
    SP.removeItem = function (k) { return r.call(this, this === LS ? NS + k : k); };
  } catch (e) { }

  // ---- 2) the site account IS the page's user (no separate name / PIN login)
  try {
    var sess = { userKey: ctx.userKey, displayName: ctx.displayName, pin: 'site-account' };
    localStorage.setItem('mpsc_15day_user_session_v2', JSON.stringify(sess));
    localStorage.removeItem('mpsc_15day_cloud_url_v1');
    window.name = 'MPSC_SESS:' + JSON.stringify(sess);
  } catch (e) { }

  // ---- 3) calls to the Google Apps Script go to our own server instead
  var realFetch = window.fetch.bind(window);
  var bootCache = null;
  window.fetch = function (input, init) {
    var url = (typeof input === 'string') ? input : ((input && input.url) || '');
    if (!/^https:\/\/(mock-cloud\.invalid|script\.google\.com)\//i.test(url)) return realFetch(input, init);
    var headers = { 'Authorization': 'Bearer ' + tok() };
    var method = String((init && init.method) || 'GET').toUpperCase();
    if (method === 'POST') {
      headers['Content-Type'] = 'application/json';
      return realFetch('/api/mock/cloud', { method: 'POST', headers: headers, body: init.body, credentials: 'omit' });
    }
    var q = '';
    try { q = new URL(url).search.replace(/^\?/, ''); } catch (e) { }
    q = q.split('&').filter(function (p) { return p && !/^t=\d*$/.test(p); }).join('&');   // cache-buster removed -> server can cache
    var isBoot = (q === '' || /(^|&)action=bootstrap(&|$)/.test(q));
    if (isBoot && bootCache) headers['If-None-Match'] = bootCache.etag;
    return realFetch('/api/mock/cloud' + (q ? '?' + q : ''), { headers: headers, credentials: 'omit' }).then(function (res) {
      if (res.status === 304 && bootCache) return new Response(bootCache.text, { status: 200, headers: { 'Content-Type': 'application/json' } });
      if (isBoot && res.ok) {
        var et = res.headers.get('ETag');
        return res.clone().text().then(function (t) { if (et) bootCache = { etag: et, text: t }; return res; });
      }
      return res;
    });
  };
})();`;

const LATE = String.raw`/*mock-shim:late*/
(function () {
  'use strict';
  function esc(s) { return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) { return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]; }); }
  var ctx = window.__mockCtx;

  if (window.__mockBlocked || !ctx) {
    try {
      document.body.innerHTML = '<div style="font:16px/1.6 sans-serif;padding:28px;max-width:520px;margin:40px auto;text-align:center">' +
        '<h2>🔒 Mock Test</h2><p>हे पेज फक्त मुख्य साईटवरील <b>Mock Test</b> बटनावरून (login करून) उघडते.</p></div>';
    } catch (e) { }
    return;
  }
  var P = (window.parent && window.parent !== window) ? window.parent : null;
  function tok() { try { return P ? (P.localStorage.getItem('jwtToken') || '') : (ctx.token || ''); } catch (e) { return ctx.token || ''; } }

  try {
    // ---- look & feel: the cloud button only shows the sync status, the old login form is hidden, admin-only things
    var css = '#btnOpenCloud{pointer-events:none}' +
      '#userLoginForm,#userModal .modal-card>p{display:none!important}';
    if (!ctx.isAdmin) css += '#btnOpenAddPaper,#addPaperModal,#customPapersListWrap,[data-del-paper]{display:none!important}';
    if (!ctx.isAdmin && !ctx.peerView) css += 'button[data-view-user]{display:none!important}';
    var st = document.createElement('style'); st.textContent = css; document.head.appendChild(st);
  } catch (e) { }

  // ---- only site ADMINS may add / delete papers. Students: controls hidden (above) and the page's own add / delete code is disabled here;
  //      the server refuses savePaper / deletePaper for non-admins as well, so this is only the first of two locks.
  if (!ctx.isAdmin) {
    try {
      verifiedAdminPin = '';
      refreshAdminGatesUi = function () { };
      addPaperFromJsonText = function () { };
      var ap = document.getElementById('addPaperModal'); if (ap) ap.remove();
    } catch (e) { }
  }

  // ---- site admins are already verified by the server: no Admin Password needed in the page
  if (ctx.isAdmin) {
    try { verifiedAdminPin = 'site-admin'; refreshAdminGatesUi(); } catch (e) { }
  }

  // ---- "my account" window (replaces the name + PIN login)
  try {
    var card = document.querySelector('#userModal .modal-card');
    var title = document.getElementById('userModalTitle');
    if (title) title.textContent = '👤 तुमचे Site Account';
    if (card) {
      var box = document.createElement('div');
      box.id = 'siteAcct';
      box.innerHTML =
        '<div style="font-size:.92rem;margin-bottom:6px">✅ तुम्ही site account ने login आहात: <strong>' + esc(ctx.displayName) + '</strong></div>' +
        '<div style="font-size:.82rem;color:#4b5563;margin-bottom:12px">तुमचा सर्व progress व स्कोअर याच account शी आपोआप जोडला जातो. दुसऱ्या कोणाचेही account इथे वापरले जात नाही.</div>' +
        '<details style="border:1px dashed #dbe3ee;border-radius:10px;padding:8px 10px;background:#f8fafc"><summary style="cursor:pointer;font-weight:700;font-size:.86rem">📥 जुना Progress आणा (आधीचे नाव + PIN)</summary>' +
        '<form id="siteLegacyForm" autocomplete="off" style="margin-top:10px">' +
        '<div style="font-size:.8rem;color:#4b5563;margin-bottom:8px">या page वर आधी तुम्ही जे नाव + PIN वापरले होते ते टाका. तुमचा जुना Progress या account मध्ये जोडला जाईल (जुना डेटा तसाच राहतो, काहीही पुसला जात नाही).</div>' +
        '<input type="text" id="siteLegacyName" class="search-input" style="width:100%;margin-bottom:8px" placeholder="जुने नाव">' +
        '<input type="password" id="siteLegacyPin" class="search-input" style="width:100%;margin-bottom:8px" placeholder="जुना PIN" autocomplete="off">' +
        '<button type="submit" class="btn btn-accent btn-sm">📥 जुना Progress जोडा</button></form></details>' +
        '<div id="siteAcctStatus" class="status-banner hidden" style="margin-top:10px"></div>';
      card.appendChild(box);
      var stBox = box.querySelector('#siteAcctStatus');
      var say = function (t, cls) { stBox.classList.remove('hidden', 'ok', 'err'); if (cls) stBox.classList.add(cls); stBox.textContent = t; };
      box.querySelector('#siteLegacyForm').addEventListener('submit', function (ev) {
        ev.preventDefault();
        var nm = box.querySelector('#siteLegacyName').value.trim();
        var pn = box.querySelector('#siteLegacyPin').value.trim();
        if (!nm || pn.length < 4) { say('❌ जुने नाव आणि किमान 4 अंकी PIN टाका.', 'err'); return; }
        say('⏳ जुना डेटा शोधत आहे...');
        fetch('/api/mock/cloud', { method: 'POST', headers: { 'Authorization': 'Bearer ' + tok(), 'Content-Type': 'application/json' }, body: JSON.stringify({ action: 'legacyImport', name: nm, pin: pn }) })
          .then(function (r) { return r.json(); })
          .then(function (res) {
            if (!res || !res.ok) { say('❌ ' + ((res && (res.error || res.message)) || 'अयशस्वी.'), 'err'); return; }
            var old = res.userState || {}, cur = userState || {}, merged = Object.assign({}, old, cur);
            Object.keys(old).forEach(function (k) {   // settings-like entries (__timerExams ...) are merged one level deeper
              if (k.indexOf('__') === 0 && old[k] && cur[k] && typeof old[k] === 'object' && typeof cur[k] === 'object' && !Array.isArray(old[k])) merged[k] = Object.assign({}, old[k], cur[k]);
            });
            var n = Object.keys(old).filter(function (k) { return k.indexOf('__') !== 0; }).length;
            userState = merged;
            saveState(false);
            updateScoreStrip(); renderQuestions();
            if (currentTab === 'notes') renderNotes();
            if (currentTab === 'recall') buildRecallQueue(false);
            say('✅ जुना Progress जोडला गेला (' + n + ' प्रश्नांची नोंद). आता तो या account शी कायमचा जोडला आहे.', 'ok');
          })
          .catch(function () { say('❌ नेटवर्क त्रुटी — पुन्हा प्रयत्न करा.', 'err'); });
      });
    }
  } catch (e) { }

  // ---- last answers are never lost when the Mock Test window is closed / the phone is locked
  var dirty = false;
  try {
    var _saveState = saveState;
    saveState = function (skipCloud) { if (!skipCloud) dirty = true; return _saveState.apply(this, arguments); };
  } catch (e) { }
  window.__mockFlush = function () {
    try { if (dirty && typeof pushAllToCloud === 'function' && currentUser) { dirty = false; pushAllToCloud(); } } catch (e) { }
  };
  window.addEventListener('pagehide', window.__mockFlush);
  document.addEventListener('visibilitychange', function () { if (document.visibilityState === 'hidden') window.__mockFlush(); });
})();`;

module.exports = { EARLY, LATE };
