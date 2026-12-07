"""StoreProvider：实现 nba_llm_pipeline.DataProvider 协议，从点时库按 as_of 读取。

实盘与回测共用同一个类：
  实盘  -> as_of = now（读到 ≤now 的最新快照）
  回测  -> as_of = 历史时刻（同一查询逻辑，天然无泄漏）
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta

from nba_llm_pipeline import Game

from .store import Store
from .teams import TEAMS, full_to_tricode
from .util import haversine_km, in_et, parse_iso, utc_iso


class MarketDataMissing(RuntimeError):
    """as_of 之前该场没有任何盘口快照。"""


class StoreProvider:
    def __init__(self, store: Store, book: str = "draftkings"):
        self.store = store
        self.book = book

    # ---------------- ① 伤病报告（官方 PDF 优先，ESPN summary 兜底） ----------------
    def injury_report(self, game: Game, as_of: datetime) -> str:
        et_date = in_et(game.tipoff).date().isoformat()
        home_full, away_full = TEAMS[game.home]["full"], TEAMS[game.away]["full"]
        rows = self.store.injury_rows(et_date, (home_full, away_full), utc_iso(as_of))
        lines = []
        if rows:
            # 版本头：让 A/B 明确看到伤停名单的发布时点（消除「无发布时间戳」盲区）
            ed = rows[0]["report_ts"]
            try:
                from datetime import timezone as _tz
                ed_bj = (parse_iso(ed).astimezone(_tz(timedelta(hours=8)))
                         .strftime("%m-%d %H:%M"))
                lines.append(f"[官方伤停报告 版本 {ed} UTC（北京 {ed_bj}）；"
                             f"以下为该版本完整名单]")
            except (ValueError, TypeError):
                lines.append(f"[官方伤停报告 版本 {ed} UTC；以下为该版本完整名单]")
        for r in rows:
            tc = full_to_tricode(r["team"]) or r["team"]
            lines.append(f"{tc} {r['player']} - {r['status']} ({r['reason']})")
        if lines:
            return "\n".join(lines)

        # 兜底：ESPN summary 的伤病（无官方报告时可能已有部分数据）
        det = self.store.latest_game_details(game.game_id, utc_iso(as_of))
        if det and det["injuries_json"]:
            try:
                for it in json.loads(det["injuries_json"]):
                    tc = full_to_tricode(it.get("team", ""))
                    if tc in (game.home, game.away) and it.get("player"):
                        lines.append(f"{tc} {it['player']} - {it['status']} "
                                     f"({it['reason']}) [via ESPN]")
            except (ValueError, TypeError):
                pass
            if lines:
                return "\n".join(lines)
        return "(no injury report published yet)"

    # ---------------- ② 新闻（ESPN，T2） ----------------
    def news(self, game: Game, as_of: datetime) -> list[dict]:
        since = utc_iso(as_of - timedelta(hours=72))
        rows = self.store.news_for_teams((game.home, game.away), utc_iso(as_of), since)
        return [{"published_at": r["published_at"], "source": r["source"],
                 "tier": r["tier"], "text": r["text"]} for r in rows]

    # ---------------- ③ 盘口（DraftKings via ESPN，含开盘与移动历史） ----------------
    def market(self, game: Game, as_of: datetime) -> dict:
        rows = self.store.market_history(game.game_id, self.book, utc_iso(as_of))
        if not rows:
            raise MarketDataMissing(
                f"no {self.book} quote for game {game.game_id} at {as_of.isoformat()}")
        latest, first = rows[-1], rows[0]

        mk: dict = {"book": self.book,
                    "spread_line": latest["spread_line"],
                    "total_line": latest["total_line"],
                    "home_odds": latest["home_odds"],
                    "away_odds": latest["away_odds"]}
        # 开盘：优先用 ESPN 记录的开盘字段，缺失则用本库最早快照的现价
        open_spread = latest["open_spread_line"]
        if open_spread is None:
            open_spread = first["spread_line"]
        open_total = latest["open_total_line"]
        if open_total is None:
            open_total = first["total_line"]
        if open_spread is not None:
            mk["open_spread_line"] = open_spread
        if open_total is not None:
            mk["open_total"] = open_total
        for k in ("open_home_odds", "open_away_odds",
                  "spread_home_odds", "spread_away_odds", "over_odds", "under_odds"):
            if latest[k] is not None:
                mk[k] = latest[k]
        # 盘口移动历史（时间用 ET 展示）
        mk["move_log"] = [{"time": in_et(parse_iso(r["fetched_at"])).strftime("%m-%d %H:%M"),
                           "spread": r["spread_line"], "total": r["total_line"]}
                          for r in rows]
        return mk

    # ---------------- ④ 语境（休息/背靠背/旅行/海拔/裁判，纯计算） ----------------
    def context(self, game: Game, as_of: datetime) -> dict:
        ctx: dict = {}
        cutoff = min(game.tipoff, as_of)   # as_of 时点已结束的前一场
        cutoff_iso = utc_iso(cutoff)
        for side in ("home", "away"):
            tc = getattr(game, side)
            prev = self.store.last_game_before(tc, cutoff_iso)
            if prev:
                d0 = in_et(parse_iso(prev["tipoff_utc"])).date()
                d1 = in_et(game.tipoff).date()
                gap = (d1 - d0).days
                ctx[f"{side}_rest_days"] = max(gap - 1, 0)
                ctx[f"{side}_b2b"] = (gap == 1)
                if side == "away" and prev["home"] in TEAMS:
                    pv, cv = TEAMS[prev["home"]], TEAMS[game.home]
                    ctx["away_travel_km"] = haversine_km(
                        pv["lat"], pv["lon"], cv["lat"], cv["lon"])
            else:
                ctx[f"{side}_rest_days"] = None
                ctx[f"{side}_b2b"] = False
        ctx["altitude_m"] = TEAMS[game.home]["alt"]

        det = self.store.latest_game_details(game.game_id, utc_iso(as_of))
        officials: object = "not yet announced"
        if det and det["officials"]:
            try:
                parsed = json.loads(det["officials"])
                if parsed:
                    officials = parsed
            except ValueError:
                pass
        ctx["officials"] = officials

        # 推断首发（代码判断版；官方 lineups 要到临场才公布）→ 进 B 的输入
        try:
            from .lineup import projected_starters
            from .util import season_start_iso
            et_date = in_et(game.tipoff).date().isoformat()
            season_start = season_start_iso(cutoff)
            ctx["projected_starters"] = {
                side: projected_starters(
                    self.store.con, getattr(game, side),
                    TEAMS[getattr(game, side)]["full"], et_date,
                    cutoff_iso, season_start)
                for side in ("home", "away")
            }
            # 伤停产出缺口（含顶替者补偿的净缺口，正 = 主队损失更大）
            from .injury_value import adjusted_value_diff
            ctx["injury_value_diff"], _ = adjusted_value_diff(
                self.store.con, game.home, game.away,
                TEAMS[game.home]["full"], TEAMS[game.away]["full"],
                et_date, cutoff_iso, season_start)
        except Exception as e:
            print(f"[warn] context derived features failed for {game.game_id}: "
                  f"{type(e).__name__}: {e}")
        return ctx
