"""30 队静态信息（城市/坐标/海拔）+ 两套 tricode 命名空间映射。

注意存在两套缩写体系：
  - ESPN scoreboard:  GS / NO / SA / UTAH / WSH（本库的规范 tricode）
  - NBA 官方伤病报告 PDF 的 Matchup 列: GSW / NOP / SAS / UTA / WAS
全名字段（"Washington Wizards"）是两边的交集，作为主要映射键。
海拔为约值（米），只有 DEN/UTAH 对盘口有实质意义。
"""
from __future__ import annotations

# key = ESPN tricode
TEAMS: dict[str, dict] = {
    "ATL":  {"full": "Atlanta Hawks",         "city": "Atlanta",         "lat": 33.755, "lon": -84.390,  "alt": 320},
    "BOS":  {"full": "Boston Celtics",        "city": "Boston",          "lat": 42.366, "lon": -71.062,  "alt": 14},
    "BKN":  {"full": "Brooklyn Nets",         "city": "New York",        "lat": 40.683, "lon": -73.977,  "alt": 14},
    "CHA":  {"full": "Charlotte Hornets",     "city": "Charlotte",       "lat": 35.228, "lon": -80.842,  "alt": 229},
    "CHI":  {"full": "Chicago Bulls",         "city": "Chicago",         "lat": 41.882, "lon": -87.633,  "alt": 182},
    "CLE":  {"full": "Cleveland Cavaliers",   "city": "Cleveland",       "lat": 41.496, "lon": -81.688,  "alt": 199},
    "DAL":  {"full": "Dallas Mavericks",      "city": "Dallas",          "lat": 32.780, "lon": -96.802,  "alt": 131},
    "DEN":  {"full": "Denver Nuggets",        "city": "Denver",          "lat": 39.744, "lon": -104.996, "alt": 1609},
    "DET":  {"full": "Detroit Pistons",       "city": "Detroit",         "lat": 42.331, "lon": -83.046,  "alt": 183},
    "GS":   {"full": "Golden State Warriors", "city": "San Francisco",   "lat": 37.755, "lon": -122.419, "alt": 16},
    "HOU":  {"full": "Houston Rockets",       "city": "Houston",         "lat": 29.757, "lon": -95.367,  "alt": 15},
    "IND":  {"full": "Indiana Pacers",        "city": "Indianapolis",    "lat": 39.767, "lon": -86.167,  "alt": 218},
    "LAC":  {"full": "LA Clippers",           "city": "Los Angeles",     "lat": 33.920, "lon": -118.342, "alt": 30},
    "LAL":  {"full": "Los Angeles Lakers",    "city": "Los Angeles",     "lat": 34.043, "lon": -118.267, "alt": 30},
    "MEM":  {"full": "Memphis Grizzlies",     "city": "Memphis",         "lat": 35.140, "lon": -90.052,  "alt": 84},
    "MIA":  {"full": "Miami Heat",            "city": "Miami",           "lat": 25.782, "lon": -80.190,  "alt": 2},
    "MIL":  {"full": "Milwaukee Bucks",       "city": "Milwaukee",       "lat": 43.043, "lon": -87.917,  "alt": 193},
    "MIN":  {"full": "Minnesota Timberwolves","city": "Minneapolis",     "lat": 44.979, "lon": -93.276,  "alt": 264},
    "NO":   {"full": "New Orleans Pelicans",  "city": "New Orleans",     "lat": 29.952, "lon": -90.081,  "alt": 2},
    "NYK":  {"full": "New York Knicks",       "city": "New York",        "lat": 40.751, "lon": -73.993,  "alt": 14},
    "OKC":  {"full": "Oklahoma City Thunder", "city": "Oklahoma City",   "lat": 35.462, "lon": -97.522,  "alt": 366},
    "ORL":  {"full": "Orlando Magic",         "city": "Orlando",         "lat": 28.539, "lon": -81.384,  "alt": 31},
    "PHI":  {"full": "Philadelphia 76ers",    "city": "Philadelphia",    "lat": 39.901, "lon": -75.172,  "alt": 12},
    "PHX":  {"full": "Phoenix Suns",          "city": "Phoenix",         "lat": 33.447, "lon": -112.072, "alt": 331},
    "POR":  {"full": "Portland Trail Blazers","city": "Portland",        "lat": 45.532, "lon": -122.671, "alt": 15},
    "SAC":  {"full": "Sacramento Kings",      "city": "Sacramento",      "lat": 38.581, "lon": -121.494, "alt": 9},
    "SA":   {"full": "San Antonio Spurs",     "city": "San Antonio",     "lat": 29.427, "lon": -98.490,  "alt": 198},
    "TOR":  {"full": "Toronto Raptors",       "city": "Toronto",         "lat": 43.644, "lon": -79.379,  "alt": 76},
    "UTAH": {"full": "Utah Jazz",             "city": "Salt Lake City",  "lat": 40.769, "lon": -111.902, "alt": 1288},
    "WSH":  {"full": "Washington Wizards",    "city": "Washington",      "lat": 38.904, "lon": -77.023,  "alt": 6},
}

# 全名 -> ESPN tricode（PDF 的 Team 列和 ESPN 的 displayName 都用全名）
FULL_TO_TRICODE: dict[str, str] = {v["full"]: k for k, v in TEAMS.items()}
FULL_TO_TRICODE["Los Angeles Clippers"] = "LAC"   # 别名保险

# NBA 官方 PDF Matchup 列的 tricode -> ESPN tricode（只有这 5 个不同）
PDF_TC_TO_TRICODE: dict[str, str] = {
    "GSW": "GS", "NOP": "NO", "SAS": "SA", "UTA": "UTAH", "WAS": "WSH",
}


def full_to_tricode(name: str) -> str | None:
    """全名 -> ESPN tricode；未识别返回 None（调用方跳过并告警）。"""
    return FULL_TO_TRICODE.get((name or "").strip())
