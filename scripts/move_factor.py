# -*- coding: utf-8 -*-
"""盘口移动因子检验：开盘→当前的线移动是否解释模型残差 / 是否可下注。

用法（仓库根目录）：python -X utf8 scripts/move_factor.py

样本：有盘口且已完赛的比赛（与 backtest.py ② 相同口径，走盘剔除）。
特征（主队视角，净胜分空间）：
  move_home = 当前市场净胜 - 开盘市场净胜（正 = 市场向主队移动）
  move_total = 当前总分线 - 开盘总分线
检验：
  ① corr(move_home, 残差) —— 移动是否包含模型不知道的信息
  ② corr(move_home, 实际净胜 - 开盘净胜) —— 顺势 vs 反向（开盘后市场对不对）
  ③ 分组对照与「跟移动」下注模拟（|move|>=1.5 押移动方向，当前赔率）
"""
import math
import sqlite3
import statistics
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

con = sqlite3.connect("nba.sqlite")
con.row_factory = sqlite3.Row

SEASON_START = "2026-10-20T00:00:00+00:00"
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
    pf, pa, margins = {}, {}, []
    for r in rows:
        sh, sa = float(r["sh"]), float(r["sa"])
        pf.setdefault(r["home"], []).append(sh)
        pa.setdefault(r["home"], []).append(sa)
        pf.setdefault(r["away"], []).append(sa)
        pa.setdefault(r["away"], []).append(sh)
        margins.append(sh - sa)
    if len(rows) < 10:
        return None
    import statistics as st
    lg_att = st.mean(v for t in pf for v in pf[t])
    lg_def = st.mean(v for t in pa for v in pa[t])
    att, dfn, ng = {}, {}, {}
    for t, vals in pf.items():
        n = len(vals)
        w = n / (n + shrink)
        att[t] = st.mean(vals) * w + lg_att * (1 - w)
        dfn[t] = st.mean(pa[t]) * w + lg_def * (1 - w)
        ng[t] = n
    hca = st.mean(margins)
    res = []
    for r in rows:
        sh, sa = float(r["sh"]), float(r["sa"])
        pmh = (att[r["home"]] + dfn[r["away"]]) / 2 + hca / 2
        pma = (att[r["away"]] + dfn[r["home"]]) / 2 - hca / 2
        res.append((sh - sa) - (pmh - pma))
    sd_m = max(st.pstdev(res) if len(res) >= 30 else 0.0, 9.0)
    out = (att, dfn, ng, hca, sd_m)
    _cache[key] = out
    return out


def predict(row):
    f = fit(row["tipoff_utc"])
    if f is None:
        return None
    att, dfn, ng, hca, sd_m = f
    if ng.get(row["home"], 0) < 6 or ng.get(row["away"], 0) < 6:
        return None
    sh_ = (att[row["home"]] + dfn[row["away"]]) / 2 + hca / 2
    sa_ = (att[row["away"]] + dfn[row["home"]]) / 2 - hca / 2
    return {"margin": sh_ - sa_, "sd_m": sd_m}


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
    return f"n={n}  r={r:+.2f}  斜率={slope:+.3f}  t≈{t:+.1f}"


games = con.execute(
    """SELECT g.game_id, g.tipoff_utc, g.home, g.away,
              r.score_home sh, r.score_away sa
       FROM results r JOIN games g ON g.game_id = r.game_id
       WHERE g.tipoff_utc >= ? ORDER BY g.tipoff_utc""", (SEASON_START,)).fetchall()

rows_out = []
for g in games:
    q = con.execute(
        """SELECT * FROM market_quotes WHERE game_id=? AND fetched_at < ?
           ORDER BY fetched_at DESC LIMIT 1""", (g["game_id"], g["tipoff_utc"])).fetchone()
    if not q or q["spread_line"] is None or q["total_line"] is None:
        continue
    if q["open_spread_line"] is None and not (q.get("move_log") if "move_log" in q.keys() else False):
        pass
    p = predict(g)
    if not p:
        continue
    sh, sa = float(g["sh"]), float(g["sa"])
    margin_a, total_a = sh - sa, sh + sa
    if margin_a + q["spread_line"] == 0:
        continue
    cur_home_m = -q["spread_line"]
    open_sp = q["open_spread_line"]
    open_tot = q["open_total_line"]
    if open_sp is None:
        continue                              # 无开盘参考则无法定义移动
    open_home_m = -open_sp
    rows_out.append({
        "move_home": cur_home_m - open_home_m,
        "move_total": (q["total_line"] - open_tot) if open_tot is not None else None,
        "resid_m": margin_a - p["margin"],
        "vs_open": margin_a - open_home_m,    # 实际 - 开盘（收盘线是否比开盘更接近事实）
        "cur_home_m": cur_home_m, "open_home_m": open_home_m,
        "spread_home_odds": q["spread_home_odds"] or 1.9,
        "spread_away_odds": q["spread_away_odds"] or 1.9,
        "won_home_cover": margin_a + q["spread_line"] > 0,
        "home": g["home"], "away": g["away"], "tip": g["tipoff_utc"][:16],
    })

print(f"样本（有开盘参考且已完赛）: {len(rows_out)} 场")
print(f"\n① 移动是否解释模型残差（残差 = 实际 - 模型，正 = 模型低估主队）:")
print(f"  移动(向主) → 模型残差: {corr([(r['move_home'], r['resid_m']) for r in rows_out])}")
print(f"② 收盘线是否比开盘更接近事实:")
print(f"  移动(向主) → 实际-开盘: {corr([(r['move_home'], r['vs_open']) for r in rows_out])}")
print(f"  （斜率为正且显著 = 市场移动方向对；负 = 移动过度反应可反向）")

print("\n③ 分组对照（主队视角净胜分空间）:")
groups = (("向主移动 ≥1.5", lambda r: r["move_home"] >= 1.5),
          ("移动 <1.5", lambda r: -1.5 < r["move_home"] < 1.5),
          ("向客移动 ≥1.5", lambda r: r["move_home"] <= -1.5))
for label, fn in groups:
    grp = [r for r in rows_out if fn(r)]
    if grp:
        print(f"  {label}: n={len(grp)}  模型残差均值 {statistics.mean(r['resid_m'] for r in grp):+.2f}"
              f"  实际-开盘 {statistics.mean(r['vs_open'] for r in grp):+.2f}")

print("\n④ 「跟移动」下注模拟（|移动|≥1.5 时押移动方向，当前赔率，平注 1u）:")
roi_b, n_b = 0.0, 0
for r in rows_out:
    if abs(r["move_home"]) < 1.5:
        continue
    bet_home = r["move_home"] > 0
    o = r["spread_home_odds"] if bet_home else r["spread_away_odds"]
    won = r["won_home_cover"] if bet_home else not r["won_home_cover"]
    roi_b += (o - 1) if won else -1.0
    n_b += 1
if n_b:
    print(f"    n={n_b}  ROI {roi_b / n_b:+.1%}")
roi_f, n_f = 0.0, 0
for r in rows_out:
    if abs(r["move_home"]) < 1.5:
        continue
    bet_home = r["move_home"] <= 0
    o = r["spread_home_odds"] if bet_home else r["spread_away_odds"]
    won = r["won_home_cover"] if bet_home else not r["won_home_cover"]
    roi_f += (o - 1) if won else -1.0
    n_f += 1
if n_f:
    print(f"    反向: n={n_f}  ROI {roi_f / n_f:+.1%}")
