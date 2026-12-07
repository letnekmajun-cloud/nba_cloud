"""PowerRatingsBaseline：只从历史比赛结果出发的独立量化基线。

观点来源与盘口完全无关：
  每队进攻评分 att = 本赛季场均得分（向联盟均值收缩）
  每队防守评分 def = 本赛季场均失分（向联盟均值收缩）
  主场优势 hca = 历史样本的平均主队净胜分
  预期比分 = (att_home + def_away)/2 ± hca/2
  由此独立推出胜率、让分、总分 —— 它和市场有分歧时才可能出现 edge。

诚实声明（重要）：
  - 这是 v1 最简模型：等权、无对位风格调整、无赛程疲劳因子、无伤病修正。
    伤病影响目前完全交给 Prompt B 的 LLM 因子（factors）补足。
  - 拟合 hca/残差 sd 属于取样内拟合（in-sample），正式回测要改成
    walk-forward（每个历史时刻只用当时已知数据），这是必须的下一步。
  - 参数（shrink/lookback/min_games）是占位，需要回测验证。
"""
from __future__ import annotations

import statistics
from collections import defaultdict
from datetime import datetime, timedelta

from nba_llm_pipeline import Baseline, Game, norm_cdf

from .store import Store
from .util import season_start_iso, utc_iso


class NotEnoughData(RuntimeError):
    pass


class PowerRatingsBaseline:
    def __init__(self, store: Store, lookback_days: int = 75, shrink: float = 6.0,
                 min_games: int = 6,
                 sd_floor_margin: float = 9.0, sd_floor_total: float = 13.0,
                 prob_temp: float = 1.0):
        self.store = store
        self.lookback_days = lookback_days     # 评级样本窗口
        self.shrink = shrink                   # n/(n+k) 收缩：赛季初样本小→贴近联盟均值
        self.min_games = min_games             # 每队最少历史场次，不足则拒绝预测
        self.sd_floor_margin = sd_floor_margin
        self.sd_floor_total = sd_floor_total
        # 概率温度：p = Φ(prob_temp × margin / sd)。1.0 = 原行为。
        # 回测（2026-11-30，236 场 walk-forward）显示模型预测让分的标准差只有 3.6，
        # 而实际净胜分标准差约 14——概率被压缩在中点附近，几乎所有分歧都落在冷门
        # 一侧（价值注 73% 押冷门、命中 37% 而保本需 45%）。prob_temp>1 把分布摊开，
        # 校准显著改善（70%+ 桶偏差 +17.4% → 0.0%，Brier 0.2241 → 0.2183）。
        self.prob_temp = prob_temp
        self._cache: dict[str, dict] = {}

    # ---------------- 拟合（按秒级点时缓存；回测时按历史 as_of 重算，无泄漏） ----------------
    def _fit(self, as_of: datetime) -> dict:
        key = utc_iso(as_of)
        hit = self._cache.get(key)
        if hit:
            return hit

        # 常规赛季起点随 as_of 自动取所属赛季（把季前赛挡在评级样本外，回测历史赛季同样适用）
        since = max(as_of - timedelta(days=self.lookback_days),
                    datetime.fromisoformat(season_start_iso(as_of)))
        rows = self.store.rating_results(utc_iso(since), utc_iso(as_of))
        if not rows:
            raise NotEnoughData(f"no completed games before {as_of.isoformat()}")

        pf: dict[str, list[float]] = defaultdict(list)   # 场均得分
        pa: dict[str, list[float]] = defaultdict(list)   # 场均失分
        margins: list[float] = []
        for r in rows:                                   # 只用"结果"，不碰市场
            sh, sa = float(r["score_home"]), float(r["score_away"])
            pf[r["home"]].append(sh)
            pa[r["home"]].append(sa)
            pf[r["away"]].append(sa)
            pa[r["away"]].append(sh)
            margins.append(sh - sa)

        n_all = len(pf)
        lg_att = round(statistics.mean(v for t in pf for v in pf[t]), 1)
        lg_def = round(statistics.mean(v for t in pa for v in pa[t]), 1)
        att: dict[str, float] = {}
        dfn: dict[str, float] = {}
        ng: dict[str, int] = {}
        for t, vals in pf.items():
            n = len(vals)
            ng[t] = n
            w = n / (n + self.shrink)                    # 场次越少，越向联盟均值收缩
            att[t] = round(statistics.mean(vals) * w + lg_att * (1 - w), 2)
            dfn[t] = round(statistics.mean(pa[t]) * w + lg_def * (1 - w), 2)

        hca = round(statistics.mean(margins), 2) if len(margins) >= 10 else 2.5

        # 用全部样本算残差 sd（In-sample 占位；正式回测改 walk-forward）
        res_m: list[float] = []
        res_t: list[float] = []
        for r in rows:
            sh, sa = float(r["score_home"]), float(r["score_away"])
            pm_home = (att[r["home"]] + dfn[r["away"]]) / 2 + hca / 2
            pm_away = (att[r["away"]] + dfn[r["home"]]) / 2 - hca / 2
            res_m.append((sh - sa) - (pm_home - pm_away))
            res_t.append((sh + sa) - (pm_home + pm_away))
        sd_m = max(statistics.pstdev(res_m) if len(res_m) >= 30 else 0.0,
                   self.sd_floor_margin)
        sd_t = max(statistics.pstdev(res_t) if len(res_t) >= 30 else 0.0,
                   self.sd_floor_total)

        out = {"att": att, "dfn": dfn, "ng": ng, "hca": hca,
               "sd_m": round(sd_m, 2), "sd_t": round(sd_t, 2),
               "n_rows": len(rows), "n_teams": n_all,
               "lg_att": lg_att, "lg_def": lg_def}
        if len(self._cache) >= 256:
            self._cache.clear()
        self._cache[key] = out
        return out

    # ---------------- BaselineModel 协议 ----------------
    def predict(self, game: Game, facts, as_of: datetime) -> Baseline:
        f = self._fit(as_of)
        home, away = game.home, game.away
        if f["ng"].get(home, 0) < self.min_games or f["ng"].get(away, 0) < self.min_games:
            raise NotEnoughData(
                f"{home}({f['ng'].get(home, 0)}g)/{away}({f['ng'].get(away, 0)}g) "
                f"< min_games={self.min_games}")

        s_home = (f["att"][home] + f["dfn"][away]) / 2 + f["hca"] / 2
        s_away = (f["att"][away] + f["dfn"][home]) / 2 - f["hca"] / 2
        margin = round(s_home - s_away, 2)             # 主队预期净胜分（主队视角）
        total = round(s_home + s_away, 2)
        p_home = norm_cdf(self.prob_temp * margin / f["sd_m"])
        p_home = min(max(p_home, 0.05), 0.95)

        return Baseline(
            home_win_prob=round(p_home, 4),
            spread_mean=margin,
            spread_sd=f["sd_m"],
            total_mean=total,
            total_sd=f["sd_t"],
            top_drivers=[
                f"power_ratings from {f['n_rows']} completed games (no market data used)",
                f"{home}: att {f['att'][home]} / def {f['dfn'][home]} ({f['ng'][home]}g)",
                f"{away}: att {f['att'][away]} / def {f['dfn'][away]} ({f['ng'][away]}g)",
                f"hca {f['hca']}, margin_sd {f['sd_m']}, total_sd {f['sd_t']}",
            ])
