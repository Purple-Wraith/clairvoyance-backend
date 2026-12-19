/* NCAAB possession simulator.  Pure functions of a frozen pregame snapshot: no network, no DOM, no clock, no Math.random.
   Runs in three places: the app's main thread (fallback), a Web Worker (this same file), and node (tests + walk-forward).

   One trial = one game: a shared tempo draw, a rating draw per side (how sure the season's numbers are), two 20-minute halves of
   possessions (turnover / shooting foul / field goal, rebounds, non-shooting fouls with the men's bonus: one-and-one from the 7th team
   foul of a half, two shots from the 10th), late-game fouling and pace, then 5-minute overtimes until someone wins (team fouls carry
   over from the second half).  Seeding matches the app's Sim tab (mulberry32 over an FNV-1a hash).                                   */
(function (root) {
  'use strict';
  var VERSION = 'cbb-poss-1.0';

  function mulberry32(a) {
    return function () {
      a |= 0; a = a + 0x6D2B79F5 | 0;
      var t = Math.imul(a ^ a >>> 15, 1 | a);
      t = t + Math.imul(t ^ t >>> 7, 61 | t) ^ t;
      return ((t ^ t >>> 14) >>> 0) / 4294967296;
    };
  }
  function hashStr(s) {
    var h = 2166136261;
    for (var i = 0; i < s.length; i++) { h ^= s.charCodeAt(i); h = Math.imul(h, 16777619); }
    return h >>> 0;
  }
  function stable(v) {
    if (Array.isArray(v)) return '[' + v.map(stable).join(',') + ']';
    if (v && typeof v === 'object') return '{' + Object.keys(v).sort().map(function (k) { return JSON.stringify(k) + ':' + stable(v[k]); }).join(',') + '}';
    return JSON.stringify(v === undefined ? null : v);
  }
  var snapshotHash = function (snap) { return hashStr(stable(snap)).toString(16); };
  var logit = function (p) { return Math.log(p / (1 - p)); };
  var expit = function (x) { return 1 / (1 + Math.exp(-x)); };
  var clamp = function (x, lo, hi) { return x < lo ? lo : x > hi ? hi : x; };
  function gauss(rng) {
    var u = 1 - rng(), v = rng();
    return Math.sqrt(-2 * Math.log(u)) * Math.cos(2 * Math.PI * v);
  }

  /* The frozen pregame snapshot, built ONE way for the app and for validation, from the pipeline's teams document. */
  function buildSnapshot(doc, cfg, game) {
    var t = doc.teams || {}, h = t[game.home], a = t[game.away];
    if (!h || !a || !h.rates || !a.rates || !doc.league || doc.league.mu == null) return null;
    var side = function (x, id) { return { id: id, n: x.n, adjO: x.adjO, adjD: x.adjD, adjT: x.adjT, seO: x.seO, seD: x.seD, rates: x.rates }; };
    var m = cfg.model || {}, fit = doc.fitted || {};
    return {
      v: VERSION, season: cfg.season, neutral: !!game.neutral, home: side(h, game.home), away: side(a, game.away), league: doc.league,
      model: { lateGameSeconds: m.lateGameSeconds, foulMargin: m.foulMargin, gameShootingSd: fit.gameShootingSd || 0,
               scoreStateBeta: fit.scoreStateBeta || 0, durationScale: fit.durationScale || 1,
               tempoSdScale: fit.tempoSdScale == null ? 1 : fit.tempoSdScale }
    };
  }

  /* ── matchup parameters ─────────────────────────────────────────────────────────────────────────────────────────── */
  var SHRINK_GAMES = 4;   /* team rates are pulled toward this season's average while the sample is small */
  function shrunk(rate, lg, n) { return rate == null ? lg : (rate * n + lg * SHRINK_GAMES) / (n + SHRINK_GAMES); }
  function blend(off, def, lg) { return expit(logit(clamp(off, .01, .99)) + logit(clamp(def, .01, .99)) - logit(clamp(lg, .01, .99))); }

  /* per-chance rates for `att` against `dfc` */
  function sideRates(att, dfc, lg, k) {
    var o = att.rates.off, d = dfc.rates.def, L = lg.rates, n = att.n, m = dfc.n;
    var r = {
      tov: blend(shrunk(o.tov, L.tov, n), shrunk(d.tov, L.tov, m), L.tov),
      orb: blend(shrunk(o.orb, L.orb, n), shrunk(d.orb, L.orb, m), L.orb),
      fg2: blend(shrunk(o.fg2, L.fg2, n), shrunk(d.fg2, L.fg2, m), L.fg2),
      fg3: blend(shrunk(o.fg3, L.fg3, n), shrunk(d.fg3, L.fg3, m), L.fg3),
      ft: clamp(shrunk(o.ft, L.ft, n), .4, .95),
      fg3r: clamp(shrunk(o.fg3r, L.fg3r, n) * shrunk(d.fg3r, L.fg3r, m) / L.fg3r, .1, .75),
      ftr: clamp(shrunk(o.ftr, L.ftr, n) * shrunk(d.ftr, L.ftr, m) / L.ftr, .08, .8)
    };
    r.tov = clamp(r.tov * k.tov, .03, .4);
    r.orb = clamp(r.orb * k.orb, .05, .6);
    var nonTov = 1 - r.tov, pFga = nonTov / (1 + 0.475 * r.ftr), pTrip = nonTov - pFga;
    r.pShoot = clamp(pTrip * lg.pbp.ftShootingShare * k.foul, 0, .35);
    r.pNsf = clamp(lg.pbp.nonShootingFoulPerChance * Math.sqrt(shrunk(d.ftr, L.ftr, m) / L.ftr) * k.foul, 0, .25);
    r.andOne = lg.pbp.andOnePerMake;
    r.orbFt = lg.pbp.orbAfterFt;
    return r;
  }

  /* ── one possession.  st = {fouls} is the DEFENSE's team-foul count this half.  Returns points. ─────────────────── */
  function freeThrows(rng, p, n) { var pts = 0, last = 0; for (var i = 0; i < n; i++) { last = rng() < p ? 1 : 0; pts += last; } return { pts: pts, missed: !last }; }
  function possession(rng, r, shift, fg3r, st) {
    var pts = 0, p2 = expit(r.l2 + shift), p3 = expit(r.l3 + shift);
    for (var chance = 0; chance < 8; chance++) {
      if (rng() < r.pNsf) {                                   /* non-shooting foul: shots only in the bonus */
        st.fouls++;
        if (st.fouls >= 7) {
          if (st.fouls >= 10) { var b = freeThrows(rng, r.ft, 2); pts += b.pts; if (b.missed && rng() < r.orbFt) continue; return pts; }
          if (rng() < r.ft) { pts++; if (rng() < r.ft) return pts + 1; }
          if (rng() < r.orbFt) continue;
          return pts;
        }
      }
      var u = rng();
      if (u < r.tov) return pts;
      if (u < r.tov + r.pShoot) {                             /* shooting foul: two shots */
        st.fouls++;
        var f = freeThrows(rng, r.ft, 2); pts += f.pts;
        if (f.missed && rng() < r.orbFt) continue;
        return pts;
      }
      var three = rng() < fg3r;
      if (rng() < (three ? p3 : p2)) {
        pts += three ? 3 : 2;
        if (rng() < r.andOne) { st.fouls++; if (rng() < r.ft) return pts + 1; if (rng() < r.orbFt) continue; }
        return pts;
      }
      if (rng() < r.orb) continue;
      return pts;
    }
    return pts;
  }

  /* points per possession of one side at a given logit shift, with common random numbers so it is smooth in the shift */
  function measurePpp(r, shift, n, seed) {
    var rng = mulberry32(seed), st = { fouls: 0 }, total = 0;
    for (var i = 0; i < n; i++) {
      if (i % 34 === 0) st.fouls = 0;                         /* about one half of possessions */
      total += possession(rng, r, shift, r.fg3r, st);
    }
    return total / n;
  }
  /* shooting shift that makes this side score what the opponent-adjusted ratings expect, so one edge is not counted twice.
     Secant search with one fixed random stream: deterministic, and identical for two mirrored sides. */
  var CAL_SEED = 0x5EED2027, CAL_N = 50000, CAL_CACHE = new Map();
  function calibrateShift(r, targetPpp) {
    var key = [r.tov, r.orb, r.fg2, r.fg3, r.ft, r.fg3r, r.pShoot, r.pNsf, r.andOne, r.orbFt, targetPpp].map(function (v) { return v.toFixed(5); }).join();
    var hit = CAL_CACHE.get(key);
    if (hit) return hit;
    var x0 = 0, y0 = measurePpp(r, x0, CAL_N, CAL_SEED) - targetPpp;
    var x1 = y0 > 0 ? -.15 : .15, y1 = measurePpp(r, x1, CAL_N, CAL_SEED) - targetPpp, first = [x0, y0, x1, y1];
    for (var i = 0; i < 6 && Math.abs(y1) > .0015 && y1 !== y0; i++) {
      var x2 = clamp(x1 - y1 * (x1 - x0) / (y1 - y0), -1.8, 1.8);
      x0 = x1; y0 = y1; x1 = x2; y1 = measurePpp(r, x1, CAL_N, CAL_SEED) - targetPpp;
    }
    var slope = (first[3] - first[1]) / (first[2] - first[0]);
    var out = { shift: x1, slope: slope > .1 ? slope : .5 };
    if (CAL_CACHE.size > 400) CAL_CACHE.clear();
    CAL_CACHE.set(key, out);
    return out;
  }

  /* scale factors used by sensitivity runs; 1 / 0 = the base case */
  function scales(adj) {
    return { pace: adj.pace || 1, tov: adj.tov || 1, orb: adj.orb || 1, foul: adj.foul || 1, shootH: adj.shootH || 0, shootA: adj.shootA || 0,
             rateH: adj.rateH || 0, rateA: adj.rateA || 0 };
  }

  function prepare(snap, adj) {
    var k = scales(adj || {}), lg = snap.league, h = snap.home, a = snap.away, m = snap.model;
    var hca = snap.neutral ? 0 : lg.hca;
    var effH = h.adjO + a.adjD - lg.mu + hca + k.rateH * Math.sqrt(h.seO * h.seO + a.seD * a.seD);
    var effA = a.adjO + h.adjD - lg.mu - hca + k.rateA * Math.sqrt(a.seO * a.seO + h.seD * h.seD);
    var tempo = clamp((h.adjT + a.adjT - lg.muT) * k.pace, 55, 85);
    var rh = sideRates(h, a, lg, k), ra = sideRates(a, h, lg, k);
    rh.l2 = logit(rh.fg2); rh.l3 = logit(rh.fg3); ra.l2 = logit(ra.fg2); ra.l3 = logit(ra.fg3);
    /* calibrate on the BASE rates, then apply a sensitivity change on top, so the change survives instead of being calibrated away */
    var br = prepare.neutralScale;
    var baseH = sideRates(h, a, lg, br), baseA = sideRates(a, h, lg, br);
    baseH.l2 = logit(baseH.fg2); baseH.l3 = logit(baseH.fg3); baseA.l2 = logit(baseA.fg2); baseA.l3 = logit(baseA.fg3);
    var ch = calibrateShift(baseH, clamp(effH, 70, 150) / 100), ca = calibrateShift(baseA, clamp(effA, 70, 150) / 100);
    var durations = lg.pbp.possessionSeconds, mean = 0;
    for (var i = 1; i < durations.length; i++) mean += (durations[i] + durations[i - 1]) / 2;
    mean /= durations.length - 1;
    return {
      h: rh, a: ra, shiftH: ch.shift + k.shootH, shiftA: ca.shift + k.shootA,
      /* logit shift per 1.0 point of points-per-possession, for turning rating uncertainty into shooting */
      perPppH: 1 / ch.slope, perPppA: 1 / ca.slope,
      sdPppH: Math.sqrt(h.seO * h.seO + a.seD * a.seD) / 100, sdPppA: Math.sqrt(a.seO * a.seO + h.seD * h.seD) / 100,
      tempo: tempo, sdTempo: (lg.residSdPoss || 3.5) * (m.tempoSdScale == null ? 1 : m.tempoSdScale), effH: effH, effA: effA,
      durations: durations, durMean: mean,
      gameSd: m.gameShootingSd || 0, scoreBeta: m.scoreStateBeta || 0, durScale: m.durationScale || 1,
      late: lg.pbp.late, lateSeconds: m.lateGameSeconds || 120, foulMargin: m.foulMargin || 10
    };
  }
  prepare.neutralScale = { pace: 1, tov: 1, orb: 1, foul: 1 };

  function duration(rng, p) {
    var d = p.durations, x = rng() * (d.length - 1), i = x | 0;
    if (i >= d.length - 1) return d[d.length - 1];
    return d[i] + (d[i + 1] - d[i]) * (x - i);
  }

  /* one period.  g = game state */
  function period(rng, p, g, seconds, lateFrom, offenseHome) {
    var clock = seconds, home = offenseHome, scale = g.durScale;
    while (clock > 2) {
      var margin = home ? g.h - g.a : g.a - g.h;
      var r = home ? p.h : p.a, def = home ? g.defA : g.defH;
      var shift = (home ? g.shiftH : g.shiftA) - p.scoreBeta * clamp(margin / 20, -1, 1);
      var fg3r = r.fg3r, sec = duration(rng, p) * scale;
      if (lateFrom && clock <= lateFrom) {
        if (margin > 0 && margin <= p.foulMargin) {
          if (rng() < p.late.foulProb) {                      /* the trailing defense fouls on purpose */
            def.fouls++;
            clock -= 3;
            if (def.fouls < 7) continue;                      /* not in the bonus yet: same team keeps the ball */
            var got = 0;
            if (def.fouls >= 10) { got += rng() < r.ft ? 1 : 0; got += rng() < r.ft ? 1 : 0; }
            else if (rng() < r.ft) { got = 1 + (rng() < r.ft ? 1 : 0); }
            if (home) g.h += got; else g.a += got;
            g.poss += .5;
            home = !home;
            continue;
          }
          sec *= p.late.leadSecMult;
        } else if (margin < 0 && margin >= -p.foulMargin) {
          sec *= p.late.trailSecMult;
          fg3r = Math.min(.85, fg3r * p.late.trail3Mult);
        }
      }
      clock -= Math.max(2, Math.min(sec, 45));
      var pts = possession(rng, r, shift, fg3r, def);
      if (home) g.h += pts; else g.a += pts;
      g.poss += .5;
      home = !home;
    }
  }

  function playGame(rng, p, g) {
    var tempo = clamp(p.tempo + p.sdTempo * gauss(rng), 52, 92);
    g.durScale = (1200 / tempo) / p.durMean * p.durScale;
    g.shiftH = p.shiftH + p.perPppH * p.sdPppH * gauss(rng) + p.gameSd * gauss(rng);
    g.shiftA = p.shiftA + p.perPppA * p.sdPppA * gauss(rng) + p.gameSd * gauss(rng);
    g.h = 0; g.a = 0; g.poss = 0; g.ot = 0;
    g.defH.fouls = 0; g.defA.fouls = 0;                       /* defH = fouls committed by the home team (it is defending) */
    var first = rng() < .5;
    period(rng, p, g, 1200, 0, first);
    g.h1h = g.h; g.h1a = g.a;
    g.defH.fouls = 0; g.defA.fouls = 0;
    period(rng, p, g, 1200, p.lateSeconds, !first);
    g.regMargin = g.h - g.a;
    while (g.h === g.a && g.ot < 25) { g.ot++; period(rng, p, g, 300, Math.min(60, p.lateSeconds), rng() < .5); }
    if (g.h === g.a) { if (rng() < .5) g.h++; else g.a++; }    /* unreachable in practice; keeps "no ties" true */
  }

  /* ── distributions ─────────────────────────────────────────────────────────────────────────────────────────────── */
  var KEY = 1024;
  function emptyDist() { return { trials: 0, final: {}, h1: {}, h2: {}, reg: {}, poss: {}, ot: 0, otGames: 0, version: VERSION }; }
  function bump(m, k) { m[k] = (m[k] || 0) + 1; }

  /* Runs trials [from, to) into `dist`.  The stream depends only on the seed and the trial index, so 10k is a prefix of 50k. */
  function runChunk(p, seed, dist, from, to) {
    var g = { h: 0, a: 0, defH: { fouls: 0 }, defA: { fouls: 0 } };
    for (var i = from; i < to; i++) {
      var rng = mulberry32((seed + Math.imul(i + 1, 0x9E3779B1)) >>> 0);
      playGame(rng, p, g);
      bump(dist.final, g.h * KEY + g.a);
      bump(dist.h1, g.h1h * KEY + g.h1a);
      bump(dist.h2, (g.h - g.h1h) * KEY + (g.a - g.h1a));
      bump(dist.reg, g.regMargin);
      bump(dist.poss, Math.round(g.poss));
      if (g.ot) { dist.otGames++; dist.ot += g.ot; }
    }
    dist.trials += to - from;
    return dist;
  }

  function simulate(snap, trials, opts) {
    opts = opts || {};
    var p = prepare(snap, opts.adjust), seed = opts.seed != null ? opts.seed >>> 0 : hashStr(snapshotHash(snap) + '|' + VERSION);
    var dist = emptyDist(), step = opts.chunk || 5000;
    for (var i = 0; i < trials; i += step) {
      runChunk(p, seed, dist, i, Math.min(trials, i + step));
      if (opts.onProgress) opts.onProgress(dist.trials, trials);
    }
    dist.seed = seed; dist.hash = snapshotHash(snap);
    dist.expected = { effHome: p.effH, effAway: p.effA, tempo: p.tempo };
    return dist;
  }

  function entries(joint) {
    return Object.keys(joint).map(function (k) { var n = +k; return [Math.floor(n / KEY), n % KEY, joint[k]]; });
  }
  function hist(joint, f) {
    var m = {};
    entries(joint).forEach(function (e) { var v = f(e[0], e[1]); m[v] = (m[v] || 0) + e[2]; });
    return m;
  }
  function moments(h, n) {
    var keys = Object.keys(h).map(Number).sort(function (a, b) { return a - b; });
    var mean = 0, sq = 0;
    keys.forEach(function (k) { mean += k * h[k]; sq += k * k * h[k]; });
    mean /= n; sq /= n;
    var q = function (p) { var need = p * n, c = 0; for (var i = 0; i < keys.length; i++) { c += h[keys[i]]; if (c >= need) return keys[i]; } return keys[keys.length - 1]; };
    return { mean: mean, sd: Math.sqrt(Math.max(0, sq - mean * mean)), median: q(.5),
             p05: q(.05), p10: q(.1), p25: q(.25), p75: q(.75), p90: q(.9), p95: q(.95),
             pi80: [q(.1), q(.9)], pi90: [q(.05), q(.95)], pi95: [q(.025), q(.975)] };
  }
  var mcSe = function (p, n) { return Math.sqrt(p * (1 - p) / n); };

  /* win/push/loss of one side of a market, from a joint score histogram.  market: 'ml'|'spread'|'total'; side: 'home'|'away'|'over'|'under'.
     `line` is the HOME spread (negative = home favoured) for spreads, the total for totals. */
  function price(joint, trials, market, side, line) {
    var w = 0, push = 0;
    entries(joint).forEach(function (e) {
      var x;
      if (market === 'ml') x = e[0] - e[1];
      else if (market === 'spread') x = e[0] - e[1] + line;
      else x = e[0] + e[1] - line;
      if (side === 'away' || side === 'under') x = -x;
      if (x > 1e-9) w += e[2]; else if (Math.abs(x) <= 1e-9) push += e[2];
    });
    return { win: w / trials, push: push / trials, loss: (trials - w - push) / trials, se: mcSe(w / trials, trials) };
  }
  /* expected net return per unit staked at decimal odds d: pushes are refunded */
  var expectedReturn = function (pr, d) { return pr.win * (d - 1) - pr.loss; };
  var americanToDecimal = function (a) { return a > 0 ? 1 + a / 100 : 1 + 100 / -a; };
  /* remove the vig from the two matched sides of one market (same book, same moment, same line) */
  function noVig(amA, amB) {
    if (!amA || !amB) return null;
    var a = 1 / americanToDecimal(amA), b = 1 / americanToDecimal(amB);
    return { a: a / (a + b), b: b / (a + b), hold: a + b - 1 };
  }

  function summarize(dist) {
    var n = dist.trials, margin = hist(dist.final, function (h, a) { return h - a; }), total = hist(dist.final, function (h, a) { return h + a; });
    var share = function (h, f) { var c = 0; Object.keys(h).forEach(function (k) { if (f(+k)) c += h[k]; }); return c / n; };
    var home = price(dist.final, n, 'ml', 'home');
    return {
      trials: n, seed: dist.seed, hash: dist.hash, version: dist.version, expected: dist.expected,
      home: moments(hist(dist.final, function (h) { return h; }), n), away: moments(hist(dist.final, function (h, a) { return a; }), n),
      margin: moments(margin, n), total: moments(total, n),
      h1: { home: moments(hist(dist.h1, function (h) { return h; }), n), away: moments(hist(dist.h1, function (h, a) { return a; }), n),
            margin: moments(hist(dist.h1, function (h, a) { return h - a; }), n), total: moments(hist(dist.h1, function (h, a) { return h + a; }), n),
            win: price(dist.h1, n, 'ml', 'home') },
      h2: { home: moments(hist(dist.h2, function (h) { return h; }), n), away: moments(hist(dist.h2, function (h, a) { return a; }), n),
            margin: moments(hist(dist.h2, function (h, a) { return h - a; }), n), total: moments(hist(dist.h2, function (h, a) { return h + a; }), n),
            win: price(dist.h2, n, 'ml', 'home') },
      poss: moments(dist.poss, n),
      pHome: home.win, pAway: home.loss, pHomeSe: home.se,
      pOvertime: dist.otGames / n,
      pClose: share(margin, function (m) { return Math.abs(m) <= 5; }),
      pBlowout: share(margin, function (m) { return Math.abs(m) >= 20; }),
      marginHist: margin, totalHist: total
    };
  }

  /* plausible season-sized changes; a recommendation that changes sides under any of them is flagged */
  var SCENARIOS = [
    ['Slower pace', { pace: .95 }], ['Faster pace', { pace: 1.05 }],
    ['Home shoots cold', { shootH: -.08 }], ['Away shoots cold', { shootA: -.08 }],
    ['More turnovers', { tov: 1.12 }], ['Fewer turnovers', { tov: .88 }],
    ['More offensive boards', { orb: 1.12 }], ['Fewer offensive boards', { orb: .88 }],
    ['Tighter whistle', { foul: 1.2 }], ['Looser whistle', { foul: .8 }],
    ['Home rating -1 SE', { rateH: -1 }], ['Away rating -1 SE', { rateA: -1 }]
  ];
  function sensitivity(snap, markets, trials) {
    trials = trials || 4000;
    var seed = hashStr(snapshotHash(snap) + '|sens');
    var run = function (adj) { var d = simulate(snap, trials, { adjust: adj, seed: seed });
      return markets.map(function (m) { var pr = price(d.final, d.trials, m.market, m.side, m.line); return pr.win / Math.max(1e-9, pr.win + pr.loss); }); };
    var base = run({});
    var rows = SCENARIOS.map(function (s) {
      var p = run(s[1]);
      return { name: s[0], p: p, delta: p.map(function (v, i) { return v - base[i]; }) };
    });
    var flips = markets.map(function (m, i) { return rows.filter(function (r) { return (r.p[i] - .5) * (base[i] - .5) < 0; }).map(function (r) { return r.name; }); });
    return { trials: trials, base: base, rows: rows, flips: flips };
  }

  /* ── recommendations.  ONE rule set for the card (cbb_ui.js) and the trial record (scripts/cbb_node_runner.js). ─────────────── */
  /* grade() and capLine() mirror tier() and _capMktP() in app.html; scripts/test_cbb_ui.py checks they stay equal. */
  function grade(p, e) { return (p >= .67 && e >= .05) ? 3 : (p >= .62 && e >= .03) ? 2 : (p >= .55 && e >= .01) ? 1 : 0; }
  function capLine(p) { return (p > 0 && p < 1) ? clamp(p, 1 - .68, .68) : p; }
  /* both sides of the three markets for one price object.  Spread lines are the HOME spread. */
  function marketSides(o) {
    var out = [];
    if (!o) return out;
    if (o.homeML || o.awayML) {
      out.push({ key: 'mlH', market: 'ml', betType: 'ML', side: 'home', line: 0, price: o.homeML, other: o.awayML });
      out.push({ key: 'mlA', market: 'ml', betType: 'ML', side: 'away', line: 0, price: o.awayML, other: o.homeML });
    }
    if (o.spread != null) {
      out.push({ key: 'spH', market: 'spread', betType: 'SPREAD', side: 'home', line: o.spread, price: o.spreadHomeOdds, other: o.spreadAwayOdds });
      out.push({ key: 'spA', market: 'spread', betType: 'SPREAD', side: 'away', line: o.spread, price: o.spreadAwayOdds, other: o.spreadHomeOdds });
    }
    if (o.total != null) {
      out.push({ key: 'ov', market: 'total', betType: 'OU', side: 'over', line: o.total, price: o.overOdds, other: o.underOdds });
      out.push({ key: 'un', market: 'total', betType: 'OU', side: 'under', line: o.total, price: o.underOdds, other: o.overOdds });
    }
    return out;
  }
  /* x = {dist, side, gate:{name,n}, gates, recommend, carried, ageHours, started, postponed, flips, cap, tier} */
  function assess(x) {
    var s = x.side, rec = x.recommend || {}, pr = price(x.dist.final, x.dist.trials, s.market, s.side, s.line);
    var share = pr.win / Math.max(1e-9, pr.win + pr.loss);
    var p = s.betType === 'ML' ? share : (x.cap || capLine)(share, s.betType, s.side);
    var dec = s.price ? americanToDecimal(s.price) : null;
    var evv = dec == null ? null : (1 - pr.push) * (p * dec - 1);
    var nv = noVig(s.price, s.other);
    var g = evv == null ? 0 : (x.tier ? x.tier(p, evv, s.betType) : grade(p, evv));
    var why = [];
    if (x.gate.name === 'collect') why.push('under ' + x.gates.collectBelow + ' games: collecting data');
    if (x.gate.name === 'experimental') why.push('small sample (' + x.gate.n + ' games): projection only');
    if (!s.price) why.push('no price');
    if (s.price && !nv) why.push('one-sided price');
    if (x.carried) why.push('price is carried over from an earlier run');
    else if (x.ageHours != null && x.ageHours > rec.maxPriceAgeHours) why.push('price is older than ' + rec.maxPriceAgeHours + ' hours');
    if (x.started) why.push('game has started');
    if (x.postponed) why.push('postponed or cancelled');
    var maxGap = rec.maxModelMarketGap * (x.gate.name === 'review' ? .5 : 1);
    if (nv && Math.abs(p - nv.a) > maxGap) why.push('model is ' + (Math.abs(p - nv.a) * 100).toFixed(1) + '% from the market: likely a model miss');
    if (x.flips && x.flips.length) why.push('flips under: ' + x.flips.join(', '));
    return { p: p, raw: share, win: pr.win, push: pr.push, loss: pr.loss, se: pr.se, dec: dec, ev: evv, market: nv ? nv.a : null, grade: g, why: why };
  }

  var API = { VERSION: VERSION, buildSnapshot: buildSnapshot, mulberry32: mulberry32, hashStr: hashStr, snapshotHash: snapshotHash, prepare: prepare, possession: possession,
              simulate: simulate, runChunk: runChunk, emptyDist: emptyDist, summarize: summarize, price: price, expectedReturn: expectedReturn,
              americanToDecimal: americanToDecimal, noVig: noVig, sensitivity: sensitivity, playGame: playGame, period: period, KEY: KEY,
              grade: grade, capLine: capLine, marketSides: marketSides, assess: assess };

  if (typeof module !== 'undefined' && module.exports) module.exports = API;
  else root.CBBEngine = API;

  /* Web Worker entry: {id, snapshot, trials, markets} -> progress messages, then {summary, dist, sensitivity}.  Cancel = terminate(). */
  if (typeof WorkerGlobalScope !== 'undefined' && root instanceof WorkerGlobalScope) {
    root.onmessage = function (ev) {
      var q = ev.data;
      try {
        var dist = simulate(q.snapshot, q.trials, { onProgress: function (done, total) { root.postMessage({ id: q.id, progress: done, total: total }); } });
        var sens = q.markets && q.markets.length ? sensitivity(q.snapshot, q.markets) : null;
        root.postMessage({ id: q.id, done: true, dist: dist, summary: summarize(dist), sensitivity: sens });
      } catch (e) {
        root.postMessage({ id: q.id, error: String(e && e.message || e) });
      }
    };
  }
})(typeof self !== 'undefined' ? self : this);
