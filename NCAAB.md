# NCAAB (NCAA Division I men's basketball, 2026-27)

Sport key `CBB`, label "NCAAB". (`ncaab` elsewhere in this repo means college **baseball**.)

**Read first: there is no proven edge.** On this season's walk-forward the model is less accurate than the betting market on every
measure and loses money against the first listed price. The tab says so in a banner. NCAAB is on a trial run: it is not in any
product, email, exported card or landing page figure, and nothing locks automatically.

## Trial run (started by the owner, 2026-12-14)

Twenty-one calendar days (the owner first asked for ten; extended on 2026-12-18 because ten days overlapped the holiday break, when few games are played), counted from the first recorded entry after this is deployed (`trial.days` in `docs/cbb_config.json`). Each
refresh prices today's games with a fresh line and writes `docs/cbb_trial.json`, one entry per market at the first price seen:

- **picks**: what the card would have recommended (passes every rule);
- **leans**: the side the model likes in every market priced on both sides, with the reasons it was blocked.

Both are graded from the finals, with flat-stake return, Brier against the market and value against ESPN's recorded close. The
TRIAL tab shows them. Recommendations are rare (none of the 8 priced games on 2026-12-14 produced one), so judge the model on the
leans. Ten days is too short to tell skill from luck.

**Kept private until you say so.** `TRIAL_CODES` in `scripts/lock_timing.py` drops NCAAB picks, including hand-locked ones, from the
landing page files, exported cards and the results email; it is also in no subscriber product. To release it, remove `CBB` from that
set and add it to the sport lists on purpose. The tab itself is visible to anyone who can open the app.

## Run it

```bash
python3 scripts/fetch_cbb.py
```

```bash
python3 scripts/cbb_walkforward.py
```

```bash
python3 scripts/test_cbb_data.py
```

```bash
python3 scripts/test_cbb_quota.py
```

```bash
python3 scripts/test_cbb_engine.py
```

```bash
python3 scripts/test_cbb_ui.py
```

```bash
python3 scripts/test_cbb_trial.py
```

`fetch_cbb.py` needs `requests` and `pyarrow`; the walk-forward and the engine tests also need `node`; the tab test needs Playwright.
Options: `--no-download` (use cached files), `--no-scoreboard`, `--no-pbp`, `--no-shadow`, `--out-dir`, `--cache`, `--dry-run`, `--push`.

## Pieces

| File | Job |
|---|---|
| `docs/cbb_config.json` | Switch, season window, covered conferences, sample gates, recommendation limits, API budgets |
| `scripts/_cbb_sources.py` | hoopR season files (downloads a file only when it changed) and ESPN scoreboard lines |
| `scripts/_cbb_common.py` | Season guard, team identity, Division I filter |
| `scripts/_cbb_ratings.py`, `_cbb_pbp.py`, `_cbb_build.py` | Possessions, opponent-adjusted ratings, splits, play-by-play |
| `scripts/fetch_cbb.py` | Writes `docs/cbb_schedule.json`, `cbb_teams.json`, `cbb_analytics.json`, `cbb_shadow.json`, `cbb_trial.json` |
| `scripts/_cbb_trial.py` | The trial record: who is priced, first price kept, grading, closing-line value |
| `scripts/_api_quota.py`, `_cbb_keyed.py` | Account-wide budget guard and the two optional keyed providers |
| `scripts/cbb_walkforward.py` | Writes `docs/cbb_validation.json` (the evidence banner and RECORD view) |
| `docs/cbb_engine.js` | Possession simulator and the recommendation rules; the same file runs in a browser worker and in Node |
| `docs/cbb_ui.js` | The NCAAB page under Basketball (MATCHES, TRIAL, MODEL, LOCKED), built from the app's card parts |
| `.github/workflows/cbb-refresh.yml` | Scheduled refresh (morning, then every two hours through the slate in season) |

Reused from the app: pick locking (`lockPick`), ledger, Supabase sync, confidence tiers, probability ceiling, the game card and its
parts (logos, COMPARE radar/stats/form, market boxes, grade tags, reasoning, locked strip, sort/filter bar), publish step, health
check. Basketball-specific logic lives only in the `cbb_*` / `_cbb_*` files. A card carries `data-no-live` so another league's live
score (college abbreviations repeat: MIA, BOS) can never be painted on it; NCAAB cards therefore have no live score yet.

Adjusting a spread or total with - / + reprices from the same simulation; the price of a moved line is assumed to be -110 and
marked so on the card and on the pick.

## Scope and guards

- Markets: full-game moneyline, spread, total. Halves are shown as supporting analysis only.
- Covered: SEC, Big Ten, Big 12, ACC, Big East, Pac-12, A-10, Mountain West, American, West Coast, Missouri Valley, plus every NCAA
  tournament participant. One covered team is enough (the opponent is judged on its own season). Two uncovered teams are skipped;
  their results still feed the ratings graph.
- Season guard (`season_ok`): provider season 2027 **and** date inside 2026-11-01..2027-04-15 **and** regular or postseason **and**
  not an exhibition. Older seasons, preseason priors and player history are not used anywhere.
- Sample gates, on the smaller team's game count: 0-3 collect only; 4-6 projections only; 7-9 extra review (the model-market gap
  limit is halved); 10+ normal.
- No recommendation when: no price, one-sided price, price older than 12 h or carried over, game started or postponed, team not
  matched, model and no-vig market more than 12 points apart, or a reasonable input change reverses the side.
- A missing value is "unknown", never zero. A box score whose points disagree with the final score is dropped.

## Field dictionary

"Window" is season to date unless a split says otherwise. Rates are built from summed counts, never averaged per game.
"Model" says whether the field can change a projection; everything else is descriptive.

| Field | Definition | Unit | Source | Model |
|---|---|---|---|---|
| possessions | FGA - ORB + TOV + 0.475 x FTA, averaged over the two teams (`possGap` keeps the difference) | per game | hoopR box | yes |
| tempo | possessions x 40 / game minutes (OT adds 5 each) | per 40 min | hoopR box | yes |
| offEff / defEff / netEff | 100 x points scored (allowed) / possessions | per 100 | hoopR box | no (raw) |
| adjO / adjD / net | ridge fit on the season's Division I results graph with a home-court term (neutral = none) | per 100 | computed | yes |
| adjT | same fit for pace | per 40 min | computed | yes |
| hca | home-court effect, shrunk heavily toward 0 | per 100 | computed | yes |
| seO / seD | residual SD / sqrt(games + ridge) | per 100 | computed | yes (uncertainty) |
| sos | mean adjusted net of opponents played | per 100 | computed | no |
| connected | team is in the largest connected part of the results graph | bool | computed | flag |
| efg | (FGM + 0.5 x 3PM) / FGA | ratio | hoopR box | yes |
| tov | TOV / (FGA + 0.475 x FTA + TOV) | ratio | hoopR box | yes |
| orb / drb | ORB / (ORB + opp DRB); DRB / (DRB + opp ORB) | ratio | hoopR box | yes |
| ftr | FTA / FGA | ratio | hoopR box | yes |
| fg2, fg3, ft | makes / attempts | ratio | hoopR box | yes |
| fg3r | 3PA / FGA | ratio | hoopR box | yes |
| ppp | points / possessions | points | computed | no |

`def` blocks are the same rates for the team's opponents. A zero denominator gives "unknown".

**Splits** (each with its game count): season, last 3 / 5 / 10, home, away, neutral, conference, non-conference.

**Play-by-play definitions** (descriptive; league-level timing, foul and rebound constants also feed the simulator):

- halves and OT: by period. Opening five minutes: first half with more than 15:00 left. Closing five: second half, 5:00 or less.
- leading / tied / trailing: score at the **start** of the possession.
- garbage time (removed from the `clean` figure): second half or later and margin >= 25 with <= 10:00, >= 20 with <= 5:00, or >= 15
  with <= 2:00.
- run: 10 or more unanswered points. Drought: 4:00 or more of regulation without a point.
- comeback: won after trailing by 10+. Lead held: won after leading by 10+. Blowout: final margin 20+.
- late fouls: personal or intentional fouls by a team trailing by 1-10 in the last 2:00.
- zones (distance in feet): rim <= 4, short <= 14, mid beyond that; corner three when |x| >= 33, otherwise arc three.
- shot value: FG% x 2 or 3. `shotCoverage` is the share of field-goal attempts with a usable location.
- lineups: five-player stints only when all five are known; shown from 20 possessions. `lineupPossessions` is the coverage.
- rotation: bench share of points and minutes; continuity = share of the last five games' minutes played by the season's top eight.
  A missing appearance is never read as an injury.

## Simulator

Each trial draws team strength and pace from their uncertainty, then plays two 20-minute halves possession by possession: turnovers,
shot selection, makes, offensive rebounds, fouls, bonus (one-and-one at the 7th team foul, two shots at the 10th), late-game
fouling and 5-minute overtimes until decided. Trials: 10k default, up to 500k, in a background worker, cancellable. A fixed hash of
the inputs is the seed, so the same inputs give the same result, and the first 10k of a 50k run are the 10k run. Lines are repriced
from the stored score distribution without re-simulating.

Rules checked for 2026-27:
[men's rulebook](https://ncaaorg.s3.amazonaws.com/championships/sports/basketball/rules/men/PRMBB_RulesBook.pdf),
[points of emphasis](https://sports.yahoo.com/articles/analyzing-ncaam-rules-points-emphasis-180000729.html).

The displayed standard error is Monte Carlo noise only. It does not measure how wrong the model may be.

## Providers

| Source | Status | Key | Notes |
|---|---|---|---|
| hoopR (sportsdataverse releases) | **in use**, verified live | none | schedule, team box, player box, play-by-play |
| ESPN scoreboard / core odds | **in use**, verified live | none | DraftKings lines, mostly posted only on game day; unofficial endpoint, can change |
| CollegeBasketballData | built, **off, never run live** | `CBBD_API_KEY` ([free key](https://collegebasketballdata.com/key)) | fills missing box scores; response layout unverified |
| The Odds API | built, **off, never run live** | `ODDS_API_KEY` ([the-odds-api.com](https://the-odds-api.com/)) | one US region, h2h/spreads/totals, 3 credits per slate |
| Manual line | works | none | entered under FULL ANALYSIS with book and time, stored on that device |
| KenPom | manual entry only | none | comparison only, never used by the model |
| Barttorvik | **not fetched** | - | robots.txt disallows ClaudeBot and `/*.json` |
| cbbdata (R), R export bridge | **not built** | - | needs R |
| Haslametrics, Warren Nolan | not used | none | robots.txt does not restrict; no documented feed |
| Massey | not used | none | robots.txt disallows `/data/` and `/scores.php` |
| TeamRankings | not used | - | robots.txt allows with a 10 s delay; page scraping only |
| Sports Reference | not used | - | robots.txt blocks several college basketball paths |
| NCAA.com, conference availability reports | not used | - | no stable feed; injuries are **not** modelled |
| EvanMiya, D-Ratings | not used | - | no public feed found (D-Ratings did not respond) |

A robots.txt that does not forbid something is not permission under a site's terms; terms of the unused sites were not reviewed.

### Turning on a keyed provider (optional)

1. Get the free key and set it in your own shell (never commit it, never put it in the app).
2. Set `budgets.<provider>.cbbAllocation` in `docs/cbb_config.json` (The Odds API: 150 gives at most 45 slate pulls a month).
3. Run `python3 scripts/fetch_cbb.py`.

The guard keeps a shared account-wide ledger in `data/cbb_cache/quota.json`, holds back 10%, reserves credits before each request,
allows one request a day while the real balance is unknown, stops on 429 or an empty balance and never stores the key. The scheduled
workflow has no keys on purpose: a runner's ledger cannot see other sports' or your own manual usage.

## Switch off / roll back

- Off: set `"enabled": false` in `docs/cbb_config.json`. The tab, settlement and refresh stop; stored picks stay.
- Roll back: revert the merge commit. There is no database migration; NCAAB picks are ordinary ledger rows tagged `CBB`.
- Stop offering locks but keep projections: `"recommend": {"allowLock": false}`.

## Validation

Chronological walk-forward: each day is predicted only from games before that day; settings are fitted on 16-30 November and scored
from 1 December. Regenerate with `scripts/cbb_walkforward.py`; full figures are in `docs/cbb_validation.json`.

Run of 2026-12-14 (games through 13 December; 546 scored from 1 December, 297 of them with a recorded DraftKings line):

| On the 297 priced games | Brier | Log loss | Margin MAE | Total MAE |
|---|---|---|---|---|
| This model | 0.1643 | 0.4932 | 10.50 | 13.86 |
| Market, first listed line | 0.1514 | 0.452 | 9.47 | 13.32 |
| Market, closing line | 0.1531 | 0.4566 | 9.35 | 13.23 |

Lower is better on all four. Against a simple season-efficiency baseline on all 546 games the model is slightly better (Brier 0.1766
vs 0.1791, margin MAE 10.27 vs 10.69). Win probabilities are reasonably calibrated; 80 / 90 / 95% intervals covered about
78 / 90 / 96% of margins and 83 / 92 / 96% of totals.

| Bets at the first listed line, flat stake | Bets | W-L | ROI | Closing-line value |
|---|---|---|---|---|
| Under the app's sample and gap rules | 77 | 37-40 | -13.8% | -5.9% (n=33) |
| Every LEAN or better, no gate rules | 282 | 141-141 | -8.3% | -5.3% (105) |

The stricter rules did not help. These samples are small, but nothing here points to an edge.

## Known limits

- One season, a few weeks of it: every figure above has a wide error bar.
- The ratings ridge settings were chosen on the same season's window, so accuracy is slightly flattering.
- Back-tested betting figures do not apply the app's input-sensitivity check or probability ceiling.
- Closing-line value needs a verified close, so the app does not show it live; the back-test uses ESPN's recorded close.
- No injuries, availability, travel or coaching effects.
- Lines usually appear only on game day, so most upcoming games show projections without a price.
- NCAAB picks are graded by the app and by the unattended settle job, but never locked by either.
- Results are shown as record and ROI at a flat stake. Unit figures are deliberately not shown (site rule).
