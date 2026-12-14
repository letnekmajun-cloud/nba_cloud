"""采集器 CLI —— 把各源数据写入点时库（append-only）。

用法（在项目根目录执行）：
  python collector.py games        # 刷新赛程（昨天/今天/明天的 ET 日期）
  python collector.py results --results-days 45   # 回填完赛比分（首次建仓）
  python collector.py summaries    # 拉未来 36h 内赛前比赛的盘口+裁判+伤病兜底
  python collector.py check-espn-injuries  # 独立检查 ESPN 伤停（不请求 NBA 官方 PDF）
  python collector.py injuries     # 探测并解析官方伤病报告 PDF（今天+昨天）
  python collector.py news         # 拉未来 48h 有比赛球队的新闻
  python collector.py all          # 依序执行以上全部

建议节奏（对应流水线 SNAPSHOTS 24h/3h/90m/30m，用任务计划程序）：
  每 30 分钟: python collector.py all
  盘口历史(move_log)靠反复抓 summaries 积累；越早开始跑，回测数据越厚。
"""
from __future__ import annotations

import argparse
import json
import os
import time
from datetime import datetime, timedelta, timezone

# .env 提前加载（NBA_DATA_DB / NBA_DB 等在模块 import 与 main() 里都要用）
from nba_data.dotenv import load_dotenv

load_dotenv()

from nba_data import espn, injpdf
from nba_data import alerts
from nba_data import bdl
from nba_data.store import Store
from nba_data.util import et_now, parse_iso, utc_iso

# 本轮各源真实失败计数（网络错误/解析异常才算；"未发布/无数据"不算）
STATS: dict[str, int] = {"games": 0, "results": 0, "summaries": 0, "injuries": 0,
                         "news": 0, "boxscores": 0, "teamstats": 0, "players": 0}
LAST_ERR: dict[str, str] = {}
BDL_RECENT_DAYS = 3          # BDL 只对最近几天兜底/校验（免费档限速，旧日期没必要）


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _fail(source: str, msg: str) -> None:
    """记一次真实失败（计入连击告警）并打印。"""
    STATS[source] += 1
    LAST_ERR[source] = msg
    print(msg)


def cmd_games(store: Store, lookback: int = 1, lookahead: int = 2) -> None:
    et = et_now()
    days = [et.date() + timedelta(days=off)
            for off in range(-lookback, lookahead + 1)]
    n = 0
    espn_ids: dict[str, int] = {}
    for d in days:
        try:
            evs = espn.fetch_scoreboard(d.strftime("%Y%m%d"))
        except Exception as e:
            _fail("games", f"games: {d} fetch fail: {type(e).__name__} {e}")
            continue
        for g in espn.parse_games(evs):
            store.upsert_game(g["game_id"], utc_iso(parse_iso(g["tipoff_utc"])),
                              g["home"], g["away"], g["venue"], g["venue_city"],
                              g["status"], d.isoformat())
            espn_ids.update(g["espn_ids"])
            n += 1
        time.sleep(0.4)
    # espn_id 也可以从 /teams 拿一次，双保险
    for tid, tc, _full in espn.fetch_teams():
        espn_ids.setdefault(tc, tid)
    for tc, tid in espn_ids.items():
        try:
            store.set_team_espn_id(tc, tid)
        except Exception as e:
            print(f"[warn] set_team_espn_id({tc}, {tid}) failed: {type(e).__name__}: {e}")
    print(f"games: upserted {n} game(s) across {len(days)} ET date(s)")


def cmd_results(store: Store, days: int = 3) -> None:
    """回填/增量更新完赛比分（status=post）。首次建仓建议 --days 45。
    顺带把历史日期的 games 也补进库（rest/背靠背计算需要它们）。
    含今天（ET 日期偏移 0），保证当天完赛/滚球中的比分晚间可见。"""
    et = et_now()
    dates = [et.date() + timedelta(days=off) for off in range(-days, 1)]
    n_games = 0
    for d in dates:
        try:
            evs = espn.fetch_scoreboard(d.strftime("%Y%m%d"))
        except Exception as e:
            _fail("results", f"results: {d} fetch fail: {type(e).__name__} {e}")
            continue
        for g in espn.parse_games(evs):
            store.upsert_game(g["game_id"], utc_iso(parse_iso(g["tipoff_utc"])),
                              g["home"], g["away"], g["venue"], g["venue_city"],
                              g["status"], d.isoformat())
            n_games += 1
            if g["status"] == "post" and g["score_home"] is not None:
                store.upsert_result(g["game_id"], g["score_home"], g["score_away"])
        time.sleep(0.4)
    n_res = store.con.execute("SELECT COUNT(*) n FROM results").fetchone()["n"]
    print(f"results: upserted {n_games} game(s) from {days + 1} ET date(s); "
          f"results table now has {n_res} game(s)")
    # BDL 双通道：兜底（ESPN 漏的部分补上）+ 交叉校验（比分不一致时告警）
    if bdl.enabled():
        n_bdl = 0
        for d in dates[-BDL_RECENT_DAYS:]:
            n_bdl += bdl.fetch_final_scores(store, d.isoformat())
        print(f"results: BDL pass processed {n_bdl} fill(s)/check(s)")
    # 自动对账：新比分入库后立即同步结算 A/B 待账预测
    try:
        from nba_data.grading import grade_all
        res = grade_all(store)
        if res["a"] or res["b"]:
            print(f"grading: settled A={res['a']} B={res['b']} bet(s)")
    except Exception as e:
        print(f"grading: failed {type(e).__name__} {e}")


def cmd_summaries(store: Store, hours: int = 36) -> dict:
    now = _now()
    games = store.games_in_window(utc_iso(now), utc_iso(now + timedelta(hours=hours)),
                                  status="pre")
    print(f"summaries: {len(games)} pre-game(s) within {hours}h")
    raw_total = valid_total = checked = failures = 0
    for g in games:
        try:
            s = espn.fetch_summary(g["game_id"])
        except Exception as e:
            _fail("summaries", f"  [{g['game_id']}] fetch fail: {type(e).__name__} {e}")
            continue
        try:
            raw, valid, parsed = inspect_espn_injuries(s)
            checked += 1
            raw_total += raw
            valid_total += valid
            if valid < raw:
                failures += 1
                print(f"  [{g['game_id']}] ESPN injury parse mismatch: {valid}/{raw}")
            mk = espn.parse_market(s)
            if mk:
                book = mk.pop("book")
                store.add_market_quote(g["game_id"], book, utc_iso(now), **mk)
            store.add_game_details(
                g["game_id"], utc_iso(now),
                officials=json.dumps(espn.parse_officials(s), ensure_ascii=False),
                injuries_json=json.dumps(parsed, ensure_ascii=False))
        except Exception as e:      # 单场解析异常（接口改版/脏数据）不拖垮整轮
            failures += 1
            _fail("summaries", f"  [{g['game_id']}] parse fail: {type(e).__name__} {e}")
            continue
        tag = "no odds" if not mk else \
            f"spread={mk['spread_line']} total={mk['total_line']} ml={mk['home_odds']}/{mk['away_odds']}"
        print(f"  [{g['game_id']}] {g['away']}@{g['home']} {tag}")
        time.sleep(0.6)
    if checked or failures:
        state = {"at": utc_iso(now), "games": checked, "raw": raw_total,
                 "valid": valid_total, "failures": failures}
        store.set_meta("espn_injury_health", json.dumps(state))
        if failures or raw_total:
            alerts.record(store, "espn_injuries", int(bool(failures)),
                          f"ESPN 伤停解析异常：{valid_total}/{raw_total}，异常场次 {failures}")
        print(f"ESPN injuries: games={checked} raw={raw_total} usable={valid_total} errors={failures}")
    return {"games": checked, "raw": raw_total, "valid": valid_total, "failures": failures}


def inspect_espn_injuries(summary: dict) -> tuple[int, int, list[dict]]:
    """统计可核对的原始记录及报告可用记录，结构异常不能伪装成空列表。"""
    blocks = summary.get("injuries")
    if blocks is None:
        blocks = []
    if not isinstance(blocks, list):
        raise ValueError("ESPN injuries is not a list")
    raw = 0
    for block in blocks:
        if not isinstance(block, dict):
            raise ValueError("ESPN injury team block is not an object")
        entries = block.get("injuries", block.get("athletes"))
        if not isinstance(entries, list):
            raise ValueError("ESPN injury team list missing or invalid")
        raw += len(entries)
    parsed = espn.parse_injuries_fallback(summary)
    from nba_data.teams import full_to_tricode
    valid = sum(bool(row.get("player") and full_to_tricode(row.get("team", "")))
                for row in parsed)
    return raw, valid, parsed


# 全站 403 判定阈值：连续这么多个「早该发布」的时点都 403 就开始怀疑封禁。
# 注意 403 本身就是官方「该时刻未发布」的信号（见 injpdf 文档），所以必须再做一次
# 决定性判据：去取一份必定已发布的历史报告，它要是也 403 才认定是封禁。
BLOCK_403_STREAK = 3

# 官方 PDF 不可用（nba.com 返回 403）后进入「降级态」：伤停长期改用 ESPN 兜底。
# 仍保留周期性复检（默认 48 小时）：万一解封，下一次复检会自动切回官方源。
# 不复检的原因是 ① 继续打只会加重 Akamai 判定；② 每轮探测会让告警连击一直涨。
BLOCK_RETRY_HOURS = 48

# 一份肯定存在过的历史报告（前一天 17:00 版，官方每日申报截止点）
REFERENCE_STAMP = "05_00PM"

BLOCK_META = "inj_blocked_until"


def _site_reachable(et: datetime) -> bool:
    """绕开本地缓存，取一份必定已发布的历史报告，确认站点对本机是否可达。
    True/False 表示可达性；网络类错误按「可达」处理（另有失败计数管它）。"""
    day = (et - timedelta(days=1)).date().isoformat()
    url = injpdf.URL.format(date=day, time=REFERENCE_STAMP)
    try:
        injpdf.fetch_pdf(url)
        return True
    except Exception as e:
        code = getattr(e, "code", None)
        return code not in (403, 404)


def cmd_injuries(store: Store, force: bool = False) -> None:
    et = et_now()
    now_iso = utc_iso(_now())

    # ---- 降级态：官方 PDF 不可用，伤停走 ESPN 兜底（provider.injury_report）----
    until_raw = store.meta(BLOCK_META)
    was_blocked = bool(until_raw)     # 之前已在降级态 → 这次是例行复检，不再通知
    if until_raw and not force:
        try:
            until = parse_iso(until_raw)
        except ValueError:
            until = None
        if until and until > _now():
            left = until - _now()
            print(f"injuries: 官方伤停 PDF 不可用（nba.com 403），伤停使用 ESPN 兜底；"
                  f"约 {left.total_seconds() / 3600:.0f} 小时后自动复检官方源"
                  f"（{until_raw}）。立即复检：collector.py injuries --force")
            return

    found = 0
    overdue_403 = 0                  # 本轮「早该发布却 403」的连续计数
    successes = 0                    # 本轮真正拿到 PDF 的次数（含占位报告）
    miss_candidates: list[str] = []  # 判定为「非封禁」后才落负缓存
    blocked = False
    reachable: bool | None = None    # 只在怀疑封禁时探测一次

    for report_ts, url, day, stamp, et_dt in injpdf.probe_reports(et):
        cache_key = f"injmiss:{day}_{stamp}"
        ok_key = f"injok:{day}_{stamp}"
        # 缺失（已过窗口仍无）或已入库的报告都不再重复下载（PDF 一旦发布不会再变）
        if store.meta(cache_key) or store.meta(ok_key):
            continue
        try:
            data = injpdf.fetch_pdf(url)
        except Exception as e:
            code = getattr(e, "code", None)
            if code in (403, 404):
                if et_dt <= et - timedelta(minutes=30):
                    overdue_403 += 1
                    miss_candidates.append(cache_key)
                    if overdue_403 >= BLOCK_403_STREAK and successes == 0:
                        # 连续多个早该发布的时点都 403：可能只是今天确实还没发布，
                        # 也可能本机 IP 被封。用一份必定存在的历史报告做裁决。
                        if reachable is None:
                            reachable = _site_reachable(et)
                        if not reachable:
                            blocked = True
                            break
                continue
            _fail("injuries", f"  {day} {stamp}: {type(e).__name__} {e}")
            continue
        successes += 1
        try:
            rows = injpdf.parse_pdf(data)
        except Exception as e:
            _fail("injuries", f"  {day} {stamp}: parse fail {type(e).__name__} {e}")
            continue
        if not rows:
            # 解析 0 行有两种情况：① 官方尚未提交名单（合法空报告，直接记为已处理）
            # ② 版式改版（COL_EDGES 失效，需告警且不缓存以便重试）
            if injpdf.is_pending_report(data):
                store.set_meta(ok_key, now_iso)
                print(f"  report {day} {stamp}: 尚无球队提交（占位报告，跳过）")
                continue
            _fail("injuries", f"  {day} {stamp}: parsed 0 rows (PDF layout changed?)")
            continue
        n = store.add_injury_rows(report_ts, rows, now_iso)
        store.set_meta(ok_key, now_iso)
        found += 1
        print(f"  report {day} {stamp}: {n} new row(s) of {len(rows)}")

    if blocked:
        # 进入降级态：官方 PDF 长期不可用，改走 ESPN；也绝不写负缓存
        # （否则解封后这些时点会被永久跳过，伤停数据静默停留在旧版本）。
        until = utc_iso(_now() + timedelta(hours=BLOCK_RETRY_HOURS))
        store.set_meta(BLOCK_META, until)
        if was_blocked:
            # 长期降级：例行复检仍失败，只静默续期，不再每 48 小时推送一次
            print(f"injuries: 官方源复检仍 403，降级继续（下次复检 {until}）；"
                  f"伤停仍走 ESPN 兜底")
        else:
            msg = (f"nba.com 拒绝本机访问（Akamai WAF，连历史报告也 403）。\n"
                   f"伤停已改用 ESPN 兜底（报告里标注 [via ESPN]）。\n"
                   f"此后按长期降级处理，{BLOCK_RETRY_HOURS} 小时自动复检官方源，"
                   f"解封会自动切回。")
            _fail("injuries", "官方伤停 PDF 不可用（nba.com 403），"
                              "伤停改用 ESPN 兜底")
            try:
                from nba_data import notify
                notify.send("官方伤停源不可用，伤停改用 ESPN 兜底", msg)
            except Exception as e:      # 通知失败不影响采集
                print(f"  (notify failed: {type(e).__name__} {e})")
    else:
        for key in miss_candidates:
            store.set_meta(key, "miss")
        # 能拿到 PDF 说明已解封：清掉降级标记，并通知一次恢复
        if store.meta(BLOCK_META):
            store.set_meta(BLOCK_META, "")
            print("injuries: nba.com 已恢复，切回官方 PDF（降级标记已清除）")
            try:
                from nba_data import notify
                notify.send("官方伤停源已恢复", "nba.com 伤停 PDF 恢复可访问，已切回官方源。")
            except Exception as e:
                print(f"  (notify failed: {type(e).__name__} {e})")
    print(f"injuries: ingested {found} report(s)")


def cmd_boxscores(store: Store, days: int = 6) -> None:
    """完赛比赛的球员单场数据（boxscore）——球员价值模型的原料。
    幂等：只抓 player_games 里还没有的比赛（按 espn_date 倒查 N 天）。"""
    et = et_now()
    since = (et - timedelta(days=days)).strftime("%Y-%m-%d")
    rows = store.con.execute(
        """SELECT g.game_id FROM games g JOIN results r ON r.game_id = g.game_id
           WHERE g.espn_date >= ? AND g.game_id NOT IN
                 (SELECT DISTINCT game_id FROM player_games)""", (since,)).fetchall()
    print(f"boxscores: {len(rows)} game(s) to fetch")
    n_rows = 0
    for r in rows:
        try:
            s = espn.fetch_summary(r["game_id"])
        except Exception as e:
            _fail("boxscores", f"boxscores: {r['game_id']} fetch fail: {type(e).__name__} {e}")
            continue
        try:
            parsed = espn.parse_boxscore(s)
        except Exception as e:
            _fail("boxscores", f"boxscores: {r['game_id']} parse fail: {type(e).__name__} {e}")
            continue
        if parsed:
            n_rows += store.add_player_games(r["game_id"], parsed)
        time.sleep(0.4)
    print(f"boxscores: {n_rows} player line(s) added")


def cmd_teamstats(store: Store, days: int = 6) -> None:
    """完赛比赛的球队级统计（回合数/攻防效率原料）。
    幂等：只抓 team_stats 里还没有的比赛；--teamstats-days 控制回溯窗口。"""
    et = et_now()
    since = (et - timedelta(days=days)).strftime("%Y-%m-%d")
    rows = store.con.execute(
        """SELECT g.game_id FROM games g JOIN results r ON r.game_id = g.game_id
           WHERE g.espn_date >= ? AND g.game_id NOT IN
                 (SELECT DISTINCT game_id FROM team_stats)""", (since,)).fetchall()
    print(f"teamstats: {len(rows)} game(s) to fetch")
    n = 0
    for r in rows:
        try:
            s = espn.fetch_summary(r["game_id"])
            parsed = espn.parse_team_stats(s)
        except Exception as e:
            _fail("teamstats", f"teamstats: {r['game_id']} fail: {type(e).__name__} {e}")
            continue
        if parsed:
            n += store.add_team_stats(r["game_id"], parsed, utc_iso(datetime.now(timezone.utc)))
        time.sleep(0.4)
    total = store.con.execute("SELECT COUNT(*) FROM team_stats").fetchone()[0]
    print(f"teamstats: {n} row(s) written; team_stats now has {total}")


def cmd_lineups(store: Store, hours: int = 4) -> None:
    """临场先发阵容捕获：开赛 N 小时内的 pre 比赛，summary 一旦出现 lineups
    就存原始 JSON（结构待真实样本后解析）。每比赛只抓一次。"""
    now = _now()
    rows = store.con.execute(
        """SELECT g.game_id, g.tipoff_utc FROM games g
           WHERE g.status='pre' AND g.tipoff_utc BETWEEN ? AND ?
             AND g.game_id NOT IN (SELECT game_id FROM game_lineups_raw)
           ORDER BY g.tipoff_utc""",
        (utc_iso(now), utc_iso(now + timedelta(hours=hours)))).fetchall()
    if not rows:
        return
    print(f"lineups: {len(rows)} pre-game(s) in the {hours}h window")
    found = 0
    for r in rows:
        try:
            s = espn.fetch_summary(r["game_id"])
        except Exception as e:
            _fail("lineups", f"lineups: {r['game_id']} fetch fail: {type(e).__name__} {e}")
            continue
        lu = s.get("lineups")
        if not lu:
            continue                        # 阵容尚未公布，下轮再试（不缓存空结果）
        store.con.execute(
            "INSERT OR REPLACE INTO game_lineups_raw(game_id, fetched_at, lineups_json) "
            "VALUES(?,?,?)",
            (r["game_id"], utc_iso(now), json.dumps(lu, ensure_ascii=False)))
        store.con.commit()
        found += 1
        print(f"  lineups captured: {r['game_id']} ({r['tipoff_utc'][:16]})")
    print(f"lineups: {found} captured")


def cmd_players(store: Store) -> None:
    """30 队球员静态档案（位置/身高/球衣号/大学等）——按 espn_id upsert。"""
    rows = store.con.execute(
        "SELECT tricode, espn_id FROM teams WHERE espn_id IS NOT NULL "
        "ORDER BY tricode").fetchall()
    print(f"players: {len(rows)} team(s)")
    total = 0
    for t in rows:
        try:
            athletes = espn.fetch_roster(int(t["espn_id"]))
        except Exception as e:
            # 把真实异常带出来：网络层(URLError/10061/SSL) 与接口改版要能区分开
            _fail("players", f"players: {t['tricode']} roster fetch failed "
                             f"({type(e).__name__}: {str(e)[:90]})")
            continue
        if not athletes:
            _fail("players", f"players: {t['tricode']} roster empty "
                             f"(HTTP OK 但无 athletes —— 疑似接口改版)")
            continue
        parsed = espn.parse_roster(athletes, t["tricode"])
        n = store.upsert_players(parsed, utc_iso(datetime.now(timezone.utc)))
        total += n
        time.sleep(0.3)
    n_all = store.con.execute("SELECT COUNT(*) FROM players").fetchone()[0]
    print(f"players: upserted {total} change(s); players table now has {n_all}")


def cmd_news(store: Store, hours: int = 48) -> None:
    now = _now()
    teams = store.upcoming_teams(utc_iso(now), utc_iso(now + timedelta(hours=hours)))
    print(f"news: {len(teams)} team(s) with games in next {hours}h")
    total = 0
    for tc in teams:
        espn_id = store.team_espn_id(tc)
        if not espn_id:
            print(f"  {tc}: no espn_id (run collector.py games first), skip")
            continue
        try:
            arts = espn.fetch_team_news(espn_id, limit=50)
        except Exception as e:
            _fail("news", f"  {tc}: {type(e).__name__} {e}")
            continue
        items = espn.parse_news(arts, team=tc)
        added = store.add_news_items(items, utc_iso(now))
        total += added
        print(f"  {tc}: {len(items)} fetched, {added} new")
        time.sleep(0.4)
    print(f"news: {total} new item(s) total")


def cmd_status(store: Store) -> None:
    """自检：确认调度是否真的在跑、数据覆盖到哪。"""
    now = datetime.now(timezone.utc)
    last = store.meta("last_collect")
    if last:
        age = now - parse_iso(last)
        print(f"last_collect: {last}  (age {age//timedelta(minutes=1):.0f} min)")

    def count(sql: str) -> int:
        return store.con.execute(sql).fetchone()["n"]

    print(f"games:          {count('SELECT COUNT(*) n FROM games')}")
    print(f"results:        {count('SELECT COUNT(*) n FROM results')}")
    print(f"market_quotes:  {count('SELECT COUNT(*) n FROM market_quotes')}  "
          f"(latest: {count('SELECT MAX(fetched_at) n FROM market_quotes')})")
    print(f"injury_reports: {count('SELECT COUNT(*) n FROM injury_reports')}  "
          f"(latest report: {count('SELECT MAX(report_ts) n FROM injury_reports')})")
    print(f"news_items:     {count('SELECT COUNT(*) n FROM news_items')}")
    print(f"game_details:   {count('SELECT COUNT(*) n FROM game_details')}")
    n_ok = count("SELECT COUNT(*) n FROM meta WHERE key LIKE 'injok:%'")
    n_miss = count("SELECT COUNT(*) n FROM meta WHERE key LIKE 'injmiss:%'")
    print(f"injury cache:   {n_ok} ingested / {n_miss} missing")
    blocked_until = store.meta(BLOCK_META)
    if blocked_until:
        print(f"injury source:  ESPN 兜底（官方 PDF 不可用：nba.com 403；"
              f"下次自动复检 {blocked_until}）")
    else:
        print("injury source:  nba.com 官方 PDF")
    health = store.meta("espn_injury_health")
    print(f"ESPN injury health: {health if health else '尚无检查数据'}")
    act = alerts.active(store)
    if act:
        for src, streak, ts in act:
            print(f"ALERT {src}: streak={streak} since={ts}")
    else:
        print("alerts: none")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["games", "results", "summaries", "injuries", "news",
                                    "boxscores", "teamstats", "lineups", "players",
                                    "all", "status", "check-espn-injuries"])
    ap.add_argument("--db", default=os.getenv("NBA_DATA_DB", "nba.sqlite"))
    ap.add_argument("--results-days", type=int, default=3,
                    help="results 命令回填的天数（首次建仓用 --results-days 45）")
    ap.add_argument("--force", action="store_true",
                    help="injuries：忽略自动复检间隔，立即探测官方源一次（手动确认是否解封）")
    args = ap.parse_args()

    store = Store(args.db)
    crashed: list[str] = []
    try:
        if args.cmd == "status":
            cmd_status(store)
            return
        if args.cmd == "check-espn-injuries":
            health = cmd_summaries(store)
            if STATS["summaries"] or not health["games"] or health["failures"]:
                raise SystemExit("ESPN 伤停检查失败或无可检查比赛")
            if not health["raw"]:
                print("ESPN 伤停为空：本次不能验证非空数据的解析")
            return
        steps = [
            ("games", lambda: cmd_games(store)),
            ("players", lambda: cmd_players(store)),
            ("results", lambda: cmd_results(store, days=args.results_days)),
            ("boxscores", lambda: cmd_boxscores(store, days=max(args.results_days, 6))),
            ("teamstats", lambda: cmd_teamstats(store, days=max(args.results_days, 6))),
            ("summaries", lambda: cmd_summaries(store)),
            ("lineups", lambda: cmd_lineups(store)),
            ("injuries", lambda: cmd_injuries(store, force=args.force)),
            ("news", lambda: cmd_news(store)),
        ]
        ran: list[str] = []
        for name, fn in steps:
            if args.cmd not in (name, "all"):
                continue
            ran.append(name)
            try:
                fn()
            except Exception as e:   # 单个命令意外崩溃：记入告警，不影响其余命令与记账
                crashed.append(name)
                _fail(name, f"{name}: UNEXPECTED {type(e).__name__}: {e}")
        # 心跳：任何一次采集跑完后记录（status 自检看这里）
        store.set_meta("last_collect", utc_iso(datetime.now(timezone.utc)))
        # 连击告警记账：只评估本次实际运行的源。
        # 注意传的是「这一轮是否失败」(0/1)，不是失败条目数——STATS 对有些源是按
        # 队/按场累计的（players 一轮 30 队，网络抖动一次就可能 5 队失败），
        # 若按条目数累加会在一轮之内就凑满阈值，误报成"连续 5 轮失败"。
        for source in ran:
            alerts.record(store, source, 1 if STATS.get(source, 0) else 0,
                          LAST_ERR.get(source, ""))
        n_alerts = len(alerts.active(store))
        if n_alerts:
            print(f"ALERT: {n_alerts} source(s) in failure-streak state")
    finally:
        store.close()
    if crashed:
        raise SystemExit(f"collector: step(s) crashed: {', '.join(crashed)}")


if __name__ == "__main__":
    main()
