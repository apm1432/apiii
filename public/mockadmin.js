// Admin: "🧪 Mock Page" - add / replace the ONE html page that students open from the home-screen "Mock Test" button.
// The Google Sheet URL and Admin PIN that are inside the file are moved to the server (the students never receive them).
(function () {
    'use strict';
    const tok = () => localStorage.getItem('jwtToken');
    const esc = (s) => String(s == null ? '' : s).replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
    async function api(method, url, body) {
        try {
            const r = await fetch(url, { method, headers: { 'Content-Type': 'application/json', 'Authorization': 'Bearer ' + tok() }, body: body ? JSON.stringify(body) : undefined });
            return await r.json();
        } catch (e) { return { success: false, message: 'Network error' }; }
    }
    const kb = (n) => n > 1048576 ? (n / 1048576).toFixed(2) + ' MB' : Math.round(n / 1024) + ' KB';
    const when = (iso) => { try { return new Date(iso).toLocaleString(); } catch (e) { return iso || ''; } };

    let ov = null, st = null, pending = null;     // pending = { name, html } chosen / pasted but not saved yet

    function close() { if (ov) { ov.remove(); ov = null; } }
    const q = (sel) => ov.querySelector(sel);
    const say = (sel, html, kind) => {
        const el = q(sel); if (!el) return;
        el.style.display = html ? 'block' : 'none';
        el.style.background = kind === 'err' ? '#fef2f2' : kind === 'ok' ? '#ecfdf5' : 'rgba(128,128,128,.12)';
        el.style.color = kind === 'err' ? '#b91c1c' : kind === 'ok' ? '#047857' : 'inherit';
        el.innerHTML = html || '';
    };

    async function load() {
        const r = await api('GET', '/api/admin/mock/status');
        if (!r.success) { q('#mk-body').innerHTML = '<p style="color:#dc2626">' + esc(r.message || 'Failed') + '</p>'; return; }
        st = r; draw();
    }

    function draw() {
        const p = st.page, s = st.settings;
        const hintUrl = s.cloudUrlSet ? '✓ सेट आहे (' + esc(s.cloudUrlHint) + ') - बदलण्यासाठी नवीन टाका' : 'https://script.google.com/macros/s/.../exec';
        q('#mk-body').innerHTML =
            // ---- 1) page
            '<div style="border:1px solid rgba(128,128,128,.3);border-radius:10px;padding:12px;margin-bottom:12px">' +
            '<div style="font-weight:700;margin-bottom:6px">1️⃣ Mock Test Page (HTML)</div>' +
            (p ? '<div style="font-size:.85rem;margin-bottom:8px">✅ <b>' + esc(p.title || p.name) + '</b><br><span style="opacity:.7">' + esc(p.name) + ' · ' + kb(p.size) + ' · version ' + esc(p.version) + ' · ' + esc(when(p.updatedAt)) + '</span></div>'
                : '<div style="font-size:.85rem;margin-bottom:8px;opacity:.8">अजून कोणतेही page add केलेले नाही.</div>') +
            '<div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-bottom:8px">' +
            '<button class="btn" id="mk-pick">📂 HTML फाईल निवडा</button><input type="file" id="mk-file" accept=".html,.htm,text/html" style="display:none">' +
            '<span id="mk-picked" style="font-size:.82rem;opacity:.8"></span></div>' +
            '<details style="margin-bottom:8px"><summary style="cursor:pointer;font-size:.85rem">किंवा HTML इथे paste करा</summary>' +
            '<textarea id="mk-paste" style="width:100%;min-height:110px;margin-top:6px;font-family:monospace;font-size:.75rem;box-sizing:border-box" placeholder="<!DOCTYPE html> ..."></textarea></details>' +
            '<div style="display:flex;gap:8px;flex-wrap:wrap"><button class="btn" id="mk-save" style="background:#16a34a;border-color:#16a34a;color:#fff" disabled>✅ Page सेव्ह करा</button>' +
            (p ? '<button class="btn" id="mk-open">👁 Student सारखे उघडा</button><button class="btn" id="mk-del" style="background:#dc2626;border-color:#dc2626;color:#fff">🗑 Page काढा</button>' : '') + '</div>' +
            '<div id="mk-save-msg" style="display:none;margin-top:10px;padding:8px 10px;border-radius:8px;font-size:.84rem"></div>' +
            '<div style="font-size:.78rem;opacity:.7;margin-top:8px">फाईलमधील Google Sheet URL, Admin PIN आणि Apps Script code आपोआप server वर हलवला जातो - students ला तो कधीच मिळत नाही. Page वर direct link नाही, ती फक्त app मधील Mock Test बटनाने (login करून) उघडते.</div>' +
            '</div>' +
            // ---- 2) connection
            '<div style="border:1px solid rgba(128,128,128,.3);border-radius:10px;padding:12px;margin-bottom:12px">' +
            '<div style="font-weight:700;margin-bottom:6px">2️⃣ Google Sheet जोडणी (फक्त server वर, students ला दिसत नाही)</div>' +
            '<label style="font-size:.82rem">Apps Script Web App URL</label>' +
            '<input type="password" id="mk-url" autocomplete="off" placeholder="' + hintUrl + '" style="width:100%;padding:8px;margin:4px 0 8px;box-sizing:border-box">' +
            '<label style="font-size:.82rem">Admin PIN (Apps Script मधील ADMIN_PIN) ' + (s.adminPinSet ? '<b style="color:#047857">✓ सेट आहे</b>' : '<b style="color:#b45309">सेट नाही</b>') + '</label>' +
            '<input type="password" id="mk-pin" autocomplete="off" placeholder="' + (s.adminPinSet ? 'बदलण्यासाठी नवीन टाका' : 'उदा. 2026') + '" style="width:100%;padding:8px;margin:4px 0 8px;box-sizing:border-box">' +
            '<div style="font-size:.78rem;opacity:.7;margin-bottom:8px">Page upload केल्यावर हे दोन्ही फाईलमधून आपोआप भरले जातात - फक्त बदलायचे असेल तेव्हाच इथे टाका.</div>' +
            '<div style="display:flex;gap:8px;flex-wrap:wrap"><button class="btn" id="mk-conn-save">💾 सेव्ह</button><button class="btn" id="mk-test">🔌 Connection तपासा</button></div>' +
            '<div id="mk-conn-msg" style="display:none;margin-top:10px;padding:8px 10px;border-radius:8px;font-size:.84rem"></div></div>' +
            // ---- 3) switches
            '<div style="border:1px solid rgba(128,128,128,.3);border-radius:10px;padding:12px">' +
            '<div style="font-weight:700;margin-bottom:6px">3️⃣ Options</div>' +
            '<label style="display:flex;gap:8px;align-items:center;margin-bottom:6px;font-size:.88rem"><input type="checkbox" id="mk-enabled" ' + (s.enabled ? 'checked' : '') + '> Students ना Mock Test बटन दाखवा (बंद = फक्त Admin ला दिसेल)</label>' +
            '<label style="display:flex;gap:8px;align-items:center;margin-bottom:6px;font-size:.88rem"><input type="checkbox" id="mk-paid" ' + (s.requirePaid ? 'checked' : '') + '> फक्त active subscription असलेल्या students साठी</label>' +
            '<label style="display:flex;gap:8px;align-items:center;font-size:.88rem"><input type="checkbox" id="mk-peer" ' + (s.peerView ? 'checked' : '') + '> Leaderboard वरून दुसऱ्या students चे सोडवलेले पेपर पाहू द्या (बंद = फक्त Admin)</label>' +
            '<div id="mk-opt-msg" style="display:none;margin-top:10px;padding:8px 10px;border-radius:8px;font-size:.84rem"></div></div>';

        // ---- wiring
        const fileIn = q('#mk-file'), saveBtn = q('#mk-save'), paste = q('#mk-paste');
        const setPending = (name, html) => {
            pending = html && html.trim() ? { name, html } : null;
            saveBtn.disabled = !pending;
            q('#mk-picked').textContent = pending ? (name + ' · ' + kb(html.length)) : '';
        };
        q('#mk-pick').onclick = () => fileIn.click();
        fileIn.onchange = async () => {
            const f = fileIn.files && fileIn.files[0]; if (!f) return;
            setPending(f.name, await f.text());
        };
        paste.oninput = () => setPending('pasted.html', paste.value);
        saveBtn.onclick = async () => {
            if (!pending) return;
            saveBtn.disabled = true; say('#mk-save-msg', '⏳ Page तपासून सेव्ह होत आहे...');
            const r = await api('POST', '/api/admin/mock/page', pending);
            if (!r.success) { saveBtn.disabled = false; say('#mk-save-msg', '❌ ' + esc(r.message || 'Failed'), 'err'); return; }
            const rep = r.report || {};
            const lines = [
                '✅ Page सेव्ह झाले (' + kb(r.saved.size) + ').',
                rep.urlFound ? '🔒 Google Sheet URL फाईलमधून काढून server वर ठेवला.' : 'ℹ️ फाईलमध्ये Google Sheet URL नव्हता' + (r.settings.cloudUrlSet ? ' (आधी सेव्ह केलेला वापरला जाईल).' : ' - खाली 2️⃣ मध्ये टाका.'),
                rep.pinFound ? '🔒 Admin PIN फाईलमधून काढून server वर ठेवला.' : '',
                rep.scriptCodeRemoved ? '🧹 Apps Script code (PIN सहित) फाईलमधून काढला.' : ''
            ].concat((rep.warnings || []).map(w => '⚠️ ' + w)).filter(Boolean);
            say('#mk-save-msg', lines.map(esc).join('<br>'), 'ok');
            pending = null; st = r;
            if (window.MockTest) window.MockTest.refresh(true);
            setTimeout(() => { if (ov) { const keep = q('#mk-save-msg').innerHTML; draw(); say('#mk-save-msg', keep, 'ok'); } }, 50);
        };
        const del = q('#mk-del');
        if (del) del.onclick = async () => {
            if (!confirm('Mock Test page काढायचे? (Google Sheet मधील पेपर्स / progress तसेच राहतात)')) return;
            const r = await api('DELETE', '/api/admin/mock/page');
            if (!r.success) return say('#mk-save-msg', '❌ ' + esc(r.message || 'Failed'), 'err');
            st = r; draw(); if (window.MockTest) window.MockTest.refresh(true);
        };
        const op = q('#mk-open');
        if (op) op.onclick = () => { close(); if (window.MockTest) window.MockTest.open(); };

        q('#mk-conn-save').onclick = async () => {
            const body = {};
            const u = q('#mk-url').value.trim(), p = q('#mk-pin').value.trim();
            if (u) body.cloudUrl = u; if (p) body.adminPin = p;
            if (!u && !p) return say('#mk-conn-msg', 'काही बदलायचे नाही.');
            const r = await api('POST', '/api/admin/mock/settings', body);
            if (!r.success) return say('#mk-conn-msg', '❌ ' + esc(r.message || 'Failed'), 'err');
            st = r; draw(); say('#mk-conn-msg', '✅ सेव्ह झाले (फक्त server वर).', 'ok');
        };
        q('#mk-test').onclick = async () => {
            say('#mk-conn-msg', '⏳ Google Sheet शी जोडत आहे...');
            const r = await api('POST', '/api/admin/mock/test');
            if (r.success && r.ok) say('#mk-conn-msg', '✅ जोडणी चालू आहे - ' + r.result.papers + ' पेपर्स, ' + r.result.leaderboardRows + ' leaderboard नोंदी (' + r.result.ms + ' ms).', 'ok');
            else say('#mk-conn-msg', '❌ ' + esc(r.message || 'Failed'), 'err');
        };
        const saveOpts = async () => {
            const r = await api('POST', '/api/admin/mock/settings', { enabled: q('#mk-enabled').checked, requirePaid: q('#mk-paid').checked, peerView: q('#mk-peer').checked });
            if (!r.success) return say('#mk-opt-msg', '❌ ' + esc(r.message || 'Failed'), 'err');
            st = r; say('#mk-opt-msg', '✅ सेव्ह झाले.', 'ok');
            if (window.MockTest) window.MockTest.refresh(true);
        };
        ['#mk-enabled', '#mk-paid', '#mk-peer'].forEach(id => { q(id).onchange = saveOpts; });
    }

    window.openMockAdmin = function () {
        close(); pending = null;
        ov = document.createElement('div');
        ov.style.cssText = 'position:fixed;inset:0;background:rgba(0,0,0,.55);z-index:10000;display:flex;align-items:center;justify-content:center;padding:12px';
        ov.innerHTML = '<div style="background:var(--surface-color,#fff);color:var(--text-primary,#111);border-radius:12px;padding:16px;max-width:640px;width:100%;max-height:92vh;overflow:auto;box-shadow:0 10px 40px rgba(0,0,0,.35)">' +
            '<div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px"><h3 style="margin:0">🧪 Mock Test Page</h3><button class="btn" id="mk-x">✕</button></div><div id="mk-body"><p>Loading...</p></div></div>';
        document.body.appendChild(ov);
        q('#mk-x').onclick = close;
        ov.addEventListener('click', (e) => { if (e.target === ov) close(); });
        load();
    };
})();
