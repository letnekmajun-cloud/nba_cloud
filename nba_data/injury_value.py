# -*- coding: utf-8 -*-
"""伤病量化：把官方伤停报告 × 球员赛季场均分 → 缺阵产出缺口（分）。

value_diff = 主队缺阵得分 − 客队缺阵得分（正 = 主队缺得更多）。
缺阵权重 = 1 − 官方状态先验出战概率；G League 下放不计；
球员赛季场均分取自 player_games（常规赛，<3 场按替补默认 2.0 分）。

状态（2026-11-09）：系数估算显示 |缺口|≥20 分的 14 场残差 -12 分（方向正确），
但样本不足以把系数写进下注路径——本模块先只做**记录**（machine_json 的
injury_value_diff 字段），系数与阈值待 n≥100 场后回测定稿。
"""
import sqlite3

LOSS_W = {"Out": 1.0, "Doubtful": 0.9, "Questionable": 0.5,
          "Probable": 0.1, "Available": 0.0}
BENCH_DEFAULT = 2.0
MIN_GAMES_FOR_AVG = 3


def _ppg(con: sqlite3.Connection, player: str, team: str, season_start: str):
    r = con.execute(
        """SELECT AVG(pg.points) ap, COUNT(*) n
           FROM player_games pg JOIN games g ON g.game_id = pg.game_id
           WHERE pg.player=? AND pg.team=? AND pg.points IS NOT NULL
             AND g.tipoff_utc >= ?""", (player, team, season_start)).fetchone()
    if r and r["n"] and r["n"] >= MIN_GAMES_FOR_AVG:
        return float(r["ap"])
    return BENCH_DEFAULT


def missing_points(con: sqlite3.Connection, team_tri: str, team_full: str,
                   game_et_date: str, as_of_iso: str, season_start: str):
    """该队该场的加权缺阵得分；无报告数据返回 None。"""
    rows = con.execute(
        """SELECT report_ts, player, status, reason FROM injury_reports
           WHERE game_date=? AND team=? AND report_ts<?
           ORDER BY report_ts DESC LIMIT 100""", (game_et_date, team_full, as_of_iso)).fetchall()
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
        pts += w * _ppg(con, r["player"], team_tri, season_start)
    return pts


def value_diff(con: sqlite3.Connection, home_tri: str, away_tri: str,
               home_full: str, away_full: str, game_et_date: str,
               as_of_iso: str, season_start: str):
    """主客缺阵产出缺口；任一队无数据返回 None。"""
    mh = missing_points(con, home_tri, home_full, game_et_date, as_of_iso, season_start)
    ma = missing_points(con, away_tri, away_full, game_et_date, as_of_iso, season_start)
    if mh is None or ma is None:
        return None
    return round(mh - ma, 1)
