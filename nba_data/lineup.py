# -*- coding: utf-8 -*-
"""推断首发名单（分析时刻的"代码判断版"）。

数据来源：player_games.starter（ESPN boxscore 的首发标记）→ 每队每球员的
历史首发率；伤停名单（官方最新版）排除不会出场的人；再按首发率排序取前 5。

诚实边界：06:32 的分析距开赛数小时，官方首发（ESPN lineups）尚未发布，
本名单是**推断版**而非官方版。赛后用同场的 player_games.starter 打分。
"""
from __future__ import annotations

import sqlite3

STARTERS = 5
MIN_APPEARANCES = 2          # 至少出场 2 场才参与首发率计算


def historical_starter_rates(con: sqlite3.Connection, team: str,
                             before_iso: str, season_start_iso: str) -> list[dict]:
    """该队球员在 before 之前的首发率（按首发率降序）。"""
    rows = con.execute(
        """SELECT pg.player,
                  COUNT(*) AS games,
                  SUM(CASE WHEN pg.starter=1 THEN 1 ELSE 0 END) AS starts
           FROM player_games pg JOIN games g ON g.game_id=pg.game_id
           WHERE pg.team=? AND g.tipoff_utc>=? AND g.tipoff_utc<?
             AND pg.starter IS NOT NULL
           GROUP BY pg.player
           HAVING COUNT(*) >= ?
           ORDER BY (1.0*SUM(CASE WHEN pg.starter=1 THEN 1 ELSE 0 END)/COUNT(*)) DESC,
                    COUNT(*) DESC""",
        (team, season_start_iso, before_iso, MIN_APPEARANCES)).fetchall()
    return [{"player": r["player"], "games": r["games"], "starts": r["starts"],
             "rate": round((r["starts"] or 0) / r["games"], 3)} for r in rows]


def projected_starters(con: sqlite3.Connection, team_tri: str, team_full: str,
                       game_et_date: str, as_of_iso: str, season_start_iso: str) -> dict:
    """推断该队首发五人。

    返回 {"team", "starters": [{"player","rate","games"}...], "unavailable": [...]}
    规则：官方最新版伤停中 Out/Doubtful 的球员排除；其余按历史首发率排序取前 5。
    """
    from nba_data.injury_value import LOSS_W

    rates = historical_starter_rates(con, team_tri, as_of_iso, season_start_iso)
    if not rates:
        return {"team": team_tri, "starters": [], "unavailable": []}

    # 官方最新版伤停：Out/Doubtful 视为不会出场（Questionable 保留在候选中）
    rows = con.execute(
        """SELECT report_ts, player, status FROM injury_reports
           WHERE game_date=? AND team=? AND report_ts<? AND fetched_at<=?
           ORDER BY report_ts DESC LIMIT 100""",
        (game_et_date, team_full, as_of_iso, as_of_iso)).fetchall()
    unavailable = set()
    if rows:
        latest = max(r["report_ts"] for r in rows)
        for r in rows:
            if r["report_ts"] != latest:
                continue
            if LOSS_W.get(r["status"] or "", 0.0) >= 0.9:   # Out / Doubtful
                unavailable.add(r["player"])

    picks = [p for p in rates if p["player"] not in unavailable][:STARTERS]
    # 附带静态档案（位置/身高）便于报告展示
    for p in picks:
        prof = player_profile(con, p["player"])
        if prof:
            p["position"] = prof.get("position")
            p["height"] = prof.get("height")
    return {"team": team_tri, "starters": picks,
            "unavailable": [p["player"] for p in rates if p["player"] in unavailable]}


def player_profile(con: sqlite3.Connection, player: str) -> dict | None:
    """球员静态档案（位置/身高/球衣号等）；未建档返回 None。"""
    r = con.execute(
        """SELECT player, team, position, height, weight, age, jersey, college,
                  experience_years, status FROM players WHERE player=?""",
        (player,)).fetchone()
    return dict(r) if r else None


def format_for_prompt(proj: dict) -> str:
    """给 A/B 的文本段落（明确标注为推断版）。"""
    if not proj["starters"]:
        return ""
    names = "、".join(f"{p['player']}（首发率 {p['rate']:.0%}）" for p in proj["starters"])
    txt = f"{proj['team']} 推断首发：{names}"
    if proj["unavailable"]:
        txt += f"；缺阵排除：{'、'.join(proj['unavailable'][:6])}"
    return txt


def score_projection(actual: list[str], projected: list[str]) -> dict:
    """赛后打分：命中数/命中率（actual = 该队实际首发）。"""
    a, p = set(actual or []), set(projected or [])
    hit = len(a & p)
    return {"hit": hit, "total": len(p), "rate": round(hit / len(p), 3) if p else None}
