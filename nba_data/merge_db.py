"""把云端（或任何副本）的点时库合并进本地 nba.sqlite。

设计基础：所有快照表都是 append-only + 主键唯一，所以 INSERT OR IGNORE
天然幂等——同一条数据在本地已存在就跳过，任何一边缺的都会补上。

用法（应先 git fetch 拿到云端最新库）：
  git fetch origin
  git show origin/main:nba.sqlite > nba_cloud.sqlite
  python -m nba_data.merge_db --from nba_cloud.sqlite
"""
from __future__ import annotations

import argparse
import sqlite3

# 合并顺序无要求（外键无约束）；teams 参考数据以本地为准（OR IGNORE 不覆盖）
TABLES = ["games", "teams", "results", "injury_reports", "news_items",
          "market_quotes", "game_details", "meta"]


def merge(from_path: str, into_path: str) -> None:
    con = sqlite3.connect(into_path, timeout=60)
    con.execute("PRAGMA foreign_keys=OFF")
    con.execute(f"ATTACH DATABASE '{from_path}' AS src")
    src_tables = {r[0] for r in con.execute(
        "SELECT name FROM src.sqlite_master WHERE type='table'")}
    for t in TABLES:
        if t not in src_tables:
            print(f"  {t}: not in source, skip")
            continue
        cur = con.execute(f"INSERT OR IGNORE INTO main.{t} SELECT * FROM src.{t}")
        print(f"  {t}: +{cur.rowcount}")
    con.commit()
    con.execute("DETACH DATABASE src")
    con.close()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--from", dest="from_path", required=True, help="云端快照库路径（只读）")
    ap.add_argument("--into", dest="into_path", default="nba.sqlite", help="本地主库")
    args = ap.parse_args()
    merge(args.from_path, args.into_path)


if __name__ == "__main__":
    main()
