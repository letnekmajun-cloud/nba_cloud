"""把云端（或任何副本）的点时库合并进本地 nba.sqlite。

合并规则（幂等，可重复执行）：
  - 快照表（injury_reports / market_quotes / game_details / news_items / meta）：
    append-only + 主键唯一，INSERT OR IGNORE —— 谁缺了谁补上，已有的不动。
  - 参考表 games：同一场以 updated_at 较新的一方为准（比赛状态 pre→post、改期都会同步）。
  - results：比分以本地为准（先入为主），缺的补上；first_seen 取两边较早者。
  - teams：以本地为准（含本地 espn_id）。
  - 按「两边都有的列」合并，不依赖列顺序，源库比本地旧/新一个版本都不会错位。

用法（云端快照在 data 分支，sync_cloud.bat 已封装下面三步）：
  git fetch origin data
  git show origin/data:nba.sqlite > nba_cloud.sqlite
  python -m nba_data.merge_db --from nba_cloud.sqlite
"""
from __future__ import annotations

import argparse
import sqlite3

from .store import Store

SNAPSHOT_TABLES = ["teams", "injury_reports", "news_items", "market_quotes",
                   "game_details", "meta"]


def _cols(con: sqlite3.Connection, schema: str, table: str) -> list[str]:
    return [r[1] for r in con.execute(f"PRAGMA {schema}.table_info({table})")]


def _common(con: sqlite3.Connection, table: str) -> list[str]:
    src = set(_cols(con, "src", table))
    return [c for c in _cols(con, "main", table) if c in src]


def merge(from_path: str, into_path: str) -> dict[str, int]:
    Store(into_path).close()          # 确保目标库已建表并升级到最新结构
    con = sqlite3.connect(into_path, timeout=60)
    con.execute("PRAGMA foreign_keys=OFF")
    con.execute("ATTACH DATABASE ? AS src", (from_path,))
    src_tables = {r[0] for r in con.execute(
        "SELECT name FROM src.sqlite_master WHERE type='table'")}
    added: dict[str, int] = {}

    def run(table: str, sql: str) -> None:
        before = con.total_changes
        con.execute(sql)
        added[table] = con.total_changes - before
        print(f"  {table}: +{added[table]}")

    for t in SNAPSHOT_TABLES:
        if t not in src_tables:
            print(f"  {t}: not in source, skip")
            continue
        cols = ",".join(_common(con, t))
        where = ""
        if t == "meta":
            # 只合并探测缓存（injmiss/injok）；心跳与连击告警状态属于各自的运行环境，不跨库搬运
            where = (" WHERE key NOT LIKE 'streak%' AND key NOT LIKE 'alert%' "
                     "AND key != 'last_collect'")
        run(t, f"INSERT OR IGNORE INTO main.{t}({cols}) SELECT {cols} FROM src.{t}{where}")

    if "games" in src_tables:
        cols = _common(con, "games")
        col_list = ",".join(cols)
        sets = ",".join(f"{c}=excluded.{c}" for c in cols if c != "game_id")
        run("games",
            f"INSERT INTO main.games({col_list}) SELECT {col_list} FROM src.games WHERE true "
            f"ON CONFLICT(game_id) DO UPDATE SET {sets} "
            f"WHERE COALESCE(excluded.updated_at,'') > COALESCE(games.updated_at,'')")

    if "results" in src_tables:
        cols = _common(con, "results")
        col_list = ",".join(cols)
        run("results", f"INSERT OR IGNORE INTO main.results({col_list}) "
                       f"SELECT {col_list} FROM src.results")
        if "first_seen" in cols:
            # 同一场两边都有时，first_seen 取较早的（更接近真实的"首次可见"时刻）
            con.execute(
                "UPDATE main.results SET first_seen = (SELECT s.first_seen FROM src.results s "
                "WHERE s.game_id = main.results.game_id) "
                "WHERE EXISTS (SELECT 1 FROM src.results s WHERE s.game_id = main.results.game_id "
                "AND s.first_seen IS NOT NULL AND (main.results.first_seen IS NULL "
                "OR s.first_seen < main.results.first_seen))")

    con.commit()
    con.execute("DETACH DATABASE src")
    con.close()
    return added


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--from", dest="from_path", required=True, help="云端快照库路径（只读）")
    ap.add_argument("--into", dest="into_path", default="nba.sqlite", help="本地主库")
    args = ap.parse_args()
    merge(args.from_path, args.into_path)


if __name__ == "__main__":
    main()
