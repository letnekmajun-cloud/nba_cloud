"""Ball Don't Lie 适配器：完赛比分的备用源 + 交叉校验。

角色（不是主力，是保险）：
  1. 备用：ESPN 拉不到比分（接口故障/改版/截断）时，同一批日期改由 BDL 补齐
  2. 交叉校验：两源比分不一致时告警（单一源出错会把错误的观点对成"真"）

API：GET https://api.balldontlie.io/v1/games，Authorization: <key>
    免费档 ~25k 次请求/月，够用（本集成每次 results 运行只打 1-2 个日期页）。
球队匹配：full_name（两边的交集）优先，缩写经官方 tricode 映射表兜底
（GSW→GS / NOP→NO / SAS→SA / UTA→UTAH / WAS→WSH，同一套 PDF 映射）。
"""
from __future__ import annotations

import json
import os
import time

from .store import Store
from .teams import PDF_TC_TO_TRICODE, FULL_TO_TRICODE, TEAMS
from .util import http_get, season_year

BASE = "https://api.balldontlie.io/v1/games"
MIN_INTERVAL = 12.5        # 免费档限 ~5 次/分钟；请求间隔恒定高于限速
_last_request = 0.0


def _season() -> str:
    """BDL 赛季编号 = 赛季起始年（2026-27 赛季 = "2026"），按当前日期自动推算。"""
    return str(season_year())


def _throttle() -> None:
    """只在距上一次请求不足 MIN_INTERVAL 时才等待（首个请求/间隔够长时不睡）。"""
    global _last_request
    wait = MIN_INTERVAL - (time.monotonic() - _last_request)
    if wait > 0 and _last_request > 0:
        time.sleep(wait)
    _last_request = time.monotonic()


def enabled() -> bool:
    return bool(os.getenv("BDL_API_KEY"))


def _auth() -> dict:
    return {"Authorization": os.getenv("BDL_API_KEY", "")}


def _tri(team: dict | None) -> str | None:
    """BDL team 对象 → ESPN 规范 tricode。"""
    if not team:
        return None
    tc = FULL_TO_TRICODE.get((team.get("full_name") or "").strip())
    if tc:
        return tc
    abbr = (team.get("abbreviation") or "").strip()
    return PDF_TC_TO_TRICODE.get(abbr)


def fetch_final_scores(store: Store, et_date: str) -> int:
    """拉取 BDL 该 ET 日期的完赛比分并对账入库。
    返回处理的游戏数（含交叉校验）。et_date: 'YYYY-MM-DD'。"""
    if not enabled():
        return 0
    url = f"{BASE}?seasons[]={_season()}&dates[]={et_date}&per_page=50"
    cursor = None
    n_processed = 0
    for page in range(3):                       # 一天最多 ~15 场，50/页足够
        try:
            target = url if page == 0 else f"{url}&cursor={cursor}"
            _throttle()
            d = json.loads(http_get(target, headers=_auth()))
        except Exception as e:
            print(f"  [bdl] {et_date}: fetch fail {type(e).__name__} {e}")
            return n_processed
        for g in d.get("data", []):
            n_processed += _process_game(store, g, et_date)
        cursor = (d.get("meta") or {}).get("next_cursor")
        if not cursor:
            break
    return n_processed


def _process_game(store: Store, g: dict, et_date: str) -> int:
    home = _tri(g.get("home_team"))
    away = _tri(g.get("visitor_team"))
    status = (g.get("status") or "")
    if not home or not away or home not in TEAMS or away not in TEAMS:
        return 0
    sh, sa = g.get("home_team_score"), g.get("visitor_team_score")
    # 该 ET 日期、该对阵的本地 games 行
    ours = store.con.execute(
        "SELECT * FROM games WHERE espn_date=? AND home=? AND away=?",
        (et_date, home, away)).fetchone()
    if ours is None:
        return 0                                 # 不认识的对阵（如双加时改期），跳过
    existing = store.con.execute(
        "SELECT score_home, score_away FROM results WHERE game_id=?",
        (ours["game_id"],)).fetchone()
    if status != "Final" or sh is None:
        return 0
    sh, sa = float(sh), float(sa)
    if existing is None:
        store.upsert_result(ours["game_id"], sh, sa)
        print(f"  [bdl] filled {away}@{home}: {sh:.0f}-{sa:.0f} (ESPN miss)")
        return 1
    eh, ea = float(existing["score_home"]), float(existing["score_away"])
    if abs(eh - sh) > 0.5 or abs(ea - sa) > 0.5:
        print(f"  [bdl] MISMATCH {away}@{home}: local {eh:.0f}-{ea:.0f} vs BDL {sh:.0f}-{sa:.0f}"
              f" —— 保留先入源，请人工核对")
    return 0
