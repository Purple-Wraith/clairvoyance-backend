#!/usr/bin/env python3
"""PARITY: the Scores tab's numbers for an upcoming game must be the numbers that game's card states (owner 2026-12-01: "run thorough audit and fix all issues"; audits A6 / B5 / B6 / B8).

The Scores tab used to re-simulate every game with its own copy of the engine call (_simEngine / _simRun) and drifted from the sport cards: no date window and no neutral flag when a game had no posted total
(NFL injuries applied 15+ days out), a 50/50 total anchor where the CFB card keeps 70% of the model, no OT-goal add / euro under-bias shift in hockey (SHL OVER% +6 points), and for soccer the raw 3-way
(Liverpool v Sunderland 64% on Scores, 84% on the card).  Now _scSimCompute calls _simEngine, which calls each league's ensemble the way that league's card does and reads the card's stated numbers through the
card's own helpers (_nbaCoverP, _nflCardProbs, _cfbCardProbs, _socCardCore, _socCardOverP, the hockey ensembles' ouP / favCoverP).  This test keeps it that way, independently: for EVERY upcoming game in
the schedule files (all leagues; TBD placeholders skipped) it runs the league's REAL card builder (the same function the sport tab renders), reads what the card stated from the lock capture it fills
(window._autoLockLegs: the graded probabilities of its ML / spread / O-U rows and its projection line), and compares with _scSimCompute -- win probability within 1.5 points, projected total / score within
0.15 goals (hockey, soccer) or 1.5 points (basketball, football), the posted total's OVER probability and the posted spread's cover probability within 1.5 points.  Outliers are printed and fail the test.
Unit tests pin the three arguments the old Scores sim dropped: the 8-day injury window (the game's date), the neutral-site flag and the market anchor, for a game with and without a posted total.

Runs against the repo's own docs/*.json (ESPN and every other host are blocked; ?nosb=1 keeps Supabase untouched):

    python3 scripts/test_sim_card_parity.py
"""
import functools, http.server, json, socketserver, threading, unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOL_P = 0.015
TOL_GOALS, TOL_PTS = 0.15, 1.5


class Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *a, **k):
        pass


# One page.evaluate: builds every upcoming game, runs its card and _scSimCompute, returns a row per game.
COLLECT = r"""async()=>{
  const out=[],simN={};
  const all=['nba','nhl','nfl','cfb','liiga','shl','nla','extraliga'];
  for(const k of all){try{await _simEnsureData(k);}catch(e){}}
  await Promise.all([loadNFLData(),loadCFBData()]);
  // soccer: the schedule snapshots (today / tomorrow) plus synthetic fixtures between each league's own clubs, with and without market odds (ESPN is unreachable here)
  const SOC={pl:'pl',liga:'liga',ita:'seriea',cl:'cl'},soc=[];
  const fb=await fetch('soccer_fbref.json').then(r=>r.json());
  for(const f of ['soccer_schedule.json','soccer_schedule_tomorrow.json']){try{const d=await fetch(f).then(r=>r.json());Object.keys(d.leagues||{}).forEach(lk=>{if(SOC[lk])(d.leagues[lk]||[]).forEach(g=>soc.push([lk,Object.assign({},g,{status:'pre'})]));});}catch(e){}}
  Object.keys(SOC).forEach(lk=>{const T=Object.keys((fb[lk]&&fb[lk].teams)||{}).slice(0,16);
    for(let i=0;i+1<T.length;i+=2){
      soc.push([lk,{id:'syn-a'+lk+i,home:T[i],away:T[i+1],status:'pre',date:'2026-12-20T20:00Z'}]);                                                  // no market at all
      soc.push([lk,{id:'syn-b'+lk+i,home:T[i+1],away:T[i],status:'pre',date:'2026-12-20T20:00Z',hML:-150,dML:270,aML:380,ou:2.5}]);                  // priced: market blend + posted total
      soc.push([lk,{id:'syn-c'+lk+i,home:T[i],away:T[(i+3)%T.length],status:'pre',date:'2026-12-20T20:00Z',hML:420,dML:310,aML:-160,ou:3.5}]);}});
  const keep={};soc.forEach(([lk,g])=>{(keep[lk]=keep[lk]||[]).push(g);});
  Object.keys(keep).forEach(lk=>{_leagueScoreCache[lk]=keep[lk];_leagueScoreCacheTs[lk]=Date.now()+3600e3;});

  const capture=fn=>{const saved=window._autoLockLegs;window._autoLockLegs=[];let err=null;try{fn();}catch(e){err=String(e&&e.stack||e).slice(0,240);}const legs=window._autoLockLegs;window._autoLockLegs=saved;return{leg:legs[0]||null,err};};
  const mk=(side,leg)=>{const m=leg&&leg.markets.find(x=>x.side===side);return m?m:null;};
  const num=s=>s==null?null:parseFloat(s);
  // what the card stated, read back from its own lock capture
  const read=(leg,H,A,kind)=>{
    const r={hP:null,aP:null,dP:null,line:null,over:null,sp:null,hM:null,aM:null,tM:null};if(!leg)return r;
    const ml=s=>leg.markets.find(x=>x.label===s);
    if(kind==='soc'){const h=mk('home',leg),a=mk('away',leg),d=mk('draw',leg);r.hP=h&&h.prob;r.aP=a&&a.prob;r.dP=d&&d.prob;}
    else{const h=ml(H+' ML'),a=ml(A+' ML');r.hP=h&&h.prob;r.aP=a&&a.prob;}
    const ov=mk('over',leg);if(ov){r.over=ov.prob;r.line=num(String(ov.label).replace(/^OVER\s+/,''));}
    const sf=mk('sprdFav',leg)||mk('plFav',leg)||mk('ahFav',leg);
    if(sf&&kind!=='soc'){const m=/^(.*)\s-([\d.]+)$/.exec(sf.label);if(m)r.sp={fav:m[1]===H?'h':m[1]===A?'a':null,pts:num(m[2]),p:sf.prob};}
    const t=String(leg.mcSummary||'');let m;
    if((m=/PROJ: (.*) ([\d.]+) [–-] (.*) ([\d.]+) \(Total ([\d.]+)/.exec(t))){if(kind==='soc'){r.hM=num(m[2]);r.aM=num(m[4]);r.tM=r.hM+r.aM;}else{r.aM=num(m[2]);r.hM=num(m[4]);r.tM=num(m[5]);}}
    else if((m=/xG PROJ: (.*) ([\d.]+) [–-] (.*) ([\d.]+)$/.exec(t))){r.hM=num(m[2]);r.aM=num(m[4]);r.tM=r.hM+r.aM;}
    else if((m=/MC PROJ TOTAL: ([\d.]+) · (\S+) projected -([\d.]+)/.exec(t))){r.tM=num(m[1]);const mg=num(m[3]),hf=m[2]===H;r.hM=(r.tM+(hf?mg:-mg))/2;r.aM=(r.tM-(hf?mg:-mg))/2;}
    return r;};
  const row=(k,tag,home,away,sched,cardFn,kind,H,A)=>{
    const o={k,tag,home,away,card:null,scores:null,err:null};
    const c=capture(cardFn);o.err=c.err;o.card=read(c.leg,H,A,kind);o.hasCard=!!c.leg;
    try{o.scores=_scSimCompute({k,tag,home,away,startMs:Date.parse(sched.date)});}catch(e){o.err=(o.err||'')+' SCORES '+String(e&&e.stack||e).slice(0,200);}
    // the SIMULATIONS tab's own run (default switches) for a sample of first-meeting fixtures: its win probability must be the card's too
    simN[k]=(simN[k]||0)+1;
    if(simN[k]<=40&&o.scores){try{
      const hn=_scSimName({k,home,away},'h'),an=_scSimName({k,home,away},'a');
      if(hn&&an&&_simSchedGame(k,hn,an)===_simSchedGame(k,hn,an,Date.parse(sched.date))){
        const r=_simRun(k,hn,an,20000,{injury:true,home:true,neutral:false,playoff:false,form:true,weather:false});
        o.sim={hP:r.hP,aP:r.aP,dP:r.dP||0,over:r.lineSrc==='posted'?r.overP:null,line:r.lineSrc==='posted'?r.line:null};}
    }catch(e){o.err=(o.err||'')+' SIM '+String(e&&e.stack||e).slice(0,200);}}
    out.push(o);};
  const tbd=x=>!x||/^tbd$/i.test(String(x));
  // NBA
  for(const g of _NBA_SCHED.games.filter(g=>g.state==='pre'&&!g.carried&&!g.postponed&&!tbd(g.home)&&!tbd(g.away))){
    const odds={overUnder:g.ou!=null?g.ou:g.overUnder,homeTeamOdds:{moneyLine:g.homeML},awayTeamOdds:{moneyLine:g.awayML},details:g.spread!=null&&g.spread!==0?((g.spread<0?g.home:g.away)+' -'+Math.abs(g.spread)):''};
    const ev={id:g.id,date:g.date,season:{type:2},competitions:[{competitors:[{homeAway:'home',score:'0',team:{abbreviation:g.home,displayName:g.home}},{homeAway:'away',score:'0',team:{abbreviation:g.away,displayName:g.away}}],status:{type:{state:'pre'}},odds:[odds]}]};
    row('nba','NBA',g.home,g.away,g,()=>_nbaGameCard(ev),'ml',g.home,g.away);}
  // NHL: the SCHEDULE card (renderNHLUpcoming / Top Picks / the lock warm-up).  NOT _nhlGameCard: its containers (#nhl-games, #nhl-week-list) left the page 2026-09-16, and a fake ESPN event built from the schedule
  // file handed it day-old prices as "live" ones, so this test failed whenever that file was older than the 18 h price cap (2026-12-07).  Fixed-data version: test_nhl_sim_card_fixture.py
  for(const g of _NHL_SCHEDULE_DATA.games.filter(g=>g.state==='pre'&&!tbd(g.home)&&!tbd(g.away))){
    row('nhl','NHL',g.home,g.away,g,()=>_nhlUpcomingCard(g,0),'ml',g.home,g.away);}
  // NFL / CFB (the lock-eligibility gate of the CFB capture is lifted for the test only, so every game's stated numbers can be read)
  const keepElig=window._cfbLockEligible;window._cfbLockEligible=()=>true;
  try{
    for(const g of _simFlatWeeks(_NFL_DATA).filter(g=>g.state==='pre'&&!tbd(g.home)&&!tbd(g.away))){
      const nm=(_NFL_DATA.teams[g.home]||{}).name,an=(_NFL_DATA.teams[g.away]||{}).name;if(!nm||!an)continue;
      row('nfl','NFL',g.home,g.away,g,()=>_nflGameCard2(g),'ml',g.home,g.away);}
    for(const g of _simFlatWeeks(_CFB_DATA).filter(g=>g.state==='pre'&&!tbd(g.home)&&!tbd(g.away))){
      row('cfb','CFB',g.home,g.away,g,()=>_cfbGameCard(g),'ml',g.home,g.away);}
  }finally{window._cfbLockEligible=keepElig;}
  // European hockey (the Scores card carries the club's display name)
  const EU={liiga:[_LIIGA_DATA,_liigaMatchCardRaw],shl:[_SHL_DATA,_shlMatchCardRaw],nla:[_NLA_DATA,_nlaMatchCardRaw],extraliga:[_EXTRALIGA_DATA,_extraligaMatchCardRaw]};
  for(const k of Object.keys(EU)){const[D,fn]=EU[k];
    for(const g of (D.games||[]).filter(g=>g.state==='pre'&&!tbd(g.homeName)&&!tbd(g.awayName)&&D.teams[g.home]&&D.teams[g.away]))
      row(k,k.toUpperCase(),g.homeName,g.awayName,g,()=>fn(g),'ml',g.homeName,g.awayName);}
  // soccer
  for(const[lk,g]of soc){const k=SOC[lk];
    row(k,k.toUpperCase(),g.home,g.away,g,()=>_renderSocMatchCardRaw(g,lk),'soc',g.home,g.away);}
  return out;
}"""


def diffs(o):
    """-> list of (what, scores value, card value, tolerance) for one game; [] when it agrees."""
    s, c = o["scores"], o["card"]
    bad = []
    goals = o["k"] in ("nhl", "liiga", "shl", "nla", "extraliga", "pl", "liga", "seriea", "cl")
    tol = TOL_GOALS if goals else TOL_PTS

    def chk(what, a, b, t):
        if a is None or b is None:
            return
        if abs(a - b) > t:
            bad.append((what, round(a, 4), round(b, 4), t))
    chk("home win", s["hP"], c["hP"], TOL_P)
    chk("away win", s["aP"], c["aP"], TOL_P)
    if s.get("soccer"):
        chk("draw", s["dP"], c["dP"], TOL_P)
    chk("projected total", s["tM"], c["tM"], tol)
    chk("projected home score", s["hM"], c["hM"], tol)
    chk("projected away score", s["aM"], c["aM"], tol)
    if s["line"] is not None and c["line"] is not None:
        chk("posted total", s["line"], c["line"], 0.01)
        chk("OVER probability", s["leanP"] if s["lean"] == "O" else 1 - s["leanP"], c["over"], TOL_P)
    if s["sp"] is not None and c["sp"] is not None:
        if s["sp"]["fav"] != c["sp"]["fav"]:
            bad.append(("spread favourite", s["sp"]["fav"], c["sp"]["fav"], 0))
        else:
            chk("spread points", s["sp"]["pts"], c["sp"]["pts"], 0.01)
            chk("spread cover probability", s["sp"]["p"], c["sp"]["p"], TOL_P)
    return bad


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from playwright.sync_api import sync_playwright
        socketserver.TCPServer.allow_reuse_address = True
        cls.srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), functools.partial(Quiet, directory=str(ROOT / "docs")))
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.pw = sync_playwright().start()
        cls.b = cls.pw.chromium.launch()
        ctx = cls.b.new_context(viewport={"width": 1300, "height": 900}, timezone_id="America/Denver", locale="en-US")
        cls.pg = ctx.new_page()
        cls.pg.set_default_timeout(120000)
        cls.errors = []
        cls.pg.on("pageerror", lambda e: cls.errors.append(str(e)))
        port = cls.srv.server_address[1]
        cls.pg.route("**/*", lambda r: r.continue_() if r.request.url.startswith(f"http://127.0.0.1:{port}/") else r.abort())
        cls.pg.goto(f"http://127.0.0.1:{port}/app.html?nosb=1", wait_until="domcontentloaded")
        cls.pg.wait_for_function("typeof _scSimCompute==='function'&&typeof _simEngine==='function'&&typeof _nflCardProbs==='function'&&typeof _socCardCore==='function'")
        cls.pg.wait_for_function("window.__CV_FBREF!=null", timeout=60000)
        cls.pg.wait_for_timeout(3000)

    @classmethod
    def tearDownClass(cls):
        cls.b.close(); cls.pw.stop(); cls.srv.shutdown()

class Parity(Base):
    _rows = None

    def rows(self):
        if Parity._rows is None:
            Parity._rows = self.pg.evaluate(COLLECT)
        return Parity._rows

    def test_every_upcoming_game_states_the_same_numbers_on_scores_and_on_its_card(self):
        rows = self.rows()
        self.assertEqual([r for r in rows if r["err"]], [], "a card or the Scores compute threw")
        compared, outliers, nocard, noscores = {}, [], [], []
        n_total = n_spread = 0
        worst = {}
        for o in rows:
            if o["scores"] is None and not o["hasCard"]:
                continue                                                           # no team model on either side: nothing to compare
            if o["scores"] is None or not o["hasCard"]:
                (noscores if o["scores"] is None else nocard).append(f'{o["tag"]} {o["away"]} at {o["home"]}')
                continue
            compared[o["tag"]] = compared.get(o["tag"], 0) + 1
            if o["scores"]["line"] is not None and o["card"]["over"] is not None:
                n_total += 1
            if o["scores"]["sp"] is not None and o["card"]["sp"] is not None:
                n_spread += 1
            for what, a, b, t in diffs(o):
                outliers.append(f'{o["tag"]:9} {o["away"]} at {o["home"]}: {what}: Scores {a} vs card {b} (tolerance {t})')
            s, c = o["scores"], o["card"]
            for key, a, b in (("win", s["hP"], c["hP"]), ("total", s["tM"], c["tM"])):
                if a is not None and b is not None:
                    worst[(o["tag"], key)] = max(worst.get((o["tag"], key), 0), abs(a - b))
        print("\ngames compared per league:", dict(sorted(compared.items())), "| with a posted total:", n_total, "| with a posted spread:", n_spread)
        print("largest difference (win probability / projected total) per league:", {f"{t} {k}": round(v, 4) for (t, k), v in sorted(worst.items())})
        if outliers:
            print("OUTLIERS:\n  " + "\n  ".join(outliers[:60]))
        self.assertEqual(outliers, [])
        self.assertEqual(noscores, [], "the card has numbers but the Scores compute returned no team model")
        self.assertEqual(nocard, [], "the Scores compute has numbers but the card captured none")
        self.assertGreater(n_total, 0, "no game had a posted total on both sides: the O/U comparison never ran")
        self.assertGreater(n_spread, 0, "no game had a posted spread on both sides: the spread comparison never ran")
        for tag in ("NBA", "NHL", "NFL", "CFB", "SHL", "PL"):
            self.assertGreater(compared.get(tag, 0), 0, f"{tag}: no game was compared (is the schedule file empty?)")
        self.assertEqual(self.errors, [])

    def test_the_simulations_tab_default_run_matches_the_card_too(self):
        n, bad = 0, []
        for o in self.rows():
            sm, c = o.get("sim"), o["card"]
            if not sm or c["hP"] is None:
                continue
            n += 1
            soccer = o["k"] in ("pl", "liga", "seriea", "cl")
            tol = 0.002 if soccer else 0.03                                               # soccer: the card's exact 3-way; the others: 20,000 sampled games (about 0.35 points of noise)
            z = (c["hP"] + c["dP"] + c["aP"]) if soccer else 1.0                          # the tab shows a distribution, so it rescales a soccer 3-way that the card calibrates side by side (a no-op once it adds to 1)
            for what, a, b in (("home win", sm["hP"], c["hP"] / z), ("away win", sm["aP"], c["aP"] / z)) + ((("draw", sm["dP"], c["dP"] / z),) if soccer else ()):
                if abs(a - b) > tol:
                    bad.append(f'{o["tag"]} {o["away"]} at {o["home"]}: {what}: simulation tab {a:.4f} vs card {b:.4f}')
            if o["k"] in ("nhl", "liiga", "shl", "nla", "extraliga") and sm["over"] is not None and c["over"] is not None and abs(sm["over"] - c["over"]) > 0.035:
                bad.append(f'{o["tag"]} {o["away"]} at {o["home"]}: OVER: simulation tab {sm["over"]:.4f} vs card {c["over"]:.4f}')
        print(f"\nSIMULATIONS tab runs compared with their cards: {n}")
        self.assertGreater(n, 20)
        self.assertEqual(bad, [])

    def test_the_hockey_scores_total_lean_is_the_cards_stated_over(self):
        # SHL OVER% was ~6 points above the card (no OT-goal add, no under-bias shift): the lean must now be exactly the ensemble's stated ouP
        rows = [o for o in self.rows() if o["k"] in ("shl", "liiga", "nla", "extraliga") and o["scores"] and o["scores"]["line"] is not None and o["card"]["over"] is not None]
        for o in rows:
            s = o["scores"]
            self.assertAlmostEqual(s["leanP"] if s["lean"] == "O" else 1 - s["leanP"], o["card"]["over"], delta=0.002, msg=f'{o["tag"]} {o["away"]} at {o["home"]}')


ARGS = r"""async()=>{
  await Promise.all([loadNFLData(),loadCFBData()]);await _simEnsureData('nfl');
  const F={injury:true,home:true,neutral:false,playoff:false,form:true,weather:false};
  const out={};
  const wk=_simFlatWeeks(_NFL_DATA).filter(g=>g.state==='pre'&&g.home!=='TBD'&&g.away!=='TBD'&&_NFL_DATA.teams[g.home]&&_NFL_DATA.teams[g.away]);
  const nm=a=>_NFL_DATA.teams[a].name;
  const run=(g,flags)=>{const m=_simEngine('nfl',nm(g.home),nm(g.away),flags||F,null);return m;};
  // 1. a game with NO posted total: the engine must still get the schedule record (date window)
  const g1=Object.assign({},wk.find(g=>g.overUnder!=null)||wk[0]);
  const real=_simFlatWeeks(_NFL_DATA).find(x=>x.home===g1.home&&x.away===g1.away&&x.state==='pre');
  const saved={ou:real.overUnder};real.overUnder=null;
  const noTotal=run(g1);
  const hk=g1.home,ak=g1.away;
  const direct=nflEns(hk,ak,null,Object.assign({},real,{id:undefined,city:undefined}));
  out.noTotalP=[noTotal.p,direct.p];
  out.noTotalCard=noTotal.card&&{hP:noTotal.card.hP,line:noTotal.card.line};
  // the same game pushed 30 days out: the injury window (8 days) must be honoured, so the schedule date must reach the engine
  const far=Object.assign({},real,{date:new Date(Date.now()+30*86400e3).toISOString(),id:undefined,city:undefined});
  const near=Object.assign({},real,{date:new Date(Date.now()+1*86400e3).toISOString(),id:undefined,city:undefined});
  out.farNear=[nflEns(hk,ak,null,far).mcD.avgMargin,nflEns(hk,ak,null,near).mcD.avgMargin];
  Object.assign(real,{date:far.date});const farRun=run(g1);Object.assign(real,{date:near.date});const nearRun=run(g1);
  out.engineFarNear=[farRun.p,nearRun.p];
  out.directFarNear=[nflEns(hk,ak,null,far).p,nflEns(hk,ak,null,near).p];
  // 2. neutral site on the schedule record
  real.date=near.date;real.neutralSite=false;const home=run(g1).p;real.neutralSite=true;const neutral=run(g1).p;real.neutralSite=false;
  out.neutral=[home,neutral,nflEns(hk,ak,null,Object.assign({},near,{neutralSite:true})).p];
  real.overUnder=saved.ou;
  // 3. CFB anchor: with a posted total the sim keeps the engine's own weight on the line
  const cg=_simFlatWeeks(_CFB_DATA).find(g=>g.state==='pre'&&g.overUnder!=null);
  let cfb=null;
  if(cg){const names={};Object.keys(_CFB_DATA.conferences).forEach(c=>_CFB_DATA.conferences[c].forEach(t=>names[t.abbr]=t.name));
    if(names[cg.home]&&names[cg.away]){const posted=_simPosted('cfb',names[cg.home],names[cg.away]);const m=_simEngine('cfb',names[cg.home],names[cg.away],F,posted);
      cfb={wMkt:m.wMkt,keep:CFB_MKT_ANCHOR.total.keep,posted:!!posted,overP:m.card&&m.card.overP,direct:_cfbCardProbs(cg,cfbEns(cg.home,cg.away,cg.overUnder,cg).mcD).overP,
           center:null};
      const r=_simRun('cfb',names[cg.home],names[cg.away],4000,F);cfb.center=r.center;cfb.model=r.modelT;cfb.line=r.line;cfb.mkt=r.mktMu;cfb.totMean=r.totMean;}}
  out.cfb=cfb;
  return out;
}"""


class Arguments(Base):
    """The three inputs the old Scores sim dropped for a game without a posted total (date window, neutral flag), and the CFB market anchor."""
    _a = None

    def args(self):
        if Arguments._a is None:
            Arguments._a = self.pg.evaluate(ARGS)
        return Arguments._a

    def test_a_game_without_a_posted_total_still_gets_its_schedule_record(self):
        a = self.args()
        self.assertAlmostEqual(a["noTotalP"][0], a["noTotalP"][1], delta=1e-9)

    def test_the_injury_window_follows_the_games_date_in_the_engine_view(self):
        a = self.args()
        self.assertAlmostEqual(a["engineFarNear"][0], a["directFarNear"][0], delta=1e-9)      # a game 30 days out: no injuries, exactly like the card
        self.assertAlmostEqual(a["engineFarNear"][1], a["directFarNear"][1], delta=1e-9)      # tomorrow: injuries apply

    def test_a_neutral_site_game_keeps_its_flag(self):
        a = self.args()
        home, neutral, direct = a["neutral"]
        self.assertAlmostEqual(neutral, direct, delta=1e-9)
        self.assertLess(neutral, home)                                                         # no home-field edge: the home side is less likely to win

    def test_the_cfb_anchor_is_the_engines_own_weight_not_a_fixed_half(self):
        c = self.args()["cfb"]
        if c is None:
            self.skipTest("no CFB game with a posted total and known clubs")
        self.assertAlmostEqual(c["wMkt"], 1 - c["keep"], delta=1e-9)
        self.assertAlmostEqual(c["overP"], c["direct"], delta=1e-9)
        # the simulation's centre is the card's anchored total: keep share of the model, the rest on the line
        self.assertAlmostEqual(c["center"], c["line"] + c["keep"] * (c["model"] - c["line"]), delta=0.25)


if __name__ == "__main__":
    unittest.main()
