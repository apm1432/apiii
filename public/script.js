// ====== UI LOGIC ======

// If the server says this login was replaced by a newer login elsewhere, log out automatically.
(function () {
    const origFetch = window.fetch.bind(window);
    let handled = false;
    window.fetch = async function (...args) {
        const res = await origFetch(...args);
        if (res.status === 401 && !handled) {
            try {
                const data = await res.clone().json();
                if (data && (data.code === 'SESSION_EXPIRED' || data.code === 'TOKEN_INVALID')) {
                    handled = true;
                    if (typeof logout === 'function') logout();
                    alert(data.message || 'You were logged out because your account logged in elsewhere.');
                    window.location.reload();
                }
            } catch (e) { /* not JSON */ }
        }
        return res;
    };
    // Check every 30s (and when the tab becomes visible) so the old session is closed quickly
    function ping() {
        const t = localStorage.getItem('jwtToken');
        if (!t || handled) return;
        fetch('/api/auth/session', { headers: { 'Authorization': 'Bearer ' + t } }).catch(() => {});
    }
    setInterval(ping, 30000);
    document.addEventListener('visibilitychange', () => { if (!document.hidden) ping(); });
})();

// State
let token = localStorage.getItem('jwtToken');
let currentUser = JSON.parse(localStorage.getItem('currentUser')) || null; // { email, isSubscribed }
let userAnswers = JSON.parse(localStorage.getItem('mpsc_user_answers')) || {};

// ====== STARRED QUESTIONS (revision) ======
// A student stars questions -> they form a separate "Starred Questions" exam with its OWN answers.
// While that exam is open, `userAnswers` points at the star answers (so every renderer, incl. paper.js, works unchanged);
// the real exam answers wait in mainAnswersBackup and are put back when the student leaves. Real progress is never touched.
let mainAnswersBackup = null;
window.activeStarred = false;
window.starIds = new Set();
window.starAnswers = {};
const STAR_CACHE_KEY = 'mpsc_stars_v1';
const starBusy = new Set();

function isStarred(id) { return window.starIds.has(String(id)); }
function starBtnHtml(id) {
    const on = isStarred(id);
    return `<button class="btn btn-secondary star-btn${on ? ' on' : ''}" data-star="${id}" onclick="toggleStar('${id}')" style="margin-bottom: 15px; margin-right: 10px;">${on ? '★ Starred' : '☆ Star'}</button>`;
}
function origRef(q) { return q && q._origQnum ? ` · मूळ Q${q._origQnum}` : ''; }

// ===== Official answer key =====
// DB fields (auto_exam.py): official_answer_key = image of the official key page, official_answer_key_answers = answer per that key
// ('1'..'4', '1/3', '#'), correct_answer_option = the FINAL answer the site marks as correct, ai_answer_option = the AI's own answer.
const okEsc = (v) => String(v == null ? '' : v).replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
window.officialKeyAnswer = function (q) { return String((q && q.official_answer_key_answers) || '').trim(); };
window.officialKeyImages = function (q) {
    if (!q) return [];
    const raw = [q.official_answer_key, q.answer_key_image_url, ...(Array.isArray(q.answer_key_images) ? q.answer_key_images : [])]
        .filter(x => x && (typeof x === 'object' || String(x).trim()));
    const out = [];
    raw.forEach(r => { const e = (typeof r === 'object' ? encodeURIComponent(JSON.stringify(r)) : r); if (!out.some(x => x.enc === e)) out.push({ enc: e, main: false }); });
    return out;
};
function okOptName(q, a) {
    if (a === '#') return 'रद्द (Cancelled by MPSC)';
    return String(a).split('/').map(n => {
        const i = parseInt(n, 10) - 1;
        const t = (q.options && q.options[i]) || (q.options_eng && q.options_eng[i]) || '';
        const txt = String(t).replace(/\s+/g, ' ').trim().slice(0, 45);
        return 'Option ' + n + (txt ? ' — ' + txt : '');
    }).join('  /  ');
}
// shown inside the explanation (so only after the student has answered)
window.officialKeyHtml = function (q) {
    const off = window.officialKeyAnswer(q);
    const imgs = window.officialKeyImages(q);
    if (!off && !imgs.length) return '';
    const fin = String(q.correct_answer_option || q.final_answer_key || q.answer_key || '').trim();
    const ai = String(q.ai_answer_option || '').trim();
    const differs = !!(off && fin && !off.split('/').includes(fin));
    let h = `<div class="okey-box${differs ? ' okey-diff' : ''}">`;
    if (off && (differs || (fin && off !== fin))) {
        h += `<div class="okey-row">📋 <strong>Official answer key नुसार:</strong> ${okEsc(okOptName(q, off))}</div>`;
        h += `<div class="okey-row">✅ <strong>Final answer key नुसार (website):</strong> ${okEsc(okOptName(q, fin))}</div>`;
        if (differs) h += `<div class="okey-warn">⚠ Official key आणि final answer वेगळे आहेत.</div>`;
    } else if (off) {
        h += `<div class="okey-row">📋 <strong>Official answer key आणि final answer:</strong> ${okEsc(okOptName(q, off))}</div>`;
    }
    if (ai && fin && fin !== '#' && ai !== fin && /^[1-4]$/.test(ai)) {
        h += `<div class="okey-note">ℹ खालील explanation Option ${okEsc(ai)} साठी लिहिलेली असू शकते.</div>`;
    }
    if (imgs.length) {
        h += `<button class="btn btn-secondary okey-btn" onclick="openOfficialKeyImage('${okEsc(q._id)}')">📋 View Official Answer Key${imgs.length > 1 ? ' (' + imgs.length + ' pages)' : ''}</button>`;
    }
    return h + '</div>';
};
function refreshStarButtons() {
    document.querySelectorAll('[data-star]').forEach(b => {
        const on = isStarred(b.dataset.star);
        b.classList.toggle('on', on);
        if (b.classList.contains('star-btn')) b.textContent = on ? '★ Starred' : '☆ Star';
    });
}
function starUserKey() { return (currentUser && currentUser.email) || ''; }
function persistStarCache() {
    try { localStorage.setItem(STAR_CACHE_KEY, JSON.stringify({ u: starUserKey(), ids: [...window.starIds], answers: window.activeStarred ? {} : window.starAnswers })); } catch (e) { }
}
(function initStarCache() {
    try {
        const c = JSON.parse(localStorage.getItem(STAR_CACHE_KEY));
        if (c && c.u === starUserKey() && Array.isArray(c.ids)) { window.starIds = new Set(c.ids); window.starAnswers = c.answers || {}; }
    } catch (e) { }
})();

function exitStarMode() {
    if (!window.activeStarred) return;
    window.activeStarred = false;
    if (mainAnswersBackup) userAnswers = mainAnswersBackup;     // the real answers come back
    mainAnswersBackup = null;
}
// main exam answers coming from the server must never overwrite the star answers that are on screen
function setMainAnswers(obj) { obj = withPending(obj); if (window.activeStarred) mainAnswersBackup = obj; else userAnswers = obj; }
function persistAnswersLocal() { if (!window.activeStarred) localStorage.setItem('mpsc_user_answers', JSON.stringify(userAnswers)); }
// ====== ANSWER OUTBOX (answers can never be lost) ======
// Before: the answer was sent once, "fire and forget". If the request failed (weak signal, server busy, 429/500,
// login of another device) the answer stayed only in this browser, and the next sync with the database
// replaced the browser copy -> the student's progress "went missing".
// Now every answer is first written to a small queue in localStorage and is removed from it ONLY when the server
// confirmed it. The queue is retried (with waiting time) until it is saved: after a network error, when the internet
// comes back, when the tab is opened again and every 15 seconds. The server ignores a repeated answer (first answer wins),
// so retrying is always safe. Answers waiting in the queue are also kept on screen when data arrives from the server.
const OUTBOX_KEY = 'mpsc_answer_outbox';
let outboxBusy = false, outboxTimer = null, outboxFails = 0;
function outboxLoad() { try { const a = JSON.parse(localStorage.getItem(OUTBOX_KEY)); return Array.isArray(a) ? a : []; } catch (e) { return []; } }
function outboxStore(a) { try { localStorage.setItem(OUTBOX_KEY, JSON.stringify(a)); } catch (e) { } }
function outboxUser() { return (currentUser && currentUser.email) || ''; }
function outboxRemove(it) {
    outboxStore(outboxLoad().filter(x => !(x.u === it.u && x.q === it.q && !!x.star === !!it.star)));
}
function outboxSchedule(ms) {
    if (outboxTimer) return;
    outboxTimer = setTimeout(() => { outboxTimer = null; flushOutbox(); }, ms);
}
async function flushOutbox() {
    if (outboxBusy) return;
    const jwt = localStorage.getItem('jwtToken') || token;
    if (!jwt) return;
    const me = outboxUser();
    if (!outboxLoad().some(x => x.u === me)) return;
    outboxBusy = true;
    let failed = false;
    try {
        const list = outboxLoad().filter(x => x.u === me);        // other accounts' answers stay untouched
        for (const it of list) {
            let res;
            try {
                res = await fetch(it.star ? '/api/stars/answer' : '/api/progress/save', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json', 'Authorization': `Bearer ${jwt}` },
                    body: JSON.stringify(it.star ? { questionId: it.q, selectedOption: it.sel } : { questionId: it.q, section: it.section, selectedOption: it.sel })
                });
            } catch (e) { failed = true; break; }                  // no internet: keep everything, try again later
            if (res.ok) { outboxRemove(it); continue; }           // saved
            if (res.status === 400 || res.status === 404) { outboxRemove(it); continue; }   // can never succeed (question removed / not starred)
            failed = true;                                         // 401 / 403 / 429 / 5xx: keep it and try again later
            break;
        }
    } finally {
        outboxBusy = false;
        if (failed) { outboxFails = Math.min(outboxFails + 1, 6); outboxSchedule(Math.min(60000, 2000 * Math.pow(2, outboxFails))); }
        else {
            outboxFails = 0;
            if (outboxLoad().some(x => x.u === me)) outboxSchedule(500);   // new answers arrived while we were sending
        }
    }
}
// answers still waiting for the server must stay visible when the saved progress is read from the database
function withPending(serverAnswers) {
    const out = (serverAnswers && typeof serverAnswers === 'object') ? serverAnswers : {};
    try {
        const me = outboxUser();
        outboxLoad().forEach(it => {
            if (it.star || it.u !== me) return;
            if (out[it.q]) outboxRemove(it);                       // the database already has an answer for it -> nothing to send
            else if (it.local) out[it.q] = it.local;
        });
    } catch (e) { }
    return out;
}
function withPendingStars(serverAnswers) {
    const out = (serverAnswers && typeof serverAnswers === 'object') ? serverAnswers : {};
    try {
        const me = outboxUser();
        outboxLoad().forEach(it => { if (it.star && it.u === me && !out[it.q] && it.local) out[it.q] = it.local; });
    } catch (e) { }
    return out;
}
window.addEventListener('online', () => flushOutbox());
document.addEventListener('visibilitychange', () => { if (document.visibilityState === 'visible') flushOutbox(); });
setInterval(() => { if (outboxLoad().length) flushOutbox(); }, 15000);
setTimeout(() => flushOutbox(), 2500);                             // answers left over from an earlier visit

function sendAnswerToServer(questionId, section, optIndex) {
    const star = !!window.activeStarred;
    const local = userAnswers[questionId] ? Object.assign({}, userAnswers[questionId]) : null;
    const it = { u: outboxUser(), q: String(questionId), section: section || '', sel: optIndex, star, local, t: Date.now() };
    if (!star && section) { window.lastAttemptLocal = { exam: String(section), at: Date.now() }; }   // dashboard: this paper is now the last one worked on
    outboxStore(outboxLoad().filter(x => !(x.u === it.u && x.q === it.q && !!x.star === star)).concat([it]));   // first answer wins: keep one entry
    flushOutbox();
    return Promise.resolve();
}

async function loadStars() {
    if (!token) return;
    try {
        const r = await fetch('/api/stars', { headers: { 'Authorization': `Bearer ${token}` } });
        const d = await r.json();
        if (!d || !d.success) return;
        window.starIds = new Set(d.ids || []);
        if (!window.activeStarred) window.starAnswers = withPendingStars(d.answers || {});
        persistStarCache();
        refreshStarButtons();
        const dash = document.getElementById('dashboard-section');
        if (dash && dash.classList.contains('active') && window.allExamsData) paintDashboard();
    } catch (e) { /* offline: the saved copy stays */ }
}

window.toggleStar = async function (id) {
    id = String(id);
    if (!token || starBusy.has(id)) return false;
    starBusy.add(id);
    const want = !isStarred(id);
    if (want) window.starIds.add(id); else window.starIds.delete(id);      // instant
    refreshStarButtons();
    try {
        const r = await fetch('/api/stars/toggle', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json', 'Authorization': `Bearer ${token}` },
            body: JSON.stringify({ questionId: id, starred: want })
        });
        const d = await r.json().catch(() => null);
        if (r.status === 403) { if (want) window.starIds.delete(id); else window.starIds.add(id); refreshStarButtons(); showSection('payment-section'); return false; }
        if (!d || !d.success) throw new Error((d && d.message) || 'Could not update the star.');
        if (!want) {
            delete window.starAnswers[id];                                 // unstar = gone from the starred exam, with its answer
            if (window.activeStarred) removeFromStarredView(id);
        }
        persistStarCache();
        return true;
    } catch (e) {
        if (want) window.starIds.delete(id); else window.starIds.add(id);   // undo
        refreshStarButtons();
        alert(e.message || 'Could not update the star. Check your internet.');
        return false;
    } finally { starBusy.delete(id); }
};

// the question left the starred exam: remove it, renumber 1..N, keep the filter and the place
function removeFromStarredView(id) {
    const y = window.scrollY;
    const keepIdx = currentQIndex;
    currentQuestions = currentQuestions.filter(q => String(q._id) !== id).map((q, i) => Object.assign(q, { qnum: i + 1 }));
    if (!currentQuestions.length) { alert('No starred questions left.'); toDashboard(); return; }
    const sub = activeSubject, top = activeTopic;
    renderSubjectFilters();                                                // chips of subjects that vanished disappear
    if (sub && currentQuestions.some(q => q.subject === sub)) {
        const sb = [...document.querySelectorAll('#subject-filters .filter-btn')].find(b => b.innerText === sub);
        if (sb) sb.click();
        if (top && currentQuestions.some(q => q.subject === sub && q.topic === top)) {
            const tb = [...document.querySelectorAll('#topic-filters .filter-btn')].find(b => b.innerText === top);
            if (tb) tb.click();
        }
    } else filterQuestions(null, null);
    const list = getFilteredQuestions();
    currentQIndex = Math.min(keepIdx, Math.max(0, list.length - 1));
    if (list.length) renderQuizQuestion(currentQIndex, list);
    window.scrollTo(0, y);
    if (window.paperRefresh) window.paperRefresh();
}

window.openStarred = async function (restoreState) {
    if (window.abortOpenTest) window.abortOpenTest();
    window.showGlobalLoader('Loading starred questions...');
    try {
        const res = await fetch('/api/stars/questions', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json', 'Authorization': `Bearer ${token}` },
            body: '{}'
        });
        const d = await res.json().catch(() => null);
        if (res.status === 403) { showSection('payment-section'); return; }
        if (!d || !d.success) { alert((d && d.message) || 'Could not load the starred questions.'); if (restoreState) toDashboard(); return; }
        if (!d.data.length) {
            window.starIds = new Set(); window.starAnswers = {}; persistStarCache();
            alert('No starred questions yet. Tap ☆ Star on any question.');
            toDashboard();
            return;
        }
        if (!window.activeStarred) mainAnswersBackup = userAnswers;
        window.activeStarred = true;
        window.starAnswers = d.answers || {};
        userAnswers = window.starAnswers;                                    // this attempt has its own answers
        window.starIds = new Set(d.data.map(q => String(q._id)));
        persistStarCache();
        currentQuestions = d.data.map((q, i) => Object.assign({}, q, { _origQnum: q.qnum, qnum: i + 1 }));   // clean 1..N numbering
        window.activeYearExam = null; window.activeSubject = null; window.activeYearExams = null; window.activeScopeLabel = null;
        setTestTitle('⭐ Starred Questions');
        showSection('test-section');
        pushTestHistory();
        showQuestionsOnScreen(restoreState && typeof restoreState === 'object' ? restoreState : null);
    } catch (e) {
        alert('Could not load the starred questions. Please check your internet and try again.');
        if (restoreState) toDashboard();
    } finally { window.hideGlobalLoader(); }
};

window.resetStarProgress = async function () {
    if (!confirm('Reset your attempt of the Starred Questions?\nYour stars stay, and your real exam progress is NOT changed.')) return;
    try {
        const r = await fetch('/api/stars/reset', { method: 'POST', headers: { 'Content-Type': 'application/json', 'Authorization': `Bearer ${token}` }, body: '{}' });
        const d = await r.json();
        if (!d.success) throw new Error();
        window.starAnswers = {};
        persistStarCache();
        paintDashboard();
    } catch (e) { alert('Could not reset. Please try again.'); }
};

// the card on the main page (first card, in every tab and in both dashboard modes)
function appendStarCard(grid) {
    const n = window.starIds.size;
    if (!n) return;
    const att = Object.keys(window.starAnswers || {}).filter(id => window.starIds.has(id)).length;
    const card = document.createElement('div');
    card.className = 'exam-card';
    card.style.position = 'relative';
    card.style.border = '2px solid #f59e0b';
    card.innerHTML = `
        <span style="position:absolute; top:-10px; right:10px; background:#f59e0b; color:#fff; padding:2px 8px; border-radius:12px; font-size:0.75rem; font-weight:bold;">MY REVISION</span>
        <h3>⭐ Starred Questions</h3>
        <p>The questions you starred</p>
        <span class="meta">${n} Total Questions</span>
        <div style="margin-top: 10px; font-size: 0.9rem; color: var(--accent);">Attempted: ${att} / ${n}</div>`;
    if (att > 0) {
        const rb = document.createElement('button');
        rb.className = 'btn btn-outline';
        rb.style.cssText = 'width: 100%; margin-top: 15px; font-size: 0.85rem; padding: 5px; border-color: var(--error); color: var(--error);';
        rb.textContent = 'Reset Progress';
        rb.onclick = (ev) => { ev.stopPropagation(); window.resetStarProgress(); };
        card.appendChild(rb);
    }
    card.onclick = () => window.openStarred();
    grid.appendChild(card);
}


window.saveSession = function() {
    if (document.getElementById('test-section').classList.contains('active')) {
        if (typeof window.activeYearExam !== 'undefined' || typeof window.activeSubject !== 'undefined') {
            const state = {
                yearExam: window.activeYearExam,
                subject: window.activeSubject,
                yearExams: window.activeYearExams || null,
                scopeLabel: window.activeScopeLabel || null,
                qIndex: currentQIndex,
                mode: document.getElementById('quiz-view').style.display !== 'none' ? 'quiz' : 'full',
                scrollPos: window.scrollY,
                starred: !!window.activeStarred
            };
            localStorage.setItem('mpsc_last_session', JSON.stringify(state));
        }
    }
};
window.addEventListener('beforeunload', window.saveSession);

document.addEventListener('DOMContentLoaded', () => {
    // Check Auth State
    if (token) {
        if (currentUser) updateProfileUI();
        
        const sessionStr = localStorage.getItem('mpsc_last_session');
        if (sessionStr) {
            try {
                const state = JSON.parse(sessionStr);
                if (state.starred) {
                    showSection('test-section');
                    loadStars();
                    window.openStarred(state);
                    return;
                }
                if (state.yearExam || state.subject) {
                    showSection('test-section');
                    loadStars();
                    openTest(state.yearExam, state.subject, state, state.yearExams || null);
                    return;
                }
            } catch(e) {}
        }
        
        try { if (history.state && history.state.v === 'test') history.replaceState({ v: 'app' }, ''); } catch (e) { }
        showSection('dashboard-section');
        loadDashboard();
    } else {
        showSection('auth-section');
    }
});

// ====== NAVIGATION: the phone's Back button must walk the app, never leave a blank page ======
// history: [base "app" entry] -> [test entry, pushed when an exam opens] -> [paper entry, pushed by paper mode]
try { history.replaceState({ v: 'app' }, ''); } catch (e) { }

function pushTestHistory() {
    try { if (!history.state || history.state.v !== 'test') history.pushState({ v: 'test' }, ''); } catch (e) { }
}

function toDashboard() {
    showSection('dashboard-section');
    loadDashboard();      // shows what it already has at once, refreshes quietly in the background
}

// the "← Back" buttons call this
window.goDashboard = function (fromPop) {
    if (window.abortOpenTest) window.abortOpenTest();
    if (!fromPop && history.state && history.state.v === 'test') {
        try { history.back(); } catch (e) { }                 // popstate below shows the dashboard
        setTimeout(() => {                                    // some webviews do not fire popstate
            const d = document.getElementById('dashboard-section');
            if (d && !d.classList.contains('active')) toDashboard();
        }, 250);
        return;
    }
    toDashboard();
};

// If, for any reason, no screen is visible (bfcache restore, killed tab, an error) repair it by itself - no refresh needed.
function ensureSection() {
    try {
        const active = document.querySelector('.view-section.active');
        if (!active) {
            if (token) toDashboard(); else showSection('auth-section');
            return;
        }
        if (active.id === 'dashboard-section') {
            const grid = document.getElementById('exam-grid');
            if (grid && !grid.children.length) loadDashboard();
        }
    } catch (e) { console.warn('ensureSection', e); }
}
window.addEventListener('popstate', (e) => {
    const st = e.state;
    const act = document.querySelector('.view-section.active');
    // we landed on the base entry while an exam / payment screen was open -> that is "Back to the dashboard"
    if (token && act && act.id !== 'dashboard-section' && act.id !== 'auth-section' && (!st || st.v === 'app')) window.goDashboard(true);
    setTimeout(ensureSection, 60);
});
window.addEventListener('pageshow', () => ensureSection());
document.addEventListener('visibilitychange', () => { if (!document.hidden) ensureSection(); });

// View Switching (SPA)
function showSection(sectionId) {
    if (sectionId === 'dashboard-section') {
        exitStarMode();
        localStorage.removeItem('mpsc_last_session');
    }
    document.querySelectorAll('.view-section').forEach(sec => sec.classList.remove('active'));
    document.getElementById(sectionId).classList.add('active');
    if (sectionId === 'payment-section' && typeof loadPlans === 'function') loadPlans();   // always show the CURRENT prices
}

// ====== VIEW SWITCHING ======
function switchView(viewId) {
    document.querySelectorAll('.view-mode').forEach(v => v.classList.remove('active'));
    document.getElementById(viewId).classList.add('active');
    window.scrollTo(0, 0);

    const floatingStats = document.getElementById('floating-stats');
    if (viewId === 'dashboard') {
        if (floatingStats) floatingStats.classList.add('hidden');
    }
}
// Mode Switching (Quiz / Full Paper)
function switchMode(mode) {
    const btnQuiz = document.getElementById('btn-quiz');
    const btnFull = document.getElementById('btn-full');
    const quizView = document.getElementById('quiz-view');
    const fullView = document.getElementById('full-view');

    const floatingStats = document.getElementById('floating-stats');
    if (mode === 'quiz') {
        btnQuiz.classList.add('btn-primary');
        btnQuiz.classList.remove('btn-outline');
        btnFull.classList.remove('btn-primary');
        btnFull.classList.add('btn-outline');
        quizView.style.display = 'block';
        fullView.style.display = 'none';
        if (floatingStats) floatingStats.classList.add('hidden');
    } else {
        btnFull.classList.add('btn-primary');
        btnFull.classList.remove('btn-outline');
        btnQuiz.classList.remove('btn-primary');
        btnQuiz.classList.add('btn-outline');
        quizView.style.display = 'none';
        fullView.style.display = 'block';
        if (floatingStats) floatingStats.classList.remove('hidden');
    }
}

// ====== DEVICE IDENTIFICATION ======
let currentDeviceId = localStorage.getItem('mpscpyq_device_id');
if (!currentDeviceId) {
    // Generate a robust UUID for this browser
    currentDeviceId = 'device_' + Math.random().toString(36).substr(2, 9) + '_' + Date.now().toString(36);
    localStorage.setItem('mpscpyq_device_id', currentDeviceId);
}

// ====== AUTHENTICATION ======
function toggleAuth(type) {
    const loginForm = document.getElementById('login-form');
    const registerForm = document.getElementById('register-form');
    const tabs = document.querySelectorAll('.auth-tab');
    const msg = document.getElementById('auth-message');
    msg.innerText = '';

    tabs.forEach(t => t.classList.remove('active'));
    resetRegisterFlow();
    
    if (type === 'login') {
        loginForm.classList.remove('hidden');
        registerForm.classList.add('hidden');
        tabs[0].classList.add('active');
    } else {
        registerForm.classList.remove('hidden');
        loginForm.classList.add('hidden');
        tabs[1].classList.add('active');
    }
}

document.getElementById('login-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const email = document.getElementById('login-email').value;
    const password = document.getElementById('login-password').value;
    const msg = document.getElementById('auth-message');
    msg.innerText = 'Logging in...';
    msg.style.color = 'var(--text-secondary)';

    try {
        const res = await fetch('/api/auth/login', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ email, password, deviceId: currentDeviceId })
        });
        const data = await res.json();
        
        if (data.success) {
            localStorage.setItem('jwtToken', data.token);
            localStorage.setItem('currentUser', JSON.stringify(data.user));
            
            // Pre-cache progress from DB
            try {
                const progRes = await fetch('/api/progress/dashboard', {
                    headers: { 'Authorization': `Bearer ${data.token}` }
                });
                const progData = await progRes.json();
                if (progData.success && progData.data && progData.data.answers) {
                    localStorage.setItem('mpsc_user_answers', JSON.stringify(progData.data.answers));
                    userAnswers = progData.data.answers; // update live cache
                }
            } catch (e) {
                console.warn("Failed to fetch progress on login", e);
            }

            alert('Login successful!');
            window.location.reload();
        } else {
            msg.innerText = data.message || 'Invalid email or password.';
            msg.style.color = 'var(--error)';
        }
    } catch (err) {
        msg.innerText = 'Server error. Try again.';
        msg.style.color = 'var(--error)';
    }
});

// ====== REGISTRATION (Gmail + Email OTP / Telegram verification) ======
let regSession = null;      // { tgToken, tgLink, email }
let regPollTimer = null;
let regResendTimer = null;

function setAuthMsg(text, color) {
    const msg = document.getElementById('auth-message');
    msg.innerText = text || '';
    msg.style.color = color || 'var(--text-secondary)';
}

function stopRegPolling() {
    if (regPollTimer) { clearInterval(regPollTimer); regPollTimer = null; }
}

function resetRegisterFlow() {
    stopRegPolling();
    if (regResendTimer) { clearInterval(regResendTimer); regResendTimer = null; }
    regSession = null;
    const box = document.getElementById('reg-verify-box');
    if (box) box.classList.add('hidden');
    const old = document.getElementById('reg-old-account');
    if (old) old.classList.add('hidden');
}

// "You already have an account from this device" helper (Telegram link + send-to-email)
function showOldAccountBox(data) {
    const box = document.getElementById('reg-old-account');
    if (!data || !data.hasOldAccount) return box.classList.add('hidden');
    const tg = document.getElementById('reg-recover-tg');
    if (data.recoverTgLink) { tg.href = data.recoverTgLink; tg.classList.remove('hidden'); }
    else { tg.classList.add('hidden'); }
    box.classList.remove('hidden');
}

function showRegPanel(which) {
    document.getElementById('register-form').classList.add('hidden');
    document.getElementById('reg-verify-box').classList.remove('hidden');
    document.getElementById('reg-otp-panel').classList.toggle('hidden', which !== 'email');
    document.getElementById('reg-tg-panel').classList.toggle('hidden', which !== 'telegram');
    if (which === 'telegram') {
        document.getElementById('reg-tg-link').href = regSession.tgLink;
        startRegPolling();
    } else {
        stopRegPolling();
        startResendCooldown(60);
    }
}

function startResendCooldown(sec) {
    const btn = document.getElementById('reg-otp-resend-btn');
    if (regResendTimer) clearInterval(regResendTimer);
    let left = sec;
    btn.disabled = true;
    btn.innerText = `Resend OTP (${left}s)`;
    regResendTimer = setInterval(() => {
        left--;
        if (left <= 0) {
            clearInterval(regResendTimer); regResendTimer = null;
            btn.disabled = false; btn.innerText = 'Resend OTP';
        } else {
            btn.innerText = `Resend OTP (${left}s)`;
        }
    }, 1000);
}

function startRegPolling() {
    stopRegPolling();
    const startedAt = Date.now();
    regPollTimer = setInterval(async () => {
        if (!regSession) return stopRegPolling();
        if (Date.now() - startedAt > 15 * 60 * 1000) {
            stopRegPolling();
            return finishRegFlowWithError('Link expire झाली. कृपया पुन्हा Register करा.');
        }
        try {
            const res = await fetch('/api/auth/register/status/' + encodeURIComponent(regSession.tgToken));
            const data = await res.json();
            if (data.status === 'done') {
                finishRegSuccess(data.email || regSession.email);
            } else if (data.status === 'failed') {
                const m = data.reason === 'TG_USED'
                    ? 'या Telegram account वरून आधीच registration झाले आहे.'
                    : 'हा email आधीच registered आहे. कृपया Login करा.';
                finishRegFlowWithError(m);
            } else if (data.status === 'expired') {
                finishRegFlowWithError('Session संपले. कृपया पुन्हा Register करा.');
            }
        } catch (e) { /* network hiccup - keep polling */ }
    }, 3000);
}

function finishRegFlowWithError(text) {
    resetRegisterFlow();
    document.getElementById('register-form').classList.remove('hidden');
    setAuthMsg(text, 'var(--error)');
}

function finishRegSuccess(email) {
    resetRegisterFlow();
    toggleAuth('login');
    document.getElementById('login-email').value = email || '';
    setAuthMsg('Registration successful! 🎉 24 तास सर्व tests free. तुम्ही set केलेल्या password ने Login करा.', 'var(--success)');
}

document.getElementById('register-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    const email = document.getElementById('reg-email').value.trim();
    const password = document.getElementById('reg-password').value;
    const method = (e.submitter && e.submitter.dataset.method) || 'email';

    if (!/^[^@\s]+@gmail\.com$/i.test(email)) {
        return setAuthMsg('फक्त @gmail.com email चालतो.', 'var(--error)');
    }
    if (password.length < 6) {
        return setAuthMsg('Password किमान 6 अक्षरांचा हवा.', 'var(--error)');
    }

    setAuthMsg('Please wait...');
    try {
        const res = await fetch('/api/auth/register/start', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ email, password, method, deviceId: currentDeviceId })
        });
        const data = await res.json();
        showOldAccountBox(data);
        if (!data.success) return setAuthMsg(data.message || 'Registration failed.', 'var(--error)');

        regSession = { tgToken: data.tgToken, tgLink: data.tgLink, email };
        if (data.method === 'telegram') {
            showRegPanel('telegram');
            setAuthMsg(data.smtpFailed ? data.message : '', 'var(--text-secondary)');
        } else {
            document.getElementById('reg-otp-info').innerText = `OTP ${email} वर पाठवला आहे (10 मिनिटे valid).`;
            document.getElementById('reg-otp').value = '';
            showRegPanel('email');
            // repeat registrants must finish Telegram too - hide the "skip to Telegram" shortcut
            document.getElementById('reg-switch-tg').classList.toggle('hidden', !!data.requireBoth);
            setAuthMsg(data.requireBoth ? data.message : '', 'var(--text-secondary)');
        }
    } catch (err) {
        setAuthMsg('Server error. Try again.', 'var(--error)');
    }
});

document.getElementById('reg-otp-verify-btn').addEventListener('click', async () => {
    const otp = document.getElementById('reg-otp').value.trim();
    if (!/^\d{6}$/.test(otp)) return setAuthMsg('6 अंकी OTP टाका.', 'var(--error)');
    setAuthMsg('Verifying...');
    try {
        const res = await fetch('/api/auth/register/verify-otp', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ tgToken: regSession.tgToken, otp })
        });
        const data = await res.json();
        if (data.success && data.next === 'telegram') {
            regSession.tgLink = data.tgLink;
            showRegPanel('telegram');
            return setAuthMsg(data.message, 'var(--success)');
        }
        if (data.success) return finishRegSuccess(data.email);
        if (data.expired) return finishRegFlowWithError(data.message);
        setAuthMsg(data.message || 'Verification failed.', 'var(--error)');
    } catch (err) {
        setAuthMsg('Server error. Try again.', 'var(--error)');
    }
});

document.getElementById('reg-otp-resend-btn').addEventListener('click', async () => {
    if (!regSession) return;
    setAuthMsg('Sending OTP...');
    try {
        const res = await fetch('/api/auth/register/resend-otp', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ tgToken: regSession.tgToken })
        });
        const data = await res.json();
        if (data.success) {
            setAuthMsg(data.message, 'var(--success)');
            startResendCooldown(60);
        } else if (data.smtpFailed && data.tgLink) {
            regSession.tgLink = data.tgLink;
            showRegPanel('telegram');
            setAuthMsg(data.message, 'var(--error)');
        } else if (data.expired) {
            finishRegFlowWithError(data.message);
        } else {
            setAuthMsg(data.message || 'Failed to resend.', 'var(--error)');
        }
    } catch (err) {
        setAuthMsg('Server error. Try again.', 'var(--error)');
    }
});

document.getElementById('reg-switch-tg').addEventListener('click', (e) => {
    e.preventDefault();
    if (regSession && regSession.tgLink) { setAuthMsg(''); showRegPanel('telegram'); }
    else setAuthMsg('Telegram सध्या उपलब्ध नाही.', 'var(--error)');
});

document.getElementById('reg-cancel').addEventListener('click', (e) => {
    e.preventDefault();
    resetRegisterFlow();
    document.getElementById('register-form').classList.remove('hidden');
    setAuthMsg('');
});

function logout() {
    try { if (window.MpscNotes) window.MpscNotes.onLogout(); } catch (e) { } // needs currentUser, so before it is cleared
    token = null;
    currentUser = null;
    localStorage.removeItem('jwtToken');
    localStorage.removeItem('currentUser');
    localStorage.removeItem('activeAiJobId');
    localStorage.removeItem('mpsc_dash_cache_v1');
    localStorage.removeItem('mpsc_stars_v1');
    if (window.QCache) window.QCache.clear();
    if (window.activeAiEventSource) {
        window.activeAiEventSource.close();
        window.activeAiEventSource = null;
    }
    const panel = document.getElementById('ai-live-panel');
    if (panel) panel.style.display = 'none';
    showSection('auth-section');
}

// ====== PROFILE TOGGLE & UPDATE ======
window.syncAdminDownloadButtons = function() {
    const isAdmin = !!(currentUser && currentUser.isAdmin);
    ['btn-download-paper', 'btn-download-paper-dash', 'btn-github'].forEach(id => {
        const el = document.getElementById(id);
        if (el) el.classList.toggle('hidden', !isAdmin);
    });
};

window.updateProfileUI = function() {
    window.syncAdminDownloadButtons();
    if (!currentUser) return;
    try {
        document.getElementById('profile-name').innerText = currentUser.email.split('@')[0];
        document.getElementById('modal-email').innerText = currentUser.email;
        
        if (currentUser.isSubscribed) {
            document.getElementById('modal-sub').innerText = currentUser.subscriptionPlan || "Premium";
            document.getElementById('modal-sub').style.color = "#10b981"; // green
            
            if (currentUser.subscriptionExpiry) {
                const expiryDate = new Date(currentUser.subscriptionExpiry).toLocaleDateString();
                document.getElementById('modal-expiry').innerText = expiryDate;
            } else {
                document.getElementById('modal-expiry').innerText = "Lifetime";
            }
        } else {
            document.getElementById('modal-sub').innerText = "Free (Not Subscribed)";
            document.getElementById('modal-sub').style.color = "var(--text-secondary)";
            document.getElementById('modal-expiry').innerText = "N/A";
        }

        // Hide free trial button if already used
        if (currentUser.hasUsedFreeTrial) {
            const trialContainer = document.getElementById('free-trial-container');
            if (trialContainer) trialContainer.style.display = 'none';
        }

    } catch (e) {
        console.warn("Profile UI elements not found:", e);
    }
}

window.toggleProfileModal = function() {
    const modal = document.getElementById('profile-modal');
    if (modal.style.display === 'flex') {
        modal.style.display = 'none';
        modal.classList.remove('show');
    } else {
        modal.style.display = 'flex';
        void modal.offsetWidth; 
        modal.classList.add('show');
    }
};


window.toggleJumpGrid = function() {
    const grid = document.getElementById('jump-grid-container');
    if (grid.style.display === 'none') {
        grid.style.display = 'block';
    } else {
        grid.style.display = 'none';
    }
};

document.getElementById('reg-recover-email-btn').addEventListener('click', async (e) => {
    const btn = e.currentTarget;
    btn.disabled = true;
    setAuthMsg('Sending...');
    try {
        const res = await fetch('/api/auth/recover/email', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ deviceId: currentDeviceId })
        });
        const data = await res.json();
        setAuthMsg(data.message || (data.success ? 'Sent.' : 'Failed.'), data.success ? 'var(--success)' : 'var(--error)');
    } catch (err) {
        setAuthMsg('Server error. Try again.', 'var(--error)');
    }
    setTimeout(() => { btn.disabled = false; }, 15000);
});

// ====== FORGOT PASSWORD ======
function toggleForgotPasswordModal() {
    const modal = document.getElementById('forgot-password-modal');
    if (modal.classList.contains('show')) {
        modal.classList.remove('show');
        setTimeout(() => modal.style.display = 'none', 300);
    } else {
        modal.style.display = 'flex';
        void modal.offsetWidth; // trigger reflow
        modal.classList.add('show');
        fpShowStep('fp-step-1');
        document.getElementById('fp-message').innerText = '';
    }
    fpStopPolling();
}

// ---- Forgot password via Telegram ----
let fpTgToken = null;
let fpPollTimer = null;
const FP_STEPS = ['fp-step-1', 'fp-step-2', 'fp-tg-form', 'fp-tg-otp', 'fp-tg-link'];

function fpShowStep(id) {
    FP_STEPS.forEach(s => document.getElementById(s).classList.toggle('hidden', s !== id));
}
function fpStopPolling() { if (fpPollTimer) { clearInterval(fpPollTimer); fpPollTimer = null; } }
function fpMsg(text, color) {
    const m = document.getElementById('fp-message');
    m.innerText = text || ''; m.style.color = color || 'var(--text-color)';
}

function fpTgShowForm() {
    const email = document.getElementById('fp-email').value.trim();
    if (!email) return fpMsg('Please enter your email.', 'red');
    fpMsg('');
    fpShowStep('fp-tg-form');
}

function fpTgOpenLink(tgLink) {
    document.getElementById('fp-tg-open').href = tgLink;
    fpShowStep('fp-tg-link');
    fpStopPolling();
    const startedAt = Date.now();
    fpPollTimer = setInterval(async () => {
        if (!fpTgToken || Date.now() - startedAt > 15 * 60 * 1000) {
            fpStopPolling();
            fpShowStep('fp-step-1');
            return fpMsg('Link expire झाली. पुन्हा प्रयत्न करा.', 'red');
        }
        try {
            const res = await fetch('/api/auth/forgot-password/telegram/status/' + encodeURIComponent(fpTgToken));
            const data = await res.json();
            if (data.status === 'done') {
                fpStopPolling();
                fpMsg('Password बदलला! ✅ आता नवीन password ने Login करा.', 'green');
                setTimeout(() => toggleForgotPasswordModal(), 3000);
            } else if (data.status === 'failed') {
                fpStopPolling();
                fpShowStep('fp-step-1');
                fpMsg(data.reason === 'WRONG_TG'
                    ? 'हे account दुसऱ्या Telegram account शी जोडलेले आहे.'
                    : 'हा Telegram account आधीच दुसऱ्या account शी जोडलेला आहे.', 'red');
            } else if (data.status === 'expired') {
                fpStopPolling();
                fpShowStep('fp-step-1');
                fpMsg('Session संपले. पुन्हा प्रयत्न करा.', 'red');
            }
        } catch (e) { /* keep polling */ }
    }, 3000);
}

async function fpTgStart() {
    const email = document.getElementById('fp-email').value.trim();
    const newPassword = document.getElementById('fp-tg-password').value;
    if (newPassword.length < 6) return fpMsg('Password किमान 6 अक्षरांचा हवा.', 'red');
    fpMsg('Please wait...');
    try {
        const res = await fetch('/api/auth/forgot-password/telegram/start', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ email, newPassword })
        });
        const data = await res.json();
        if (!data.success) return fpMsg(data.message || 'Error.', 'red');
        fpTgToken = data.tgToken;
        if (data.needEmailOtp) {
            document.getElementById('fp-tg-otp-input').value = '';
            fpShowStep('fp-tg-otp');
            fpMsg(data.message, 'green');
        } else {
            fpMsg('');
            fpTgOpenLink(data.tgLink);
        }
    } catch (e) { fpMsg('Network error.', 'red'); }
}

async function fpTgVerifyOtp() {
    const otp = document.getElementById('fp-tg-otp-input').value.trim();
    if (!/^\d{6}$/.test(otp)) return fpMsg('6 अंकी OTP टाका.', 'red');
    fpMsg('Verifying...');
    try {
        const res = await fetch('/api/auth/forgot-password/telegram/verify-email', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ tgToken: fpTgToken, otp })
        });
        const data = await res.json();
        if (data.success) { fpMsg(data.message, 'green'); return fpTgOpenLink(data.tgLink); }
        if (data.expired) { fpShowStep('fp-step-1'); }
        fpMsg(data.message || 'Verification failed.', 'red');
    } catch (e) { fpMsg('Network error.', 'red'); }
}

async function requestOtp() {
    const email = document.getElementById('fp-email').value;
    const msg = document.getElementById('fp-message');
    if (!email) { msg.innerText = 'Please enter your email.'; msg.style.color = 'red'; return; }
    
    msg.innerText = 'Sending OTP...'; msg.style.color = 'var(--text-color)';
    try {
        const res = await fetch('/api/auth/forgot-password', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ email })
        });
        const data = await res.json();
        if (data.success) {
            msg.innerText = data.message;
            msg.style.color = 'green';
            document.getElementById('fp-step-1').classList.add('hidden');
            document.getElementById('fp-step-2').classList.remove('hidden');
        } else {
            msg.innerText = data.message || 'Error sending OTP.';
            msg.style.color = 'red';
        }
    } catch (e) {
        msg.innerText = 'Network error.'; msg.style.color = 'red';
    }
}

async function resetPasswordWithOtp() {
    const email = document.getElementById('fp-email').value;
    const otp = document.getElementById('fp-otp').value;
    const newPassword = document.getElementById('fp-new-password').value;
    const msg = document.getElementById('fp-message');
    
    if (!otp || !newPassword) { msg.innerText = 'Please fill all fields.'; msg.style.color = 'red'; return; }
    
    msg.innerText = 'Resetting password...'; msg.style.color = 'var(--text-color)';
    try {
        const res = await fetch('/api/auth/verify-reset-password', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ email, otp, newPassword })
        });
        const data = await res.json();
        if (data.success) {
            msg.innerText = 'Password reset successfully! You can now login.';
            msg.style.color = 'green';
            setTimeout(() => {
                toggleForgotPasswordModal();
            }, 3000);
        } else {
            msg.innerText = data.message || 'Error resetting password.';
            msg.style.color = 'red';
        }
    } catch (e) {
        msg.innerText = 'Network error.'; msg.style.color = 'red';
    }
}

// ====== DASHBOARD ======
// ----- dashboard: stale-while-revalidate (instant on slow internet, never a blank grid) -----
const DASH_CACHE_KEY = 'mpsc_dash_cache_v1';
let dashLoading = null, dashNext = null;

function dashUserKey() { return (currentUser && currentUser.email ? currentUser.email : '') + '|' + (currentUser && currentUser.isAdmin ? 'a' : 'u'); }
function readDashCache() {
    try {
        const c = JSON.parse(localStorage.getItem(DASH_CACHE_KEY));
        if (c && c.u === dashUserKey() && Array.isArray(c.data)) return c;
    } catch (e) { }
    return null;
}
function saveDashCache() {
    try {
        localStorage.setItem(DASH_CACHE_KEY, JSON.stringify({ u: dashUserKey(), at: Date.now(), data: window.allExamsData, groups: window.examGroups || [], progress: window.progressSectionWise || {} }));
    } catch (e) { /* storage full: not important */ }
}
function paintDashboard() {
    renderDashTabs();
    if (window.syncExamAdminUI) window.syncExamAdminUI();
    if (window.dashboardMode === 'subject') renderSubjectGrid(); else renderExamGrid();
}
function dashSkeleton(grid) {
    grid.innerHTML = '<div class="sk-card"></div><div class="sk-card"></div><div class="sk-card"></div><div class="sk-card"></div>';
}

async function loadDashboard() {
    // a load is already running: callers share ONE follow-up load (so a caller that just changed something still gets fresh data)
    if (dashLoading) {
        if (!dashNext) dashNext = dashLoading.then(() => { dashNext = null; return loadDashboard(); });
        return dashNext;
    }
    dashLoading = (async () => {
        loadStars();
        if (window.syncAdminDownloadButtons) window.syncAdminDownloadButtons();
        const grid = document.getElementById('exam-grid');
        if (typeof window.currentExamFilter === 'undefined') window.currentExamFilter = 'all';

        // 1) paint immediately from memory / the last visit - the grid is never emptied while we wait
        if (!window.allExamsData) {
            const c = readDashCache();
            if (c) {
                window.allExamsData = c.data; window.examGroups = c.groups || []; window.progressSectionWise = c.progress || {};
                paintDashboard();
            } else {
                dashSkeleton(grid);
            }
        } else {
            paintDashboard();
        }

        // 2) both requests together; the exam list is painted as soon as IT arrives (progress is added when ready)
        const headers = { 'Authorization': `Bearer ${token}` };
        const progP = fetch('/api/progress/dashboard', { headers }).then(r => r.json()).catch(() => null);
        try {
            const res = await fetch('/api/exams/hierarchy', { headers });
            const data = await res.json();
            if (data.success) {
                window.allExamsData = data.data;
                window.examGroups = data.groups || [];
                if (!window.progressSectionWise) window.progressSectionWise = {};
                paintDashboard();
            } else if (!window.allExamsData) {
                grid.innerHTML = '<p style="color:var(--error);">Failed to load dashboard. <button class="btn" onclick="loadDashboard()">Retry</button></p>';
            }
        } catch (err) {
            if (!window.allExamsData) grid.innerHTML = '<p style="color:var(--error);">No connection. <button class="btn" onclick="loadDashboard()">Retry</button></p>';
        }

        const progData = await progP;
        if (progData && progData.success && progData.data) {
            if (progData.data.sectionWise) window.progressSectionWise = progData.data.sectionWise;
            window.lastByExam = progData.data.lastByExam || {};
            if (progData.data.answers) {
                const merged = withPending(progData.data.answers);      // answers not yet confirmed by the server stay
                try { localStorage.setItem('mpsc_user_answers', JSON.stringify(merged)); } catch (e) { }
                setMainAnswers(merged);
            }
            if (window.allExamsData) paintDashboard();
        }
        if (window.allExamsData) saveDashCache();
    })().finally(() => { dashLoading = null; });
    return dashLoading;
}

// Exam filtering and rendering
const escapeHtmlX = (t) => String(t == null ? '' : t).replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

// Tabs on top of the dashboard: All + one tab per admin-made group (e.g. "MPSC Group A").
// The same tab is used in Exam-Wise AND Subject-Wise mode.
function renderDashTabs() {
    const box = document.getElementById('exam-tabs');
    if (!box) return;
    const groups = window.examGroups || [];
    if (window.currentExamFilter && window.currentExamFilter.startsWith('g:') &&
        !groups.some(g => 'g:' + g._id === window.currentExamFilter)) {
        window.currentExamFilter = 'all'; // the group was deleted
    }
    if (window.currentExamFilter === 'prelims' || window.currentExamFilter === 'mains') window.currentExamFilter = 'all'; // removed tabs
    const cur = window.currentExamFilter || 'all';
    box.innerHTML = '';
    const mk = (key, label) => {
        const b = document.createElement('button');
        b.className = 'btn tab-btn' + (cur === key ? ' active' : '');
        b.style.minWidth = '100px';
        // how many papers are inside this folder/tab (same list the grid shows)
        const n = window.allExamsData ? getTabInfo(key).exams.length : null;
        b.textContent = n === null ? label : `${label} (${n})`;
        b.title = n === null ? label : `${label}: ${n} paper${n === 1 ? '' : 's'}`;
        b.onclick = () => filterExams(key, b);
        box.appendChild(b);
    };
    mk('all', 'All Exams');
    groups.forEach(g => mk('g:' + g._id, g.name));
}

// The papers that belong to the selected tab (+ a label for the cards)
function getTabInfo(filterKey) {
    const filter = filterKey || window.currentExamFilter || 'all';
    let exams = [...(window.allExamsData || [])];
    let label = 'All Exams';
    if (filter.startsWith('g:')) {
        const g = (window.examGroups || []).find(x => 'g:' + x._id === filter);
        if (g) { const set = new Set(g.exams); exams = exams.filter(e => set.has(e._id)); label = g.name; }
    }
    return { exams, label, filter };
}

function filterExams(category, btnElement) {
    window.currentExamFilter = category;

    // Update active tab UI (only the exam tabs, not the Exam-Wise / Subject-Wise switch)
    document.querySelectorAll('#exam-tabs .tab-btn').forEach(btn => btn.classList.remove('active'));
    if (btnElement) btnElement.classList.add('active');

    if (window.dashboardMode === 'subject') renderSubjectGrid(); else renderExamGrid();
}

window.dashboardMode = 'exam';

window.switchDashboardMode = function(mode) {
    window.dashboardMode = mode;
    document.getElementById('mode-exam-btn').classList.remove('active');
    document.getElementById('mode-subject-btn').classList.remove('active');
    document.getElementById('mode-' + mode + '-btn').classList.add('active');

    document.getElementById('exam-tabs').style.display = 'flex'; // tabs work in both modes
    if (mode === 'subject') renderSubjectGrid(); else renderExamGrid();
}

// Subject-Wise: subjects of the selected tab only (hidden papers never count)
function renderSubjectGrid() {
    const grid = document.getElementById('exam-grid');
    if (!grid || !window.allExamsData) return;
    grid.innerHTML = '';
    appendStarCard(grid);

    const { exams, label, filter } = getTabInfo();
    const usable = exams.filter(e => !e.hidden);

    const subjectMap = {};
    usable.forEach(examGroup => {
        (examGroup.exams || []).forEach(ex => {
            if (!subjectMap[ex.subject]) subjectMap[ex.subject] = { count: 0, subject: ex.subject };
            subjectMap[ex.subject].count += ex.count;
        });
    });

    const subjects = Object.values(subjectMap).sort((a, b) => b.count - a.count);
    setExamSummary(subjects.length ? `📚 <b>${escapeHtmlX(label)}</b>: <b>${usable.length}</b> paper${usable.length === 1 ? '' : 's'} &nbsp;·&nbsp; <b>${subjects.length}</b> subject${subjects.length === 1 ? '' : 's'}` : '');

    if (subjects.length === 0) {
        grid.insertAdjacentHTML('beforeend', '<p style="color:var(--text-secondary);">No subjects found.</p>');
        return;
    }

    // "All Exams" = every visible paper (server removes hidden ones); other tabs = exactly that tab's papers
    const examIds = filter === 'all' ? null : usable.map(e => e._id).filter(id => id && id !== 'Passage Comprehension');

    subjects.forEach(sub => {
        const card = document.createElement('div');
        card.className = 'exam-card';
        card.style.position = 'relative';
        card.innerHTML = `
            <h3 title="${escapeHtmlX(sub.subject)}">${escapeHtmlX(sub.subject)}</h3>
            <p>${escapeHtmlX(label)}</p>
            <span class="meta">${sub.count} Total Questions</span>
        `;
        if (sub.subject !== 'All Passages') card.addEventListener('pointerdown', () => window.prefetchExam(null, sub.subject, examIds), { passive: true });
        card.onclick = () => {
            window.activeScopeLabel = label;
            if (sub.subject === 'All Passages') openTest('Passage Comprehension');
            else openTest(null, sub.subject, null, examIds);
        };
        grid.appendChild(card);
    });
}

// "Where am I?" line above the exam cards: how many papers this folder has and how many are done / in progress / not started.
function setExamSummary(html) {
    const grid = document.getElementById('exam-grid');
    if (!grid || !grid.parentNode) return;
    let el = document.getElementById('exam-summary');
    if (!html) { if (el) el.remove(); return; }
    if (!el) { el = document.createElement('div'); el.id = 'exam-summary'; el.className = 'exam-summary'; grid.parentNode.insertBefore(el, grid); }
    el.innerHTML = html;
}
// does this paper have an official answer key?  true / false, or null when the server did not say (old data -> no badge)
function examKeyState(g) {
    if (!g || typeof g.keyed !== 'number') return null;
    return g.keyed > 0;
}

function renderExamGrid() {
    if (window.dashboardMode !== 'exam') return;
    const grid = document.getElementById('exam-grid');
    if (!grid || !window.allExamsData) return;

    grid.innerHTML = '';
    appendStarCard(grid);
    const isAdminUser = !!(currentUser && currentUser.isAdmin);

    const extractYearMain = (str) => {
        const marathiToEnglish = { '०': '0', '१': '1', '२': '2', '३': '3', '४': '4', '५': '5', '६': '6', '७': '7', '८': '8', '९': '9' };
        const engStr = (str || '').replace(/[०-९]/g, m => marathiToEnglish[m]);
        const match = engStr.match(/\b(19\d{2}|20\d{2})\b/);
        return match ? parseInt(match[1], 10) : 0;
    };
    const byYear = (a, b) => {
        const idA = a._id || '', idB = b._id || '';
        const yearA = extractYearMain(idA), yearB = extractYearMain(idB);
        if (yearA !== yearB) return yearB - yearA; // Newest first
        return idA.localeCompare(idB);
    };

    // The first 2 VISIBLE tests are the '2 Free Tests' (same rule as the server)
    const freeTests = [...window.allExamsData].filter(e => !e.hidden).sort(byYear).slice(0, 2).map(e => e._id);

    let exams = getTabInfo().exams.sort(byYear);

    // The paper the student worked on last (inside this tab) goes FIRST and carries a "Last attempted" badge
    const lastMap = Object.assign({}, window.lastByExam || {});
    const loc = window.lastAttemptLocal; if (loc && loc.at > (lastMap[loc.exam] || 0)) lastMap[loc.exam] = loc.at;
    let lastExam = null, lastAt = 0;
    exams.forEach(e => { const t = lastMap[e._id] || 0; if (t > lastAt) { lastAt = t; lastExam = e._id; } });
    if (lastExam) exams = [exams.find(e => e._id === lastExam)].concat(exams.filter(e => e._id !== lastExam));
    const agoText = (t) => { const m = Math.floor((Date.now() - t) / 60000); if (m < 1) return 'just now'; if (m < 60) return m + ' min ago'; const h = Math.floor(m / 60); if (h < 24) return h + ' h ago'; const d = Math.floor(h / 24); return d === 1 ? 'yesterday' : d + ' days ago'; };

    if (exams.length === 0) {
        setExamSummary('');
        grid.insertAdjacentHTML('beforeend', '<p style="color:var(--text-secondary);">No exams found in this category.</p>');
        return;
    }

    // counts for the line above the cards
    let withKey = 0, withoutKey = 0;
    exams.forEach(g => { const k = examKeyState(g); if (k === true) withKey++; else if (k === false) withoutKey++; });
    setExamSummary(`📚 <b>${escapeHtmlX(getTabInfo().label)}</b>: <b>${exams.length}</b> paper${exams.length === 1 ? '' : 's'}` + (lastExam ? ` &nbsp;·&nbsp; 🕘 Last: <b>${escapeHtmlX(lastExam)}</b> (${agoText(lastAt)})` : '') +
        ((withKey + withoutKey) ? ` &nbsp;·&nbsp; 📋 <b>${withKey}</b> answer key available &nbsp;·&nbsp; ⚪ <b>${withoutKey}</b> not available` : ''));

    exams.forEach((yearGroup, examNo) => {
        const yearExam = yearGroup._id;
        const isHidden = !!yearGroup.hidden; // only admins ever receive hidden papers

        const totalQuestions = yearGroup.exams.reduce((sum, exam) => sum + exam.count, 0);
        const stats = window.progressSectionWise[yearExam] || { solved: 0, correct: 0 };
        const isFree = !isHidden && freeTests.includes(yearExam) && currentUser && currentUser.hasUsedFreeTrial;

        const card = document.createElement('div');
        card.className = 'exam-card';
        card.style.position = 'relative';
        if (isFree) card.style.border = '2px solid var(--accent)';
        if (isHidden) { card.style.opacity = '0.6'; card.style.border = '2px dashed #9ca3af'; }
        const isLast = yearExam === lastExam;
        if (isLast) { card.style.border = '2px solid #2563eb'; card.style.boxShadow = '0 0 0 3px rgba(37,99,235,.18)'; }

        const keyState = examKeyState(yearGroup);
        const keyBadge = keyState === null ? '' : (keyState
            ? `<div class="exam-key exam-key-yes" title="${yearGroup.keyed} of ${totalQuestions} questions have the official answer key">📋 Answer key available</div>`
            : `<div class="exam-key exam-key-no" title="The official answer key is not added for this paper yet">Answer key not available</div>`);
        card.innerHTML = `
            <span class="exam-no" title="Paper ${examNo + 1} of ${exams.length}">${examNo + 1}</span>
            ${isFree ? '<span style="position:absolute; top:-10px; right:10px; background:var(--accent); color:#fff; padding:2px 8px; border-radius:12px; font-size:0.75rem; font-weight:bold;">FREE</span>' : ''}
            ${isHidden ? '<span style="position:absolute; top:-10px; right:10px; background:#6b7280; color:#fff; padding:2px 8px; border-radius:12px; font-size:0.75rem; font-weight:bold;">HIDDEN from users</span>' : ''}
            ${isLast ? `<div style="display:inline-block;background:#2563eb;color:#fff;padding:2px 10px;border-radius:12px;font-size:0.75rem;font-weight:bold;margin-bottom:6px" title="The paper you worked on last">🕘 Last attempted · ${agoText(lastAt)}</div>` : ''}
            <h3 title="${escapeHtmlX(yearExam || 'Unknown Exam')}">${escapeHtmlX(yearExam || 'Unknown Exam')}</h3>
            <p>${yearGroup.exams.length} Subjects Included</p>
            <span class="meta">${totalQuestions} Total Questions</span>
            <div style="margin-top: 10px; font-size: 0.9rem; color: var(--accent);">
                Attempted: ${stats.solved} / ${totalQuestions}
            </div>
            ${keyBadge}
        `;

        if (stats.solved > 0) {
            const rb = document.createElement('button');
            rb.className = 'btn btn-outline';
            rb.style.cssText = 'width: 100%; margin-top: 15px; font-size: 0.85rem; padding: 5px; border-color: var(--error); color: var(--error);';
            rb.textContent = 'Reset Progress';
            rb.onclick = (ev) => { ev.stopPropagation(); resetProgress(yearExam); };
            card.appendChild(rb);
        }
        if (isAdminUser && yearExam && yearExam !== 'Passage Comprehension') {
            const hb = document.createElement('button');
            hb.className = 'btn btn-outline';
            hb.style.cssText = 'width: 100%; margin-top: 10px; font-size: 0.85rem; padding: 5px;';
            // Admin gets "Hide / Show" or "Delete permanently" on every paper card (All Exams and groups).
            hb.textContent = isHidden ? '👁 Show / 🗑 Delete…' : '🙈 Hide / 🗑 Delete…';
            hb.onclick = (ev) => { ev.stopPropagation(); if (window.adminExamOptions) window.adminExamOptions(yearExam, isHidden, totalQuestions); };
            card.appendChild(hb);
        }

        const warmUp = () => window.prefetchExam(yearExam);
        card.addEventListener('pointerdown', warmUp, { passive: true });
        card.addEventListener('mouseenter', warmUp);
        card.onclick = () => { window.activeScopeLabel = null; openTest(yearExam); };
        grid.appendChild(card);
    });
}

// Reset Progress Function
async function resetProgress(examId) {
    if (!confirm(`Are you sure you want to reset all your progress for "${examId}"?`)) return;

    try {
        const userToken = localStorage.getItem('jwtToken');
        const res = await fetch('/api/progress/reset', {
            method: 'POST',
            headers: { 
                'Content-Type': 'application/json',
                'Authorization': `Bearer ${userToken}` 
            },
            body: JSON.stringify({ section: examId })
        });
        const data = await res.json();
        
        if (data.success) {
            // Also wipe from local cache
            if (userAnswers) {
                for (const qId in userAnswers) {
                    if (userAnswers[qId].section === examId) {
                        delete userAnswers[qId];
                    }
                }
                localStorage.setItem('mpsc_user_answers', JSON.stringify(userAnswers));
            }
            alert(`Progress for ${examId} has been reset.`);
            loadDashboard(); // Reload UI
        } else {
            alert('Failed to reset progress.');
        }
    } catch (err) {
        alert('Error resetting progress.');
    }
}

// ====== TEST LOGIC ======
let currentQuestions = [];
let currentQIndex = 0;

window.showGlobalLoader = function(text = "Loading...") {
    const loader = document.getElementById('global-loader');
    if (loader) {
        document.getElementById('global-loader-text').innerText = text;
        loader.style.display = 'flex';
    }
}

window.hideGlobalLoader = function() {
    const loader = document.getElementById('global-loader');
    if (loader) loader.style.display = 'none';
}

// ----- exam data: memory + IndexedDB cache (instant re-open), network refresh in the background -----
window.QCache = (function () {
    const DB = 'mpsc_qcache', STORE = 'q', MAX = 24;
    let dbp = null;
    function open() {
        if (dbp) return dbp;
        dbp = new Promise((res, rej) => {
            try {
                const r = indexedDB.open(DB, 1);
                r.onupgradeneeded = () => r.result.createObjectStore(STORE, { keyPath: 'k' });
                r.onsuccess = () => res(r.result);
                r.onerror = () => rej(r.error);
            } catch (e) { rej(e); }
        });
        dbp.catch(() => { dbp = null; });
        return dbp;
    }
    async function get(k) {
        try {
            const db = await open();
            return await new Promise(res => { const q = db.transaction(STORE).objectStore(STORE).get(k); q.onsuccess = () => res(q.result || null); q.onerror = () => res(null); });
        } catch (e) { return null; }
    }
    async function trim(db) {
        try {
            const all = await new Promise(res => { const q = db.transaction(STORE).objectStore(STORE).getAll(); q.onsuccess = () => res(q.result || []); q.onerror = () => res([]); });
            if (all.length <= MAX) return;
            all.sort((a, b) => a.at - b.at);
            const tx = db.transaction(STORE, 'readwrite');
            all.slice(0, all.length - MAX).forEach(x => tx.objectStore(STORE).delete(x.k));
        } catch (e) { }
    }
    async function set(k, text) {
        try {
            const db = await open();
            await new Promise(res => { const tx = db.transaction(STORE, 'readwrite'); tx.objectStore(STORE).put({ k, text, at: Date.now() }); tx.oncomplete = res; tx.onerror = res; tx.onabort = res; });
            trim(db);
        } catch (e) { }
    }
    async function clear() {
        try { const db = await open(); db.transaction(STORE, 'readwrite').objectStore(STORE).clear(); } catch (e) { }
    }
    return { get, set, clear };
})();

const memQ = new Map();            // key -> response text (this visit)
const prefetching = new Map();     // key -> { p, at }  (started when a finger touches an exam card)
let openTestSeq = 0, openTestCtl = null;

function qKey(yearExam, subject, yearExams) {
    return JSON.stringify([(currentUser && currentUser.email) || '', yearExam || '', subject || '', (!yearExam && Array.isArray(yearExams) && yearExams.length) ? yearExams : null]);
}
function qBody(yearExam, subject, yearExams) {
    const b = {};
    if (yearExam) b.year_exam = yearExam;
    if (subject) b.subject = subject;
    if (!yearExam && Array.isArray(yearExams) && yearExams.length) b.year_exams = yearExams;
    return b;
}
function fetchQuestionsNet(body, signal) {
    return fetch('/api/questions', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'Authorization': `Bearer ${token}` },
        body: JSON.stringify(body),
        signal
    }).then(async (res) => {
        const text = await res.text();
        let data = null; try { data = JSON.parse(text); } catch (e) { }
        return { status: res.status, text, data };
    });
}
// a finger / mouse is on an exam card: start loading its questions now, so the tap opens it at once
window.prefetchExam = function (yearExam, subject, yearExams) {
    try {
        if (!token || !currentUser) return;
        const key = qKey(yearExam, subject, yearExams);
        prefetching.forEach((v, k) => { if (Date.now() - v.at > 30000) prefetching.delete(k); });
        const hit = prefetching.get(key);
        if (memQ.has(key) || (hit && Date.now() - hit.at < 30000)) return;
        prefetching.set(key, { at: Date.now(), p: fetchQuestionsNet(qBody(yearExam, subject, yearExams)).catch(() => null) });
    } catch (e) { }
};
window.abortOpenTest = function () {
    openTestSeq++;                                            // any answer still on its way is ignored
    if (openTestCtl) { try { openTestCtl.abort(); } catch (e) { } openTestCtl = null; }
    const m = document.getElementById('main-content'); if (m) m.classList.remove('sk-loading');
};

// cached questions may be used at once only when the user has paid access (the server re-checks in the background)
function mayUseCachedExam() {
    if (!currentUser) return false;
    if (currentUser.isAdmin) return true;
    return !!(currentUser.isSubscribed && (!currentUser.subscriptionExpiry || new Date(currentUser.subscriptionExpiry) > new Date()));
}

function testTitleText(yearExam, subject) {
    const scopeText = window.activeScopeLabel || 'All Exams';
    return yearExam ? `${yearExam}` : `${subject} (${scopeText})`;
}
function setTestTitle(text) {
    if (document.getElementById('test-title')) {
        document.getElementById('test-title').innerText = text;
    } else if (document.getElementById('crumb-year')) {
        document.getElementById('crumb-year').innerText = text;
        if (document.getElementById('crumb-exam')) document.getElementById('crumb-exam').innerText = '';
        if (document.getElementById('crumb-subject')) document.getElementById('crumb-subject').innerText = '';
    }
}

// put the questions on the screen (first time)
function showQuestionsOnScreen(restoreState) {
    renderSubjectFilters();          // resets active subject/topic
    filterQuestions(null, null);     // initially show all
    const m = document.getElementById('main-content'); if (m) m.classList.remove('sk-loading');
    if (restoreState) {
        currentQIndex = restoreState.qIndex || 0;
        renderQuizQuestion(currentQIndex, currentQuestions);
        switchMode(restoreState.mode || 'full');
        if (restoreState.scrollPos) setTimeout(() => window.scrollTo(0, restoreState.scrollPos), 100);
    } else {
        switchMode('full');          // default: Full Paper mode
    }
    // Admin features
    const admin = !!(currentUser && currentUser.isAdmin);
    ['btn-ai-fix-all', 'ai-fab', 'btn-download-paper'].forEach(id => {
        const el = document.getElementById(id);
        if (el) { if (admin) el.classList.remove('hidden'); else el.classList.add('hidden'); }
    });
}

// fresh data arrived while the cached copy was already shown: update quietly, keep the place the student is at
function refreshQuestionsQuietly() {
    try {
        const visible = getFilteredQuestions();
        if (currentQIndex >= visible.length) currentQIndex = Math.max(0, visible.length - 1);
        const quizView = document.getElementById('quiz-view');
        if (quizView && quizView.style.display !== 'none') renderQuizQuestion(currentQIndex, visible);
        else if (typeof renderFullPaper === 'function') renderFullPaper(visible);
        if (typeof updateFloatingStats === 'function') updateFloatingStats(visible);
        if (window.paperRefresh) window.paperRefresh(null, 'images');
    } catch (e) { console.warn('refreshQuestionsQuietly', e); }
}

async function openTest(yearExam, subject = null, restoreState = null, yearExams = null) {
    exitStarMode();
    window.abortOpenTest();
    const mySeq = openTestSeq;
    const ctl = new AbortController();
    openTestCtl = ctl;

    const key = qKey(yearExam, subject, yearExams);
    const lostFocus = () => mySeq !== openTestSeq;          // the student pressed Back / opened something else

    // the exam screen appears at once (title + a light skeleton); the data follows in the background
    window.activeYearExam = yearExam;
    window.activeSubject = subject;
    window.activeYearExams = (!yearExam && Array.isArray(yearExams) && yearExams.length) ? yearExams : null;
    if (restoreState && restoreState.scopeLabel) window.activeScopeLabel = restoreState.scopeLabel;
    if (yearExam) window.activeScopeLabel = null;
    setTestTitle(testTitleText(yearExam, subject));
    const mainEl = document.getElementById('main-content');
    if (mainEl) mainEl.classList.add('sk-loading');
    showSection('test-section');
    pushTestHistory();

    // 1) instant: this visit's memory, or the copy saved on this phone
    let shownText = null;
    if (mayUseCachedExam()) {
        let text = memQ.get(key);
        if (!text) { const c = await QCache.get(key); text = c && c.text; }
        if (lostFocus()) return;
        if (text) {
            try {
                const d = JSON.parse(text);
                if (d && d.success && Array.isArray(d.data) && d.data.length) {
                    currentQuestions = d.data;
                    showQuestionsOnScreen(restoreState);
                    shownText = text;
                }
            } catch (e) { /* damaged copy: ignore, the network answer follows */ }
        }
    }

    // 2) the network (an answer already on its way from a touch-start is reused)
    try {
        const pre = prefetching.get(key); prefetching.delete(key);
        let net = (pre && Date.now() - pre.at < 30000) ? await pre.p : null;
        if (!net) net = await fetchQuestionsNet(qBody(yearExam, subject, yearExams), ctl.signal);
        if (lostFocus()) return;
        const { status, text, data } = net;

        if (data && !data.success && (data.code === 'EXAM_HIDDEN')) {
            // the admin hid this paper: it no longer exists for students
            localStorage.removeItem('mpsc_last_session'); memQ.delete(key);
            alert(data.message || 'This exam is not available right now.');
            window.goDashboard();
            return;
        }
        if (status === 403 || (data && !data.success && data.message && data.message.includes('Subscription'))) {
            memQ.delete(key);
            window.abortOpenTest();
            showSection('payment-section');
            return;
        }
        if (!data || !data.success) {
            if (shownText) return;                              // keep showing the saved copy (e.g. weak signal)
            alert((data && data.message) || 'Error fetching questions.');
            window.goDashboard();
            return;
        }
        if (!Array.isArray(data.data) || data.data.length === 0) {
            alert('No questions found for this selection.');
            window.goDashboard();
            return;
        }

        memQ.set(key, text);
        if (mayUseCachedExam()) QCache.set(key, text);

        if (shownText === null) {
            currentQuestions = data.data;
            showQuestionsOnScreen(restoreState);
        } else if (text !== shownText) {
            currentQuestions = data.data;                       // something changed on the server (e.g. an AI fix)
            refreshQuestionsQuietly();
        }
    } catch (err) {
        if (err && err.name === 'AbortError') return;
        if (lostFocus()) return;
        if (shownText === null) {
            alert('Could not load the questions. Please check your internet and try again.');
            window.goDashboard();
        }
    } finally {
        if (!lostFocus()) { if (openTestCtl === ctl) openTestCtl = null; }
    }
}

function renderQuizQuestion(index, questions = currentQuestions) {
    const qContainer = document.getElementById('quiz-question-container');
    const q = questions[index];
    if (!q) return;

    let html = `
        <div class="q-header">
            <span class="q-num">Question ${q.qnum || index + 1}</span>
            ${q.is_ai_fixed ? `<span title="Corrected by AI" style="margin-left:8px;font-size:.72rem;color:#059669;padding:2px 8px;background:#d1fae5;border-radius:12px;font-weight:600;">✨ AI Fixed</span>` : ''}
            <span style="float: right; font-size: 0.85rem; color: var(--text-secondary); text-align: right;">
                ${q.official_exam_name || ''}${origRef(q)} <br>
                ${q.exam_date ? `(${q.exam_date})` : ''}
            </span>
        </div>
        ${q.is_ai_fixed ? `<div style="margin-top: 5px; margin-bottom: 10px;"><span style="font-size: 0.75rem; color: #059669; padding: 4px 8px; background: #d1fae5; border-radius: 12px; font-weight: 500;">✨ Corrected by AI${q.ai_fixed_at ? ' on ' + new Date(q.ai_fixed_at).toLocaleString('en-IN', {day:'numeric', month:'short', year:'numeric', hour:'2-digit', minute:'2-digit', hour12:true}) : ''}</span></div>` : ''}
        <div class="q-text" style="clear: both; padding-top: 10px;">`;
        
        // Handle Passages
        if (q.passage_text && q.passage_text !== "null") {
            html += `<div style="margin-bottom: 20px; padding: 15px; background: #f0f4ff; border-radius: 8px; border-left: 4px solid #2563eb; font-size: 0.95rem; line-height: 1.8; color: #1f2937; max-height: 400px; overflow-y: auto;"><strong style="color: #2563eb;">📖 उतारा (Passage):</strong><br><br>${q.passage_text.replace(/\n/g, '<br>')}</div>`;
        } else if (q.passage_marathi && q.passage_marathi !== "null") {
            html += `<div style="margin-bottom: 20px; padding: 15px; background: #f0f4ff; border-radius: 8px; border-left: 4px solid #2563eb; font-size: 0.95rem; line-height: 1.8; color: #1f2937; max-height: 400px; overflow-y: auto;"><strong style="color: #2563eb;">📖 उतारा (Passage):</strong><br><br>${q.passage_marathi.replace(/\n/g, '<br>')}</div>`;
        }
        
        if (q.passage_english && q.passage_english !== "null") {
            html += `<div style="margin-bottom: 20px; padding: 15px; background: #f0fdf4; border-radius: 8px; border-left: 4px solid #10b981; font-size: 0.95rem; line-height: 1.8; color: #1f2937; max-height: 400px; overflow-y: auto;"><strong style="color: #10b981;">📖 Passage (English):</strong><br><br>${q.passage_english.replace(/\n/g, '<br>')}</div>`;
        }
        
        if (q.has_diagram_or_passage && (!q.passage_marathi || q.passage_marathi === "null") && (!q.passage_english || q.passage_english === "null") && (!q.passage_text || q.passage_text === "null")) {
            html += `<div style="margin-bottom: 20px; padding: 15px; background: #fffbeb; border-radius: 8px; border-left: 4px solid #f59e0b; font-size: 0.95rem; color: #92400e;">
                <strong>Note:</strong> This question contains a diagram. Please click "View Original Image" below to see it.
                ${q.diagram_description ? `<br><br><strong>Diagram Description:</strong> ${q.diagram_description}` : ''}
            </div>`;
        }

        html += `<h4>Q${q.qnum || index + 1}. ${q.text ? q.text.replace(/\n/g, '<br>') : ''}</h4>
            ${q.text_eng ? `<p style="${q.text ? 'color: var(--text-secondary); margin-top: 10px;' : ''}">${q.text_eng.replace(/\n/g, '<br>')}</p>` : ''}
            ${!q.text && !q.text_eng ? '<p>No text available</p>' : ''}
        </div>
    `;

    if (q.original_image_url) {
        const nImg = 1 + ((q.extra_images || []).length);
        html += `<button class="btn btn-secondary" style="margin-bottom: 15px; margin-right: 10px;" onclick="openQuestionImages('${q._id}')">👁 View Original Image${nImg > 1 ? ' (' + nImg + ' pages)' : ''}</button>`;
    }

    html += starBtnHtml(q._id);
    html += `<button class="btn btn-secondary" style="margin-bottom: 15px; margin-right: 10px;" onclick="openQuestionChat('${q._id}', '${q.qnum || index + 1}', ${!!q.original_image_url})">🤖 Ask AI</button>`;

    if (currentUser && currentUser.isAdmin) {
        html += `<button class="btn btn-secondary" style="margin-bottom: 15px; margin-right: 10px;" onclick="openImageEditor('${q._id}')">🖼 Set Image</button>`;
        html += `<button class="btn" id="btn-fix-${q._id}" style="margin-bottom: 15px; background: #8b5cf6; color: #fff;" onclick="fixQuestion('${q._id}')">🤖 AI Fix</button>`;
    }

    html += `<div class="options">`;
    const options = q.options && q.options.length > 0 ? q.options : [];
    const optionsEng = q.options_eng && q.options_eng.length > 0 ? q.options_eng : [];
    const maxLen = Math.max(options.length, optionsEng.length);
    const correctOptIndex = parseInt(q.correct_answer_option || q.final_answer_key || q.answer_key) - 1;

    for (let oIdx = 0; oIdx < maxLen; oIdx++) {
        const isCorrect = oIdx === correctOptIndex;
        const opt = options[oIdx] ? options[oIdx] : '';
        const optEng = optionsEng[oIdx] ? optionsEng[oIdx] : '';
        
        let optHtml = opt;
        if (opt && optEng) optHtml += `<br><small style="color: var(--text-secondary);">${optEng}</small>`;
        else if (optEng) optHtml += optEng;
        
        const answered = userAnswers[q._id];
        let extraClass = '';
        let onClickHtml = `onclick="selectOption(this, '${q._id}', 'quiz', ${index}, ${oIdx})"`;
        if (answered) {
            onClickHtml = ''; // disable click
            const correctStr = String(q.correct_answer_option || q.final_answer_key || q.answer_key).trim();
            if (correctStr === "#") {
                if (answered.selected === oIdx) {
                    extraClass = 'wrong';
                    optHtml += ' <span style="font-weight:bold; color:#f59e0b;">(Cancelled by MPSC)</span>';
                }
            } else {
                const correctOptIndex = parseInt(correctStr) - 1;
                const isActuallyCorrect = (oIdx === correctOptIndex);
                if (isActuallyCorrect) {
                    extraClass = 'correct';
                } else if (answered.selected === oIdx) {
                    extraClass = 'wrong';
                }
            }
        }
        
        html += `<div class="option ${extraClass}" ${onClickHtml}>${optHtml}</div>`;
    }
    html += `</div>`;
    
    // Construct Options Explanation HTML if available
    let optsExplHtml = '';
    if (q.options_explanation && q.options_explanation.length > 0) {
        optsExplHtml = `<div style="margin-top: 15px; padding-top: 15px; border-top: 1px dashed var(--border-color);">
            <strong>Options Breakdown:</strong>
            <ul style="margin-top: 10px; padding-left: 20px; font-size: 0.9rem; color: var(--text-secondary);">
                ${q.options_explanation.map(exp => `<li style="margin-bottom: 8px;">${exp.replace(/\n/g, '<br>')}</li>`).join('')}
            </ul>
        </div>`;
    }

    html += `
        <div id="explanation-quiz-${q._id}" class="explanation ${userAnswers[q._id] ? '' : 'hidden'}">
            ${officialKeyHtml(q)}<strong>Explanation:</strong> ${q.toppers_explanation_marathi ? q.toppers_explanation_marathi.replace(/\n/g, '<br>') : 'No explanation available.'}
            ${optsExplHtml}
        </div>
    `;

    qContainer.innerHTML = html;
    document.getElementById('quiz-progress-text').innerText = `${index + 1} / ${questions.length}`;
    updateFloatingStats(questions);
}

// ====== FILTER LOGIC ======
let activeSubject = null;
let activeTopic = null;

// Questions currently visible (after subject/topic filter) - single source of truth
function getFilteredQuestions() {
    let list = currentQuestions;
    if (activeSubject) list = list.filter(q => q.subject === activeSubject);
    if (activeTopic) list = list.filter(q => q.topic === activeTopic);
    return list;
}

// "Fix Complete Paper" button shows exactly what it will fix
function updateFixAllButton() {
    const btn = document.getElementById('btn-ai-fix-all');
    if (!btn || btn.disabled) return;
    const n = getFilteredQuestions().length;
    if (activeTopic) btn.innerText = `🤖 Fix Topic (${n})`;
    else if (activeSubject) btn.innerText = `🤖 Fix Subject (${n})`;
    else btn.innerText = `🤖 Fix Complete Paper (${n})`;
}

function renderSubjectFilters() {
    activeSubject = null;
    activeTopic = null;
    const subjectContainer = document.getElementById('subject-filters');
    const topicContainer = document.getElementById('topic-filters');
    if (!subjectContainer) return;
    subjectContainer.innerHTML = '';
    topicContainer.innerHTML = '';
    topicContainer.classList.add('hidden'); // Hide topics initially

    // Extract unique subjects
    const subjects = [...new Set(currentQuestions.map(q => q.subject).filter(Boolean))];
    
    // Add "All Subjects" button
    const btnAll = document.createElement('button');
    btnAll.className = 'filter-btn active';
    btnAll.innerText = 'All Subjects';
    btnAll.onclick = () => {
        document.querySelectorAll('#subject-filters .filter-btn').forEach(b => b.classList.remove('active'));
        btnAll.classList.add('active');
        activeSubject = null;
        activeTopic = null;
        topicContainer.classList.add('hidden');
        filterQuestions(null, null);
    };
    subjectContainer.appendChild(btnAll);

    // Add specific subjects
    subjects.forEach(sub => {
        const btn = document.createElement('button');
        btn.className = 'filter-btn';
        btn.innerText = sub;
        btn.onclick = () => {
            document.querySelectorAll('#subject-filters .filter-btn').forEach(b => b.classList.remove('active'));
            btn.classList.add('active');
            activeSubject = sub;
            activeTopic = null;
            renderTopicFilters(sub);
            filterQuestions(sub, null);
        };
        subjectContainer.appendChild(btn);
    });
}

function renderTopicFilters(subject) {
    const topicContainer = document.getElementById('topic-filters');
    if (!topicContainer) return;
    topicContainer.innerHTML = '';
    topicContainer.classList.remove('hidden');

    const topics = [...new Set(currentQuestions.filter(q => q.subject === subject).map(q => q.topic).filter(Boolean))];
    
    if (topics.length === 0) {
        topicContainer.classList.add('hidden');
        return;
    }

    const btnAll = document.createElement('button');
    btnAll.className = 'filter-btn active';
    btnAll.innerText = 'All Topics';
    btnAll.onclick = () => {
        document.querySelectorAll('#topic-filters .filter-btn').forEach(b => b.classList.remove('active'));
        btnAll.classList.add('active');
        activeTopic = null;
        filterQuestions(activeSubject, null);
    };
    topicContainer.appendChild(btnAll);

    topics.forEach(top => {
        const btn = document.createElement('button');
        btn.className = 'filter-btn';
        btn.innerText = top;
        btn.onclick = () => {
            document.querySelectorAll('#topic-filters .filter-btn').forEach(b => b.classList.remove('active'));
            btn.classList.add('active');
            activeTopic = top;
            filterQuestions(activeSubject, top);
        };
        topicContainer.appendChild(btn);
    });
}

function filterQuestions(subject, topic) {
    activeSubject = subject || null;
    activeTopic = topic || null;
    const filtered = getFilteredQuestions();
    updateFixAllButton();

    renderFullPaper(filtered);
    
    // For Quiz mode, reset index
    if (filtered.length > 0) {
        currentQIndex = 0;
        renderQuizQuestion(currentQIndex, filtered);
    } else {
        document.getElementById('quiz-question-container').innerHTML = '<p style="padding: 20px;">No questions found for this filter.</p>';
        document.getElementById('quiz-progress-text').innerText = '0 / 0';
        updateFloatingStats(filtered);
    }
}

// ====== RENDER FULL PAPER ======
function buildFullQuestionEl(q, idx) {
        // Build list item
        const qDiv = document.createElement('div');
        qDiv.className = 'question-item glass-panel';
        qDiv.style.padding = '15px';
        qDiv.style.marginBottom = '15px';
        qDiv.style.borderRadius = 'var(--radius-lg)';
        qDiv.id = `full-q-${idx}`;

        let html = `
            <div style="font-size: 0.85rem; color: var(--text-secondary); text-align: right; margin-bottom: 10px; border-bottom: 1px solid var(--border-color); padding-bottom: 5px; display: flex; justify-content: space-between; align-items: center;">
                <div style="text-align: left;">
                    ${q.is_ai_fixed ? `<span style="font-size: 0.75rem; color: #059669; padding: 4px 8px; background: #d1fae5; border-radius: 12px; font-weight: 500;">✨ Corrected by AI${q.ai_fixed_at ? ' on ' + new Date(q.ai_fixed_at).toLocaleString('en-IN', {day:'numeric', month:'short', year:'numeric', hour:'2-digit', minute:'2-digit', hour12:true}) : ''}</span>` : ''}
                </div>
                <div>
                    ${q.official_exam_name || ''} ${q.exam_date ? `(${q.exam_date})` : ''}${origRef(q)}
                </div>
            </div>
        `;
        // Handle Passages
        if (q.passage_text && q.passage_text !== "null") {
            html += `<div style="margin-bottom: 20px; padding: 15px; background: #f0f4ff; border-radius: 8px; border-left: 4px solid #2563eb; font-size: 0.95rem; line-height: 1.8; color: #1f2937; max-height: 400px; overflow-y: auto;"><strong style="color: #2563eb;">📖 उतारा (Passage):</strong><br><br>${q.passage_text.replace(/\n/g, '<br>')}</div>`;
        } else if (q.passage_marathi && q.passage_marathi !== "null") {
            html += `<div style="margin-bottom: 20px; padding: 15px; background: #f0f4ff; border-radius: 8px; border-left: 4px solid #2563eb; font-size: 0.95rem; line-height: 1.8; color: #1f2937; max-height: 400px; overflow-y: auto;"><strong style="color: #2563eb;">📖 उतारा (Passage):</strong><br><br>${q.passage_marathi.replace(/\n/g, '<br>')}</div>`;
        }
        
        if (q.passage_english && q.passage_english !== "null") {
            html += `<div style="margin-bottom: 20px; padding: 15px; background: #f0fdf4; border-radius: 8px; border-left: 4px solid #10b981; font-size: 0.95rem; line-height: 1.8; color: #1f2937; max-height: 400px; overflow-y: auto;"><strong style="color: #10b981;">📖 Passage (English):</strong><br><br>${q.passage_english.replace(/\n/g, '<br>')}</div>`;
        }
        
        if (q.has_diagram_or_passage && (!q.passage_marathi || q.passage_marathi === "null") && (!q.passage_english || q.passage_english === "null") && (!q.passage_text || q.passage_text === "null")) {
            html += `<div style="margin-bottom: 20px; padding: 15px; background: #fffbeb; border-radius: 8px; border-left: 4px solid #f59e0b; font-size: 0.95rem; color: #92400e;">
                <strong>Note:</strong> This question contains a diagram. Please click "View Original Image" below to see it.
                ${q.diagram_description ? `<br><br><strong>Diagram Description:</strong> ${q.diagram_description}` : ''}
            </div>`;
        }

        html += `<h4>${q.qnum || idx + 1}. ${q.text ? q.text.replace(/\n/g, '<br>') : ''}</h4>
                 ${q.text_eng ? `<p style="color: var(--text-secondary); margin-bottom: 20px;">${q.text_eng.replace(/\n/g, '<br>')}</p>` : ''}`;
        if (!q.text && !q.text_eng) html += `<p>No text available</p>`;
        
        if (q.original_image_url) {
            const nImg = 1 + ((q.extra_images || []).length);
            html += `<button class="btn btn-secondary" style="margin-bottom: 15px; margin-right: 10px;" onclick="openQuestionImages('${q._id}')">👁 View Original Image${nImg > 1 ? ' (' + nImg + ' pages)' : ''}</button>`;
        }
        
        html += starBtnHtml(q._id);
        html += `<button class="btn btn-secondary" style="margin-bottom: 15px; margin-right: 10px;" onclick="openQuestionChat('${q._id}', '${q.qnum || idx + 1}', ${!!q.original_image_url})">🤖 Ask AI</button>`;
        
        if (currentUser && currentUser.isAdmin) {
            html += `<button class="btn btn-secondary" style="margin-bottom: 15px; margin-right: 10px;" onclick="openImageEditor('${q._id}')">🖼 Set Image</button>`;
            html += `<button class="btn" id="btn-fix-full-${q._id}" style="margin-bottom: 15px; background: #8b5cf6; color: #fff;" onclick="fixQuestion('${q._id}', 'full')">🤖 AI Fix</button>`;
        }
        
        html += `<div class="options">`;
        const options = q.options && q.options.length > 0 ? q.options : [];
        const optionsEng = q.options_eng && q.options_eng.length > 0 ? q.options_eng : [];
        const maxLen = Math.max(options.length, optionsEng.length);
        const correctOptIndex = parseInt(q.correct_answer_option || q.final_answer_key || q.answer_key) - 1;

        for (let oIdx = 0; oIdx < maxLen; oIdx++) {
            const isCorrect = oIdx === correctOptIndex;
            const opt = options[oIdx] ? options[oIdx] : '';
            const optEng = optionsEng[oIdx] ? optionsEng[oIdx] : '';
            
            let optHtml = opt;
            if (opt && optEng) optHtml += `<br><small style="color: var(--text-secondary);">${optEng}</small>`;
            else if (optEng) optHtml += optEng;
            
            // Check if user already answered this
            const answered = userAnswers[q._id];
            let extraClass = '';
            let onClickHtml = `onclick="selectOption(this, '${q._id}', 'full', ${idx}, ${oIdx})"`;
            if (answered) {
                onClickHtml = ''; // disable click
                const correctStr = String(q.correct_answer_option || q.final_answer_key || q.answer_key).trim();
                if (correctStr === "#") {
                    if (answered.selected === oIdx) {
                        extraClass = 'wrong';
                        optHtml += ' <span style="font-weight:bold; color:#f59e0b;">(Cancelled by MPSC)</span>';
                    }
                } else {
                    const correctOptIndex = parseInt(correctStr) - 1;
                    const isActuallyCorrect = (oIdx === correctOptIndex);
                    if (isActuallyCorrect) {
                        extraClass = 'correct';
                    } else if (answered.selected === oIdx) {
                        extraClass = 'wrong';
                    }
                }
            }

            html += `<div class="option ${extraClass}" ${onClickHtml}>${optHtml}</div>`;
        }
        
        html += `</div>`;
        
        // Construct Options Explanation HTML if available
        let optsExplHtml = '';
        if (q.options_explanation && q.options_explanation.length > 0) {
            optsExplHtml = `<div style="margin-top: 15px; padding-top: 15px; border-top: 1px dashed var(--border-color);">
                <strong>Options Breakdown:</strong>
                <ul style="margin-top: 10px; padding-left: 20px; font-size: 0.9rem; color: var(--text-secondary);">
                    ${q.options_explanation.map(exp => `<li style="margin-bottom: 8px;">${exp.replace(/\n/g, '<br>')}</li>`).join('')}
                </ul>
            </div>`;
        }

        const showExpl = userAnswers[q._id] ? '' : 'hidden';
        html += `
            <div id="explanation-full-${q._id}" class="explanation ${showExpl}">
                ${officialKeyHtml(q)}<strong>Explanation:</strong> ${q.toppers_explanation_marathi ? q.toppers_explanation_marathi.replace(/\n/g, '<br>') : 'No explanation available.'}
                ${optsExplHtml}
            </div>
        `;
        qDiv.innerHTML = html;
        qDiv.dataset.qid = String(q._id);
        qDiv.dataset.sig = questionSig(q, idx);        // lets renderFullPaper redraw ONLY the questions that really changed
        return qDiv;
}

// everything that decides how one question of the Full Paper looks
function questionSig(q, idx) {
    try { return JSON.stringify([idx, q, userAnswers[q._id] || null, !!(currentUser && currentUser.isAdmin)]); }
    catch (e) { return 'x' + Math.random(); }
}

function gridBtnStyle(q) {
    const a = userAnswers[q._id];
    if (!a) return '';
    if (a.isCancelled) return 'background: #f59e0b; color: white; border-color: transparent;';
    return a.isCorrect ? 'background: #10b981; color: white; border-color: transparent;' : 'background: #ef4444; color: white; border-color: transparent;';
}

// Question Palette badge: 📋 on every question number that has an official answer key (official answer and/or key image).
// Done with a data attribute (+ CSS ::after) so it survives the style/class updates of the palette buttons.
function okeyInfo(q) {
    const off = window.officialKeyAnswer ? window.officialKeyAnswer(q) : '';
    const imgs = window.officialKeyImages ? window.officialKeyImages(q).length : 0;
    return { off, imgs, has: !!(off || imgs) };
}
function okeyTitle(q) {
    const i = okeyInfo(q);
    if (!i.has) return '';
    const parts = [];
    if (i.off) parts.push(i.off === '#' ? 'official: cancelled (#)' : 'official answer: option ' + i.off);
    if (i.imgs) parts.push('key image');
    return '📋 Official answer key available (' + parts.join(' + ') + ')';
}
function applyOkeyBadge(gb, q) {
    if (!gb) return;
    const t = okeyTitle(q);
    if (t) { gb.setAttribute('data-okey', '1'); gb.title = t; }
    else { gb.removeAttribute('data-okey'); gb.removeAttribute('title'); }
}
function syncOkeyLegend(questions) {
    const grid = document.getElementById('jump-grid');
    if (!grid) return;
    let lg = document.getElementById('okey-legend');
    const n = (questions || []).filter(q => okeyInfo(q).has).length;
    if (!n) { if (lg) lg.remove(); return; }
    if (!lg) { lg = document.createElement('div'); lg.id = 'okey-legend'; lg.className = 'okey-legend'; grid.insertAdjacentElement('afterend', lg); }   // sibling: #jump-grid is itself a CSS grid
    lg.textContent = '📋 = Official answer key available (' + n + ')';
}

// Re-draw ONLY one question of the Full Paper (used after AI Fix) - no full re-render, no lag
function refreshFullQuestion(qId) {
    const visible = getFilteredQuestions();
    const idx = visible.findIndex(q => q._id === qId);
    if (idx < 0) return;
    const old = document.getElementById(`full-q-${idx}`);
    if (old) {
        const r0 = old.getBoundingClientRect();
        const fresh = buildFullQuestionEl(visible[idx], idx);
        old.replaceWith(fresh);
        // the changed question is ABOVE what the student is reading: its new height must not push the page
        if (r0.bottom < scrollerTop(getScroller(fresh))) {
            const dh = fresh.getBoundingClientRect().height - r0.height;
            if (dh) scrollerBy(getScroller(fresh), dh);
        }
    }
    const gb = document.getElementById(`grid-btn-${idx}`);
    if (gb) {
        const st = gridBtnStyle(visible[idx]);
        gb.style.cssText = st;
        if (st) gb.classList.remove('btn-outline'); else gb.classList.add('btn-outline');
        applyOkeyBadge(gb, visible[idx]);
    }
    updateFloatingStats(visible);
}

// Question Palette -> go to the question at ONCE (first tap).
// Why it needed 3-4 taps before: scrollIntoView({behavior:'smooth'}) started the animation towards a position computed while the
// questions below were still "unrendered" (content-visibility:auto uses a 420px guess per question). While scrolling, the real
// heights appeared, the target moved and the animation ended in the wrong place. On mobile the sticky palette also covered the top.
// Now: jump instantly, keep the question's top just below the sticky palette, and re-correct for a few frames while the
// layout settles.
// The page does NOT scroll in the window (body is overflow:hidden). The scrolling box is .view-section or .questions-list
// depending on screen size, so we look for the nearest scrollable parent of the question instead of using window.scrollTo.
function getScroller(el) {
    for (let p = el && el.parentElement; p && p !== document.body; p = p.parentElement) {
        const oy = getComputedStyle(p).overflowY;
        if ((oy === 'auto' || oy === 'scroll') && p.scrollHeight > p.clientHeight + 1) return p;
    }
    return document.scrollingElement || document.documentElement;
}
function scrollerTop(sc) { return (sc === document.scrollingElement || sc === document.documentElement) ? 0 : sc.getBoundingClientRect().top; }
function scrollerBy(sc, dy) { sc.scrollTo({ top: Math.max(0, sc.scrollTop + dy), behavior: 'instant' }); }

window.jumpToFullQuestion = function (idx) {
    const target = () => document.getElementById('full-q-' + idx);
    const offset = () => {
        const c = document.getElementById('jump-grid-container');
        if (!c || getComputedStyle(c).display === 'none') return 8;
        const r = c.getBoundingClientRect();
        return r.width >= window.innerWidth * 0.8 ? Math.ceil(r.height) + 8 : 8;   // mobile: full-width palette sticks on top
    };
    let tries = 0, stable = 0;
    const step = () => {
        const el = target();
        if (!el) return;
        const sc = getScroller(el);
        const dy = el.getBoundingClientRect().top - scrollerTop(sc) - offset();
        if (Math.abs(dy) > 2) { stable = 0; scrollerBy(sc, dy); } else stable++;
        if (stable < 3 && tries++ < 20) requestAnimationFrame(step);   // 3 quiet frames in a row = the layout has settled
    };
    step();
};

function buildJumpGridHtml(questions) {
    let gridHtml = `
        <div style="display: grid; grid-template-columns: repeat(5, 1fr); gap: 8px;">
    `;
    questions.forEach((q, idx) => {
        const btnColor = gridBtnStyle(q);
        const okT = okeyTitle(q);
        gridHtml += `<button id="grid-btn-${idx}" class="btn btn-outline grid-btn" style="${btnColor}"${okT ? ` data-okey="1" title="${okEsc(okT)}"` : ''} onclick="jumpToFullQuestion(${idx})">${q.qnum || idx + 1}</button>`;
    });
    return gridHtml + `</div>`;
}

// Draws the Full Paper.  It NEVER throws the student away from the question he is reading:
//  - same questions as before (AI Fix, progress sync, admin buttons...) -> only the questions that really changed are redrawn
//  - a different list (subject / topic filter) -> full rebuild, and the page is kept at the same question when it is still there
function renderFullPaper(questions = currentQuestions) {
    const list = document.getElementById('full-questions-list');
    const jumpGrid = document.getElementById('jump-grid');

    if (questions.length === 0) {
        list.innerHTML = '<p style="padding: 20px;">No questions found.</p>';
        jumpGrid.innerHTML = '';
        return;
    }

    const kids = list.children;
    const sameShape = kids.length === questions.length && questions.every((q, i) => kids[i].dataset && kids[i].dataset.qid === String(q._id));
    if (sameShape) {
        questions.forEach((q, i) => {
            const el = kids[i];
            if (el.dataset.sig !== questionSig(q, i)) el.replaceWith(buildFullQuestionEl(q, i));
        });
        if (!document.getElementById('grid-btn-0')) {
            jumpGrid.innerHTML = buildJumpGridHtml(questions);
        } else {
            questions.forEach((q, i) => {
                const gb = document.getElementById(`grid-btn-${i}`);
                if (!gb) return;
                const st = gridBtnStyle(q);
                if ((gb.getAttribute('style') || '') !== st) {
                    gb.style.cssText = st;
                    if (st) gb.classList.remove('btn-outline'); else gb.classList.add('btn-outline');
                }
                applyOkeyBadge(gb, q);      // the official key may arrive later (background refresh of the exam)
            });
        }
        syncOkeyLegend(questions);
        updateFloatingStats(questions);
        return;
    }

    // full rebuild: remember which question is at the top of the screen
    let anchor = null, sc0 = null;
    if (list.offsetParent !== null && kids.length) {
        sc0 = getScroller(kids[0]);
        const stTop = scrollerTop(sc0);
        for (const el of kids) {
            const r = el.getBoundingClientRect();
            if (r.bottom > stTop) { anchor = { qid: el.dataset.qid, top: r.top }; break; }
        }
    }
    list.innerHTML = '';
    const frag = document.createDocumentFragment();
    questions.forEach((q, idx) => frag.appendChild(buildFullQuestionEl(q, idx)));
    list.appendChild(frag);
    jumpGrid.innerHTML = buildJumpGridHtml(questions);
    syncOkeyLegend(questions);
    if (anchor) {
        const el = [...list.children].find(e => e.dataset.qid === anchor.qid);
        if (el) scrollerBy(getScroller(el) || sc0, el.getBoundingClientRect().top - anchor.top);
    }
    updateFloatingStats(questions);
}

function updateFloatingStats(questions) {
    let totalAttempted = 0;
    let totalCorrect = 0;
    
    questions.forEach(q => {
        if (userAnswers[q._id]) {
            totalAttempted++;
            if (userAnswers[q._id].isCorrect) totalCorrect++;
        }
    });
    
    const statAttempted = document.getElementById('stat-attempted');
    const statCorrect = document.getElementById('stat-correct');
    if (statAttempted) statAttempted.innerText = totalAttempted;
    if (statCorrect) statCorrect.innerText = totalCorrect;
    // marks (with negative marking when the student switched it on - see examsettings.js)
    const wrongN = Math.max(0, totalAttempted - totalCorrect - questions.filter(q => userAnswers[q._id] && userAnswers[q._id].isCancelled).length);
    const marksTxt = (typeof window.examMarks === 'function') ? window.examMarks(totalCorrect, wrongN) : String(totalCorrect);
    const statMarks = document.getElementById('stat-marks');
    if (statMarks) statMarks.innerText = marksTxt;

    const quizScore = document.getElementById('quiz-score-bar');
    if (quizScore) {
        const wrong = totalAttempted - totalCorrect;
        quizScore.innerHTML = `<span>Attempted: <b>${totalAttempted}/${questions.length}</b></span>` +
            `<span style="color:#10b981;">✔ <b>${totalCorrect}</b></span>` +
            `<span style="color:#ef4444;">✖ <b>${wrong}</b></span>` +
            `<span style="color:#f59e0b;">Score: <b>${marksTxt}</b></span>`;
    }
}

function prevQuestion() {
    if (currentQIndex > 0) {
        currentQIndex--;
        renderQuizQuestion(currentQIndex, getFilteredQuestions());
    }
}

function nextQuestion() {
    const list = getFilteredQuestions();
    if (currentQIndex < list.length - 1) {
        currentQIndex++;
        renderQuizQuestion(currentQIndex, list);
    }
}

// Quiz Option Selection Logic (Updated for real data)
async function selectOption(el, questionId, mode, index = 0, optIndex = 0) {
    const parent = el.parentElement;
    if (parent.classList.contains('answered')) return;
    
    parent.classList.add('answered');

    const q = getFilteredQuestions()[mode === 'full' ? index : currentQIndex];
    const sectionName = q.year_exam;
    
    const correctStr = String(q.correct_answer_option || q.final_answer_key || q.answer_key).trim();
    const isCancelled = correctStr === '#';
    const correctOptionIndex = parseInt(correctStr) - 1;
    const isCorrect = !isCancelled && optIndex === correctOptionIndex;
    const explanation = q.toppers_explanation_marathi;
    const optionsExplanation = q.options_explanation;

    if (isCancelled) {
        el.classList.add('wrong');
        el.style.background = '#f59e0b'; // orange for cancelled
        el.style.borderColor = '#f59e0b';
        el.innerHTML += ' <span style="font-weight:bold; color:#fff;">(Cancelled by MPSC)</span>';
    } else if (isCorrect) {
        el.classList.add('correct');
    } else {
        el.classList.add('wrong');
        if(correctOptionIndex >= 0 && correctOptionIndex < parent.children.length) {
            parent.children[correctOptionIndex].classList.add('correct');
        }
    }
    
    Array.from(parent.children).forEach(optDiv => {
        optDiv.onclick = null; // Disable clicks after answering
    });

    // Save to local cache
    userAnswers[questionId] = { selected: optIndex, isCorrect: isCorrect, isCancelled: isCancelled, section: sectionName };
    persistAnswersLocal();

    // Update explanation HTML with frontend data
    const explId = mode === 'full' ? `explanation-full-${questionId}` : `explanation-quiz-${questionId}`;
    const explanationDiv = document.getElementById(explId);
    if(explanationDiv) {
        let explHtml = officialKeyHtml(q) + `<strong>Explanation:</strong> ${explanation ? explanation.replace(/\n/g, '<br>') : 'No explanation available.'}`;
        if (optionsExplanation && optionsExplanation.length > 0) {
            explHtml += `<div style="margin-top: 15px; padding-top: 15px; border-top: 1px dashed var(--border-color);">
                <strong>Options Breakdown:</strong>
                <ul style="margin-top: 10px; padding-left: 20px; font-size: 0.9rem; color: var(--text-secondary);">
                    ${optionsExplanation.map(exp => `<li style="margin-bottom: 8px;">${exp.replace(/\n/g, '<br>')}</li>`).join('')}
                </ul>
            </div>`;
        }
        explanationDiv.innerHTML = explHtml;
        explanationDiv.classList.remove('hidden');
    }

    // Update Jump Grid if in full mode
    if (mode === 'full') {
        const gridBtn = document.getElementById(`grid-btn-${index}`);
        if(gridBtn) {
            gridBtn.classList.remove('btn-outline');
            gridBtn.style.color = '#fff';
            gridBtn.style.borderColor = 'transparent';
            if (isCancelled) {
                gridBtn.style.background = '#f59e0b'; // orange
            } else if (isCorrect) {
                gridBtn.style.background = '#10b981'; // green
            } else {
                gridBtn.style.background = '#ef4444'; // red
            }
        }
    }
    // Update score (floating stats + quiz score bar)
    updateFloatingStats(getFilteredQuestions());

    // Fire and forget the progress save to backend
    sendAnswerToServer(questionId, sectionName, optIndex)
        .catch(err => console.log('Offline: Progress will sync later or is stored locally only', err));
}

// ====== PAYMENT & RAZORPAY ======
async function startFreeTrial() {
    if (!confirm("Are you sure you want to unlock your first 2 free tests now?")) return;
    
    try {
        const res = await fetch('/api/payment/free-trial', {
            method: 'POST',
            headers: { 
                'Content-Type': 'application/json',
                'Authorization': `Bearer ${token}` 
            }
        });
        const data = await res.json();
        
        if (data.success) {
            localStorage.setItem('currentUser', JSON.stringify(data.user));
            alert("First 2 tests unlocked successfully! Enjoy premium access to these tests.");
            // Also explicitly update the global currentUser obj so UI updates immediately
            if(currentUser) currentUser.hasUsedFreeTrial = true;
            localStorage.setItem('currentUser', JSON.stringify(currentUser));
            window.location.reload();
        } else {
            alert(data.message || "Failed to activate free trial.");
        }
    } catch (err) {
        alert("Network error while activating free trial.");
    }
}

// ====== PLANS (prices come from the server; the admin edits them in "Plans & Pricing") ======
let publicPlans = [];

function planDurationText(p) {
    const v = p.durationValue, u = p.durationUnit;
    const one = { days: 'day', months: 'month', years: 'year' }[u] || u;
    return v + ' ' + one + (v === 1 ? '' : 's');
}
const rupee = (n) => '₹' + Number(n).toLocaleString('en-IN', { maximumFractionDigits: 2 });

function renderPlans() {
    const box = document.getElementById('pricing-cards');
    if (!box) return;
    box.innerHTML = '';
    if (!publicPlans.length) {
        const m = document.createElement('p');
        m.className = 'plans-msg';
        m.textContent = 'No plans are available right now. Please try again later.';
        box.appendChild(m);
        return;
    }
    publicPlans.forEach(p => {
        const card = document.createElement('div');
        card.className = 'pricing-card' + (p.badge ? ' featured' : '');
        if (p.badge) { const b = document.createElement('span'); b.className = 'plan-badge'; b.textContent = p.badge; card.appendChild(b); }
        const h = document.createElement('h4'); h.textContent = p.name; card.appendChild(h);
        const price = document.createElement('p'); price.className = 'price';
        if (p.originalPrice && p.originalPrice > p.price) {
            const old = document.createElement('s'); old.className = 'price-old'; old.textContent = rupee(p.originalPrice);
            price.appendChild(old); price.appendChild(document.createTextNode(' '));
        }
        price.appendChild(document.createTextNode(rupee(p.price)));
        card.appendChild(price);
        const dur = document.createElement('p'); dur.className = 'plan-duration'; dur.textContent = 'Valid for ' + planDurationText(p); card.appendChild(dur);
        if (p.description) { const d = document.createElement('p'); d.className = 'plan-desc'; d.textContent = p.description; card.appendChild(d); }
        const btn = document.createElement('button');
        btn.className = 'btn btn-primary'; btn.textContent = 'Pay ' + rupee(p.price);
        btn.onclick = () => initiatePayment(p.planId, btn);
        card.appendChild(btn);
        box.appendChild(card);
    });
}

async function loadPlans() {
    try {
        const res = await fetch('/api/plans', { cache: 'no-store' });
        const data = await res.json();
        if (data && data.success && Array.isArray(data.plans)) publicPlans = data.plans;
        else if (!publicPlans.length) throw new Error('bad response');
    } catch (e) {
        const box = document.getElementById('pricing-cards');
        if (box && !publicPlans.length) box.innerHTML = '<p class="plans-msg">Could not load plans. Please check your internet and reload.</p>';
        return;
    }
    renderPlans();
}
window.reloadPlans = function () {            // called when the admin changes a price while this page is open
    const sec = document.getElementById('payment-section');
    if (sec && sec.classList.contains('active')) loadPlans();
};

let paymentBusy = false;
async function initiatePayment(planId, btnEl) {
    if (paymentBusy) return;
    paymentBusy = true;
    const oldLabel = btnEl ? btnEl.textContent : '';
    if (btnEl) { btnEl.disabled = true; btnEl.textContent = 'Please wait...'; }
    const done = () => { paymentBusy = false; if (btnEl) { btnEl.disabled = false; btnEl.textContent = oldLabel; } };
    try {
        const res = await fetch('/api/payment/create-order', {
            method: 'POST',
            headers: { 
                'Content-Type': 'application/json',
                'Authorization': `Bearer ${token}` 
            },
            body: JSON.stringify({ planId })
        });
        const data = await res.json();
        
        if (data.success) {
            const options = {
                key: data.key_id, // Dynamically fetched from backend
                amount: data.order.amount,
                currency: data.order.currency,
                name: "MPSC PYQ Portal",
                description: (data.plan && data.plan.name) ? data.plan.name : "MPSC PYQ Premium Access",
                order_id: data.order.id,
                modal: { ondismiss: done },
                handler: async function (response) {
                    try {
                        const verifyRes = await fetch('/api/payment/verify-payment', {
                            method: 'POST',
                            headers: { 
                                'Content-Type': 'application/json',
                                'Authorization': `Bearer ${token}` 
                            },
                            body: JSON.stringify({
                                razorpay_payment_id: response.razorpay_payment_id,
                                razorpay_order_id: response.razorpay_order_id,
                                razorpay_signature: response.razorpay_signature
                            })
                        });
                        const verifyData = await verifyRes.json();
                        if (verifyData.success) {
                            if (verifyData.user) {
                                localStorage.setItem('currentUser', JSON.stringify(verifyData.user));
                            }
                            alert("Payment Successful! Refreshing your account...");
                            window.location.reload();
                        } else {
                            done();
                            alert((verifyData.message || "Payment verification failed.") + "\n\n(तुमचे पैसे सुरक्षित आहेत. पुन्हा पैसे भरू नका; plan आपोआप active होईल.)");
                        }
                    } catch (err) {
                        done();
                        alert("Error during payment verification.\n\n(तुमचे पैसे सुरक्षित आहेत. पुन्हा पैसे भरू नका; plan आपोआप active होईल.)");
                    }
                },
                prefill: {
                    email: currentUser ? currentUser.email : ''
                },
                theme: { color: "#3b82f6" }
            };
            const rzp = new Razorpay(options);
            rzp.on('payment.failed', function (response){
                done();
                alert("Payment Failed: " + response.error.description);
            });
            rzp.open();
        } else {
            done();
            alert(data.message || "Order creation failed.");
            if (res.status === 400) loadPlans();      // the plan was changed / removed by the admin -> show the new list
        }
    } catch (err) {
        done();
        alert("Payment initiation failed.");
    }
}

// ====== MODAL ======
const modal = document.getElementById('image-modal');
const modalImg = document.getElementById('modal-img');
const closeBtn = document.querySelector('.close-modal');
let zoomLevel = 1;

window.openImageModal = function(src, qid) {
    const _sb = document.getElementById('img-start-paper'); if (_sb) _sb.style.display = 'none';   // shown again only by showQuestionImageAt
    showGlobalLoader("Loading Image...");
    modal.style.display = 'flex';
    void modal.offsetWidth; 
    modal.classList.add('show');
    
    // Hide image until loaded
    modalImg.style.visibility = 'hidden';
    modalImg.onload = function() {
        modalImg.style.visibility = 'visible';
        hideGlobalLoader();
    };
    modalImg.onerror = function() {
        hideGlobalLoader();
        alert("Failed to load image.");
    };
    
    // If src doesn't start with /api/image/, it's likely a raw file ID
    if (!src.startsWith('/api/image/')) {
        src = '/api/image/' + src;
    }
    
    const userToken = localStorage.getItem('jwtToken');
    if (userToken) {
        src += `?token=${userToken}`;
    }
    if (qid) src += (src.includes('?') ? '&' : '?') + 'q=' + qid;
    modalImg.src = src;
    
    zoomLevel = 1;
    translateX = 0;
    translateY = 0;
    modalImg.style.transform = `translate(0px, 0px) scale(${zoomLevel})`;
    modalImg.style.cursor = 'zoom-in';
    modalImg.style.transformOrigin = `center center`;
    
    // Reset width changes from previous bug
    modalImg.style.width = '';
    modalImg.style.height = '';
    modalImg.style.maxWidth = '';
}

// all page images of a question: main image first, then the extra pages an admin added
const encImg = (o) => (typeof o === 'object' ? encodeURIComponent(JSON.stringify(o)) : o);
window.getQuestionImageList = function(q) {
    const raw = [q.original_image_url, ...(q.extra_images || [])].filter(Boolean);
    const out = [];
    raw.forEach((r, i) => { const e = encImg(r); if (!out.some(x => x.enc === e)) out.push({ enc: e, main: i === 0 }); });
    return out;
};
let imgNavState = { list: [], i: 0, qid: null };
function ensureImgNav() {
    let nav = document.getElementById('img-nav');
    if (nav) return nav;
    nav = document.createElement('div');
    nav.id = 'img-nav';
    nav.style.cssText = 'position:absolute;bottom:14px;left:50%;transform:translateX(-50%);display:none;gap:10px;align-items:center;background:rgba(0,0,0,.65);color:#fff;padding:6px 12px;border-radius:20px;z-index:5;font-size:.9rem;';
    nav.innerHTML = '<button id="img-nav-prev" style="background:#fff;border:0;border-radius:14px;padding:3px 12px;cursor:pointer">◀</button><span id="img-nav-count"></span><button id="img-nav-next" style="background:#fff;border:0;border-radius:14px;padding:3px 12px;cursor:pointer">▶</button>';
    modal.querySelector('.modal-content-wrapper').appendChild(nav);
    nav.querySelector('#img-nav-prev').onclick = (e) => { e.stopPropagation(); showQuestionImageAt(imgNavState.i - 1); };
    nav.querySelector('#img-nav-next').onclick = (e) => { e.stopPropagation(); showQuestionImageAt(imgNavState.i + 1); };
    return nav;
}
// "Start exam from here": the student looked at the original paper image and wants to attempt the real paper from THIS page on.
// Paper Mode opens at the page of this question (not the first page / not the top of the site).
function ensureImgStart() {
    let b = document.getElementById('img-start-paper');
    if (b) return b;
    b = document.createElement('button');
    b.id = 'img-start-paper';
    b.type = 'button';
    b.textContent = '📄 Start exam from here';
    b.style.cssText = 'position:absolute;top:14px;left:14px;display:none;background:#8b5cf6;color:#fff;border:0;border-radius:20px;padding:8px 14px;font-size:.85rem;font-weight:600;cursor:pointer;z-index:5;box-shadow:0 2px 10px rgba(0,0,0,.4);';
    modal.querySelector('.modal-content-wrapper').appendChild(b);
    b.onclick = (e) => {
        e.stopPropagation();
        const qid = imgNavState.qid;
        closeImageModal();
        if (window.openPaperMode) setTimeout(() => window.openPaperMode(qid), 60);
    };
    return b;
}
function showQuestionImageAt(i) {
    const n = imgNavState.list.length;
    if (!n) return;
    imgNavState.i = (i + n) % n;
    const it = imgNavState.list[imgNavState.i];
    openImageModal(it.enc, it.main ? imgNavState.qid : null);   // the question id is sent only for the MAIN image
    const nav = ensureImgNav();
    nav.style.display = n > 1 ? 'flex' : 'none';
    nav.querySelector('#img-nav-count').textContent = (imgNavState.key ? 'Official key · page ' : 'Page ') + (imgNavState.i + 1) + ' / ' + n;
    ensureImgStart().style.display = imgNavState.key ? 'none' : 'block';      // no "start exam from here" on answer-key pages
}
window.openQuestionImages = function(qid) {
    const q = (currentQuestions || []).find(x => String(x._id) === String(qid));
    if (!q) return;
    imgNavState = { list: window.getQuestionImageList(q), i: 0, qid: q._id };
    showQuestionImageAt(0);
};

window.openOfficialKeyImage = function(qid) {
    const q = (currentQuestions || []).find(x => String(x._id) === String(qid));
    if (!q) return;
    const list = window.officialKeyImages(q);
    if (!list.length) return;
    imgNavState = { list, i: 0, qid: q._id, key: true };
    modal.style.zIndex = '30000';          // above Paper Mode (z-index 20000)
    showQuestionImageAt(0);
};

window.closeImageModal = function() {
    modal.style.zIndex = '';
    const nav = document.getElementById('img-nav'); if (nav) nav.style.display = 'none';
    const sb = document.getElementById('img-start-paper'); if (sb) sb.style.display = 'none';
    modal.classList.remove('show');
    setTimeout(() => {
        modal.style.display = "none";
    }, 300);
}

closeBtn.onclick = closeImageModal;

modal.onclick = function(e) {
    if (e.target === modal || e.target.classList.contains('modal-content-wrapper')) {
        closeImageModal();
    }
}

// Drag state for panning
let isDragging = false;
let startX, startY, translateX = 0, translateY = 0;

// Click to zoom (like before, but more zoom)
modalImg.addEventListener('click', (e) => {
    e.stopPropagation();
    if (zoomLevel === 1) {
        zoomLevel = 3; // Zoom in a lot
        const rect = modalImg.getBoundingClientRect();
        const x = ((e.clientX - rect.left) / rect.width) * 100;
        const y = ((e.clientY - rect.top) / rect.height) * 100;
        modalImg.style.transformOrigin = `${x}% ${y}%`;
    } else {
        zoomLevel = 1;
        translateX = 0;
        translateY = 0;
        modalImg.style.transformOrigin = `center center`;
    }
    modalImg.style.transform = `translate(${translateX}px, ${translateY}px) scale(${zoomLevel})`;
    modalImg.style.cursor = zoomLevel === 1 ? 'zoom-in' : 'grab';
});

// Wheel zoom
modalImg.addEventListener('wheel', (e) => {
    e.preventDefault();
    if (e.deltaY < 0) {
        zoomLevel += 0.25;
    } else {
        zoomLevel -= 0.25;
    }
    zoomLevel = Math.min(Math.max(1, zoomLevel), 5); // limit between 1x and 5x
    if (zoomLevel === 1) {
        translateX = 0;
        translateY = 0;
        modalImg.style.transformOrigin = 'center center';
    }
    modalImg.style.transform = `translate(${translateX}px, ${translateY}px) scale(${zoomLevel})`;
});

// Panning
modalImg.addEventListener('mousedown', (e) => {
    if (zoomLevel > 1) {
        isDragging = true;
        startX = e.clientX - translateX;
        startY = e.clientY - translateY;
        modalImg.style.cursor = 'grabbing';
    }
});
window.addEventListener('mousemove', (e) => {
    if (isDragging) {
        translateX = e.clientX - startX;
        translateY = e.clientY - startY;
        modalImg.style.transform = `translate(${translateX}px, ${translateY}px) scale(${zoomLevel})`;
    }
});
window.addEventListener('mouseup', () => {
    isDragging = false;
    if (zoomLevel > 1) modalImg.style.cursor = 'grab';
});

// Mobile Pinch and Pan
let initialDistance = null;
let initialZoom = 1;

modalImg.addEventListener('touchstart', (e) => {
    if (e.touches.length === 2) {
        e.preventDefault();
        initialDistance = Math.hypot(e.touches[1].clientX - e.touches[0].clientX, e.touches[1].clientY - e.touches[0].clientY);
        initialZoom = zoomLevel;
    } else if (e.touches.length === 1 && zoomLevel > 1) {
        isDragging = true;
        startX = e.touches[0].clientX - translateX;
        startY = e.touches[0].clientY - translateY;
    }
}, {passive: false});

modalImg.addEventListener('touchmove', (e) => {
    if (e.touches.length === 2 && initialDistance !== null) {
        e.preventDefault();
        const currentDistance = Math.hypot(e.touches[1].clientX - e.touches[0].clientX, e.touches[1].clientY - e.touches[0].clientY);
        zoomLevel = initialZoom * (currentDistance / initialDistance);
        zoomLevel = Math.min(Math.max(1, zoomLevel), 5);
        modalImg.style.transform = `translate(${translateX}px, ${translateY}px) scale(${zoomLevel})`;
    } else if (e.touches.length === 1 && isDragging) {
        e.preventDefault();
        translateX = e.touches[0].clientX - startX;
        translateY = e.touches[0].clientY - startY;
        modalImg.style.transform = `translate(${translateX}px, ${translateY}px) scale(${zoomLevel})`;
    }
}, {passive: false});

modalImg.addEventListener('touchend', (e) => {
    if (e.touches.length < 2) initialDistance = null;
    if (e.touches.length === 0) isDragging = false;
});

window.zoomImage = function(amount) {
    zoomLevel += amount;
    zoomLevel = Math.min(Math.max(1, zoomLevel), 5);
    if (zoomLevel === 1) {
        translateX = 0;
        translateY = 0;
        modalImg.style.transformOrigin = 'center center';
    }
    modalImg.style.transform = `translate(${translateX}px, ${translateY}px) scale(${zoomLevel})`;
    modalImg.style.cursor = zoomLevel === 1 ? 'zoom-in' : 'grab';
}

window.panImage = function(dx, dy) {
    if (zoomLevel > 1) {
        translateX += dx;
        translateY += dy;
        modalImg.style.transform = `translate(${translateX}px, ${translateY}px) scale(${zoomLevel})`;
    }
}

// ====== DOWNLOAD PAPER AS TXT (ADMIN) ======
window.openDownloadPaperModal = function() {
    if (!currentUser || !currentUser.isAdmin) return;
    if (document.getElementById('dl-paper-modal')) return;

    const overlay = document.createElement('div');
    overlay.id = 'dl-paper-modal';
    overlay.style.cssText = 'position:fixed;inset:0;background:rgba(0,0,0,.55);z-index:10000;display:flex;align-items:center;justify-content:center;padding:16px;';
    const selStyle = 'width:100%;padding:8px;margin:2px 0 10px 0;border:1px solid #d1d5db;border-radius:8px;background:#fff;color:#111827;';
    overlay.innerHTML = `
        <div style="background:#fff;color:#111827;border-radius:12px;padding:20px;max-width:460px;width:100%;font-family:inherit;max-height:90vh;overflow-y:auto;">
            <h3 style="margin:0 0 12px 0;">📥 Download (.txt)</h3>

            <div style="font-weight:600;margin-bottom:4px;">What to download</div>
            <label style="display:block;padding:6px 0 0 0;cursor:pointer;">
                <input type="radio" name="dl-scope" value="paper" checked> Complete paper (one exam)
            </label>
            <select id="dl-exam" style="${selStyle}"><option value="">Loading papers...</option></select>

            <label style="display:block;padding:6px 0 0 0;cursor:pointer;">
                <input type="radio" name="dl-scope" value="subject"> Subject-wise (all exams, year-wise new → old)
            </label>
            <select id="dl-subject" style="${selStyle}" disabled><option value="">Loading subjects...</option></select>

            <label style="display:block;padding:6px 0 0 0;cursor:pointer;">
                <input type="radio" name="dl-scope" value="multi"> Multiple papers / groups (one file)
            </label>
            <div id="dl-multi" style="display:none;border:1px solid #d1d5db;border-radius:8px;padding:10px;margin:4px 0 10px 0;">
                <div id="dl-groups-wrap" style="display:none;margin-bottom:8px;">
                    <div style="font-weight:600;font-size:.85rem;margin-bottom:4px;">Groups</div>
                    <label style="display:block;padding:3px 0;cursor:pointer;font-size:.9rem;"><input type="checkbox" id="dl-all-groups"> <b>All groups</b></label>
                    <div id="dl-groups" style="max-height:120px;overflow-y:auto;"></div>
                </div>
                <div style="font-weight:600;font-size:.85rem;margin-bottom:4px;">Papers <span id="dl-count" style="font-weight:400;color:#6b7280;"></span></div>
                <input id="dl-search" type="text" placeholder="Search paper..." style="width:100%;padding:6px 8px;margin-bottom:6px;border:1px solid #d1d5db;border-radius:8px;box-sizing:border-box;">
                <div style="display:flex;gap:8px;margin-bottom:6px;">
                    <button type="button" class="btn btn-secondary" id="dl-sel-all" style="padding:4px 10px;font-size:.8rem;">Select all</button>
                    <button type="button" class="btn btn-secondary" id="dl-sel-none" style="padding:4px 10px;font-size:.8rem;">Unselect all</button>
                </div>
                <div id="dl-papers" style="max-height:220px;overflow-y:auto;"></div>
            </div>

            <div style="font-weight:600;margin-bottom:4px;">Include</div>
            <div style="font-size:.85rem;color:#6b7280;margin-bottom:6px;">Questions &amp; options (Marathi + English) are always included.</div>
            <label style="display:block;padding:5px 0;cursor:pointer;"><input type="radio" name="dl-mode" value="questions" checked> Only questions &amp; options</label>
            <label style="display:block;padding:5px 0;cursor:pointer;"><input type="radio" name="dl-mode" value="answers"> + Include answers</label>
            <label style="display:block;padding:5px 0;cursor:pointer;"><input type="radio" name="dl-mode" value="full"> + Include answers and explanations</label>

            <div style="display:flex;gap:10px;margin-top:16px;justify-content:flex-end;">
                <button class="btn btn-secondary" id="dl-cancel">Cancel</button>
                <button class="btn" id="dl-go" style="background:#0ea5e9;color:#fff;">Download</button>
            </div>
        </div>`;
    document.body.appendChild(overlay);

    const close = () => overlay.remove();
    const examSel = document.getElementById('dl-exam');
    const subjSel = document.getElementById('dl-subject');
    const getScope = () => (overlay.querySelector('input[name="dl-scope"]:checked') || {}).value || 'paper';
    const setScope = (v) => {
        const r = overlay.querySelector(`input[name="dl-scope"][value="${v}"]`);
        if (r) r.checked = true;
        examSel.disabled = v !== 'paper';
        subjSel.disabled = v !== 'subject';
        document.getElementById('dl-multi').style.display = v === 'multi' ? 'block' : 'none';
    };
    overlay.querySelectorAll('input[name="dl-scope"]').forEach(r => r.addEventListener('change', () => setScope(getScope())));
    // touching a dropdown switches to its option automatically
    examSel.addEventListener('focus', () => setScope('paper'));
    subjSel.addEventListener('focus', () => setScope('subject'));
    overlay.addEventListener('click', e => { if (e.target === overlay) close(); });
    document.getElementById('dl-cancel').onclick = close;

    const esc = (v) => String(v).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/"/g, '&quot;');
    const fill = (sel, list, placeholder, empty) => {
        sel.innerHTML = list.length
            ? `<option value="">${placeholder}</option>` + list.map(v => `<option value="${esc(v)}">${esc(v)}</option>`).join('')
            : `<option value="">${empty}</option>`;
    };

    // ---- multiple papers / groups ----
    const sel = new Set();
    let allExams = [], allGroups = [];
    const papersBox = document.getElementById('dl-papers');
    const groupsBox = document.getElementById('dl-groups');
    const allGroupsCb = document.getElementById('dl-all-groups');
    const searchBox = document.getElementById('dl-search');
    const refreshMulti = () => {
        papersBox.querySelectorAll('input[data-exam]').forEach(cb => { cb.checked = sel.has(cb.dataset.exam); });
        groupsBox.querySelectorAll('input[data-gid]').forEach(cb => {
            const g = allGroups.find(x => x._id === cb.dataset.gid);
            cb.checked = !!g && g.exams.length > 0 && g.exams.every(x => sel.has(x));
        });
        const everyGroup = allGroups.length > 0 && allGroups.every(g => g.exams.every(x => sel.has(x)));
        allGroupsCb.checked = everyGroup;
        document.getElementById('dl-count').innerText = `(${sel.size} selected of ${allExams.length})`;
    };
    const renderPapers = () => {
        const q = searchBox.value.trim().toLowerCase();
        const list = allExams.filter(e => !q || e.toLowerCase().includes(q));
        papersBox.innerHTML = list.length
            ? list.map(e => `<label style="display:block;padding:3px 0;cursor:pointer;font-size:.9rem;"><input type="checkbox" data-exam="${esc(e)}"> ${esc(e)}</label>`).join('')
            : '<div style="color:#6b7280;font-size:.85rem;">No papers found</div>';
        refreshMulti();
    };
    papersBox.addEventListener('change', e => {
        const cb = e.target.closest('input[data-exam]');
        if (!cb) return;
        if (cb.checked) sel.add(cb.dataset.exam); else sel.delete(cb.dataset.exam);
        refreshMulti();
    });
    groupsBox.addEventListener('change', e => {
        const cb = e.target.closest('input[data-gid]');
        if (!cb) return;
        const g = allGroups.find(x => x._id === cb.dataset.gid);
        if (g) g.exams.forEach(x => cb.checked ? sel.add(x) : sel.delete(x));
        refreshMulti();
    });
    allGroupsCb.addEventListener('change', () => {
        allGroups.forEach(g => g.exams.forEach(x => allGroupsCb.checked ? sel.add(x) : sel.delete(x)));
        refreshMulti();
    });
    document.getElementById('dl-sel-all').onclick = () => {
        // selects what the search currently shows (everything when the search box is empty)
        const q = searchBox.value.trim().toLowerCase();
        allExams.filter(e => !q || e.toLowerCase().includes(q)).forEach(e => sel.add(e));
        refreshMulti();
    };
    document.getElementById('dl-sel-none').onclick = () => { sel.clear(); refreshMulti(); };
    searchBox.addEventListener('input', renderPapers);

    // load every available paper and subject
    fetch('/api/admin/download-options', { headers: { 'Authorization': `Bearer ${token}` } })
        .then(r => r.json())
        .then(d => {
            const exams = (d && d.success && Array.isArray(d.exams)) ? d.exams : [];
            const subjects = (d && d.success && Array.isArray(d.subjects)) ? d.subjects : [];
            fill(examSel, exams, '-- Select paper --', 'No papers found');
            fill(subjSel, subjects, '-- Select subject --', 'No subjects found');
            allExams = exams;
            allGroups = (d && Array.isArray(d.groups)) ? d.groups : [];
            document.getElementById('dl-groups-wrap').style.display = allGroups.length ? 'block' : 'none';
            groupsBox.innerHTML = allGroups.map(g => `<label style="display:block;padding:3px 0;cursor:pointer;font-size:.9rem;"><input type="checkbox" data-gid="${esc(g._id)}"> ${esc(g.name)} <span style="color:#6b7280;">(${g.exams.length})</span></label>`).join('');
            renderPapers();
            // pre-select what is currently open, if any
            if (window.activeYearExam && exams.includes(window.activeYearExam)) examSel.value = window.activeYearExam;
            if (window.activeSubject && subjects.includes(window.activeSubject)) subjSel.value = window.activeSubject;
        })
        .catch(() => {
            examSel.innerHTML = '<option value="">Could not load papers</option>';
            subjSel.innerHTML = '<option value="">Could not load subjects</option>';
        });

    document.getElementById('dl-go').onclick = async () => {
        const scope = getScope();
        const mode = (overlay.querySelector('input[name="dl-mode"]:checked') || {}).value || 'questions';
        const exam = examSel.value;
        const subject = subjSel.value;
        if (scope === 'paper' && !exam) { alert('Please select a paper.'); return; }
        if (scope === 'subject' && !subject) { alert('Please select a subject.'); return; }
        if (scope === 'multi' && !sel.size) { alert('Please select at least one paper.'); return; }

        const goBtn = document.getElementById('dl-go');
        goBtn.disabled = true; goBtn.innerText = '⏳ Preparing...';
        try {
            const res = await fetch('/api/admin/download-paper', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json', 'Authorization': `Bearer ${token}` },
                body: JSON.stringify({ scope, mode, year_exam: exam, subject, exams: scope === 'multi' ? [...sel] : undefined })
            });
            if (!res.ok) {
                let msg = 'Download failed.';
                try { msg = (await res.json()).message || msg; } catch (e) {}
                alert(msg);
                goBtn.disabled = false; goBtn.innerText = 'Download';
                return;
            }
            const blob = await res.blob();
            const suffix = { questions: 'questions', answers: 'with_answers', full: 'with_answers_explanations' }[mode];
            const base = scope === 'subject' ? `${subject}_all_exams` : (scope === 'multi' ? `${sel.size}_papers` : exam);
            const safeName = base.replace(/[\\/:*?"<>|]+/g, ' ').replace(/\s+/g, '_').trim() || 'paper';
            const a = document.createElement('a');
            a.href = URL.createObjectURL(blob);
            a.download = `${safeName}_${suffix}.txt`;
            document.body.appendChild(a);
            a.click();
            a.remove();
            setTimeout(() => URL.revokeObjectURL(a.href), 5000);
            close();
        } catch (e) {
            alert('Network error. Try again.');
            goBtn.disabled = false; goBtn.innerText = 'Download';
        }
    };
};

// ====== AI FIX QUESTION LOGIC (ADMIN) ======
window.fixQuestion = async function(qId, mode = 'quiz') {
    const btn = document.getElementById(mode === 'full' ? `btn-fix-full-${qId}` : `btn-fix-${qId}`);
    if (btn) {
        btn.innerText = "⏳ Queued...";
        btn.disabled = true;
    }

    try {
        const res = await fetch('/api/admin/fix-paper-bg', {
            method: 'POST',
            headers: { 
                'Content-Type': 'application/json',
                'Authorization': `Bearer ${token}` 
            },
            body: JSON.stringify({ questionIds: [qId] })
        });
        const data = await res.json();
        
        if (data.success) {
            localStorage.setItem('activeAiJobId', data.jobId);
            connectAiLiveStream(data.jobId);
            return true;
        } else {
            if (btn) { btn.innerText = "❌ Failed"; btn.style.background = "#ef4444"; }
            console.error("AI Fix failed:", data.message);
            alert(`AI Fix Failed: ${data.message}`);
            return false;
        }
    } catch (err) {
        if (btn) { btn.innerText = "❌ Error"; btn.style.background = "#ef4444"; }
        console.error("Network error during AI Fix:", err);
        return false;
    }
};

// Which questions does the admin want to fix?  mode 'all' = from the start (everything shown),
// mode 'range' = from question no. A to question no. B (both included). usePos = numbers are positions in the list
// (used when the list mixes several papers, because printed question numbers repeat there).
function selectFixRange(list, mode, from, to, usePos) {
    const numOf = (q, i) => (usePos ? i + 1 : (q.qnum && Number.isFinite(+q.qnum) ? +q.qnum : i + 1));
    if (mode !== 'range') return list.slice();
    const nums = list.map(numOf);
    const lo = (from === '' || from == null || isNaN(+from)) ? Math.min(...nums) : +from;
    const hi = (to === '' || to == null || isNaN(+to)) ? Math.max(...nums) : +to;
    return list.filter((q, i) => nums[i] >= lo && nums[i] <= hi);
}

// Small dialog: "From start" or "From question no. __ to __"
function pickFixRange(list, scope) {
    return new Promise(resolve => {
        const usePos = !window.activeYearExam;
        const nums = list.map((q, i) => (usePos ? i + 1 : (q.qnum && Number.isFinite(+q.qnum) ? +q.qnum : i + 1)));
        const min = Math.min(...nums), max = Math.max(...nums);

        const ov = document.createElement('div');
        ov.className = 'xm-overlay show';
        ov.innerHTML =
            '<div class="xm-box" style="width:460px">' +
            '<div class="xm-head"><b>🤖 AI Fix – ' + escapeHtmlX(scope) + '</b><button class="xm-x" data-x="1">✕</button></div>' +
            '<div class="xm-body">' +
            '<label class="xm-chk" style="margin-bottom:10px"><input type="radio" name="fr-mode" value="all" checked> <span><b>From the start</b> – all ' + list.length + ' questions</span></label>' +
            '<label class="xm-chk"><input type="radio" name="fr-mode" value="range"> <span><b>Choose range</b> – ' + (usePos ? 'position in this list' : 'question number') + '</span></label>' +
            '<div class="xm-row" style="margin-left:22px">' +
            '<input type="number" id="fr-from" min="' + min + '" max="' + max + '" placeholder="From (' + min + ')" disabled>' +
            '<span style="align-self:center">to</span>' +
            '<input type="number" id="fr-to" min="' + min + '" max="' + max + '" placeholder="To (' + max + ')" disabled>' +
            '</div>' +
            '<p class="xm-note" style="margin-left:22px">Leave "To" empty to go up to the end. Both numbers are included.</p>' +
            '<p id="fr-info" style="font-weight:600;margin:12px 0 4px"></p>' +
            '<p id="fr-err" style="color:#b91c1c;margin:0;min-height:1.2em"></p>' +
            '<div class="xm-row" style="justify-content:flex-end">' +
            '<button class="btn" data-x="1">Cancel</button><button class="btn btn-primary" id="fr-go">Start AI Fix</button>' +
            '</div></div></div>';
        document.body.appendChild(ov);

        const $ = (sel) => ov.querySelector(sel);
        const mode = () => ov.querySelector('input[name="fr-mode"]:checked').value;
        const picked = () => selectFixRange(list, mode(), $('#fr-from').value, $('#fr-to').value, usePos);
        const refresh = () => {
            const isRange = mode() === 'range';
            $('#fr-from').disabled = !isRange; $('#fr-to').disabled = !isRange;
            const f = $('#fr-from').value, t = $('#fr-to').value;
            const bad = isRange && f !== '' && t !== '' && +f > +t;
            const n = bad ? 0 : picked().length;
            $('#fr-err').textContent = bad ? '"From" cannot be bigger than "To".' : (n === 0 ? 'No question in this range.' : '');
            $('#fr-info').textContent = n + ' question' + (n === 1 ? '' : 's') + ' will be fixed' + (isRange && n ? ' (' + picked()[0].qnum + ' … ' + picked()[n - 1].qnum + ')' : '');
            $('#fr-go').disabled = n === 0;
        };
        const done = (val) => { ov.remove(); resolve(val); };

        ov.querySelectorAll('input[name="fr-mode"]').forEach(r => r.onchange = refresh);
        ['#fr-from', '#fr-to'].forEach(id => $(id).oninput = refresh);
        ov.querySelectorAll('[data-x]').forEach(b => b.onclick = () => done(null));
        ov.addEventListener('click', (e) => { if (e.target === ov) done(null); });
        $('#fr-go').onclick = () => { const out = picked(); done(out.length ? out : null); };
        refresh();
    });
}

window.fixAllQuestions = async function() {
    if (window.aiJobRunning) { stopAiJob(); return; }   // the same button is "⏹ Stop AI Fix" while a job is running
    // Only the questions of the selected subject / topic (same list the user is seeing)
    const questionsToFix = getFilteredQuestions();
    if (questionsToFix.length === 0) { alert("No questions to fix."); return; }
    const scope = activeTopic ? `topic "${activeTopic}" (${activeSubject})`
                : activeSubject ? `subject "${activeSubject}"`
                : 'the complete paper';
    const picked = await pickFixRange(questionsToFix, scope);
    if (!picked || picked.length === 0) return; // cancelled

    const btnAll = document.getElementById('btn-ai-fix-all');
    if(btnAll) {
        btnAll.disabled = true;
        btnAll.innerText = '⏳ Fixing...';
    }

    const questionIds = picked.map(q => q._id);
    
    try {
        const res = await fetch('/api/admin/fix-paper-bg', {
            method: 'POST',
            headers: { 
                'Content-Type': 'application/json',
                'Authorization': `Bearer ${token}` 
            },
            body: JSON.stringify({ questionIds })
        });
        const data = await res.json();
        
        if (data.success) {
            localStorage.setItem('activeAiJobId', data.jobId);
            connectAiLiveStream(data.jobId);
        } else {
            alert("Failed to start background job.");
            if(btnAll) { btnAll.disabled = false; updateFixAllButton(); }
        }
    } catch (err) {
        console.error(err);
        alert("Network error.");
        if(btnAll) { btnAll.disabled = false; updateFixAllButton(); }
    }
};

window.connectAiLiveStream = function(jobId) {
    if (!jobId) return;
    
    const content = document.getElementById('ai-live-content');
    const fab = document.getElementById('ai-fab');
    if (fab) { fab.classList.remove('hidden'); fab.classList.add('running'); }
    if (!content) return;
    
    if (window.activeAiEventSource) {
        window.activeAiEventSource.close();
    }
    // Buffered log: write to the DOM at most every 400ms and keep it short (mobile friendly)
    let pending = '', logTimer = null;
    const flushLog = () => {
        logTimer = null;
        if (!pending) return;
        content.insertAdjacentHTML('beforeend', pending);
        pending = '';
        while (content.childNodes.length > 300) content.removeChild(content.firstChild);
        const panelEl = document.getElementById('ai-live-panel');
        if (panelEl && panelEl.style.display === 'flex') content.scrollTop = content.scrollHeight;
    };
    const logAppend = (h) => { pending += h; if (!logTimer) logTimer = setTimeout(flushLog, 400); };
    const escHtml = (t) => String(t == null ? '' : t).replace(/&/g, '&amp;').replace(/</g, '&lt;');
    const es = new EventSource(`/api/admin/fix-stream/${jobId}?token=${token}`);
    window.activeAiEventSource = es;
    window.aiJobId = jobId;
    // counts for the bar: the failed list lives here, NOT in the log (the log is cleared for every new question)
    const st = { failed: new Map(), done: 0, total: 0, pending: 0, mode: 'running' };   // mode: running | stopping | stopped | done
    const btnAllEl = () => document.getElementById('btn-ai-fix-all');
    const renderBar = () => {
        const bar = document.getElementById('ai-live-bar');
        const stopBtn = document.getElementById('ai-stop-btn');
        const running = st.mode === 'running' || st.mode === 'stopping';
        window.aiJobRunning = running;
        if (stopBtn) { stopBtn.style.display = running ? 'inline-block' : 'none'; stopBtn.disabled = st.mode === 'stopping'; stopBtn.textContent = st.mode === 'stopping' ? '⏳ Stopping…' : '⏹ Stop'; }
        const b = btnAllEl();
        if (b) {
            if (running) { b.disabled = false; b.innerText = st.mode === 'stopping' ? '⏳ Stopping…' : '⏹ Stop AI Fix'; }
            else { b.disabled = false; updateFixAllButton(); }
        }
        if (!bar) return;
        const f = st.failed.size;
        let h = `<b>${st.done}</b> fixed` + (st.total ? ` / ${st.total}` : '') + (f ? ` · <span style="color:#f87171"><b>${f}</b> failed</span>` : '') + (st.pending && !running ? ` · <b>${st.pending}</b> waiting` : '');
        if (st.mode === 'stopped') h += ' · <span style="color:#fbbf24">stopped</span>';
        const btn = (fn, label, color) => ` <button onclick="${fn}" class="ai-live-btn" style="background:${color};margin-left:6px;">${label}</button>`;
        if (st.mode === 'stopped' && st.pending) h += btn('resumeAiJob()', '▶ Resume (' + st.pending + ')', '#059669');
        if (!running && f) h += btn('retryAllFailedAi()', '🔁 Retry failed (' + f + ')', '#b45309');
        bar.innerHTML = h;
        bar.style.display = (st.total || running) ? 'block' : 'none';
    };
    window.aiBarRender = renderBar;
    
    es.onmessage = function(event) {
        const data = JSON.parse(event.data);
        
        if (data.type === 'error') {
            logAppend(`<br/><span style="color: #ef4444;">[System] Error: ${data.message}</span>`);
            es.close();
            localStorage.removeItem('activeAiJobId');
        } else if (data.type === 'init') {
            logAppend(`<br/><span style="color: #64748b;">[Queue] Job attached. Processing...</span>`);
            const qs = (data.state && data.state.questions) || [];
            st.total = qs.length; st.done = 0; st.failed.clear();
            qs.forEach((q, i) => { if (q.status === 'done') st.done++; else if (q.status === 'failed') st.failed.set(q.id, i); });
            st.pending = qs.filter(q => q.status === 'pending' || q.status === 'running').length;
            const js = data.state && data.state.status;
            st.mode = js === 'stopped' ? 'stopped' : js === 'done' ? 'done' : (data.state && data.state.stopRequested ? 'stopping' : 'running');
            if (st.mode === 'done' || st.mode === 'stopped') {
                st.pending = qs.filter(q => q.status === 'pending').length;
                const fabI = document.getElementById('ai-fab'); if (fabI) fabI.classList.remove('running');
                if (st.mode === 'done') { es.close(); if (!st.failed.size) localStorage.removeItem('activeAiJobId'); }
            }
            renderBar();
        } else if (data.type === 'chunk') {
            logAppend(escHtml(data.chunk));
        } else if (data.type === 'question_start') {
            content.innerHTML = ''; pending = '';
            logAppend(`<span style="color: #f59e0b;">[Queue] Starting Question ${data.index + 1}...</span><br/>`);
        } else if (data.type === 'question_done') {
            st.done++; st.failed.delete(data.question && data.question._id); renderBar();
            logAppend(`<br/><span style="color: #10b981;">[Queue] Question ${data.index + 1} Fixed Successfully!</span>`);
            
            // Update local state and UI
            const qIndex = currentQuestions.findIndex(q => q._id === data.question._id);
            if (qIndex > -1) {
                // MERGE into the object that is already on screen (same object, same qnum / subject / topic / image links),
                // so the question keeps its place in the list and nothing else moves
                const keep = currentQuestions[qIndex];
                const fresh = Object.assign({}, data.question);
                ['qnum', 'subject', 'topic'].forEach(k => { if (fresh[k] === undefined || fresh[k] === null) delete fresh[k]; });
                Object.assign(keep, fresh);
                data.question = keep;
            }
            // Answer key may have changed -> re-evaluate the user's saved answer so score/progress update instantly
            const ua = userAnswers[data.question._id];
            if (ua && typeof ua.selected === 'number') {
                const keyStr = String(data.question.correct_answer_option || data.question.final_answer_key || '').trim();
                ua.isCancelled = keyStr === '#';
                ua.isCorrect = !ua.isCancelled && ua.selected === (parseInt(keyStr) - 1);
                persistAnswersLocal();
            }
            if (window.paperRefresh) window.paperRefresh(data.question._id, data.question);   // after answers are re-evaluated
            const btn = document.getElementById(`btn-fix-full-${data.question._id}`) || document.getElementById(`btn-fix-${data.question._id}`);
            if (btn) {
                btn.innerText = "✅ Fixed!";
                btn.style.background = "#10b981";
            }
            setTimeout(() => {
                const visible = getFilteredQuestions();
                const quizView = document.getElementById('quiz-view');
                if (quizView && quizView.style.display !== 'none') {
                    const shownQ = visible[currentQIndex];
                    if (shownQ && shownQ._id === data.question._id) renderQuizQuestion(currentQIndex, visible);
                    else updateFloatingStats(visible);
                } else {
                    refreshFullQuestion(data.question._id);   // only this one question, not the whole paper
                }
            }, 300);

        } else if (data.type === 'question_failed') {
            st.failed.set(data.id, data.index); renderBar();
            logAppend(`<br/><span style="color: #ef4444;">[Queue] Question ${data.index + 1} Failed (skipped, the next question continues): ${escHtml(data.error)}</span><br/><button onclick="retryAiQuestion('${jobId}', '${data.id}')" style="background:#ef4444; color:white; border:none; padding:3px 8px; cursor:pointer; margin-top:5px; border-radius:3px;">Retry Question ${data.index + 1}</button>`);
        } else if (data.type === 'question_retry') {
            st.failed.forEach((v, k) => { if (v === data.index) st.failed.delete(k); }); renderBar();
        } else if (data.type === 'stopping') {
            st.mode = 'stopping'; renderBar();
            logAppend(`<br/><span style="color: #fbbf24;">[Queue] Stop requested - nothing new is sent to the AI...</span>`);
        } else if (data.type === 'question_stopped') {
            logAppend(`<br/><span style="color: #fbbf24;">[Queue] Question ${data.index + 1} cancelled (not changed).</span>`);
        } else if (data.type === 'job_stopped') {
            st.mode = 'stopped'; st.pending = data.pending || 0; renderBar();
            logAppend(`<br/><span style="color: #fbbf24; font-weight:bold;">[Queue] Stopped. ${st.done} fixed, ${st.pending} still waiting - press Resume to continue.</span>`);
            es.close();
            const fabS = document.getElementById('ai-fab'); if (fabS) fabS.classList.remove('running');
            const bS = document.getElementById('btn-ai-fix-all'); if (bS) { bS.disabled = false; updateFixAllButton(); }
        } else if (data.type === 'job_done') {
            st.mode = 'done'; st.pending = 0; renderBar();
            logAppend(st.failed.size
                ? `<br/><span style="color: #fbbf24; font-weight:bold;">[Queue] Finished. ${st.done} fixed, ${st.failed.size} FAILED - use "Retry failed" at the top.</span>`
                : `<br/><span style="color: #10b981; font-weight:bold;">[Queue] Paper completely fixed!</span>`);
            es.close();
            if (!st.failed.size) localStorage.removeItem('activeAiJobId');
            const fabDone = document.getElementById('ai-fab');
            if (fabDone) fabDone.classList.remove('running');
            const btnAll = document.getElementById('btn-ai-fix-all');
            if(btnAll) {
                btnAll.disabled = false;
                updateFixAllButton();
            }
            // Sync score/progress with server (server already re-evaluated all answers)
            syncProgressFromServer();
        }
    };
    
    es.onerror = function() {
        logAppend(`<br/><span style="color: #ef4444;">[System] Connection lost. Trying to reconnect...</span>`);
    };
};

async function syncProgressFromServer() {
    if (window.activeStarred) return;     // the starred exam has its own answers
    try {
        const r = await fetch('/api/progress/dashboard', { headers: { 'Authorization': `Bearer ${token}` } });
        const d = await r.json();
        if (d.success && d.data && d.data.answers) {
            userAnswers = withPending(d.data.answers);                 // answers not yet confirmed by the server stay
            localStorage.setItem('mpsc_user_answers', JSON.stringify(userAnswers));
            const visible = getFilteredQuestions();
            const quizView = document.getElementById('quiz-view');
            if (quizView && quizView.style.display !== 'none') renderQuizQuestion(currentQIndex, visible);
            else { const y = window.scrollY; renderFullPaper(visible); window.scrollTo(0, y); }
            if (window.paperRefresh) window.paperRefresh();
        }
    } catch (e) { console.warn('Progress sync failed', e); }
}

// Floating AI log button: open / close + compact / large size
window.toggleAiPanel = function() {
    const panel = document.getElementById('ai-live-panel');
    if (!panel) return;
    panel.style.display = (panel.style.display === 'flex') ? 'none' : 'flex';
};
window.cycleAiPanelSize = function() {
    const panel = document.getElementById('ai-live-panel');
    if (!panel) return;
    const sizes = ['s', 'm', 'l'];
    const cur = panel.dataset.size || 's';
    panel.dataset.size = sizes[(sizes.indexOf(cur) + 1) % sizes.length];
};

window.retryAiQuestion = async function(jobId, questionId) {
    try {
        const res = await fetch('/api/admin/fix-retry', {
            method: 'POST',
            headers: { 
                'Content-Type': 'application/json',
                'Authorization': `Bearer ${token}` 
            },
            body: JSON.stringify({ jobId, questionId })
        });
        const data = await res.json();
        if (data.success) {
            const content = document.getElementById('ai-live-content');
            if (content) content.innerHTML += `<br/><span style="color: #f59e0b;">[Queue] Question added back to queue!</span>`;
            if (!window.aiJobRunning) { localStorage.setItem('activeAiJobId', jobId); connectAiLiveStream(jobId); }   // the log stream was closed when the job ended: attach again
        }
    } catch (e) {
        console.error(e);
    }
};

// small helper: POST to an admin job endpoint
async function aiJobCall(path) {
    const jobId = window.aiJobId || localStorage.getItem('activeAiJobId');
    if (!jobId) return { success: false, message: 'No AI job' };
    try {
        const r = await fetch('/api/admin/' + path, { method: 'POST', headers: { 'Content-Type': 'application/json', 'Authorization': `Bearer ${token}` }, body: JSON.stringify({ jobId }) });
        const d = await r.json().catch(() => ({}));
        return Object.assign({ jobId }, d);
    } catch (e) { return { success: false, message: 'Network error' }; }
}
// ⏹ Stop: nothing new is sent to the AI. Finished fixes stay; the question in progress is cancelled (unchanged).
window.stopAiJob = async function () {
    if (!window.aiJobRunning) return;
    const d = await aiJobCall('fix-stop');
    if (!d.success) alert('Could not stop: ' + (d.message || 'error'));
};
// ▶ Resume the questions that were still waiting when the job was stopped
window.resumeAiJob = async function () {
    const d = await aiJobCall('fix-resume');
    if (d.success) { localStorage.setItem('activeAiJobId', d.jobId); connectAiLiveStream(d.jobId); }
    else alert('Could not resume: ' + (d.message || 'the job is no longer on the server (server restarted?). Start the fix again - already fixed questions can be skipped with a range.'));
};
// 🔁 Retry ALL failed questions of the job
window.retryAllFailedAi = async function () {
    const d = await aiJobCall('fix-retry-failed');
    if (d.success) { localStorage.setItem('activeAiJobId', d.jobId); connectAiLiveStream(d.jobId); }
    else alert('Could not retry: ' + (d.message || 'the job is no longer on the server (server restarted?)'));
};

// Auto-connect if job was running
window.addEventListener('load', () => {
    const activeJobId = localStorage.getItem('activeAiJobId');
    if (activeJobId && document.getElementById('ai-live-panel') && currentUser && currentUser.isAdmin) {
        connectAiLiveStream(activeJobId);
    }
});


// ====== ULTRA-STRICT SECURITY LOGIC ======
// Copying is allowed ONLY inside an opened explanation (.explanation / .pm-expl). Questions, options, answers and the rest of the
// page stay protected: no selecting, no right-click menu, and a copy whose selection touches anything else is cancelled.
const EXPL_ZONE = '.explanation, .pm-expl';              // explanation boxes (get the Copy / Add to Notes buttons)
const COPY_ZONE = '.explanation, .pm-expl, .notes-panel'; // where selecting / copying is allowed (the student's own notes too)
const zoneOf = (n) => {
    const el = n && (n.nodeType === 1 ? n : n.parentElement);
    return (el && el.closest) ? el.closest(COPY_ZONE) : null;
};
window.__allowCopyOnce = false;
document.addEventListener('contextmenu', event => { if (!zoneOf(event.target)) event.preventDefault(); });
document.addEventListener('selectstart', event => { if (!zoneOf(event.target)) event.preventDefault(); });
['copy', 'cut'].forEach(evt => document.addEventListener(evt, event => {
    if (window.__allowCopyOnce) return; // our own "Copy" button
    const sel = window.getSelection && window.getSelection();
    const ok = evt === 'copy' && sel && !sel.isCollapsed && sel.rangeCount > 0 &&
        zoneOf(sel.getRangeAt(0).commonAncestorContainer) && zoneOf(sel.anchorNode) && zoneOf(sel.focusNode);
    if (!ok) { event.preventDefault(); if (event.clipboardData) event.clipboardData.setData('text/plain', ''); }
}));

// "Copy" button inside every explanation: copies the COMPLETE explanation (+ option-wise breakdown) as plain text.
function explanationPlainText(el) {
    const c = el.cloneNode(true);
    c.querySelectorAll('.expl-actions, .xl-picker, button').forEach(x => x.remove());
    c.querySelectorAll('br').forEach(br => br.replaceWith('\n'));
    c.querySelectorAll('li').forEach(li => li.insertAdjacentText('afterbegin', '\n• '));
    c.querySelectorAll('div, ul, h5, p').forEach(x => x.insertAdjacentText('afterbegin', '\n'));
    return c.textContent.replace(/[ \t]+\n/g, '\n').replace(/\n{3,}/g, '\n\n').trim();
}
async function copyPlain(text) {
    try { await navigator.clipboard.writeText(text); return true; } catch (e) { }
    const ta = document.createElement('textarea');
    ta.value = text; ta.style.cssText = 'position:fixed;left:-9999px;top:0;opacity:0';
    document.body.appendChild(ta); ta.focus(); ta.select();
    window.__allowCopyOnce = true;
    let ok = false;
    try { ok = document.execCommand('copy'); } catch (e) { }
    window.__allowCopyOnce = false;
    ta.remove();
    return ok;
}
// label of the question an explanation belongs to (small tag shown in Notes)
function explanationSource(el) {
    const h5 = el.querySelector && el.querySelector('h5');            // paper mode: "Q12 Explanation"
    let m = h5 && /Q\s*([\w-]+)/.exec(h5.textContent);
    if (m) return 'Q' + m[1];
    // quiz / full view: the closest parent that holds the question heading (<h4>Q12. ...)
    for (let p = el.parentElement, d = 0; p && d < 6; p = p.parentElement, d++) {
        const h4 = p.querySelector('h4');
        const n = h4 && /^\s*(?:Q\.?\s*)?(\d+)/.exec(h4.textContent);
        if (n) return 'Q' + n[1];
    }
    return '';
}
// the selected part of THIS explanation, or the whole explanation when nothing is selected
function explanationNoteText(el) {
    const sel = window.getSelection && window.getSelection();
    if (sel && !sel.isCollapsed && sel.rangeCount > 0 && el.contains(sel.getRangeAt(0).commonAncestorContainer)) {
        const t = sel.toString().trim();
        if (t) return t;
    }
    return explanationPlainText(el);
}
// ---- "Select & Add": the explanation is shown as tappable lines. Tap lines to select, then add them as separate notes;
// or tap the ➕ on one line to put just that line into Notes at once. Copy / Add to Notes / paste keep working as before.
function explanationLines(root) {
    const c = root.cloneNode(true);
    c.querySelectorAll('.expl-actions, .xl-picker, button, h5').forEach(x => x.remove());
    c.querySelectorAll('br').forEach(br => br.replaceWith('\n'));
    c.querySelectorAll('li, div, ul, p').forEach(x => { x.insertAdjacentText('afterbegin', '\n'); x.insertAdjacentText('beforeend', '\n'); });
    const out = [];
    let block = 0;
    c.textContent.split('\n').forEach(raw => {
        let t = raw.replace(/\s+/g, ' ').trim();
        if (!t) return;
        t = t.replace(/^Explanation\s*:\s*/i, '');
        if (!t) return;
        block++;
        if (/^Options Breakdown\s*:?$/i.test(t)) { out.push({ head: true, text: t, block }); return; }
        // a long paragraph is cut into sentences so one sentence can be picked
        const parts = t.length > 140 ? t.replace(/([.।!?])\s+/g, '$1\u0001').split('\u0001') : [t];
        parts.forEach(p => { p = p.trim(); if (p) out.push({ text: p, block }); });
    });
    return out;
}
function closeLinePicker(el) {
    const pk = el.querySelector(':scope > .xl-picker');
    const orig = el.querySelector(':scope > .xl-orig');
    if (orig) { while (orig.firstChild) el.insertBefore(orig.firstChild, orig); orig.remove(); }
    if (pk) pk.remove();
    const b = el.querySelector(':scope > .expl-actions .xl-toggle');
    if (b) b.textContent = '☑ Select & Add';
}
function openLinePicker(el) {
    const bar = el.querySelector(':scope > .expl-actions');
    const head = el.querySelector(':scope > h5');
    const lines = explanationLines(el);
    if (!lines.length) { if (window.MpscNotes) window.MpscNotes.add('', ''); return; }   // shows "Nothing to add"
    // keep the original content (hidden) so it comes back unchanged
    const orig = document.createElement('div');
    orig.className = 'xl-orig'; orig.style.display = 'none';
    Array.from(el.childNodes).forEach(n => { if (n !== bar && n !== head) orig.appendChild(n); });
    const pk = document.createElement('div');
    pk.className = 'xl-picker';
    const hint = document.createElement('div');
    hint.className = 'xl-hint';
    hint.textContent = 'Tap the lines you want, then press Add. Or tap ➕ to add one line at once.';
    pk.appendChild(hint);

    const sel = new Set();
    const rows = [];
    const src = explanationSource(el);
    const foot = document.createElement('div');
    foot.className = 'xl-foot';
    const mkBtn = (label, cls) => {
        const b = document.createElement('button');
        b.type = 'button'; b.className = 'expl-btn ' + (cls || ''); b.textContent = label;
        b.addEventListener('mousedown', ev => ev.preventDefault());
        return b;
    };
    const bAdd = mkBtn('➕ Add selected', 'xl-addsel');
    const bAll = mkBtn('Select all');
    const bDone = mkBtn('✔ Done');
    const refresh = () => {
        rows.forEach(r => r.row.classList.toggle('xl-sel', sel.has(r.i)));
        bAdd.textContent = sel.size ? '➕ Add selected (' + sel.size + ')' : '➕ Add selected';
        bAdd.disabled = !sel.size;
        const n = rows.length;
        bAll.textContent = sel.size === n && n ? 'Clear' : 'Select all';
    };
    const markDone = (idxs) => idxs.forEach(i => { const r = rows[i]; if (r) { r.row.classList.add('xl-done'); r.row.classList.remove('xl-sel'); } });

    lines.forEach((ln) => {
        const row = document.createElement('div');
        if (ln.head) { row.className = 'xl-head'; row.textContent = ln.text; pk.appendChild(row); return; }
        const k = rows.length;                      // position of this line among the selectable rows
        row.className = 'xl-row';
        const tx = document.createElement('span'); tx.className = 'xl-text'; tx.textContent = ln.text;
        const plus = document.createElement('button');
        plus.type = 'button'; plus.className = 'xl-plus'; plus.textContent = '➕'; plus.title = 'Add this line to Notes';
        plus.addEventListener('mousedown', ev => ev.preventDefault());
        plus.addEventListener('click', ev => {
            ev.stopPropagation(); ev.preventDefault();
            if (window.MpscNotes) window.MpscNotes.addMany([ln.text], src);
            sel.delete(k); markDone([k]); refresh();
        });
        row.append(tx, plus);
        row.addEventListener('click', () => { if (sel.has(k)) sel.delete(k); else sel.add(k); row.classList.remove('xl-done'); refresh(); });
        pk.appendChild(row);
        rows.push({ row, i: k, ln });
    });

    bAdd.addEventListener('click', () => {
        const idx = Array.from(sel).sort((a, b) => a - b);
        if (!idx.length) return;
        // neighbouring selected sentences of the same paragraph become ONE note; everything else is a separate note
        const notes = []; let prevIdx = -2, prevBlock = -1;
        idx.forEach(k => {
            const ln = rows[k].ln;
            if (notes.length && k === prevIdx + 1 && ln.block === prevBlock) notes[notes.length - 1] += ' ' + ln.text;
            else notes.push(ln.text);
            prevIdx = k; prevBlock = ln.block;
        });
        if (window.MpscNotes) window.MpscNotes.addMany(notes, src);
        markDone(idx); sel.clear(); refresh();
    });
    bAll.addEventListener('click', () => {
        if (sel.size === rows.length) sel.clear(); else rows.forEach((r, k) => sel.add(k));
        refresh();
    });
    bDone.addEventListener('click', () => closeLinePicker(el));
    foot.append(bAdd, bAll, bDone);
    pk.appendChild(foot);

    el.insertBefore(orig, bar);
    el.insertBefore(pk, bar);
    const tg = bar && bar.querySelector('.xl-toggle');
    if (tg) tg.textContent = '✖ Close selecting';
    refresh();
}
function addExplanationCopyButtons() {
    document.querySelectorAll(EXPL_ZONE).forEach(el => {
        if (el.querySelector(':scope > .expl-actions')) return;
        const bar = document.createElement('div');
        bar.className = 'expl-actions';
        const mk = (label, fn) => {
            const b = document.createElement('button');
            b.type = 'button'; b.className = 'expl-btn'; b.textContent = label;
            b.addEventListener('mousedown', (ev) => ev.preventDefault()); // keep the text selection when the button is pressed
            b.addEventListener('click', (ev) => { ev.stopPropagation(); ev.preventDefault(); fn(b); });
            bar.appendChild(b);
        };
        mk('📋 Copy', async (b) => {
            const ok = await copyPlain(explanationPlainText(el));
            b.textContent = ok ? '✔ Copied' : '✖ Failed';
            setTimeout(() => { b.textContent = '📋 Copy'; }, 1800);
        });
        mk('☑ Select & Add', (b) => {
            if (el.querySelector(':scope > .xl-picker')) closeLinePicker(el); else openLinePicker(el);
        });
        bar.lastChild.classList.add('xl-toggle');
        mk('📝 Add to Notes', () => { if (window.MpscNotes) window.MpscNotes.add(explanationNoteText(el), explanationSource(el)); });
        mk('📂 Notes', () => { if (window.MpscNotes) window.MpscNotes.open(); });
        el.appendChild(bar);
    });
}
let _copyBtnTimer = null;
new MutationObserver(() => { if (_copyBtnTimer) return; _copyBtnTimer = setTimeout(() => { _copyBtnTimer = null; addExplanationCopyButtons(); }, 150); })
    .observe(document.documentElement, { childList: true, subtree: true });
addExplanationCopyButtons();

document.addEventListener('keydown', function(event) {
    if (event.key === 'F12' || event.keyCode === 123) {
        event.preventDefault();
        return false;
    }
    if (event.ctrlKey && event.shiftKey && ['I','J','C','i','j','c'].includes(event.key)) {
        event.preventDefault();
        return false;
    }
    if (event.ctrlKey && ['U','u'].includes(event.key)) { // Ctrl+C is handled by the 'copy' event (explanation only)
        event.preventDefault();
        return false;
    }
});

function detectDevTools() {
    setInterval(function() {
        let startTime = performance.now();
        debugger; 
        let endTime = performance.now();
        if (endTime - startTime > 100) {
            triggerSecurityViolation();
        }
    }, 1000);
}

function triggerSecurityViolation() {
    document.body.innerHTML = `
        <div style="height: 100vh; display: flex; justify-content: center; align-items: center; background: #0f172a; color: #ef4444; font-family: sans-serif; flex-direction: column;">
            <h1 style="font-size: 2.5rem; margin-bottom: 20px;">SECURITY VIOLATION</h1>
            <p>Developer Tools access is strictly prohibited on this platform.</p>
        </div>
    `;
    while(true) {
        console.error("Security Violation. Access Denied.");
    }
}

detectDevTools();
