#!/usr/bin/env python3
"""Runs the repo's test suite the way CI does: validate.py, then every scripts/test_*.py in its own process (so one file's
monkeypatching can't leak into another), each with a timeout. Prints a one-line result per file and exits non-zero if any failed.

    python3 scripts/run_tests.py            # everything
    python3 scripts/run_tests.py alt email  # only files whose name contains one of these words
    python3 scripts/run_tests.py --shard 2/4          # CI: this machine's quarter of the suite (balanced by scripts/test_weights.json); shard 1 also runs validate.py + the node tests
    python3 scripts/run_tests.py --changed origin/main # PRs: only the tests that can see the changed scripts; ANY other kind of change (app.html, data, workflows...) runs everything
    python3 scripts/run_tests.py --list [...]          # print what would run, run nothing

SKIP lists tests that cannot be reproduced in a clean checkout (they depend on the live ledger's current contents)."""
from __future__ import annotations
import glob, json, os, re, subprocess, sys, time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SKIP = {"test_settle_pass_sim.py": "fixture is the live ledger's 10-02 pending picks (settled since)"}
TIMEOUT_S = 240


def run(cmd: list[str], label: str) -> bool:
    t = time.time()
    try:
        r = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, timeout=TIMEOUT_S)
        ok, tail = r.returncode == 0, (r.stderr or r.stdout).strip().split("\n")[-1][:90]
        out = r.stdout + r.stderr
    except subprocess.TimeoutExpired:
        ok, tail, out = False, f"TIMEOUT after {TIMEOUT_S}s", ""
    print(f"{'PASS' if ok else 'FAIL'}  {label:<38}{time.time() - t:5.0f}s  {tail}", flush=True)
    if not ok and out:
        print("\n".join("      " + l for l in out.strip().split("\n")[-25:]), flush=True)
    return ok


def all_tests() -> list[str]:
    return [os.path.basename(f) for f in sorted(glob.glob(os.path.join(ROOT, "scripts", "test_*.py")))]


def weights() -> dict:
    try:
        with open(os.path.join(ROOT, "scripts", "test_weights.json")) as fh:
            return json.load(fh)
    except Exception:
        return {}


def shard(tests: list[str], i: int, n: int) -> list[str]:
    """Greedy longest-first balancing on the last measured run times (unknown files weigh the median).  Shard 1 starts pre-loaded with validate.py and the node tests it also runs."""
    w = weights()
    med = sorted(w.values())[len(w) // 2] if w else 10
    load = [0.0] * n
    load[0] = sum(w.get(k, med) for k in ("validate.py", "relay/test_parse.mjs", "scheduler/test_scheduler.mjs"))
    mine: list[list[str]] = [[] for _ in range(n)]
    for t in sorted(tests, key=lambda t: (-w.get(t, med), t)):
        k = min(range(n), key=lambda j: (load[j], j))
        load[k] += w.get(t, med)
        mine[k].append(t)
    return sorted(mine[i - 1])


def _modules() -> dict:
    """script module name -> source text, for every scripts/*.py."""
    out = {}
    for f in glob.glob(os.path.join(ROOT, "scripts", "*.py")):
        try:
            with open(f, encoding="utf-8", errors="replace") as fh:
                out[os.path.basename(f)[:-3]] = fh.read()
        except OSError:
            pass
    return out


def select_changed(tests: list[str], changed: list[str]) -> tuple[list[str], str]:
    """The tests that can notice a change to scripts/*.py, or (everything, why) when that can't be judged.  Only plain script edits are narrowed; app.html, data, workflows, relay/scheduler,
    validate.py, this runner or anything unrecognised runs the full suite (a green selective run must never be mistaken for a green full one)."""
    if not changed:
        return tests, "no changed files found: full suite"
    mods = _modules()
    names = set(mods)
    touched = set()
    for f in changed:
        m = re.fullmatch(r"scripts/([A-Za-z0-9_]+)\.py", f)
        if not m or m.group(1) in ("validate", "run_tests"):
            return tests, f"{f} is not a plain script edit: full suite"
        touched.add(m.group(1))
    uses: dict[str, set[str]] = {}
    for name, src in mods.items():
        found = set(re.findall(r"^\s*(?:from|import)\s+([A-Za-z0-9_]+)", src, re.M))
        found |= {x for x in re.findall(r"([A-Za-z0-9_]+)\.py\b", src)}
        found |= {x for x in re.findall(r"""import_module\(\s*["']([A-Za-z0-9_]+)["']""", src)}
        uses[name] = (found & names) - {name}
    closure = set(touched)
    grew = True
    while grew:
        grew = False
        for name, u in uses.items():
            if name not in closure and u & closure:
                closure.add(name); grew = True
    picked = [t for t in tests if t[:-3] in closure]
    if not picked:
        return tests, "no test reaches " + ", ".join(sorted(touched)) + ": full suite"
    return picked, f"{len(picked)} of {len(tests)} tests reach {', '.join(sorted(touched))}"


def changed_files(base: str) -> list[str]:
    for rng in (f"{base}...HEAD", f"{base}..HEAD"):
        r = subprocess.run(["git", "diff", "--name-only", rng], cwd=ROOT, capture_output=True, text=True)
        if r.returncode == 0:
            return [l.strip() for l in r.stdout.splitlines() if l.strip()]
    return []


def main() -> int:
    args = sys.argv[1:]
    opts = {"--shard": None, "--changed": None}
    listing = "--list" in args
    args = [a for a in args if a != "--list"]
    for key in opts:
        if key in args:
            k = args.index(key)
            if k + 1 >= len(args):
                print(f"{key} needs a value"); return 2
            opts[key] = args[k + 1]
            del args[k:k + 2]
    words = [w.lower() for w in args]
    tests = [t for t in all_tests() if not words or any(w in t for w in words)]
    for t in tests:
        if t in SKIP:
            print(f"SKIP  {t:<38}       {SKIP[t]}")
    tests = [t for t in tests if t not in SKIP]
    full = not words
    if opts["--changed"]:
        tests, why = select_changed(tests, changed_files(opts["--changed"]))
        full = len(tests) == len([t for t in all_tests() if t not in SKIP])
        print(f"MODE  {'full suite' if full else 'selective'}: {why}", flush=True)
    first = True
    if opts["--shard"]:
        i, n = (int(x) for x in opts["--shard"].split("/"))
        tests = shard(tests, i, n)
        first = i == 1
        print(f"SHARD {i}/{n}: {len(tests)} test files", flush=True)
    if listing:
        print("\n".join(tests)); return 0
    results = []
    if full and first:
        results.append(run([sys.executable, "scripts/validate.py"], "validate.py"))
    elif opts["--changed"] and first:
        results.append(run([sys.executable, "scripts/validate.py"], "validate.py"))
    for name in tests:
        results.append(run([sys.executable, f"scripts/{name}"], name))
    if full and first:
        import shutil
        if shutil.which("node"):
            for mjs in ("relay/test_parse.mjs", "scheduler/test_scheduler.mjs"):
                results.append(run(["node", mjs], mjs))
        else:
            print("SKIP  node tests (node not installed)")
    failed = results.count(False)
    print(f"\n{len(results) - failed}/{len(results)} passed" + (f", {failed} FAILED" if failed else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
