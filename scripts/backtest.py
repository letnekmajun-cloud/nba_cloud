# -*- coding: utf-8 -*-
"""PowerRatings walk-forward 回测：模型校准 + 融合权重/门槛搜索。

用法（仓库根目录）：
  python -X utf8 scripts/backtest.py

① 纯模型校准：全赛季已完赛比赛逐日 walk-forward（拟合只用 tipoff < as_of，
   忽略 first_seen——回填数据按事实时间回溯），输出 Brier/MAE/偏差与胜率校准分桶，
   并对 shrink 参数做敏感性扫描。
② 融合权重 / 下注门槛搜索：有盘口且已完赛的比赛上，按 w（模型权重）× 门槛
   模拟价值注平注 ROI，并输出各市场 Brier 对比（模型 vs 市场 vs 融合）。

结论（2026-11-09 首跑）：模型胜率校准良好但与市场分歧处无信息优势；
权重定 0.30/0.70、停用独赢价值注、Kelly 减半。数据积累后重跑复核。
"""
import math
import sqlite3
import statistics
from collections import defaultdict
from datetime import datetime, timedelta

con = sqlite3.connect("nba.sqlite")
con.row_factory = sqlite3.Row

SEASON_START = "2026-10-20T00:00:00+00:00"
LOOKBACK_DAYS = 75


def norm_cdf(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def logit(p):
    p = min(max(p, 1e-6), 1 - 1e-6)
    return math.log(p / (1 - p))


def sigmoid(x):
    return 1 / (1 + math.exp(-x))


def devig(oa, ob):
    ia, ib = 1.0 / oa, 1.0 / ob
    return ia / (ia + ib), ib / (ia + ib)


_cache = {}


def fit(as_of_iso, shrink):
    key = (as_of_iso[:13], shrink)
    if key in _cache:
        return _cache[key]
    since = (datetime.fromisoformat(as_of_iso) - timedelta(days=LOOKBACK_DAYS)) \
        .strftime("%Y-%m-%dT%H:%M:%S+00:00")
    rows = con.execute(
        """SELECT g.home, g.away, r.score_home sh, r.score_away sa
           FROM results r JOIN games g ON g.game_id = r.game_id
           WHERE g.tipoff_utc >= ? AND g.tipoff_utc < ?""",
        (SEASON_START, as_of_iso)).fetchall()
    if not rows:
        return None
    pf, pa, margins = defaultdict(list), defaultdict(list), []
    for r in rows:
        sh, sa = float(r["sh"]), float(r["sa"])
        pf[r["home"]].append(sh)
        pa[r["home"]].append(sa)
        pf[r["away"]].append(sa)
        pa[r["away"]].append(sh)
        margins.append(sh - sa)
    lg_att = statistics.mean(v for t in pf for v in pf[t])
    lg_def = statistics.mean(v for t in pa for v in pa[t])
    att, dfn, ng = {}, {}, {}
    for t, vals in pf.items():
        n = len(vals)
        w = n / (n + shrink)
        att[t] = statistics.mean(vals) * w + lg_att * (1 - w)
        dfn[t] = statistics.mean(pa[t]) * w + lg_def * (1 - w)
        ng[t] = n
    hca = statistics.mean(margins) if len(margins) >= 10 else 2.5
    res_m, res_t = [], []
    for r in rows:
        sh, sa = float(r["sh"]), float(r["sa"])
        pmh = (att[r["home"]] + dfn[r["away"]]) / 2 + hca / 2
        pma = (att[r["away"]] + dfn[r["home"]]) / 2 - hca / 2
        res_m.append((sh - sa) - (pmh - pma))
        res_t.append((sh + sa) - (pmh + pma))
    sd_m = max(statistics.pstdev(res_m) if len(res_m) >= 30 else 0.0, 9.0)
    sd_t = max(statistics.pstdev(res_t) if len(res_t) >= 30 else 0.0, 13.0)
    out = (att, dfn, ng, hca, sd_m, sd_t)
    _cache[key] = out
    return out


def predict(row, shrink=6.0):
    f = fit(row["tipoff_utc"], shrink)
    if f is None:
        return None
    att, dfn, ng, hca, sd_m, sd_t = f
    if ng.get(row["home"], 0) < 6 or ng.get(row["away"], 0) < 6:
        return None
    sh_ = (att[row["home"]] + dfn[row["away"]]) / 2 + hca / 2
    sa_ = (att[row["away"]] + dfn[row["home"]]) / 2 - hca / 2
    margin, total = sh_ - sa_, sh_ + sa_
    p_home = min(max(norm_cdf(margin / sd_m), 0.05), 0.95)
    return {"p_home": p_home, "margin": margin, "total": total,
            "sd_m": sd_m, "sd_t": sd_t}


games = con.execute(
    """SELECT g.game_id, g.tipoff_utc, g.home, g.away,
              r.score_home sh, r.score_away sa
       FROM results r JOIN games g ON g.game_id = r.game_id
       WHERE g.tipoff_utc >= ? ORDER BY g.tipoff_utc""", (SEASON_START,)).fetchall()

# ---------------- ① 纯模型校准（walk-forward） ----------------
print("=" * 72)
print("① 纯 PowerRatings 模型校准（walk-forward，逐场只用当时已知比分）")
for shrink in (6.0, 12.0, 20.0):
    preds = []
    for g in games:
        p = predict(g, shrink)
        if p:
            preds.append((g, p))
    n = len(preds)
    brier = sum((p["p_home"] - (g["sh"] > g["sa"])) ** 2 for g, p in preds) / n
    mae_m = sum(abs((g["sh"] - g["sa"]) - p["margin"]) for g, p in preds) / n
    bias_m = sum((g["sh"] - g["sa"]) - p["margin"] for g, p in preds) / n
    bias_t = sum((g["sh"] + g["sa"]) - p["total"] for g, p in preds) / n
    zs = [((g["sh"] - g["sa"]) - p["margin"]) / p["sd_m"] for g, p in preds]
    print(f"  shrink={shrink:>4}: n={n}  Brier={brier:.4f}  净胜MAE={mae_m:.2f}  "
          f"净胜偏差={bias_m:+.2f}  总分偏差={bias_t:+.2f}  "
          f"z均值={statistics.mean(zs):+.2f} z标准差={statistics.pstdev(zs):.2f}")

preds = [((g, p)) for g in games if (p := predict(g, 6.0))]
print("\n  校准分桶（主队胜率，shrink=6）:")
for lo, hi in ((0.50, 0.55), (0.55, 0.60), (0.60, 0.65), (0.65, 0.96)):
    bs = [(g, p) for g, p in preds if lo <= p["p_home"] < hi]
    if bs:
        w = sum(1 for g, p in bs if g["sh"] > g["sa"])
        print(f"    模型 {lo:.0%}-{hi:.0%}: n={len(bs):<3} 实际主队胜率 {w / len(bs):5.0%}")

# ---------------- ② 有盘口比赛：融合权重 / 门槛搜索 ----------------
print("\n" + "=" * 72)
print("② 融合权重 / 门槛搜索（有盘口且已完赛的比赛）")
sim = []
for g in games:
    q = con.execute(
        """SELECT * FROM market_quotes WHERE game_id=? AND fetched_at < ?
           ORDER BY fetched_at DESC LIMIT 1""", (g["game_id"], g["tipoff_utc"])).fetchone()
    if not q or q["spread_line"] is None or q["total_line"] is None \
            or not q["home_odds"] or not q["away_odds"]:
        continue
    p = predict(g, 6.0)
    if not p:
        continue
    sh, sa = float(g["sh"]), float(g["sa"])
    margin_a, total_a = sh - sa, sh + sa
    if margin_a + q["spread_line"] == 0 or total_a == q["total_line"]:
        continue                                  # 走盘剔除
    mw, aw = devig(q["home_odds"], q["away_odds"])
    so, su = ((devig(q["spread_home_odds"], q["spread_away_odds"])
               if q["spread_home_odds"] and q["spread_away_odds"] else (0.5, 0.5)))
    ov, un = ((devig(q["over_odds"], q["under_odds"])
               if q["over_odds"] and q["under_odds"] else (0.5, 0.5)))
    p_model = {"win": p["p_home"],
               "spread": min(max(norm_cdf((p["margin"] + q["spread_line"]) / p["sd_m"]), 0.02), 0.98),
               "total": min(max(norm_cdf((p["total"] - q["total_line"]) / p["sd_t"]), 0.02), 0.98)}
    p_mkt = {"win": mw, "spread": so, "total": ov}
    odds = {"win": (q["home_odds"], q["away_odds"]),
            "spread": (q["spread_home_odds"] or 1.9, q["spread_away_odds"] or 1.9),
            "total": (q["over_odds"] or 1.9, q["under_odds"] or 1.9)}
    won = {"win": sh > sa, "spread": margin_a + q["spread_line"] > 0,
           "total": total_a > q["total_line"]}
    sim.append((g, q, p_model, p_mkt, odds, won))

print(f"  有盘口样本: {len(sim)} 场")
WEIGHTS = (0.0, 0.2, 0.3, 0.45, 0.55, 0.7, 1.0)
for market in ("win", "spread", "total"):
    print(f"\n  -- {market} --")
    for w in WEIGHTS:
        rows_ = []
        for g, q, pm, pk, odds, won in sim:
            pf_ = sigmoid(w * logit(pm[market]) + (1 - w) * logit(pk[market]))
            rows_.append((pf_, pk[market], won[market], odds[market][0]))
        brier_m = sum((a - c) ** 2 for a, b, c, o in rows_) / len(rows_)
        brier_k = sum((b - c) ** 2 for a, b, c, o in rows_) / len(rows_)
        line = f"    w={w:<4}: Brier 融合 {brier_m:.4f} (市场 {brier_k:.4f})"
        for thr in (0.03, 0.05, 0.08):
            roi_b, n_b = 0.0, 0
            for a, b, c, o in rows_:
                if a - b >= thr:
                    roi_b += (o - 1) if c else -1.0
                    n_b += 1
            line += (f"  | 门槛{thr:.0%}: n={n_b} ROI {roi_b / n_b:+6.1%}"
                     if n_b else f"  | 门槛{thr:.0%}: n=0")
        print(line)

print("\n  -- 全市场合并（价值策略总模拟，按门槛） --")
for thr in (0.03, 0.05, 0.06):
    for w in (0.3, 0.45, 0.55, 0.7):
        roi_b, n_b = 0.0, 0
        for g, q, pm, pk, odds, won in sim:
            for market in ("win", "spread", "total"):
                pf_ = sigmoid(w * logit(pm[market]) + (1 - w) * logit(pk[market]))
                if pf_ - pk[market] >= thr:
                    o = odds[market][0]
                    roi_b += (o - 1) if won[market] else -1.0
                    n_b += 1
        if n_b:
            print(f"    门槛{thr:.0%} w={w:<4}: n={n_b:<3} ROI {roi_b / n_b:+6.1%}")
