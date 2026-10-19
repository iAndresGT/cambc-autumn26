#!/usr/bin/env python3
"""Turn the harness output (summary.csv) into one self-contained HTML report.

  python report.py results/<run>/summary.csv              # writes report.html next to it
  python report.py results/<run>/summary.csv -o out.html --title "v0.7_wards vs v0.7"

Standard library only; charts are inline SVG (no internet, no matplotlib).
If gems_over_time.csv is in the same folder, a gem-curve chart is added; if progression.json
is there, a per-match champion upgrade chart (health/strength/focus) with a match selector is added.
Open the HTML in any browser (light and dark mode are both handled).
"""
import argparse
import csv
import html
import json
import math
import statistics
from pathlib import Path

TIGHT = 100          # |gem difference| at or below this is flagged "close"
TIMEOUT_ROUNDS = 2000

# key, label, which direction is better for the candidate ("high" / "low" / None)
METRICS = [
    ("tributed", "Gems tributed", "high"),
    ("gems_collected", "Gems collected", "high"),
    ("gems_carried_end", "Gems still carried at end", "low"),
    ("gem_loss_events", "Gem-loss events", None),
    ("camp_clears", "Camp clears", "high"),
    ("round_to_250", "Round reaching 250 gems", "low"),
    ("round_to_500", "Round reaching 500 gems", "low"),
    ("kills", "Kills", "high"),
    ("deaths", "Deaths", "low"),
    ("gold_earned", "Gold earned", "high"),
    ("gold_unspent_avg", "Average unspent gold", "low"),
    ("dmg_monsters", "Damage to monsters", "high"),
    ("dmg_from_monsters", "Damage taken from monsters", "low"),
    ("dmg_champions", "Damage to champions", "high"),
    ("fuel_exhausted", "Fuel exhausted (turns cut short)", "low"),
    ("bot_faults", "Bot faults", "low"),
    ("ward_placements", "Ward placements", None),
    ("log_loot_dropped", "LOOT DROPPED log lines", "low"),
    ("log_replans", "Re-plans", None),
    ("log_retreats", "Camp retreats", None),
    ("log_tribute_cancelled", "Tributes cancelled", "low"),
    ("log_bot_errors", "Bot error log lines", "low"),
]


# ------------------------------------------------------------------ helpers

def num(value):
    try:
        return None if value in (None, "") else float(value)
    except ValueError:
        return None


def load(path):
    rows = []
    with open(path, newline="", encoding="utf-8") as fh:
        for raw in csv.DictReader(fh):
            rows.append({k: (v if k in ("name", "map", "side", "outcome", "error") else num(v))
                         for k, v in raw.items()})
    return rows


def esc(x):
    return html.escape(str(x))


def fmt(x, digits=1):
    if x is None:
        return "—"
    if abs(x - round(x)) < 0.05:
        return "{:,.0f}".format(x)
    return "{:,.{d}f}".format(x, d=digits)


def wilson(wins, n, z=1.96):
    if n == 0:
        return 0.0, 1.0
    p = wins / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return max(0.0, c - h), min(1.0, c + h)


def pairs(rows, key):
    return [(r["cand_" + key], r["base_" + key]) for r in rows
            if r.get("cand_" + key) is not None and r.get("base_" + key) is not None]


def cls_for(delta, better):
    if better is None or delta is None or abs(delta) < 1e-9:
        return "neutral"
    return "good" if (delta > 0) == (better == "high") else "bad"


# ------------------------------------------------------------------- charts

def svg_wrap(w, h, body, label):
    return ('<svg viewBox="0 0 %d %d" role="img" aria-label="%s" class="chart">%s</svg>'
            % (w, h, esc(label), body))


def chart_gem_diff(rows):
    data = sorted([r for r in rows if r.get("gem_diff") is not None], key=lambda r: r["gem_diff"])
    if not data:
        return ""
    row_h, left, plot_w, top = 18, 170, 520, 24
    w, h = left + plot_w + 70, top + row_h * len(data) + 14
    big = max(abs(r["gem_diff"]) for r in data) or 1
    zero = left + plot_w / 2
    scale = (plot_w / 2 - 6) / big
    body = ['<line x1="%.1f" y1="%d" x2="%.1f" y2="%d" class="axis"/>' % (zero, top - 6, zero, h - 8)]
    body.append('<text x="%.1f" y="12" class="lbl" text-anchor="end">baseline ahead</text>' % (zero - 8))
    body.append('<text x="%.1f" y="12" class="lbl">candidate ahead</text>' % (zero + 8))
    for i, r in enumerate(data):
        y = top + i * row_h
        d = r["gem_diff"]
        x0, x1 = (zero, zero + d * scale) if d >= 0 else (zero + d * scale, zero)
        cls = "fgood" if d > 0 else ("fbad" if d < 0 else "fneutral")
        body.append('<text x="%d" y="%d" class="lbl" text-anchor="end">%s</text>'
                    % (left - 8, y + 12, esc(r["name"].replace("_cand", " · cand "))))
        body.append('<rect x="%.1f" y="%d" width="%.1f" height="12" rx="2" class="%s">'
                    '<title>%s: %s vs %s gems</title></rect>'
                    % (x0, y + 2, max(x1 - x0, 1.5), cls, esc(r["name"]),
                       fmt(r.get("cand_tributed")), fmt(r.get("base_tributed"))))
        tx, anchor = (x1 + 5, "start") if d >= 0 else (x0 - 5, "end")
        body.append('<text x="%.1f" y="%d" class="val" text-anchor="%s">%+d</text>'
                    % (tx, y + 12, anchor, d))
    return svg_wrap(w, h, "".join(body), "Gem difference per match")


def chart_scatter(rows):
    data = [r for r in rows if r.get("cand_tributed") is not None and r.get("base_tributed") is not None]
    if not data:
        return ""
    size, pad = 420, 46
    top = max(1100, max(max(r["cand_tributed"], r["base_tributed"]) for r in data) + 40)
    sx = lambda v: pad + v / top * (size - pad - 12)
    sy = lambda v: size - pad - v / top * (size - pad - 12)
    body = []
    for t in range(0, int(top) + 1, 250):
        body.append('<line x1="%.1f" y1="%.1f" x2="%.1f" y2="%.1f" class="grid"/>' % (sx(t), sy(0), sx(t), sy(top)))
        body.append('<line x1="%.1f" y1="%.1f" x2="%.1f" y2="%.1f" class="grid"/>' % (sx(0), sy(t), sx(top), sy(t)))
        body.append('<text x="%.1f" y="%d" class="lbl" text-anchor="middle">%d</text>' % (sx(t), size - pad + 16, t))
        body.append('<text x="%d" y="%.1f" class="lbl" text-anchor="end">%d</text>' % (pad - 6, sy(t) + 4, t))
    body.append('<line x1="%.1f" y1="%.1f" x2="%.1f" y2="%.1f" class="axis" stroke-dasharray="4 4"/>'
                % (sx(0), sy(0), sx(top), sy(top)))
    body.append('<line x1="%.1f" y1="%.1f" x2="%.1f" y2="%.1f" class="axis" stroke-dasharray="2 4"/>'
                % (sx(1000), sy(0), sx(1000), sy(top)))
    body.append('<line x1="%.1f" y1="%.1f" x2="%.1f" y2="%.1f" class="axis" stroke-dasharray="2 4"/>'
                % (sx(0), sy(1000), sx(top), sy(1000)))
    for r in data:
        cls = "fgood" if r.get("win") == 1 else "fbad"
        body.append('<circle cx="%.1f" cy="%.1f" r="5" class="%s" opacity="0.85"><title>%s: %s (cand) vs %s (base)</title></circle>'
                    % (sx(r["base_tributed"]), sy(r["cand_tributed"]), cls, esc(r["name"]),
                       fmt(r["cand_tributed"]), fmt(r["base_tributed"])))
    body.append('<text x="%d" y="%d" class="lbl" text-anchor="middle">baseline gems tributed</text>' % (size / 2 + 20, size - 8))
    body.append('<text x="12" y="%d" class="lbl" transform="rotate(-90 12 %d)" text-anchor="middle">candidate gems tributed</text>'
                % (size / 2 - 10, size / 2 - 10))
    return svg_wrap(size, size, "".join(body), "Candidate vs baseline gems per match")


def chart_speed(rows, milestone="round_to_500"):
    data = []
    for r in rows:
        c, b = r.get("cand_" + milestone), r.get("base_" + milestone)
        if c is None and b is None:
            continue
        data.append((r, 2100 if c is None else c, 2100 if b is None else b))
    if not data:
        return ""
    data.sort(key=lambda t: t[1] - t[2])
    row_h, left, plot_w, top = 18, 170, 520, 26
    w, h = left + plot_w + 40, top + row_h * len(data) + 14
    sx = lambda v: left + v / 2100 * plot_w
    body = []
    for t in range(0, 2001, 500):
        body.append('<line x1="%.1f" y1="%d" x2="%.1f" y2="%d" class="grid"/>' % (sx(t), top - 6, sx(t), h - 8))
        if t < 2000:
            body.append('<text x="%.1f" y="12" class="lbl" text-anchor="middle">%d</text>' % (sx(t), t))
    body.append('<text x="%.1f" y="12" class="lbl" text-anchor="middle">never</text>' % sx(2100))
    for i, (r, c, b) in enumerate(data):
        y = top + i * row_h + 9
        body.append('<text x="%d" y="%d" class="lbl" text-anchor="end">%s</text>'
                    % (left - 8, y + 4, esc(r["name"].replace("_cand", " · cand "))))
        body.append('<line x1="%.1f" y1="%d" x2="%.1f" y2="%d" class="link"/>' % (sx(b), y, sx(c), y))
        body.append('<circle cx="%.1f" cy="%d" r="5" class="base"><title>baseline: round %d</title></circle>' % (sx(b), y, b))
        body.append('<circle cx="%.1f" cy="%d" r="5" class="cand"><title>candidate: round %d</title></circle>' % (sx(c), y, c))
    return svg_wrap(w, h, "".join(body), "Round at which each team reached 500 tributed gems")


def read_curves(path):
    curves = {}
    if not path.exists():
        return curves
    with open(path, newline="") as fh:
        for r in csv.DictReader(fh):
            curves.setdefault(r["match"], []).append((int(r["round"]), float(r["candidate_tributed"])))
    return curves


def chart_curves(curves):
    if not curves:
        return ""
    w, h, left, bottom, top = 760, 380, 52, 36, 16
    xmax = 2000
    ymax = 1200
    sx = lambda v: left + v / xmax * (w - left - 14)
    sy = lambda v: h - bottom - v / ymax * (h - bottom - top)
    grid = list(range(0, xmax + 1, 10))

    def value_at(points, r):
        v = 0.0
        for start, val in points:
            if start <= r:
                v = val
            else:
                break
        return v

    body = []
    for t in range(0, ymax + 1, 200):
        body.append('<line x1="%d" y1="%.1f" x2="%d" y2="%.1f" class="grid"/>' % (left, sy(t), w - 14, sy(t)))
        body.append('<text x="%d" y="%.1f" class="lbl" text-anchor="end">%d</text>' % (left - 6, sy(t) + 4, t))
    for t in range(0, xmax + 1, 250):
        body.append('<text x="%.1f" y="%d" class="lbl" text-anchor="middle">%d</text>' % (sx(t), h - bottom + 16, t))
    body.append('<line x1="%d" y1="%.1f" x2="%d" y2="%.1f" class="axis" stroke-dasharray="4 4"/>'
                % (left, sy(1000), w - 14, sy(1000)))
    all_vals = []
    for name, pts in sorted(curves.items()):
        pts = sorted(pts)
        series = [value_at(pts, r) for r in grid]
        all_vals.append(series)
        path = " ".join("%s%.1f,%.1f" % ("M" if i == 0 else "L", sx(r), sy(v)) for i, (r, v) in enumerate(zip(grid, series)))
        body.append('<path d="%s" class="thin"><title>%s</title></path>' % (path, esc(name)))
    mean = [statistics.mean(col) for col in zip(*all_vals)]
    path = " ".join("%s%.1f,%.1f" % ("M" if i == 0 else "L", sx(r), sy(v)) for i, (r, v) in enumerate(zip(grid, mean)))
    body.append('<path d="%s" class="thick"/>' % path)
    body.append('<text x="%d" y="%d" class="lbl" text-anchor="middle">round</text>' % (w / 2, h - 4))
    return svg_wrap(w, h, "".join(body), "Candidate tributed gems over time")


# ------------------------------------------------------------------- tables

def side_cell(r):
    if r is None:
        return '<td class="neutral">—</td>'
    if r.get("win") is None:
        return '<td class="neutral">no result</td>'
    c, b, rounds = r.get("cand_tributed"), r.get("base_tributed"), r.get("rounds")
    notes = []
    if rounds is not None and rounds >= TIMEOUT_ROUNDS:
        notes.append("timeout")
    if c is not None and b is not None and c == b:
        notes.append("tied on gems")
    elif r.get("gem_diff") is not None and abs(r["gem_diff"]) <= TIGHT:
        notes.append("close")
    return '<td class="%s"><b>%s</b> %s–%s<br><span class="sub">round %s%s</span></td>' % (
        "good" if r["win"] else "bad", "W" if r["win"] else "L", fmt(c), fmt(b), fmt(rounds),
        (" · " + ", ".join(notes)) if notes else "")


def table_maps(rows):
    maps = {}
    for r in rows:
        maps.setdefault(r["map"], {})[r["side"]] = r

    def key(m):
        sides = maps[m].values()
        wins = sum(1 for r in sides if r.get("win") == 1)
        diff = sum(r.get("gem_diff") or 0 for r in sides)
        return (wins, diff)

    out = ['<table><thead><tr><th>Map</th><th>Candidate as team A</th><th>Candidate as team B</th>'
           '<th>Wins</th><th>Total gem diff</th></tr></thead><tbody>']
    for m in sorted(maps, key=key):
        a, b = maps[m].get("A"), maps[m].get("B")
        wins, diff = key(m)
        out.append('<tr><td><b>%s</b></td>%s%s<td class="%s">%d/2</td><td class="%s">%+d</td></tr>'
                   % (esc(m), side_cell(a), side_cell(b), "good" if wins == 2 else ("bad" if wins == 0 else "neutral"),
                      wins, "good" if diff > 0 else ("bad" if diff < 0 else "neutral"), diff))
    out.append("</tbody></table>")
    return "".join(out)


def table_metrics(rows):
    out = ['<table><thead><tr><th>Metric</th><th>Candidate</th><th>Baseline</th><th>Δ (mean of per-match differences)</th>'
           '<th>Candidate better in</th></tr></thead><tbody>']
    for key, label, better in METRICS:
        ps = pairs(rows, key)
        if not ps:
            continue
        mc = statistics.mean(c for c, _ in ps)
        mb = statistics.mean(b for _, b in ps)
        delta = statistics.mean(c - b for c, b in ps)
        cls = cls_for(delta, better)
        if better is None:
            verdict = "—"
        else:
            good = sum(1 for c, b in ps if (c > b) == (better == "high") and c != b)
            bad = sum(1 for c, b in ps if (c < b) == (better == "high") and c != b)
            verdict = "%d / %d matches (worse in %d)" % (good, len(ps), bad)
        width = min(100, 100 * abs(delta) / max(abs(mc), abs(mb), 1e-9))
        out.append('<tr><td>%s</td><td>%s</td><td>%s</td><td class="%s"><span class="bar %s" style="width:%.0f%%"></span> %+.1f</td><td>%s</td></tr>'
                   % (esc(label), fmt(mc), fmt(mb), cls, cls, width * 0.6, delta, verdict))
    out.append("</tbody></table>")
    return "".join(out)


# ------------------------------------------------------------------ findings

def findings(rows):
    out = []
    decided = [r for r in rows if r.get("win") is not None]
    losses = [r for r in decided if r["win"] == 0]
    for r in sorted(losses, key=lambda r: r.get("gem_diff") or 0):
        out.append("<b>Loss: %s</b> — %s vs %s gems, round %s. Deaths %s vs %s, gem-loss events %s vs %s, fuel exhausted %s vs %s, gems carried at end %s vs %s."
                   % (esc(r["name"]), fmt(r.get("cand_tributed")), fmt(r.get("base_tributed")), fmt(r.get("rounds")),
                      fmt(r.get("cand_deaths")), fmt(r.get("base_deaths")),
                      fmt(r.get("cand_gem_loss_events")), fmt(r.get("base_gem_loss_events")),
                      fmt(r.get("cand_fuel_exhausted")), fmt(r.get("base_fuel_exhausted")),
                      fmt(r.get("cand_gems_carried_end")), fmt(r.get("base_gems_carried_end"))))
    timeouts = [r for r in decided if (r.get("rounds") or 0) >= TIMEOUT_ROUNDS]
    if timeouts:
        stranded = sum((r.get("cand_gems_carried_end") or 0) for r in timeouts)
        out.append("<b>%d of %d matches reached the round limit</b> (nobody hit 1000 gems): %s. "
                   "The candidate was still carrying %s untributed gems at the end of these (baseline: %s). "
                   "If the endgame tribute override is not in yet, these are the matches it would change."
                   % (len(timeouts), len(decided), ", ".join(esc(r["name"]) for r in timeouts),
                      fmt(stranded), fmt(sum((r.get("base_gems_carried_end") or 0) for r in timeouts))))
        for r in timeouts:
            out.append("&nbsp;&nbsp;%s: %s vs %s tributed, carrying %s / %s — %s." % (
                esc(r["name"]), fmt(r.get("cand_tributed")), fmt(r.get("base_tributed")),
                fmt(r.get("cand_gems_carried_end")), fmt(r.get("base_gems_carried_end")),
                "won" if r["win"] else "lost"))
    fuel = [r for r in rows if (r.get("cand_fuel_exhausted") or 0) > 0]
    if fuel:
        total = sum(r["cand_fuel_exhausted"] for r in fuel)
        base_total = sum((r.get("base_fuel_exhausted") or 0) for r in rows)
        worst = max(fuel, key=lambda r: r["cand_fuel_exhausted"])
        out.append("<b>Fuel exhaustion:</b> candidate ran out of fuel %s times in %d matches (baseline: %s total). Worst: %s (%s)."
                   % (fmt(total), len(fuel), fmt(base_total), esc(worst["name"]), fmt(worst["cand_fuel_exhausted"])))
    close = [r for r in decided if r.get("gem_diff") is not None and abs(r["gem_diff"]) <= TIGHT]
    if close:
        out.append("<b>Close matches (≤ %d gems apart):</b> %s. These can flip with small changes, so watch them first."
                   % (TIGHT, ", ".join(esc(r["name"]) for r in close)))
    for side in ("A", "B"):
        s = [r for r in decided if r["side"] == side]
        if s:
            out.append("<b>As team %s:</b> %d/%d wins, mean gem difference %+.0f." % (
                side, sum(r["win"] for r in s), len(s), statistics.mean(r["gem_diff"] or 0 for r in s)))
    return out


# -------------------------------------------------------------------- page

CSS = """
:root{--bg:#fff;--fg:#1d2330;--muted:#677084;--card:#f4f6fa;--line:#dfe3ec;--good:#23915a;--bad:#d1423a;
--accent:#3567d6;--neutral:#8b93a5;--goodbg:#e6f5ec;--badbg:#fbe9e7}
@media (prefers-color-scheme:dark){:root{--bg:#14171e;--fg:#e6e9f0;--muted:#98a1b5;--card:#1d222c;--line:#2d3340;
--good:#4cc38a;--bad:#ef6b62;--accent:#6e9bff;--neutral:#7b8397;--goodbg:#173326;--badbg:#3a1f1d}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.5 system-ui,Segoe UI,sans-serif}
main{max-width:1020px;margin:0 auto;padding:28px 18px 60px}h1{margin:0 0 4px;font-size:26px}
h2{margin:38px 0 10px;font-size:19px}p.note{color:var(--muted);margin:4px 0 12px}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px;margin:18px 0}
.card{background:var(--card);border-radius:10px;padding:12px 14px}.card .v{font-size:25px;font-weight:650}
.card .l{color:var(--muted);font-size:13px}
table{border-collapse:collapse;width:100%;font-size:14px}th,td{padding:7px 10px;border-bottom:1px solid var(--line);text-align:left;vertical-align:top}
th{color:var(--muted);font-weight:600;font-size:13px}.wrap{overflow-x:auto}
td.good{background:var(--goodbg)}td.bad{background:var(--badbg)}.sub{color:var(--muted);font-size:12px}
.bar{display:inline-block;height:9px;border-radius:2px;vertical-align:middle;margin-right:5px;background:var(--neutral)}
.bar.good{background:var(--good)}.bar.bad{background:var(--bad)}
td.neutral{color:var(--fg)}.chart{width:100%;height:auto;max-width:780px}.charts{display:flex;flex-wrap:wrap;gap:22px}
.lbl{fill:var(--muted);font-size:11px}.val{fill:var(--fg);font-size:11px}.axis{stroke:var(--muted);stroke-width:1}
.grid{stroke:var(--line);stroke-width:1}.fgood{fill:var(--good)}.fbad{fill:var(--bad)}.fneutral{fill:var(--neutral)}
.cand{fill:var(--accent)}.base{fill:var(--neutral)}.link{stroke:var(--line);stroke-width:3}
.thin{fill:none;stroke:var(--accent);stroke-width:1;opacity:.28}.thick{fill:none;stroke:var(--accent);stroke-width:3}
ul.find{padding-left:18px}ul.find li{margin:6px 0}.legend span{margin-right:14px;font-size:13px;color:var(--muted)}
.controls{display:flex;gap:16px;flex-wrap:wrap;margin:8px 0}.controls label{color:var(--muted);font-size:13px}
select{font:inherit;padding:5px 8px;border:1px solid var(--line);border-radius:6px;background:var(--card);color:var(--fg);margin-left:6px}
.chip{display:inline-flex;align-items:center;gap:5px;margin:0 12px 6px 0;font-size:13px;cursor:pointer}
.dot{display:inline-block;width:10px;height:10px;border-radius:50%;margin-right:4px}
"""


PROG_JS = r"""
(function () {
  var DATA = __DATA__;
  var STATS = ["Health", "Strength", "Focus"];
  var COLORS = {ryth:"#e4572e", tavi:"#2e86ab", vendetta:"#59a14f", cassi:"#b07aa1", issac:"#f28e2b",
    stellar:"#76b7b2", prism:"#9c755f", marcella:"#edc948", willow:"#ff9da7", ren:"#4e79a7",
    varg:"#8c564b", vespervale:"#17becf"};
  var key = function (n) { return n.toLowerCase().replace(/[^a-z]/g, ""); };
  var ids = Object.keys(DATA).sort();
  var hidden = {};
  var mSel = document.getElementById("pmatch"), tSel = document.getElementById("pteam");
  var maxRounds = 0;
  ids.forEach(function (id) { maxRounds = Math.max(maxRounds, DATA[id].rounds); });

  function opt(v, t) { var o = document.createElement("option"); o.value = v; o.textContent = t; return o; }
  mSel.appendChild(opt("__avg__", "Average of all matches"));
  ids.forEach(function (id) {
    var d = DATA[id];
    mSel.appendChild(opt(id, d.map + " \u2014 candidate as team " + d.side + " (" + d.rounds + " rounds)"));
  });
  [["both", "Candidate and baseline"], ["cand", "Candidate only"], ["base", "Baseline only"]].forEach(function (p) {
    tSel.appendChild(opt(p[0], p[1]));
  });

  var names = {};
  ids.forEach(function (id) { ["cand", "base"].forEach(function (t) {
    DATA[id].teams[t].forEach(function (c) { names[key(c.name)] = c.name; }); }); });
  var chips = document.getElementById("pchips");
  Object.keys(names).sort().forEach(function (k) {
    var l = document.createElement("label"); l.className = "chip";
    var cb = document.createElement("input"); cb.type = "checkbox"; cb.checked = true;
    cb.onchange = function () { hidden[k] = !cb.checked; render(); };
    var sw = document.createElement("i"); sw.className = "dot"; sw.style.background = COLORS[k] || "#888";
    l.appendChild(cb); l.appendChild(sw); l.appendChild(document.createTextNode(names[k]));
    chips.appendChild(l);
  });

  function valueAt(points, r, idx) {
    var v = points[0][idx];
    for (var i = 0; i < points.length; i++) { if (points[i][0] <= r) v = points[i][idx]; else break; }
    return v;
  }

  function collect(sel) {
    var out = [], notes = [], bad = [];
    if (sel !== "__avg__") {
      var d = DATA[sel];
      ["cand", "base"].forEach(function (t) { d.teams[t].forEach(function (c) {
        out.push({team: t, name: c.name, points: c.points, final: c.final, logged: c.logged, end: d.rounds});
        if (!c.logged) notes.push((t === "cand" ? "Candidate " : "Baseline ") + c.name);
        if (c.mismatch) bad.push((t === "cand" ? "Candidate " : "Baseline ") + c.name);
      }); });
      return {series: out, xmax: Math.max(d.rounds, 1), notes: notes, bad: bad};
    }
    ["cand", "base"].forEach(function (t) {
      var groups = {};
      ids.forEach(function (id) { DATA[id].teams[t].forEach(function (c) {
        if (!c.logged) return;
        (groups[key(c.name)] = groups[key(c.name)] || {name: c.name, list: []}).list.push(c);
      }); });
      Object.keys(groups).forEach(function (k) {
        var g = groups[k], pts = [], last = null;
        for (var r = 0; r <= maxRounds; r += 10) {
          var row = [r];
          for (var idx = 1; idx <= 3; idx++) {
            var sum = 0; g.list.forEach(function (c) { sum += valueAt(c.points, r, idx); });
            row.push(sum / g.list.length);
          }
          var sig = row.slice(1).join(",");
          if (sig !== last) { pts.push(row); last = sig; }
        }
        var fin = [0, 1, 2].map(function (i) { var s = 0; g.list.forEach(function (c) { s += c.final[i]; }); return s / g.list.length; });
        out.push({team: t, name: g.name, points: pts, final: fin, logged: true, end: maxRounds, n: g.list.length});
      });
    });
    return {series: out, xmax: Math.max(maxRounds, 1), notes: [], bad: []};
  }

  function nice(v) { return Math.abs(v) >= 100 ? Math.round(v) : Math.round(v * 10) / 10; }

  function chart(series, idx, xmax) {
    var W = 360, H = 270, L = 48, R = 12, T = 12, B = 34;
    var lo = Infinity, hi = -Infinity;
    series.forEach(function (s) { s.points.forEach(function (p) { lo = Math.min(lo, p[idx]); hi = Math.max(hi, p[idx]); }); });
    if (!isFinite(lo)) return "";
    var pad = (hi - lo) * 0.06 || 1; lo -= pad; hi += pad;
    var sx = function (v) { return L + v / xmax * (W - L - R); };
    var sy = function (v) { return H - B - (v - lo) / (hi - lo) * (H - B - T); };
    var g = "", i;
    var raw = (hi - lo) / 4, mag = Math.pow(10, Math.floor(Math.log(raw) / Math.LN10)), nrm = raw / mag;
    var step = (nrm <= 1 ? 1 : nrm <= 2 ? 2 : nrm <= 5 ? 5 : 10) * mag;
    for (var yv = Math.ceil(lo / step) * step; yv <= hi + 1e-9; yv += step) {
      g += '<line x1="' + L + '" y1="' + sy(yv).toFixed(1) + '" x2="' + (W - R) + '" y2="' + sy(yv).toFixed(1) + '" class="grid"/>';
      g += '<text x="' + (L - 5) + '" y="' + (sy(yv) + 4).toFixed(1) + '" class="lbl" text-anchor="end">' + nice(yv) + '</text>';
    }
    for (i = 0; i <= 4; i++) {
      var xv = xmax * i / 4;
      g += '<text x="' + sx(xv).toFixed(1) + '" y="' + (H - B + 15) + '" class="lbl" text-anchor="' + (i === 4 ? "end" : "middle") + '">' + Math.round(xv) + '</text>';
    }
    g += '<text x="' + ((W + L) / 2) + '" y="' + (H - 4) + '" class="lbl" text-anchor="middle">round</text>';
    series.forEach(function (s) {
      var d = "";
      s.points.forEach(function (p, j) {
        var x = sx(Math.min(p[0], xmax)).toFixed(1), y = sy(p[idx]).toFixed(1);
        d += j === 0 ? "M" + x + "," + y : "H" + x + "V" + y;
      });
      d += "H" + sx(Math.min(s.end, xmax)).toFixed(1);
      var col = COLORS[key(s.name)] || "#888";
      g += '<path d="' + d + '" fill="none" stroke="' + col + '" stroke-width="2.2" stroke-linejoin="round"' +
           (s.team === "base" ? ' stroke-dasharray="6 4" opacity="0.85"' : "") + '><title>' +
           (s.team === "cand" ? "candidate " : "baseline ") + s.name + ": final " + nice(s.final[idx - 1]) + '</title></path>';
    });
    return '<div><div class="sub" style="margin-left:6px"><b>' + STATS[idx - 1] + '</b></div>' +
           '<svg viewBox="0 0 ' + W + ' ' + H + '" class="chart" style="max-width:370px">' + g + '</svg></div>';
  }

  function render() {
    var sel = mSel.value, show = tSel.value;
    var data = collect(sel);
    var series = data.series.filter(function (s) {
      return s.logged && !hidden[key(s.name)] && (show === "both" || show === s.team);
    });
    document.getElementById("pcharts").innerHTML = [1, 2, 3].map(function (i) { return chart(series, i, data.xmax); }).join("");
    var note = "";
    if (sel === "__avg__") note += "Averages use only the matches where that champion was drafted; finished matches keep their last value. ";
    if (data.notes.length) note += "No purchase log for: " + data.notes.join(", ") + " (not drawn). ";
    if (data.bad.length) note += "\u26a0 Rebuilt stats differ from the final inventory for: " + data.bad.join(", ") + " (log may be truncated). ";
    document.getElementById("pnote").textContent = note;

    var rows = {}, order = [];
    data.series.forEach(function (s) {
      var k = key(s.name);
      if (!rows[k]) { rows[k] = {name: s.name}; order.push(k); }
      rows[k][s.team] = s.final;
    });
    var f = function (a) { return a ? a.map(nice).join(" / ") : "\u2014"; };
    var html = "<thead><tr><th>Champion</th><th>Candidate final (H / S / F)</th><th>Baseline final (H / S / F)</th></tr></thead><tbody>";
    order.forEach(function (k) {
      if (hidden[k]) return;
      html += "<tr><td><i class='dot' style='background:" + (COLORS[k] || "#888") + "'></i>" + rows[k].name + "</td><td>" +
              f(rows[k].cand) + "</td><td>" + f(rows[k].base) + "</td></tr>";
    });
    document.getElementById("ptable").innerHTML = html + "</tbody>";
  }
  mSel.onchange = render; tSel.onchange = render;
  render();
})();
"""


def progression_section(prog):
    if not prog:
        return ("<p class='note'>No progression data. Run the updated harness.py (it writes progression.json) "
                "and keep it next to summary.csv.</p>")
    data = json.dumps(prog, separators=(",", ":")).replace("</", "<\\/")
    return ("""<div class="controls"><label>Match <select id="pmatch"></select></label>
<label>Show <select id="pteam"></select></label></div>
<p class="legend"><span><b>Solid</b> = candidate</span><span><b>dashed</b> = baseline</span></p>
<div id="pchips" class="legend"></div><div id="pcharts" class="charts"></div>
<p class="note" id="pnote"></p><div class="wrap"><table id="ptable"></table></div>
<script>%s</script>""" % PROG_JS.replace("__DATA__", data))


def build(rows, title, curves, prog=None):
    decided = [r for r in rows if r.get("win") is not None]
    wins = sum(r["win"] for r in decided)
    lo, hi = wilson(wins, len(decided))
    diffs = [r["gem_diff"] for r in decided if r.get("gem_diff") is not None]
    rounds = [r["rounds"] for r in decided if r.get("rounds") is not None]
    by_side = {s: [r for r in decided if r["side"] == s] for s in ("A", "B")}

    def card(v, l):
        return '<div class="card"><div class="v">%s</div><div class="l">%s</div></div>' % (v, l)

    cards = "".join([
        card("%d / %d" % (wins, len(decided)), "matches won by the candidate"),
        card("%.0f%%" % (100 * wins / max(len(decided), 1)), "win rate, 95%% CI %.0f–%.0f%%" % (100 * lo, 100 * hi)),
        card(" · ".join("%s %d/%d" % (s, sum(r["win"] for r in v), len(v)) for s, v in by_side.items() if v), "wins by side (A · B)"),
        card("%+.0f" % statistics.mean(diffs) if diffs else "—", "mean gem difference"),
        card(fmt(statistics.median(rounds)) if rounds else "—", "median match length (rounds)"),
        card(str(sum(1 for r in decided if (r.get("rounds") or 0) >= TIMEOUT_ROUNDS)), "matches that hit the round limit"),
    ])
    failed = [r for r in rows if r.get("win") is None]
    warn = ("<p class='note'>⚠ %d match(es) have no result: %s</p>" % (len(failed), ", ".join(esc(r["name"]) for r in failed))) if failed else ""
    verdict = ("The interval includes 50%, so the result is not statistically conclusive." if lo <= 0.5 <= hi
               else ("The interval excludes 50%: the candidate is clearly better." if lo > 0.5
                     else "The interval excludes 50%: the candidate is clearly worse."))
    speed = chart_speed(rows)
    return """<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>%s</title><style>%s</style></head><body><main>
<h1>%s</h1><p class="note">%d matches · green = candidate better, red = candidate worse. %s</p>
<div class="cards">%s</div>%s
<h2>Things worth looking at</h2><ul class="find">%s</ul>
<h2>Results by map</h2><p class="note">Worst maps first. “close” = within %d gems; “timeout” = nobody reached 1000 gems in %d rounds.</p>
<div class="wrap">%s</div>
<h2>Gem difference per match</h2><p class="note">Candidate tributed minus baseline tributed. Hover a bar for the exact gems.</p>%s
<h2>Candidate vs baseline gems</h2><p class="note">Above the diagonal = candidate tributed more. Dotted lines mark 1000 gems (the win threshold). Green = won, red = lost.</p>
<div class="charts">%s</div>
<h2>How fast each team reached 500 gems</h2><p class="note"><span class="legend"><span><i class="dot" style="background:var(--accent)"></i>candidate</span><span><i class="dot" style="background:var(--neutral)"></i>baseline</span></span> Further left is faster. “never” = did not get there.</p>%s
<h2>How champions upgrade</h2><p class="note">Health, strength and focus over the match, rebuilt from each champion's purchases. Pick a match (or the average of all), and click champions to hide or show them.</p>
%s
<h2>Candidate gems over time</h2><p class="note">One faint line per match, bold = average (a finished match stays at its final value).</p>%s
<h2>Everything else, averaged</h2><p class="note">Δ is the average of the per-match differences (candidate minus baseline). Colour shows whether that direction is good; metrics with no clear direction stay grey.</p>
<div class="wrap">%s</div>
</main></body></html>""" % (
        esc(title), CSS, esc(title), len(rows), verdict, cards, warn,
        "".join("<li>%s</li>" % f for f in findings(rows)), TIGHT, TIMEOUT_ROUNDS,
        table_maps(rows), chart_gem_diff(rows),
        "<div>%s</div>" % chart_scatter(rows), speed or "<p class='note'>No data.</p>",
        progression_section(prog),
        chart_curves(curves) or "<p class='note'>Put gems_over_time.csv next to summary.csv to see this chart.</p>",
        table_metrics(rows))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("summary", help="summary.csv written by harness.py")
    ap.add_argument("-o", "--out", default=None, help="output HTML (default: report.html next to the CSV)")
    ap.add_argument("--title", default="Candidate vs baseline")
    args = ap.parse_args()
    src = Path(args.summary)
    rows = load(src)
    out = Path(args.out) if args.out else src.with_name("report.html")
    prog_path = src.with_name("progression.json")
    prog = json.loads(prog_path.read_text()) if prog_path.exists() else None
    out.write_text(build(rows, args.title, read_curves(src.with_name("gems_over_time.csv")), prog), encoding="utf-8")
    print("wrote", out)


if __name__ == "__main__":
    main()