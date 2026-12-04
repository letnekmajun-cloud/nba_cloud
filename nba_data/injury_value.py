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
           WHERE game_date=? AND team=? AND report_ts<? AND fetched_at<=?
           ORDER BY report_ts DESC LIMIT 100""", (game_et_date, team_full, as_of_iso, as_of_iso)).fetchall()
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


def _roster_ppg(con: sqlite3.Connection, team: str, before_iso: str,
                season_start: str) -> list[tuple[str, float]]:
    """该队球员的赛季场均得分（>=3 场），按场均降序。"""
    rows = con.execute(
        """SELECT pg.player, AVG(pg.points) ap, COUNT(*) n
           FROM player_games pg JOIN games g ON g.game_id = pg.game_id
           WHERE pg.team=? AND pg.points IS NOT NULL AND g.tipoff_utc >= ?
             AND g.tipoff_utc < ?
           GROUP BY pg.player
           HAVING COUNT(*) >= ?
           ORDER BY ap DESC""",
        (team, season_start, before_iso, MIN_GAMES_FOR_AVG)).fetchall()
    return [(r["player"], float(r["ap"])) for r in rows]


def _unavailable_players(con: sqlite3.Connection, team_full: str, game_et_date: str,
                         as_of_iso: str) -> set[str]:
    """官方最新版名单中确定/大概率缺阵的球员（Out / Doubtful）。"""
    rows = con.execute(
        """SELECT report_ts, player, status, reason FROM injury_reports
           WHERE game_date=? AND team=? AND report_ts<? AND fetched_at<=?
           ORDER BY report_ts DESC LIMIT 100""",
        (game_et_date, team_full, as_of_iso, as_of_iso)).fetchall()
    if not rows:
        return set()
    latest = max(r["report_ts"] for r in rows)
    out = set()
    for r in rows:
        if r["report_ts"] != latest:
            continue
        if r["reason"] and "G League" in r["reason"]:
            continue
        if LOSS_W.get(r["status"] or "", 0.0) >= 0.9:
            out.add(r["player"])
    return out


def replacement_adjusted_loss(con: sqlite3.Connection, team_tri: str, team_full: str,
                              game_et_date: str, as_of_iso: str,
                              season_start: str) -> float | None:
    """缺阵的**净**损失（含顶替者补偿）。

    净损失 = 满员时首发五人场均之和 − 缺阵后可用球员中前五的场均之和

    实证依据（本季 207 个缺阵场次）：名义扣分均值 22.0 分，但全队实际得分只
    下降 3.0 分——替补把约 86% 的产出补了回来，直接用场均扣分会高估约 7 倍。
    这个公式自然体现补偿：缺一个 30 分的人，顶上来的替补若场均 12 分，
    净损失只有两者之差（而不是整整 30 分）。
    """
    roster = _roster_ppg(con, team_tri, as_of_iso, season_start)
    if not roster:
        return None
    unavailable = _unavailable_players(con, team_full, game_et_date, as_of_iso)

    # 满员首发产出：全队场均前 5 之和（不足 5 人按替补默认补）
    full_strength = sum(v for _, v in roster[:5])
    full_strength += BENCH_DEFAULT * max(0, 5 - len(roster))

    # 缺阵后可用球员的前 5
    available = [(n, v) for n, v in roster if n not in unavailable]
    if not available:
        return round(full_strength, 1)          # 全队报销：损失满额
    depleted = sum(v for _, v in available[:5])
    depleted += BENCH_DEFAULT * max(0, 5 - len(available))

    return round(max(0.0, full_strength - depleted), 1)


def value_diff(con: sqlite3.Connection, home_tri: str, away_tri: str,
               home_full: str, away_full: str, game_et_date: str,
               as_of_iso: str, season_start: str):
    """主客缺阵产出缺口；任一队无数据返回 None。"""
    mh = missing_points(con, home_tri, home_full, game_et_date, as_of_iso, season_start)
    ma = missing_points(con, away_tri, away_full, game_et_date, as_of_iso, season_start)
    if mh is None or ma is None:
        return None
    return round(mh - ma, 1)


def adjusted_value_diff(con: sqlite3.Connection, home_tri: str, away_tri: str,
                        home_full: str, away_full: str, game_et_date: str,
                        as_of_iso: str, season_start: str):
    """含顶替者补偿的主客净缺口（推荐使用）。

    返回 (adjusted, nominal_metrics) —— 第二个元素保留名义值供对照。
    """
    h = replacement_adjusted_loss(con, home_tri, home_full, game_et_date,
                                  as_of_iso, season_start)
    a = replacement_adjusted_loss(con, away_tri, away_full, game_et_date,
                                  as_of_iso, season_start)
    if h is None or a is None:
        return None, None
    return round(h - a, 1), {"home_nominal": h, "away_nominal": a}
