// Mock Test: the button on the home screen + the page the admin uploaded.
//  - the page is fetched with the login token (there is NO public URL for it), kept in the browser cache and shown INSIDE the app
//  - it uses the logged-in site account (no separate login) and talks only to this server, never to Google directly
//  - fast: prefetched while the student is on the home screen, the window stays alive when closed (re-opening is instant, an exam
//    that is running is not lost), only a tiny "has it changed?" check goes to the server
(function () {
    'use strict';
    const tok = () => localStorage.getItem('jwtToken');
    const hdr = () => ({ Authorization: 'Bearer ' + tok() });
    const CACHE = 'mock-page-v1', CKEY = '/__mock_page__';

    let info = null, infoAt = 0;
    let ctx = null, ctxTok = null;
    let page = null, checkedAt = 0;
    let frame = null, frameKey = '';
    let overlay = null, body = null, loading = null, errBox = null, statusEl = null;
    let busy = false, prefetched = '';

    function httpError(res, j) {
        const e = new Error((j && (j.message || j.error)) || ('Error ' + res.status));
        e.status = res.status; e.code = j && j.code;
        return e;
    }

    // ---------------------------------------------------------------- data
    async function getCtx() {
        if (ctx && ctxTok === tok()) return ctx;
        const r = await fetch('/api/mock/me', { headers: hdr() });
        const j = await r.json().catch(() => ({}));
        if (!r.ok || !j.success) throw httpError(r, j);
        ctx = { uid: j.uid, userKey: j.userKey, displayName: j.displayName, isAdmin: !!j.isAdmin, peerView: !!j.peerView };
        ctxTok = tok();
        return ctx;
    }

    async function cacheGet() {
        try {
            const c = await caches.open(CACHE); const r = await c.match(CKEY);
            if (!r) return null;
            return { version: r.headers.get('X-Version'), html: await r.text() };
        } catch (e) { return null; }
    }
    async function cachePut(p) {
        try {
            const c = await caches.open(CACHE);
            await c.put(CKEY, new Response(p.html, { headers: { 'X-Version': p.version, 'Content-Type': 'text/html' } }));
        } catch (e) { }
    }

    // asks the server "is my copy still the newest?" - a 304 answer costs almost nothing
    async function fetchPage() {
        const cached = page || await cacheGet();
        const headers = hdr();
        if (cached && cached.version) headers['If-None-Match'] = '"' + cached.version + '"';
        const r = await fetch('/api/mock/page', { headers });
        if (r.status === 304 && cached) { page = cached; checkedAt = Date.now(); return page; }
        if (!r.ok) { const j = await r.json().catch(() => ({})); throw httpError(r, j); }
        const html = await r.text();
        page = { version: r.headers.get('X-Mock-Version') || String(html.length), html };
        checkedAt = Date.now();
        cachePut(page);
        return page;
    }

    async function ensureFresh() {
        if (page && Date.now() - checkedAt < 60000) return page;
        const cached = page || await cacheGet();
        const p = fetchPage();
        if (!cached) return p;
        page = cached;
        // a saved copy exists: wait only a moment for the check, then use the saved copy
        return Promise.race([p.catch(() => cached), new Promise((res) => setTimeout(() => res(cached), 2500))]);
    }

    // ---------------------------------------------------------------- home screen button
    async function refresh(force) {
        const bar = document.getElementById('mock-test-bar');
        if (!bar) return;
        if (!tok()) { bar.classList.add('hidden'); return; }
        if (!force && info && Date.now() - infoAt < 60000) { bar.classList.toggle('hidden', !info.available); return; }
        try {
            const r = await fetch('/api/mock/info', { headers: hdr() });
            const j = await r.json();
            if (!j.success) { bar.classList.add('hidden'); return; }
            info = j; infoAt = Date.now();
            bar.classList.toggle('hidden', !j.available);
            if (j.available && j.allowed) prefetch();
        } catch (e) { /* offline: keep what is shown */ }
    }

    // download / check the page while the student is still on the home screen, so the click opens it at once
    function prefetch() {
        const key = String(tok());
        if (prefetched === key) return;
        prefetched = key;
        try { if (navigator.connection && navigator.connection.saveData) return; } catch (e) { }
        const go = () => { getCtx().catch(() => { }); ensureFresh().catch(() => { }); };
        if (window.requestIdleCallback) window.requestIdleCallback(go, { timeout: 4000 }); else setTimeout(go, 1500);
    }

    // ---------------------------------------------------------------- the window
    function build() {
        if (overlay) return;
        overlay = document.createElement('div');
        overlay.id = 'mock-overlay';
        overlay.style.cssText = 'position:fixed;inset:0;z-index:9500;background:#f3f6fb;display:none;flex-direction:column';
        overlay.innerHTML =
            '<div style="display:flex;align-items:center;gap:10px;padding:8px 12px;background:#1e3a5f;color:#fff;flex:0 0 auto">' +
            '<button type="button" id="mock-back" style="background:rgba(255,255,255,.16);color:#fff;border:1px solid rgba(255,255,255,.3);border-radius:8px;padding:5px 12px;cursor:pointer;font-size:.9rem">← Back</button>' +
            '<strong style="font-size:.98rem">🧪 Mock Test</strong><span id="mock-status" style="margin-left:auto;font-size:.78rem;opacity:.8"></span></div>' +
            '<div id="mock-body" style="flex:1 1 auto;position:relative;min-height:0">' +
            '<div id="mock-loading" style="position:absolute;inset:0;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:14px;color:#1e3a5f;font-family:inherit;z-index:2;background:#f3f6fb">' +
            '<div style="width:42px;height:42px;border:4px solid #dbe3ee;border-top-color:#1e3a5f;border-radius:50%;animation:spin 1s linear infinite"></div><div>Mock Test उघडत आहे...</div></div>' +
            '<div id="mock-error" style="position:absolute;inset:0;display:none;flex-direction:column;align-items:center;justify-content:center;gap:12px;padding:24px;text-align:center;color:#111;background:#f3f6fb;z-index:3"></div></div>';
        document.body.appendChild(overlay);
        body = overlay.querySelector('#mock-body'); loading = overlay.querySelector('#mock-loading');
        errBox = overlay.querySelector('#mock-error'); statusEl = overlay.querySelector('#mock-status');
        overlay.querySelector('#mock-back').onclick = () => hide(false);
    }

    const visible = () => !!overlay && overlay.style.display !== 'none';
    function flush() { try { if (frame && frame.contentWindow && frame.contentWindow.__mockFlush) frame.contentWindow.__mockFlush(); } catch (e) { } }

    function hide(fromPop) {
        if (!overlay) return;
        flush();
        overlay.style.display = 'none';
        if (!fromPop && history.state && history.state.v === 'mock') { try { history.back(); } catch (e) { } }
    }
    window.addEventListener('popstate', () => { if (visible() && !(history.state && history.state.v === 'mock')) hide(true); });
    window.addEventListener('pagehide', flush);

    function showError(e) {
        loading.style.display = 'none';
        errBox.style.display = 'flex';
        const msg = (e && e.status === 401) ? 'Login पुन्हा करा (session संपले).' : ((e && e.message) || 'Mock Test उघडता आले नाही.');
        errBox.innerHTML = '<div style="font-size:2rem">⚠️</div><div style="max-width:420px"></div>' +
            '<div style="display:flex;gap:8px"><button type="button" class="btn" id="mock-retry">🔄 पुन्हा प्रयत्न करा</button><button type="button" class="btn btn-outline" id="mock-err-back">← Back</button></div>';
        errBox.children[1].textContent = msg;
        errBox.querySelector('#mock-retry').onclick = () => open();
        errBox.querySelector('#mock-err-back').onclick = () => hide(false);
    }

    function mount(c, p) {
        const key = c.uid + ':' + p.version;
        if (frame && frameKey === key) return false;
        destroyFrame();
        window.__MOCK_CTX__ = c;            // read by the page itself (same origin) before it starts
        frame = document.createElement('iframe');
        frame.title = 'Mock Test';
        frame.setAttribute('allow', 'clipboard-write; fullscreen');
        frame.style.cssText = 'border:0;width:100%;height:100%;display:block;background:#f3f6fb';
        frame.addEventListener('load', () => { loading.style.display = 'none'; });
        frame.srcdoc = p.html;
        frameKey = key;
        body.appendChild(frame);
        return true;
    }
    function destroyFrame() {
        if (frame) { try { frame.remove(); } catch (e) { } }
        frame = null; frameKey = '';
    }

    async function open() {
        if (busy) return;
        if (info && info.allowed === false) { alert('Mock Test साठी active subscription आवश्यक आहे.'); return; }
        busy = true;
        try {
            build();
            errBox.style.display = 'none';
            overlay.style.display = 'flex';
            if (!(history.state && history.state.v === 'mock')) { try { history.pushState({ v: 'mock' }, ''); } catch (e) { } }

            // instant path: the window of this account is already alive (closed earlier) -> just show it, check for a new version quietly
            if (frame && ctx && ctxTok === tok() && frameKey.indexOf(ctx.uid + ':') === 0) {
                loading.style.display = 'none';
                fetchPage().then((p) => { if (frameKey !== ctx.uid + ':' + p.version) statusEl.textContent = '🔄 नवीन version आले - Mock Test बंद करून पुन्हा उघडा'; }).catch(() => { });
                return;
            }
            loading.style.display = 'flex';
            const [c, p] = await Promise.all([getCtx(), ensureFresh()]);
            if (frame && frameKey.indexOf(c.uid + ':') === 0 && frameKey !== c.uid + ':' + p.version) destroyFrame();   // a new page version: start fresh
            mount(c, p);
        } catch (e) {
            showError(e);
        } finally { busy = false; }
    }

    // logout / another account: nothing of the old account stays on the screen or in the cache
    function reset() {
        flush();
        destroyFrame();
        if (overlay) overlay.style.display = 'none';
        ctx = null; ctxTok = null; page = null; info = null; prefetched = '';
        try { delete window.__MOCK_CTX__; } catch (e) { window.__MOCK_CTX__ = undefined; }
        try { caches.delete(CACHE); } catch (e) { }
        const bar = document.getElementById('mock-test-bar'); if (bar) bar.classList.add('hidden');
    }

    window.MockTest = { open, refresh, prefetch, reset, close: () => hide(false) };

    // the home screen calls syncExamAdminUI every time it is drawn -> refresh the button there
    const prevSync = window.syncExamAdminUI;
    window.syncExamAdminUI = function () {
        if (typeof prevSync === 'function') prevSync.apply(this, arguments);
        refresh(false);
    };
    const prevLogout = window.logout;
    if (typeof prevLogout === 'function') window.logout = function () { try { reset(); } catch (e) { } return prevLogout.apply(this, arguments); };
    if (tok()) setTimeout(() => refresh(false), 800);
})();
