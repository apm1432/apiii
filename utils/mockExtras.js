// Injected into the Mock page: Mock 1,2,3 names, 2 confirmations to change an answer, attempted marks, Solve & Tag leaderboard.
module.exports = String.raw`/*mock-shim:extras*/
(function () {
  var admin = !!(window.__mockCtx && window.__mockCtx.isAdmin);
  var real = {};
  function number(list) {
    return list.map(function (p, i) {
      if (!real[p.id] || !/^Mock \d+( · |$)/.test(p.title)) real[p.id] = p.title;
      return Object.assign({}, p, { title: 'Mock ' + (i + 1) + (admin ? ' · ' + real[p.id] : '') });
    });
  }
  var merge = mergePapers;
  mergePapers = function (a, b) { return number(merge(a, b)); };
  PAPERS = number(PAPERS);

  function done(p) { return p.questions.filter(function (q) { var s = userState[q.id]; return s && s.status && s.status !== 'none'; }).length; }
  function mark() {
    ['paperSelect', 'examPaperSelect', 'lbPaperSelect'].forEach(function (id) {
      var sel = document.getElementById(id); if (!sel) return;
      Array.prototype.forEach.call(sel.options, function (o) {
        var p = PAPERS.find(function (x) { return String(x.id) === o.value; }); if (!p) return;
        var n = done(p), text = (n ? '✅ ' : '') + p.title + (n ? ' [' + n + '/' + p.questions.length + ']' : ' (' + p.questions.length + ' Qs)');
        if (o.textContent !== text) o.textContent = text;
      });
    });
  }

  document.addEventListener('click', function (e) {
    var b = e.target.closest && e.target.closest('#questionsList button[data-act]');
    if (!b || (b.dataset.act !== 'opt' && b.dataset.act !== 'tag')) return;
    var s = userState[b.dataset.id];
    if (s && s.status && s.status !== 'none') {
      if (!confirm('हे उत्तर आधीच नोंदवले आहे. बदलायचे आहे का?') || !confirm('नक्की बदलायचे? तुमचा score आणि leaderboard बदलेल.')) { e.stopPropagation(); e.preventDefault(); return; }
    }
    setTimeout(mark, 0);
  }, true);

  function panel() {
    var wrap = document.getElementById('lbTableWrap'), sel = document.getElementById('lbPaperSelect'); if (!wrap || !sel) return;
    var box = document.getElementById('solveTagBoard');
    if (!box) { box = document.createElement('div'); box.id = 'solveTagBoard'; box.style.cssText = 'margin-top:18px;overflow-x:auto'; wrap.parentNode.insertBefore(box, wrap.nextSibling); }
    leaderboardRows.forEach(function (r) { var p = PAPERS.find(function (x) { return x.id === r.paperId; }); if (p) r.paperTitle = p.title; });
    var all = {};
    leaderboardRows.forEach(function (r) {
      if (sel.value !== 'overall' && r.paperId !== sel.value) return;
      var a = all[r.userKey] || (all[r.userKey] = { name: String(r.displayName).split('~')[0], right: 0, wrong: 0, tukka: 0, net: 0 });
      a.right += +r.right || 0; a.wrong += +r.wrong || 0; a.tukka += +r.tukka || 0; a.net += +r.net || 0;
    });
    var rows = Object.keys(all).map(function (k) { return all[k]; }).filter(function (a) { return a.right + a.wrong + a.tukka; }).sort(function (x, y) { return y.net - x.net; });
    box.innerHTML = '<h3>📝 Solve &amp; Tag (timer शिवाय)</h3>' + (rows.length ? '<table style="width:100%;text-align:center;border-collapse:collapse"><tr><th>#</th><th>नाव</th><th>✅</th><th>❌</th><th>🎲</th><th>Score</th></tr>' +
      rows.map(function (a, i) { return '<tr><td>' + (i + 1) + '</td><td>' + escapeHtml(a.name) + '</td><td>' + a.right + '</td><td>' + a.wrong + '</td><td>' + a.tukka + '</td><td><b>' + a.net.toFixed(2) + '</b></td></tr>'; }).join('') + '</table>' : '<p>अजून कोणाचा score नाही.</p>');
  }

  ['paperSelect', 'examPaperSelect', 'lbPaperSelect'].forEach(function (id) { var s = document.getElementById(id); if (s) new MutationObserver(mark).observe(s, { childList: true }); });
  var w = document.getElementById('lbTableWrap'); if (w) new MutationObserver(panel).observe(w, { childList: true });
  initSelectors(); renderQuestions(); mark();
})();
`;
