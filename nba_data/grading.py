"""预测自动对账 + 战绩账本（analysis.sqlite，分析侧自有库）。

闭环：run_live 每次分析 → record_prediction 把机器档入库；
      collector 每抓完完赛比分 → grade_pending 自动对账出胜负与盈亏。

- 独赢：比分直接定胜负（NBA 无走盘）
- 让分：主队覆盖 = margin + spread_line > 0；==0 走盘；<0 客队覆盖
- 大小：总分与线比较；==0 走盘
- 盈亏：stake = Kelly 仓位（占 1 单位本金比例）；赢 = stake×(odds-1)，输 = -stake，走盘 = 0
- spread/total 的盘口线按「分析时刻 as_of」的报价取，绝不重算（点时诚实性）
- 双账本：strategy='value' 按正期望 Kelly 下注；strategy='flat_fav' 对照组同场
  另记一笔「按模型胜率押热门」的固定平注（FLAT_STAKE），战绩分开结算对比两种思路
"""
from __future__ import annotations

import json
import os
import sqlite3
import statistics
from datetime import datetime

from nba_llm_pipeline import Game

from nba_data.provider import MarketDataMissing, StoreProvider
from nba_data.store import Store
from nba_data.util import UTC, parse_iso, utc_iso

ANALYSIS_DB = os.getenv("NBA_ANALYSIS_DB", "analysis.sqlite")
ANALYSIS_DB_B = os.getenv("NBA_ANALYSIS_DB_B", "analysis_b.sqlite")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS predictions(
  game_id TEXT NOT NULL, as_of TEXT NOT NULL, machine_json TEXT,
  saved_at TEXT, PRIMARY KEY(game_id, as_of));

CREATE TABLE IF NOT EXISTS bet_ledger(
  game_id TEXT NOT NULL, as_of TEXT NOT NULL, market TEXT, pick TEXT,
  odds REAL, stake REAL, outcome TEXT, profit REAL,
  score_home REAL, score_away REAL, graded_at TEXT, mode TEXT,
  strategy TEXT NOT NULL DEFAULT 'value',
  PRIMARY KEY(game_id, as_of, market, pick, strategy));

CREATE TABLE IF NOT EXISTS lineup_scores(
  game_id TEXT NOT NULL, as_of TEXT NOT NULL, team TEXT NOT NULL,
  hit INTEGER, total INTEGER, rate REAL, graded_at TEXT,
  PRIMARY KEY(game_id, as_of, team));
"""


def analysis_db(path: str = ANALYSIS_DB) -> sqlite3.Connection:
    con = sqlite3.connect(path, timeout=30)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript(_SCHEMA)
    # 平滑迁移：老库若缺 mode 列，补上（不打断已有数据）
    cols = [r[1] for r in con.execute("PRAGMA table_info(bet_ledger)")]
    if "mode" not in cols:
        con.execute("ALTER TABLE bet_ledger ADD COLUMN mode TEXT")
        con.commit()
    if "strategy" not in cols:
        # 重建：strategy 进入主键；老库里同场同市场同方向的重复注只保留最早一次
        con.executescript("""
            ALTER TABLE bet_ledger RENAME TO bet_ledger_old;
            CREATE TABLE bet_ledger(
              game_id TEXT NOT NULL, as_of TEXT NOT NULL, market TEXT, pick TEXT,
              odds REAL, stake REAL, outcome TEXT, profit REAL,
              score_home REAL, score_away REAL, graded_at TEXT, mode TEXT,
              strategy TEXT NOT NULL DEFAULT 'value',
              PRIMARY KEY(game_id, as_of, market, pick, strategy));
            INSERT INTO bet_ledger
            SELECT o.*, 'value' FROM bet_ledger_old o
            WHERE o.as_of = (SELECT MIN(o2.as_of) FROM bet_ledger_old o2
                             WHERE o2.game_id=o.game_id AND o2.market=o.market
                               AND o2.pick=o.pick);
            DROP TABLE bet_ledger_old;
        """)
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


FLAT_STAKE = 0.01   # 对照组（flat_fav）每注固定平注：1% 本金


def grade_pending(store, path: str | None = None) -> int:
    """给「已有完赛比分但尚未记账」的预测自动对账。返回本轮记账的注数。"""
    con = analysis_db() if path is None else analysis_db(path)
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
        except MarketDataMissing:
            continue                            # 无盘口线无法对让分/总分 → 跳过
        except Exception:
            continue                            # 库结构/数据异常：本轮跳过，不影响其它预测

        adj = (r.get("prediction") or {}).get("adjustments") or {}
        mode = "zero_adj" if all(abs(v) <= 1e-9 for v in adj.values()) else "llm_adj"
        for b in bets:
            try:
                # 同一场同一盘口同一方向只记第一次分析：重复运行 run_live 会产生多个 as_of，
                # 不去重会把同一注重复计入注数与盈亏，ROI 被放大
                if con.execute("SELECT 1 FROM bet_ledger WHERE game_id=? AND market=? AND pick=? "
                               "AND strategy='value'",
                               (p["game_id"], b["market"], b["pick"])).fetchone():
                    continue
                sl, tl = mk.get("spread_line"), mk.get("total_line")
                if (b["market"] == "spread" and sl is None) or \
                        (b["market"] == "total" and tl is None):
                    continue                    # 缺盘口线不能当 0 结算，留待数据补齐
                o = _outcome(b["market"], b["pick"], sh, sa,
                             sl if sl is not None else 0.0,
                             tl if tl is not None else 0.0)
                stake = float(b.get("kelly_stake_frac") or 0.0)
                odds = float(b.get("odds") or 0.0)
                profit = _profit(stake, odds, o)
                cur = con.execute(
                    "INSERT OR IGNORE INTO bet_ledger(game_id, as_of, market, pick, "
                    "odds, stake, outcome, profit, score_home, score_away, graded_at, mode) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (p["game_id"], p["as_of"], b["market"], b["pick"],
                     odds, stake, o, profit, sh, sa,
                     utc_iso(datetime.now(UTC)), mode))
                graded += cur.rowcount
            except (KeyError, ValueError):
                continue

        # 对照策略：不管价值注押哪边，同场另记一笔「按模型胜率押热门」的固定平注
        # （flat_fav），与价值注并行结算，用战绩对比「跟赢面」与「跟赔率差」两种思路
        try:
            hp = (r.get("prediction") or {}).get("home_win_prob")
            if hp is not None:
                fav_pick = "home" if float(hp) >= 0.5 else "away"
                fav_odds = mk.get("home_odds" if fav_pick == "home" else "away_odds")
                if fav_odds and not con.execute(
                        "SELECT 1 FROM bet_ledger WHERE game_id=? AND market='moneyline' "
                        "AND strategy='flat_fav'",
                        (p["game_id"],)).fetchone():
                    o = _outcome("moneyline", fav_pick, sh, sa, 0.0, 0.0)
                    cur = con.execute(
                        "INSERT OR IGNORE INTO bet_ledger(game_id, as_of, market, pick, "
                        "odds, stake, outcome, profit, score_home, score_away, graded_at, "
                        "mode, strategy) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (p["game_id"], p["as_of"], "moneyline", fav_pick,
                         float(fav_odds), FLAT_STAKE, o,
                         _profit(FLAT_STAKE, float(fav_odds), o),
                         sh, sa, utc_iso(datetime.now(UTC)), mode, "flat_fav"))
                    graded += cur.rowcount
        except (KeyError, ValueError, TypeError):
            continue                            # 对照注数据不完整：跳过，不影响主账本
        # 首发推断打分：用同场 player_games 的实际首发（boxscore starter 标记）
        try:
            proj = r.get("projected_starters") or {}
            for side in ("home", "away"):
                side_proj = proj.get(side) or {}
                projected = [x["player"] for x in (side_proj.get("starters") or [])]
                team = side_proj.get("team")
                if not projected or not team:
                    continue
                actual = [x[0] for x in store.con.execute(
                    "SELECT player FROM player_games WHERE game_id=? AND team=? "
                    "AND starter=1", (p["game_id"], team)).fetchall()]
                if not actual:
                    continue                    # boxscore 尚未入库，留待下一轮
                hit = len(set(actual) & set(projected))
                con.execute(
                    "INSERT OR REPLACE INTO lineup_scores(game_id, as_of, team, hit, "
                    "total, rate, graded_at) VALUES(?,?,?,?,?,?,?)",
                    (p["game_id"], p["as_of"], team, hit, len(projected),
                     round(hit / len(projected), 3), utc_iso(datetime.now(UTC))))
        except (KeyError, ValueError, TypeError, AttributeError):
            pass
    con.commit()
    con.close()
    return graded


def grade_all(store) -> dict[str, int]:
    """同时结算 A/B 两个账本（B 库不存在时不创建空库）。"""
    n_a = grade_pending(store)
    n_b = grade_pending(store, path=ANALYSIS_DB_B) if os.path.exists(ANALYSIS_DB_B) else 0
    return {"a": n_a, "b": n_b}


def _totals(con, strategy: str = "value") -> dict:
    row = con.execute("""SELECT COUNT(*) n,
         COALESCE(SUM(CASE WHEN outcome='win' THEN 1 ELSE 0 END), 0) w,
         COALESCE(SUM(CASE WHEN outcome='loss' THEN 1 ELSE 0 END), 0) l,
         COALESCE(SUM(CASE WHEN outcome='push' THEN 1 ELSE 0 END), 0) p,
         ROUND(COALESCE(SUM(profit), 0), 3) units,
         ROUND(COALESCE(SUM(stake), 0), 3) risked
         FROM bet_ledger WHERE strategy=?""", (strategy,)).fetchone()
    roi = round(row["units"] / row["risked"], 4) if row["risked"] else 0.0
    return dict(row) | {"roi": roi}


def summary_text(store=None) -> str:
    """人类可读战绩（中文），两个策略账本各一行。"""
    con = analysis_db()
    lines = []
    for strat, label in (("value", "价值注(正期望)"), ("flat_fav", "热门平注(跟胜率)")):
        t = _totals(con, strat)
        if t["n"] == 0:
            lines.append(f"战绩[{label}]：暂无已完成对账的注")
        else:
            lines.append(f"战绩[{label}]：{t['w']}胜 {t['l']}负 {t['p']}走（共 {t['n']} 注）｜"
                         f"盈亏 {t['units']:+.2f} 单位｜有效风险 {t['risked']:.2f}｜"
                         f"ROI {t['roi'] * 100:+.1f}%")
    con.close()
    return "\n".join(lines)


def summary_ascii(store=None) -> str:
    """给 ps1 弹窗用的 ASCII 战绩（避免中文经 cmd 重定向变码），两个策略各一行。"""
    con = analysis_db()
    lines = []
    for strat in ("value", "flat_fav"):
        t = _totals(con, strat)
        lines.append(f"RECORD[{strat}] W{t['w']}-L{t['l']}-P{t['p']} | "
                     f"units {t['units']:+.2f} | ROI {t['roi'] * 100:+.1f}%")
    con.close()
    return "\n".join(lines)


def arm_stats(path: str) -> dict | None:
    """某一轮（A/B）的判定指标：概率离散度 + 让分 MAE + 累计 ROI。

    A/B 的判定口径看后两个——不看 Brier：要检出回测里 0.006 量级的 Brier
    差异需要上万场样本，一个赛季只有 ~1230 场，这个指标给不出答案。
    离散度是确定性的（不受抽样噪声影响），ROI 虽然噪声大但需要 ≥100 注才有意义。

    让分 MAE 是「评级算法」这类实验真正的作用面：A/B 两轮只差评级时，
    差异一定落在让分/总分的估计精度上，而不是胜负概率（那个被 80% 市场权重
    压平了，两轮几乎一致）。
    """
    if not os.path.exists(path):
        return None
    con = analysis_db(path)
    con.row_factory = sqlite3.Row
    ps: list[float] = []
    margins: dict[str, float] = {}
    for r in con.execute("SELECT game_id, machine_json FROM predictions"):
        try:
            j = json.loads(r["machine_json"])
        except (ValueError, TypeError):
            continue
        p = (j.get("baseline") or {}).get("home_win_prob")
        if isinstance(p, (int, float)):
            ps.append(float(p))
        m = (j.get("prediction") or {}).get("margin_mean")
        if isinstance(m, (int, float)):
            margins[r["game_id"]] = float(m)
    t = _totals(con, "value")
    con.close()
    sd = statistics.pstdev(ps) if len(ps) >= 2 else None

    # 让分 MAE：融合后的 margin 与实际净胜对比（需 nba.sqlite 的比分）
    data_db = os.getenv("NBA_DATA_DB", "nba.sqlite")
    mae_margin = None
    n_margin = 0
    if margins and os.path.exists(data_db):
        try:
            dc = sqlite3.connect(f"file:{data_db}?mode=ro", uri=True)
            rows = dc.execute(
                "SELECT game_id, score_home, score_away FROM results "
                "WHERE score_home IS NOT NULL").fetchall()
            dc.close()
            errs = [abs(margins[g] - (h - a)) for g, h, a in rows if g in margins]
            if errs:
                mae_margin = statistics.mean(errs)
                n_margin = len(errs)
        except sqlite3.Error:
            pass

    return dict(n_pred=len(ps), sd=sd, mae_margin=mae_margin, n_margin=n_margin,
                strong=sum(1 for p in ps if abs(p - 0.5) >= 0.25),
                lo=min(ps) if ps else None, hi=max(ps) if ps else None,
                n=t["n"], w=t["w"], l=t["l"], units=t["units"],
                risked=t["risked"], roi=t["roi"])


def weekly_report_text() -> str:
    """深度切片周报（markdown）：策略对比 / 按周 / 按市场 / 按修正模式。
    样本 <30 注时顶部标注"仅供参考"，防止小样本过度解读。"""
    con = analysis_db()
    lines: list[str] = []
    lines.append(f"# 预测账本周报（生成 {utc_iso(datetime.now(UTC))[:10]}）")

    # 小样本提示必须放最前面：放在末尾会出现「以下结论」但下面什么都没有，
    # 而上面的 ROI/Brier 判定照样被当真。
    _vt = _totals(con, "value")
    SMALL_SAMPLE = 30
    if _vt["n"] < SMALL_SAMPLE:
        lines.append(f"\n> ⚠️ **样本 {_vt['n']} 注 < {SMALL_SAMPLE}**：本报告里所有 "
                     f"ROI / Brier 对比仅供流水线校准，**不作策略解读**。")

    # ---- A/B 两条线：这是"哪条线更好"的正式判定口径 ----
    a_st = arm_stats(ANALYSIS_DB)
    b_st = arm_stats(ANALYSIS_DB_B)

    def _g(st, key, fmt, suffix=""):
        if not st or st.get(key) is None:
            return "—"
        return fmt.format(st[key]) + suffix

    lines.append("\n### A/B 两条线（判定口径：让分 MAE + 离散度 + 累计 ROI，**不看 Brier**）")
    lines.append("")
    lines.append("| 指标 | A 轮（原始场均） | B 轮（回合效率） |")
    lines.append("|---|---|---|")
    lines.append(f"| 预测场次 | {_g(a_st, 'n_pred', '{:d}')} | {_g(b_st, 'n_pred', '{:d}')} |")
    # 让分 MAE 是「评级算法」实验真正的作用面：两轮只差评级，差异必然落在
    # 让分/总分的估计精度上（胜负概率被 80% 市场权重压平，两轮几乎一致）。
    lines.append(f"| **让分 MAE**（融合后，已结算 n={_g(a_st, 'n_margin', '{:d}')}） | "
                 f"{_g(a_st, 'mae_margin', '{:.2f}')} | "
                 f"{_g(b_st, 'mae_margin', '{:.2f}')} |")
    lines.append(f"| **概率离散度 sd** | {_g(a_st, 'sd', '{:.4f}')} | "
                 f"{_g(b_st, 'sd', '{:.4f}')} |")
    lines.append(f"| 概率范围 | "
                 f"{('%.2f~%.2f' % (a_st['lo'], a_st['hi'])) if a_st and a_st['lo'] is not None else '—'} | "
                 f"{('%.2f~%.2f' % (b_st['lo'], b_st['hi'])) if b_st and b_st['lo'] is not None else '—'} |")
    lines.append(f"| 强观点场次（\\|p-0.5\\|≥0.25） | "
                 f"{_g(a_st, 'strong', '{:d}')} | {_g(b_st, 'strong', '{:d}')} |")
    lines.append(f"| 价值注 注数 | {_g(a_st, 'n', '{:d}')} | {_g(b_st, 'n', '{:d}')} |")
    lines.append(f"| 战绩 | "
                 f"{('%d胜%d负' % (a_st['w'], a_st['l'])) if a_st and a_st['n'] else '—'} | "
                 f"{('%d胜%d负' % (b_st['w'], b_st['l'])) if b_st and b_st['n'] else '—'} |")
    lines.append(f"| **累计 ROI** | {_g(a_st, 'roi', '{:+.1%}')} | "
                 f"{_g(b_st, 'roi', '{:+.1%}')} |")
    lines.append("")
    bn = b_st["n"] if b_st else 0
    if bn < 100:
        lines.append(f"> B 轮累计 {bn} 注，**不足 100 注，ROI 还看不出东西**——"
                     f"按当前节奏约需 3-4 周。离散度无需更多样本，现在是可信的。")
    lines.append("> Brier 只作背景参考：要检出回测里 0.006 量级的差异需要上万场，"
                 "一个赛季 ~1230 场，给不出答案。")

    def table(title: str, rows: list) -> None:
        lines.append(f"\n### {title}")
        if not rows:
            lines.append("（暂无数据）")
            return
        lines.append("| 分组 | 注数 | 盈亏(units) | ROI |")
        lines.append("|---|---|---|---|")
        for r in rows:
            roi = (r["units"] / r["risked"]) if r["risked"] else 0.0
            label = r["label"] if r["label"] else "(空)"
            lines.append(f"| {label} | {r['n']} | {r['units']:+.2f} | {roi * 100:+.1f}% |")

    strat_rows = []
    for s, label in (("value", "价值注(正期望)"), ("flat_fav", "热门平注(跟胜率)")):
        ts = _totals(con, s)
        strat_rows.append({"label": label, "n": ts["n"], "units": ts["units"],
                           "risked": ts["risked"]})
    table("策略对比", strat_rows)

    # ---- 三方准确率（价值注）：独立模型 vs 市场 vs 融合 ----
    # 注意：prediction.home_win_prob 是融合后的概率；独立模型必须取 baseline
    # （纯实力），让分/大小还需用当时盘口线算覆盖概率——从 nba.sqlite 取线。
    import math as _math

    def _norm_cdf(x):
        return 0.5 * (1 + _math.erf(x / _math.sqrt(2)))

    briers = {}
    tri = {"ind": [], "mkt": [], "fuse": []}
    try:
        con.execute("ATTACH DATABASE ? AS nba",
                    (os.getenv("NBA_DATA_DB", "nba.sqlite"),))
    except Exception:
        pass
    for r in con.execute("""SELECT l.market, l.pick, l.outcome, l.game_id, l.as_of,
                                   p.machine_json
                            FROM bet_ledger l JOIN predictions p
                              ON p.game_id=l.game_id AND p.as_of=l.as_of
                            WHERE l.strategy='value'"""):
        try:
            mj = json.loads(r["machine_json"])
            bet = next(b for b in (mj.get("bets") or [])
                       if b.get("market") == r["market"] and b.get("pick") == r["pick"])
            base = mj.get("baseline") or {}
            side = 1.0 if r["outcome"] == "win" else 0.0
            ind = None
            if r["market"] == "moneyline":
                hp = base.get("home_win_prob")
                ind = hp if r["pick"] == "home" else (1 - hp if hp is not None else None)
            elif r["market"] == "spread":
                q = con.execute(
                    """SELECT spread_line FROM nba.market_quotes
                       WHERE game_id=? AND fetched_at<? ORDER BY fetched_at DESC LIMIT 1""",
                    (r["game_id"], r["as_of"])).fetchone()
                if q and q["spread_line"] is not None:
                    sm = base.get("spread_mean")
                    sd = base.get("spread_sd") or 12.0
                    if sm is not None:
                        phc = _norm_cdf((sm + q["spread_line"]) / sd)
                        ind = phc if r["pick"] == "home" else 1 - phc
            elif r["market"] == "total":
                q = con.execute(
                    """SELECT total_line FROM nba.market_quotes
                       WHERE game_id=? AND fetched_at<? ORDER BY fetched_at DESC LIMIT 1""",
                    (r["game_id"], r["as_of"])).fetchone()
                if q and q["total_line"] is not None:
                    tm = base.get("total_mean")
                    tsd = base.get("total_sd") or 17.0
                    if tm is not None:
                        po = _norm_cdf((tm - q["total_line"]) / tsd)
                        ind = po if r["pick"] == "over" else 1 - po
            if bet.get("model_p") is None or bet.get("market_p") is None:
                continue
            side = 1.0 if r["outcome"] == "win" else 0.0
            if ind is not None:
                tri["ind"].append((ind, side))       # baseline 缺失只影响独立列
            tri["mkt"].append((bet["market_p"], side))
            tri["fuse"].append((bet["model_p"], side))
        except (ValueError, KeyError, StopIteration):
            continue

    def _brier(ps):
        return sum((p - s) ** 2 for p, s in ps) / len(ps) if ps else None

    if tri["fuse"]:
        lines.append("\n### 三方准确率（价值注 Brier，越低越准）")
        lines.append("| 口径 | 注数 | Brier |")
        lines.append("|---|---|---|")
        for label, key in (("独立模型(纯实力)", "ind"), ("市场(去水)", "mkt"),
                           ("融合(当前系统)", "fuse")):
            b = _brier(tri[key])
            if b is not None:
                briers[key] = b
                lines.append(f"| {label} | {len(tri[key])} | {b:.4f} |")
        if "fuse" in briers and "mkt" in briers:
            n_tri = len(tri["fuse"])
            delta = briers["fuse"] - briers["mkt"]
            if n_tri < SMALL_SAMPLE:
                lines.append(f"\n> 判定：**样本不足**（n={n_tri} < {SMALL_SAMPLE}），"
                             f"不作融合权重解读；Δ={delta:+.4f} 仅记录。")
            else:
                verdict = ("融合优于纯市场" if delta < -0.002
                           else "融合与纯市场相当" if abs(delta) <= 0.002
                           else "融合劣于纯市场（独立观点在稀释后仍在拖累）")
                lines.append(f"\n> 判定：{verdict}（Δ={delta:+.4f}）。"
                             f"此表是融合权重校准的依据。")

    # ---- 推断首发命中率（赛后用 boxscore 实际首发打分） ----
    ls = con.execute("""SELECT COUNT(*) n, SUM(hit) h, SUM(total) t,
                               MIN(rate) lo, MAX(rate) hi
                        FROM lineup_scores""").fetchone()
    if ls and ls["n"]:
        avg = (ls["h"] or 0) / (ls["t"] or 1)
        lines.append("\n### 推断首发命中率（赛后打分）")
        lines.append(f"- 已评分 {ls['n']} 队次：平均命中 **{avg:.1%}**"
                     f"（单场区间 {ls['lo']:.0%}–{ls['hi']:.0%}）")
        lines.append("- 依据：分析时刻的历史首发率 + 官方伤停排除 vs boxscore 实际首发")

    t = _totals(con, "value")   # 样本量警告按价值注账本计
    weeks = [{"label": f"{r['wk']} 周", "n": r["n"], "units": r["units"], "risked": r["risked"]}
             for r in con.execute(
                 """SELECT strftime('%Y-%W', graded_at) wk, COUNT(*) n,
                        ROUND(SUM(profit),2) units, ROUND(SUM(stake),2) risked
                    FROM bet_ledger WHERE strategy='value' GROUP BY wk ORDER BY wk""")]
    table("按结算周", weeks)

    def _mk_vol(query_sql: str):
        return [dict({"label": r["k"], "n": r["n"], "units": r["units"], "risked": r["risked"]})
                for r in con.execute(query_sql)]

    table("按市场", _mk_vol(
        """SELECT market k, COUNT(*) n, ROUND(SUM(profit),2) units, ROUND(SUM(stake),2) risked
           FROM bet_ledger WHERE strategy='value' GROUP BY market"""))
    table("LLM 修正 vs 零修正（alpha 归因）", _mk_vol(
        """SELECT COALESCE(mode,'?') k, COUNT(*) n, ROUND(SUM(profit),2) units,
               ROUND(SUM(stake),2) risked FROM bet_ledger WHERE strategy='value' GROUP BY k"""))

    con.close()
    return "\n".join(lines)


def export_csv(path: str = "ledger.csv") -> str:
    import csv
    con = analysis_db()
    rows = con.execute("SELECT * FROM bet_ledger ORDER BY as_of, market, pick").fetchall()
    cols = list(rows[0].keys()) if rows else \
        ["game_id", "as_of", "market", "pick", "odds", "stake", "outcome", "profit",
         "score_home", "score_away", "graded_at", "mode", "strategy"]
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(cols)
        for r in rows:
            w.writerow([r[k] for k in cols])
    con.close()
    return os.path.abspath(path)


def main() -> None:
    import argparse
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--summary", action="store_true", help="打印中文战绩并对账一次")
    ap.add_argument("--summary-ascii", action="store_true", help="ASCII 单行战绩（供弹窗）")
    ap.add_argument("--import-jsonl", help="从 results.jsonl 导入历史机器档")
    ap.add_argument("--weekly", action="store_true", help="生成深度切片周报（md）")
    ap.add_argument("--csv", action="store_true", help="导出账本 CSV（Excel 可开）")
    args = ap.parse_args()

    store = Store(os.getenv("NBA_DATA_DB", "nba.sqlite"), readonly=True)
    if args.import_jsonl:
        print(f"imported {import_jsonl(args.import_jsonl)} prediction record(s)")
    n = grade_pending(store)
    print(f"graded {n} new bet(s) this round")
    if args.summary:
        print(summary_text())
    if args.summary_ascii:
        print(summary_ascii())
    if args.weekly:
        os.makedirs("reports", exist_ok=True)
        p = os.path.join("reports", f"weekly_{utc_iso(datetime.now(UTC))[:10]}.md")
        with open(p, "w", encoding="utf-8-sig") as f:
            f.write(weekly_report_text())
        print(f"weekly report -> {p}")
    if args.csv:
        print(f"ledger csv -> {export_csv()}")
    store.close()


if __name__ == "__main__":
    main()
