"""MarketBaseline：量化基线的「引导占位」—— 直接把去水后的盘口当作基线。

用途：在自研量化模型就绪之前，让 run_snapshot 全链路可跑。
     此时 Prompt B 的修正实际上是「在市场共识上叠加小幅判断」。

替换：写一个真正的 BaselineModel（用 facts.players 的 play_prob 重算阵容强度、
     输出胜率/让分/总分分布），保持 predict(game, facts, as_of) 签名即可无缝替换。

注意：spread_sd=12 / total_sd=18 是占位值（与 demo 一致），必须回测拟合。
"""
from __future__ import annotations

from datetime import datetime

from nba_llm_pipeline import Baseline, Game, devig_two_way

from .provider import StoreProvider


class MarketBaseline:
    def __init__(self, store, book: str = "draftkings"):
        self.provider = StoreProvider(store, book)

    def predict(self, game: Game, facts, as_of: datetime) -> Baseline:
        mk = self.provider.market(game, as_of)   # 无盘口时抛 MarketDataMissing
        ph, _ = devig_two_way(mk["home_odds"], mk["away_odds"])
        return Baseline(
            home_win_prob=round(ph, 4),
            spread_mean=-mk["spread_line"],      # 主队预期净胜分 = -让分线
            spread_sd=12.0,                      # 占位！回测拟合
            total_mean=mk["total_line"],
            total_sd=18.0,                       # 占位！回测拟合
            top_drivers=["market_consensus (bootstrap placeholder, no quantitative model)"],
        )
