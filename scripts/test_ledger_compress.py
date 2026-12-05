"""Compressed ledger (2026-12-04): the ledger outgrew an iPhone/iPad (~2.6M chars of localStorage even fully slimmed), so every save threw and those devices froze at 0-0.

  * a ledger that fits is still stored as plain JSON (desktop and CI are unchanged)
  * a ledger that does NOT fit in a 2.6M-char quota is stored compressed, every pick intact, and reads back through getP / S.g
  * the app's own Home cards show the numbers from a compressed ledger (the symptom was 0-0)
  * a reload reads it back; one new pick after that recompresses only the changed chunk, not the whole ledger
  * a plain-JSON ledger written by an older version is still read
  * the compressed form is far under the quota, so the phone has years of runway
"""
from __future__ import annotations

import functools
import http.server
import json
import re
import random
import socketserver
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
QUOTA = 2_600_000          # one iPhone's worth of characters, for the whole 'preds' value

QUOTA_JS = f"""(()=>{{const o=Storage.prototype.setItem;Storage.prototype.setItem=function(k,v){{if(String(v).length>{QUOTA})throw new DOMException('quota','QuotaExceededError');return o.call(this,k,v);}};}})()"""

# a synthetic ledger shaped like the real one: ~700 chars per pick of fields that no slimming level removes (ids, lines, prices, alt-line records)
MAKE = """(n)=>{let s=12345;const r=()=>{s=(s*1103515245+12345)&0x7fffffff;return s/0x7fffffff;};
  const out=[];const t=today();
  for(let i=0;i<n;i++){
    const old=i<n-30;                                   // the last 30 are today's picks (settled or pending)
    const date=old?nDaysAgoET(3+Math.floor(r()*120)):t;
    out.push({id:'p'+i+'_'+Math.floor(r()*1e9),date,sport:['NBA','NHL','NFL','CFB'][i%4],league:['NBA','NHL','NFL','CFB'][i%4],hA:'Home Team '+i,awA:'Away Team '+i,betOn:'Home Team '+i+' ML',betType:'ML',
      decOdds:1.5+r(),winProb:.55+r()/3,wager:100,lockedAt:Date.now()-(old?1e9:1e6)-Math.floor(r()*1e7),startMs:Date.now()+Math.floor(r()*1e8),settledAt:Date.now()-Math.floor(r()*1e7),
      outcome:(old||i%2)?(r()>.35?'win':'loss'):'pending',source:'engine',priceSource:r()>.8?'market':'estimated',
      altLine:{posted:Math.round(r()*2000)/10,postedLabel:'P'+Math.round(r()*1e6),postedProb:r(),lockedLine:Math.round(r()*2000)/10,shift:r(),note:'x'+Math.floor(r()*1e12).toString(36).repeat(8)},
      hist:Array.from({length:12},()=>Math.floor(r()*1e9).toString(36))});
  }
  return out;}"""


class Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *a, **k):
        pass


class LedgerCompress(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from playwright.sync_api import sync_playwright
        cls.web = socketserver.TCPServer(("127.0.0.1", 0), functools.partial(Quiet, directory=str(ROOT / "docs")))
        threading.Thread(target=cls.web.serve_forever, daemon=True).start()
        cls.pw = sync_playwright().start()
        cls.b = cls.pw.chromium.launch()

    @classmethod
    def tearDownClass(cls):
        cls.b.close(); cls.pw.stop(); cls.web.shutdown()

    def open(self, ctx=None, qs="nosb=1&nologo=1&nosw=1&slim=1", quota=True):
        ctx = ctx or self.b.new_context(viewport={"width": 390, "height": 800}, timezone_id="America/Denver")
        if quota:
            ctx.add_init_script(QUOTA_JS)
        pg = ctx.new_page()
        pg.route("**/*espn.com/**", lambda r: r.abort()); pg.route("**/*workers.dev/**", lambda r: r.abort())
        pg.goto(f"http://127.0.0.1:{self.web.server_address[1]}/app.html?{qs}", wait_until="load", timeout=60000)
        pg.wait_for_function("typeof saveP==='function'&&typeof getP==='function'&&typeof _storePreds==='function'&&typeof _LZ==='object'", timeout=20000)
        return ctx, pg

    def fill(self, pg, n):
        pg.evaluate(f"(()=>{{const mk={MAKE};saveP(mk({n}));}})()")

    def test_a_ledger_that_fits_stays_plain_json(self):
        ctx, pg = self.open()
        self.fill(pg, 200)
        raw = pg.evaluate("localStorage.getItem('preds')")
        self.assertTrue(raw.startswith("["), raw[:20])
        # the app seeds a few picks of its own on load, so count the synthetic ones
        self.assertEqual(sum(1 for p in json.loads(raw) if re.match(r"p\d+_", p["id"])), 200)
        ctx.close()

    def test_a_ledger_over_the_quota_is_stored_compressed_with_every_pick(self):
        ctx, pg = self.open()
        self.fill(pg, 4200)
        info = pg.evaluate("""(()=>{const raw=localStorage.getItem('preds');return {len:raw.length,z:_predsIsZ(raw),n:S.g('preds',[]).length,gp:getP().length,
          plain:JSON.stringify(getP()).length,ids:new Set(getP().map(p=>p.id)).size,mine:getP().filter(p=>/^p\\d+_/.test(p.id)).length,pend:getP().filter(p=>p.outcome==='pending').length};})()""")
        self.assertGreater(info["plain"], QUOTA, "the test ledger must not fit plain, or it proves nothing")
        self.assertTrue(info["z"])
        self.assertLess(info["len"], QUOTA // 4, "compressed form should be a small fraction of the quota")
        # the app seeds a few picks of its own on load (more on some days), so count ours, not the total
        self.assertEqual(info["mine"], 4200, "every synthetic pick must survive compression")
        self.assertGreaterEqual(info["n"], 4200)
        self.assertEqual(info["gp"], info["n"])
        self.assertEqual(info["ids"], info["n"], "no duplicate ids")
        self.assertGreater(info["pend"], 0)
        ctx.close()

    def test_without_compression_the_same_ledger_freezes_the_device(self):
        """The bug: with the old behaviour nothing is stored once the ledger no longer fits."""
        ctx, pg = self.open()
        self.fill(pg, 4200)
        frozen = pg.evaluate("""(()=>{const arr=getP();for(let l=0;l<=3;l++){const out=arr.map(p=>_slimPickForStore(p,l,nDaysAgoET(2)));
          if(JSON.stringify(out).length<=2600000)return false;}return true;})()""")
        self.assertTrue(frozen, "every old slimming level is over the quota for this ledger")
        ctx.close()

    def test_reload_reads_it_back_and_a_new_pick_recompresses_only_its_chunk(self):
        ctx, pg = self.open()
        self.fill(pg, 4200)
        before = pg.evaluate("getP().map(p=>p.id+'|'+p.outcome).join(',')")
        pg.close()
        pg2 = ctx.new_page()
        pg2.route("**/*espn.com/**", lambda r: r.abort()); pg2.route("**/*workers.dev/**", lambda r: r.abort())
        pg2.goto(f"http://127.0.0.1:{self.web.server_address[1]}/app.html?nosb=1&nologo=1&nosw=1&slim=1", wait_until="load", timeout=60000)
        pg2.wait_for_function("typeof getP==='function'&&typeof _LZ==='object'", timeout=20000)
        pg2.wait_for_timeout(1500)
        after = pg2.evaluate("getP().map(p=>p.id+'|'+p.outcome).join(',')")
        # the app itself may drop/seed picks on load (seed IIFEs); what must hold is that the synthetic ledger survived
        self.assertEqual(after.split(",")[:4170], before.split(",")[:4170])
        calls = pg2.evaluate("""(()=>{let n=0;const o=_LZ.compressToUTF16;_LZ.compressToUTF16=function(s){n++;return o.call(this,s);};
          const a=getP();a.push({id:'new_one',date:today(),sport:'NBA',league:'NBA',outcome:'pending',betOn:'A ML',betType:'ML',decOdds:1.9,winProb:.7,wager:100,lockedAt:Date.now()});
          saveP(a);_LZ.compressToUTF16=o;return n;})()""")
        self.assertLessEqual(calls, 3, f"a single new pick recompressed {calls} chunks (expected 1-2)")
        self.assertEqual(pg2.evaluate("getP().some(p=>p.id==='new_one')"), True)
        self.assertTrue(pg2.evaluate("_predsIsZ(localStorage.getItem('preds'))"))
        ctx.close()

    def test_an_older_plain_json_ledger_is_still_read(self):
        ctx, pg = self.open(quota=False)
        pg.evaluate("""(()=>{const t=today();localStorage.setItem('preds',JSON.stringify([{id:'legacy_a',date:t,sport:'NBA',league:'NBA',outcome:'win',betOn:'A ML',betType:'ML',decOdds:1.9,winProb:.7,wager:100,lockedAt:Date.now()-1e6,settledAt:Date.now()-5e5}]));})()""")
        ids = pg.evaluate("S.g('preds',[]).map(p=>p.id)")
        self.assertIn("legacy_a", ids)      # the app may seed a few picks of its own beside it
        ctx.close()

    def test_home_cards_show_numbers_from_a_compressed_ledger(self):
        ctx, pg = self.open()
        self.fill(pg, 4200)
        errs = []
        pg.on("pageerror", lambda e: errs.append(str(e)))
        pg.evaluate("renderHomePage()")
        txt = pg.evaluate("(document.getElementById('home-live-track-lbl')||{}).parentElement?document.getElementById('home-live-track-lbl').parentElement.innerText:''")
        self.assertIn("ALL TIME", txt)
        self.assertNotIn("0W-0L", txt.split("ALL TIME")[1][:40])
        self.assertEqual(errs, [])
        ctx.close()

    def test_automation_still_writes_plain_json(self):
        """CI never hits the quota, so it never compresses: scripts that read localStorage.preds directly keep working."""
        ctx, pg = self.open(qs="nosb=1&nologo=1&nosw=1", quota=False)
        self.fill(pg, 300)
        self.assertTrue(pg.evaluate("localStorage.getItem('preds')").startswith("["))
        ctx.close()


if __name__ == "__main__":
    unittest.main(verbosity=1)
