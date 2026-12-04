"""ESPN 隐藏接口适配器（免费、无需 key）。

已实测（2026-11-05）：
  GET {BASE}/scoreboard?dates=YYYYMMDD     当日（ET 日期）比赛
  GET {BASE}/summary?event=<id>            pickcenter(DraftKings 盘口,含 open/close)、
                                          gameInfo.officials(裁判)、injuries(兜底)
  GET {BASE}/news?limit=N&team=<espn_id>   按队过滤的新闻
  GET {BASE}/teams?limit=50                30 队 espn_id

符号约定（与流水线一致）：
  spread_line / pointSpread 均为主队视角，主队让 4.5 分 = -4.5。
  实测主队热门时 details="DET -2.5" 且 spread=-2.5（DET=主队）✓。
  防御：用 homeTeamOdds.favorite 交叉校验，不一致时翻转并告警。
"""
from __future__ import annotations

import json

from .teams import ESPN_TC_ALIAS, TEAMS
from .util import american_to_decimal, http_get

BASE = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba"


# ---------------- 抓取 ----------------
def fetch_scoreboard(espn_date: str) -> list[dict]:
    """espn_date: 'YYYYMMDD'（ET 日期）。"""
    d = json.loads(http_get(f"{BASE}/scoreboard?dates={espn_date}"))
    return d.get("events") or []


def fetch_summary(event_id: str) -> dict:
    return json.loads(http_get(f"{BASE}/summary?event={event_id}"))


def fetch_team_news(espn_team_id: int, limit: int = 50) -> list[dict]:
    d = json.loads(http_get(f"{BASE}/news?limit={limit}&team={espn_team_id}"))
    return d.get("articles") or []


def fetch_teams() -> list[tuple[int, str, str]]:
    """返回 [(espn_id, abbreviation, displayName)]。结构变化时不致命，返回空列表。"""
    try:
        d = json.loads(http_get(f"{BASE}/teams?limit=50"))
    except Exception:
        return []
    out: list[tuple[int, str, str]] = []
    for s in d.get("sports", []):
        for lg in s.get("leagues", []):
            for t in lg.get("teams", []):
                team = t.get("team", t)
                try:
                    out.append((int(team["id"]), team.get("abbreviation", ""),
                                team.get("displayName", "")))
                except (KeyError, TypeError, ValueError):
                    continue
    return out


# ---------------- 解析 ----------------
def parse_games(events: list[dict]) -> list[dict]:
    out = []
    for e in events:
        try:
            c = (e.get("competitions") or [{}])[0]
            home = away = None
            espn_ids: dict[str, int] = {}
            scores: dict[str, float | None] = {}
            for comp in c.get("competitors", []):
                tc = ESPN_TC_ALIAS.get(comp["team"]["abbreviation"],
                                       comp["team"]["abbreviation"])
                espn_ids[tc] = int(comp["team"]["id"])
                scores[tc] = _score(comp)
                if comp.get("homeAway") == "home":
                    home = tc
                else:
                    away = tc
            if not home or not away or home not in TEAMS or away not in TEAMS:
                continue
            out.append({
                "game_id": str(e["id"]),
                "tipoff_utc": e["date"],
                "home": home, "away": away,
                "venue": (c.get("venue") or {}).get("fullName"),
                "venue_city": TEAMS[home]["city"],
                "status": ((c.get("status") or {}).get("type") or {}).get("state", ""),
                "espn_ids": espn_ids,
                "score_home": scores.get(home),
                "score_away": scores.get(away),
            })
        except (KeyError, TypeError, IndexError):
            continue
    return out


def _score(comp) -> float | None:
    """比赛已结束时的比分。实测 2026-11 为纯字符串（"106"），也兼容字典/数值形态。"""
    s = comp.get("score") or comp.get("scores")
    if s is None:
        return None
    if isinstance(s, (int, float)):
        return float(s)
    if isinstance(s, dict):
        v = s.get("value")
        if v is None:
            try:
                v = float(str(s.get("displayValue", "")))
            except (TypeError, ValueError):
                v = None
        return None if v is None else float(v)
    try:
        return float(str(s))
    except (TypeError, ValueError):
        return None


def _f(x) -> float | None:
    """线值转 float。兼容 "o220.5"/"u220.5"（大小分前缀）、"PK"/"EVEN"（平盘=0）。"""
    if x is None:
        return None
    if isinstance(x, str):
        s = x.strip().lower()
        if s in ("pk", "pick", "pickem", "even", "ev"):
            return 0.0
        if s[:1] in ("o", "u"):
            s = s[1:]
        x = s
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def parse_market(summary: dict) -> dict | None:
    """提取 pickcenter 第一家（DraftKings）盘口。无盘口返回 None。"""
    pc = summary.get("pickcenter") or []
    if not pc:
        return None
    o = pc[0]
    prov = ((o.get("provider") or {}).get("name") or "").lower()
    book = "draftkings" if "draft" in prov else (prov.replace(" ", "") or "espn_book")

    hto = o.get("homeTeamOdds") or {}
    ato = o.get("awayTeamOdds") or {}
    spread = _f(o.get("spread"))
    # 符号防御：极少数情况 spread 挂在热门视角而非主队视角
    if (spread is not None and spread < 0
            and hto.get("favorite") is False and ato.get("favorite") is True):
        spread = -spread

    ml = o.get("moneyline") or {}
    tot = o.get("total") or {}
    ps = o.get("pointSpread") or {}

    def _open_ml(side: str) -> float | None:
        try:
            return american_to_decimal(ml[side]["open"]["odds"])
        except (KeyError, TypeError):
            return None

    def _open_line(node: dict, side: str) -> float | None:
        try:
            return _f(str(node[side]["open"]["line"]))
        except (KeyError, TypeError):
            return None

    try:
        open_spread = _f(str(ps["home"]["open"]["line"]))
    except (KeyError, TypeError):
        open_spread = None

    return {
        "book": book,
        "spread_line": spread,
        "total_line": _f(o.get("overUnder")),
        "home_odds": american_to_decimal(hto.get("moneyLine")),
        "away_odds": american_to_decimal(ato.get("moneyLine")),
        "open_spread_line": open_spread,
        "open_total_line": _open_line(tot, "over") if tot else None,
        "open_home_odds": _open_ml("home"),
        "open_away_odds": _open_ml("away"),
        "spread_home_odds": american_to_decimal(hto.get("spreadOdds")),
        "spread_away_odds": american_to_decimal(ato.get("spreadOdds")),
        "over_odds": american_to_decimal(o.get("overOdds")),
        "under_odds": american_to_decimal(o.get("underOdds")),
    }


def parse_officials(summary: dict) -> list[str]:
    gi = summary.get("gameInfo") or {}
    return [x.get("displayName") for x in (gi.get("officials") or [])
            if x.get("displayName")]


def parse_injuries_fallback(summary: dict) -> list[dict]:
    """ESPN summary 的伤病列表（官方 PDF 不可用时的兜底，字段防御式解析）。"""
    out = []
    for blk in summary.get("injuries") or []:
        team_name = (blk.get("team") or {}).get("displayName") or ""
        for a in blk.get("injuries") or blk.get("athletes") or []:
            st = a.get("status")
            if isinstance(st, dict):
                st = st.get("name") or st.get("displayName")
            details = a.get("details") or {}
            reason = details.get("detail") or details.get("type") or a.get("shortComment") or ""
            athlete = a.get("athlete") or a
            out.append({"team": team_name, "player": athlete.get("displayName"),
                        "status": st or "Unknown", "reason": str(reason)[:80]})
    return out


def parse_team_stats(summary: dict) -> list[dict]:
    """完赛 summary 的球队级统计（回合数/效率模型的原料）。

    统计值全部在 displayValue 字符串里（如 "38-88"、"8"），value 为 None。
    """
    def _num(v):
        try:
            return int(float(v))
        except (TypeError, ValueError):
            return None

    def _pair(v):
        parts = str(v or "").split("-")
        if len(parts) != 2:
            return None, None
        return _num(parts[0]), _num(parts[1])

    out = []
    for t in (summary.get("boxscore") or {}).get("teams") or []:
        tri = (t.get("team") or {}).get("abbreviation")
        if not tri:
            continue
        d = {s.get("name"): s.get("displayValue") for s in t.get("statistics") or []}
        fgm, fga = _pair(d.get("fieldGoalsMade-fieldGoalsAttempted"))
        tpm, tpa = _pair(d.get("threePointFieldGoalsMade-threePointFieldGoalsAttempted"))
        ftm, fta = _pair(d.get("freeThrowsMade-freeThrowsAttempted"))
        out.append({
            "team": tri, "fgm": fgm, "fga": fga, "tpm": tpm, "tpa": tpa,
            "ftm": ftm, "fta": fta,
            "off_reb": _num(d.get("offensiveRebounds")),
            "def_reb": _num(d.get("defensiveRebounds")),
            "tot_reb": _num(d.get("totalRebounds")),
            "assists": _num(d.get("assists")),
            "steals": _num(d.get("steals")),
            "blocks": _num(d.get("blocks")),
            "turnovers": _num(d.get("turnovers")),
            "fouls": _num(d.get("fouls")),
            "paint_points": _num(d.get("pointsInPaint")),
            "fast_break_points": _num(d.get("fastBreakPoints")),
        })
    return out


def parse_boxscore(summary: dict) -> list[dict]:
    """完赛 summary 的球员单场数据 -> [{team, player, minutes, points,
    fgm, fga, ftm, fta, tov}]（使用率因子原料）。DNP 行 minutes/points 记 None。"""

    def _f(x):
        try:
            return float(x)
        except (TypeError, ValueError):
            return None

    def _pair(x):
        parts = str(x).split("-")
        if len(parts) != 2:
            return None, None
        return _f(parts[0]), _f(parts[1])

    out = []
    for block in (summary.get("boxscore") or {}).get("players") or []:
        tri = (block.get("team") or {}).get("abbreviation")
        for stat in block.get("statistics") or []:
            labels = stat.get("labels") or []

            def _idx(name):
                return labels.index(name) if name in labels else None

            i_min, i_pts = _idx("MIN"), _idx("PTS")
            if i_min is None or i_pts is None:
                continue
            i_fg, i_ft, i_to = _idx("FG"), _idx("FT"), _idx("TO")
            for a in stat.get("athletes") or []:
                stats = a.get("stats") or []
                need = [v for v in (i_min, i_pts, i_fg, i_ft, i_to) if v is not None]
                if len(stats) <= max(need):
                    continue
                name = (a.get("athlete") or {}).get("displayName")
                if not name:
                    continue
                fgm, fga = _pair(stats[i_fg]) if i_fg is not None else (None, None)
                ftm, fta = _pair(stats[i_ft]) if i_ft is not None else (None, None)
                minutes, points = _f(stats[i_min]), _f(stats[i_pts])
                if minutes is None and points is None and fga is None:
                    continue
                out.append({"team": tri, "player": name,
                            "minutes": minutes, "points": points,
                            "fgm": fgm, "fga": fga, "ftm": ftm, "fta": fta,
                            "tov": _f(stats[i_to]) if i_to is not None else None,
                            "starter": 1 if a.get("starter") else 0})
    return out


def fetch_roster(team_espn_id: int) -> list[dict]:
    """球队名单（含静态资料）。网络/接口异常向上抛，由调用方记账；
    返回空列表表示「接口通了但没拿到人」——这通常是接口改版的信号。"""
    d = json.loads(http_get(f"{BASE}/teams/{team_espn_id}/roster"))
    return d.get("athletes") or []


def parse_roster(athletes: list[dict], team_tri: str) -> list[dict]:
    """名单 -> 球员静态档案行。缺字段记为 None，不猜测。"""

    def _int(x):
        try:
            return int(x)
        except (TypeError, ValueError):
            return None

    out = []
    for a in athletes:
        name = a.get("fullName") or a.get("displayName")
        if not name:
            continue
        pos = a.get("position")
        if isinstance(pos, dict):
            pos = pos.get("abbreviation") or pos.get("name")
        college = a.get("college")
        if isinstance(college, dict):
            college = college.get("name")
        bp = a.get("birthPlace") or {}
        born = ", ".join(x for x in (bp.get("city"), bp.get("state"),
                                     bp.get("country")) if x) or None
        exp = a.get("experience")
        if isinstance(exp, dict):
            exp = exp.get("years")
        status = a.get("status")
        if isinstance(status, dict):
            status = status.get("name")
        out.append({
            "espn_id": _int(a.get("id")),
            "team": team_tri,
            "player": name,
            "jersey": _int(a.get("jersey")),
            "position": pos,
            "height": a.get("displayHeight"),
            "weight": a.get("displayWeight"),
            "age": _int(a.get("age")),
            "birth_date": (a.get("dateOfBirth") or "")[:10] or None,
            "birth_place": born,
            "college": college,
            "experience_years": _int(exp),
            "status": status,
        })
    return out


def parse_news(articles: list[dict], team: str) -> list[dict]:
    items = []
    for a in articles:
        pub = a.get("published")
        title = a.get("headline") or ""
        desc = a.get("description") or ""
        link = ""
        try:
            link = a["links"]["web"]["href"]
        except (KeyError, TypeError):
            pass
        if not pub or not (title or desc):
            continue
        items.append({
            "published_at": pub, "source": "ESPN", "tier": "T2",
            "title": title, "text": (title + ". " + desc).strip(),
            "link": link, "team": team,
        })
    return items
