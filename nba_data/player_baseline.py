# -*- coding: utf-8 -*-
"""球员级基线（B 轮实验）。

与老办法（A 轮 PowerRatingsBaseline）的差别只有一个：
用球员级数据（每 48 分钟得分 × 期望上场时间 × 官方可用性）估算伤停造成的
「名义得分损失」，再乘一个经回测标定的吸收系数 K_NET，从让分里扣掉。

为什么不是「直接用球员得分之和替换球队场均」：
样本外回测（270 场，2026-10-20 起）显示——球队场均的得分预测 MAE 10.24，
球员分钟加权 MAE 10.84，球员模型更差。球队场均已经把所有阵容信息平均进去了。
球员级数据的价值只在「今晚谁缺席」这一层，所以只用在让分修正上。

标定结果（同一样本）：
  k=0.00  总分 MAE 17.22 / 让分 MAE 12.69   ← 老办法
  k=0.20  总分 MAE 17.43 / 让分 MAE 12.56   ← 本模型
  k=1.00  总分 MAE 20.95 / 让分 MAE 14.96   ← 全额兑现，明显过度
重度伤停（名义损失 ≥8 分，n=48）让分 MAE：k=0 为 12.98，k=0.20 为 12.38。
总分不做修正（k_total=0）：两队得分此消彼长，总分近似不变。
"""
from __future__ import annotations

from datetime import datetime

from nba_llm_pipeline import Baseline, norm_cdf

from .ratings import PowerRatingsBaseline
from .store import Store
from .util import ET, season_start_iso, utc_iso

# 官方状态 -> 可用性权重
AVAIL = {"Available": 1.0, "Probable": 0.9, "Questionable": 0.5,
         "Doubtful": 0.1, "Out": 0.0}

K_NET = 0.20        # 名义损失兑现比例（回测标定）
GAME_MIN = 240.0    # 一队一场总上场分钟
MIN_PLAYER_GAMES = 3
MIN_MINUTES_SHARE = 0.25


class PlayerBaseline:
    """球队级基线 + 球员级伤停让分修正。"""

    def __init__(self, store: Store, lookback_days: int = 75, shrink: float = 6.0,
                 min_games: int = 6, k_net: float = K_NET,
                 prob_temp: float = 1.0, team_model=None):
        self.store = store
        self.k_net = k_net
        self.prob_temp = prob_temp
        # team_model 可注入：默认用原始场均得分评级（A 轮口径），
        # B 轮注入 EfficiencyBaseline（回合数×攻防效率）。
        self._team = team_model or PowerRatingsBaseline(
            store, lookback_days, shrink, min_games, prob_temp=prob_temp)
        self._cache: dict = {}
        self._full = None

    # ---------------- 球员产出 ----------------
    def _player_rates(self, as_of: datetime) -> dict:
        """(team, player) -> (每48分钟得分, 场均分钟, 出场数)。仅用 as_of 之前。"""
        key = "rates:" + as_of.strftime("%Y%m%d%H")
        if key in self._cache:
            return self._cache[key]
        lo = datetime.fromisoformat(season_start_iso(as_of))
        rows = self.store.con.execute(
            """SELECT pg.team, pg.player,
                      SUM(pg.points) pts, SUM(pg.minutes) mins, COUNT(*) n
               FROM player_games pg JOIN games g ON g.game_id = pg.game_id
               WHERE g.tipoff_utc >= ? AND g.tipoff_utc < ?
                 AND pg.points IS NOT NULL AND pg.minutes > 0
               GROUP BY pg.team, pg.player""",
            (utc_iso(lo), utc_iso(as_of))).fetchall()
        out = {}
        for r in rows:
            if r["n"] < MIN_PLAYER_GAMES or not r["mins"]:
                continue
            out[(r["team"], r["player"])] = (r["pts"] / r["mins"] * 48.0,
                                             r["mins"] / r["n"], r["n"])
        self._cache[key] = out
        return out

    def _team_games(self, as_of: datetime) -> dict:
        key = "tg:" + as_of.strftime("%Y%m%d%H")
        if key in self._cache:
            return self._cache[key]
        lo = datetime.fromisoformat(season_start_iso(as_of))
        rows = self.store.con.execute(
            """SELECT team, COUNT(*) n FROM (
                   SELECT home team FROM games WHERE tipoff_utc>=? AND tipoff_utc<?
                   UNION ALL
                   SELECT away team FROM games WHERE tipoff_utc>=? AND tipoff_utc<?)
               GROUP BY team""",
            (utc_iso(lo), utc_iso(as_of), utc_iso(lo), utc_iso(as_of))).fetchall()
        out = {r["team"]: r["n"] for r in rows}
        self._cache[key] = out
        return out

    def _availability(self, team_full: str, et_date: str, as_of: datetime) -> dict:
        key = "av:" + et_date + ":" + team_full + ":" + as_of.isoformat()
        if key in self._cache:
            return self._cache[key]
        rows = self.store.con.execute(
            """SELECT report_ts, player, status, reason FROM injury_reports
               WHERE game_date=? AND team=? AND report_ts<? AND fetched_at<=?
               ORDER BY report_ts DESC LIMIT 100""",
            (et_date, team_full, utc_iso(as_of), utc_iso(as_of))).fetchall()
        out = {}
        if rows:
            latest = max(r["report_ts"] for r in rows)
            for r in rows:
                if r["report_ts"] != latest:
                    continue
                if r["reason"] and "G League" in r["reason"]:
                    continue        # 双向/下放不算真实缺阵
                out[r["player"]] = AVAIL.get(r["status"] or "", 1.0)
        self._cache[key] = out
        return out

    def nominal_loss(self, team: str, et_date: str, as_of: datetime) -> float:
        """名义得分损失：满员轮换 vs 当前可用（分钟加权，未乘吸收系数）。"""
        rates = self._player_rates(as_of)
        tg = self._team_games(as_of).get(team, 0)
        players = [(p, v) for (t, p), v in rates.items()
                   if t == team and v[2] >= max(MIN_PLAYER_GAMES,
                                                MIN_MINUTES_SHARE * tg)]
        if not players:
            return 0.0
        full = self._full_teams()
        av = self._availability(full.get(team, team), et_date, as_of)
        if not av:
            return 0.0
        total_min = sum(v[1] for _, v in players)
        if total_min <= 0:
            return 0.0
        scale = GAME_MIN / total_min
        return sum(v[0] / 48.0 * v[1] * scale * (1 - av.get(p, 1.0))
                   for p, v in players)

    def _full_teams(self) -> dict:
        if self._full is None:
            self._full = {r["tricode"]: r["full_name"]
                          for r in self.store.con.execute(
                              "SELECT tricode, full_name FROM teams")}
        return self._full

    # ---------------- BaselineModel 协议 ----------------
    def predict(self, game, facts, as_of: datetime) -> Baseline:
        base = self._team.predict(game, facts, as_of)
        et_date = game.tipoff.astimezone(ET).date().isoformat()

        l_home = self.nominal_loss(game.home, et_date, as_of)
        l_away = self.nominal_loss(game.away, et_date, as_of)
        adj = -self.k_net * (l_home - l_away)       # 主队减损 - 客队减损

        if abs(adj) < 0.05:
            return base

        margin = base.spread_mean + adj
        p_home = norm_cdf(self.prob_temp * margin / base.spread_sd)
        p_home = min(max(p_home, 0.05), 0.95)

        drivers = list(base.top_drivers) + [
            f"player-level injury: home loss {l_home:.1f} / away loss {l_away:.1f}",
            f"net margin adj {adj:+.2f} (k={self.k_net})",
        ]
        return Baseline(
            home_win_prob=round(p_home, 4),
            spread_mean=round(margin, 2),
            spread_sd=base.spread_sd,
            total_mean=base.total_mean,        # 总分不修正（回测证明无益）
            total_sd=base.total_sd,
            top_drivers=drivers)
