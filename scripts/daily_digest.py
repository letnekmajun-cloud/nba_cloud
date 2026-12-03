# -*- coding: utf-8 -*-
"""把一轮分析的机器档压缩成可推送的日报摘要。

完整报告有 20-30 KB，微信/Telegram 都发不进去；这里只保留每场的关键判断：
对阵、最终胜率（含模型/市场对照）、净胜、总分、是否下注。

用法：
  python scripts/daily_digest.py --results results.jsonl --label "A 轮" [--max-chars 900]
从 nba.sqlite 取队名（机器档里只有 game_id）。
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def load_games(db: str) -> dict:
    con = sqlite3.connect(db)
    con.row_factory = sqlite3.Row
    out = {}
    for r in con.execute("SELECT game_id, home, away, tipoff_utc FROM games"):
        out[r["game_id"]] = dict(r)
    # 盘口：机器档里不存市场，从采集库补（取每条 game 的最后一次报价）
    for r in con.execute("""SELECT game_id, home_odds, away_odds
                            FROM market_quotes WHERE home_odds IS NOT NULL
                            ORDER BY fetched_at"""):
        if r["game_id"] in out:
            out[r["game_id"]]["home_odds"] = r["home_odds"]
            out[r["game_id"]]["away_odds"] = r["away_odds"]
    con.close()
    return out


def zh(tri: str) -> str:
    try:
        from nba_data.teams import TEAMS
        return TEAMS.get(tri, {}).get("zh") or tri
    except Exception:
        return tri


def digest(results: str, db: str, label: str, since: str | None,
           max_chars: int) -> str:
    games = load_games(db)
    rows = []
    with open(results, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if since and str(r.get("as_of", ""))[:10] < since:
                continue
            rows.append(r)

    if not rows:
        return f"{label}：今日无预测"

    # 同一场可能被多次分析（重跑），保留最后一次
    latest: dict[str, dict] = {}
    for r in rows:
        latest[r.get("game_id")] = r
    rows = list(latest.values())

    lines = [f"{label} · 共 {len(rows)} 场"]
    bets_all = []
    for r in rows:
        g = games.get(r.get("game_id"), {})
        home = zh(g.get("home", "?"))
        away = zh(g.get("away", "?"))
        pr = r.get("prediction") or {}
        ba = r.get("baseline") or {}
        p = pr.get("home_win_prob")
        bp = ba.get("home_win_prob")
        mp = None
        if g.get("home_odds") and g.get("away_odds"):
            ih, ia = 1 / g["home_odds"], 1 / g["away_odds"]
            mp = ih / (ih + ia)
        seg = [f"{away}@{home}"]
        if p is not None:
            seg.append(f"主胜{p:.0%}")
        if bp is not None and mp is not None:
            seg.append(f"模型{bp:.0%}/市场{mp:.0%}")
        if pr.get("margin_mean") is not None:
            seg.append(f"净{pr['margin_mean']:+.0f}")
        if pr.get("total_mean") is not None:
            seg.append(f"总{pr['total_mean']:.0f}")
        bets = r.get("bets") or []
        if bets:
            seg.append("下注" + "、".join(_bet_text(b) for b in bets))
            bets_all.extend(bets)
        lines.append("· " + " | ".join(seg))

    text = "\n".join(lines)
    if len(text) > max_chars:
        text = text[: max_chars - 20].rstrip() + f"\n…（已截断，共 {len(rows)} 场）"
    if bets_all:
        text += f"\n合计下注 {len(bets_all)} 条"
    return text


_MARKET = {"spread": "让分", "total": "大小", "moneyline": "独赢"}
_SIDE = {"home": "主", "away": "客", "over": "大", "under": "小"}


def _bet_text(b: dict) -> str:
    m = _MARKET.get(b.get("market"), b.get("market", "?"))
    s = _SIDE.get(b.get("pick"), b.get("pick", "?"))
    odds = b.get("odds")
    return f"{m}{s}" + (f"@{odds:g}" if odds else "")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--results", default="results.jsonl")
    ap.add_argument("--db", default="nba.sqlite")
    ap.add_argument("--label", default="预测")
    ap.add_argument("--since", default=None, help="只取 as_of >= 该日期（YYYY-MM-DD）")
    ap.add_argument("--max-chars", type=int, default=900)
    args = ap.parse_args()

    if not os.path.exists(args.results):
        print(f"{args.label}：无结果文件", file=sys.stderr)
        raise SystemExit(1)
    print(digest(args.results, args.db, args.label, args.since, args.max_chars))


if __name__ == "__main__":
    main()
