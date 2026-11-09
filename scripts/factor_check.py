# -*- coding: utf-8 -*-
"""因子检验：伤病负载 / 休息背靠背 / 海拔 是否解释模型的让分残差。

用法（任意目录）：
  python -X utf8 scripts/factor_check.py

残差 = 实际净胜分 - 模型预测净胜分（主队视角，walk-forward）。
检验的因子：官方伤停报告的加权缺阵负载差（按球队过滤、按状态加权、
剔除 G League 下放）、休息天数差、背靠背、主场海拔差。
"""
import math
import sqlite3
import statistics
import sys
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from nba_data.teams import TEAMS  # noqa: E402

con = sqlite3.connect("nba.sqlite")
con.row_factory = sqlite3.Row

SEASON_START = "2026-10-20T00:00:00+00:00"
LOSS_W = {"Out": 1.0, "Doubtful": 0.9, "Questionable": 0.5,
          "Probable": 0.1, "Available": 0.0}

_cache = {}


def norm_cdf(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def fit(as_of_iso, shrink=6.0):
    key = as_of_iso[:13]
    if key in _cache:
        return _cache[key]
    since = (datetime.fromisoformat(as_of_iso) - timedelta(days=75)) \
        .strftime("%Y-%m-%dT%H:%M:%S+00:00")
    rows = con.execute(
        """SELECT g.home, g.away, r.score_home sh, r.score_away sa
           FROM results r JOIN games g ON g.game_id = r.game_id
           WHERE g.tipoff_utc >= ? AND g.tipoff_utc < ?""",
        (SEASON_START, as_of_iso)).fetchall()
    pf, pa, margins = defaultdict(list), defaultdict(list), []
    for r in rows:
        sh, sa = float(r["sh"]), float(r["sa"])
        pf[r["home"]].append(sh)
        pa[r["home"]].append(sa)
        pf[r["away"]].append(sa)
        pa[r["away"]].append(sh)
        margins.append(sh - sa)
    if len(rows) < 10:
        return None
    lg_att = statistics.mean(v for t in pf for v in pf[t])
    lg_def = statistics.mean(v for t in pa for v in pa[t])
    att, dfn, ng = {}, {}, {}
    for t, vals in pf.items():
        n = len(vals)
        w = n / (n + shrink)
        att[t] = statistics.mean(vals) * w + lg_att * (1 - w)
        dfn[t] = statistics.mean(pa[t]) * w + lg_def * (1 - w)
        ng[t] = n
    hca = statistics.mean(margins)
    res_m = []
    for r in rows:
        sh, sa = float(r["sh"]), float(r["sa"])
        pmh = (att[r["home"]] + dfn[r["away"]]) / 2 + hca / 2
        pma = (att[r["away"]] + dfn[r["home"]]) / 2 - hca / 2
        res_m.append((sh - sa) - (pmh - pma))
    sd_m = max(statistics.pstdev(res_m) if len(res_m) >= 30 else 0.0, 9.0)
    out = (att, dfn, ng, hca, sd_m)
    _cache[key] = out
    return out


def injury_load(team_tri, game_et_date, tipoff_iso, full_names):
    """该队在该场比赛的加权缺阵负载（最新一期报告中该队的行）。"""
    full = full_names.get(team_tri)
    if not full:
        return None
    row = con.execute(
        """SELECT report_ts, status, reason FROM injury_reports
           WHERE game_date = ? AND team = ? AND report_ts < ?
           ORDER BY report_ts DESC LIMIT 100""", (game_et_date, full, tipoff_iso)).fetchall()
    if not row:
        return None
    latest = max(r["report_ts"] for r in row)
    load = 0.0
    for r in row:
        if r["report_ts"] != latest:
            continue
        if r["reason"] and "G League" in r["reason"]:
            continue                       # 双向合同下放不是真实缺阵
        load += LOSS_W.get(r["status"] or "", 0.0)
    return load


def prev_game_date(team, tipoff_iso):
    r = con.execute(
        """SELECT MAX(g.tipoff_utc) t FROM games g
           WHERE (g.home=? OR g.away=?) AND g.tipoff_utc < ?""",
        (team, team, tipoff_iso)).fetchone()
    return r["t"] if r and r["t"] else None


games = con.execute(
    """SELECT g.game_id, g.tipoff_utc, g.home, g.away,
              r.score_home sh, r.score_away sa
       FROM results r JOIN games g ON g.game_id = r.game_id
       WHERE g.tipoff_utc >= ? ORDER BY g.tipoff_utc""", (SEASON_START,)).fetchall()

full_names = {tri: info["full"] for tri, info in TEAMS.items()}
out_rows = []
for g in games:
    f = fit(g["tipoff_utc"])
    if f is None:
        continue
    att, dfn, ng, hca, sd_m = f
    if ng.get(g["home"], 0) < 6 or ng.get(g["away"], 0) < 6:
        continue
    sh_ = (att[g["home"]] + dfn[g["away"]]) / 2 + hca / 2
    sa_ = (att[g["away"]] + dfn[g["home"]]) / 2 - hca / 2
    resid = (float(g["sh"]) - float(g["sa"])) - (sh_ - sa_)

    tip = datetime.fromisoformat(g["tipoff_utc"])
    et_date = (tip - timedelta(hours=5)).strftime("%Y-%m-%d")   # 11 月 EST=UTC-5
    lh = injury_load(g["home"], et_date, g["tipoff_utc"], full_names)
    la = injury_load(g["away"], et_date, g["tipoff_utc"], full_names)
    inj_diff = (lh - la) if (lh is not None and la is not None) else None

    def rest(team):
        pt = prev_game_date(team, g["tipoff_utc"])
        if not pt:
            return None
        return (datetime.fromisoformat(g["tipoff_utc"])
                - datetime.fromisoformat(pt)).total_seconds() / 86400

    rh, ra = rest(g["home"]), rest(g["away"])
    rest_diff = (rh - ra) if (rh is not None and ra is not None) else None
    b2b_away = 1 if (ra is not None and ra < 1.5) else 0
    b2b_home = 1 if (rh is not None and rh < 1.5) else 0
    alt_home = (TEAMS.get(g["home"], {}) or {}).get("alt", 0) or 0
    alt_away = (TEAMS.get(g["away"], {}) or {}).get("alt", 0) or 0
    alt_gap = alt_home - alt_away

    out_rows.append({"resid": resid, "inj_diff": inj_diff, "rest_diff": rest_diff,
                     "b2b_away": b2b_away, "b2b_home": b2b_home, "alt_gap": alt_gap})

print(f"walk-forward 场次: {len(out_rows)}")


def corr(pairs):
    pairs = [(x, y) for x, y in pairs if x is not None and y is not None]
    n = len(pairs)
    if n < 5:
        return f"n={n} 样本不足"
    xs = [x for x, _ in pairs]
    ys = [y for _, y in pairs]
    mx, my = statistics.mean(xs), statistics.mean(ys)
    cov = sum((x - mx) * (y - my) for x, y in pairs)
    sx = math.sqrt(sum((x - mx) ** 2 for x in xs))
    sy = math.sqrt(sum((y - my) ** 2 for y in ys))
    r = cov / (sx * sy) if sx and sy else 0.0
    slope = cov / (sx ** 2) if sx else 0.0
    se = math.sqrt((sy ** 2 - slope ** 2 * sx ** 2) / max(n - 2, 1) / sx ** 2) if sx else 0.0
    t = slope / se if se else 0.0
    return f"n={n}  r={r:+.2f}  斜率={slope:+.3f}分/单位  t≈{t:+.1f}"


print(f"\n残差均值: {statistics.mean(r['resid'] for r in out_rows):+.2f} 分"
      f"（负 = 模型预测偏高）")
print(f"伤病负载差  → 残差: {corr([(r['inj_diff'], r['resid']) for r in out_rows])}")
print(f"休息天数差  → 残差: {corr([(r['rest_diff'], r['resid']) for r in out_rows])}")
print(f"海拔差      → 残差: {corr([(r['alt_gap'], r['resid']) for r in out_rows])}")

for flag, label in (("b2b_home", "主队背靠背"), ("b2b_away", "客队背靠背")):
    g1 = [r["resid"] for r in out_rows if r[flag]]
    g0 = [r["resid"] for r in out_rows if not r[flag]]
    if g1:
        print(f"{label}: n={len(g1)}  残差均值 {statistics.mean(g1):+.2f} 分"
              f"（非背靠背 {statistics.mean(g0):+.2f}, n={len(g0)}）")

inj_pairs = [(r["inj_diff"], r["resid"]) for r in out_rows if r["inj_diff"] is not None]
groups = (("主队多缺≥2人当量", [(x, y) for x, y in inj_pairs if x >= 2]),
          ("主队多缺<2人", [(x, y) for x, y in inj_pairs if 0 < x < 2]),
          ("两队相当", [(x, y) for x, y in inj_pairs if x == 0]),
          ("客队多缺", [(x, y) for x, y in inj_pairs if x < 0]))
for label, grp in groups:
    if grp:
        print(f"  {label}: n={len(grp)}  残差均值 "
              f"{statistics.mean(y for _, y in grp):+.2f} 分")
