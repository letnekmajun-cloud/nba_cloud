# -*- coding: utf-8 -*-
"""回合效率 vs 原始场均得分：样本外配对检验。

【实验已关闭 2026-12-14】本脚本保留作复核/留档，不再接入周报。
  t 值随样本增长单调衰减：-1.465(144) → -1.254(153) → -0.943(190) → -0.77(222)
  末次（222 场）：让分 11.50 vs 11.32（t=-0.77），总分 14.96 vs 15.12（t=+0.25）
  四次采样一致往 0 收敛 → 判定为小样本假象，不等待 600 场。
线上 B 轮 A/B 已改用 EfficiencyBaseline（同一条假设的实盘对照），独立观察。

背景（2026-11-29 首次运行，144 场可比较样本）：
  让分 |误差| 11.41 vs 11.85（效率更好 0.44 分，t=-1.47，不显著）
  总分 |误差| 15.67 vs 15.44（效率更差 0.24 分，t=+0.35，不显著）
结论：方向性略优但未达显著，**未接入**。样本到 ~600 场后重跑，
若让分 t < -1.96 再考虑替换 PowerRatingsBaseline 的进攻一侧。

用法：python scripts/pace_check.py [--since 2026-10-20] [--shrink 6.0]
依赖：team_stats 表（collector.py teamstats 采集）
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import statistics as st
import sys
from collections import defaultdict

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def possessions(r, side: str) -> float:
    """POSS = FGA + 0.44*FTA - OREB + TOV"""
    if side == "h":
        return r["hfga"] + 0.44 * r["hfta"] - r["horeb"] + r["htov"]
    return r["afga"] + 0.44 * r["afta"] - r["aoreb"] + r["atov"]


HISTORY = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                       "pace_check_history.csv")
HIST_HEADER = ("date,n,mae_margin_raw,mae_margin_eff,mae_total_raw,"
               "mae_total_eff,t_margin\n")


def _record(n, am, bm, at, bt, t1) -> None:
    """追加一行历史（同日重复运行时覆盖当天那行，保持每周一条趋势）。"""
    from datetime import datetime
    day = datetime.now().strftime("%Y-%m-%d")
    rows = []
    if os.path.exists(HISTORY):
        with open(HISTORY, encoding="utf-8") as f:
            lines = f.read().splitlines()
        rows = [x for x in lines[1:] if x.strip() and not x.startswith(day + ",")]
    else:
        lines = [HIST_HEADER.rstrip()]
    rows.append(f"{day},{n},{am:.3f},{bm:.3f},{at:.3f},{bt:.3f},{t1:+.3f}")
    with open(HISTORY, "w", encoding="utf-8", newline="\n") as f:
        f.write(HIST_HEADER + "\n".join(rows) + "\n")


def _markdown(n, k, am, bm, at, bt, t1, t2, verdict) -> str:
    out = ["", "## 回合效率 vs 原始得分（每周复检）", "",
           f"样本 {n} 场（walk-forward，收缩 k={k}）", "",
           "| 方法 | 让分 MAE | 总分 MAE |", "|---|---|---|",
           f"| A 原始得分（现状） | {am:.2f} | {at:.2f} |",
           f"| B 回合效率 | {bm:.2f} | {bt:.2f} |", "",
           f"配对检验：让分 t={t1:+.2f}，总分 t={t2:+.2f}；"
           f"判据 t < -1.96 => **{verdict}**", ""]
    # 趋势：最近若干次
    if os.path.exists(HISTORY):
        with open(HISTORY, encoding="utf-8") as f:
            lines = [x for x in f.read().splitlines()[1:] if x.strip()]
        if len(lines) > 1:
            out += ["历史趋势（按时间正序，最近 8 次）：", "",
                    "| 日期 | 样本 | 让分 A | 让分 B | t |", "|---|---|---|---|---|"]
            for x in sorted(lines, key=lambda r: r.split(",")[0])[-8:]:
                c = x.split(",")
                if len(c) >= 7:
                    out.append(f"| {c[0]} | {c[1]} | {c[2]} | {c[3]} | {c[6]} |")
            out.append("")
    return "\n".join(out)


def main() -> None:
    # 周报通过 cmd 管道调用本脚本，Windows 控制台默认 GBK：遇到无法编码的字符
    # 直接抛 UnicodeEncodeError 会把整段周报打断。这里降级替换，永不崩溃。
    try:
        sys.stdout.reconfigure(errors="replace")
    except (AttributeError, ValueError):
        pass

    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="nba.sqlite")
    ap.add_argument("--since", default="2026-10-20")
    ap.add_argument("--shrink", type=float, default=6.0)
    ap.add_argument("--min-games", type=int, default=8)
    ap.add_argument("--record", action="store_true",
                    help="把本次结果追加到 pace_check_history.csv（周报用）")
    ap.add_argument("--md", action="store_true", help="输出 Markdown（周报用）")
    ap.add_argument("--md-out", default=None,
                    help="把 Markdown 写入该文件（UTF-8）。周报用这个，"
                         "避免 Windows 管道编码不一致导致乱码")
    args = ap.parse_args()

    con = sqlite3.connect(args.db)
    con.row_factory = sqlite3.Row
    rows = con.execute(
        """SELECT g.game_id, g.home, g.away, g.tipoff_utc,
                  r.score_home, r.score_away,
                  th.fga hfga, th.fta hfta, th.off_reb horeb, th.turnovers htov,
                  ta.fga afga, ta.fta afta, ta.off_reb aoreb, ta.turnovers atov
           FROM games g
           JOIN results r ON r.game_id = g.game_id
           JOIN team_stats th ON th.game_id = g.game_id AND th.team = g.home
           JOIN team_stats ta ON ta.game_id = g.game_id AND ta.team = g.away
           WHERE r.score_home IS NOT NULL AND g.tipoff_utc >= ?
           ORDER BY g.tipoff_utc""", (args.since,)).fetchall()
    if not rows:
        print("没有可用的 team_stats：先跑 python collector.py teamstats --results-days 90")
        return

    hist: dict[str, list] = defaultdict(list)
    d_abs, d_sq, d_sq_t = [], [], []
    errA, errB, errTA, errTB = [], [], [], []
    k = args.shrink

    for g in rows:
        h, a = g["home"], g["away"]
        if len(hist[h]) >= args.min_games and len(hist[a]) >= args.min_games:
            allp = [x[0] for t in hist for x in hist[t]]
            allo = [x[1] for t in hist for x in hist[t]]
            alls = [x[2] for t in hist for x in hist[t]]
            lg_p, lg_o = st.mean(allp), st.mean(allo)
            lg_ortg = 100 * sum(allp) / sum(alls)
            lg_drtg = 100 * sum(allo) / sum(alls)
            marg = [x[0] - x[1] for t in hist for x in hist[t]]
            hca = st.mean(marg) if len(marg) >= 10 else 2.5

            att, dfn, ortg, drtg, pace = {}, {}, {}, {}, {}
            for t in (h, a):
                n = len(hist[t])
                w = n / (n + k)
                att[t] = st.mean(x[0] for x in hist[t]) * w + lg_p * (1 - w)
                dfn[t] = st.mean(x[1] for x in hist[t]) * w + lg_o * (1 - w)
                ortg[t] = (100 * sum(x[0] for x in hist[t]) / sum(x[2] for x in hist[t])
                           * w + lg_ortg * (1 - w))
                drtg[t] = (100 * sum(x[1] for x in hist[t]) / sum(x[2] for x in hist[t])
                           * w + lg_drtg * (1 - w))
                pace[t] = st.mean(x[2] for x in hist[t])

            shA = (att[h] + dfn[a]) / 2 + hca / 2
            saA = (att[a] + dfn[h]) / 2 - hca / 2
            P = (pace[h] + pace[a]) / 2
            shB = P * (ortg[h] * drtg[a] / lg_ortg) / 100 + hca / 2
            saB = P * (ortg[a] * drtg[h] / lg_ortg) / 100 - hca / 2

            am, at = g["score_home"] - g["score_away"], g["score_home"] + g["score_away"]
            eA, eB = (shA - saA) - am, (shB - saB) - am
            eAt, eBt = (shA + saA) - at, (shB + saB) - at
            errA.append(abs(eA))
            errB.append(abs(eB))
            errTA.append(abs(eAt))
            errTB.append(abs(eBt))
            d_abs.append(abs(eB) - abs(eA))
            d_sq.append(eB * eB - eA * eA)
            d_sq_t.append(eBt * eBt - eAt * eAt)

        hist[h].append((g["score_home"], g["score_away"], max(possessions(g, "h"), 1.0)))
        hist[a].append((g["score_away"], g["score_home"], max(possessions(g, "a"), 1.0)))

    n = len(errA)
    if n == 0:
        print("样本不足（需要每队至少 %d 场历史）" % args.min_games)
        return

    def tstat(d):
        m, sd = st.mean(d), st.pstdev(d)
        se = sd / n ** 0.5
        return m, se, (m / se if se else 0.0)

    m1, se1, t1 = tstat(d_abs)
    m2, se2, t2 = tstat(d_sq_t)
    verdict = "显著，可考虑接入" if t1 < -1.96 else "未显著，继续观察"

    if args.record:
        _record(n, st.mean(errA), st.mean(errB), st.mean(errTA), st.mean(errTB), t1)

    if args.md_out:
        body = _markdown(n, k, st.mean(errA), st.mean(errB), st.mean(errTA),
                         st.mean(errTB), t1, t2, verdict)
        with open(args.md_out, "w", encoding="utf-8", newline="\n") as f:
            f.write(body + "\n")
        print(f"markdown -> {args.md_out} (n={n}, t={t1:+.2f})")
        return

    if args.md:
        print(_markdown(n, k, st.mean(errA), st.mean(errB), st.mean(errTA),
                        st.mean(errTB), t1, t2, verdict))
        return

    print(f"样本 {n} 场（walk-forward，同收缩框架 k={k}）\n")
    print(f"{'方法':<24}{'让分MAE':>10}{'总分MAE':>10}")
    print(f"{'A 原始得分(现状)':<24}{st.mean(errA):>10.2f}{st.mean(errTA):>10.2f}")
    print(f"{'B 回合效率':<24}{st.mean(errB):>10.2f}{st.mean(errTB):>10.2f}")
    print(f"\n配对检验（正数 = 效率更差）")
    print(f"  让分 |误差| 差 {m1:+.3f}  标准误 {se1:.3f}  t={t1:+.2f}")
    print(f"  总分 MSE 差    {m2:+.3f}  标准误 {se2:.3f}  t={t2:+.2f}")
    print(f"\n判定：需让分 t < -1.96 才显著优于现状（当前 n={n}）")
    print(f"  => {verdict}")
    if args.record:
        print(f"  （已记录到 {HISTORY}）")


if __name__ == "__main__":
    main()
