"""人类可读的分析报告。run_live 每处理完一场比赛生成一段中文 markdown。

设计目标：不读代码的人（30 秒内）能回答三个问题——
  1. 模型的独立观点是什么？与市场差多少？
  2. LLM 有没有提出修正？依据与信息盲区是什么？
  3. 今天有几条下注建议？各自的赔率/优势/Kelly 仓位是多少？
"""
from __future__ import annotations

from nba_llm_pipeline import devig_two_way

from .teams import TEAMS
from .util import in_et, parse_iso

PICK_ZH = {"home": "主队", "away": "客队", "over": "大分", "under": "小分"}
MKT_ZH = {"moneyline": "独赢", "spread": "让分", "total": "大小分"}

_BJ = None


def _bj(iso: str | None) -> str:
    """ISO 时刻 -> 北京时间文本；解析失败返回原串。"""
    global _BJ
    if _BJ is None:
        from datetime import timedelta, timezone
        _BJ = timezone(timedelta(hours=8))
    if not iso:
        return "—"
    try:
        return parse_iso(iso).astimezone(_BJ).strftime("%m-%d %H:%M")
    except (ValueError, TypeError):
        return str(iso)


def _team(tc: str) -> str:
    t = TEAMS.get(tc)
    return f"{t['full']}（{tc}）" if t else tc


def render_game_report(result: dict, market: dict | None, game, meta: dict) -> str:
    lines: list[str] = []
    base = result.get("baseline", {})
    pred = result.get("prediction", {})
    agg = result.get("aggregation", {})
    bets = result.get("bets", [])
    gaps = result.get("data_gaps", [])
    conflicts = result.get("conflicts", [])
    home, away = game.home, game.away

    lines.append(f"## {_team(away)} @ {_team(home)}")
    lines.append(f"- 开赛（ET）：{in_et(game.tipoff):%m-%d %H:%M}｜场次 {game.game_id}")

    # ---- 数据时点（最后的数据时间） ----
    ts_bits = []
    if market and (market.get("move_log") or []):
        ts_bits.append(f"盘口报价 {market['move_log'][-1]['time']}（ET，本场最新）")
    dt_ts = meta.get("data_ts") or {}
    if dt_ts.get("injuries"):
        if dt_ts.get("inj_blocked") or (
                dt_ts.get("injuries_espn")
                and str(dt_ts["injuries_espn"]) > str(dt_ts["injuries"])):
            # 官方 PDF 停更（被封禁）时，别让「伤停报告 12-03」冒充今天的名单：
            # 标明真正生效的来源是 ESPN 兜底及其时间。
            extra = ""
            if dt_ts.get("injuries_espn"):
                extra = f"｜伤停(ESPN 兜底) {_bj(dt_ts['injuries_espn'])}（北京）"
            ts_bits.append(f"官方伤停 PDF 停更于 {_bj(dt_ts['injuries'])}（北京）{extra}")
        else:
            ts_bits.append(f"伤停报告 {_bj(dt_ts['injuries'])}（北京）")
    if dt_ts.get("quotes"):
        ts_bits.append(f"盘口快照 {_bj(dt_ts['quotes'])}（北京）")
    if dt_ts.get("last_collect"):
        ts_bits.append(f"采集心跳 {_bj(dt_ts['last_collect'])}（北京）")
    if ts_bits:
        lines.append(f"- 数据截至：{'｜'.join(ts_bits)}")
    if result.get("move_blocked"):
        lines.append(f"- ⚠️ **盘口异动 {result['move_blocked']:.1f} 分（开盘→当前）**：市场已因"
                     f"未知信息重定价而模型不可见，本场下注已跳过——分歧不可信")
    if result.get("divergence_blocked"):
        lines.append(f"- ⚠️ **独立模型与市场分歧 {result['divergence_blocked']:.1f} 分**："
                     f"超出模型可信范围（信息集外的重定价或评级噪声），本场下注已跳过")
    if result.get("bettable") is not None:
        hrs = result["hours_to_tipoff"]
        if result["bettable"]:
            lines.append(f"- 分析时点：距开赛 **{hrs:.1f} 小时**（前夜样本——"
                         f"比赛日伤病报告与尾盘移动尚未发生）")
        else:
            lines.append(f"- 分析时点：距开赛 **{hrs:.1f} 小时**（临场样本——"
                         f"当日伤停报告与最新盘口已在库内，是最接近开赛信息的一版）")

    # ---- 模型的独立观点 ----
    lines.append(f"### 一、模型的独立观点（基线来源：{meta.get('baseline', '?')}）")
    if meta.get("baseline") == "PowerRatingsBaseline":
        for d in base.get("top_drivers", [])[:4]:
            lines.append(f"- {d}")
    lines.append(f"- 模型测算：主队胜率 **{base.get('home_win_prob', 0) * 100:.1f}%**，"
                 f"主队净胜 **{base.get('spread_mean', 0):+.1f} 分**，"
                 f"总分期望 **{base.get('total_mean', 0):.1f} 分**"
                 f"（波动 sd：让分 {base.get('spread_sd', '-')}/总分 {base.get('total_sd', '-')}）")

    # ---- 市场 ----
    mkt_margin = None
    if market:
        mkt_margin = -market["spread_line"]
        ph, _ = devig_two_way(market["home_odds"], market["away_odds"])
        mv = market.get("move_log") or []
        open_txt = ""
        if mv:
            o = mv[0]
            open_txt = f"（本地首次快照 {o['time']} ET：让分 {o['spread']} / 总分 {o['total']}）"
        lines.append("### 二、市场行情（让分/独赢为主队视角，负数=主队让分；去水后即庄家的公平概率）")
        lines.append(f"- 报价：让分线 **{market['spread_line']:+.1f}**、"
                     f"总分线 {market['total_line']}、"
                     f"独赢赔率 {market['home_odds']}/{market['away_odds']}"
                     f"{open_txt}")
        lines.append(f"- 去水后市场观点：主队胜率 **{ph * 100:.1f}%**，"
                     f"主队需要净胜 **{mkt_margin:+.1f} 分**才算过关")

    # ---- 推断首发（代码判断版；官方首发要到临场才公布） ----
    proj = result.get("projected_starters")
    if proj:
        hrs = result.get("hours_to_tipoff")
        head = "### 二·五、推断首发（代码判断 · 非官方）"
        if hrs is not None:
            head = f"### 二·五、推断首发（代码判断 · 非官方；分析距开赛 {hrs:.1f} 小时）"
        lines.append(head)
        for side, key in (("客队", "away"), ("主队", "home")):
            p = (proj or {}).get(key) or {}
            if not p.get("starters"):
                continue
            names = "、".join(
                f"{x['player']}({x.get('position') or '?'} {x.get('height') or '?'} "
                f"首发率{x['rate']:.0%})"
                for x in p["starters"])
            extra = ""
            if p.get("unavailable"):
                extra = f"；缺阵排除：{'、'.join(p['unavailable'][:6])}"
            lines.append(f"- {side} {p.get('team', '')}：{names}{extra}")
        lines.append("  （依据历史首发率 + 官方伤停排除。官方首发通常在开赛前 20-60 分钟公布，"
                     "而本分析的时点距开赛更早，一般来不及获取——**以本推断为准**，"
                     "赛后按实际首发自动打分）")

    # ---- LLM 修正 ----
    lines.append("### 三、LLM 判断"
                 f"（A 抽取 {meta.get('model_a', '?')}；B 判断 {meta.get('model_b', '?')}）")
    note = agg.get("note")
    if note:
        lines.append(f"- {note}")
        lines.append("- 结论：样本不足时保守起见不做任何修正")
    else:
        adj = pred.get("adjustments", {})
        reasons = [x for x in (agg.get("reasons") or []) if x]
        if all(abs(v) < 1e-9 for v in adj.values()):
            if reasons:
                lines.append("- **不调整**（B 的判断依据）：")
                for x in reasons:
                    lines.append(f"  - {x}")
            else:
                lines.append("- **不调整**（B 未提供判断依据——本轮记录不完整）")
        else:
            for k, v in adj.items():
                if abs(v) <= 1e-9:
                    continue
                lines.append(f"- 修正 {k}: {v:+.2f}")
            if reasons:
                lines.append(f"- B 的判断依据：{reasons[0]}")
    if conflicts:
        lines.append(f"- 来源冲突（未裁决，仅记录）：{conflicts}")

    # ---- 融合最终观点 ----
    lines.append("### 四、最终观点（融合权重：模型 "
                 f"{meta.get('model_weight', '?')} / 市场 {round(1 - float(meta.get('model_weight', 0.7)), 2)}）"
                 )
    lines.append(f"- 主队胜率 **{pred.get('home_win_prob', 0) * 100:.1f}%**｜"
                 f"主队净胜 **{pred.get('margin_mean', 0):+.1f} 分**｜"
                 f"盖盘概率 {pred.get('p_home_cover', 0) * 100:.1f}%｜"
                 f"大分概率 {pred.get('p_over', 0) * 100:.1f}%")

    if mkt_margin is not None:
        diff = (pred.get("margin_mean", 0) or 0) - mkt_margin
        ind_diff = (base.get("spread_mean", 0) or 0) - mkt_margin
        if abs(diff) < 1:
            line = "融合观点与市场的让分判断基本一致（差距 <1 分）"
        elif diff > 0:
            line = f"融合观点比市场更看好主队约 **{diff:.1f} 分**"
        else:
            line = f"市场比融合观点更看好主队约 **{abs(diff):.1f} 分**"
        line += f"｜独立模型 vs 市场：{ind_diff:+.1f} 分"
        if abs(ind_diff - diff) >= 2:
            line += "（独立分歧大部分已被市场权重稀释）"
        lines.append(f"- 一句话：{line}")

    # ---- 下注建议 ----
    lines.append("### 五、下注建议"
                 "（edge=模型概率-去水市场概率，需 ≥3% 才入选；Kelly 仓位=模型优势×赔率的"
                 "八分之一，仅为建议比例；赔率 3.0 = 每 100 份本金回收 300）")
    if not bets:
        lines.append("- 今天这一场**没有入选**：不改动观点就不下注（由模型与市场的分歧大小决定）")
    for i, b in enumerate(bets, 1):
        side = PICK_ZH.get(b["pick"], b["pick"])
        mk = MKT_ZH.get(b.get("market", ""), b.get("market"))
        if b["pick"] in ("home", "away"):
            side = _team(home if b["pick"] == "home" else away)
        extra = ""
        if b["market"] == "spread" and market:
            extra = f"（让分线 {market['spread_line']:+.1f}，主队视角）"
        elif b["market"] == "total" and market:
            extra = f"（总分线 {market['total_line']}）"
        lines.append(f"{i}. **{mk}｜{side}**{extra}：模型 {b['model_p'] * 100:.1f}%，"
                     f"市场 {b['market_p'] * 100:.1f}%，优势 +{b['edge'] * 100:.1f}pp，"
                     f"赔率 {b['odds']}，Kelly 仓位 {b['kelly_stake_frac'] * 100:.1f}%")

    # ---- 信息盲区 ----
    lines.append("### 六、LLM 标注的信息盲区（评估建议可信度时先看这里）")
    if gaps:
        for g in gaps:
            lines.append(f"- {g}")
    else:
        lines.append("- 无标注（不保证没有盲区，仅表示模型未发现缺失）")

    lines.append("")
    return "\n".join(lines)


def replay(jsonl_path: str, db_path: str = "nba.sqlite",
           out_dir: str = "reports") -> None:
    """从机器档（results.jsonl）补生成人类可读报告。
    常见场景：分析跑在报告功能上线之前（如 2026-11-05 的 35 分钟全流程）。
    market 按每场分析自己的 as_of 取，move_log 不会混入之后的新报价。"""
    import json
    import os
    import sys
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    from nba_llm_pipeline import Game
    from .provider import StoreProvider
    from .store import Store
    from .util import in_et, parse_iso

    store = Store(db_path, readonly=True)
    provider = StoreProvider(store)
    meta = {"baseline": "PowerRatingsBaseline", "model_weight": 0.7,
            "model_a": "(见 llm_calls.sqlite 审计库)", "model_b": "(同左)"}

    latest: dict[str, dict] = {}
    with open(jsonl_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            r = json.loads(line)
            latest[r["game_id"]] = r        # 同场重复时取最新

    for r in latest.values():
        row = store.game_by_id(r["game_id"])
        if row is None:
            print(f"skip {r['game_id']}: not in games table")
            continue
        game = Game(game_id=r["game_id"], home=row["home"], away=row["away"],
                    tipoff=parse_iso(row["tipoff_utc"]))
        as_of = parse_iso(r.get("as_of") or row["tipoff_utc"])
        market = None
        try:
            market = provider.market(game, as_of)
        except Exception:
            pass
        # 从审计库回填当时的模型名（回放历史记录时 meta 无法自证）
        meta_game = dict(meta)
        try:
            import sqlite3
            con = sqlite3.connect("llm_calls.sqlite", timeout=15)
            con.row_factory = sqlite3.Row
            for r0 in con.execute(
                    """SELECT stage, model FROM llm_calls
                       WHERE game_id=? AND substr(as_of,1,16)=? AND ok=1
                       GROUP BY stage, model""",
                    (r["game_id"], as_of.strftime("%Y-%m-%dT%H:%M"))):
                if r0["stage"] == "A" and r0["model"]:
                    meta_game["model_a"] = r0["model"]
                if r0["stage"] == "B" and r0["model"]:
                    meta_game["model_b"] = r0["model"]
            con.close()
        except Exception:
            pass
        rep = render_game_report(r, market, game, meta_game)
        os.makedirs(out_dir, exist_ok=True)
        out_path = os.path.join(out_dir, f"analysis_{in_et(as_of):%Y-%m-%d}.md")
        with open(out_path, "a", encoding="utf-8-sig") as f:
            f.write(rep + "\n---\n\n")
        print(f"rendered {game.game_id} -> {out_path}")
    store.close()


def main() -> None:
    import argparse
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("jsonl", help="results.jsonl 机器档路径")
    ap.add_argument("--db", default="nba.sqlite")
    ap.add_argument("--out-dir", default="reports")
    args = ap.parse_args()
    replay(args.jsonl, args.db, args.out_dir)


if __name__ == "__main__":
    main()
