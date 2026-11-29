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


def load(db: str, since: str | None) -> dict[str, dict]:
    """game_id -> {pred, sh, sa, spread_line, total_line}"""
    if not os.path.exists(db):
        return {}
    con = sqlite3.connect(db)
    con.row_factory = sqlite3.Row
    rows = con.execute("SELECT game_id, as_of, machine_json FROM predictions").fetchall()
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


def arm_metrics(preds: dict, res: dict) -> dict:
    bs, maes, divs = [], [], []
    for gid, p in preds.items():
        if gid not in res:
            continue
        sh, sa = res[gid]
        j = p["j"]
        # 融合后概率
        ph = (j.get("prediction") or {}).get("home_win_prob")
        if ph is None:
            continue
        bs.append((ph, 1 if sh > sa else 0))
        # 让分：融合后主队净胜 vs 实际
        pm = (j.get("prediction") or {}).get("spread_mean")
        if pm is not None:
            maes.append(abs(pm - (sh - sa)))
        # 独立性：独立基线 vs 市场线
        ind = (j.get("baseline") or {}).get("spread_mean")
        mk = (j.get("market") or {}).get("spread_line")
        if ind is not None and mk is not None:
            divs.append(abs(ind - (-mk)))
    return {
        "n": len(bs),
        "brier": brier([x[0] for x in bs], [x[1] for x in bs]) if bs else None,
        "margin_mae": st.mean(maes) if maes else None,
        "divergence": st.mean(divs) if divs else None,
    }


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
              f"（B 轮首跑于 07:00，需两轮都覆盖同一场比赛）")
        return

    a = arm_metrics({g: A[g] for g in common}, res)
    b = arm_metrics({g: B[g] for g in common}, res)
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
    print("\n判读：Brier/MAE 越低越好。B 优于 A 需差值持续为负且样本 ≥30 场。")


if __name__ == "__main__":
    main()
