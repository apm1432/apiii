/* Manage -> GitHub Push (admin). The unlock key stays in memory only. */
(function () {
    'use strict';
    let key = null, box, repos = [], up = null, info = null;
    const $ = s => box.querySelector(s), $$ = s => [...box.querySelectorAll(s)];
    const esc = s => String(s).replace(/[&<>"']/g, c => `&#${c.charCodeAt(0)};`);

    async function api(path, body) {
        const headers = { Authorization: 'Bearer ' + localStorage.getItem('jwtToken') };
        if (key) headers['X-GH-Unlock'] = key;
        const opt = { headers };
        if (body) {
            opt.method = 'POST';
            if (body instanceof FormData) opt.body = body;
            else { headers['Content-Type'] = 'application/json'; opt.body = JSON.stringify(body); }
        }
        const r = await fetch('/api/admin/github' + path, opt);
        const d = await r.json().catch(() => ({ message: 'Server error ' + r.status }));
        if (d.code === 'LOCKED') { key = null; lockScreen(); }
        if (!d.success) throw new Error(d.message || 'Failed');
        return d;
    }
    const say = (t, sel = '#gh-msg') => { const e = $(sel); if (e) e.textContent = t; };
    const run = fn => async ev => {
        const b = ev && ev.currentTarget; if (b) b.disabled = true;
        say('⏳ थांबा…');
        try { say(''); await fn(); } catch (e) { say('❌ ' + e.message); }
        if (b) b.disabled = false;
    };
    const on = (sel, fn, type = 'onclick') => { $(sel)[type] = run(fn); };
    const view = html => { $('#gh-body').innerHTML = html + '<p id="gh-msg" style="white-space:pre-wrap"></p>'; };

    window.openGithubPanel = function () {
        if (!box) {
            box = document.createElement('div');
            box.style.cssText = 'position:fixed;inset:0;z-index:9999;overflow:auto;background:var(--bg-color,#0f172a);color:var(--text-primary,#e2e8f0);padding:16px';
            box.innerHTML = '<div style="max-width:720px;margin:auto"><button class="btn" id="gh-x">✕ Close</button><h2>🛠 Manage · GitHub Push</h2><div id="gh-body"></div></div>';
            document.body.appendChild(box);
            $('#gh-x').onclick = () => { key = null; up = null; box.style.display = 'none'; };
        }
        box.style.display = 'block';
        lockScreen();
    };

    function lockScreen() {
        view('<p>सुरक्षेसाठी तुमचा password पुन्हा टाका.</p><input type="password" id="gh-pw" autocomplete="current-password"> <button class="btn" id="gh-go">🔓 Unlock</button>');
        on('#gh-go', async () => { key = (await api('/unlock', { password: $('#gh-pw').value })).key; await home(); });
    }

    async function home() {
        const { accounts } = await api('/accounts');
        view(`<p>👤 <select id="gh-acc">${accounts.map(a => `<option>${esc(a)}</option>`).join('')}</select>
          <button class="btn" id="gh-add">➕ Add account</button></p>
          <p><label><input type="checkbox" id="gh-all"> Select all repos</label> · <input id="gh-find" placeholder="repo शोधा"></p>
          <div id="gh-repos" style="max-height:200px;overflow:auto;border:1px solid #64748b;padding:8px"></div>
          <p id="gh-br"></p>
          <p>📦 एक ZIP, किंवा direct files: <input type="file" id="gh-files" multiple></p><div id="gh-list"></div>`);
        const loadRepos = async () => {
            info = null; $('#gh-br').innerHTML = ''; $('#gh-all').checked = false;
            const a = $('#gh-acc').value;
            repos = a ? (await api('/repos?account=' + encodeURIComponent(a))).repos : [];
            $('#gh-repos').innerHTML = repos.map(r => `<label style="display:block"><input type="checkbox" class="gh-r" value="${esc(r.full_name)}"> ${r.private ? '🔒' : '📁'} ${esc(r.full_name)}</label>`).join('');
            $$('.gh-r').forEach(c => { c.onchange = run(() => picked()); });
        };
        on('#gh-acc', loadRepos, 'onchange');
        on('#gh-all', async () => { $$('.gh-r').forEach(c => { c.checked = $('#gh-all').checked; }); await picked(); }, 'onchange');
        $('#gh-find').oninput = () => $$('.gh-r').forEach(c => { c.parentNode.style.display = c.value.toLowerCase().includes($('#gh-find').value.toLowerCase()) ? 'block' : 'none'; });
        on('#gh-add', async () => {
            view('<p>GitHub token:</p><input type="password" id="gh-tok" autocomplete="off"> <button class="btn" id="gh-save">Save</button> <button class="btn" id="gh-back">Back</button>');
            on('#gh-save', async () => { await api('/accounts', { token: $('#gh-tok').value }); await home(); });
            on('#gh-back', home);
        });
        on('#gh-files', async () => {
            const fd = new FormData();
            [...$('#gh-files').files].forEach(f => fd.append('files', f));
            say('⬆️ Uploading…');
            up = await api('/upload', fd);
            say(''); files();
        }, 'onchange');
        await loadRepos();
    }

    const selected = () => $$('.gh-r:checked').map(c => c.value);

    // one repo selected -> branch choice, folder suggestions and undo
    async function picked(branch) {
        info = null; $('#gh-br').innerHTML = '';
        const s = selected();
        if (s.length === 1) {
            const acc = $('#gh-acc').value;
            info = await api('/repo?' + new URLSearchParams({ account: acc, repo: s[0], branch: branch || '' }));
            $('#gh-br').innerHTML = `🌿 <select id="gh-branch">${info.branches.map(b => `<option ${b === info.branch ? 'selected' : ''}>${esc(b)}</option>`).join('')}</select> <button class="btn" id="gh-hist">⏪ Undo / Restore</button>`;
            on('#gh-branch', () => picked($('#gh-branch').value), 'onchange');
            on('#gh-hist', () => history(acc, s[0], info.branch));
        } else if (s.length) $('#gh-br').textContent = `${s.length} repos · प्रत्येकाची default branch`;
        if (up) files();
    }

    function files() {
        const dirs = info ? info.dirs : [];
        // keep ticks and folders already chosen
        const old = {};
        $$('.gh-f').forEach(r => { old[r.dataset.id + r.dataset.path] = { c: r.querySelector('.gh-t').checked, d: (r.querySelector('.gh-d') || {}).value }; });
        const rows = up.files.map(f => {
            const o = old[f.id + f.path] || {};
            const found = !up.isZip && info ? info.files.filter(p => p.split('/').pop() === f.path).map(p => p.split('/').slice(0, -1).join('/') || '/') : [];
            const d = o.d !== undefined ? o.d : (found.length === 1 ? found[0] : '');
            return `<div class="gh-f" data-id="${f.id}" data-path="${esc(f.path)}"><label><input type="checkbox" class="gh-t" ${o.c === false ? '' : 'checked'}> ${esc(f.path)}</label>${up.isZip ? '' : ` → <input class="gh-d" list="gh-dirs" value="${esc(d)}" placeholder="folder (रिकामे = main)">`}</div>`;
        }).join('');
        $('#gh-list').innerHTML = `<datalist id="gh-dirs">${dirs.map(d => `<option value="${esc(d)}">`).join('')}</datalist>${rows}
          ${up.isZip ? '' : '<p><small>एकच file अनेक folders मध्ये: wapi, utils (comma वापरा)</small></p>'}
          ${up.wrapper ? '<p>📁 Wrapper folder: <select id="gh-wrap"><option value="auto">Auto</option><option value="remove">Remove</option><option value="keep">Keep</option></select></p>' : ''}
          ${up.isZip ? '<p><label><input type="checkbox" id="gh-del"> 🗑 ZIP मध्ये नसलेल्या files delete करा</label></p>' : ''}
          <button class="btn" id="gh-prev">👁 Preview</button><div id="gh-out"></div>`;
        on('#gh-prev', preview);
    }

    // paths -> "tree" text
    function tree(r) {
        const root = {};
        for (const [list, mark] of [[r.added, '🆕'], [r.changed, '♻️'], [r.deleted, '🗑']]) for (const p of list) {
            const parts = p.split('/'), name = parts.pop();
            let n = root;
            for (const d of parts) n = n[d + '/'] || (n[d + '/'] = {});
            n[name] = mark;
        }
        const draw = (n, pad) => Object.keys(n).sort((a, b) => b.endsWith('/') - a.endsWith('/') || a.localeCompare(b))
            .map((k, i, all) => { const last = i === all.length - 1; return pad + (last ? '└── ' : '├── ') + (typeof n[k] === 'string' ? n[k] + ' ' + k : k + '\n' + draw(n[k], pad + (last ? '    ' : '│   '))); }).join('\n');
        return draw(root, '');
    }

    async function preview() {
        const targets = selected().map(repo => ({ repo, branch: info ? info.branch : '' }));
        const items = $$('.gh-f').filter(r => r.querySelector('.gh-t').checked).map(r => ({
            id: Number(r.dataset.id),
            folders: r.querySelector('.gh-d') ? r.querySelector('.gh-d').value.split(',').map(x => x.trim()) : []
        }));
        const d = await api('/preview', { account: $('#gh-acc').value, targets, items, wrap: $('#gh-wrap') && $('#gh-wrap').value, deleteMissing: !!($('#gh-del') && $('#gh-del').checked) });
        const count = d.repos.reduce((n, r) => n + (r.error || r.tooMany ? 0 : r.added.length + r.changed.length + r.deleted.length), 0);
        $('#gh-out').innerHTML = d.repos.map(r => r.error ? `<p>❌ ${esc(r.repo)}: ${esc(r.error)}</p>` :
            `<h4>${esc(r.repo)} (${esc(r.branch)})</h4><pre style="overflow:auto">${esc(tree(r) || 'बदल नाही')}</pre><small>⏭ same: ${r.unchanged}${r.tooMany ? ' · ⛔ खूप files' : ''}</small>
             ${r.conflicts.map(c => `<div>⚠️ skip: ${esc(c)}</div>`).join('')}
             ${r.lookalikes.map(l => `<div>⚠️ ${esc(l.path)} नवीन आहे; त्याच नावाची: ${esc(l.similar.join(', '))}</div>`).join('')}`).join('')
            + (count ? '<p><input id="gh-cm" placeholder="Commit message" style="width:100%"></p><button class="btn" id="gh-push">✅ Confirm & Push</button>' : '');
        if (!count) return;
        on('#gh-push', async () => {
            const dels = d.repos.reduce((n, r) => n + (r.deleted ? r.deleted.length : 0), 0);
            const names = d.repos.filter(r => !r.error).map(r => r.repo).join('\n');
            if (!confirm(`या repos वर push करायचे?\n${names}`)) return;
            if (dels && !confirm(`⚠️ ${dels} files DELETE होतील. नक्की?`)) return;
            say('🚀 Pushing…');
            const { results } = await api('/push', { planId: d.planId, message: $('#gh-cm').value, confirmDelete: dels > 0 });
            up = null;
            $('#gh-list').innerHTML = results.map(r => r.ok ? `<p>✅ <a href="${esc(r.url)}" target="_blank" rel="noopener">${esc(r.repo)}</a></p>` : `<p>❌ ${esc(r.repo)}: ${esc(r.error)}</p>`).join('');
            $('#gh-files').value = ''; say('');
        });
    }

    async function history(account, repo, branch) {
        const { commits } = await api('/history?' + new URLSearchParams({ account, repo, branch }));
        view(`<h4>${esc(repo)} (${esc(branch)})</h4>${commits.slice(0, 5).map((c, i) => `<p>${esc(c.sha.slice(0, 7))} · ${esc(c.message)} · ${esc(c.author)}${commits[i + 1] ? ` <button class="btn gh-u" data-n="${i + 1}">↩️ Undo last ${i + 1}</button>` : ''}</p>`).join('')}<button class="btn" id="gh-back">Back</button>`);
        on('#gh-back', home);
        $$('.gh-u').forEach(btn => {
            btn.onclick = run(async () => {
                const body = { account, repo, branch, n: Number(btn.dataset.n), expected: commits[0].sha };
                const d = await api('/restore', body);
                if (!confirm(`Undo ${body.n}?\nजुन्या होतील: ${d.reverted.length}\nपरत येतील: ${d.restored.length}\nकाढल्या जातील: ${d.removed.length}\n${d.removed.slice(0, 15).join('\n')}`)) return;
                await api('/restore', { ...body, confirm: true });
                await history(account, repo, branch);
                say('✅ Restore झाले');
            });
        });
    }
})();
