# -*- coding: utf-8 -*-
"""A/B 实验对比：A 轮（老办法）vs B 轮（球员级伤停修正）。

用法：python scripts/ab_compare.py [--since 2026-12-01]
只比较两轮都有预测的同一批比赛，避免样本差异污染结论。
指标：胜率预测 Brier / 让分绝对误差 MAE / 独立性（与市场分歧幅度）。
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import statistics as st
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from nba_data.util import parse_iso, utc_iso


def _norm_ts(ts: str) -> str:
    try:
        return utc_iso(parse_iso(ts))
    except (ValueError, TypeError):
        return ts


def load(db: str, since: str | None) -> dict[str, dict]:
    """game_id -> {as_of, j}"""
    if not os.path.exists(db):
        return {}
    con = sqlite3.connect(db)
    con.row_factory = sqlite3.Row
    rows = con.execute("SELECT game_id, as_of, machine_json FROM predictions ORDER BY as_of").fetchall()
    con.close()
    out = {}
    for r in rows:
        if since and r["as_of"] < since:
            continue
        try:
            j = json.loads(r["machine_json"])
        except (ValueError, TypeError):
            continue
        out[r["game_id"]] = {"as_of": r["as_of"], "j": j}
    return out


def results(db: str) -> dict[str, tuple[float, float]]:
    con = sqlite3.connect(db)
    rows = con.execute("SELECT game_id, score_home, score_away FROM results "
                       "WHERE score_home IS NOT NULL").fetchall()
    con.close()
    return {g: (h, a) for g, h, a in rows}


def brier(ps: list[float], ys: list[int]) -> float:
    return st.mean((p - y) ** 2 for p, y in zip(ps, ys))


def _point_in_time_spread(quotes_con: sqlite3.Connection | None,
                          game_id: str, as_of: str, j: dict) -> float | None:
    if quotes_con is not None:
        row = quotes_con.execute(
            "SELECT spread_line FROM market_quotes "
            "WHERE game_id=? AND fetched_at<=? AND spread_line IS NOT NULL "
            "ORDER BY fetched_at DESC LIMIT 1",
            (game_id, _norm_ts(as_of)),
        ).fetchone()
        if row is not None and row[0] is not None:
            return float(row[0])
    mk = (j.get("market") or {}).get("spread_line")
    return float(mk) if mk is not None else None


def arm_metrics(preds: dict, res: dict,
                quotes_con: sqlite3.Connection | None = None) -> dict:
    bs, maes, divs = [], [], []
    for gid, p in preds.items():
        if gid not in res:
            continue
        sh, sa = res[gid]
        j = p["j"]
        pred = j.get("prediction") or {}
        # 融合后概率
        ph = pred.get("home_win_prob")
        if ph is None:
            continue
        bs.append((ph, 1 if sh > sa else 0))
        # 让分：融合后主队净胜 vs 实际（兼容 margin_mean 与旧 spread_mean）
        pm = pred.get("margin_mean")
        if pm is None:
            pm = pred.get("spread_mean")
        if pm is not None:
            maes.append(abs(pm - (sh - sa)))
        # 独立性：独立基线 vs 点时市场线
        ind = (j.get("baseline") or {}).get("spread_mean")
        mk = _point_in_time_spread(quotes_con, gid, p["as_of"], j)
        if ind is not None and mk is not None:
            divs.append(abs(ind - (-mk)))
    return {
        "n": len(bs),
        "brier": brier([x[0] for x in bs], [x[1] for x in bs]) if bs else None,
        "margin_mae": st.mean(maes) if maes else None,
        "divergence": st.mean(divs) if divs else None,
    }


def ledger_metrics(db: str, common_gids: set[str], since: str | None,
                   strategy: str) -> dict:
    empty = {"n": 0, "w": 0, "l": 0, "p": 0, "units": 0.0, "risked": 0.0, "roi": None}
    if not common_gids or not os.path.exists(db):
        return empty
    con = sqlite3.connect(db)
    con.row_factory = sqlite3.Row
    try:
        has_tbl = con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='bet_ledger'"
        ).fetchone()
        if not has_tbl:
            return empty
        rows = con.execute(
            "SELECT game_id, as_of, outcome, profit, stake "
            "FROM bet_ledger WHERE strategy=?",
            (strategy,),
        ).fetchall()
    finally:
        con.close()
    w = l = p = n = 0
    units = risked = 0.0
    for r in rows:
        if r["game_id"] not in common_gids:
            continue
        if since and r["as_of"] < since:
            continue
        n += 1
        if r["outcome"] == "win":
            w += 1
        elif r["outcome"] == "loss":
            l += 1
        elif r["outcome"] == "push":
            p += 1
        units += float(r["profit"] or 0.0)
        risked += float(r["stake"] or 0.0)
    roi = (units / risked) if risked else None
    return {"n": n, "w": w, "l": l, "p": p,
            "units": round(units, 4), "risked": round(risked, 4), "roi": roi}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="nba.sqlite")
    ap.add_argument("--a", default="analysis.sqlite")
    ap.add_argument("--b", default="analysis_b.sqlite")
    ap.add_argument("--since", default=None, help="只比较该时刻之后的预测（ISO）")
    args = ap.parse_args()

    res = results(args.db)
    A = load(args.a, args.since)
    B = load(args.b, args.since)
    common = sorted(set(A) & set(B))
    if not common:
        print(f"无共同样本：A {len(A)} 条，B {len(B)} 条。"
              f"（A/B 两轮同时点运行，需两轮都覆盖同一场比赛）")
        return

    quotes_con = sqlite3.connect(args.db) if os.path.exists(args.db) else None
    try:
        a = arm_metrics({g: A[g] for g in common}, res, quotes_con=quotes_con)
        b = arm_metrics({g: B[g] for g in common}, res, quotes_con=quotes_con)
    finally:
        if quotes_con is not None:
            quotes_con.close()
    print(f"共同样本 {len(common)} 场（已结算 {a['n']} 场）\n")
    print(f"{'指标':<16}{'A 轮(老)':>12}{'B 轮(新)':>12}{'差(B-A)':>12}")

    def row(name, key, lower_better=True, pct=False):
        va, vb = a[key], b[key]
        if va is None or vb is None:
            print(f"{name:<16}{'—':>12}{'—':>12}{'—':>12}")
            return
        if pct:
            print(f"{name:<16}{va:>11.2%}{vb:>12.2%}{vb - va:>+12.2%}")
        else:
            print(f"{name:<16}{va:>11.4f}{vb:>12.4f}{vb - va:>+12.4f}")

    row("胜率 Brier", "brier", pct=False)
    row("让分 MAE", "margin_mae")
    row("与市场分歧", "divergence")

    common_set = set(common)
    print("\n共同场次下注战绩对比：")
    print(f"{'策略':<18}{'A 轮(注/战绩/盈亏/ROI)':<28}{'B 轮(注/战绩/盈亏/ROI)':<28}")
    for strat, label in (("value", "价值注(value)"), ("flat_fav", "热门平注(flat_fav)")):
        la = ledger_metrics(args.a, common_set, args.since, strat)
        lb = ledger_metrics(args.b, common_set, args.since, strat)
        def _fmt(m: dict) -> str:
            if not m["n"]:
                return "0注 (暂无)"
            roi_s = f"{m['roi'] * 100:+.1f}%" if m["roi"] is not None else "—"
            return f"{m['n']}注 {m['w']}-{m['l']}-{m['p']} {m['units']:+.2f}u {roi_s}"
        print(f"{label:<18}{_fmt(la):<28}{_fmt(lb):<28}")

    print("\n判读：Brier/MAE 越低越好。B 优于 A 需差值持续为负且样本 ≥30 场。")


if __name__ == "__main__":
    main()
