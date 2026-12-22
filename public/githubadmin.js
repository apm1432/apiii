/* Manage -> GitHub Push (admin). The unlock key stays in memory only. */
(function () {
    'use strict';
    let key = null, box, repos = [], up = null, info = null;
    const $ = s => box.querySelector(s), $$ = s => [...box.querySelectorAll(s)];
    const esc = s => String(s).replace(/[&<>"']/g, c => `&#${c.charCodeAt(0)};`);

    async function api(path, body) {
        const headers = { Authorization: 'Bearer ' + localStorage.getItem('jwtToken') };
        if (key) headers['X-GH-Unlock'] = key;
        const opt = { headers, method: body === null ? 'DELETE' : 'GET' };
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
        if (b) b.classList.add('busy');
        say('⏳ थांबा…');
        try { await fn(); if ($('#gh-msg') && $('#gh-msg').textContent === '⏳ थांबा…') say(''); } catch (e) { say('❌ ' + e.message); }
        if (b) { b.disabled = false; b.classList.remove('busy'); }
    };
    const on = (sel, fn, type = 'onclick') => { $(sel)[type] = run(fn); };
    const view = html => { $('#gh-body').innerHTML = html + '<p id="gh-msg" style="white-space:pre-wrap"></p>'; };

    const CSS = `#ghp{position:fixed;inset:0;z-index:9999;overflow:auto;background:var(--bg-color,#0f172a);color:var(--text-primary,#e2e8f0);padding:12px 12px 80px;line-height:1.5}
#ghp>div{max-width:720px;margin:auto}#ghp *{box-sizing:border-box}#ghp h3{font-size:1rem;margin:20px 0 6px}
#ghp input:not([type=checkbox]),#ghp select{font:inherit;padding:9px;border-radius:6px;border:1px solid #64748b;background:transparent;color:inherit;max-width:100%}#ghp option{color:#000}
#ghp .btn{width:auto;min-height:40px;margin:4px 4px 4px 0;padding:8px 14px;cursor:pointer;transition:transform .08s}
#ghp .btn:active{transform:scale(.95);filter:brightness(1.3)}#ghp .btn:disabled{opacity:.6;cursor:wait}
#ghp .busy::after{content:'';display:inline-block;width:12px;height:12px;margin-left:8px;border:2px solid;border-right-color:transparent;border-radius:50%;animation:ghs .7s linear infinite}@keyframes ghs{to{transform:rotate(1turn)}}
#ghp label{display:block;padding:5px 0;overflow-wrap:anywhere}#ghp progress{width:100%;height:12px;accent-color:#22c55e}
#ghp pre{overflow:auto}#ghp .drop{border:2px dashed #64748b;border-radius:8px;padding:14px;text-align:center}
#gh-msg{position:fixed;left:0;right:0;bottom:0;margin:0;padding:10px 16px;background:#1e293b;color:#fff;white-space:pre-wrap}#gh-msg:empty{display:none}`;
    let picks = [];
    const bar = (name, done, total, note) => `<div>${esc(name)} <small>${esc(note)}</small><progress max="${total || 1}" value="${done}"></progress></div>`;
    const result = r => r.ok ? `<p>✅ ${esc(r.repo)} ${r.url ? `<a href="${esc(r.url)}" target="_blank" rel="noopener">commit बघा</a>` : esc(r.info)}</p>` : `<p>❌ ${esc(r.repo)}: ${esc(r.error)}</p>`;
    // polls live per-repo progress while a push/revert runs
    async function watch(sel, job) {
        let live = true;
        const poll = async () => {
            try { const { progress } = await api('/progress'); if (live && $(sel)) $(sel).innerHTML = Object.entries(progress).map(([r, p]) => bar(r, p.phase === 'done' ? p.total : p.done, p.total, `${p.phase} ${p.done}/${p.total}`)).join(''); } catch (e) {}
            if (live) setTimeout(poll, 1000);
        };
        const work = job(); poll();
        try { return await work; } finally { live = false; if ($(sel)) $(sel).innerHTML = ''; }
    }
    const send = fd => new Promise((ok, no) => {
        const x = new XMLHttpRequest();
        x.open('POST', '/api/admin/github/upload');
        x.setRequestHeader('Authorization', 'Bearer ' + localStorage.getItem('jwtToken'));
        x.setRequestHeader('X-GH-Unlock', key);
        x.upload.onprogress = e => say(`⬆️ Upload ${Math.round(e.loaded / e.total * 100)}%`);
        x.onload = () => { let d = {}; try { d = JSON.parse(x.responseText); } catch (e) {} d.success ? ok(d) : no(new Error(d.message || 'Upload failed')); };
        x.onerror = () => no(new Error('Network error'));
        x.send(fd);
    });

    async function pushes() {
        const { pushes: list } = await api('/pushes');
        view(`<button class="btn" id="gh-back">← मागे</button><h3>शेवटचे ${list.length} push</h3>
          <p>एका push मधले सर्व किंवा काही repos निवडून revert करा.</p><div id="gh-prog"></div><div id="gh-res"></div>`
          + (list.map((p, i) => `<div class="gh-p"><h3>${i + 1}. 📦 ${esc(p.source || p.message)}</h3><small>${esc(p.message)}, ${esc(new Date(p.at).toLocaleString())}</small>
            ${p.items.map(x => x.status === 'ok' ? `<label><input type="checkbox" class="gh-rr" value="${esc(x.repo)}" checked> ${esc(x.repo)} (${x.files} files)</label>` : `<div>${esc(x.repo)}: ${esc(x.status)}</div>`).join('')}
            <button class="btn gh-one" data-i="${i}">↩️ निवडलेले repos revert</button>${i ? `<button class="btn gh-last" data-i="${i}">⏪ शेवटचे ${i + 1} push पूर्ण revert</button>` : ''}</div>`).join('') || '<p>अजून push नाही. Push केल्यावर इथे दिसेल.</p>'));
        on('#gh-back', home);
        const revert = body => run(async () => {
            const d = await api('/revert', body);
            const show = d.results.map(r => `${r.ok ? '✅' : '❌'} ${r.repo}: ${r.ok ? r.info : r.error}`).join('\n');
            if (!d.results.some(r => r.ok)) { $('#gh-res').innerHTML = d.results.map(result).join(''); return; }
            if (!confirm(`Revert करायचे?\n${show}`)) return;
            const out = await watch('#gh-prog', () => api('/revert', { ...body, confirm: true }));
            await pushes();
            $('#gh-res').innerHTML = out.results.map(result).join('');
            $('#gh-res').scrollIntoView();
        });
        $$('.gh-one').forEach(btn => {
            btn.onclick = ev => revert({ ids: [list[btn.dataset.i].id], repos: [...btn.parentNode.querySelectorAll('.gh-rr:checked')].map(c => c.value) })(ev);
        });
        $$('.gh-last').forEach(btn => {
            btn.onclick = revert({ ids: list.slice(0, Number(btn.dataset.i) + 1).map(p => p.id) });
        });
    }

    window.openGithubPanel = function () {
        if (!box) {
            box = document.createElement('div');
            box.id = 'ghp';
            document.head.appendChild(Object.assign(document.createElement('style'), { textContent: CSS }));
            box.innerHTML = '<div style="max-width:720px;margin:auto"><button class="btn" id="gh-x">✕ Close</button><h2>🛠 Manage · GitHub Push</h2><div id="gh-body"></div></div>';
            document.body.appendChild(box);
            $('#gh-x').onclick = () => { if (key) api('/upload', null).catch(() => {}); picks = []; key = null; up = null; box.style.display = 'none'; };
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
        picks = []; up = null;
        view(`<button class="btn" id="gh-log">⏪ Push history / Revert</button><h3>1. Account</h3><p><select id="gh-acc">${accounts.map(a => `<option>${esc(a)}</option>`).join('')}</select>
          <button class="btn" id="gh-add">➕ Add account</button></p><h3>2. Repo निवडा (एक किंवा अनेक)</h3>
          <p><label><input type="checkbox" id="gh-all"> Select all repos</label> · <input id="gh-find" placeholder="repo शोधा"></p>
          <div id="gh-repos" style="max-height:200px;overflow:auto;border:1px solid #64748b;padding:8px"></div>
          <p id="gh-br"></p>
          <h3>3. Files</h3><div class="drop" id="gh-drop">एक ZIP, किंवा अनेक files इथे drop करा<br><input type="file" id="gh-files" multiple></div><div id="gh-list"></div>`);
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
        const add = async list => {
            for (const f of list) picks = picks.filter(p => p.name !== f.name).concat(f);
            $('#gh-files').value = '';
            if (!picks.length) return;
            const fd = new FormData();
            picks.forEach(f => fd.append('files', f));
            up = await send(fd);
            say(`✅ ${picks.length} file(s) तयार`); files();
        };
        on('#gh-files', () => add([...$('#gh-files').files]), 'onchange');
        $('#gh-drop').ondragover = e => e.preventDefault();
        $('#gh-drop').ondrop = e => { e.preventDefault(); const list = [...e.dataTransfer.files]; run(() => add(list))(); };
        on('#gh-log', pushes);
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
          <h3>4. तपासा आणि push करा</h3><button class="btn" id="gh-prev">👁 Preview (अजून push होत नाही)</button><button class="btn" id="gh-clear">🗑 Files काढा</button><div id="gh-out"></div>`;
        on('#gh-prev', preview);
        on('#gh-clear', async () => { await api('/upload', null); picks = []; up = null; $('#gh-list').innerHTML = ''; });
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
            + (count ? '<p><input id="gh-cm" placeholder="Commit message" style="width:100%"></p><button class="btn" id="gh-push">✅ Confirm & Push</button><div id="gh-prog"></div>' : '');
        if (!count) return;
        on('#gh-push', async () => {
            const dels = d.repos.reduce((n, r) => n + (r.deleted ? r.deleted.length : 0), 0);
            const names = d.repos.filter(r => !r.error).map(r => r.repo).join('\n');
            if (!confirm(`या repos वर push करायचे?\n${names}`)) return;
            if (dels && !confirm(`⚠️ ${dels} files DELETE होतील. नक्की?`)) return;
            say('🚀 Pushing…');
            const { results } = await watch('#gh-prog', () => api('/push', { planId: d.planId, message: $('#gh-cm').value, confirmDelete: dels > 0 }));
            up = null; picks = [];
            $('#gh-list').innerHTML = results.map(result).join('') + '<p>Server वरच्या ZIP/files delete झाल्या.</p><button class="btn" id="gh-new">➕ पुढचा push करा</button>';
            // same repos stay ticked; only the files are reset
            on('#gh-new', async () => { $('#gh-list').innerHTML = ''; await picked(info && info.branch); say('✅ नवीन ZIP/files निवडा'); $('#gh-drop').scrollIntoView(); });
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
