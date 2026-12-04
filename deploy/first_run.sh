#!/usr/bin/env bash
# 首次建仓：给一台全新的 VPS 灌入历史数据。
#
# 为什么需要：分析依赖「球队实力评级」，至少要每队 6 场历史比赛。
# 空库直接跑分析会全部跳过（NotEnoughData）。所以第一次必须回填。
#
# 用法：bash deploy/first_run.sh [天数，默认 45]
#
# 耗时参考（取决于网络）：45 天 ≈ 450 场
#   results   1-2 分钟（每天一次请求）
#   boxscores 8-15 分钟（每场一次 summary）—— B 轮和伤停缺口需要
#   teamstats 8-15 分钟（每场一次 summary）—— 回合效率研究需要
# 中断了不要紧，脚本是幂等的（已抓过的跳过），重跑会接着做。
set -uo pipefail
cd "$(dirname "$0")/.." || exit 1
DAYS="${1:-45}"

if [ -x .venv/bin/python ]; then PY=.venv/bin/python; else PY=python3; fi

echo "== 0. 确认数据库可写（这一步会建表，包括 news_teams）=="
"$PY" - <<'PY'
from nba_data.store import Store
s = Store("nba.sqlite")          # 写模式：建表 + 迁移
print("   tables:", ", ".join(sorted(
    r[0] for r in s.con.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"))))
s.close()
PY

echo "== 1. 当前赛程与基础数据 =="
"$PY" collector.py games || true
"$PY" collector.py players || true

echo "== 2. 回填 ${DAYS} 天完赛比分（评级的原料）=="
"$PY" collector.py results --results-days "$DAYS"

echo "== 3. 回填 ${DAYS} 天球员单场数据（B 轮与伤停缺口用）=="
"$PY" collector.py boxscores --results-days "$DAYS"

echo "== 4. 回填 ${DAYS} 天球队统计（回合效率研究用）=="
"$PY" collector.py teamstats --results-days "$DAYS"

echo "== 5. 当天伤停与新闻 =="
"$PY" collector.py injuries || true
"$PY" collector.py news || true

echo "== 6. 自检 =="
"$PY" collector.py status
"$PY" - <<'PY'
import sqlite3
c = sqlite3.connect("nba.sqlite")
c.row_factory = sqlite3.Row
res = c.execute("SELECT COUNT(*) FROM results WHERE score_home IS NOT NULL").fetchone()[0]
pg = c.execute("SELECT COUNT(DISTINCT game_id) FROM player_games").fetchone()[0]
teams = c.execute("SELECT COUNT(DISTINCT team) FROM player_games").fetchone()[0]
print(f"   已入库完赛 {res} 场 | 有球员数据的比赛 {pg} 场 | 覆盖 {teams} 队")
if res < 60:
    print("   ⚠️ 比分偏少，评级可能不足；可加大天数重跑：bash deploy/first_run.sh 60")
c.close()
PY
echo "== 完成。接着跑一次分析验证： ./run_analyze.sh =="
