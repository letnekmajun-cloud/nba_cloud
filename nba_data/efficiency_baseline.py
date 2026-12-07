# -*- coding: utf-8 -*-
"""效率基线（B 轮实验）：用「回合数 × 攻防效率」而不是原始场均得分。

为什么值得试：原始场均得分把「节奏快」和「进攻强」混在一起——一支跑得快的
球队场均分天然更高，但每回合并不更有效率。效率口径把它们分开：

    POSS  = FGA + 0.44·FTA − OREB + TOV     （单场每队回合数）
    ORtg  = 100 · 得分 / POSS                （每百回合得分）
    DRtg  = 100 · 失分 / POSS                （每百回合失分）
    P     = (Pace_H + Pace_A) / 2            （预计本场回合数）
    E_H   = ORtg_H · DRtg_A / L              （乘法模型，L 为联盟平均每百回合得分）
    S_H   = P · E_H / 100 ± hca/2

原料来自 team_stats 表（collector.py teamstats），逐场采集，主键 (game_id, team)。

先验：P1 的 walk-forward 检验里让分 MAE 10.92 vs 原始 11.16，t=-0.94 —— 方向对
但未达显著，且 t 值随样本增大在减弱。所以这条线**只作为 B 轮实验**，不动 A。
"""
from __future__ import annotations

import statistics
from collections import defaultdict
from datetime import datetime, timedelta

from nba_llm_pipeline import Baseline, norm_cdf

from .ratings import NotEnoughData
from .store import Store
from .util import season_start_iso, utc_iso

SD_FLOOR_MARGIN = 9.0
SD_FLOOR_TOTAL = 13.0


class EfficiencyBaseline:
    """回合数 × 攻防效率。接口与 PowerRatingsBaseline 兼容（predict/_fit）。"""

    def __init__(self, store: Store, lookback_days: int = 75, shrink: float = 6.0,
                 min_games: int = 6,
                 sd_floor_margin: float = SD_FLOOR_MARGIN,
                 sd_floor_total: float = SD_FLOOR_TOTAL,
                 prob_temp: float = 1.0):
        self.store = store
        self.lookback_days = lookback_days
        self.shrink = shrink
        self.min_games = min_games
        self.sd_floor_margin = sd_floor_margin
        self.sd_floor_total = sd_floor_total
        self.prob_temp = prob_temp
        self._cache: dict[str, dict] = {}

    # ---------------- 单场每队回合数 ----------------
    @staticmethod
    def possessions(row, side: str) -> float:
        if side == "h":
            return (row["hfga"] or 0) + 0.44 * (row["hfta"] or 0) \
                - (row["horeb"] or 0) + (row["htov"] or 0)
        return (row["afga"] or 0) + 0.44 * (row["afta"] or 0) \
            - (row["aoreb"] or 0) + (row["atov"] or 0)

    def _rows(self, since: datetime, as_of: datetime) -> list:
        # 点时口径必须和 PowerRatingsBaseline 一致：比分要在 as_of 之前就已入库
        # （first_seen <= as_of），否则两轮的样本量不同，A/B 对比就被污染了。
        con = self.store.con
        has_seen = "first_seen" in [r[1] for r in con.execute("PRAGMA table_info(results)")]
        seen = "AND r.first_seen IS NOT NULL AND r.first_seen <= ?" if has_seen else ""
        args = [utc_iso(since), utc_iso(as_of)]
        if has_seen:
            args.append(utc_iso(as_of))
        return con.execute(
            f"""SELECT g.game_id, g.home, g.away, r.score_home sh, r.score_away sa,
                      th.fga hfga, th.fta hfta, th.off_reb horeb,
                      th.turnovers htov,
                      ta.fga afga, ta.fta afta, ta.off_reb aoreb,
                      ta.turnovers atov
               FROM games g
               JOIN results r ON r.game_id = g.game_id
               JOIN team_stats th ON th.game_id = g.game_id AND th.team = g.home
               JOIN team_stats ta ON ta.game_id = g.game_id AND ta.team = g.away
               WHERE r.score_home IS NOT NULL
                 AND g.tipoff_utc >= ? AND g.tipoff_utc < ?
                 {seen}
               ORDER BY g.tipoff_utc""", args).fetchall()

    # ---------------- 拟合 ----------------
    def _fit(self, as_of: datetime) -> dict:
        key = as_of.strftime("%Y-%m-%d %H")
        if key in self._cache:
            return self._cache[key]

        since = max(as_of - timedelta(days=self.lookback_days),
                    datetime.fromisoformat(season_start_iso(as_of)))
        rows = self._rows(since, as_of)
        if not rows:
            raise NotEnoughData(f"no completed games with team_stats before {as_of}")

        pts = defaultdict(float)          # 得分
        opp = defaultdict(float)          # 失分
        pos = defaultdict(float)          # 回合数
        games = defaultdict(int)
        margins: list[float] = []
        for r in rows:
            ph, pa = self.possessions(r, "h"), self.possessions(r, "a")
            if ph <= 0 or pa <= 0:
                continue
            sh, sa = float(r["sh"]), float(r["sa"])
            pts[r["home"]] += sh
            opp[r["home"]] += sa
            pos[r["home"]] += ph
            games[r["home"]] += 1
            pts[r["away"]] += sa
            opp[r["away"]] += sh
            pos[r["away"]] += pa
            games[r["away"]] += 1
            margins.append(sh - sa)

        if not games:
            raise NotEnoughData("team_stats rows lacked usable possession counts")

        L = 100.0 * sum(pts.values()) / sum(pos.values())     # 联盟平均每百回合得分
        ortg: dict[str, float] = {}
        drtg: dict[str, float] = {}
        pace: dict[str, float] = {}
        for t, n in games.items():
            w = n / (n + self.shrink)
            o = 100.0 * pts[t] / pos[t]
            d = 100.0 * opp[t] / pos[t]
            p = pos[t] / n
            ortg[t] = round(o * w + L * (1 - w), 2)
            drtg[t] = round(d * w + L * (1 - w), 2)
            pace[t] = round(p * w + (sum(pos.values()) / sum(games.values())) * (1 - w), 2)

        hca = round(statistics.mean(margins), 2) if len(margins) >= 10 else 2.5

        # 残差 sd（本模型口径）
        res_m, res_t = [], []
        for r in rows:
            if r["home"] not in ortg or r["away"] not in ortg:
                continue
            P = (pace[r["home"]] + pace[r["away"]]) / 2
            s_h = P * (ortg[r["home"]] * drtg[r["away"]] / L) / 100 + hca / 2
            s_a = P * (ortg[r["away"]] * drtg[r["home"]] / L) / 100 - hca / 2
            res_m.append((float(r["sh"]) - float(r["sa"])) - (s_h - s_a))
            res_t.append((float(r["sh"]) + float(r["sa"])) - (s_h + s_a))

        sd_m = max(statistics.pstdev(res_m) if len(res_m) >= 30 else 0.0,
                   self.sd_floor_margin)
        sd_t = max(statistics.pstdev(res_t) if len(res_t) >= 30 else 0.0,
                   self.sd_floor_total)

        out = {"ortg": ortg, "drtg": drtg, "pace": pace, "L": round(L, 3),
               "hca": hca, "sd_m": round(sd_m, 2), "sd_t": round(sd_t, 2),
               "ng": dict(games), "n_rows": len(rows), "n_teams": len(games)}
        self._cache[key] = out
        return out

    # ---------------- BaselineModel 协议 ----------------
    def predict(self, game, facts, as_of: datetime) -> Baseline:
        f = self._fit(as_of)
        home, away = game.home, game.away
        for t in (home, away):
            if f["ng"].get(t, 0) < self.min_games:
                raise NotEnoughData(
                    f"{t}({f['ng'].get(t, 0)}g) < min_games={self.min_games}")

        P = (f["pace"][home] + f["pace"][away]) / 2
        e_h = f["ortg"][home] * f["drtg"][away] / f["L"]
        e_a = f["ortg"][away] * f["drtg"][home] / f["L"]
        s_h = P * e_h / 100 + f["hca"] / 2
        s_a = P * e_a / 100 - f["hca"] / 2
        margin = round(s_h - s_a, 2)
        total = round(s_h + s_a, 2)
        p_home = norm_cdf(self.prob_temp * margin / f["sd_m"])
        p_home = min(max(p_home, 0.05), 0.95)

        return Baseline(
            home_win_prob=round(p_home, 4),
            spread_mean=margin,
            spread_sd=f["sd_m"],
            total_mean=total,
            total_sd=f["sd_t"],
            top_drivers=[
                f"efficiency model from {f['n_rows']} games with team_stats (no market)",
                f"{home}: ORtg {f['ortg'][home]} / DRtg {f['drtg'][home]} / "
                f"pace {f['pace'][home]} ({f['ng'][home]}g)",
                f"{away}: ORtg {f['ortg'][away]} / DRtg {f['drtg'][away]} / "
                f"pace {f['pace'][away]} ({f['ng'][away]}g)",
                f"L {f['L']}, proj possessions {P:.1f}, hca {f['hca']}, "
                f"sd_m {f['sd_m']}, sd_t {f['sd_t']}",
            ])
