# -*- coding: utf-8 -*-
"""让分/大小分概率的校准检验：该不该把概率摊开（温度缩放）。

背景：模型对「主队胜率」明显过度集中（独立基线 sd 0.10，市场 0.21），
B 轮用 prob_temp=1.7 摊开了它。但那一路只在胜负盘上生效，而胜负盘已停用。
让分/大小分是经过 80% 市场权重融合的，概率天然贴近 0.5 —— 这是「诚实」
还是「过度保守」？用数据回答：

  1) λ 网格：P = Φ(λ·z)，找 Brier 最小的 λ
  2) 拟合 β：P = Φ(β·z) 的一维 logistic 回归，β>1 才说明该摊开
  3) z 的离散度：z 的 sd 远小于 1，说明「融合后的分歧本身就只有半个点」

用法：python scripts/prob_calib.py
"""
from __future__ import annotations

import json
import math
import os
import sqlite3
import statistics as st
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def ncdf(x: float) -> float:
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def collect(db: str, analysis_dbs: list[str]) -> list[dict]:
    data = sqlite3.connect(db)
    data.row_factory = sqlite3.Row
    res = {r["game_id"]: (r["score_home"], r["score_away"]) for r in data.execute(
        "SELECT game_id, score_home, score_away FROM results "
        "WHERE score_home IS NOT NULL")}
    quotes: dict[str, list] = {}
    for r in data.execute("""SELECT game_id, fetched_at, spread_line, total_line
                             FROM market_quotes WHERE spread_line IS NOT NULL
                             ORDER BY fetched_at"""):
        quotes.setdefault(r["game_id"], []).append(
            (r["fetched_at"], r["spread_line"], r["total_line"]))
    data.close()

    out = []
    for path in analysis_dbs:
        if not os.path.exists(path):
            continue
        c = sqlite3.connect(path)
        c.row_factory = sqlite3.Row
        for r in c.execute("SELECT game_id, as_of, machine_json FROM predictions"):
            if r["game_id"] not in res:
                continue
            j = json.loads(r["machine_json"])
            pr = j.get("prediction") or {}
            if pr.get("total_mean") is None or pr.get("margin_mean") is None:
                continue
            pick = None
            for q in quotes.get(r["game_id"], []):     # as_of 之前的最后一条盘口
                if q[0] <= r["as_of"]:
                    pick = q
            if not pick:
                continue
            sh, sa = res[r["game_id"]]
            out.append(dict(
                z_t=(pr["total_mean"] - pick[2]) / pr["total_sd"],
                over=1.0 if (sh + sa) > pick[2] else 0.0,
                z_s=(pr["margin_mean"] + pick[1]) / pr["margin_sd"],
                cover=1.0 if (sh - sa) + pick[1] > 0 else 0.0))
        c.close()
    return out


def brier(rows, zk, yk, lam):
    return st.mean((ncdf(lam * s[zk]) - s[yk]) ** 2 for s in rows)


def fit_beta(rows, zk, yk):
    """一维 logistic：P = 1/(1+exp(-βz))，牛顿法。返回 (β, 近似标准误)。"""
    b = 1.0
    for _ in range(80):
        g = h = 0.0
        for s in rows:
            z = s[zk]
            p = 1 / (1 + math.exp(-b * z)) if abs(b * z) < 500 else 0.0
            g += (s[yk] - p) * z
            h += p * (1 - p) * z * z
        if h <= 1e-12:
            break
        step = g / h
        b += step
        if abs(step) < 1e-6:
            break
    h = sum((lambda p: p * (1 - p))(1 / (1 + math.exp(-b * s[zk]))) * s[zk] ** 2
            for s in rows) if not any(abs(b * s[zk]) >= 500 for s in rows) else 0.0
    return b, (1 / math.sqrt(h) if h > 0 else float("nan"))


def main() -> None:
    db = os.getenv("NBA_DATA_DB", "nba.sqlite")
    dbs = [os.getenv("NBA_ANALYSIS_DB", "analysis.sqlite"),
           os.getenv("NBA_ANALYSIS_DB_B", "analysis_b.sqlite")]
    rows = collect(db, dbs)
    if not rows:
        print("没有可检验的已结算预测（需要 results + as_of 前的盘口）")
        return
    print(f"样本 {len(rows)} 场\n")

    print(f"{'λ':>6}{'大小分 Brier':>14}{'让分 Brier':>13}")
    for lam in (0.6, 0.8, 1.0, 1.2, 1.4, 1.6, 1.8, 2.0):
        print(f"{lam:>6.1f}{brier(rows, 'z_t', 'over', lam):>14.4f}"
              f"{brier(rows, 'z_s', 'cover', lam):>13.4f}")

    print()
    verdict = []
    for name, zk, yk in (("大小分", "z_t", "over"), ("让分", "z_s", "cover")):
        b, se = fit_beta(rows, zk, yk)
        z_sd = st.pstdev([s[zk] for s in rows])
        verdict.append(b > 1 and b - se > 1)
        print(f"{name}: β={b:+.3f}（±{se:.3f}）  z 的 sd={z_sd:.3f}  "
              f"{'该摊开' if b - se > 1 else '不该摊开'}")

    print("\n判读：λ>1 的 Brier 若单调变差，说明融合后的概率已经够极端了；")
    print("      z 的 sd≈0.1 意味着「融合分歧只有半个点」，P≈0.52 是诚实的。")
    if not any(verdict):
        print("结论：不要把温度缩放到让分/大小分上——数据不支持。")


if __name__ == "__main__":
    main()
