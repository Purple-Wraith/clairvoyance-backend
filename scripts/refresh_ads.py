"""
refresh_ads.py -- one command to rebuild every social post / content file from the current published numbers, in ONE folder:
league scorecard + adjusted-line scorecard + Reddit ad + subscription card + pinned card (PNG, carbon background only), the league-scorecard and Reddit-ad
glitch-reveal MP4s, and Reddit_Marketing_Pack.md.
Run `git pull` first so docs/sport_performance.json, docs/engine_performance_subscriber.json and docs/picks_backup.json (adjusted-line card) are today's.

The folder is Proton Drive's "Tron Disk Transfer/Clairvoyance Ads" (owner 2026-12-05: Proton Drive is the base for everything now, the Tron Disc is gone).  An update rebuilds
the files there in place -- same file names, overwritten.  Everything is rendered in a temporary local folder first and copied across only when every script succeeded, so a
failed run never leaves half-written files in the synced folder.  The Proton folder is found by pattern (~/Library/CloudStorage/ProtonDrive-*/...), so no account name is in the repo;
if Proton Drive is not set up on this Mac the old Desktop folder (~/Desktop/Clairvoyance Ads) is used instead.  Pass --out-dir to write somewhere else directly (no staging).
Side effect: gen_pinned_card.py also rewrites scripts/assets/covers_card.png (the daily "What We Cover" card) in the repo, as it always does.
Usage:  python3 scripts/refresh_ads.py
        python3 scripts/refresh_ads.py --out-dir <other folder>
"""
import argparse
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
DESKTOP_OUT = Path.home() / "Desktop" / "Clairvoyance Ads"


def proton_out():
    """Proton Drive's Clairvoyance Ads folder (found by pattern so no account name is committed), or None when Proton Drive is not set up here."""
    for base in sorted((Path.home() / "Library" / "CloudStorage").glob("ProtonDrive-*")):
        if (base / "Tron Disk Transfer").is_dir():
            return base / "Tron Disk Transfer" / "Clairvoyance Ads"
    return None


SCRIPTS = ("gen_league_scorecard.py", "gen_adjusted_scorecard.py", "gen_reddit_ad_v1.py", "gen_subscription_card.py", "gen_pinned_card.py",
           "gen_reddit_ad_videos.py", "gen_reel_videos.py", "gen_reddit_pack.py")

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--out-dir", help="write straight into this folder instead of the default (no staging)")
    given = ap.parse_args().out_dir
    sys.path.insert(0, str(HERE))
    import ad_perf

    def run(out):
        print(f"Month column on the cards: {ad_perf.load()['month_name']}", flush=True)
        for script in SCRIPTS:
            subprocess.run([sys.executable, str(HERE / script), "--out-dir", str(out)], check=True)

    if given:
        out = Path(given).expanduser()
        out.mkdir(parents=True, exist_ok=True)
        run(out)
    else:
        dest = proton_out()
        if dest is None:
            print(f"Proton Drive not found on this Mac -- using {DESKTOP_OUT}", flush=True)
            DESKTOP_OUT.mkdir(parents=True, exist_ok=True)
            run(DESKTOP_OUT)
        else:
            dest.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix="cv_ads_") as tmp:
                run(tmp)
                names = sorted(f for f in Path(tmp).iterdir() if f.is_file())
                for f in names:
                    shutil.copy2(f, dest / f.name)
            print(f"Copied {len(names)} files -> {dest}", flush=True)
