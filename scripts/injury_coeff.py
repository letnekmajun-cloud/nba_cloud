# -*- coding: utf-8 -*-
"""伤病量化系数估算：加权缺阵得分差 → 模型让分/总分残差 的回归。

负载定义：缺阵权重 = 1 - 官方状态先验出战概率（Out 1.0 / Doubtful 0.9 /
Questionable 0.5 / Probable 0.1 / Available 0），乘以该球员赛季场均得分
（player_games，>=3 场才有个人均值，否则按替补默认 2.0 分）；剔除 G League。
value_diff = 主队缺阵得分 - 客队缺阵得分；回归残差 = 实际净胜分 - 模型预测净胜分。"""
import json
import math
import sqlite3
import statistics
import sys
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

con = sqlite3.connect("nba.sqlite")
con.row_factory = sqlite3.Row
ACON = sqlite3.connect("analysis.sqlite")
ACON.row_factory = sqlite3.Row

SEASON_START = "2026-10-20T00:00:00+00:00"
LOSS_W = {"Out": 1.0, "Doubtful": 0.9, "Questionable": 0.5,
          "Probable": 0.1, "Available": 0.0}
BENCH_DEFAULT = 2.0
MIN_GAMES_FOR_AVG = 3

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


# 球员赛季场均分（常规赛）
ppg = {}
for r in con.execute(
        """SELECT pg.player, pg.team, AVG(pg.points) ap, COUNT(*) n
           FROM player_games pg JOIN games g ON g.game_id = pg.game_id
           WHERE pg.points IS NOT NULL AND g.tipoff_utc >= ?
           GROUP BY pg.player, pg.team""", (SEASON_START,)):
    if r["n"] >= MIN_GAMES_FOR_AVG:
        ppg[(r["player"], r["team"])] = r["ap"]


def team_full(tri):
    r = con.execute("SELECT full_name FROM teams WHERE tricode=?", (tri,)).fetchone()
    return r["full_name"] if r else None


def missing_points(team_tri, game_et_date, tipoff_iso):
    """该队该场的加权缺阵得分（最新一期报告）。"""
    full = team_full(team_tri)
    if not full:
        return None
    rows = con.execute(
        """SELECT report_ts, player, status, reason FROM injury_reports
           WHERE game_date = ? AND team = ? AND report_ts < ?
           ORDER BY report_ts DESC LIMIT 100""", (game_et_date, full, tipoff_iso)).fetchall()
    if not rows:
        return None
    latest = max(r["report_ts"] for r in rows)
    pts = 0.0
    for r in rows:
        if r["report_ts"] != latest:
            continue
        w = LOSS_W.get(r["status"] or "", 0.0)
        if w <= 0:
            continue
        if r["reason"] and "G League" in r["reason"]:
            continue
        ppg_v = ppg.get((r["player"], team_tri), BENCH_DEFAULT)
        pts += w * ppg_v
    return pts


games = con.execute(
    """SELECT g.game_id, g.tipoff_utc, g.home, g.away,
              r.score_home sh, r.score_away sa
       FROM results r JOIN games g ON g.game_id = r.game_id
       WHERE g.tipoff_utc >= ? ORDER BY g.tipoff_utc""", (SEASON_START,)).fetchall()

data = []
for g in games:
    f = fit(g["tipoff_utc"])
    if f is None:
        continue
    att, dfn, ng, hca, sd_m = f
    if ng.get(g["home"], 0) < 6 or ng.get(g["away"], 0) < 6:
        continue
    sh_ = (att[g["home"]] + dfn[g["away"]]) / 2 + hca / 2
    sa_ = (att[g["away"]] + dfn[g["home"]]) / 2 - hca / 2
    margin_pred, total_pred = sh_ - sa_, sh_ + sa_
    margin_act = float(g["sh"]) - float(g["sa"])
    total_act = float(g["sh"]) + float(g["sa"])

    tip = datetime.fromisoformat(g["tipoff_utc"])
    et_date = (tip - timedelta(hours=5)).strftime("%Y-%m-%d")
    mh = missing_points(g["home"], et_date, g["tipoff_utc"])
    ma = missing_points(g["away"], et_date, g["tipoff_utc"])
    if mh is None or ma is None:
        continue
    data.append({"resid_m": margin_act - margin_pred,
                 "resid_t": total_act - total_pred,
                 "value_diff": mh - ma,
                 "missing_total": mh + ma,
                 "home": g["home"], "away": g["away"]})

print(f"有伤白数据的样本: {len(data)} 场")


def corr(pairs):
    n = len(pairs)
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
    return f"n={n}  r={r:+.2f}  斜率 k={slope:+.3f}  t≈{t:+.1f}"


print(f"\n让分残差 ~ 缺阵得分差: {corr([(d['value_diff'], d['resid_m']) for d in data])}")
print(f"总分残差 ~ 双方缺阵总分: {corr([(d['missing_total'], d['resid_t']) for d in data])}")

hi = [(d["value_diff"], d["resid_m"]) for d in data if abs(d["value_diff"]) >= 20]
mid = [(d["value_diff"], d["resid_m"]) for d in data if 5 <= abs(d["value_diff"]) < 20]
lo = [(d["value_diff"], d["resid_m"]) for d in data if abs(d["value_diff"]) < 5]
for label, grp in (("|缺阵得分差|≥20", hi), ("5-20", mid), ("<5", lo)):
    if grp:
        print(f"  {label}: n={len(grp)}  残差均值 "
              f"{statistics.mean(y for _, y in grp):+.2f} 分")

# 留个口：把逐场明细写出来供接线复用
with open("scripts/injury_coeff_sample.json", "w", encoding="utf-8") as f:
    json.dump(data, f, ensure_ascii=False, indent=1)
print("\ndetail -> scripts/injury_coeff_sample.json")
