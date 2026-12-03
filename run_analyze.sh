#!/usr/bin/env bash
# 一轮分析（对应 Windows 的 run_analyze.bat + analyze_notify.ps1）。
# A 轮与 B 轮**同时**启动（同一时点、同一库快照），各自独立锁与输出目录。
# 结束后推送结果；采集产生的告警走 nba_data.notify。
set -o pipefail
cd "$(dirname "$0")" || exit 1
mkdir -p logs reports reports_b

# ---- 两轮并行 ----
# A 轮：analysis.sqlite / results.jsonl / reports/
NBA_ANALYSIS_DB=analysis.sqlite \
    python run_live.py --arm a > logs/analyze_a.log 2>&1 &
pid_a=$!

# B 轮：analysis_b.sqlite / results_b.jsonl / reports_b/（球员修正 + 离散度校准）
NBA_ANALYSIS_DB=analysis_b.sqlite LLM_TIMEOUT=150 \
    python run_live.py --arm b > logs/analyze_b.log 2>&1 &
pid_b=$!

wait $pid_a; code_a=$?
wait $pid_b; code_b=$?

# ---- 结算两个账本（B 轮不结算的话它的 ROI 永远是 0）----
NBA_ANALYSIS_DB=analysis.sqlite python -m nba_data.grading --summary-ascii \
    > logs/record_a.log 2>&1
NBA_ANALYSIS_DB=analysis_b.sqlite python -m nba_data.grading --summary-ascii \
    > logs/record_b.log 2>&1

# ---- 刷新面板 ----
python -m nba_data.dashboard >/dev/null 2>&1 || true

# ---- 汇总推送 ----
# 报告按【美东日期】命名（run_live 用 in_et(now)），这里必须用同一套换算，
# 不能简单 UTC-4 —— 冬令时是 UTC-5，差一天就找不到文件。
et_date=$(python - <<'PY'
from datetime import datetime, timezone
from nba_data.util import in_et
print(in_et(datetime.now(timezone.utc)).strftime("%Y-%m-%d"))
PY
)

summary() {   # $1=标签 $2=退出码 $3=报告目录 $4=日志
    local label=$1 code=$2 dir=$3 log=$4
    local report="$dir/analysis_${et_date}.md"
    local n=0 bets=0
    if [ -f "$report" ]; then
        n=$(grep -c '^## ' "$report" || true)
        bets=$(grep -c 'Kelly 仓位' "$report" || true)
        echo "$label 完成：覆盖 ${n} 场，下注建议 ${bets} 条（退出码 ${code}）"
    else
        echo "$label 异常：报告未生成（退出码 ${code}），见 $log"
    fi
}

msg="$(summary "A 轮(07:02)" "$code_a" reports logs/analyze_a.log)
$(summary "B 轮(07:02)" "$code_b" reports_b logs/analyze_b.log)"

echo "$msg"
python -m nba_data.notify "NBA 分析完成 ${et_date}" "$msg" || true

# 任一轮异常就返回非零，便于 cron 邮件/监控发现问题
[ "$code_a" -eq 0 ] && [ "$code_b" -eq 0 ]
