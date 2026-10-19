#!/usr/bin/env python3
"""Tune the numeric constants of a bot by playing it against a fixed opponent.

Works on top of harness.py (same folder). Run from the project root, where the
bot folders and maps/ live. The bot being tuned is never modified: every trial
is a temporary copy (<prefix><hash>) with constants patched, deleted afterwards.

WORKFLOW
  1. python tune.py discover --bot camalar_v0.7_wards --params params.json
       Lists every top-level numeric constant with a suggested range.
       EDIT params.json: set "enabled": false on what you do not want to tune,
       adjust min/max, add "constraints" (e.g. "WAIT_MIN_RATIO <= START_RATIO").
  2. python tune.py screen --bot camalar_v0.7_wards --opponent camalar_v0.7 --params params.json --workers 4
       One-at-a-time test (low and high of each range) + a noise probe.
       Tells you which constants matter at all. Most will not.
  3. python tune.py climb  ... same arguments ... --top 8
       Hill-climbs only the most sensitive constants, shrinking the step.
  4. python tune.py validate ...
       Plays the best values on HELD-OUT maps and compares with the defaults.
       Writes <bot>_tuned (the patched bot) if you want to keep it.

SCORE (higher is better), averaged over all matches (both sides):
  win (1/0)  +  0.25 * clip(gem_diff, -1000, 1000) / 1000  -  fuel_penalty * fuel_exhausted
Win rate alone saturates (you are already near 90%); the gem term keeps a signal.

Everything evaluated is cached in <state>/state.json, so you can stop and resume.
"""
import argparse
import ast
import hashlib
import json
import re
import shutil
import statistics
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import harness  # noqa: E402

GEM_WEIGHT = 0.25
SKIP_FILES = {"lookup_codec"}   # binary format constants: changing them corrupts the draft memory
SKIP_NAME = re.compile(r"(_BYTE|_BIT|_BYTES)$|^(NONE|MAX_BODIES|MAX_SIZE|VERSION|INF_BYTE|MAX_DIST|"
                       r"U16_MAX|FUEL_RESERVE|MAGIC|NIBBLE_INF|ENC_|FLAG_)")
COPY_IGNORE = shutil.ignore_patterns("__pycache__", "*.pyc", ".git", "target", "node_modules")


class BudgetExhausted(Exception):
    pass


# ------------------------------------------------------------ discovery / patching

def discover(bot_dir):
    specs = {}
    bot_dir = Path(bot_dir)
    if not bot_dir.is_dir():
        sys.exit("Bot folder not found: %s\n(run from the project root, or pass --project; "
                 "--bot is the folder name, e.g. camalar_v0.7_wards)" % bot_dir.resolve())
    files = [p for p in sorted(bot_dir.rglob("*.py")) if "__pycache__" not in p.parts]
    if not files:
        sys.exit("No .py files under %s" % bot_dir.resolve())
    for path in files:
        if path.stem in SKIP_FILES:
            print("  skipped  %s (binary-format constants)" % path.relative_to(bot_dir).as_posix())
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8-sig"))
        except (SyntaxError, UnicodeDecodeError) as exc:
            print("  WARNING  %s not scanned: %r" % (path.relative_to(bot_dir).as_posix(), exc))
            continue
        before = len(specs)
        for node in tree.body:
            if not (isinstance(node, ast.Assign) and len(node.targets) == 1
                    and isinstance(node.targets[0], ast.Name)):
                continue
            name = node.targets[0].id
            if name.startswith("_") or name.upper() != name:
                continue
            try:
                value = ast.literal_eval(node.value)
            except Exception:
                continue
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                continue
            kind = "int" if isinstance(value, int) else "float"
            lo, hi = sorted((value * 0.5, value * 1.5))
            if kind == "int":
                lo, hi = int(round(lo)), max(int(round(hi)), int(round(lo)) + 1)
            specs["%s.%s" % (path.stem, name)] = {
                "file": path.relative_to(bot_dir).as_posix(), "name": name, "default": value,
                "type": kind, "min": lo, "max": hi,
                "enabled": value != 0 and not SKIP_NAME.search(name)}
        print("  scanned  %-34s %3d constants" % (path.relative_to(bot_dir).as_posix(), len(specs) - before))
    names = {s["name"] for s in specs.values()}
    constraints = [c for c, need in (("WAIT_MIN_RATIO <= START_RATIO", ("WAIT_MIN_RATIO", "START_RATIO")),
                                     ("CONTINUE_RATIO <= BASE_RATIO", ("CONTINUE_RATIO", "BASE_RATIO")))
                   if all(n in names for n in need)]
    return {"constraints": constraints, "params": specs}


def fmt_value(v):
    return str(int(v)) if isinstance(v, int) else repr(round(float(v), 6))


def patch_text(text, name, value):
    pat = re.compile(r"^(%s[ \t]*=[ \t]*)([-+]?[0-9_.]+(?:[eE][-+]?\d+)?)(?=[ \t\r]*(?:#|$))"
                     % re.escape(name), re.M)
    new, n = pat.subn(lambda m: m.group(1) + fmt_value(value), text)
    if n != 1:
        raise ValueError("expected exactly one top-level '%s = <number>', found %d" % (name, n))
    return new


def build_variant(src, dst, overrides, specs):
    if dst.exists():
        shutil.rmtree(dst)
    shutil.copytree(src, dst, ignore=COPY_IGNORE)
    by_file = {}
    for key, value in overrides.items():
        by_file.setdefault(specs[key]["file"], []).append((specs[key]["name"], value))
    for rel, items in by_file.items():
        path = dst / rel
        with open(path, encoding="utf-8", newline="") as fh:   # newline="": keep CRLF/LF as is
            text = fh.read()
        for name, value in items:
            text = patch_text(text, name, value)
        with open(path, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)


# ---------------------------------------------------------------------- scoring

def score_rows(rows, fuel_penalty):
    if not rows:
        return {"score": -9.0, "win": 0.0, "gem_diff": 0.0, "fuel": 0.0, "n": 0, "failed": 0}
    parts, wins, diffs, fuel, failed = [], [], [], [], 0
    for r in rows:
        if r.get("win") is None:
            failed += 1
            win, diff = 0, -1000.0
        else:
            win, diff = r["win"], float(r.get("gem_diff") or 0)
        f = float(r.get("cand_fuel_exhausted") or 0)
        wins.append(win)
        diffs.append(diff)
        fuel.append(f)
        parts.append(win + GEM_WEIGHT * max(-1000.0, min(1000.0, diff)) / 1000.0 - fuel_penalty * f)
    return {"score": statistics.mean(parts), "win": statistics.mean(wins),
            "gem_diff": statistics.mean(diffs), "fuel": statistics.mean(fuel),
            "n": len(rows), "failed": failed}


def split_maps(names, val_fraction):
    val = [m for m in names if int(hashlib.md5(m.encode()).hexdigest(), 16) % 100 < val_fraction * 100]
    if not val and len(names) >= 3:
        val = [names[-1]]
    train = [m for m in names if m not in val]
    return train, val


# ------------------------------------------------------------------------ tuner

class Tuner:
    def __init__(self, args):
        self.args = args
        self.project = Path(args.project).resolve()
        self.state_dir = Path(args.state)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.state_path = self.state_dir / "state.json"
        self.state = (json.loads(self.state_path.read_text()) if self.state_path.exists()
                      else {"evals": {}, "best": {}, "sensitivity": {}})
        spec = json.loads(Path(args.params).read_text())
        self.specs = spec["params"]
        self.constraints = spec.get("constraints", [])
        self.enabled = [k for k, s in self.specs.items() if s.get("enabled", True)]
        if getattr(args, "only", None):
            wanted, chosen = list(args.only), []
            for w in wanted:
                hits = [k for k in self.specs if k == w or self.specs[k]["name"] == w]
                if not hits:
                    sys.exit("--only: '%s' is not in %s (run discover, check the spelling)" % (w, args.params))
                chosen += [k for k in hits if k not in chosen]
            self.enabled = chosen        # explicit choice wins over "enabled": false
        names = harness.resolve_maps(self.project, args.maps)
        self.train, self.val = split_maps(names, args.val_fraction)
        self.cfg = {"project": str(self.project), "log_limit": 0, "release": not args.debug,
                    "rounds": 0, "extra": [], "timeout": args.timeout}
        self.new_evals = 0
        self.t_start = time.time()

    # ---- values
    def value(self, key, overrides):
        return overrides.get(key, self.specs[key]["default"])

    def valid(self, overrides):
        ns = {s["name"]: self.value(k, overrides) for k, s in self.specs.items()}
        for expr in self.constraints:
            try:
                if not eval(expr, {}, ns):
                    return False
            except Exception:
                continue
        return True

    def clamp(self, key, v):
        s = self.specs[key]
        v = max(s["min"], min(s["max"], v))
        return int(round(v)) if s["type"] == "int" else round(float(v), 6)

    def save(self):
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, indent=1))
        tmp.replace(self.state_path)

    # ---- evaluation
    def evaluate(self, overrides, maps, label=""):
        overrides = {k: v for k, v in overrides.items() if v != self.specs[k]["default"]}
        tag = hashlib.md5(("|".join([self.args.bot, self.args.opponent] + maps)).encode()).hexdigest()[:8]
        key = json.dumps(sorted(overrides.items())) + "@" + tag
        cached = self.state["evals"].get(key)
        if cached:
            return cached
        if self.args.max_evals and self.new_evals >= self.args.max_evals:
            raise BudgetExhausted()
        name = "%s%s" % (self.args.prefix, hashlib.md5(key.encode()).hexdigest()[:8])
        variant = self.project / name
        out_root = self.state_dir / "matches" / name
        t0 = time.time()
        try:
            build_variant(self.project / self.args.bot, variant, overrides, self.specs)
            jobs = [(m, side) for m in maps for side in (True, False)]
            with ThreadPoolExecutor(max_workers=self.args.workers) as pool:
                futures = [pool.submit(harness.run_match, self.cfg, m, name, self.args.opponent, side, out_root)
                           for m, side in jobs]
                rows = [harness.analyse(f.result())[0] for f in futures]
        finally:
            shutil.rmtree(variant, ignore_errors=True)
            if not self.args.keep_matches:
                shutil.rmtree(out_root, ignore_errors=True)
        result = score_rows(rows, self.args.fuel_penalty)
        result.update({"overrides": overrides, "seconds": round(time.time() - t0, 1), "maps": len(maps)})
        self.state["evals"][key] = result
        self.new_evals += 1
        self.save()
        print("  eval %-3d %-44s score %+.3f  win %3.0f%%  gems %+5.0f  fuel %4.1f  (%ds)%s" % (
            self.new_evals, (label or "defaults")[:44], result["score"], 100 * result["win"],
            result["gem_diff"], result["fuel"], result["seconds"],
            "  !%d failed" % result["failed"] if result["failed"] else ""))
        return result

    # ---- screen
    def screen(self):
        keys = self.enabled[:self.args.max_params] if self.args.max_params else self.enabled
        jitter = [k for k in keys if self.specs[k]["type"] == "float"][:4]
        total = 1 + 2 * len(keys) + len(jitter)
        print("%d train maps (%d matches/eval), %d params -> up to %d evaluations (%d matches)."
              % (len(self.train), 2 * len(self.train), len(keys), total, total * 2 * len(self.train)))
        if self.args.dry_run:
            return
        base = self.evaluate({}, self.train)
        # noise probe: tiny (2%) changes should do nothing; the spread is the chaos floor
        noise_scores = []
        for k in jitter:
            d = self.specs[k]["default"]
            noise_scores.append(self.evaluate({k: self.clamp(k, d * 1.02)}, self.train, "%s x1.02 (noise)" % k)["score"])
        floor = statistics.pstdev(noise_scores + [base["score"]]) if noise_scores else 0.0
        sens = {}
        for k in keys:
            s = self.specs[k]
            res = {}
            for tag, v in (("low", s["min"]), ("high", s["max"])):
                v = self.clamp(k, v)
                ov = {k: v}
                if v == s["default"] or not self.valid(ov):
                    continue
                res[tag] = (v, self.evaluate(ov, self.train, "%s=%s" % (s["name"], fmt_value(v)))["score"] - base["score"])
            if res:
                best = max(res.values(), key=lambda t: t[1])
                sens[k] = {"effect": max(abs(d) for _, d in res.values()), "best_value": best[0],
                           "best_delta": best[1], "detail": {t: list(x) for t, x in res.items()}}
        self.state["sensitivity"] = sens
        self.state["noise_floor"] = floor
        self.save()
        self.print_sensitivity(base["score"], floor)

    def print_sensitivity(self, base_score, floor):
        sens = self.state["sensitivity"]
        print("\nBaseline score %+.3f.  Noise floor (spread of 2%% jitters): %.3f  -> deltas under ~%.3f are chaos, not signal."
              % (base_score, floor, 2 * floor))
        print("%-34s %9s %10s %10s  %s" % ("parameter", "default", "low Δ", "high Δ", "verdict"))
        for k, s in sorted(sens.items(), key=lambda kv: -kv[1]["effect"]):
            lo = s["detail"].get("low")
            hi = s["detail"].get("high")
            verdict = "within noise" if s["effect"] <= 2 * floor else ("try %s" % fmt_value(s["best_value"]) if s["best_delta"] > 2 * floor else "keep default (both worse)")
            print("%-34s %9s %10s %10s  %s" % (k, fmt_value(self.specs[k]["default"]),
                  "%+.3f" % lo[1] if lo else "-", "%+.3f" % hi[1] if hi else "-", verdict))

    # ---- climb
    def climb(self):
        sens = self.state.get("sensitivity", {})
        floor = self.state.get("noise_floor", 0.0)
        if sens:
            keys = [k for k, _ in sorted(sens.items(), key=lambda kv: -kv[1]["effect"])
                    if k in self.enabled and sens[k]["effect"] > 2 * floor][:self.args.top]
        else:
            print("No screening data: climbing the first %d enabled parameters (run `screen` first for better results)." % self.args.top)
            keys = self.enabled[:self.args.top]
        if not keys:
            print("Nothing is above the noise floor. Keep the defaults, or widen the ranges in params.json.")
            return
        print("Climbing:", ", ".join(keys))
        min_gain = max(self.args.min_gain, floor)
        cur = dict(self.state.get("best", {}))
        cur_res = self.evaluate(cur, self.train)
        steps = {k: 0.25 * (self.specs[k]["max"] - self.specs[k]["min"]) for k in keys}
        floor_step = {k: max(0.04 * (self.specs[k]["max"] - self.specs[k]["min"]),
                             1 if self.specs[k]["type"] == "int" else 1e-9) for k in keys}
        try:
            for rnd in range(self.args.rounds):
                improved = False
                for k in keys:
                    first = 1 if sens.get(k, {}).get("best_value", 1e18) >= self.value(k, cur) else -1
                    for direction in (first, -first):
                        v = self.clamp(k, self.value(k, cur) + direction * steps[k])
                        cand = dict(cur)
                        cand[k] = v
                        if v == self.value(k, cur) or not self.valid(cand):
                            continue
                        res = self.evaluate(cand, self.train, "%s=%s" % (self.specs[k]["name"], fmt_value(v)))
                        if res["score"] > cur_res["score"] + min_gain:
                            cur, cur_res, improved = cand, res, True
                            self.state["best"] = {kk: vv for kk, vv in cur.items() if vv != self.specs[kk]["default"]}
                            self.save()
                            print("    accepted %s=%s  (score %+.3f)" % (k, fmt_value(v), res["score"]))
                            break
                if not improved:
                    steps = {k: max(steps[k] / 2, floor_step[k]) for k in keys}
                    if all(steps[k] <= floor_step[k] for k in keys):
                        print("Steps at minimum: converged.")
                        break
        except BudgetExhausted:
            print("Evaluation budget reached; progress is saved, run `climb` again to continue.")
        print("\nBest so far (train score %+.3f):" % cur_res["score"])
        self.print_best()

    def print_best(self):
        best = self.state.get("best", {})
        if not best:
            print("  (defaults)")
        for k, v in best.items():
            print("  %-34s %s -> %s" % (k, fmt_value(self.specs[k]["default"]), fmt_value(v)))

    # ---- validate
    def validate(self):
        best = self.state.get("best", {})
        if not best:
            sys.exit("No tuned values yet: run `climb` first.")
        if not self.val:
            sys.exit("No held-out maps (add more maps or raise --val-fraction).")
        print("Held-out maps (%d): %s" % (len(self.val), ", ".join(self.val)))
        default = self.evaluate({}, self.val, "defaults (held-out)")
        tuned = self.evaluate(best, self.val, "tuned (held-out)")
        print("\n              score    win   gem diff   fuel")
        for name, r in (("defaults", default), ("tuned", tuned)):
            print("%-10s %+8.3f  %4.0f%%  %+8.0f  %5.1f" % (name, r["score"], 100 * r["win"], r["gem_diff"], r["fuel"]))
        gain = tuned["score"] - default["score"]
        floor = self.state.get("noise_floor", 0.0)
        if gain > max(0.02, 2 * floor):
            print("\nThe gain holds on maps the search never saw (%+.3f). Safe to adopt." % gain)
        elif gain > 0:
            print("\nGain %+.3f is small, inside the noise: probably not real." % gain)
        else:
            print("\nNo gain on held-out maps (%+.3f): the tuning overfitted the training maps. Do NOT adopt." % gain)
        self.print_best()
        dst = self.project / (self.args.bot + "_tuned")
        build_variant(self.project / self.args.bot, dst, best, self.specs)
        (self.state_dir / "best_params.json").write_text(json.dumps(best, indent=1))
        print("\nWrote %s and %s" % (dst, self.state_dir / "best_params.json"))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--bot", required=True, help="bot dir to tune (in the project root)")
    common.add_argument("--project", default=".")
    common.add_argument("--params", default="params.json")
    #d = sub.add_parser("discover", parents=[common])
    for name in ("screen", "climb", "validate"):
        p = sub.add_parser(name, parents=[common])
        p.add_argument("--opponent", required=True, help="fixed opponent bot dir")
        p.add_argument("--maps", nargs="+", default=["all"])
        p.add_argument("--val-fraction", type=float, default=0.3, help="share of maps held out for validate")
        p.add_argument("--state", default="tune_state")
        p.add_argument("--workers", type=int, default=2)
        p.add_argument("--timeout", type=int, default=3600)
        p.add_argument("--debug", action="store_true")
        p.add_argument("--prefix", default="tune_")
        p.add_argument("--fuel-penalty", type=float, default=0.001, help="score lost per exhausted-fuel turn per match")
        p.add_argument("--max-evals", type=int, default=0, help="stop after this many NEW evaluations (0 = no limit)")
        p.add_argument("--keep-matches", action="store_true")
        p.add_argument("--only", nargs="+", default=None, metavar="NAME",
                       help="tune only these constants (bare name like START_RATIO or camp_fight.START_RATIO)")
        p.add_argument("--max-params", type=int, default=0, help="screen only the first N enabled parameters")
        p.add_argument("--dry-run", action="store_true")
        p.add_argument("--top", type=int, default=8, help="climb: how many sensitive parameters")
        p.add_argument("--rounds", type=int, default=6, help="climb: passes before giving up")
        p.add_argument("--min-gain", type=float, default=0.01, help="climb: score gain needed to accept a change")
    args = ap.parse_args()

    if args.cmd == "discover":
        spec = discover(Path(args.project) / args.bot)
        if not spec["params"]:
            sys.exit("No numeric constants found; params.json NOT written.")
        Path(args.params).write_text(json.dumps(spec, indent=1))
        on = sum(1 for s in spec["params"].values() if s["enabled"])
        print("%d numeric constants found (%d enabled) -> %s" % (len(spec["params"]), on, args.params))
        print("Edit it: disable what you don't want tuned, adjust ranges, add constraints.")
        return
    tuner = Tuner(args)
    try:
        getattr(tuner, args.cmd)()
    except BudgetExhausted:
        print("Evaluation budget reached; progress is saved. Run the same command again to continue.")


if __name__ == "__main__":
    main()