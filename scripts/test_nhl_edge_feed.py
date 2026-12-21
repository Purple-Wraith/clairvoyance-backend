#!/usr/bin/env python3
"""NHL edge data after the NHL stats REST API went away (HTTP 400 from ~2026-12-16): goalies + team goals from MoneyPuck, power play / penalty kill and
offensive-zone time from api-web.nhle.com, the skater points table from MoneyPuck, and the health check that says so when any of it is empty.

Everything runs on small fixtures shaped like the real responses (api-web schedule / right-rail / Edge zone time; MoneyPuck teams / goalies / skaters CSV rows).

    python3 scripts/test_nhl_edge_feed.py     (needs bs4 + requests, like clairvoyance_update itself)
"""
import json
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _nhl_webfeed as W  # noqa: E402
import clairvoyance_update as C  # noqa: E402
import daily_health_check as H  # noqa: E402


def rr(away, home):
    """A right-rail response: powerPlay "goals/opportunities" per side, plus the rows around it that must be ignored."""
    return {"teamGameStats": [{"category": "sog", "awayValue": 21, "homeValue": 30},
                              {"category": "powerPlay", "awayValue": away, "homeValue": home},
                              {"category": "powerPlayPctg", "awayValue": 0.0, "homeValue": 0.5}]}


def game(gid, date_state, away, home, a=0, h=0, gtype=2):
    return {"id": gid, "gameType": gtype, "gameState": date_state, "awayTeam": {"abbrev": away, "score": a}, "homeTeam": {"abbrev": home, "score": h}}


class FakeWeb:
    """fetch_json stand-in: schedule pages by start date, right-rails by game id, zone pages by team id; counts calls."""
    def __init__(self, pages, rails, zone=None):
        self.pages, self.rails, self.zone, self.calls = pages, rails, zone or {}, []

    def __call__(self, url, **kw):
        self.calls.append(url)
        if "/schedule/" in url:
            return self.pages.get(url.rsplit("/", 1)[1])
        if "/right-rail" in url:
            return self.rails.get(int(url.split("/gamecenter/")[1].split("/")[0]))
        if "/edge/team-zone-time-details/" in url:
            return self.zone.get(int(url.split("/team-zone-time-details/")[1].split("/")[0]))
        return None


def week(date, games_by_day, nxt):
    return {"nextStartDate": nxt, "gameWeek": [{"date": d, "games": g} for d, g in games_by_day]}


class WebFeed(unittest.TestCase):
    def test_powerplay_line_is_read_from_the_right_category(self):
        self.assertEqual(W._powerplay(rr("1/4", "0/2")), ((1, 4), (0, 2)))
        self.assertEqual(W._powerplay({"teamGameStats": [{"category": "sog", "awayValue": 1, "homeValue": 2}]}), (None, None))
        self.assertEqual(W._powerplay({}), (None, None))
        self.assertIsNone(W._parse_pp("n/a"))

    def schedule(self):
        page = week("", [("2026-12-14", [game(2026020001, "OFF", "TOR", "MTL", 3, 2),
                                         game(2026020002, "LIVE", "BOS", "NYR"),          # not final: skipped
                                         game(2026010009, "OFF", "AAA", "BBB", gtype=1),  # preseason: skipped
                                         game(2025020999, "OFF", "AAA", "BBB")]),         # another season's id: skipped
                         ("2026-12-15", [game(2026020003, "FINAL", "EDM", "CGY", 1, 4)])], "2026-12-21")
        # the real endpoint answers with the week that starts at the requested date; the same fixture serves the first run (15 Sep) and the watermark restarts
        return {"2026-09-15": page, "2026-12-11": page, "2026-12-13": page, "2026-12-16": page, "2026-12-21": week("", [], None)}

    def test_pages_are_walked_week_by_week_until_today(self):
        pages = {"2026-09-15": week("", [("2026-09-15", [game(2026020010, "OFF", "AAA", "BBB", 1, 0)])], "2026-10-08"),
                 "2026-10-08": week("", [("2026-10-08", [game(2026020011, "OFF", "CCC", "DDD", 2, 1)])], "2026-10-15"),
                 "2026-10-15": week("", [("2026-10-15", [game(2026020012, "OFF", "EEE", "FFF", 0, 1)])], "2026-12-21")}
        web = FakeWeb(pages, {})
        got = W.finished_games("20262027", W.empty_cache(), web, today="2026-12-18")
        self.assertEqual([g["id"] for g in got], [2026020010, 2026020011, 2026020012])
        self.assertEqual(sum("/schedule/" in c for c in web.calls), 3)
        self.assertEqual(W.finished_games("20262027", W.empty_cache(), FakeWeb({}, {}), today="2026-12-18"), [])      # the endpoint fails: nothing, no crash

    def test_only_final_regular_season_games_of_the_season_are_taken_and_paging_stops_at_today(self):
        web = FakeWeb(self.schedule(), {})
        got = W.finished_games("20262027", W.empty_cache(), web, today="2026-12-18")
        self.assertEqual([g["id"] for g in got], [2026020001, 2026020003])
        self.assertEqual(sum("/schedule/" in c for c in web.calls), 1)          # nextStartDate (12-21) is after today: no second page
        self.assertEqual(web.calls[0].rsplit("/", 1)[1], "2026-09-15")          # an empty cache starts in mid-September (the season opened on 29 September)

    def test_a_second_run_asks_only_for_what_is_new(self):
        cache = W.empty_cache()
        web = FakeWeb(self.schedule(), {2026020001: rr("1/4", "0/2"), 2026020003: rr("0/1", "2/3")})
        self.assertEqual(W.update_games("20262027", cache, web, "2026-12-18", pause=0), 2)
        self.assertEqual(cache["games"]["2026020001"], ["2026-12-14", "TOR", "MTL", 3, 2, 1, 4, 0, 2])
        again = FakeWeb(self.schedule(), {})
        self.assertEqual(W.update_games("20262027", cache, again, "2026-12-18", pause=0), 0)
        self.assertFalse([c for c in again.calls if "/right-rail" in c])              # nothing new: no box score is fetched again
        self.assertEqual(cache["through"], "2026-12-18")
        self.assertEqual(again.calls[0].rsplit("/", 1)[1], "2026-12-16")             # restarts two days before the watermark

    def test_a_failed_box_score_is_retried_not_stored_and_a_missing_line_is_stored_once(self):
        cache = W.empty_cache()
        web = FakeWeb(self.schedule(), {2026020003: {"teamGameStats": []}})          # game 1 fails (None), game 3 has no powerPlay row
        W.update_games("20262027", cache, web, "2026-12-18", pause=0)
        self.assertNotIn("2026020001", cache["games"])
        self.assertEqual(cache["games"]["2026020003"][5:], [None, None, None, None])
        web2 = FakeWeb(self.schedule(), {2026020001: rr("2/2", "0/0")})
        self.assertEqual(W.update_games("20262027", cache, web2, "2026-12-18", pause=0), 1)
        self.assertEqual([c for c in web2.calls if "/right-rail" in c], [f"{W.WEB}/gamecenter/2026020001/right-rail"])

    def test_a_game_that_failed_is_found_again_even_after_later_games_were_stored(self):
        pages = {"2026-09-15": week("", [("2026-12-10", [game(2026020001, "OFF", "AAA", "BBB", 1, 0)]), ("2026-12-14", [game(2026020002, "OFF", "CCC", "DDD", 2, 1)])], None),
                 "2026-12-07": week("", [("2026-12-10", [game(2026020001, "OFF", "AAA", "BBB", 1, 0)]), ("2026-12-14", [game(2026020002, "OFF", "CCC", "DDD", 2, 1)])], None)}
        cache = W.empty_cache()
        web = FakeWeb(pages, {2026020002: rr("1/3", "0/0")})                            # the 12-10 game fails (rate limit), the 12-14 game succeeds
        self.assertEqual(W.update_games("20262027", cache, web, "2026-12-18", pause=0), 1)
        self.assertEqual(cache["through"], "2026-12-09")                                # complete only up to the day before the missing game
        later = FakeWeb(pages, {2026020001: rr("0/1", "2/2")})
        self.assertEqual(W.update_games("20262027", cache, later, "2026-12-18", pause=0), 1)
        self.assertIn("2026020001", cache["games"]); self.assertEqual(cache["through"], "2026-12-18")
        self.assertEqual(later.calls[0].rsplit("/", 1)[1], "2026-12-07")                # it looked back from the watermark, not from the newest game

    def test_three_failures_in_a_row_stop_the_batch(self):
        pages = {"2026-09-15": week("", [("2026-09-15", [game(2026020000 + i, "OFF", f"A{i}", f"B{i}", 1, 0) for i in range(1, 8)])], None)}
        web = FakeWeb(pages, {2026020001: rr("1/2", "0/1")})                           # game 1 answers, the next ones fail (rate limit)
        cache = W.empty_cache()
        self.assertEqual(W.update_games("20262027", cache, web, "2026-12-18", pause=0), 1)
        self.assertEqual(sum("/right-rail" in c for c in web.calls), 1 + 3)            # one good call, then three failures, then it stops

    def test_max_new_bounds_a_run_and_old_seasons_are_dropped(self):
        cache = W.empty_cache(); cache["games"]["2024020001"] = ["2025-01-01", "A", "B", 1, 0, 0, 1, 0, 1]; cache["games"]["2025020001"] = ["2025-12-01", "A", "B", 1, 0, 0, 1, 0, 1]
        web = FakeWeb(self.schedule(), {2026020001: rr("1/4", "0/2"), 2026020003: rr("0/1", "2/3")})
        self.assertEqual(W.update_games("20262027", cache, web, "2026-12-18", max_new=1, pause=0), 1)
        self.assertNotIn("2024020001", cache["games"]); self.assertIn("2025020001", cache["games"])       # current + prior kept

    def test_power_play_and_penalty_kill_are_computed_from_both_sides_of_every_game(self):
        cache = W.empty_cache()
        cache["games"] = {"2026020001": ["2026-12-14", "TOR", "MTL", 3, 2, 1, 4, 0, 2],      # TOR 1/4 on the PP, MTL 0/2
                          "2026020002": ["2026-12-15", "MTL", "TOR", 1, 2, 1, 3, 2, 5],      # MTL 1/3, TOR 2/5
                          "2025020001": ["2025-12-01", "TOR", "MTL", 0, 0, 9, 9, 9, 9]}      # last season: ignored
        st = W.special_teams("20262027", cache)
        self.assertAlmostEqual(st["TOR"]["pp"], 3 / 9, places=4)                        # (1+2) goals / (4+5) chances
        self.assertAlmostEqual(st["TOR"]["pk"], 1 - 1 / 5, places=4)                    # MTL scored 0+1 on 2+3 chances: kill 4 of 5
        self.assertAlmostEqual(st["MTL"]["pp"], 1 / 5, places=4)
        self.assertAlmostEqual(st["MTL"]["pk"], 1 - 3 / 9, places=4)
        self.assertEqual((st["TOR"]["gp"], st["MTL"]["gp"]), (2, 2))

    def test_no_chances_means_none_not_zero_and_missing_lines_are_skipped(self):
        cache = W.empty_cache()
        cache["games"] = {"2026020001": ["2026-12-14", "AAA", "BBB", 1, 0, 0, 0, 0, 0],            # nobody had a power play
                          "2026020002": ["2026-12-15", "AAA", "BBB", 1, 0, None, None, None, None]}  # no box-score line
        st = W.special_teams("20262027", cache)
        self.assertIsNone(st["AAA"]["pp"]); self.assertIsNone(st["AAA"]["pk"]); self.assertEqual(st["AAA"]["gp"], 2)

    def zone_pages(self, n=32, pct=0.41):
        return {i: {"zoneTimeDetails": [{"strengthCode": "es", "offensiveZonePctg": 0.9}, {"strengthCode": "all", "offensiveZonePctg": pct + i / 1000}]} for i in range(1, n + 1)}

    def test_zone_time_reads_the_all_strengths_row_once_a_day_and_keeps_the_last_good_read(self):
        ids = {i: f"T{i:02d}" for i in range(1, 33)}
        cache = W.empty_cache(); web = FakeWeb({}, {}, self.zone_pages())
        pct = W.zone_time("20262027", cache, web, ids, "2026-12-18")
        self.assertEqual(len(pct), 32); self.assertAlmostEqual(pct["T01"], 41.1, places=1)   # 'all', not 'es' (90%)
        n = len(web.calls)
        W.zone_time("20262027", cache, web, ids, "2026-12-18")
        self.assertEqual(len(web.calls), n)                                              # same day: no new requests
        broken = FakeWeb({}, {}, {})
        self.assertEqual(W.zone_time("20262027", cache, broken, ids, "2026-12-19"), pct)   # the Edge pages fail tomorrow: yesterday's read stays
        self.assertEqual(W.zone_time("20272028", W.empty_cache(), broken, ids, "2027-10-20"), {})


MP_TEAMS = [{"team": "COL", "situation": "all", "games_played": "40", "goalsFor": "140", "goalsAgainst": "100", "iceTime": "144000"},
            {"team": "COL", "situation": "5on5", "games_played": "40", "goalsFor": "90", "goalsAgainst": "70", "iceTime": "100000"},
            {"team": "TOR", "situation": "all", "games_played": "", "goalsFor": "120", "goalsAgainst": "130", "iceTime": "108000"},   # no games_played: ice time says 30
            {"team": "ZZZ", "situation": "all", "games_played": "0", "goalsFor": "0", "goalsAgainst": "0", "iceTime": "0"}]
MP_GOALIES = [{"name": "Starter One", "team": "COL", "situation": "all", "games_played": "30", "icetime": "108000", "ongoal": "800", "goals": "72", "xGoals": "80"},
              {"name": "Backup Two", "team": "COL", "situation": "all", "games_played": "10", "icetime": "30000", "ongoal": "250", "goals": "30", "xGoals": "25"},
              {"name": "Starter One", "team": "COL", "situation": "5on5", "games_played": "30", "icetime": "90000", "ongoal": "600", "goals": "40", "xGoals": "50"},
              {"name": "No Ice", "team": "TOR", "situation": "all", "games_played": "20", "icetime": "", "ongoal": "500", "goals": "50", "xGoals": "48"},
              {"name": "Never Played", "team": "VAN", "situation": "all", "games_played": "0", "icetime": "0", "ongoal": "0", "goals": "0", "xGoals": "0"}]


def csv_for(teams=MP_TEAMS, goalies=MP_GOALIES, skaters=()):
    def f(url, timeout=20):
        return list({"teams.csv": teams, "goalies.csv": goalies, "skaters.csv": skaters}[url.rsplit("/", 1)[1]])
    return f


class MoneyPuckParts(unittest.TestCase):
    def setUp(self):
        C._MP_MEMO["on"] = False; C._MP_MEMO["data"].clear()

    tearDown = setUp

    def test_goalies_come_from_the_all_rows_with_save_pct_and_goals_against_per_60(self):
        with mock.patch.object(C, "fetch_csv_rows", side_effect=csv_for()):
            best, by_name = C._nhl_fetch_goalie_season("20262027")
        s = best["COL"]
        self.assertEqual(s["name"], "Starter One")                                   # most games on the team
        self.assertAlmostEqual(s["sv"], (800 - 72) / 800, places=4)
        self.assertAlmostEqual(s["gaa"], 72 * 3600 / 108000, places=3)               # 2.4 goals per 60
        self.assertEqual(s["gp"], 30)
        self.assertAlmostEqual(by_name["Backup Two"]["sv"], 0.88, places=3)
        self.assertAlmostEqual(best["TOR"]["gaa"], 50 / 20, places=3)                # no ice time in the file: per game
        self.assertNotIn("VAN", best)                                                # zero games: not a starter
        self.assertEqual(by_name["Starter One"]["gp"], 30)                           # the 5on5 row did not replace the all-situations row

    def test_team_rates_are_goals_per_game_and_special_teams_come_from_the_cache(self):
        cache = W.empty_cache(); cache["games"] = {"2026020001": ["2026-12-14", "COL", "TOR", 3, 2, 1, 4, 0, 2]}
        with mock.patch.object(C, "fetch_csv_rows", side_effect=csv_for()), \
             mock.patch.object(C, "_nhl_web_cache", return_value=cache), \
             mock.patch.object(C, "_nhl_current_season_id", return_value="20262027"):
            out = C._nhl_fetch_team_summary("20262027")
        self.assertEqual(out["COL"], {"gf60": 3.5, "ga60": 2.5, "pp": 0.25, "pk": 1.0, "gp": 40})
        self.assertEqual(out["TOR"]["gp"], 30); self.assertAlmostEqual(out["TOR"]["gf60"], 4.0, places=3)   # games from ice time
        self.assertEqual((out["TOR"]["pp"], out["TOR"]["pk"]), (0.0, 0.75))        # TOR 0/2 on the PP; COL scored 1 of 4 against them
        self.assertNotIn("ZZZ", out)                                                # a team with no games has no rate

    def test_the_cache_file_is_written_only_when_something_changed_and_never_on_a_dry_run(self):
        with tempfile.TemporaryDirectory() as td, mock.patch.object(C, "ROOT", Path(td)):
            (Path(td) / "docs").mkdir(); path = Path(td) / "docs" / "nhl_team_games.json"
            cache = W.empty_cache()
            state = {"cache": cache, "season": None, "write": True, "saved": json.dumps(cache, separators=(",", ":"), sort_keys=True)}
            with mock.patch.dict(C._NHL_WEB_STATE, state, clear=True):
                C._nhl_web_save(cache); self.assertFalse(path.exists())                 # nothing changed: no file written
                cache["through"] = "2026-12-18"; C._nhl_web_save(cache); self.assertTrue(path.exists())      # the watermark alone is a change worth saving
                first = path.stat().st_mtime_ns; C._nhl_web_save(cache); self.assertEqual(path.stat().st_mtime_ns, first)
            path.unlink()
            with mock.patch.dict(C._NHL_WEB_STATE, {"cache": cache, "season": None, "write": False, "saved": None}, clear=True):
                C._nhl_web_save(cache); self.assertFalse(path.exists())                 # a dry run never writes

    def test_a_dead_web_feed_leaves_goals_rates_and_no_special_teams(self):
        with mock.patch.object(C, "fetch_csv_rows", side_effect=csv_for()), \
             mock.patch.object(C, "_nhl_web_cache", side_effect=RuntimeError("down")), \
             mock.patch.object(C, "_nhl_current_season_id", return_value="20262027"):
            out = C._nhl_fetch_team_summary("20262027")
        self.assertEqual(out["COL"]["gf60"], 3.5); self.assertIsNone(out["COL"]["pp"]); self.assertIsNone(out["COL"]["pk"])

    def test_the_prior_season_reads_the_cache_and_never_the_network(self):
        cache = W.empty_cache(); cache["games"] = {"2025020001": ["2025-12-14", "COL", "TOR", 3, 2, 1, 4, 0, 2]}
        with mock.patch.object(C, "fetch_csv_rows", side_effect=csv_for()), \
             mock.patch.object(C, "_nhl_web_cache", side_effect=AssertionError("must not update the prior season")), \
             mock.patch.object(C, "_nhl_current_season_id", return_value="20262027"), \
             mock.patch.dict(C._NHL_WEB_STATE, {"cache": cache}):
            out = C._nhl_fetch_team_summary("20252026")
        self.assertEqual(out["COL"]["pp"], 0.25)

    def test_both_seasons_blend_and_an_empty_feed_leaves_the_edge_empty(self):
        cache = W.empty_cache()
        with mock.patch.object(C, "fetch_csv_rows", side_effect=csv_for()), \
             mock.patch.object(C, "_nhl_web_cache", return_value=cache), \
             mock.patch.object(C, "_nhl_fetch_team_zone_time", return_value={"COL": 41.2}), \
             mock.patch.object(C, "_nhl_current_season_id", return_value="20262027"):
            out = C.fetch_nhl_edge()
        self.assertEqual(out["zoneTime"], {"COL": 41.2}); self.assertNotIn("zoneStart", out)
        self.assertIn("COL", out["goalies"]); self.assertEqual(out["goalies"]["COL"]["name"], "Starter One")
        self.assertAlmostEqual(out["teamRates"]["COL"]["gf60"], 3.5, places=3)          # same file both seasons here, so the blend equals itself
        with mock.patch.object(C, "fetch_csv_rows", side_effect=csv_for([], [])), \
             mock.patch.object(C, "_nhl_web_cache", return_value=cache), \
             mock.patch.object(C, "_nhl_fetch_team_zone_time", return_value={}), \
             mock.patch.object(C, "_nhl_current_season_id", return_value="20262027"):
            empty = C.fetch_nhl_edge()
        self.assertEqual((empty["goalies"], empty["teamRates"]), ({}, {}))                 # the merge keeps yesterday's data for this case (test_lock_prep_data)

    def test_one_refresh_reads_each_file_once_and_a_failed_read_is_not_remembered(self):
        calls = []
        def rows(url, timeout=20):
            calls.append(url); return list(MP_TEAMS) if "teams" in url else []
        C._MP_MEMO["on"] = True
        with mock.patch.object(C, "fetch_csv_rows", side_effect=rows):
            C._mp_load_teams(2026); C._mp_load_teams(2026); C._mp_load_goalies(2026); C._mp_load_goalies(2026)
        self.assertEqual(sum("teams.csv" in c for c in calls), 1)
        self.assertEqual(sum("goalies.csv" in c for c in calls), 2)                     # the empty goalie read was retried
        C._MP_MEMO["on"] = False; calls.clear()
        with mock.patch.object(C, "fetch_csv_rows", side_effect=rows):
            C._mp_load_teams(2026); C._mp_load_teams(2026)
        self.assertEqual(len(calls), 2)                                                 # memo off (the default): every call reads fresh

    def test_skater_table_rows_and_reuse_within_the_day(self):
        sk = [{"name": "Star Forward", "position": "C", "situation": "all", "games_played": "30", "I_F_points": "36"},
              {"name": "Star Forward", "position": "C", "situation": "5on5", "games_played": "30", "I_F_points": "20"},
              {"name": "No Points Col", "position": "D", "situation": "all", "games_played": "30", "I_F_goals": "4", "I_F_primaryAssists": "6", "I_F_secondaryAssists": "5"}]
        with mock.patch.object(C, "fetch_csv_rows", side_effect=csv_for(skaters=sk)):
            rows = C._mp_load_skaters(2026)
        self.assertEqual(rows[0], {"positionCode": "C", "skaterFullName": "Star Forward", "gamesPlayed": 30, "points": 36})
        self.assertEqual(rows[1]["points"], 15)                                         # goals + both assists when I_F_points is absent
        self.assertEqual(len(rows), 2)                                                  # only the all-situations rows
        with tempfile.TemporaryDirectory() as td, mock.patch.object(C, "ROOT", Path(td)), \
             mock.patch.object(C, "fetch_csv_rows", side_effect=csv_for(skaters=sk)), \
             mock.patch.object(C, "_nhl_current_season_id", return_value="20262027"):
            (Path(td) / "docs").mkdir()
            out = C.fetch_nhl_skater_value()
            self.assertTrue(out["players"]); self.assertEqual(out["asOf"], C.TODAY_ISO)
            (Path(td) / "docs" / "data.json").write_text(json.dumps({"nhl": {"skaterValue": out}}))
            with mock.patch.object(C, "fetch_csv_rows", side_effect=AssertionError("built today: must not download again")):
                self.assertEqual(C.fetch_nhl_skater_value(), out)

    def test_skater_read_reports_what_the_file_contains(self):
        # 2026-12-19: the table came back empty in Actions with no warning; the read now says rows, situations and any missing column.
        sk = [{"name": "A", "position": "C", "situation": "all", "games_played": "30", "I_F_goals": "4"}]
        with mock.patch.object(C, "fetch_csv_rows", side_effect=csv_for(skaters=sk)), mock.patch.object(C, "log") as lg:
            C._mp_load_skaters(2025)
        msg = " ".join(str(c.args[0]) for c in lg.call_args_list)
        self.assertIn("skaters.csv 2025: 1 rows", msg)
        self.assertIn("missing needed columns ['I_F_points']", msg)
        with mock.patch.object(C, "fetch_csv_rows", return_value=[]), mock.patch.object(C, "log") as lg, mock.patch.object(C.time, "sleep"):
            C._mp_load_skaters(2025)                                                    # an empty download must not raise
        self.assertIn("0 rows", str(lg.call_args_list[-1].args[0]))

    def test_skater_file_that_is_a_web_page_is_retried_and_the_table_falls_back_to_the_current_season(self):
        # 2026-12-21: MoneyPuck answered the 2025 skaters.csv with a 6-line web page; the 2026 file was fine.
        cur = [{"name": "Star %d" % i, "position": "C", "situation": "all", "games_played": "30", "I_F_points": "36"} for i in range(320)]
        page = [{"<html>": "<head>"}, {"<html>": "<title>blocked</title>"}]
        calls = []
        def rows(url, timeout=20):
            calls.append(url)
            return list(cur if "/2026/" in url else page)
        with tempfile.TemporaryDirectory() as td, mock.patch.object(C, "ROOT", Path(td)), mock.patch.object(C, "fetch_csv_rows", side_effect=rows), \
             mock.patch.object(C, "_nhl_current_season_id", return_value="20262027"), mock.patch.object(C.time, "sleep") as sl, mock.patch.object(C, "log") as lg:
            (Path(td) / "docs").mkdir()
            out = C.fetch_nhl_skater_value()
        self.assertEqual(sum("/2025/" in c for c in calls), 3)                          # tried three times, spaced out, then gave up
        self.assertEqual([c.args[0] for c in sl.call_args_list if c.args[0] > 1], [5, 20])
        self.assertTrue(out["players"]); self.assertTrue(out["priorMissing"]); self.assertNotIn("asOf", out)   # no asOf: the next refresh tries the prior season again
        self.assertIn("first line of the reply", " ".join(str(c.args[0]) for c in lg.call_args_list))
        self.assertAlmostEqual(out["players"]["star 1"][0][1], (36 + 20 * 0.30) / 50, places=3)   # shrunk toward the position default

    def test_skater_table_stays_empty_when_the_prior_season_is_missing(self):
        with tempfile.TemporaryDirectory() as td, mock.patch.object(C, "ROOT", Path(td)), \
             mock.patch.object(C, "fetch_csv_rows", return_value=[]), mock.patch.object(C, "_nhl_current_season_id", return_value="20262027"), \
             mock.patch.object(C.time, "sleep"):
            (Path(td) / "docs").mkdir()
            self.assertEqual(C.fetch_nhl_skater_value()["players"], {})


class Health(unittest.TestCase):
    def data(self, goalies, rates, pp, players, mp=32, played=40):
        teams = {f"T{i:02d}": {"w": played, "l": 0, "otl": 0} for i in range(32)}
        return {"nhl": {"standings": teams, "edge": {"goalies": {f"T{i:02d}": {} for i in range(goalies)},
                                                     "teamRates": {f"T{i:02d}": {"gf60": 3.0, "ga60": 3.0, "pp": 0.2 if i < pp else None, "pk": 0.8 if i < pp else None}
                                                                   for i in range(rates)}},
                        "skaterValue": {"players": {str(i): [] for i in range(players)}}},
                "mp": {"teams": {f"T{i:02d}": {} for i in range(mp)}}}

    def run_check(self, data, month=12):
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "data.json").write_text(json.dumps(data))
            return H.check_nhl_feed(Path(td), datetime(2026, month, 19, 8, 0, tzinfo=ZoneInfo("America/Denver")))

    def test_a_full_feed_is_quiet(self):
        self.assertEqual(self.run_check(self.data(32, 32, 32, 800)), [])

    def test_every_empty_part_is_named_in_one_alert(self):
        out = self.run_check(self.data(0, 0, 0, 0))
        self.assertEqual(len(out), 1); self.assertEqual(out[0][0], "alert")
        for part in ("goalies: 0", "team goals for/against: 0", "power play / penalty kill: 0", "skater points table: 0"):
            self.assertIn(part, out[0][1])
        only_pp = self.run_check(self.data(32, 32, 5, 800))
        self.assertIn("power play / penalty kill: 5", only_pp[0][1]); self.assertNotIn("goalies", only_pp[0][1])

    def test_quiet_out_of_season_before_the_season_has_games_and_on_unreadable_data(self):
        self.assertEqual(self.run_check(self.data(0, 0, 0, 0), month=7), [])
        self.assertEqual(self.run_check(self.data(0, 0, 0, 0, played=0)), [])                # October, no games yet
        with tempfile.TemporaryDirectory() as td:
            out = H.check_nhl_feed(Path(td), datetime(2026, 12, 19, tzinfo=ZoneInfo("America/Denver")))
        self.assertEqual(out[0][0], "note")                                                  # unreadable: a note, never a crash or an alert


if __name__ == "__main__":
    unittest.main()
