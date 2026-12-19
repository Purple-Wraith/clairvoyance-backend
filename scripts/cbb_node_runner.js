#!/usr/bin/env node
/* Runs the app's own simulator (docs/cbb_engine.js) for the validation script.  stdin: {cfg, fitted, trials, docs:{day: teamsDoc},
   games:[{id, day, home, away, neutral, lines:[{key, market, side, line}]}]}.  stdout: {results:{id: {...}}}.  No second simulator. */
const path = require('path');
const E = require(path.join(__dirname, '..', 'docs', 'cbb_engine.js'));

let raw = '';
process.stdin.on('data', d => { raw += d; });
process.stdin.on('end', () => {
  const q = JSON.parse(raw);
  const results = {};
  for (const g of q.games) {
    const doc = Object.assign({}, q.docs[g.day], { fitted: q.fitted || {} });
    const snap = E.buildSnapshot(doc, q.cfg, { home: g.home, away: g.away, neutral: g.neutral });
    if (!snap) continue;
    const dist = E.simulate(snap, q.trials || 10000), s = E.summarize(dist);
    const lines = {};
    for (const l of g.lines || []) {
      const p = E.price(dist.final, dist.trials, l.market, l.side, l.line);
      lines[l.key] = { win: p.win, push: p.push, loss: p.loss };
    }
    /* trial record: the same rules the card applies.  One pick per market at most: the graded, unblocked side with the best value. */
    let picks, leans;
    if (g.trial) {
      const t = g.trial, sides = E.marketSides(t.odds), rec = q.cfg.recommend;
      const marketOf = s0 => ({ market: s0.market, side: s0.market === 'total' ? 'over' : 'home', line: s0.line });
      const markets = [];
      for (const s0 of sides) { const m = marketOf(s0); if (!markets.some(x => x.market === m.market)) markets.push(m); }
      const sens = markets.length ? E.sensitivity(snap, markets) : null;
      const best = {}, lean = {};
      for (const side of sides) {
        const i = markets.findIndex(x => x.market === side.market);
        const r = E.assess({ dist, side, gate: t.gate, gates: q.cfg.gates, recommend: rec, ageHours: 0, carried: false, started: false, postponed: false, flips: sens.flips[i] });
        const row = { key: side.key, market: side.market, side: side.side, line: side.line, price: side.price, p: r.p, ev: r.ev, marketProb: r.market, grade: r.grade };
        /* lean: the side the model likes in every market that has a price on both sides, recommended or not */
        if (r.market != null && (!lean[side.market] || r.p > lean[side.market].p)) lean[side.market] = { ...row, blocked: r.why };
        if (r.why.length || !(r.grade > 0)) continue;
        if (!best[side.market] || r.ev > best[side.market].ev) best[side.market] = row;
      }
      picks = Object.values(best);
      leans = Object.values(lean);
    }
    results[g.id] = {
      picks,
      leans,
      pHome: s.pHome, margin: s.margin.mean, marginSd: s.margin.sd, total: s.total.mean, totalSd: s.total.sd,
      marginPi: [s.margin.pi80, s.margin.pi90, s.margin.pi95], totalPi: [s.total.pi80, s.total.pi90, s.total.pi95],
      poss: s.poss.mean, pOt: s.pOvertime, lines, hash: dist.hash,
    };
  }
  process.stdout.write(JSON.stringify({ results }));
});
