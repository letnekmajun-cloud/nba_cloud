"""预测自动对账 + 战绩账本（analysis.sqlite，分析侧自有库）。

闭环：run_live 每次分析 → record_prediction 把机器档入库；
      collector 每抓完完赛比分 → grade_pending 自动对账出胜负与盈亏。

- 独赢：比分直接定胜负（NBA 无走盘）
- 让分：主队覆盖 = margin + spread_line > 0；==0 走盘；<0 客队覆盖
- 大小：总分与线比较；==0 走盘
- 盈亏：stake = Kelly 仓位（占 1 单位本金比例）；赢 = stake×(odds-1)，输 = -stake，走盘 = 0
- spread/total 的盘口线按「分析时刻 as_of」的报价取，绝不重算（点时诚实性）
"""
from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime

from nba_llm_pipeline import Game

from nba_data.provider import MarketDataMissing, StoreProvider
from nba_data.util import UTC, parse_iso, utc_iso

ANALYSIS_DB = os.getenv("NBA_ANALYSIS_DB", "analysis.sqlite")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS predictions(
  game_id TEXT NOT NULL, as_of TEXT NOT NULL, machine_json TEXT,
  saved_at TEXT, PRIMARY KEY(game_id, as_of));

CREATE TABLE IF NOT EXISTS bet_ledger(
  game_id TEXT NOT NULL, as_of TEXT NOT NULL, market TEXT, pick TEXT,
  odds REAL, stake REAL, outcome TEXT, profit REAL,
  score_home REAL, score_away REAL, graded_at TEXT,
  PRIMARY KEY(game_id, as_of, market, pick));
"""


def analysis_db(path: str = ANALYSIS_DB) -> sqlite3.Connection:
    con = sqlite3.connect(path, timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript(_SCHEMA)
    con.commit()
    return con


def record_prediction(game_id: str, as_of: str, machine_json: str,
                      path: str = ANALYSIS_DB) -> None:
    """run_live 每场分析完成后调用（与数据点时库的只读契约互不影响）。"""
    con = analysis_db(path)
    con.execute("INSERT OR REPLACE INTO predictions(game_id, as_of, machine_json, "
                "saved_at) VALUES(?,?,?,?)",
                (game_id, as_of, machine_json, utc_iso(datetime.now(UTC))))
    con.commit()
    con.close()


def _outcome(market: str, pick: str, sh: float, sa: float,
             spread_line: float, total_line: float) -> str:
    margin, total = sh - sa, sh + sa
    if market == "moneyline":
        home_won = margin > 0
        return "win" if (pick == "home") == home_won else "loss"
    if market == "spread":
        covered = margin + spread_line        # 主队让分线：主队覆盖 = margin+线 > 0
        if covered == 0:
            return "push"
        home_covers = covered > 0
        return "win" if (pick == "home") == home_covers else "loss"
    if market == "total":
        if total == total_line:
            return "push"
        over_wins = total > total_line
        return "win" if (pick == "over") == over_wins else "loss"
    raise ValueError(f"unknown market: {market}")


def _profit(stake: float, odds: float, outcome: str) -> float:
    if outcome == "push":
        return 0.0
    if outcome == "win":
        return round(stake * (odds - 1), 4)
    return round(-stake, 4)


def grade_pending(store) -> int:
    """给「已有完赛比分但尚未记账」的预测自动对账。返回本轮记账的注数。"""
    con = analysis_db()
    con.row_factory = sqlite3.Row
    provider = StoreProvider(store)
    graded = 0

    preds = con.execute("SELECT * FROM predictions ORDER BY as_of").fetchall()
    for p in preds:
        try:
            r = json.loads(p["machine_json"])
        except ValueError:
            continue
        bets = r.get("bets") or []
        if not bets:
            continue                            # 空建议无从记账
        try:
            row = store.game_by_id(p["game_id"])
            res = store.con.execute(
                "SELECT score_home, score_away FROM results WHERE game_id=?",
                (p["game_id"],)).fetchone()
        except Exception:
            continue
        if row is None or res is None or res["score_home"] is None:
            continue                            # 比分尚未入库 → 留待下一轮
        sh, sa = float(res["score_home"]), float(res["score_away"])
        game = Game(game_id=p["game_id"], home=row["home"], away=row["away"],
                    tipoff=parse_iso(row["tipoff_utc"]))
        as_of = parse_iso(p["as_of"])
        try:
            mk = provider.market(game, as_of)   # 分析时点的盘口线（点时语义）
        except (MarketDataMissing, Exception):
            continue                            # 无盘口线无法对让分/总分 → 跳过

        for b in bets:
            try:
                o = _outcome(b["market"], b["pick"], sh, sa,
                             mk.get("spread_line") or 0.0,
                             mk.get("total_line") or 0.0)
                stake = float(b.get("kelly_stake_frac") or 0.0)
                odds = float(b.get("odds") or 0.0)
                profit = _profit(stake, odds, o)
                con.execute(
                    "INSERT OR IGNORE INTO bet_ledger(game_id, as_of, market, pick, "
                    "odds, stake, outcome, profit, score_home, score_away, graded_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (p["game_id"], p["as_of"], b["market"], b["pick"],
                     odds, stake, o, profit, sh, sa,
                     utc_iso(datetime.now(UTC))))
                graded += 1
            except (KeyError, ValueError):
                continue
    con.commit()
    con.close()
    return graded


def _totals(con) -> dict:
    row = con.execute("""SELECT COUNT(*) n,
         COALESCE(SUM(CASE WHEN outcome='win' THEN 1 ELSE 0 END), 0) w,
         COALESCE(SUM(CASE WHEN outcome='loss' THEN 1 ELSE 0 END), 0) l,
         COALESCE(SUM(CASE WHEN outcome='push' THEN 1 ELSE 0 END), 0) p,
         ROUND(COALESCE(SUM(profit), 0), 3) units,
         ROUND(COALESCE(SUM(stake), 0), 3) risked
         FROM bet_ledger""").fetchone()
    roi = round(row["units"] / row["risked"], 4) if row["risked"] else 0.0
    return dict(row) | {"roi": roi}


def summary_text(store=None) -> str:
    """人类可读战绩（中文）。"""
    con = analysis_db()
    t = _totals(con)
    con.close()
    line = (f"战绩：{t['w']}胜 {t['l']}负 {t['p']}走（共 {t['n']} 注）｜"
            f"盈亏 {t['units']:+.2f} 单位｜有效风险 {t['risked']:.2f}｜"
            f"ROI {t['roi'] * 100:+.1f}%")
    if t["n"] == 0:
        return "战绩：暂无已完成对账的注（等比赛结束后自动结算）"
    return line


def summary_ascii(store=None) -> str:
    """给 ps1 弹窗用的 ASCII 单行（避免中文经 cmd 重定向变码）。"""
    con = analysis_db()
    t = _totals(con)
    con.close()
    return (f"RECORD W{t['w']}-L{t['l']}-P{t['p']} | units {t['units']:+.2f} | "
            f"ROI {t['roi'] * 100:+.1f}%")


def import_jsonl(jsonl_path: str) -> int:
    """把历史 results.jsonl 的机器档导入 analysis 库（补账一次性操作）。"""
    n = 0
    with open(jsonl_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            r = json.loads(line)
            record_prediction(r["game_id"], r["as_of"],
                              json.dumps(r, ensure_ascii=False))
            n += 1
    return n


def main() -> None:
    import argparse
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--summary", action="store_true", help="打印中文战绩并对账一次")
    ap.add_argument("--summary-ascii", action="store_true", help="ASCII 单行战绩（供弹窗）")
    ap.add_argument("--import-jsonl", help="从 results.jsonl 导入历史机器档")
    args = ap.parse_args()

    from nba_data.store import Store
    store = Store(os.getenv("NBA_DATA_DB", "nba.sqlite"), readonly=True)
    if args.import_jsonl:
        print(f"imported {import_jsonl(args.import_jsonl)} prediction record(s)")
    n = grade_pending(store)
    print(f"graded {n} new bet(s) this round")
    if args.summary:
        print(summary_text())
    if args.summary_ascii:
        print(summary_ascii())
    store.close()


if __name__ == "__main__":
    main()
