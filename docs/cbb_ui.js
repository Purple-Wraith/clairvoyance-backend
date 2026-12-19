/* NCAAB tab (ledger tag CBB).  Reads only this site's own data files; never a sports-data provider.  Simulation runs in a Web
   Worker on cbb_engine.js.  Locking goes through the app's lockPick(); settlement reads cbb_schedule.json.                      */
(function () {
  'use strict';
  var E = window.CBBEngine;
  var S = { cfg: null, sched: null, teams: null, shadow: null, val: null, ana: null, trial: null, adj: {}, loadedAt: 0, loading: null,
            view: 'games', day: null, conf: 'all', open: null, trials: null,
            dists: {}, sens: {}, queue: [], job: null, worker: null, rec: { conf: 'all', market: 'all', venue: 'all', band: 'all', model: 'all', season: 'season' } };

  var esc = function (s) { return window._escHtml ? _escHtml(s) : String(s == null ? '' : s).replace(/[&<>"']/g, function (c) { return '&#' + c.charCodeAt(0) + ';'; }); };
  var say = function (m, c) { try { toast(m, c); } catch (e) { /* no toast outside the app */ } };
  var $ = function (id) { return document.getElementById(id); };
  var pct = function (p, d) { return p == null ? '—' : (p * 100).toFixed(d == null ? 1 : d) + '%'; };
  var signed = function (v, d) { return (v > 0 ? '+' : '') + v.toFixed(d == null ? 1 : d); };
  var american = function (v) { return v == null ? '—' : (v > 0 ? '+' : '') + Math.round(v); };
  var mt = function (iso) { try { return new Date(iso).toLocaleString('en-US', { timeZone: 'America/Denver', month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' }) + ' MT'; } catch (e) { return String(iso || ''); } };
  var mtDay = function (iso) { return new Date(iso).toLocaleDateString('sv-SE', { timeZone: 'America/Denver' }); };
  var store = function (k, v) { try { if (v === undefined) return JSON.parse(localStorage.getItem(k) || '{}'); localStorage.setItem(k, JSON.stringify(v)); } catch (e) { return {}; } };

  /* ── data ─────────────────────────────────────────────────────────────────────────────────────────────────────── */
  function getJSON(name) { return fetch(name, { cache: 'no-cache' }).then(function (r) { return r.ok ? r.json() : null; }).catch(function () { return null; }); }
  function load(force) {
    if (S.loading) return S.loading;
    if (!force && S.sched && Date.now() - S.loadedAt < 10 * 60000) return Promise.resolve();
    S.loading = Promise.all(['cbb_config.json', 'cbb_schedule.json', 'cbb_teams.json', 'cbb_shadow.json', 'cbb_validation.json', 'cbb_trial.json'].map(getJSON))
      .then(function (r) {
        S.cfg = r[0] || S.cfg; S.sched = r[1] || S.sched; S.teams = r[2] || S.teams; S.shadow = r[3] || S.shadow; S.val = r[4] || S.val; S.trial = r[5] || S.trial; S.scales = null; S._dupNames = null;
        S.loadedAt = Date.now(); S.loading = null;
      });
    return S.loading;
  }
  function team(id) { return (S.teams && S.teams.teams[id]) || null; }
  function scheduled(id, what) {                  /* name of an opponent the team file does not hold */
    var games = (S.sched && S.sched.games) || [];
    for (var i = 0; i < games.length; i++) {
      if (games[i].home === id && games[i]['home' + what]) return games[i]['home' + what];
      if (games[i].away === id && games[i]['away' + what]) return games[i]['away' + what];
    }
    return '';
  }
  function teamName(id) {
    var t = team(id);
    if (!t) return scheduled(id, 'Name') || 'Team ' + id;
    if (!S._dupNames) {
      var seen = {}; S._dupNames = {};
      Object.keys(S.teams.teams).forEach(function (k) { var n = S.teams.teams[k].name; if (seen[n]) S._dupNames[n] = 1; seen[n] = 1; });
    }
    return S._dupNames[t.name] ? t.full : t.name;
  }
  function confName(id) {
    var c = S.teams && S.teams.conferences && S.teams.conferences[id];
    return c ? (c.name || c) : '';
  }
  function logo(id) { return '<img src="https://a.espncdn.com/i/teamlogos/ncaa/500/' + encodeURIComponent(id) + '.png" width="34" height="34" loading="lazy" alt="" style="vertical-align:middle;margin-right:6px" onerror="this.remove()">'; }
  function gameById(id) { return ((S.sched && S.sched.games) || []).find(function (g) { return g.id === id; }) || null; }

  /* ── prices ───────────────────────────────────────────────────────────────────────────────────────────────────── */
  function priceFor(g) {
    var m = store('cbb_manual')[g.id];
    if (m) return Object.assign({ manual: true }, m);
    return g.odds || null;
  }
  function priceAgeHours(o) { return o && o.at ? (Date.now() - Date.parse(o.at)) / 3600000 : Infinity; }
  /* both sides of the three markets for one price, with names.  Spread lines are the HOME spread. */
  function sidesOf(g, o) {
    var h = teamName(g.home), a = teamName(g.away);
    return E.marketSides(o).map(function (s) {
      if (s.market === 'ml') { s.betOn = s.side === 'home' ? h : a; s.label = s.betOn + ' ML'; }
      else if (s.market === 'spread') { s.label = (s.side === 'home' ? h : a) + ' ' + signed(s.side === 'home' ? s.line : -s.line); s.betOn = s.label; }
      else { s.label = (s.side === 'over' ? 'OVER ' : 'UNDER ') + s.line.toFixed(1); s.betOn = s.label; }
      return s;
    });
  }

  /* ── eligibility and suppression ──────────────────────────────────────────────────────────────────────────────── */
  function gateOf(g) {
    var h = team(g.home), a = team(g.away), G = (S.cfg && S.cfg.gates) || {};
    var n = Math.min(h ? h.n : 0, a ? a.n : 0);
    return { n: n, name: n < G.collectBelow ? 'collect' : n < G.experimentalBelow ? 'experimental' : n < G.reviewBelow ? 'review' : 'evaluate' };
  }
  function evaluateSide(g, o, dist, s, gate) {
    var rec = (S.cfg && S.cfg.recommend) || {}, sens = S.sens[dist.hash + '|' + s.market + '|' + s.line];
    var r = E.assess({
      dist: dist, side: s, gate: gate, gates: S.cfg.gates, recommend: rec, carried: !!(o && o.carried), ageHours: o ? priceAgeHours(o) : null,
      started: Date.parse(g.date) <= Date.now() || g.state !== 'pre', postponed: g.status === 'STATUS_POSTPONED' || g.status === 'STATUS_CANCELED',
      flips: s.assumed ? null : (sens && sens[s.side]) || null,
      cap: window._capMktP ? function (p, betType, side) { return _capMktP(p, betType, 'CBB', betType === 'OU' ? side : null); } : null,
      tier: window.tier ? function (p, e, betType) { return tier(p, e, betType); } : null
    });
    /* a hand-adjusted line has no market price to disagree with */
    if (s.assumed) { r.why = r.why.filter(function (w) { return w.indexOf('from the market') < 0; }); r.market = null; }
    if (rec.allowLock === false) r.why.push('locking is turned off for NCAAB');
    r.sensReady = s.assumed || !!sens;
    return r;
  }
  function actionable(r, s) { return !r.why.length && r.sensReady && r.ev != null && r.grade > 0; }

  /* ── simulation queue ─────────────────────────────────────────────────────────────────────────────────────────── */
  function snapshotOf(g) { return E.buildSnapshot(S.teams, S.cfg, g); }
  function distKey(snap, trials) { return E.snapshotHash(snap) + '|' + E.VERSION + '|' + trials; }
  function marketsFor(g, o) {
    var m = [];
    if (o && o.spread != null) m.push({ market: 'spread', side: 'home', line: o.spread });
    if (o && o.total != null) m.push({ market: 'total', side: 'over', line: o.total });
    if (o && (o.homeML || o.awayML)) m.push({ market: 'ml', side: 'home', line: 0 });
    return m;
  }
  function storeSens(hash, markets, sens) {
    var other = { home: 'away', away: 'home', over: 'under', under: 'over' };
    markets.forEach(function (m, i) {
      var rec = S.sens[hash + '|' + m.market + '|' + m.line] || {};
      rec[m.side] = sens.flips[i]; rec[other[m.side]] = sens.flips[i]; rec.rows = sens.rows.map(function (r) { return { name: r.name, delta: r.delta[i] }; });
      S.sens[hash + '|' + m.market + '|' + m.line] = rec;
    });
  }
  function need(g, trials) {
    var snap = snapshotOf(g);
    if (!snap || gateOf(g).name === 'collect') return null;
    var key = distKey(snap, trials), o = priceFor(g);
    var markets = marketsFor(g, o).filter(function (m) { return !S.sens[E.snapshotHash(snap) + '|' + m.market + '|' + m.line]; });
    if (S.dists[key] && !markets.length) return S.dists[key];
    if (!(S.job && S.job.key === key && S.job.markets.length >= markets.length)) {
      S.queue = S.queue.filter(function (j) { return j.key !== key; });
      var job = { key: key, gid: g.id, snapshot: snap, trials: trials, markets: markets };
      if (S.open === g.id) S.queue.unshift(job); else S.queue.push(job);     /* the game being looked at goes first */
    }
    pump();
    return S.dists[key] || null;
  }
  function finish(job, msg) {
    if (msg.dist) { S.dists[job.key] = { dist: msg.dist, summary: msg.summary }; if (msg.sensitivity) storeSens(msg.dist.hash, job.markets, msg.sensitivity); }
    S.job = null;
    try { paintGame(job.gid); } catch (e) { console.warn('NCAAB card:', e); }   /* one bad card must not stall the queue */
    pump();
  }
  function runHere(job) {
    setTimeout(function () {
      if (S.job !== job) return;
      var dist = E.simulate(job.snapshot, job.trials);
      finish(job, { dist: dist, summary: E.summarize(dist), sensitivity: job.markets.length ? E.sensitivity(job.snapshot, job.markets) : null });
    }, 0);
  }
  function pump() {
    if (S.job || !S.queue.length) return;
    var job = S.job = S.queue.shift();
    try {
      if (!S.worker) {
        S.worker = new Worker('cbb_engine.js');
        S.worker.onmessage = function (ev) {
          var m = ev.data, j = S.job;
          if (!j || m.id !== j.key) return;
          if (m.progress != null) { var el = $('cbbprog-' + j.gid); if (el) el.textContent = 'Simulating: ' + m.progress.toLocaleString() + ' of ' + m.total.toLocaleString() + ' trials'; return; }
          if (m.error) { say('NCAAB simulation failed: ' + m.error, '#ff1a1a'); S.job = null; pump(); return; }
          finish(j, m);
        };
        S.worker.onerror = function () { S.worker = null; S.noWorker = true; if (S.job) runHere(S.job); };
      }
      if (S.noWorker) return runHere(job);
      S.worker.postMessage({ id: job.key, snapshot: job.snapshot, trials: job.trials, markets: job.markets });
    } catch (e) { S.noWorker = true; runHere(job); }
  }
  function cancel() {
    if (S.worker) { S.worker.terminate(); S.worker = null; }
    var j = S.job; S.job = null; S.queue = [];
    if (j) { S.trials = null; paintGame(j.gid); say('Simulation cancelled'); }
  }
  var baseTrials = function () { return (S.cfg && S.cfg.model && S.cfg.model.defaultTrials) || 10000; };

  /* ── lock and settle ──────────────────────────────────────────────────────────────────────────────────────────── */
  var band = function (d) { return d == null ? '—' : d < 1.5 ? 'under -200' : d < 1.8333 ? '-200 to -121' : d <= 2 ? '-120 to +100' : d <= 3 ? '+101 to +200' : 'over +200'; };
  function lockSide(gid, key) {
    var g = gameById(gid); if (!g) return;
    var snap = snapshotOf(g), o = priceFor(g), trials = S.open === gid && S.trials ? S.trials : baseTrials();
    var res = snap && (S.dists[distKey(snap, trials)] || S.dists[distKey(snap, baseTrials())]);
    if (!res) return say('Still simulating this game');
    var s = viewOf(g, res.summary).by(key); if (!s) return;
    var gate = gateOf(g), r = evaluateSide(g, o, res.dist, s, gate);
    if (r.why.length) return say('Not actionable: ' + r.why[0], '#ff9000');
    if (!r.sensReady) return say('Sensitivity check still running');
    if (!s.assumed && r.grade < 1) return say('Below the LEAN bar: not a recommendation', '#ff9000');
    if (gate.name === 'review' && !confirm('Only ' + gate.n + ' games of data for one of these teams. Lock anyway?')) return;
    var meta = { startMs: Date.parse(g.date), cbbGameId: g.id,
                 cbb: { season: S.cfg.season, model: res.dist.version, conf: (team(g.home) || {}).conf || '', awayConf: (team(g.away) || {}).conf || '',
                        confName: confName((team(g.home) || {}).conf), venue: g.neutral ? 'neutral' : (s.side === 'away' ? 'away' : s.side === 'home' ? 'home' : 'total'),
                        line: s.market === 'ml' ? null : s.line, price: s.price, book: s.assumed ? 'assumed' : o.provider || '', priceAt: s.assumed ? '' : o.at || '', manual: !!o.manual || !!s.assumed,
                        band: band(r.dec), marketProb: r.market, gate: gate.name, trials: res.dist.trials, hash: res.dist.hash } };
    if (s.assumed) say('Adjusted line: price assumed -110', '#ff9000');
    lockPick(teamName(g.home), teamName(g.away), 'CBB', s.betOn, +r.p.toFixed(4), american(s.price), r.dec, mtDay(g.date), 'manual', s.betType, meta);
    paintGame(gid, true);
  }

  function gradePick(p, g) {
    var hs = g.hs, as = g.as, on = String(p.betOn || ''), h = teamName(g.home), a = teamName(g.away), m;
    var flip = p.hA !== h && p.hA === a;
    if ((m = /^(OVER|UNDER)\s+(\d+(?:\.\d+)?)$/i.exec(on))) {
      var d = hs + as - parseFloat(m[2]);
      return d === 0 ? 'push' : ((m[1].toUpperCase() === 'OVER') === (d > 0) ? 'win' : 'loss');
    }
    if ((m = /^(.+?)\s+([+-]\d+(?:\.\d+)?)$/.exec(on))) {
      var t = m[1].trim(), mine = t === h ? hs - as : t === a ? as - hs : null;
      if (mine == null) return null;
      var c = mine + parseFloat(m[2]);
      return c > 0 ? 'win' : c < 0 ? 'loss' : 'push';
    }
    var side = on.replace(/ ML$/, '');
    if (side === h) return hs > as ? 'win' : 'loss';
    if (side === a) return as > hs ? 'win' : 'loss';
    return flip ? null : null;
  }
  window.autoSettleCBB = async function () {
    var preds = getP();
    var mine = preds.filter(function (p) { return p.outcome === 'pending' && window._normSport(p) === 'CBB'; });
    if (!mine.length) return;                                   /* nothing pending: no request at all */
    await load(true);
    if (!S.sched || !S.teams) return;
    var changed = false;
    mine.forEach(function (p) {
      var g = p.cbbGameId ? gameById(p.cbbGameId) : (S.sched.games || []).find(function (x) {
        return mtDay(x.date) === p.date && [teamName(x.home), teamName(x.away)].indexOf(p.hA) >= 0 && [teamName(x.home), teamName(x.away)].indexOf(p.awA) >= 0;
      });
      if (!g || g.state !== 'post' || g.hs == null || g.as == null) return;
      var out = gradePick(p, g);
      if (!out) return;
      p.outcome = out; p.settledAt = Date.now(); p.hScore = g.hs; p.aScore = g.as; changed = true;
      say('✓ AUTO-SETTLED: ' + p.betOn + ' ' + out.toUpperCase(), out === 'win' ? '#00e644' : out === 'loss' ? '#ff1a1a' : '#ff9000');
      try { notifySettlement(p.betOn, out); } catch (e) { /* optional */ }
    });
    if (changed) { saveP(preds); try { updHdr(); } catch (e) { /* header not built */ } }
  };

  var GATE_TXT = { collect: 'COLLECTING DATA', experimental: 'EXPERIMENTAL SAMPLE', review: 'EXTRA REVIEW', evaluate: '' };

  /* ── matches view: the app's standard game card (same parts as the NBA and football cards) ──────────────────────── */
  var GRADE = ['SKIP', 'LEAN', 'OPTIMAL', 'PREMIUM'];
  var EDGE = 'rgba(255,221,0,.4)';
  var mono = 'font-family:var(--mono);font-size:13px;color:var(--t3);letter-spacing:.5px';
  var half = function (v) { return Math.round(v * 2) / 2; };
  var halfUp = function (v) { return window._forceHalfLine ? parseFloat(_forceHalfLine(v)) : half(v); };   /* the app's helper returns text */
  function abbr(id) { var t = team(id); return (t ? t.abbr : scheduled(id, 'Abbr')) || teamName(id); }
  function tlogo(id, side, size, ring) {
    if (!window._teamLogoHTML) return '';
    return _teamLogoHTML('ncaab', abbr(id), side, size, { name: teamName(id), ring: ring, url: 'https://a.espncdn.com/i/teamlogos/ncaa/500/' + encodeURIComponent(id) + '.png' });
  }

  function upcoming() {
    var cut = Date.now() - 4 * 3600000;
    return ((S.sched && S.sched.games) || []).filter(function (g) { return g.state === 'pre' && Date.parse(g.date) > cut; });
  }
  function filtered() {
    var ids = S.cfg.conferences;
    var wanted = ids.primary.concat(ids.secondary).map(function (c) { return c.id; });
    return upcoming().filter(function (g) {
      var h = team(g.home), a = team(g.away);
      if (mtDay(g.date) !== S.day) return false;
      if (S.conf === 'all') return true;
      if (S.conf === 'main') return wanted.indexOf((h || {}).conf) >= 0 || wanted.indexOf((a || {}).conf) >= 0;
      return (h || {}).conf === S.conf || (a || {}).conf === S.conf;
    });
  }

  function evidenceHTML() {
    var v = S.val, b = v && v.holdout && v.holdout.onPricedGames;
    if (!b || !b.model.winProb || !b.marketClose.winProb) return '<div class="card" style="border-left:2px solid var(--hc);margin-bottom:10px"><div style="' + mono + '">TRIAL. This model has not been validated yet. Treat every number as experimental.</div></div>';
    var worse = b.model.winProb.brier > b.marketClose.winProb.brier;
    return '<div class="card" style="border-left:2px solid ' + (worse ? 'var(--hc)' : 'var(--nc)') + ';margin-bottom:10px"><div style="' + mono + ';line-height:1.6">' +
      '<b style="color:var(--t)">TRIAL · ' + (worse ? 'NO PROVEN EDGE.' : 'EARLY EVIDENCE ONLY.') + '</b> On ' + b.model.winProb.n + ' held-out 2026-27 games the model’s win-probability error (Brier) was ' +
      b.model.winProb.brier.toFixed(3) + ' against ' + b.marketClose.winProb.brier.toFixed(3) + ' for the closing market, and its margin miss averaged ' +
      b.model.points.marginMae.toFixed(1) + ' points against ' + b.marketClose.points.marginMae.toFixed(1) + '. Lower is better. A grade here is the model’s opinion, not proof of value.</div></div>';
  }

  /* What the card shows right now: the posted (or hand-entered) lines, or the model's own when there is none, plus any -/+ adjustment. */
  function viewOf(g, x) {
    var o = priceFor(g), adj = S.adj[g.id] || {};
    var postedSp = o && o.spread != null ? o.spread : null, postedOu = o && o.total != null ? o.total : null;
    var baseSp = postedSp != null ? postedSp : halfUp(-x.margin.median), baseOu = postedOu != null ? postedOu : halfUp(x.total.median);
    var fav = baseSp < 0 ? 'home' : baseSp > 0 ? 'away' : (x.pHome >= .5 ? 'home' : 'away');
    var favLine = adj.sp != null ? adj.sp : -Math.abs(baseSp);
    var homeLine = fav === 'home' ? favLine : -favLine;
    var ou = adj.ou != null ? adj.ou : baseOu;
    var spAdj = adj.sp != null && homeLine !== baseSp, ouAdj = adj.ou != null && ou !== baseOu;
    var ml = { home: o && o.homeML, away: o && o.awayML };
    var sides = E.marketSides({
      homeML: ml.home, awayML: ml.away,
      spread: homeLine,
      spreadHomeOdds: spAdj ? -110 : (postedSp != null ? o.spreadHomeOdds : null), spreadAwayOdds: spAdj ? -110 : (postedSp != null ? o.spreadAwayOdds : null),
      total: ou,
      overOdds: ouAdj ? -110 : (postedOu != null ? o.overOdds : null), underOdds: ouAdj ? -110 : (postedOu != null ? o.underOdds : null)
    });
    if (!ml.home && !ml.away) sides = E.marketSides({ homeML: 1, awayML: 1 }).map(function (s) { s.price = null; s.other = null; return s; }).concat(sides);
    var H = abbr(g.home), A = abbr(g.away);
    sides.forEach(function (s) {
      s.assumed = (s.market === 'spread' && spAdj) || (s.market === 'total' && ouAdj);
      if (s.market === 'ml') { s.label = (s.side === 'home' ? H : A) + ' ML'; s.betOn = teamName(s.side === 'home' ? g.home : g.away); }
      else if (s.market === 'spread') { var mine = s.side === 'home' ? s.line : -s.line; s.label = (s.side === 'home' ? H : A) + ' ' + signed(mine); s.betOn = teamName(s.side === 'home' ? g.home : g.away) + ' ' + signed(mine); }
      else { s.label = (s.side === 'over' ? 'OVER ' : 'UNDER ') + s.line.toFixed(1); s.betOn = s.label; }
    });
    return { o: o, sides: sides, fav: fav, favLine: favLine, homeLine: homeLine, ou: ou, spAdj: spAdj, ouAdj: ouAdj,
             spModel: postedSp == null && !spAdj, ouModel: postedOu == null && !ouAdj,
             by: function (key) { return sides.find(function (s) { return s.key === key; }); } };
  }

  function chipHTML(g, v, dist, gate, s, x) {
    var r = evaluateSide(g, v.o, dist, s, gate), ok = actionable(r, s);
    var c = window.chipC ? chipC(r.p, ok ? r.ev : -1) : { c: 'chip-h', pl: 'ph', lb: '// SKIP' };
    if (!ok) c = { c: 'chip-h', pl: 'ph', lb: '// SKIP' };
    var price = s.price ? american(s.price) : '—';   /* never dress the model's own number up as a market price */
    return '<div class="' + c.c + ' chip" style="flex:1" role="button" tabindex="0" onclick="cbbUI.lock(\'' + g.id + '\',\'' + s.key + '\')"><div class="cht">ML ' + esc(abbr(s.side === 'home' ? g.home : g.away)) + '</div>' +
      '<div class="cho">' + price + '</div><div class="chp">' + pct(r.p) + '</div><div class="cgrade"><span class="pill ' + c.pl + '">' + c.lb + '</span></div>' + (window._highHitBadgeHTML ? _highHitBadgeHTML(r.p) : '') + '</div>';
  }

  var ADJ_BTN = 'font-family:var(--mono);font-size:16px;width:22px;height:22px;display:flex;align-items:center;justify-content:center;background:rgba(255,255,255,.06);border:1px solid rgba(255,255,255,.15);color:rgba(220,190,255,.7);border-radius:2px;cursor:pointer;flex-shrink:0';
  var LINE_IN = 'width:76px;background:rgba(0,0,0,.5);border:1px solid rgba(255,255,255,.15);color:var(--t);font-family:var(--mono);font-size:16px;padding:2px 4px;border-radius:2px;text-align:center';
  var SIDE_BTN = 'font-size:13px;padding:2px 6px;background:rgba(255,255,255,.06);border:1px solid rgba(255,255,255,.16);color:var(--t);border-radius:2px;cursor:pointer';
  var BOX = 'flex:2;background:rgba(0,0,0,.3);border:1px solid rgba(255,255,255,.16);border-radius:3px;display:flex;flex-direction:column;align-items:center';

  function boxGrade(g, v, dist, gate, keys, names, adjusted) {
    if (adjusted) return '<div class="cgrade cgrade2"><span class="pill pbx ph">ADJ. LINE · PRICE ASSUMED -110</span></div>';
    var mkts = keys.map(function (k, i) { var s = v.by(k), r = evaluateSide(g, v.o, dist, s, gate); return { side: names[i], label: s.label, tierN: actionable(r, s) ? r.grade : 0 }; });
    return window._boxGradeHTML ? _boxGradeHTML({ mkts: mkts }, [names[0]], [names[1]]) : '';
  }
  function stepper(g, which, value) {
    return '<div style="display:flex;align-items:center;gap:2px"><button onclick="event.stopPropagation();cbbUI.adj(\'' + g.id + '\',\'' + which + '\',-0.5)" style="' + ADJ_BTN + '">−</button>' +
      '<input type="number" step="0.5" value="' + value + '" id="cbb' + which + '-' + g.id + '" aria-label="' + (which === 'sp' ? 'Spread line' : 'Total line') + '" style="' + LINE_IN + '" onchange="cbbUI.setLine(\'' + g.id + '\',\'' + which + '\',this.value)">' +
      '<button onclick="event.stopPropagation();cbbUI.adj(\'' + g.id + '\',\'' + which + '\',0.5)" style="' + ADJ_BTN + '">+</button></div>';
  }
  function spreadBox(g, v, dist, gate) {
    var favKey = v.fav === 'home' ? 'spH' : 'spA', dogKey = v.fav === 'home' ? 'spA' : 'spH';
    var favId = v.fav === 'home' ? g.home : g.away, dogId = v.fav === 'home' ? g.away : g.home;
    var btn = function (key, id, line) {
      return '<button onclick="event.stopPropagation();cbbUI.lock(\'' + g.id + '\',\'' + key + '\')" style="flex:1;font-size:13px;padding:2px 3px;background:rgba(255,255,255,.06);border:1px solid rgba(255,255,255,.16);color:var(--t);border-radius:2px;cursor:pointer;text-align:center"><div>' +
        esc(abbr(id)) + '</div><div style="font-size:11px;opacity:.85">' + signed(line) + '</div></button>';
    };
    return '<div class="gbox" style="' + BOX + ';padding:4px 5px;gap:2px"><div style="font-family:var(--mono);font-size:13px;color:var(--t3);letter-spacing:1px">SPREAD' + (v.spModel ? ' · MODEL' : '') + '</div>' +
      stepper(g, 'sp', v.favLine) + '<div style="display:flex;gap:2px;width:100%">' + btn(favKey, favId, v.favLine) + btn(dogKey, dogId, -v.favLine) + '</div>' +
      boxGrade(g, v, dist, gate, [favKey, dogKey], ['sprdFav', 'sprdDog'], v.spAdj) + '</div>';
  }
  function totalBox(g, v, dist, gate) {
    var btn = function (key, text) { return '<button onclick="event.stopPropagation();cbbUI.lock(\'' + g.id + '\',\'' + key + '\')" style="' + SIDE_BTN + '">' + text + '</button>'; };
    return '<div class="gbox gbox2" style="' + BOX + ';padding:5px 6px;gap:3px"><div style="font-family:var(--mono);font-size:13px;color:var(--t3);letter-spacing:1px">O/U LINE' + (v.ouModel ? ' · MODEL' : '') + '</div>' +
      stepper(g, 'ou', v.ou.toFixed(1)) + '<div style="display:flex;gap:3px">' + btn('ov', '▲ OVER') + btn('un', '▼ UNDER') + '</div>' +
      boxGrade(g, v, dist, gate, ['ov', 'un'], ['over', 'under'], v.ouAdj) + '</div>';
  }

  /* ── COMPARE panel ──────────────────────────────────────────────────────────────────────────────────────────────── */
  function scaled(get, value, lowerIsBetter) {
    if (value == null) return 50;
    var key = String(get), list = (S.scales = S.scales || {})[key];
    if (!list) {
      list = S.scales[key] = Object.keys(S.teams.teams).map(function (k) { return get(S.teams.teams[k]); }).filter(function (v) { return v != null; }).sort(function (a, b) { return a - b; });
    }
    if (list.length < 2) return 50;
    var lo = 0, hi = list.length;
    while (lo < hi) { var mid = (lo + hi) >> 1; if (list[mid] < value) lo = mid + 1; else hi = mid; }
    var p = 100 * lo / (list.length - 1);
    return Math.max(4, Math.min(100, lowerIsBetter ? 100 - p : p));
  }
  var rate = function (side, k) { return function (t) { return t.rates && t.rates[side] ? t.rates[side][k] : null; }; };
  var field = function (k) { return function (t) { return t[k]; }; };
  var AXES = {
    MATCHUP: [['Off Rating', field('adjO')], ['Def Rating', field('adjD'), 1], ['Net Rating', field('net')], ['Tempo', field('adjT')], ['eFG%', rate('off', 'efg')], ['Ball security', rate('off', 'tov'), 1]],
    OFFENSE: [['Off Rating', field('adjO')], ['eFG%', rate('off', 'efg')], ['3P%', rate('off', 'fg3')], ['ORB%', rate('off', 'orb')], ['FT Rate', rate('off', 'ftr')], ['Ball security', rate('off', 'tov'), 1]],
    DEFENSE: [['Def Rating', field('adjD'), 1], ['eFG% Allowed', rate('def', 'efg'), 1], ['Forced TOV%', rate('def', 'tov')], ['DRB%', rate('off', 'drb')], ['3P% Allowed', rate('def', 'fg3'), 1], ['FT Rate Allowed', rate('def', 'ftr'), 1]]
  };
  function compareTabsHTML(g) {
    var h = team(g.home), a = team(g.away), uid = 'cbb_' + g.id, H = abbr(g.home), A = abbr(g.away);
    var tabs = Object.keys(AXES).map(function (name) {
      var ax = AXES[name], vals = function (t) { return ax.map(function (x) { return scaled(x[1], x[1](t), x[2]); }); };
      return { label: name, svg: _matchupRadarSVG(ax.map(function (x) { return x[0]; }), vals(h), vals(a), uid + '_' + name[0]) };
    });
    var F = _cmpFmt, p = function (v) { return v == null ? null : v * 100; };
    var row = function (lbl, get, fmt, dir, scale) { return _cmpRow(lbl, get(a), get(h), fmt, dir, scale); };
    var prow = function (lbl, get, dir, scale) { return _cmpRow(lbl, p(get(a)), p(get(h)), F.p1, dir, scale); };
    tabs.push({ label: 'STATS', svg: _cmpStatsHTML(A, H, [
      { lbl: 'RECORD (THIS SEASON)', a: a.record[0] + '-' + a.record[1], h: h.record[0] + '-' + h.record[1], txt: 1 },
      row('ADJ. OFFENSE', field('adjO'), F.f1, 1, 8), row('ADJ. DEFENSE', field('adjD'), F.f1, -1, 8), row('ADJ. NET', field('net'), F.s1, 1, 10), row('PACE', field('adjT'), F.f1, 0, 5),
      row('STRENGTH OF SCHEDULE', field('sos'), F.s1, 1, 6),
      prow('EFFECTIVE FG %', rate('off', 'efg'), 1, 6), prow('TURNOVER %', rate('off', 'tov'), -1, 4), prow('OFFENSIVE REB %', rate('off', 'orb'), 1, 7), prow('FREE-THROW RATE', rate('off', 'ftr'), 1, 10),
      prow('OPP EFFECTIVE FG %', rate('def', 'efg'), -1, 6), prow('OPP TURNOVER %', rate('def', 'tov'), 1, 4), prow('DEFENSIVE REB %', rate('off', 'drb'), 1, 6)
    ], 'This season only. Ratings are built here from current results.') });
    var games = function (t) { return (t.recent || []).slice().reverse().map(function (r) { return { date: r.day, home: r.site === 'H', opp: r.opp, gf: r['for'], ga: r.against, win: r['for'] > r.against, draw: false }; }); };
    tabs.push({ label: 'FORM', svg: _cmpFormHTML(A, H, games(a), games(h), games(a), games(h), 'Last six completed games this season. Display only.', { gf: 'PF', ga: 'PA', dec: 1 }) });
    return _radarTabPanelHTML(uid, tabs);
  }
  function compareHTMLPanel(g) {
    var uid = 'cbb_' + g.id, body = '';
    try { body = compareTabsHTML(g); } catch (e) { body = '<div style="' + mono + '">No comparison for this matchup yet.</div>'; }
    return '<div id="radar_' + uid + '" style="display:none;padding:8px 10px 4px;border-bottom:1px solid rgba(255,221,0,.12)"><div style="display:flex;justify-content:center;gap:14px;margin-bottom:2px;font-family:var(--mono);font-size:12px">' +
      '<span style="color:#00f0ff">' + tlogo(g.away, 'a', 22, 'cyan') + '■ ' + esc(abbr(g.away)) + '</span><span style="color:#f000ff">' + tlogo(g.home, 'h', 22, 'magenta') + '■ ' + esc(abbr(g.home)) + '</span></div>' + body +
      '<div style="font-family:var(--mono);font-size:11px;color:var(--t3);text-align:center;margin-top:2px">Each radar axis places the team among all Division I teams this season (further out is better).</div></div>';
  }

  /* ── card ───────────────────────────────────────────────────────────────────────────────────────────────────────── */
  function cardHTML(g) {
    var o = priceFor(g), h = team(g.home), a = team(g.away), H = abbr(g.home), A = abbr(g.away), known = !!(h && a);
    var off = g.status === 'STATUS_POSTPONED' || g.status === 'STATUS_CANCELED';
    var confs = known ? [confName(a.conf), confName(h.conf)].filter(function (c, i, all) { return c && all.indexOf(c) === i; }).join(' / ') : '';
    var name = function (id) { return '<span class="gtm" style="color:var(--t)">' + esc(abbr(id)) + '</span>'; };
    var market = o ? '<div class="gsp">' + esc(o.provider || 'Market') + (o.manual ? ' (entered by you)' : '') + ': <span style="color:var(--pc)">' + esc(H) + ' ' + american(o.homeML) + '</span> · <span style="color:var(--t2)">' + esc(A) + ' ' + american(o.awayML) + '</span>' +
      (o.spread != null ? ' · ' + esc(H) + ' ' + signed(o.spread) : '') + (o.total != null ? ' · <span style="color:var(--vc)">O/U ' + o.total + '</span>' : '') + (o.at ? ' · seen ' + mt(o.at) : '') + '</div>' : '<div class="gsp">No market line posted yet</div>';
    var head = '<div class="gch"><div><div style="display:flex;align-items:center;gap:6px">' + tlogo(g.away, 'a', 44) + name(g.away) +
      '<span style="color:var(--t3);font-size:15px;font-family:var(--mono)">' + (g.neutral ? 'vs' : 'at') + '</span>' + tlogo(g.home, 'h', 44) + name(g.home) + '</div>' +
      '<div class="gsp">' + esc(teamName(g.away) + (g.neutral ? ' vs ' : ' at ') + teamName(g.home)) + (g.venue ? ' · ' + esc(g.venue) : '') + (g.neutral ? ' (Neutral)' : '') + (confs ? ' · ' + esc(confs) : '') + (g.note ? ' · ' + esc(g.note) : '') + '</div>' + market + '</div>' +
      '<div style="text-align:right"><div class="np mono" style="font-size:19px">' + (off ? g.status.replace('STATUS_', '') : mt(g.date)) + '</div>' +
      (known ? '<button class="btn btn-o btn-sm" style="font-size:12px;padding:2px 6px;margin-top:3px" onclick="event.stopPropagation();_toggleMatchupRadar(\'cbb_' + g.id + '\')">COMPARE</button>' : '') + '</div></div>';
    var info = '';
    if (known && window._cardInfoRowHTML) {
      var item = function (t, id, side) { return { team: esc(abbr(id)), side: side, text: t.record[0] + '-' + t.record[1], sub: 'conf ' + t.confRecord[0] + '-' + t.confRecord[1] }; };
      var gate = gateOf(g);
      info = _cardInfoRowHTML('RECORD', [item(a, g.away, 'a'), item(h, g.home, 'h')], GATE_TXT[gate.name]);
    }
    /* data-no-live: college abbreviations repeat other leagues' (MIA, BOS...), so the live-score painter must leave this card alone.  data-lk-*: which locked picks belong to it. */
    return '<div class="gc" id="cbbg-' + g.id + '" data-no-live="1" data-lk-sport="CBB" data-lk-home="' + esc(teamName(g.home)) + '" data-lk-away="' + esc(teamName(g.away)) + '" data-lk-date="' + mtDay(g.date) + '" style="border-left:2px solid ' + EDGE + '">' +
      head + info + (known ? compareHTMLPanel(g) : '') + '<div id="cbbb-' + g.id + '">' + safeBody(g) + '</div></div>';
  }

  function safeBody(g) {
    try { return bodyHTML(g); } catch (e) { console.warn('NCAAB card:', e); return note('This game could not be drawn.'); }
  }

  var note = function (text, id) { return '<div ' + (id ? 'id="' + id + '" ' : '') + 'style="padding:8px 10px;' + mono + '">' + text + '</div>'; };

  function reasoningHTML(g, v, x, dist, gate, best) {
    var h = team(g.home), a = team(g.away), H = abbr(g.home), A = abbr(g.away);
    var margin = x.home.mean - x.away.mean, lead = margin >= 0 ? H : A;
    var head = best ? 'Best market: <strong style="color:var(--gc);font-size:1.08em;text-shadow:0 0 6px rgba(255,221,0,.6)">' + esc(best.s.label) + '</strong> · ' + GRADE[best.r.grade] + ' · ' + pct(best.r.p) + ' · EV ' + signed(best.r.ev * 100) + '%. '
      : 'No qualifying edge. ';
    var rt = function (k, d) { return num(h[k], d) + ' vs ' + num(a[k], d); };
    return head + 'Projected ' + esc(A) + ' ' + x.away.mean.toFixed(1) + ' – ' + esc(H) + ' ' + x.home.mean.toFixed(1) + ' (' + esc(lead) + ' by ' + Math.abs(margin).toFixed(1) + ', total ' + x.total.mean.toFixed(1) + ')' +
      (v.o && v.o.spread != null ? ' vs market ' + esc(H) + ' ' + signed(v.o.spread) + (v.o.total != null ? ', total ' + v.o.total : '') : '') + '. ' +
      esc(H) + ' vs ' + esc(A) + ': adj. offense ' + rt('adjO') + ' | adj. defense ' + rt('adjD') + ' | net ' + signed(h.net) + ' vs ' + signed(a.net) + ' | pace ' + rt('adjT') +
      ' | eFG% ' + pct(h.rates.off.efg) + ' vs ' + pct(a.rates.off.efg) + ' | TOV% ' + pct(h.rates.off.tov) + ' vs ' + pct(a.rates.off.tov) + '.';
  }

  function bodyHTML(g) {
    var h = team(g.home), a = team(g.away), gate = gateOf(g);
    if (!h || !a) return note('No current-season data for ' + esc(teamName(!h ? g.home : g.away)) + ': no projection.');
    if (gate.name === 'collect') return note('Fewer than ' + S.cfg.gates.collectBelow + ' games for one side: collecting data, no projection.');
    var trials = S.open === g.id && S.trials ? S.trials : baseTrials();
    var res = need(g, trials) || (function () { var s = snapshotOf(g); return S.dists[distKey(s, baseTrials())]; })();
    if (!res) return note('Queued for simulation', 'cbbprog-' + g.id);
    var x = res.summary, dist = res.dist, v = viewOf(g, x);
    var H = abbr(g.home), A = abbr(g.away);
    var out = '<div class="brow">' + chipHTML(g, v, dist, gate, v.by('mlH'), x) + chipHTML(g, v, dist, gate, v.by('mlA'), x) + spreadBox(g, v, dist, gate) + totalBox(g, v, dist, gate) + '</div>';

    var rows = v.sides.filter(function (s) { return !s.assumed; }).map(function (s) { return { s: s, r: evaluateSide(g, v.o, dist, s, gate) }; });
    var best = rows.filter(function (e) { return actionable(e.r, e.s) && e.r.grade > 0; }).sort(function (p, q) { return q.r.grade - p.r.grade || q.r.ev - p.r.ev; })[0] || null;
    var over = E.price(dist.final, dist.trials, 'total', 'over', v.ou);
    out += '<div style="padding:8px 10px;background:rgba(4,0,12,.5);border-top:1px solid rgba(255,255,255,.05);margin-top:2px"><div style="display:flex;align-items:center;gap:6px;margin-bottom:4px"><span style="font-family:var(--mono);font-size:14px;color:var(--t3)">ENGINE REASONING</span></div>';
    if (window._mcProjBarHTML) out += _mcProjBarHTML({ avgH: x.home.mean, avgA: x.away.mean, avgT: x.total.mean, overP: over.win / Math.max(1e-9, over.win + over.loss), otP: x.pOvertime }, v.ou.toFixed(1), esc(H), esc(A), { dec: 1, n: x.trials });
    if (best) {
      var t = GRADE[best.r.grade];
      out += (window._bestMarketBoxHTML ? _bestMarketBoxHTML(best.r.grade, window._gradeColVar ? _gradeColVar(t) : '', t, esc(best.s.label), best.r.p, best.r.ev) : '') +
        (window._mvmBarHTML && best.r.market != null ? _mvmBarHTML({ modelProb: best.r.raw, marketProb: best.r.market, prob: best.r.p }) : '');
    }
    out += '<div style="font-family:var(--mono);font-size:16px;color:var(--t2);line-height:1.7">' + reasoningHTML(g, v, x, dist, gate, best) + '</div>';
    var why = {};
    rows.forEach(function (e) { e.r.why.forEach(function (w) { var k = e.s.market === 'ml' ? 'moneyline' : e.s.market; why[w] = why[w] || []; if (why[w].indexOf(k) < 0) why[w].push(k); }); });
    var list = Object.keys(why).map(function (w) { return esc(why[w].join(', ') + ': ' + w); });
    if (list.length) out += '<div style="' + mono + ';margin-top:4px">NO BET<br>' + list.join('<br>') + '</div>';
    out += '<div style="margin-top:6px;font-family:var(--mono);font-size:13px;color:var(--t3);letter-spacing:.5px;border-top:1px solid rgba(255,255,255,.05);padding-top:5px">MARKET SCAN: ' +
      rows.map(function (e) { return esc(e.s.label) + ':' + (actionable(e.r, e.s) ? GRADE[e.r.grade] : 'SKIP'); }).join(' · ') + '</div></div>';
    out += '<div style="display:flex;gap:8px;margin-top:6px;align-items:center;flex-wrap:wrap;padding:0 4px 4px"><button class="btn btn-o btn-sm" style="font-size:12px;padding:3px 8px" onclick="cbbUI.open(\'' + g.id + '\')">' + (S.open === g.id ? 'CLOSE ANALYSIS' : 'FULL ANALYSIS') + '</button>' +
      '<span class="mono" style="font-size:13px;color:var(--t3)">' + x.trials.toLocaleString() + ' simulated games · ' + esc(dist.version) + '</span></div>';
    if (S.open === g.id) out += '<div style="padding:0 10px 10px">' + detailHTML(g, res) + '</div>';
    return out;
  }

  /* ── matchup view ─────────────────────────────────────────────────────────────────────────────────────────────── */
  function histSVG(h, n, marker, label) {
    var keys = Object.keys(h).map(Number).sort(function (a, b) { return a - b; });
    if (!keys.length) return '';
    var lo = keys[0], hi = keys[keys.length - 1], w = 600, ht = 90, max = 0;
    keys.forEach(function (k) { max = Math.max(max, h[k]); });
    var bw = w / (hi - lo + 1), bars = keys.map(function (k) {
      var bh = h[k] / max * (ht - 4);
      return '<rect x="' + ((k - lo) * bw).toFixed(1) + '" y="' + (ht - bh).toFixed(1) + '" width="' + Math.max(1, bw - .5).toFixed(1) + '" height="' + bh.toFixed(1) + '" fill="var(--nc)" opacity=".7"/>';
    }).join('');
    var mk = marker != null && marker >= lo && marker <= hi ? '<line x1="' + ((marker - lo + .5) * bw).toFixed(1) + '" x2="' + ((marker - lo + .5) * bw).toFixed(1) + '" y1="0" y2="' + ht + '" stroke="var(--hc)" stroke-width="2"/>' : '';
    return '<div style="' + mono + ';margin-top:10px">' + esc(label) + '</div><svg viewBox="0 0 ' + w + ' ' + ht + '" preserveAspectRatio="none" style="width:100%;height:90px;display:block" role="img" aria-label="' + esc(label) + '">' + bars + mk + '</svg>' +
      '<div style="display:flex;justify-content:space-between;' + mono + '"><span>' + lo + '</span><span>' + hi + '</span></div>';
  }
  function table(head, rows) {
    return '<div style="overflow-x:auto"><table style="width:100%;border-collapse:collapse;font-family:var(--mono);font-size:13px;margin-top:6px"><tr>' +
      head.map(function (c, i) { return '<th style="text-align:' + (i ? 'right' : 'left') + ';color:var(--t3);font-weight:400;padding:2px 6px;border-bottom:1px solid rgba(255,255,255,.14)">' + esc(c) + '</th>'; }).join('') + '</tr>' +
      rows.map(function (r) { return '<tr>' + r.map(function (c, i) { return '<td style="text-align:' + (i ? 'right' : 'left') + ';color:var(--t2);padding:2px 6px">' + c + '</td>'; }).join('') + '</tr>'; }).join('') + '</table></div>';
  }
  var sh = function (t) { return '<div class="sh" style="margin:14px 0 4px"><span class="i"></span> ' + esc(t) + '</div>'; };
  var num = function (v, d) { return v == null ? '—' : (+v).toFixed(d == null ? 1 : d); };

  function detailHTML(g, res) {
    var x = res.summary, o = priceFor(g), h = team(g.home), a = team(g.away), H = esc(teamName(g.home)), A = esc(teamName(g.away));
    var trials = (S.cfg.model.trialOptions || []).map(function (t) {
      return '<button class="btn btn-sm ' + (res.dist.trials === t ? 'btn-p' : 'btn-o') + '" style="font-size:12px;padding:3px 8px" onclick="cbbUI.trials(' + t + ')">' + (t / 1000) + 'k</button>';
    }).join(' ');
    var out = '<div style="margin-top:10px;border-top:1px solid rgba(255,255,255,.12);padding-top:8px"><div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center"><span style="' + mono + '">TRIALS</span> ' + trials +
      ' <button class="btn btn-sm btn-o" style="font-size:12px;padding:3px 8px" onclick="cbbUI.cancel()">CANCEL</button><span id="cbbprog-' + g.id + '" style="' + mono + '"></span></div>';
    out += '<div style="' + mono + ';margin-top:6px">' + res.dist.trials.toLocaleString() + ' trials completed · seed ' + res.dist.seed + ' · model ' + res.dist.version + ' · season data through ' + esc(S.teams.throughDay) +
      ' (built ' + mt(S.teams.generated_at) + ')</div>';
    var row = function (n, m) { return [n, num(m.mean), num(m.median), num(m.sd), num(m.p10) + ' / ' + num(m.p25) + ' / ' + num(m.p75) + ' / ' + num(m.p90), num(m.pi80[0]) + ' to ' + num(m.pi80[1]), num(m.pi90[0]) + ' to ' + num(m.pi90[1]), num(m.pi95[0]) + ' to ' + num(m.pi95[1])]; };
    out += sh('PROJECTION') + table(['', 'mean', 'median', 'sd', 'p10/25/75/90', '80%', '90%', '95%'], [
      row(H + ' points', x.home), row(A + ' points', x.away), row('Margin (home)', x.margin), row('Total', x.total),
      row('1st half ' + H, x.h1.home), row('1st half ' + A, x.h1.away), row('1st half total', x.h1.total),
      row('2nd half ' + H, x.h2.home), row('2nd half ' + A, x.h2.away), row('2nd half total', x.h2.total), row('Possessions', x.poss)]);
    out += '<div style="' + mono + ';margin-top:4px">Fair spread ' + H + ' ' + signed(-x.margin.median) + ' · fair total ' + x.total.median + ' · overtime ' + pct(x.pOvertime) + ' · within 5 points ' + pct(x.pClose) + ' · 20+ point gap ' + pct(x.pBlowout) +
      ' · full-game markets include overtime; half figures are regulation halves.</div>';
    var sides = sidesOf(g, o), gate = gateOf(g);
    if (sides.length) out += sh('MARKETS') + table(['bet', 'price', 'win', 'push', 'loss', 'no-vig book', 'EV per stake', 'sim error'], sides.map(function (s) {
      var r = evaluateSide(g, o, res.dist, s, gate);
      return [esc(s.label), american(s.price), pct(r.win), pct(r.push), pct(r.loss), pct(r.market), r.ev == null ? '—' : signed(r.ev * 100) + '%', '±' + pct(1.96 * r.se, 2)];
    })) + '<div style="' + mono + '">Sim error is only the randomness of the trials. It says nothing about whether the model itself is right.</div>';
    out += histSVG(x.marginHist, x.trials, o && o.spread != null ? -o.spread : null, 'Final margin, ' + teamName(g.home) + ' minus ' + teamName(g.away) + (o && o.spread != null ? ' (line marked)' : ''));
    out += histSVG(x.totalHist, x.trials, o && o.total != null ? o.total : null, 'Total points' + (o && o.total != null ? ' (line marked)' : ''));
    var hash = res.dist.hash, sensRows = null, names = [];
    marketsFor(g, o).forEach(function (m) {
      var s = S.sens[hash + '|' + m.market + '|' + m.line];
      if (!s) return;
      names.push(m.market === 'ml' ? H + ' ML' : m.market === 'spread' ? H + ' ' + signed(m.line) : 'Over ' + m.line);
      if (!sensRows) sensRows = s.rows.map(function (r) { return [esc(r.name), signed(r.delta * 100) + ' pts']; });
      else s.rows.forEach(function (r, i) { sensRows[i].push(signed(r.delta * 100) + ' pts'); });
    });
    if (sensRows) out += sh('WHAT MOVES IT') + table(['change'].concat(names), sensRows);
    out += manualHTML(g) + compareHTML(g) + statsHTML(g);
    var gaps = [];
    if (!o) gaps.push('no market price');
    ((S.sched.status && S.sched.status.stale) || []).concat((S.sched.status && S.sched.status.skipped) || []).forEach(function (s) { gaps.push(s); });
    if (S.teams.league.pbp.source === 'assumed') gaps.push('pace and late-game constants are assumed (no play-by-play)');
    if (h.connected === false || a.connected === false) gaps.push('a team is weakly connected to the rest of Division I: its rating is less reliable');
    gaps.push('no injury or availability information is used');
    out += sh('GAPS') + '<div style="' + mono + '">' + gaps.map(esc).join('<br>') + '</div></div>';
    return out;
  }

  function manualHTML(g) {
    var m = store('cbb_manual')[g.id] || {};
    var f = function (id, ph, v) { return '<input id="cbbm-' + id + '" class="inp" style="width:104px;font-size:13px;padding:4px 6px;background:rgba(0,0,0,.35);border:1px solid rgba(255,255,255,.18);color:var(--t)" placeholder="' + ph + '" aria-label="' + ph + '" value="' + (v == null ? '' : esc(v)) + '">'; };
    return sh('YOUR OWN LINE') + '<div style="display:flex;gap:6px;flex-wrap:wrap">' + f('provider', 'Book', m.provider) + f('homeML', 'Home ML', m.homeML) + f('awayML', 'Away ML', m.awayML) +
      f('spread', 'Home spread', m.spread) + f('spreadHomeOdds', 'Home sp. odds', m.spreadHomeOdds) + f('spreadAwayOdds', 'Away sp. odds', m.spreadAwayOdds) +
      f('total', 'Total', m.total) + f('overOdds', 'Over odds', m.overOdds) + f('underOdds', 'Under odds', m.underOdds) +
      '<button class="btn btn-sm btn-p" style="font-size:12px" onclick="cbbUI.saveLine(\'' + g.id + '\')">USE THIS LINE</button>' +
      (m.at ? '<button class="btn btn-sm btn-o" style="font-size:12px" onclick="cbbUI.clearLine(\'' + g.id + '\')">REMOVE</button>' : '') + '</div>';
  }
  var MANUAL_NUM = ['homeML', 'awayML', 'spread', 'spreadHomeOdds', 'spreadAwayOdds', 'total', 'overOdds', 'underOdds'];
  function saveLine(gid) {
    var rec = { at: new Date().toISOString(), provider: ($('cbbm-provider').value || '').trim().slice(0, 30) };
    for (var i = 0; i < MANUAL_NUM.length; i++) {
      var k = MANUAL_NUM[i], raw = $('cbbm-' + k).value.trim(), v = raw === '' ? null : Number(raw);
      if (raw !== '' && !isFinite(v)) return say('Not a number: ' + raw, '#ff1a1a');
      if (v != null && k !== 'spread' && k !== 'total' && Math.abs(v) < 100) return say('American odds are at least 100 either way: ' + raw, '#ff1a1a');
      rec[k] = v;
    }
    if (!rec.provider) return say('Name the book the line came from', '#ff1a1a');
    var all = store('cbb_manual'); all[gid] = rec; store('cbb_manual', all); paintGame(gid, true);
  }
  function clearLine(gid) { var all = store('cbb_manual'); delete all[gid]; store('cbb_manual', all); paintGame(gid, true); }

  var KP = [['rank', 'Rank'], ['net', 'Net'], ['off', 'Off'], ['def', 'Def'], ['tempo', 'Tempo'], ['luck', 'Luck'], ['sos', 'SOS']];
  function compareHTML(g) {
    var kp = store('cbb_kenpom'), ids = [g.away, g.home];
    var mine = ids.map(function (id) { var t = team(id); return [esc(teamName(id)), num(t.adjO), num(t.adjD), signed(t.net), num(t.adjT), num(t.sos), t.n]; });
    var out = sh('RATINGS (this season only, built here)') + table(['team', 'adj off', 'adj def', 'net', 'tempo', 'schedule', 'games'], mine);
    out += sh('KENPOM (optional, typed by you, comparison only)') + '<div style="' + mono + '">Never used by the model or the grades.</div>';
    ids.forEach(function (id) {
      var v = kp[id] || {};
      out += '<div style="display:flex;gap:4px;flex-wrap:wrap;align-items:center;margin-top:4px"><span style="' + mono + ';min-width:110px">' + esc(teamName(id)) + '</span>' +
        KP.map(function (f) { return '<input id="cbbk-' + id + '-' + f[0] + '" style="width:62px;font-size:12px;padding:3px 4px;background:rgba(0,0,0,.35);border:1px solid rgba(255,255,255,.18);color:var(--t)" placeholder="' + f[1] + '" aria-label="KenPom ' + f[1] + '" value="' + esc(v[f[0]] || '') + '">'; }).join('') +
        '<button class="btn btn-sm btn-o" style="font-size:12px;padding:3px 8px" onclick="cbbUI.saveKenpom(\'' + id + '\',\'' + g.id + '\')">SAVE</button>' + (v.date ? '<span style="' + mono + '">entered ' + esc(v.date) + '</span>' : '') + '</div>';
    });
    return out;
  }
  function saveKenpom(id, gid) {
    var v = { date: mtDay(new Date().toISOString()) };
    KP.forEach(function (f) { var el = $('cbbk-' + id + '-' + f[0]); if (el && el.value.trim()) v[f[0]] = el.value.trim().slice(0, 12); });
    var all = store('cbb_kenpom'); all[id] = v; store('cbb_kenpom', all); paintGame(gid); say('Saved on this device');
  }

  function statsHTML(g) {
    var ids = [g.away, g.home], T = ids.map(team), names = ids.map(function (i) { return teamName(i); });
    var four = [['eFG%', 'efg'], ['Turnover rate', 'tov'], ['Off. rebound rate', 'orb'], ['Free-throw rate', 'ftr'], ['2-point%', 'fg2'], ['3-point%', 'fg3'], ['3-point attempt rate', 'fg3r'], ['Free-throw%', 'ft'], ['Def. rebound rate', 'drb'], ['Points per possession', 'ppp']];
    var cell = function (t, side, k) { var v = t.rates[side][k]; return v == null ? '—' : k === 'ppp' ? v.toFixed(2) : pct(v); };
    var out = sh('FOUR FACTORS AND SHOOTING') + table(['', names[0] + ' off', names[0] + ' allows', names[1] + ' off', names[1] + ' allows'],
      four.map(function (f) { return [f[0], cell(T[0], 'off', f[1]), cell(T[0], 'def', f[1]), cell(T[1], 'off', f[1]), cell(T[1], 'def', f[1])]; }));
    var SPL = [['season', 'Season'], ['last3', 'Last 3'], ['last5', 'Last 5'], ['last10', 'Last 10'], ['home', 'Home'], ['away', 'Road'], ['neutral', 'Neutral'], ['conf', 'Conference'], ['nonconf', 'Non-conference']];
    ids.forEach(function (id, i) {
      var sp = T[i].splits;
      if (!sp) return;
      out += sh(names[i] + ' SPLITS (description only)') + table(['split', 'games', 'record', 'off', 'def', 'net', 'pace'], SPL.filter(function (s) { return sp[s[0]] && sp[s[0]].n; }).map(function (s) {
        var v = sp[s[0]];
        return [s[1], v.n + (v.n < 4 ? ' (thin)' : ''), v.w + '-' + v.l, num(v.offEff), num(v.defEff), v.netEff == null ? '—' : signed(v.netEff), num(v.tempo)];
      }));
    });
    var an = S.ana;
    if (!an) { getJSON('cbb_analytics.json').then(function (d) { if (d) { S.ana = d; if (S.open === g.id) paintGame(g.id); } }); return out + '<div style="' + mono + '">Loading play-by-play numbers</div>'; }
    var P = ids.map(function (id) { return an.teams[id]; });
    if (!P[0] && !P[1]) return out + '<div style="' + mono + '">Play-by-play numbers are kept for covered teams only.</div>';
    var both = function (label, f) { return [label, P[0] ? f(P[0]) : '—', P[1] ? f(P[1]) : '—']; };
    var eff = function (b) { return function (p) { var v = p.off && p.off[b]; return v && v.eff != null ? num(v.eff) + ' / ' + num(p.def[b] && p.def[b].eff) : '—'; }; };
    out += sh('GAME SITUATIONS (points scored / allowed per 100)') + table(['', names[0], names[1]], [
      both('1st half', eff('h1')), both('2nd half', eff('h2')), both('First 5 minutes', eff('first5')), both('Last 5 minutes', eff('last5')), both('Leading', eff('lead')), both('Trailing', eff('trail')), both('Tied', eff('tied')), both('Without garbage time', eff('clean')),
      both('Runs for / against per game', function (p) { return num(p.runsFor, 2) + ' / ' + num(p.runsAgainst, 2); }),
      both('Scoring droughts per game', function (p) { return num(p.droughts, 2); }),
      both('Comebacks (trailed by 10+)', function (p) { return p.trailed10 == null ? '—' : p.comebacks + ' of ' + p.trailed10; }),
      both('Held a 10-point lead', function (p) { return p.led10 == null ? '—' : p.held10 + ' of ' + p.led10; }),
      both('Blowout wins / losses', function (p) { return p.blowoutW + ' / ' + p.blowoutL; }),
      both('Overtime games', function (p) { return num(p.otGames, 0); })]);
    var Z = [['rim', 'At the rim'], ['short', 'Short'], ['mid', 'Mid-range'], ['corner3', 'Corner 3'], ['arc3', 'Above the break 3']];
    out += sh('SHOT MIX (share of attempts · expected points per shot)') + table(['zone', names[0], names[0] + ' allows', names[1], names[1] + ' allows'], Z.map(function (z) {
      var c = function (p, k) { var v = p && p[k] && p[k][z[0]]; return v ? pct(v.share, 0) + ' · ' + num(v.eps, 2) : '—'; };
      return [z[1], c(P[0], 'zonesOff'), c(P[0], 'zonesDef'), c(P[1], 'zonesOff'), c(P[1], 'zonesDef')];
    }));
    P.forEach(function (p, i) {
      if (!p || !p.lineups || !p.lineups.length) return;
      var ro = p.rotation || {};
      out += sh(names[i] + ' LINEUPS') + '<div style="' + mono + '">Bench ' + num(ro.benchPts) + ' points a game · rotation continuity ' + (ro.continuity == null ? '—' : pct(ro.continuity, 0)) + '</div>' +
        table(['five on the floor', 'min', 'off', 'def', 'net'], p.lineups.map(function (l) {
          return [esc(l.players.map(function (id) { return an.players[id] || id; }).join(', ')), num(l.min, 0), num(l.offEff), num(l.defEff), l.netEff == null ? '—' : signed(l.netEff)];
        }));
    });
    return out;
  }

  /* ── record view ──────────────────────────────────────────────────────────────────────────────────────────────── */
  function myPicks() { return getP().filter(function (p) { return window._normSport(p) === 'CBB' && p.outcome !== '_removed'; }); }
  function recordHTML() {
    var all = myPicks(), F = S.rec;
    var val = function (p, k) { var c = p.cbb || {}; return k === 'conf' ? c.confName || '—' : k === 'market' ? p.betType : k === 'venue' ? c.venue || '—' : k === 'band' ? c.band || band(+p.decOdds) : c.model || '—'; };
    var sel = function (k, label) {
      var opts = Array.from(new Set(all.map(function (p) { return val(p, k); }))).sort();
      return '<label style="' + mono + '">' + label + ' <select onchange="cbbUI.filter(\'' + k + '\',this.value)"><option value="all">All</option>' + opts.map(function (o) { return '<option' + (F[k] === o ? ' selected' : '') + '>' + esc(o) + '</option>'; }).join('') + '</select></label>';
    };
    var rows = all.filter(function (p) {
      return ['conf', 'market', 'venue', 'band', 'model'].every(function (k) { return F[k] === 'all' || val(p, k) === F[k]; }) &&
        (F.season !== 'season' || (p.date >= S.cfg.firstDate && p.date <= S.cfg.lastDate));
    }).sort(function (a, b) { return (a.date || '').localeCompare(b.date || '') || (a.lockedAt || 0) - (b.lockedAt || 0); });
    var w = 0, l = 0, push = 0, profit = 0, peak = 0, dd = 0, brier = 0, pn = 0, pred = 0, pending = 0;
    rows.forEach(function (p) {
      if (p.outcome === 'pending') { pending++; return; }
      var d = +p.decOdds || 2;
      if (p.outcome === 'win') { w++; profit += d - 1; } else if (p.outcome === 'loss') { l++; profit -= 1; } else push++;
      peak = Math.max(peak, profit); dd = Math.max(dd, peak - profit);
      if (p.outcome !== 'push' && p.winProb != null) { var y = p.outcome === 'win' ? 1 : 0; brier += Math.pow(p.winProb - y, 2); pred += p.winProb; pn++; }
    });
    var n = w + l + push;
    var out = '<div style="display:flex;gap:10px;flex-wrap:wrap;margin-bottom:8px">' + sel('conf', 'Conference') + sel('market', 'Market') + sel('venue', 'Venue') + sel('band', 'Odds') + sel('model', 'Model') +
      '<label style="' + mono + '">Span <select onchange="cbbUI.filter(\'season\',this.value)"><option value="season"' + (F.season === 'season' ? ' selected' : '') + '>2026-27 to date</option><option value="all"' + (F.season === 'all' ? ' selected' : '') + '>Everything</option></select></label></div>';
    out += table(['your NCAAB picks', ''], [
      ['Settled (win-loss-push)', w + '-' + l + '-' + push], ['Pending', pending], ['Win rate', w + l ? pct(w / (w + l)) : '—'],
      ['Average stated probability', pn ? pct(pred / pn) : '—'], ['Return on stake (same stake each pick)', n ? signed(profit / n * 100) + '%' : '—'],
      ['Worst fall, as share of all staked', n ? pct(dd / n) : '—'], ['Brier score', pn ? (brier / pn).toFixed(3) : '—'], ['Closing line value', 'not shown: no verified closing price is recorded']]);
    if (n && n < 100) out += '<div style="' + mono + '">' + n + ' settled picks is far too few to tell skill from luck.</div>';
    var sh2 = Object.keys((S.shadow && S.shadow.games) || {}).map(function (k) { return S.shadow.games[k]; }).filter(function (e) { return e.final && e.final[0] != null; });
    var priced = sh2.filter(function (e) { var pp = e.lastPrice || e.firstPrice; return pp && pp.homeML && pp.awayML; });
    var mae = function (list, f) { return list.length ? (list.reduce(function (s, e) { return s + Math.abs(f(e)); }, 0) / list.length).toFixed(1) : '—'; };
    var bs = function (list, f) { return list.length ? (list.reduce(function (s, e) { return s + Math.pow(f(e) - (e.final[0] > e.final[1] ? 1 : 0), 2); }, 0) / list.length).toFixed(3) : '—'; };
    var lp = function (e) { return e.lastPrice || e.firstPrice || {}; };
    var withS = sh2.filter(function (e) { return lp(e).spread != null; }), withT = sh2.filter(function (e) { return lp(e).total != null; });
    out += sh('FORWARD LOG (every projection frozen before tip)') + table(['', 'games', 'model', 'last-seen market'], [
      ['Win probability error (Brier)', priced.length, bs(priced, function (e) { return e.pHome; }), bs(priced, function (e) { return E.noVig(lp(e).homeML, lp(e).awayML).a; })],
      ['Average margin miss', withS.length, mae(withS, function (e) { return e.final[0] - e.final[1] - e.margin; }), mae(withS, function (e) { return e.final[0] - e.final[1] + lp(e).spread; })],
      ['Average total miss', withT.length, mae(withT, function (e) { return e.final[0] + e.final[1] - e.total; }), mae(withT, function (e) { return e.final[0] + e.final[1] - lp(e).total; })]]);
    return out;
  }

  function dataHTML() {
    var st = (S.sched && S.sched.status) || {}, v = S.val;
    var out = sh('SOURCES') + table(['source', 'last change', 'problem'], (st.sources || []).map(function (s) { return [esc(s.name), esc(s.lastModified || (s.days ? s.days + ' days read' : '—')), esc(s.error || (s.failedDays && s.failedDays.length ? s.failedDays.length + ' days failed' : 'none'))]; }));
    var k = st.keyed || {};
    out += sh('PAID-PLAN PROVIDERS (free tiers, off by default)') + table(['provider', 'used by us this month', 'account left', 'we may spend'], [['The Odds API', k.theOddsApi], ['CollegeBasketballData', k.collegeBasketballData]].map(function (r) {
      var q = r[1] || {};
      return [r[0], q.usedByUs == null ? '—' : q.usedByUs, q.accountRemaining == null ? 'unknown' : q.accountRemaining, q.availableToSpend == null ? '—' : q.availableToSpend];
    }));
    if ((st.stale || []).length || (st.skipped || []).length) out += sh('STALE OR SKIPPED') + '<div style="' + mono + '">' + (st.stale || []).concat(st.skipped || []).map(esc).join('<br>') + '</div>';
    if (v && v.holdout) {
      var b = v.holdout.onPricedGames, f = (v.holdout.asTheAppWould || v.holdout.atFirstListedPrice).all;
      var r = function (n, x) { return [n, x.winProb ? x.winProb.brier.toFixed(3) : '—', x.winProb ? x.winProb.logLoss.toFixed(3) : '—', num(x.points.marginMae, 2), num(x.points.totalMae, 2)]; };
      out += sh('VALIDATION: games from ' + v.window.holdoutFrom + ' to ' + v.window.to) + table(['', 'Brier', 'log loss', 'margin miss', 'total miss'], [r('This model', b.model), r('Market, first listed', b.marketOpen), r('Market, close', b.marketClose)]);
      if (f.n) out += '<div style="' + mono + ';margin-top:4px">Had every side this tab would have offered been taken at the first listed price: ' + f.n + ' bets, ' + f.w + '-' + f.l + '-' + f.push + ', return ' + signed(f.roi * 100) + '% of stake. Research only: these were never placed.</div>';
      out += '<div style="' + mono + ';margin-top:6px">' + v.caveats.map(esc).join('<br>') + '</div>';
    }
    return out;
  }

  /* ── the trial record (docs/cbb_trial.json, written by the refresh job) ──────────────────────────────────────────── */
  function trialHTML() {
    var t = S.trial, tc = (S.cfg.trial || {});
    var intro = '<div style="' + mono + ';margin-bottom:8px;line-height:1.6">A ' + (tc.days || 10) + '-day paper record: what this tab would have recommended, and separately the side the model likes in every priced market. Each is written down once, at the price seen then, and graded when the game ends. ' +
      'These are not locked picks and appear in no email or public figure.</div>';
    if (!t || !t.start) return sh('TRIAL RECORD') + intro + '<div class="empty">The trial starts with the first recorded pick.</div>';
    var flat = function (kind) {
      var out = [];
      Object.keys(t.games).forEach(function (id) {
        var e = t.games[id], list = e[kind] || {};
        Object.keys(list).forEach(function (m) { out.push(Object.assign({ id: id, day: e.day, game: e.awayName + ' at ' + e.homeName, final: e.final, names: e }, list[m])); });
      });
      return out;
    };
    var all = flat('picks'), leans = flat('leans');
    var line = function (rows) {
      var done = rows.filter(function (p) { return p.result; }), w = 0, l = 0, u = 0, profit = 0, clv = [], brier = [], mk = [];
      done.forEach(function (p) {
        if (p.result === 'win') w++; else if (p.result === 'loss') l++; else u++;
        profit += p.profit;
        if (p.clv != null) clv.push(p.clv);
        if (p.result !== 'push') { var y = p.result === 'win' ? 1 : 0; brier.push(Math.pow(p.p - y, 2)); if (p.marketProb != null) mk.push(Math.pow(p.marketProb - y, 2)); }
      });
      var avg = function (v) { return v.length ? v.reduce(function (s, x) { return s + x; }, 0) / v.length : null; };
      return [rows.length, w + '-' + l + '-' + u, rows.length - done.length, done.length ? signed(profit / done.length * 100) + '%' : '—',
              clv.length ? signed(avg(clv) * 100) + '% (' + clv.length + ')' : '—', avg(brier) == null ? '—' : avg(brier).toFixed(3), avg(mk) == null ? '—' : avg(mk).toFixed(3)];
    };
    var HEAD = ['', 'picks', 'W-L-P', 'open', 'return', 'vs close', 'model Brier', 'market Brier'];
    var MARKETS = [['ml', 'Moneyline'], ['spread', 'Spread'], ['total', 'Total']];
    var byMarket = function (rows) { return [['All', rows]].concat(MARKETS.map(function (m) { return [m[1], rows.filter(function (p) { return p.market === m[0]; })]; })); };
    var summary = function (groups) {
      var rows = groups.filter(function (r) { return r[1].length; });
      return rows.length ? table(HEAD, rows.map(function (r) { return [r[0]].concat(line(r[1])); })) : '<div class="empty">NOTHING RECORDED YET</div>';
    };
    var list = function (rows) {
      return table(['day', 'game', 'pick', 'price', 'model', 'result'], rows.slice().sort(function (a, b) { return b.day.localeCompare(a.day) || a.game.localeCompare(b.game); }).map(function (p) {
        var who = p.side === 'home' ? p.names.homeName : p.names.awayName;
        var text = p.market === 'ml' ? who + ' ML' : p.market === 'spread' ? who + ' ' + signed(p.side === 'home' ? p.line : -p.line) : (p.side === 'over' ? 'OVER ' : 'UNDER ') + p.line;
        return [esc(p.day.slice(5)), esc(p.game), esc(text), american(p.price), pct(p.p), p.result ? p.result.toUpperCase() + (p.final ? ' (' + p.final[1] + '-' + p.final[0] + ')' : '') : 'open'];
      }));
    };
    var out = sh('TRIAL RECORD · ' + t.start + ' TO ' + t.end) + intro +
      sh('RECOMMENDED (passes every rule)') + summary(byMarket(all).concat([3, 2, 1].map(function (g) { return [GRADE[g], all.filter(function (p) { return p.grade === g; })]; }))) +
      sh('EVERY MODEL SIDE (recommended or not)') + summary(byMarket(leans));
    out += '<div style="' + mono + ';margin-top:4px;line-height:1.6">Return is per flat stake. "vs close" is the price taken against ESPN’s recorded DraftKings close (above zero beats it). Lower Brier is better. ' +
      (leans.filter(function (p) { return p.result; }).length < 300 ? 'Ten days of games cannot separate skill from luck: weigh "vs close" and Brier more than the win-loss.' : '') + '</div>';
    if (all.length) out += sh('RECOMMENDED PICKS') + list(all);
    if (leans.length) out += sh('MODEL SIDES') + list(leans);
    return out;
  }

  /* ── page ─────────────────────────────────────────────────────────────────────────────────────────────────────── */
  var PANE = { games: 'cbb-root', trial: 'cbb-trial', model: 'cbb-model' };
  function paintGame(gid, quiet) {
    var g = gameById(gid); if (!g) return;
    if (quiet) { var card = $('cbbg-' + gid); if (card) card.outerHTML = cardHTML(g); return; }
    var el = $('cbbb-' + gid);
    if (!el || el.contains(document.activeElement) && document.activeElement.tagName === 'INPUT') return;
    el.innerHTML = safeBody(g);
  }
  function options(id, html) { var el = $(id); if (el && el.innerHTML !== html) el.innerHTML = html; }
  function paint() {
    var root = $(PANE[S.view]); if (!root) return;
    if (!S.cfg) { root.innerHTML = '<div class="empty">NCAAB data is not available yet.</div>'; return; }
    if (S.cfg.enabled === false) { root.innerHTML = '<div class="empty">NCAAB is turned off.</div>'; return; }
    if (!S.sched || !S.teams) { root.innerHTML = '<div class="empty">NCAAB data is not available yet.</div>'; return; }
    if (S.view === 'trial') { root.innerHTML = trialHTML() + sh('YOUR LOCKED NCAAB PICKS') + recordHTML(); return; }
    if (S.view === 'model') { root.innerHTML = dataHTML(); return; }
    var st = S.sched.status || {};
    var days = Array.from(new Set(upcoming().map(function (g) { return mtDay(g.date); }))).sort();
    if (days.indexOf(S.day) < 0) S.day = days.find(function (d) { return d >= mtDay(new Date().toISOString()); }) || days[0] || null;
    var confs = S.cfg.conferences.primary.concat(S.cfg.conferences.secondary);
    options('cbb-filter-day', days.map(function (d) { return '<option value="' + d + '"' + (d === S.day ? ' selected' : '') + '>' + new Date(d + 'T12:00:00').toLocaleDateString('en-US', { weekday: 'short', month: 'short', day: 'numeric' }).toUpperCase() + '</option>'; }).join(''));
    options('cbb-filter-conf', '<option value="all">ALL COVERED GAMES</option><option value="main"' + (S.conf === 'main' ? ' selected' : '') + '>LISTED CONFERENCES</option>' +
      confs.map(function (c) { return '<option value="' + c.id + '"' + (S.conf === c.id ? ' selected' : '') + '>' + esc(c.name.toUpperCase()) + '</option>'; }).join(''));
    if ($('cbb-filter-day')) $('cbb-filter-day').value = S.day || '';
    var games = S.day ? filtered() : [];
    games.sort(function (a, b) { return a.date.localeCompare(b.date) || (priceFor(b) ? 1 : 0) - (priceFor(a) ? 1 : 0); });
    var out = '<div style="' + mono + ';margin-bottom:8px">Results through ' + esc(S.teams.throughDay) + ' · refreshed ' + mt(S.sched.generated_at) + ' · ' + (st.priced || 0) + ' of ' + (st.upcoming || 0) + ' upcoming games priced' +
      ((st.stale || []).length ? ' · <span style="color:var(--hc)">' + st.stale.length + ' stale source(s), see MODEL</span>' : '') + '</div>' + evidenceHTML();
    S.queue = [];                                               /* only simulate what is on screen */
    /* cards get a fresh wrapper each paint: the app's slate toolbar attaches its listeners to it */
    root.innerHTML = out + (games.length ? '<div>' + games.map(cardHTML).join('') + '</div>' : '<div class="empty">NO GAMES MATCH THESE FILTERS</div>');
  }

  window.cbbRender = function () {
    var root = $(PANE[S.view]); if (!root) return;
    if (!S.sched) root.innerHTML = '<div class="loading"><span class="spi"></span> LOADING…</div>';
    load().then(paint);
  };
  window.cbbUI = {
    view: function (v) { S.view = v; load().then(paint); }, day: function (d) { S.day = d; S.open = null; paint(); }, conf: function (c) { S.conf = c; paint(); },
    refresh: function () { load(true).then(paint); },
    adj: function (gid, which, d) { var el = $('cbb' + which + '-' + gid); if (el) window.cbbUI.setLine(gid, which, (parseFloat(el.value) || 0) + d); },
    setLine: function (gid, which, value) { var v = parseFloat(value); if (!isFinite(v)) return; (S.adj[gid] = S.adj[gid] || {})[which] = half(v); paintGame(gid, true); },
    open: function (id) { var was = S.open; S.open = was === id ? null : id; S.trials = null; if (was && was !== id) paintGame(was, true); paintGame(id, true); },
    trials: function (t) { S.trials = t; if (S.open) paintGame(S.open); }, cancel: cancel, lock: lockSide, saveLine: saveLine, clearLine: clearLine, saveKenpom: saveKenpom,
    filter: function (k, v) { S.rec[k] = v; paint(); },
    _state: S, _gradePick: gradePick, _evaluateSide: evaluateSide, _sidesOf: sidesOf, _gateOf: gateOf, _paint: paint
  };

  /* leaves no trace when the sport is switched off */
  getJSON('cbb_config.json').then(function (c) {
    S.cfg = c;
    if (!c || c.enabled === false) document.querySelectorAll('[data-cbb]').forEach(function (n) { n.style.display = 'none'; });
  });
})();
