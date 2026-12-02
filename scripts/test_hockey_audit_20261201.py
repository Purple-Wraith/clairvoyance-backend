#!/usr/bin/env python3
"""2026-12-01 hockey-engine audit fixes (docs/app.html), one browser test per fix.

    python3 scripts/test_hockey_audit_20261201.py

  A2  nhlMC expected goals no longer stack correlated multipliers: `fin`, skating speed and the frozen 4-team MP_DATA xG% table do not move lambda; team rates are shrunk toward the league mean.
  A4  the four European log5 terms count regulation + overtime/shootout wins (w + wo).
  A5  xG share: the NHL `bay` slot is the live MoneyPuck 5v5 xG share (it was a constant .5: xgf5 exists for no team).
  A6  European ensemble weights: one accessor feeds the engines and both tabs, a saved choice reloads at boot (the old untouched 50/20/30 is ignored), model panels describe what the code does.
  B4  euro totals under-bias: SHL / Extraliga keep their shift, NLA and Liiga are 0.
  B8  euro form factor k = 0.
"""
import functools, http.server, re, socketserver, threading, unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


class Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *a, **k):
        pass


def boot(extra_init=None):
    """Fresh page; `extra_init` (JS) runs BEFORE the app script so localStorage can be seeded."""
    from playwright.sync_api import sync_playwright
    socketserver.TCPServer.allow_reuse_address = True
    srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), functools.partial(Quiet, directory=str(ROOT / "docs")))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    pw = sync_playwright().start()
    b = pw.chromium.launch()
    pg = b.new_page(viewport={"width": 1300, "height": 900})
    pg.route(re.compile(r"https://fonts\.(googleapis|gstatic)\.com/.*"), lambda r: r.abort())
    for pat in ("**/*espn*/**", "**/*workers.dev*"):
        pg.route(pat, lambda r: r.abort())
    if extra_init:
        pg.add_init_script(extra_init)
    pg.goto(f"http://127.0.0.1:{srv.server_address[1]}/app.html?nosb=1&nosw=1", timeout=90000)
    pg.wait_for_function("typeof nhlMC==='function'&&typeof liigaEns==='function'&&typeof _hkEnsW==='function'&&Object.keys(NHL).length>20&&MONEYPUCK&&MONEYPUCK.teams&&MONEYPUCK.teams.CAR", timeout=90000)
    pg.wait_for_timeout(2500)
    return srv, pw, b, pg


class Audit(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv, cls.pw, cls.b, cls.pg = boot()

    @classmethod
    def tearDownClass(cls):
        cls.b.close(); cls.pw.stop(); cls.srv.shutdown()

    # ---- A2 / A5 -------------------------------------------------------------------------------------------------
    def test_nhl_lambda_ignores_fin_speed_and_the_frozen_mp_table(self):
        r = self.pg.evaluate("""()=>{
          const f=()=>{const m=nhlMC('BOS','TOR',1,6.5);return [m.avgH,m.avgA];};
          const T=NHL.BOS,base=f();
          const hv=T.hv.fin;T.hv.fin=2.5;const a=f();T.hv.fin=hv;
          T.edge={...(T.edge||{}),avg_spd:30};const b=f();
          T.mp={xgf_pct:70};const c=f();delete T.mp;
          return {base,a,b,c};}""")
        for k in ("a", "b", "c"):
            self.assertEqual(r[k], r["base"], k)

    def test_team_rates_are_shrunk_toward_the_league_mean(self):
        r = self.pg.evaluate("""()=>{
          const T=NHL.BOS,O=NHL.TOR;const sv=[T.gf60,O.ga60];
          T.gf60=3.0;O.ga60=3.0;const mid=nhlMC('BOS','TOR',1,6.5).avgH;
          T.gf60=4.0;const hi=nhlMC('BOS','TOR',1,6.5).avgH;
          T.gf60=3.0;O.ga60=4.0;const hiGa=nhlMC('BOS','TOR',1,6.5).avgH;
          [T.gf60,O.ga60]=sv;
          return {mid,hi,hiGa,gfExp:NHL_GF_EXP,gaExp:NHL_GA_EXP};}""")
        # a +33% scoring rate moves lambda by (4/3)^.4 = +12%, not +33%; a +33% goals-against rate by sqrt(4/3)^.6 = +19% of the capped +-10% ratio (<= +10%)
        self.assertAlmostEqual(r["hi"] / r["mid"], (4 / 3) ** r["gfExp"], places=2)
        self.assertLess(r["hi"] / r["mid"], 1.15)
        self.assertLess(r["hiGa"] / r["mid"], 1.10)
        self.assertGreater(r["hiGa"] / r["mid"], 1.0)

    def test_book_basis_total_of_a_league_average_game_sits_near_the_real_total(self):
        t = self.pg.evaluate("""()=>{const A=Object.keys(NHL).slice(0,16);let s=0,c=0;for(const a of A)for(const b of A){if(a===b)continue;s+=nhlMC(a,b,1,6.5).avgT;c++;}return s/c;}""")
        self.assertGreater(t, 5.7); self.assertLess(t, 6.6)

    def test_nhl_bay_slot_is_the_live_xg_share(self):
        r = self.pg.evaluate("""()=>{
          const sh=t=>{const m=MONEYPUCK.teams[t]['5on5'];return m.xgf60/(m.xgf60+m.xga60);};
          const ts=Object.keys(NHL).filter(t=>MONEYPUCK.teams[t]&&MONEYPUCK.teams[t]['5on5']).sort((x,y)=>sh(y)-sh(x));
          const top=ts[0],bot=ts[ts.length-1];
          const a=nhlEns(top,bot,undefined,null),b=nhlEns(bot,top,undefined,null);
          return {top,bot,a:a.bay,b:b.bay,ax:a.xgf,want:.5+(sh(top)-sh(bot))/2};}""")
        self.assertGreater(r["a"], .5)               # the best xG team at home against the worst
        self.assertLess(r["b"], .5)
        self.assertAlmostEqual(r["a"] + r["b"], 1.0, places=6)
        self.assertAlmostEqual(r["a"], r["want"], places=9)
        self.assertEqual(r["ax"], r["a"])

    def test_nhl_ens_fin_and_dead_inputs_do_not_move_the_blend(self):
        r = self.pg.evaluate("""()=>{
          const f=()=>nhlEns('BOS','TOR',undefined,null).p;
          const base=f();const T=NHL.BOS;
          const fin=T.hv.fin;T.hv.fin=2.5;const a=f();T.hv.fin=fin;
          const sw=T.sw;T.sw=4;const b=f();T.sw=sw;
          const xg=T.xgf5;T.xgf5=.7;const c=f();T.xgf5=xg;
          return {base,a,b,c};}""")
        for k in ("a", "b", "c"):
            self.assertEqual(r[k], r["base"], k)

    # ---- A4 ------------------------------------------------------------------------------------------------------
    def test_log5_counts_overtime_and_shootout_wins(self):
        r = self.pg.evaluate("""()=>{
          const mk=(w,wo)=>({gp:20,w,wo,lo:2,l:20-w-wo-2,gf:60,ga:60,gm:6});
          const run=(a,b)=>{_LIIGA_DATA={teams:{a,b},games:[]};return liigaEns('a','b',6.5,{state:'pre'}).pModel;};
          const sixPlusTen=run(mk(6,10),mk(6,0));       // a has 6 regulation + 10 overtime/shootout wins = 16 wins
          const sixOnly=run(mk(6,0),mk(6,0));            // equal teams (6 wins each)
          const sixteen=run(mk(16,0),mk(6,0));           // the same 16 wins, all in regulation
          return {sixPlusTen,sixOnly,sixteen,aw:_hkAllWins(mk(6,10))};}""")
        self.assertEqual(r["aw"], 16)
        self.assertAlmostEqual(r["sixPlusTen"], r["sixteen"], places=9)     # an OT/SO win counts exactly like a regulation win
        self.assertGreater(r["sixPlusTen"], r["sixOnly"] + .02)             # (it used to read as the 6-win team)

    # ---- B4 / B8 -------------------------------------------------------------------------------------------------
    def test_under_bias_constants(self):
        s = self.pg.evaluate("HOCKEY_OU_UNDER_SHIFT")
        self.assertEqual(s, {"SHL": .5, "EXTRALIGA": .4, "NLA": 0, "LIIGA": 0})
        self.assertEqual(self.pg.evaluate("[_hkUnderBias(5.5,'NLA'),_hkUnderBias(5.5,'LIIGA'),_hkUnderBias(5.5,'SHL'),_hkUnderBias(6.5,'EXTRALIGA')]"), [0, 0, .5, .4])

    def test_euro_form_factor_is_a_no_op(self):
        self.assertEqual(self.pg.evaluate("HOCKEY_FORM_K"), 0)
        games = "[...Array(8)].map((_,i)=>({state:'post',home:'a',away:'z'+i,homeScore:9,awayScore:0,date:'2026-11-0'+(i+1)+'T12:00Z'}))"
        v = self.pg.evaluate("()=>_hkFormFactor('a',%s,{gf:3,ga:3})" % games)
        self.assertEqual(v, 1)

    # ---- A6 ------------------------------------------------------------------------------------------------------
    def test_default_weights_are_what_the_engine_runs_and_the_tabs_show(self):
        r = self.pg.evaluate("""()=>{
          const out={};for(const lg of ['shl','liiga','nla','extraliga']){renderHockeyLeagueConfig(lg);
            out[lg]={w:_hkEnsW(lg),cw:document.getElementById(lg+'-cw-mc').value,mw:document.getElementById(lg+'-w-mc').value,rec:document.getElementById(lg+'-cw-rec-v').textContent};}
          return out;}""")
        for lg, o in r.items():
            self.assertEqual(o["w"], {"mc": .7, "bay": .3}, lg)
            self.assertEqual((o["cw"], o["mw"], o["rec"]), ("70", "70", "30%"), lg)

    def test_applying_a_weight_changes_the_engine_and_syncs_both_sliders(self):
        r = self.pg.evaluate("""()=>{
          const team={gp:20,w:12,wo:2,lo:1,l:5,gf:70,ga:50,gm:6},t2={gp:20,w:5,wo:1,lo:2,l:12,gf:45,ga:75,gm:6};
          _LIIGA_DATA={teams:{a:team,b:t2},games:[]};
          const before=liigaEns('a','b',6.5,{state:'pre'}).pModel;
          document.getElementById('liiga-cw-mc').value=40;applyHockeyWeights('liiga','cw');
          const after=liigaEns('a','b',6.5,{state:'pre'}).pModel;
          const saved=JSON.parse(localStorage.getItem('hk_ens_liiga'));
          const sync=document.getElementById('liiga-w-mc').value;
          document.getElementById('liiga-w-mc').value=55;applyHockeyWeights('liiga','w');
          const cwNow=document.getElementById('liiga-cw-mc').value;
          delete HOCKEY_ENS.liiga;localStorage.removeItem('hk_ens_liiga');
          return {before,after,saved,sync,cwNow};}""")
        self.assertNotAlmostEqual(r["before"], r["after"], places=3)
        self.assertEqual(r["saved"]["mc"], .4)
        self.assertEqual(r["sync"], "40")
        self.assertEqual(r["cwNow"], "55")

    def test_panels_describe_what_the_code_does(self):
        txt = self.pg.evaluate("""()=>['shl','liiga','nla','extraliga'].map(l=>document.getElementById(l+'-tab-model').textContent+' '+document.getElementById(l+'-tab-config').textContent).join(' ')+' '+document.getElementById('nhl-tab-model').textContent""")
        for bad in ("Markov", "HMM", "Random Forest", "RF ENSEMBLE", "Beta-binomial", "K=20", "HockeyViz", "Series history", "PDO"):
            self.assertNotIn(bad, txt, bad)
        self.assertIn("TEAM RECORD", txt)
        self.assertIn("log5", txt.lower())


class SavedWeights(unittest.TestCase):
    """A choice saved in an earlier session is read back at boot; the old untouched 50/20/30 is not a choice."""

    def run_boot(self, saved_json):
        seed = "try{localStorage.setItem('hk_ens_shl',%r);localStorage.setItem('hk_ens_nla',%r);}catch(e){}" % (saved_json[0], saved_json[1])
        srv, pw, b, pg = boot(seed)
        try:
            return pg.evaluate("()=>({shl:_hkEnsW('shl'),nla:_hkEnsW('nla'),liiga:_hkEnsW('liiga')})")
        finally:
            b.close(); pw.stop(); srv.shutdown()

    def test_saved_choice_reloads_and_legacy_default_is_ignored(self):
        r = self.run_boot(['{"mc":0.4,"bay":0.6,"elo":0}', '{"mc":0.5,"bay":0.2,"elo":0.3}'])
        self.assertAlmostEqual(r["shl"]["mc"], .4)
        self.assertAlmostEqual(r["shl"]["bay"], .6)
        self.assertEqual(r["nla"], {"mc": .7, "bay": .3})      # the legacy 50/20/30 SAVE is ignored
        self.assertEqual(r["liiga"], {"mc": .7, "bay": .3})


if __name__ == "__main__":
    unittest.main(verbosity=2)
