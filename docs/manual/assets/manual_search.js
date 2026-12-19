/* Manual search. Works in the browser (window.ManualSearch) and in node (module.exports) for the search test. */
(function (root) {
  const norm = s => (s || '').toLowerCase();
  const human = s => String(s).replace(/_/g, ' ');
  function lev1(a, b) { if (Math.abs(a.length - b.length) > 1) return false; let i = 0, j = 0, e = 0;
    while (i < a.length && j < b.length) { if (a[i] === b[j]) { i++; j++ } else { if (++e > 1) return false; if (a.length > b.length) i++; else if (a.length < b.length) j++; else { i++; j++ } } }
    return e + (a.length - i) + (b.length - j) <= 1 }
  function score(t, toks) {
    const name = norm(t.l + ' ' + (t.n || '')), kw = norm(t.k), opn = norm((t.o || []).map(o => human(o[0])).join(' ')), txt = norm(t.t + ' ' + (t.w || '') + ' ' + (t.o || []).map(o => o[1]).join(' '));
    const nw = name.split(/[^a-z0-9]+/); let total = 0;
    for (const k of toks) { let s = 0;
      if (norm(t.l) === k) s = 100; else if (nw.includes(k)) s = 60; else if (name.includes(k)) s = 45; else if (kw.includes(k)) s = 35;
      else if (k.length > 3 && nw.some(w => lev1(w, k))) s = 25; else if (opn.includes(k)) s = 20; else if (txt.includes(k)) s = 10;
      if (!s) return 0; total += s }
    return total }
  function search(index, q, opts) {
    opts = opts || {}; q = norm(q).trim(); if (!q) return { tools: [], options: [] };
    const toks = q.split(/\s+/);
    let tools = index.tools.map(t => ({ t, s: score(t, toks) })).filter(x => x.s > 0 && (!opts.tab || x.t.tab === opts.tab)).sort((a, b) => b.s - a.s || a.t.l.length - b.t.l.length);
    const options = Object.keys(index.options).filter(o => toks.every(k => norm(human(o)).includes(k))).map(o => ({ name: o, tools: index.options[o] }));
    return { tools: tools.map(x => x.t), options };
  }
  const api = { search, norm, human };
  if (typeof module !== 'undefined' && module.exports) module.exports = api; else root.ManualSearch = api;
})(typeof window !== 'undefined' ? window : this);
