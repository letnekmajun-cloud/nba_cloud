# -*- coding: utf-8 -*-
"""单场对照实验：同一输入，多模型 × 多次采样的分歧与最终修正对比。

用法：
  python -X utf8 scripts/model_ab_test.py --game-id 401910006
  python -X utf8 scripts/model_ab_test.py --game-id 401910006 --models a,b,c

不写任何库/报告（纯实验）。输出：
  ① 每个模型 3 次采样的 adjustments 与 factors 数
  ② 模型间分歧（同一模型的 sd vs 跨模型的 sd）
  ③ 现有聚合公式（中位数+稳定性+收缩）在两种方案下的最终值
"""
from __future__ import annotations

import argparse
import statistics
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from nba_data.dotenv import load_dotenv

load_dotenv()

import nba_llm_pipeline as pipe  # noqa: E402
from nba_data.provider import StoreProvider  # noqa: E402
from nba_data.ratings import PowerRatingsBaseline  # noqa: E402
from nba_data.store import Store  # noqa: E402
from nba_data.util import parse_iso  # noqa: E402

BJ = timezone(timedelta(hours=8))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--game-id", required=True)
    ap.add_argument("--models", default="deepseek/deepseek-v4-pro,gemini-4-argon,zai-org/glm-5.3",
                    help="逗号分隔的 B 模型列表")
    ap.add_argument("--samples", type=int, default=3, help="每个模型采样次数")
    ap.add_argument("--db", default="nba.sqlite")
    args = ap.parse_args()
    models = [m.strip() for m in args.models.split(",") if m.strip()]

    store = Store(args.db, readonly=True)
    row = store.game_by_id(args.game_id)
    if not row:
        print("game not found:", args.game_id)
        return
    as_of = datetime.now(timezone.utc)
    game = pipe.Game(game_id=row["game_id"], home=row["home"], away=row["away"],
                     tipoff=parse_iso(row["tipoff_utc"]))
    provider = StoreProvider(store)
    print(f"场次 {game.game_id} {game.away}@{game.home}  "
          f"开赛 BJ {game.tipoff.astimezone(BJ):%m-%d %H:%M}  "
          f"（分析时刻距开赛 {(game.tipoff - as_of).total_seconds() / 3600:.1f}h）")

    injury_text = provider.injury_report(game, as_of)
    news = provider.news(game, as_of)
    market = provider.market(game, as_of)
    context = provider.context(game, as_of)
    print(f"输入：伤停 {len(injury_text.splitlines())} 行、新闻 {len(news)} 条、"
          f"缺口 injury_value_diff={context.get('injury_value_diff')}")

    llm = pipe.LLMClient()
    facts = pipe.sanitize_facts(pipe.extract_facts(llm, game, as_of, injury_text, news))
    base = PowerRatingsBaseline(store).predict(game, facts, as_of)
    user = pipe.build_user_b(base, market, facts, context)

    results: dict[str, list[dict]] = {}
    for model in models:
        print(f"\n=== {model}（{args.samples} 次）")
        per = []
        for i in range(args.samples):
            try:
                r = pipe.call_json(llm, model, pipe.SYSTEM_B, user, pipe.ReviewB,
                                   pipe.TEMP_B, stage="B", game_id=game.game_id,
                                   as_of=as_of)
            except Exception as e:
                print(f"  第 {i + 1} 次失败: {type(e).__name__} {e}")
                continue
            d = pipe.sample_deltas(r)
            per.append({"deltas": d, "n_factors": len(r.factors),
                        "reason": (r.no_adjustment_reason or "")[:110]})
            print(f"  第 {i + 1} 次: {d['win_prob']:+.4f}/{d['spread']:+.2f}/{d['total']:+.2f} "
                  f"factors={len(r.factors)}")
            if r.no_adjustment_reason:
                print(f"     理由: {(r.no_adjustment_reason or '')[:150]}")
        if per:
            results[model] = per

    if not results:
        print("\n无有效采样")
        return

    # ---- 对比分析 ----
    print("\n" + "=" * 70)
    print("① 各模型内部一致性（同一模型多次采样的 sd，越小越稳定）")
    for model, per in results.items():
        print(f"  {model:<28} n={len(per)}  "
              f"win_prob sd={statistics.pstdev([p['deltas']['win_prob'] for p in per]):.4f}  "
              f"spread sd={statistics.pstdev([p['deltas']['spread'] for p in per]):.2f}")

    print("\n② 跨模型分歧（各模型均值之间的 sd，越大说明模型判断越不一致）")
    means = {m: {k: statistics.mean(p["deltas"][k] for p in per)
                 for k in pipe.CAPS} for m, per in results.items()}
    for k in pipe.CAPS:
        vals = [means[m][k] for m in means]
        print(f"  {k:<10} 各模型均值 {[round(v, 3) for v in vals]}  "
              f"跨模型 sd={statistics.pstdev(vals):.4f}")

    print("\n③ 聚合结果对比（用现有公式：中位数→稳定性→收缩 0.5）")
    # 方案 A：单模型 N 次（取第一个模型模拟现有方案）
    first = models[0] if models[0] in results else list(results)[0]
    adj_a, diag_a = pipe.aggregate(_rebuild(results[first]))
    print(f"  方案A 单模型 {first} × {len(results[first])}: "
          f"win_prob {adj_a['win_prob']:+.4f}  spread {adj_a['spread']:+.2f}  "
          f"total {adj_a['total']:+.2f}")
    for k in pipe.CAPS:
        print(f"      {k} 稳定性={diag_a[k]['stability']:.2f} sd={diag_a[k]['sd']:.4f}")
    # 方案 B：多模型各 1 次
    mixed = []
    for m, per in results.items():
        mixed.extend(_rebuild([per[0]]))
    adj_b, diag_b = pipe.aggregate(mixed)
    print(f"  方案B 多模型各 1 次（共 {len(mixed)} 票）: "
          f"win_prob {adj_b['win_prob']:+.4f}  spread {adj_b['spread']:+.2f}  "
          f"total {adj_b['total']:+.2f}")
    for k in pipe.CAPS:
        print(f"      {k} 稳定性={diag_b[k]['stability']:.2f} sd={diag_b[k]['sd']:.4f}")

    store.close()


def _rebuild(per: list[dict]) -> list:
    """把采样结果还原成 aggregate 能吃的 ReviewB（只保留 factors/deltas 等价物）。"""
    out = []
    for p in per:
        d = p["deltas"]
        factors = []
        for k, v in d.items():
            if abs(v) < 1e-9:
                continue
            # 用单一因子重建等效修正（magnitude=|v|, confidence=1）
            dirs = {"win_prob": ("home" if v > 0 else "away"),
                    "spread": ("home" if v > 0 else "away"),
                    "total": ("over" if v > 0 else "under")}
            factors.append(pipe.Factor(description="rebuilt", affects=k,
                                       direction=dirs[k], magnitude=abs(v),
                                       confidence=1.0, priced_in=False,
                                       evidence_ref="rebuilt"))
        out.append(pipe.ReviewB(adjustments=pipe.Adjustments(),
                                factors=factors, counter_argument="",
                                overall_confidence=1.0, no_adjustment_reason=None))
    return out


if __name__ == "__main__":
    main()
