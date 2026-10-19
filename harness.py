#!/usr/bin/env python3
"""A/B harness: plays CANDIDATE vs BASELINE on many maps, on both sides, and reports.

Run from the project root (where bots/ and maps/ live):
  python harness.py --candidate bot_new --baseline bot_old --probe        # 1 match
  python harness.py --candidate bot_new --baseline bot_old --workers 4    # all maps, both sides --workers -> parallel matches

Both sides are played because Team B wins full ties and the starting team
alternates. Matches are deterministic (randomness.py is seeded from the spawn),
so re-running a map/side gives the same result: more MAPS is what narrows the
confidence interval, not repeats.

Data sources per match (no changes to the bots needed):
  * stats.json (cambc --statistics --json): outcome, tributed gems, kills,
    deaths, gold, damage, camp clears, gem losses, fuel exhaustion, timelines.
  * team-a.stdout / team-b.stdout inside the .repl26a zip: your log() lines
    (counts of re-plans, retreats, LOOT DROPPED, ...).
--log-limit is raised so the logs are not truncated.
"""
import argparse
import csv
import glob
import json
import math
#import re
import statistics
import subprocess
import sys
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

# metric name -> substring in the bots' own log lines
LOG_EVENTS = {
    "log_cleared": " cleared ",
    "log_captured": " captured ",
    "log_loot_dropped": "LOOT DROPPED",
    "log_tribute_started": "tribute started",
    "log_tribute_cancelled": "tribute cancelled",
    "log_retreats": "retreating at health",
    "log_recall_cancelled": "recall cancelled",
    "log_replans": "RE-PLAN",
    "log_kite": "KITE towards",
    "log_decide_fight": "DECIDE fight",
    "log_decide_retreat": "DECIDE retreat",
    "log_hunt_join": "JOIN hunt",
    "log_capture_timeouts": "timed out",
    "log_bot_errors": "bot error",
}
GEM_MILESTONES = (250, 500, 1000)


# ----------------------------------------------------------------- running

def run_match(cfg, map_name, cand_dir, base_dir, cand_is_a, out_root):
    name = "%s_%s" % (map_name, "candA" if cand_is_a else "candB")
    out = (Path(out_root) / name).resolve()
    out.mkdir(parents=True, exist_ok=True)
    team_a, team_b = (cand_dir, base_dir) if cand_is_a else (base_dir, cand_dir)
    argv = ["cambc", "run", team_a, team_b, "--map", map_name, "-o", str(out),
            "--log-limit", str(cfg["log_limit"]),
            "--statistics", str(out / "stats.json"), "--json"]
    if cfg["release"]:
        argv.append("--release")
    if cfg["rounds"]:
        argv += ["--rounds", str(cfg["rounds"])]
    argv += cfg["extra"]
    t0 = time.time()
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, cwd=cfg["project"],
                              timeout=cfg["timeout"], errors="replace")
        code, stdout, stderr = proc.returncode, proc.stdout, proc.stderr
    except subprocess.TimeoutExpired as exc:
        code, stdout, stderr = -1, exc.stdout or "", "TIMEOUT"
    except FileNotFoundError:
        sys.exit("`cambc` not found on PATH (use a shell where `cambc run --help` works)")
    (out / "runner.stdout").write_text(stdout or "")
    (out / "runner.stderr").write_text(stderr or "")
    return {"name": name, "map": map_name, "cand_is_a": cand_is_a, "out": out,
            "code": code, "seconds": round(time.time() - t0, 1)}


# ----------------------------------------------------------------- parsing

def expand_runs(runs):
    """Run-length encoded timeline -> (time-weighted mean, final value, [(start, value)])."""
    total = weighted = 0.0
    start = 0
    points = []
    for run in runs:
        value = float(run["value"])
        points.append((start, value))
        start += run["duration"]
        weighted += value * run["duration"]
        total += run["duration"]
    return (weighted / total if total else 0.0), (points[-1][1] if points else 0.0), points


def first_round_at(points, target):
    for start, value in points:
        if value >= target:
            return start
    return None


def parse_stats(path):
    """{"teamA": {...}, "teamB": {...}, "_match": {...}} from stats.json."""
    d = json.loads(Path(path).read_text())
    teams = {t: {} for t in ("teamA", "teamB")}
    series = {}
    for t in d["teams"]:
        teams[t["team"]]["tributed"] = int(t["submittedGems"])
    for tl in d["teamTimelines"]:
        if tl["metric"] == "submittedGems":
            _, _, points = expand_runs(tl["runs"])
            series[tl["owner"]] = points
            for m in GEM_MILESTONES:
                teams[tl["owner"]]["round_to_%d" % m] = first_round_at(points, m)
    sums = {}
    for tl in d["championTimelines"]:
        team = tl["owner"]["team"]
        mean, final, _ = expand_runs(tl["runs"])
        key = (team, tl["metric"])
        sums.setdefault(key, [0.0, 0.0])
        sums[key][0] += final
        sums[key][1] += mean
    names = {"kills": "kills", "deaths": "deaths", "assists": "assists",
             "earnedGold": "gold_earned", "spentGold": "gold_spent",
             "collectedGems": "gems_collected", "championDamageDone": "dmg_champions",
             "monsterDamageDone": "dmg_monsters", "monsterDamageTaken": "dmg_from_monsters",
             "championDamageTaken": "dmg_from_champions"}
    for (team, metric), (final, mean) in sums.items():
        if metric in names:
            teams[team][names[metric]] = final
        if metric == "gold":                      # unspent gold, time-weighted team total
            teams[team]["gold_unspent_avg"] = mean
        if metric == "gems":                      # gems carried at the end (never tributed)
            teams[team]["gems_carried_end"] = final
    for kind, key in (("campClear", "camp_clears"), ("gemLoss", "gem_loss_events"),
                      ("fuelExhausted", "fuel_exhausted"), ("botFault", "bot_faults"),
                      ("wardPlacement", "ward_placements")):
        for team in teams:
            teams[team][key] = 0
        for e in d["events"]:
            if e["kind"] == kind:
                teams[e["owner"]["team"]][key] += len(e["entries"])
    teams["_match"] = {"outcome": d["match"]["outcome"],
                       "rounds": d["match"]["roundsCompleted"],
                       "series": series}
    return teams


def read_logs(out_dir):
    """{"teamA": text, "teamB": text} from the team-*.stdout files in the replay zip."""
    logs = {}
    for bundle in Path(out_dir).glob("*.repl26a"):
        try:
            with zipfile.ZipFile(bundle) as z:
                for member, team in (("team-a.stdout", "teamA"), ("team-b.stdout", "teamB")):
                    if member in z.namelist():
                        logs[team] = z.read(member).decode(errors="replace").replace("\x00", "")
        except zipfile.BadZipFile:
            pass
    return logs


def analyse(result):
    out = result["out"]
    cand = "teamA" if result["cand_is_a"] else "teamB"
    base = "teamB" if result["cand_is_a"] else "teamA"
    row = {"name": result["name"], "map": result["map"], "side": cand[-1],
           "code": result["code"], "seconds": result["seconds"], "win": None}
    stats_path = out / "stats.json"
    if not stats_path.exists():
        row["error"] = "no stats.json (see runner.stderr)"
        return row, []
    try:
        stats = parse_stats(stats_path)
    except Exception as exc:
        row["error"] = "stats.json unreadable: %r" % exc
        return row, []
    match = stats["_match"]
    row["rounds"] = match["rounds"]
    row["outcome"] = match["outcome"]
    if match["outcome"] in ("teamA", "teamB"):
        row["win"] = int(match["outcome"] == cand)
    logs = read_logs(out)
    for label, team in (("cand", cand), ("base", base)):
        values = dict(stats[team])
        text = logs.get(team, "")
        for key, needle in LOG_EVENTS.items():
            values[key] = text.count(needle)
        for key, value in values.items():
            row["%s_%s" % (label, key)] = value
    c, b = row.get("cand_tributed"), row.get("base_tributed")
    row["gem_diff"] = None if c is None or b is None else c - b
    return row, stats["_match"]["series"].get(cand, [])


# --------------------------------------------------------------- reporting

def wilson(wins, n, z=1.96):
    if n == 0:
        return 0.0, 1.0
    p = wins / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return max(0.0, centre - half), min(1.0, centre + half)


def mean_of(rows, key):
    xs = [r[key] for r in rows if r.get(key) is not None]
    return statistics.mean(xs) if xs else float("nan")


REPORT_KEYS = [
    ("tributed", "gems tributed"), ("round_to_250", "round: 250 gems"),
    ("round_to_500", "round: 500 gems"), ("gems_collected", "gems collected"),
    ("gems_carried_end", "gems carried at end"), ("gem_loss_events", "gem-loss events"),
    ("camp_clears", "camp clears"), ("kills", "kills"), ("deaths", "deaths"),
    ("gold_earned", "gold earned"), ("gold_unspent_avg", "avg unspent gold"),
    ("fuel_exhausted", "fuel exhausted"), ("bot_faults", "bot faults"),
    ("log_loot_dropped", "LOOT DROPPED"), ("log_replans", "re-plans"),
    ("log_retreats", "camp retreats"), ("log_tribute_cancelled", "tributes cancelled"),
    ("log_bot_errors", "bot error lines"),
]


def report(rows):
    ok = [r for r in rows if r.get("win") is not None]
    wins = sum(r["win"] for r in ok)
    lo, hi = wilson(wins, len(ok))
    print("\n=== Candidate vs baseline ===")
    print("matches %d (decided %d, failed %d)" % (len(rows), len(ok), len(rows) - len(ok)))
    for r in rows:
        if r.get("error"):
            print("  FAILED %s: %s" % (r["name"], r["error"]))
    if ok:
        print("candidate wins %d/%d = %.0f%%   95%% CI [%.0f%%, %.0f%%]" %
              (wins, len(ok), 100 * wins / len(ok), 100 * lo, 100 * hi))
        print("(if the interval contains 50%, the change is NOT proven better)")
        for side in ("A", "B"):
            s = [r for r in ok if r["side"] == side]
            if s:
                print("  candidate as team %s: %d/%d" % (side, sum(r["win"] for r in s), len(s)))
    print("\nPer map (candidate as A / as B; W/L and gem difference):")
    for m in sorted({r["map"] for r in rows}):
        cells = []
        for side in ("A", "B"):
            r = next((x for x in rows if x["map"] == m and x["side"] == side), None)
            if r is None or r.get("win") is None:
                cells.append("   ?    ")
            else:
                cells.append("%s %+5d " % ("W" if r["win"] else "L", r.get("gem_diff") or 0))
        print("  %-24s %s %s" % (m, cells[0], cells[1]))
    print("\nMeans (candidate vs baseline):")
    for key, label in REPORT_KEYS:
        print("  %-22s %9.1f  vs %9.1f" %
              (label, mean_of(rows, "cand_" + key), mean_of(rows, "base_" + key)))
    for r in rows:
        if r.get("cand_fuel_exhausted") or r.get("cand_bot_faults") or r.get("cand_log_bot_errors"):
            print("!! %s: candidate fuel_exhausted=%s faults=%s error lines=%s" %
                  (r["name"], r.get("cand_fuel_exhausted"), r.get("cand_bot_faults"),
                   r.get("cand_log_bot_errors")))


def write_outputs(run_dir, rows, series):
    (run_dir / "summary.json").write_text(json.dumps(rows, indent=2))
    if rows:
        keys = sorted({k for r in rows for k in r})
        with open(run_dir / "summary.csv", "w", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=keys)
            w.writeheader()
            w.writerows(rows)
    with open(run_dir / "gems_over_time.csv", "w") as fh:
        fh.write("match,round,candidate_tributed\n")
        for name, points in series.items():
            for start, value in points:
                fh.write("%s,%d,%d\n" % (name, start, value))


# -------------------------------------------------------------------- main

def resolve_maps(project, specs):
    maps_dir = Path(project) / "maps"
    names = []
    for spec in specs:
        if spec == "all":
            names += [p.stem for p in maps_dir.glob("*.map26a")]
        else:
            hits = glob.glob(str(maps_dir / spec)) + glob.glob(str(maps_dir / (spec + ".map26a")))
            names += [Path(h).stem for h in hits] or [Path(spec).stem]
    return sorted(set(names))


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--candidate", required=True, help="bot dir name")
    ap.add_argument("--baseline", required=True, help="bot dir name")
    ap.add_argument("--maps", nargs="+", default=["all"],
                    help='bare names, globs under maps/, or "all"')
    ap.add_argument("--project", default=".", help="project root (cwd for cambc)")
    ap.add_argument("--out", default="results")
    ap.add_argument("--workers", type=int, default=2)
    ap.add_argument("--timeout", type=int, default=3600, help="seconds per match")
    ap.add_argument("--rounds", type=int, default=0, help="limit rounds (0 = to the end)")
    ap.add_argument("--log-limit", type=int, default=64 * 1024 * 1024)
    ap.add_argument("--debug", action="store_true", help="debug build instead of --release")
    ap.add_argument("--probe", action="store_true", help="run ONE match and print its analysis")
    ap.add_argument("--extra", nargs=argparse.REMAINDER, default=[],
                    help="extra args passed to cambc run (put last)")
    args = ap.parse_args()

    cfg = {"project": args.project, "log_limit": args.log_limit, "release": not args.debug,
           "rounds": args.rounds, "extra": args.extra, "timeout": args.timeout}
    maps = resolve_maps(args.project, args.maps)
    if not maps:
        sys.exit("no maps found under %s/maps" % args.project)
    run_dir = Path(args.out) / time.strftime("%Y%m%d-%H%M%S")
    run_dir.mkdir(parents=True, exist_ok=True)

    if args.probe:
        res = run_match(cfg, maps[0], args.candidate, args.baseline, True, run_dir)
        row, _ = analyse(res)
        print(json.dumps(row, indent=2))
        return

    jobs = [(m, side) for m in maps for side in (True, False)]
    print("%d maps x 2 sides = %d matches -> %s" % (len(maps), len(jobs), run_dir))
    rows, series = [], {}
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = [pool.submit(run_match, cfg, m, args.candidate, args.baseline, side, run_dir)
                   for m, side in jobs]
        for fut in as_completed(futures):
            row, ser = analyse(fut.result())
            rows.append(row)
            series[row["name"]] = ser
            print("  done %-28s win=%s gem_diff=%s rounds=%s %.0fs" %
                  (row["name"], row.get("win"), row.get("gem_diff"), row.get("rounds"),
                   row["seconds"]))
    rows.sort(key=lambda r: r["name"])
    write_outputs(run_dir, rows, series)
    report(rows)
    print("\nFiles in %s: summary.json, summary.csv, gems_over_time.csv, one folder per match" % run_dir)


if __name__ == "__main__":
    main()