"""SQLite 点时库（point-in-time store）。

设计原则：
  1. 快照表（injury_reports / market_quotes / game_details / news_items）一律
     append-only、带时间戳，永不 UPDATE 旧行 —— 保证回测按 as_of 重放无泄漏。
  2. games / teams 是参考数据，允许 upsert。
  3. 所有时间字段统一 util.utc_iso() 格式（UTC + 秒 + '+00:00'），
     字符串比较即时间比较。
"""
from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timedelta

from .teams import TEAMS
from .util import UTC, utc_iso

DEFAULT_DB = os.getenv("NBA_DATA_DB", "nba.sqlite")

SCHEMA = """
CREATE TABLE IF NOT EXISTS games(
  game_id     TEXT PRIMARY KEY,   -- ESPN event id，如 "401909922"
  tipoff_utc  TEXT NOT NULL,
  home        TEXT NOT NULL,      -- ESPN tricode
  away        TEXT NOT NULL,
  venue       TEXT,
  venue_city  TEXT,
  status      TEXT,               -- pre / in / post
  espn_date   TEXT,               -- 采集时查询的 ET 日期（参考用）
  updated_at  TEXT);

CREATE TABLE IF NOT EXISTS teams(
  tricode   TEXT PRIMARY KEY,
  espn_id   INTEGER,
  full_name TEXT, city TEXT, lat REAL, lon REAL, alt REAL);

CREATE TABLE IF NOT EXISTS injury_reports(
  report_ts  TEXT NOT NULL,       -- 报告发布时刻（UTC iso，来自 PDF 文件名）
  game_date  TEXT NOT NULL,       -- 行内 Game Date（该行针对哪天的比赛，ET 日期）
  matchup    TEXT,                -- 如 ATL@WAS（PDF tricode 原样保留）
  team       TEXT NOT NULL,       -- 球队全名（PDF 原样）
  player     TEXT NOT NULL,
  status     TEXT,                -- Out/Doubtful/Questionable/Probable/Available
  reason     TEXT,
  fetched_at TEXT,
  PRIMARY KEY(report_ts, game_date, team, player));

CREATE TABLE IF NOT EXISTS news_items(
  link_hash    TEXT PRIMARY KEY,  -- sha1(link 或 title)
  published_at TEXT,
  source       TEXT,              -- "ESPN"
  tier         TEXT,              -- 证据等级 T1-T4（采集时定，不让 LLM 猜）
  title        TEXT,
  text         TEXT,
  link         TEXT,
  team         TEXT,              -- 按哪支队的查询抓到的（ESPN tricode）
  fetched_at   TEXT);
CREATE TABLE IF NOT EXISTS news_teams(
  link_hash TEXT NOT NULL, team TEXT NOT NULL, fetched_at TEXT,
  PRIMARY KEY(link_hash, team));
CREATE INDEX IF NOT EXISTS idx_news_team_time ON news_items(team, published_at);

CREATE TABLE IF NOT EXISTS market_quotes(
  game_id    TEXT NOT NULL,
  book       TEXT NOT NULL,       -- "draftkings"
  fetched_at TEXT NOT NULL,
  spread_line      REAL,          -- 主队视角让分（主让4.5 = -4.5）
  total_line       REAL,
  home_odds        REAL,          -- 十进制
  away_odds        REAL,
  open_spread_line REAL,          -- ESPN 记录的开盘
  open_total_line  REAL,
  open_home_odds   REAL,
  open_away_odds   REAL,
  spread_home_odds REAL,
  spread_away_odds REAL,
  over_odds        REAL,
  under_odds       REAL,
  PRIMARY KEY(game_id, book, fetched_at));

CREATE TABLE IF NOT EXISTS game_details(
  game_id        TEXT NOT NULL,
  fetched_at     TEXT NOT NULL,
  officials      TEXT,            -- JSON 数组（裁判，赛前当天才有）
  injuries_json  TEXT,            -- ESPN summary 伤病兜底（JSON 数组）
  PRIMARY KEY(game_id, fetched_at));

CREATE TABLE IF NOT EXISTS players(
  espn_id        INTEGER PRIMARY KEY,
  team           TEXT NOT NULL,     -- ESPN tricode（随交易更新）
  player         TEXT NOT NULL,
  jersey         INTEGER,
  position       TEXT,              -- G / F / C 等（ESPN abbreviation）
  height         TEXT,              -- 如 6' 10"
  weight         TEXT,              -- 如 240 lbs
  age            INTEGER,
  birth_date     TEXT,
  birth_place    TEXT,
  college        TEXT,
  experience_years INTEGER,
  status         TEXT,              -- Active / Injured Reserve 等
  updated_at     TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS team_stats(
  game_id  TEXT NOT NULL,
  team     TEXT NOT NULL,
  fgm      INTEGER, fga INTEGER,
  tpm      INTEGER, tpa INTEGER,
  ftm      INTEGER, fta INTEGER,
  off_reb  INTEGER, def_reb INTEGER, tot_reb INTEGER,
  assists  INTEGER, steals INTEGER, blocks INTEGER, turnovers INTEGER,
  fouls    INTEGER, paint_points INTEGER, fast_break_points INTEGER,
  fetched_at TEXT,
  PRIMARY KEY(game_id, team));

CREATE TABLE IF NOT EXISTS game_lineups_raw(
  game_id     TEXT PRIMARY KEY,   -- 临场阵容原始捕获（结构待真实样本后解析）
  fetched_at  TEXT,
  lineups_json TEXT);

CREATE TABLE IF NOT EXISTS player_games(
  game_id  TEXT NOT NULL,
  team     TEXT NOT NULL,        -- ESPN tricode
  player   TEXT NOT NULL,
  minutes  REAL,
  points   REAL,
  fgm      REAL,                 -- 投中（使用率/效率因子原料）
  fga      REAL,                 -- 出手
  ftm      REAL,
  fta      REAL,
  tov      REAL,                 -- 失误
  starter  INTEGER,              -- 1=首发（推断首发名单的历史依据）
  PRIMARY KEY(game_id, team, player));

CREATE TABLE IF NOT EXISTS results(
  game_id    TEXT PRIMARY KEY,    -- 已完赛比赛（status=post）的最终比分
  score_home REAL, score_away REAL,
  updated_at TEXT,
  first_seen TEXT);               -- 比分首次入库时刻（点时可见性；updated_at 会被刷新，不能用）

CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
"""


class Store:
    def __init__(self, path: str = DEFAULT_DB, readonly: bool = False):
        self.path = path
        if readonly:
            # 分析侧专用：物理只读，防止误写破坏快照表（append-only 语义）。
            # 需要写库（建表/写快照）请用 collector.py。
            self.con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=30)
            self.con.row_factory = sqlite3.Row
            return
        self.con = sqlite3.connect(path, timeout=30)
        self.con.row_factory = sqlite3.Row
        self.con.execute("PRAGMA journal_mode=WAL")
        self.con.executescript(SCHEMA)
        self._migrate()
        self.con.commit()
        self._seed_teams()

    def _migrate(self) -> None:
        """老库平滑升级（只加列，不动已有数据）。"""
        self.con.execute("INSERT OR IGNORE INTO news_teams(link_hash, team, fetched_at) SELECT link_hash, team, fetched_at FROM news_items WHERE team IS NOT NULL")
        if "first_seen" not in self._cols("results"):
            self.con.execute("ALTER TABLE results ADD COLUMN first_seen TEXT")
        if "fga" not in self._cols("player_games"):
            for col in ("fgm", "fga", "ftm", "fta", "tov"):
                self.con.execute(f"ALTER TABLE player_games ADD COLUMN {col} REAL")
        if "starter" not in self._cols("player_games"):
            self.con.execute("ALTER TABLE player_games ADD COLUMN starter INTEGER")

    def _cols(self, table: str) -> list[str]:
        return [r[1] for r in self.con.execute(f"PRAGMA table_info({table})")]

    def close(self) -> None:
        self.con.close()

    def _seed_teams(self) -> None:
        for tc, t in TEAMS.items():
            self.con.execute(
                "INSERT INTO teams(tricode, full_name, city, lat, lon, alt) VALUES(?,?,?,?,?,?) "
                "ON CONFLICT(tricode) DO UPDATE SET full_name=excluded.full_name, "
                "city=excluded.city, lat=excluded.lat, lon=excluded.lon, alt=excluded.alt",
                (tc, t["full"], t["city"], t["lat"], t["lon"], t["alt"]))
        self.con.commit()

    # ================= 写入 =================
    def upsert_game(self, game_id: str, tipoff_utc: str, home: str, away: str,
                    venue: str | None, venue_city: str | None, status: str | None,
                    espn_date: str | None) -> None:
        self.con.execute(
            """INSERT INTO games(game_id, tipoff_utc, home, away, venue, venue_city,
                                 status, espn_date, updated_at)
               VALUES(?,?,?,?,?,?,?,?,?)
               ON CONFLICT(game_id) DO UPDATE SET tipoff_utc=excluded.tipoff_utc,
                 home=excluded.home, away=excluded.away, venue=excluded.venue,
                 venue_city=excluded.venue_city, status=excluded.status,
                 espn_date=excluded.espn_date, updated_at=excluded.updated_at""",
            (game_id, tipoff_utc, home, away, venue, venue_city, status, espn_date,
             utc_iso(datetime.now(UTC))))
        self.con.commit()

    def set_team_espn_id(self, tricode: str, espn_id: int) -> None:
        self.con.execute("UPDATE teams SET espn_id=? WHERE tricode=?", (espn_id, tricode))
        self.con.commit()

    def add_injury_rows(self, report_ts: str, rows: list[dict], fetched_at: str) -> int:
        """append-only：同一报告的同一行只记第一次（保留最早的 fetched_at）。返回新增行数。"""
        before = self.con.total_changes
        self.con.executemany(
            """INSERT OR IGNORE INTO injury_reports(report_ts, game_date, matchup, team,
                    player, status, reason, fetched_at)
               VALUES(?,?,?,?,?,?,?,?)""",
            [(report_ts, r["game_date"], r["matchup"], r["team"], r["player"],
              r["status"], r["reason"], fetched_at) for r in rows])
        self.con.commit()
        return self.con.total_changes - before

    def add_news_items(self, items: list[dict], fetched_at: str) -> int:
        import hashlib
        new = 0
        for it in items:
            h = hashlib.sha1((it.get("link") or it.get("title") or "").encode()).hexdigest()
            cur = self.con.execute(
                "INSERT OR IGNORE INTO news_items(link_hash, published_at, source, tier, "
                "title, text, link, team, fetched_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (h, it["published_at"], it.get("source", ""), it.get("tier", "T4"),
                 it.get("title", ""), it.get("text", ""), it.get("link", ""),
                 it.get("team"), fetched_at))
            new += cur.rowcount
            if it.get("team"):
                self.con.execute("INSERT OR IGNORE INTO news_teams(link_hash, team, fetched_at) VALUES(?,?,?)", (h, it["team"], fetched_at))
        self.con.commit()
        return new

    def add_market_quote(self, game_id: str, book: str, fetched_at: str, **q) -> None:
        cols = ["spread_line", "total_line", "home_odds", "away_odds", "open_spread_line",
                "open_total_line", "open_home_odds", "open_away_odds",
                "spread_home_odds", "spread_away_odds", "over_odds", "under_odds"]
        vals = [q.get(c) for c in cols]
        self.con.execute(
            f"INSERT OR REPLACE INTO market_quotes(game_id, book, fetched_at, "
            f"{','.join(cols)}) VALUES(?,?,?,{','.join('?' * len(cols))})",
            [game_id, book, fetched_at, *vals])
        self.con.commit()

    def add_game_details(self, game_id: str, fetched_at: str,
                         officials: str | None, injuries_json: str | None) -> None:
        self.con.execute(
            "INSERT OR REPLACE INTO game_details(game_id, fetched_at, officials, injuries_json) "
            "VALUES(?,?,?,?)", (game_id, fetched_at, officials, injuries_json))
        self.con.commit()

    def add_team_stats(self, game_id: str, rows: list[dict], fetched_at: str) -> int:
        """球队级统计（按期幂等：同场同队覆盖）。"""
        before = self.con.total_changes
        self.con.executemany(
            """INSERT INTO team_stats(game_id, team, fgm, fga, tpm, tpa, ftm, fta,
                   off_reb, def_reb, tot_reb, assists, steals, blocks, turnovers,
                   fouls, paint_points, fast_break_points, fetched_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(game_id, team) DO UPDATE SET
                 fgm=excluded.fgm, fga=excluded.fga, tpm=excluded.tpm,
                 tpa=excluded.tpa, ftm=excluded.ftm, fta=excluded.fta,
                 off_reb=excluded.off_reb, def_reb=excluded.def_reb,
                 tot_reb=excluded.tot_reb, assists=excluded.assists,
                 steals=excluded.steals, blocks=excluded.blocks,
                 turnovers=excluded.turnovers, fouls=excluded.fouls,
                 paint_points=excluded.paint_points,
                 fast_break_points=excluded.fast_break_points,
                 fetched_at=excluded.fetched_at""",
            [(game_id, r["team"], r.get("fgm"), r.get("fga"), r.get("tpm"), r.get("tpa"),
              r.get("ftm"), r.get("fta"), r.get("off_reb"), r.get("def_reb"),
              r.get("tot_reb"), r.get("assists"), r.get("steals"), r.get("blocks"),
              r.get("turnovers"), r.get("fouls"), r.get("paint_points"),
              r.get("fast_break_points"), fetched_at) for r in rows if r.get("team")])
        self.con.commit()
        return self.con.total_changes - before

    def upsert_players(self, rows: list[dict], updated_at: str) -> int:
        """球队名单静态档案（按 espn_id upsert；交易后 team 会随之更新）。"""
        before = self.con.total_changes
        self.con.executemany(
            """INSERT INTO players(espn_id, team, player, jersey, position, height,
                   weight, age, birth_date, birth_place, college, experience_years,
                   status, updated_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(espn_id) DO UPDATE SET
                 team=excluded.team, player=excluded.player, jersey=excluded.jersey,
                 position=excluded.position, height=excluded.height,
                 weight=excluded.weight, age=excluded.age,
                 birth_date=excluded.birth_date, birth_place=excluded.birth_place,
                 college=excluded.college, experience_years=excluded.experience_years,
                 status=excluded.status, updated_at=excluded.updated_at""",
            [(r["espn_id"], r["team"], r["player"], r.get("jersey"), r.get("position"),
              r.get("height"), r.get("weight"), r.get("age"), r.get("birth_date"),
              r.get("birth_place"), r.get("college"), r.get("experience_years"),
              r.get("status"), updated_at) for r in rows
             if r.get("espn_id")])
        self.con.commit()
        return self.con.total_changes - before

    def add_player_games(self, game_id: str, rows: list[dict]) -> int:
        before = self.con.total_changes
        self.con.executemany(
            """INSERT OR IGNORE INTO player_games(game_id, team, player, minutes, points,
                   fgm, fga, ftm, fta, tov, starter)
               VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            [(game_id, r["team"], r["player"], r["minutes"], r["points"],
              r.get("fgm"), r.get("fga"), r.get("ftm"), r.get("fta"), r.get("tov"),
              r.get("starter")) for r in rows])
        self.con.commit()
        return self.con.total_changes - before

    def upsert_result(self, game_id: str, score_home: float, score_away: float) -> None:
        now_dt = datetime.now(UTC)
        now = utc_iso(now_dt)
        # 保留真实首次采集时间，避免向历史时点回填未来信息。
        now_first = now
        self.con.execute(
            "INSERT INTO results(game_id, score_home, score_away, updated_at, first_seen) "
            "VALUES(?,?,?,?,?) "
            "ON CONFLICT(game_id) DO UPDATE SET score_home=excluded.score_home, "
            "score_away=excluded.score_away, updated_at=excluded.updated_at",
            (game_id, score_home, score_away, now, now_first))
        self.con.commit()

    def rating_results(self, since_iso: str, as_of_iso: str) -> list[sqlite3.Row]:
        """力量评级与回测用的历史比赛结果。
        点时规则：开赛早于 as_of，且比分在 as_of 之前已入库（first_seen<=as_of）。
        只看开赛时间不够——as_of 之前开赛、之后才打完的比赛，其最终比分当时不可见。
        first_seen 为空的老数据（升级前入库）退化为只按开赛时间判断。"""
        seen_clause = "AND r.first_seen IS NOT NULL AND r.first_seen<=?" \
            if "first_seen" in self._cols("results") else ""
        args: list = [since_iso, as_of_iso]
        if seen_clause:
            args.append(as_of_iso)
        return self.con.execute(
            f"""SELECT g.game_id, g.tipoff_utc, g.home, g.away, r.score_home, r.score_away
               FROM results r JOIN games g ON g.game_id = r.game_id
               WHERE g.tipoff_utc>=? AND g.tipoff_utc<? AND r.score_home IS NOT NULL
                 AND r.score_away IS NOT NULL {seen_clause}
               ORDER BY g.tipoff_utc""", args).fetchall()

    def set_meta(self, key: str, value: str) -> None:
        self.con.execute("INSERT OR REPLACE INTO meta(key, value) VALUES(?,?)", (key, value))
        self.con.commit()

    # ================= 查询（全部 as_of 感知） =================
    def games_in_window(self, t0_iso: str, t1_iso: str, status: str | None = None) -> list[sqlite3.Row]:
        sql = "SELECT * FROM games WHERE tipoff_utc>=? AND tipoff_utc<=?"
        args: list = [t0_iso, t1_iso]
        if status:
            sql += " AND status=?"
            args.append(status)
        sql += " ORDER BY tipoff_utc"
        return self.con.execute(sql, args).fetchall()

    def game_by_id(self, game_id: str) -> sqlite3.Row | None:
        return self.con.execute("SELECT * FROM games WHERE game_id=?", (game_id,)).fetchone()

    def market_history(self, game_id: str, book: str, as_of_iso: str) -> list[sqlite3.Row]:
        return self.con.execute(
            "SELECT * FROM market_quotes WHERE game_id=? AND book=? AND fetched_at<=? "
            "ORDER BY fetched_at", (game_id, book, as_of_iso)).fetchall()

    def latest_market(self, game_id: str, book: str, as_of_iso: str) -> sqlite3.Row | None:
        rows = self.market_history(game_id, book, as_of_iso)
        return rows[-1] if rows else None

    def injury_rows(self, game_date: str, team_fulls: tuple[str, str], as_of_iso: str) -> list[sqlite3.Row]:
        """该 ET 日期、这两支球队，取 as_of 前最后一次报告里的行。"""
        return self.con.execute(
            """SELECT * FROM injury_reports
               WHERE game_date=? AND team IN (?,?) AND report_ts<=? AND fetched_at<=?
                 AND report_ts=(SELECT MAX(ir2.report_ts) FROM injury_reports ir2
                                WHERE ir2.game_date=? AND ir2.team IN (?,?) AND ir2.report_ts<=? AND ir2.fetched_at<=?)
               ORDER BY team, player""",
            (game_date, *team_fulls, as_of_iso, as_of_iso, game_date, *team_fulls, as_of_iso, as_of_iso)).fetchall()

    def news_for_teams(self, teams: tuple[str, str], as_of_iso: str, since_iso: str,
                       limit: int = 40) -> list[sqlite3.Row]:
        """点时：既要在 as_of 前发布，也要在 as_of 前已被我们抓到（fetched_at）。
        否则回测会读到当时还没入库的新闻。

        news_teams 是后加的表（一条新闻可归属多队）。分析侧是只读连接、不会建表，
        所以遇到还没迁移过的旧库要回退到旧的单队字段，不能让整轮分析崩掉。"""
        if self._cols("news_teams"):
            return self.con.execute(
                "SELECT DISTINCT n.* FROM news_items n JOIN news_teams nt ON n.link_hash=nt.link_hash "
                "WHERE nt.team IN (?,?) AND n.published_at<=? AND n.published_at>=? "
                "AND nt.fetched_at<=? ORDER BY n.published_at DESC LIMIT ?",
                (*teams, as_of_iso, since_iso, as_of_iso, limit)).fetchall()
        return self.con.execute(
            "SELECT * FROM news_items WHERE team IN (?,?) AND published_at<=? AND published_at>=? "
            "AND (fetched_at IS NULL OR fetched_at<=?) "
            "ORDER BY published_at DESC LIMIT ?",
            (*teams, as_of_iso, since_iso, as_of_iso, limit)).fetchall()

    def last_game_before(self, tricode: str, before_iso: str) -> sqlite3.Row | None:
        return self.con.execute(
            "SELECT * FROM games WHERE tipoff_utc<? AND (home=? OR away=?) "
            "ORDER BY tipoff_utc DESC LIMIT 1", (before_iso, tricode, tricode)).fetchone()

    def latest_game_details(self, game_id: str, as_of_iso: str) -> sqlite3.Row | None:
        return self.con.execute(
            "SELECT * FROM game_details WHERE game_id=? AND fetched_at<=? "
            "ORDER BY fetched_at DESC LIMIT 1", (game_id, as_of_iso)).fetchone()

    def upcoming_teams(self, t0_iso: str, t1_iso: str) -> list[str]:
        rows = self.con.execute(
            "SELECT DISTINCT home AS t FROM games WHERE tipoff_utc BETWEEN ? AND ? "
            "UNION SELECT DISTINCT away FROM games WHERE tipoff_utc BETWEEN ? AND ?",
            (t0_iso, t1_iso, t0_iso, t1_iso)).fetchall()
        return sorted(r["t"] for r in rows)

    def team_espn_id(self, tricode: str) -> int | None:
        r = self.con.execute("SELECT espn_id FROM teams WHERE tricode=?", (tricode,)).fetchone()
        return r["espn_id"] if r else None

    def meta(self, key: str) -> str | None:
        r = self.con.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return r["value"] if r else None
