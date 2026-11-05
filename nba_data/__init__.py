"""nba_data：NBA 赛前预测流水线的数据采集层（点时库 + 免费源适配器 + StoreProvider）。

已验证可用的免费源（2026-11，本机直连）：
  赛程   ESPN scoreboard        site.api.espn.com/.../nba/scoreboard?dates=YYYYMMDD
  盘口   ESPN summary pickcenter（DraftKings，含 open/close）
  伤病   NBA 官方报告 PDF        ak-static.cms.nba.com/referee/injury/Injury-Report_*.pdf
  新闻   ESPN news（按队过滤）
  裁判   ESPN summary gameInfo.officials
"""
from .store import Store
from .provider import StoreProvider, MarketDataMissing
from .baseline import MarketBaseline

__all__ = ["Store", "StoreProvider", "MarketBaseline", "MarketDataMissing"]
