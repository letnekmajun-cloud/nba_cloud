"""端到端入口：用真实数据跑 nba_llm_pipeline.run_snapshot。

用法（先跑过 python collector.py all）：
  python run_live.py --hours 18 --fake-llm    # 不调 LLM API（FakeLLM），验证数据链路
  python run_live.py --hours 18               # 真实 LLM（需环境变量，见下）
  python run_live.py --game-id 401909922      # 指定一场
  python run_live.py --hours 18 --no-save     # 试运行：只看分析，不写机器档/账本/报告文件

分析窗口（北京时间硬规则，手动/定时一视同仁）：13:00-23:59 运行 → 未来 24 小时内
开赛的比赛；0:00-12:59 运行 → 仅当天北京时间 15:00 前开赛的比赛；上限 36 小时硬顶。
--game-id 指定单场同样先按当前时间算窗口，开赛在窗口外直接拒绝；--hours 只能收窄。

真实 LLM 的配置写在项目根目录 .env（零依赖加载，见 nba_data/dotenv.py）：
  LLM_API_KEY / LLM_BASE_URL（默认 Command Code: https://api.commandcode.ai/provider/v1）
  LLM_MODEL_A（抽取）/ LLM_MODEL_B（判断）
  前缀也可用 COMMANDCODE_* / CMD_* / 旧的 OPENCODE_*（取第一个设置了 *_API_KEY 的前缀）。
  真实环境变量可覆盖 .env 中的同名键。
  配置不全（缺 key / 模型 / openai 包）时不会退回假数据：写一份"分析为空"报告并注明原因，
  退出码 2。只有显式加 --fake-llm 才使用 FakeLLM（仅供链路验证）。
  用 `python nba_llm_pipeline.py --list-models` 查可用模型。

输出：每场生成中文人话报告（打印 + reports\analysis_<ET日期>.md）；
机器档照常追加 results.jsonl（加 --json 可同时打印）。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timedelta, timezone

# .env 必须在导入 nba_llm_pipeline 之前加载：该模块在 import 时读 OPENCODE_* 环境变量
from nba_data.dotenv import load_dotenv

load_dotenv()

# 控制台/重定向日志统一 UTF-8 + 容错（Windows GBK 控制台遇到 "−" 之类字符会直接崩）
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

import nba_llm_pipeline as pipe
import ctypes
import sqlite3
from nba_data.baseline import MarketBaseline
from nba_data.provider import MarketDataMissing, StoreProvider
from nba_data.ratings import NotEnoughData, PowerRatingsBaseline
from nba_data.player_baseline import PlayerBaseline
from nba_data.report import render_game_report
from nba_data.store import Store
from nba_data.teams import TEAMS
from nba_data.util import in_et, parse_iso, season_start_iso, utc_iso

# 仅在 --fake-market 时注入的演示盘口（数据链路验证用，非真实行情）
FAKE_MARKET = {"open_spread_line": -5.5, "spread_line": -4.5, "open_total": 226.5,
               "total_line": 227.5, "home_odds": 1.62, "away_odds": 2.35}

BJ = timezone(timedelta(hours=8))   # 北京时间（UTC+8，无夏令时）


def analysis_window_end(now: datetime) -> datetime:
    """分析窗口上限（北京时间硬规则）：
    13:00-23:59 运行 → 未来 24 小时内的比赛；
    0:00-12:59 运行 → 仅当天北京时间 15:00 前开赛的比赛；
    任何情况不超过 36 小时。"""
    bj_now = now.astimezone(BJ)
    if bj_now.hour >= 13:
        end = now + timedelta(hours=24)
    else:
        end = bj_now.replace(hour=15, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    return min(end, now + timedelta(hours=36))


class FallbackMarketProvider:
    """盘口缺失时注入演示盘口的包装（仅 --fake-market）。"""

    def __init__(self, inner: StoreProvider, fake: bool):
        self.inner = inner
        self.fake = fake

    def market(self, game, as_of):
        try:
            return self.inner.market(game, as_of)
        except MarketDataMissing:
            if self.fake:
                print(f"  !! market missing for {game.game_id}: "
                      f"DEMO market injected (--fake-market), NOT real odds")
                return dict(FAKE_MARKET)
            raise

    def __getattr__(self, name):
        return getattr(self.inner, name)


class LLMConfigError(RuntimeError):
    """LLM 配置不全/不可用。绝不退回假数据：调用方应写"分析为空"报告并说明原因。"""


def llm_config_problems(api_key: str, model_a: str, model_b: str, prefix: str,
                        environ: dict | None = None) -> list[str]:
    """返回配置问题列表（空列表 = 配置完整）。
    若某项缺失、但其它前缀下有同名变量（如 key 已换成 CMD_*，模型还留在 OPENCODE_MODEL_*），
    会给出"改名为 XXX"的提示。"""
    env = os.environ if environ is None else environ
    out: list[str] = []
    for name, val in (("API_KEY", api_key), ("MODEL_A", model_a), ("MODEL_B", model_b)):
        if val:
            continue
        msg = f"缺少 {prefix}_{name}"
        others = [f"{p}_{name}" for p in pipe._PREFIXES if p != prefix and env.get(f"{p}_{name}")]
        if others:
            msg += (f"（检测到 {', '.join(others)} 有值，但当前生效的前缀是 {prefix}"
                    f"（由 {prefix}_API_KEY 决定），不会被读取；请改名为 {prefix}_{name}）")
        out.append(msg)
    return out


def pick_llm(fake: bool):
    """只有显式 --fake-llm 才用 FakeLLM；否则配置不全/依赖缺失一律抛 LLMConfigError。"""
    if fake:
        print("LLM: FakeLLM (--fake-llm: canned outputs -- plumbing test only, "
              "NOT real predictions)")
        return pipe.FakeLLM()
    problems = llm_config_problems(pipe.API_KEY, pipe.MODEL_A, pipe.MODEL_B,
                                   pipe.PROVIDER_PREFIX)
    if problems:
        raise LLMConfigError("LLM 配置不全：" + "；".join(problems))
    try:
        client = pipe.LLMClient()
    except ImportError as e:
        raise LLMConfigError(f"缺少依赖包 openai（{e}）：请运行 pip install openai") from None
    except RuntimeError as e:
        raise LLMConfigError(str(e)) from None
    print(f"LLM: {pipe.PROVIDER_PREFIX} @ {pipe.BASE_URL} "
          f"(A={pipe.MODEL_A}, B={pipe.MODEL_B})")
    return client


def write_empty_report(reason: str, now: datetime, out_dir: str = "reports") -> str:
    """分析无法进行时写一份"分析为空"报告：不含任何预测，也不含假数据，只说明原因。
    标题用一级 `# `，不会被 `^## ` 的场次计数（analyze_notify.ps1）误计为一场比赛。"""
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, f"analysis_{in_et(now):%Y-%m-%d}.md")
    with open(path, "a", encoding="utf-8-sig") as f:
        f.write(f"# 分析为空（{in_et(now):%m-%d %H:%M} ET）\n\n"
                f"- 状态：**未生成任何预测**，也**没有使用假数据**\n"
                f"- 原因：{reason}\n"
                f"- 处理：修正 .env 后重新运行 `python run_live.py`\n\n---\n\n")
    return path


def pick_baseline(store: Store, which: str, now: datetime, model_weight: float | None):
    """ratings = 独立力量评级基线（真实观点源）；player = 球员级伤停修正（B 轮实验）；
    market = 去水盘口占位（永远与市场共识）。
    返回 (baseline, label)。"""
    if which == "market":
        print("baseline: MarketBaseline (market consensus -- never disagrees with the market)")
        return MarketBaseline(store), "MarketBaseline"
    try:
        if which == "efficiency":
            # B 轮：球队评级改用「回合数 × 攻防效率」（原来用原始场均得分）。
            # 其余参数与 A 轮一致（shrink=6、prob_temp=1、球员伤停 k_net=0.2），
            # 这样两轮只差「评级怎么算」这一个变量。
            from nba_data.efficiency_baseline import EfficiencyBaseline
            model = EfficiencyBaseline(store)
            f = model._fit(now)
            b = PlayerBaseline(store, team_model=model, k_net=0.20)
            print(f"baseline: EfficiencyBaseline (POSS×ORtg/DRtg, no market) "
                  f"[{f['n_rows']} games, L={f['L']}, hca={f['hca']}, "
                  f"sd_m={f['sd_m']}, sd_t={f['sd_t']}] + 球员伤停修正")
            label = "EfficiencyBaseline"
        elif which == "player":
            # B 轮：球员级伤停修正 + 离散度校准（shrink 1.0 / temp 1.7）
            # 依据 2026-11-30 回测：模型让分预测 sd 仅 3.6（实际约 14），概率被压在
            # 中点，价值注 73% 落在冷门；temp 校准后 70%+ 桶偏差 +17.4% → 0.0%
            b = PlayerBaseline(store, shrink=1.0, prob_temp=1.7)
            f = b._team._fit(now)
            print(f"baseline: PlayerBaseline (player injury adj k_net={b.k_net}, "
                  f"shrink=1.0, prob_temp=1.7) [{f['n_rows']} games, hca={f['hca']}, "
                  f"sd_m={f['sd_m']}]")
            label = "PlayerBaseline"
        else:
            b = PowerRatingsBaseline(store)
            # 用当前时刻试拟合一次：数据不足立即降级为 market
            f = b._fit(now)
            print(f"baseline: PowerRatingsBaseline (independent of market!) "
                  f"[{f['n_rows']} games, {f['n_teams']} teams, hca={f['hca']}, "
                  f"sd_m={f['sd_m']}, sd_t={f['sd_t']}]")
            label = "PowerRatingsBaseline"
    except NotEnoughData as e:
        print(f"baseline: {which} unavailable ({e}) -> MarketBaseline fallback")
        print("          run `python collector.py results --results-days 45` to backfill scores")
        return MarketBaseline(store), "MarketBaseline"
    if model_weight is not None:
        print(f"fusion weight: model {model_weight} / market {round(1 - model_weight, 2)} "
              f"(placeholder -- fit by backtest)")
    return b, label


def _pid_alive(pid: int) -> bool:
    """跨平台的进程存活检测（锁文件里只存 pid）。"""
    if pid <= 0:
        return False
    if sys.platform.startswith("win"):
        try:
            k32 = ctypes.windll.kernel32
            h = k32.OpenProcess(0x1000, False, pid)   # PROCESS_QUERY_LIMITED_INFORMATION
            if h:
                k32.CloseHandle(h)
                return True
        except Exception:
            return False
        return False
    try:
        os.kill(pid, 0)          # 0 号信号只做存在性检查，不真的发信号
    except ProcessLookupError:
        return False
    except PermissionError:      # 进程存在，只是不属于当前用户
        return True
    return True


def main() -> None:
    # ---- 单实例互斥：定时任务与手动实例并发会竞态写同一批报告/结果文件 ----
    # A/B 两组各用独立锁文件：A 与 B 同一时点(06:32)同时跑（读同一只读库，
    # 看到完全相同的快照），输出文件互不重叠，但同一组内仍严格单实例。
    args = args_acc()
    arm = getattr(args, "arm", "a")
    lock_name = "run_live_b.lock" if arm == "b" else "run_live.lock"
    lock_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), lock_name)
    fd = None
    for _ in range(2):
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            break
        except FileExistsError:
            try:
                with open(lock_path, "r", encoding="utf-8") as f:
                    pid = int(f.read().strip())
            except (ValueError, OSError):
                pid = 0
            if _pid_alive(pid):
                print(f"another run_live instance is running (pid {pid}). exit.")
                return
            try:
                os.remove(lock_path)
            except OSError:
                pass
    if fd is None:
        print("another run_live instance is running (lock contention). exit.")
        return
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(str(os.getpid()))
    except OSError:
        try:
            os.remove(lock_path)
        except OSError:
            pass
        raise

    rc = 0
    try:
        rc = _run(args)
    finally:
        try:
            os.remove(lock_path)
        except OSError:
            pass
    sys.exit(rc)


def args_acc():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", default=os.getenv("NBA_DATA_DB", "nba.sqlite"))
    ap.add_argument("--hours", type=float, default=None,
                    help="可选：把分析窗口进一步收窄到未来 N 小时"
                         "（默认按北京时间规则自动定：13-23 点→24h，0-12 点→当天 14:00 前）")
    ap.add_argument("--game-id", help="只处理指定 ESPN event id")
    ap.add_argument("--baseline", choices=["ratings", "player", "efficiency", "market"],
                    default=None,
                    help="ratings=A 轮老办法（原始场均得分）；"
                         "efficiency=B 轮（回合数×攻防效率）；"
                         "player=旧 B 轮（球员伤停+离散度）；market=盘口占位")
    ap.add_argument("--arm", choices=["a", "b"], default="a",
                    help="实验分组：a=主报告（07:02，原始场均得分评级）；"
                         "b=实验组（同时点，回合数×攻防效率评级），"
                         "报告/结果文件与 A 完全隔离")
    ap.add_argument("--model-a", default=None,
                    help="覆盖抽取模型（仅本次运行；默认取 .env 的 MODEL_A）")
    ap.add_argument("--model-b", default=None,
                    help="覆盖判断模型（仅本次运行；默认取 .env 的 MODEL_B）")
    ap.add_argument("--model-weight", type=float, default=0.20,
                    help="融合时模型权重（0-1；市场占 1-w。2026-11-23 观察周结论："
                         "Brier 随权重单调变差，由 0.30 再降至 0.20）")
    ap.add_argument("--fake-llm", action="store_true", help="显式使用 FakeLLM（仅链路验证，非真实预测）；不加则配置不全时报空")
    ap.add_argument("--fake-market", action="store_true",
                    help="盘口缺失时注入演示盘口（链路验证用）")
    ap.add_argument("--no-save", action="store_true",
                    help="试运行：只打印分析结果，不写 results.jsonl / 预测库 / 报告文件")
    ap.add_argument("--out", default="results.jsonl")
    ap.add_argument("--json", action="store_true",
                    help="同时打印机器 JSON（默认只输出人类可读报告，机器档照常写 results.jsonl）")
    return ap.parse_args()


def _data_ts(store) -> dict:
    """数据时点快照（写进每份报告的「数据截至」行）。"""
    try:
        lc = store.con.execute(
            "SELECT value FROM meta WHERE key='last_collect'").fetchone()
        mk_ts = store.con.execute("SELECT MAX(fetched_at) FROM market_quotes").fetchone()[0]
        inj_ts = store.con.execute("SELECT MAX(report_ts) FROM injury_reports").fetchone()[0]
        # 官方 PDF 被封时：报告里得显示真正用的伤停来源（ESPN 兜底）的时间，
        # 否则「伤停报告 12-03」会让人以为今天用的是 11 天前的名单。
        espn_inj_ts = None
        try:
            espn_inj_ts = store.con.execute(
                "SELECT MAX(fetched_at) FROM game_details "
                "WHERE injuries_json IS NOT NULL "
                "AND injuries_json NOT IN ('', '[]')").fetchone()[0]
        except sqlite3.Error:
            pass
        blocked = None
        try:
            blocked = store.meta("inj_blocked_until") or None
        except Exception:
            pass
        return {"last_collect": lc[0] if lc else None, "quotes": mk_ts,
                "injuries": inj_ts, "injuries_espn": espn_inj_ts,
                "inj_blocked": blocked}
    except Exception:
        return {}


def _big_move_points(mk) -> float | None:
    """开市→当前的让分移动幅度（主队净胜分空间，绝对值）；无开盘参考返回 None。"""
    if not mk or mk.get("open_spread_line") is None or mk.get("spread_line") is None:
        return None
    return abs(-mk["spread_line"] - (-mk["open_spread_line"]))


def _independent_divergence_points(ind_margin, spread_line) -> float | None:
    """独立模型净胜 vs 市场线（主队净胜分空间）的分歧绝对值。"""
    if ind_margin is None or spread_line is None:
        return None
    return abs(ind_margin - (-spread_line))


BIG_MOVE_POINTS = 4.0     # 盘口重定价达到该幅度即视为出现模型看不见的信息
DIVERGENCE_POINTS = 5.0   # 独立模型与市场分歧达到该幅度即视为模型在此局不可信


def _run(args: argparse.Namespace) -> int:
    """返回进程退出码：0 正常；2 = LLM 配置不全（已写"分析为空"报告，未产生任何预测）。"""
    now = datetime.now(timezone.utc)
    # 先检查 LLM 配置：不全就直接报空并说明原因，绝不退回假数据
    try:
        llm = pick_llm(args.fake_llm)
    except LLMConfigError as e:
        path = write_empty_report(str(e), now)
        print(f"ANALYSIS EMPTY: {e}\n  -> no predictions produced, no fake data used. "
              f"note written to {path}")
        return 2
    # 模型覆盖（按 A/B 分组用不同模型）；局部传入 run_snapshot，避免污染模块全局变量。
    model_a = getattr(args, "model_a", None) or pipe.MODEL_A
    model_b = getattr(args, "model_b", None) or pipe.MODEL_B
    print(f"models: A={model_a} / B={model_b}")
    store = Store(args.db, readonly=True)   # 分析侧物理只读：写库请走 collector.py
    try:
        return _run_with_store(args, llm, store, now, model_a, model_b)
    finally:
        store.close()


def _run_with_store(args: argparse.Namespace, llm, store: Store, now: datetime,
                    model_a: str, model_b: str) -> int:
    provider = FallbackMarketProvider(StoreProvider(store), fake=args.fake_market)
    # A/B 实验分组：B 轮默认效率基线，且报告/结果/预测库全部分文件隔离
    arm = getattr(args, "arm", "a")
    if args.baseline is None:
        args.baseline = "efficiency" if arm == "b" else "ratings"
    if arm == "b" and args.out == "results.jsonl":
        args.out = "results_b.jsonl"
    baseline, baseline_label = pick_baseline(store, args.baseline, now, args.model_weight)
    weights = ({"p": args.model_weight, "spread": args.model_weight, "total": args.model_weight}
               if args.model_weight is not None and baseline_label != "MarketBaseline"
               else None)
    meta_base = {"baseline": baseline_label, "model_weight": args.model_weight,
                 "model_a": model_a, "model_b": model_b}

    window_end = analysis_window_end(now)
    if args.hours is not None:          # --hours 只能收窄，不能越过规则上限
        window_end = min(window_end, now + timedelta(hours=args.hours))
    if args.game_id:
        r = store.game_by_id(args.game_id)
        rows = [r] if r else []
        if rows:
            tip = parse_iso(rows[0]["tipoff_utc"])
            if not (now - timedelta(hours=1) <= tip <= window_end):
                print(f"game {args.game_id} 开赛 {in_et(tip):%m-%d %H:%M} ET"
                      f"（北京 {tip.astimezone(BJ):%m-%d %H:%M}）在分析窗口之外"
                      f"（窗口上限 北京 {window_end.astimezone(BJ):%m-%d %H:%M}）；"
                      f"手动指定场次同样遵守北京时间窗口规则，不分析。")
                return 1
    else:
        rows = store.games_in_window(utc_iso(now - timedelta(hours=1)),
                                     utc_iso(window_end),
                                     status="pre")
    if not rows:
        print("no upcoming pre-game in window. run `python collector.py games` first.")
        return 0

    scope = f"window -> BJ {window_end.astimezone(BJ):%m-%d %H:%M}"
    if args.game_id:
        scope = f"single game (--game-id), {scope}"
    print(f"{len(rows)} game(s) to process ({scope})\n")
    for r in rows:
        # 每场用自己的处理时刻取数：轮到谁就用当时最新的伤停报告/盘口（不使用未来数据）
        now = datetime.now(timezone.utc)
        # 每场重置限速兜底：上一场若切到 fallback，这一场回到主模型
        if hasattr(llm, "begin_game"):
            llm.begin_game()
        meta = dict(meta_base)
        meta["data_ts"] = _data_ts(store)
        game = pipe.Game(game_id=r["game_id"], home=r["home"], away=r["away"],
                         tipoff=parse_iso(r["tipoff_utc"]))
        # 数据可用性预检
        mk = None
        try:
            mk = provider.inner.market(game, now)
            mk_tag = (f"market OK spread={mk['spread_line']} total={mk['total_line']} "
                      f"({len(mk['move_log'])} quote(s))")
        except MarketDataMissing:
            mk_tag = "market MISSING"
        inj_lines = provider.injury_report(game, now)
        n_news = len(provider.news(game, now))
        print(f"[{game.game_id}] {game.away}@{game.home} "
              f"tipoff(ET)={in_et(game.tipoff):%m-%d %H:%M} | {mk_tag} | "
              f"injury_lines={len(inj_lines.splitlines())} | news={n_news}")

        try:
            result = pipe.run_snapshot(llm, provider, baseline, game, now,
                                       model_a=model_a, model_b=model_b, weights=weights)
            result["model_weight"] = args.model_weight   # 存档点时权重，便于分时代归因
            # 本场是否触发限速兜底（报告里要显式标出，否则会误以为用的是主模型）
            if getattr(llm, "rate_limit_fallback_used", False):
                meta["model_b"] = (f"{model_b} → {llm.fallback_model}"
                                   f"（本场限速兜底）")
                result["llm_fallback"] = True
                print(f"  ⚠️ 本场限速兜底：判断模型临时改用 {llm.fallback_model}"
                      f"（下一场切回 {model_b}）")
            try:
                from nba_data.injury_value import adjusted_value_diff
                result["injury_value_diff"], _ = adjusted_value_diff(
                    store.con, game.home, game.away,
                    TEAMS[game.home]["full"], TEAMS[game.away]["full"],
                    in_et(game.tipoff).strftime("%Y-%m-%d"),
                    utc_iso(now), season_start_iso(now))
            except Exception as e:
                print(f"  [warn] injury_value_diff failed for {game.game_id}: "
                      f"{type(e).__name__}: {e}")
                result["injury_value_diff"] = None       # 记录失败不影响分析
            try:
                result["projected_starters"] = provider.context(game, now).get(
                    "projected_starters")
            except Exception as e:
                print(f"  [warn] projected_starters failed for {game.game_id}: "
                      f"{type(e).__name__}: {e}")
                result["projected_starters"] = None
        except MarketDataMissing:
            print("  -> skipped: no market data (use --fake-market to test plumbing)\n")
            continue
        except NotEnoughData as e:
            print(f"  -> skipped: ratings insufficient ({e})\n")
            continue
        except Exception as e:
            print(f"  -> FAILED: {type(e).__name__} {e}\n")
            continue
        # 盘口异动护栏：市场相对开盘重定价达到阈值，说明出现了模型看不见的
        # 信息（伤病/轮休等）——此时的"分歧"不可信，跳过本场价值注
        mv = _big_move_points(mk)
        if mv is not None and mv >= BIG_MOVE_POINTS:
            if result.get("bets"):
                print(f"  ⚠️ 盘口异动 {mv:.1f} 分（开盘→当前），市场已因未知信息"
                      f"重定价而模型不可见，跳过本场 {len(result['bets'])} 条价值注")
            result["bets"] = []
            result["move_blocked"] = round(mv, 1)
        # 独立分歧护栏：独立模型与市场线分歧过大（评级盲区，或市场已知信息
        # 未入模）——此时的"edge"是模型无知的副产品，跳过本场价值注
        ind_div = _independent_divergence_points(
            (result.get("baseline") or {}).get("spread_mean"),
            mk.get("spread_line") if mk else None)
        if ind_div is not None and ind_div >= DIVERGENCE_POINTS:
            if result.get("bets"):
                print(f"  ⚠️ 独立模型与市场分歧 {ind_div:.1f} 分 ≥{DIVERGENCE_POINTS:.0f}："
                      f"模型在此局缺乏可信度，跳过本场 {len(result['bets'])} 条价值注")
            result["bets"] = []
            result["divergence_blocked"] = round(ind_div, 1)
        # 体彩时点标记：距开赛 >= 6h 的分析才可能落在"前一夜下注窗口"内；
        # 更晚的补跑分析是复盘样本，不构成投注信号（比赛日报告/尾盘移动
        # 都发生在下注之后）
        hours_to_tip = (game.tipoff - now).total_seconds() / 3600
        result["bettable"] = hours_to_tip >= 6.0
        result["hours_to_tipoff"] = round(hours_to_tip, 1)
        if not args.no_save:
            with open(args.out, "a", encoding="utf-8") as f:
                f.write(json.dumps(result, ensure_ascii=False) + "\n")
            # 机器档同时入 analysis 库（自动对账的预测源；A/B 隔离分库）
            from nba_data.grading import ANALYSIS_DB, ANALYSIS_DB_B, record_prediction
            pred_db = ANALYSIS_DB_B if arm == "b" else ANALYSIS_DB
            record_prediction(game.game_id, utc_iso(now),
                              json.dumps(result, ensure_ascii=False), path=pred_db)
        # 人类可读报告：打印 + 追加到 reports/分析_<ET日期>.md
        try:
            report = render_game_report(result, mk, game, meta)
        except Exception as e:
            report = f"(report generation failed: {type(e).__name__} {e})"
            print(report)
        report_path = None
        if not args.no_save:
            report_dir = os.path.join(
                "reports_b" if getattr(args, "arm", "a") == "b" else "reports")
            os.makedirs(report_dir, exist_ok=True)
            report_path = os.path.join(report_dir, f"analysis_{in_et(now):%Y-%m-%d}.md")
            with open(report_path, "a", encoding="utf-8-sig") as f:
                f.write(report + "\n---\n\n")
        print(report)
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        n_bets = len(result.get("bets", []))
        dest = (f"machine record -> {args.out}; report -> {report_path}" if report_path
                else "NO-SAVE preview: nothing written (no jsonl / ledger / report)")
        print(f"  -> done, {n_bets} bet suggestion(s). {dest}\n")
    return 0


if __name__ == "__main__":
    main()
