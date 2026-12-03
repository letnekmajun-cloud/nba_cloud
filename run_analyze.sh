#!/usr/bin/env bash
# 一轮分析（对应 Windows 的 run_analyze.bat + analyze_notify.ps1）。
# A 轮与 B 轮**同时**启动（同一时点、同一库快照），各自独立锁与输出目录。
# 结束后把完整报告作为附件推到 Telegram，摘要作 caption。
set -o pipefail
cd "$(dirname "$0")" || exit 1
mkdir -p logs reports reports_b

# cron 不激活虚拟环境：必须自己挑对的解释器
if [ -x .venv/bin/python ]; then PY=.venv/bin/python; else PY=python3; fi

# ---- 两轮并行 ----
# A 轮：analysis.sqlite / results.jsonl / reports/
NBA_ANALYSIS_DB=analysis.sqlite \
    "$PY" run_live.py --arm a > logs/analyze_a.log 2>&1 &
pid_a=$!

# B 轮：analysis_b.sqlite / results_b.jsonl / reports_b/（球员修正 + 离散度校准）
NBA_ANALYSIS_DB=analysis_b.sqlite LLM_TIMEOUT=150 \
    "$PY" run_live.py --arm b > logs/analyze_b.log 2>&1 &
pid_b=$!

wait $pid_a; code_a=$?
wait $pid_b; code_b=$?

# ---- 结算两个账本（B 轮不结算的话它的 ROI 永远是 0）----
NBA_ANALYSIS_DB=analysis.sqlite "$PY" -m nba_data.grading --summary-ascii \
    > logs/record_a.log 2>&1
NBA_ANALYSIS_DB=analysis_b.sqlite "$PY" -m nba_data.grading --summary-ascii \
    > logs/record_b.log 2>&1

# ---- 刷新面板 ----
"$PY" -m nba_data.dashboard >/dev/null 2>&1 || true

# ---- 汇总推送 ----
# 报告按【美东日期】命名（run_live 用 in_et(now)），这里必须用同一套换算，
# 不能简单 UTC-4 —— 冬令时是 UTC-5，差一天就找不到文件。
et_date=$("$PY" - <<'PY'
from datetime import datetime, timezone
from nba_data.util import in_et
print(in_et(datetime.now(timezone.utc)).strftime("%Y-%m-%d"))
PY
)

summary() {   # $1=标签 $2=退出码 $3=报告路径 $4=日志 $5=结果文件
    local label=$1 code=$2 report=$3 log=$4 res=$5
    if [ ! -f "$report" ]; then
        echo "$label 异常：报告未生成（退出码 ${code}），见 $log"
        return
    fi
    echo "$label 覆盖 $(grep -c '^## ' "$report" || true) 场，下注建议 $(grep -c 'Kelly 仓位' "$report" || true) 条"
    if [ -f "$res" ]; then
        "$PY" scripts/daily_digest.py --results "$res" --label "$label" \
            --since "$et_date" --max-chars 700 2>/dev/null || true
    fi
}

report_a="reports/analysis_${et_date}.md"
report_b="reports_b/analysis_${et_date}.md"

digest_a="$(summary "A 轮" "$code_a" "$report_a" logs/analyze_a.log results.jsonl)"
digest_b="$(summary "B 轮" "$code_b" "$report_b" logs/analyze_b.log results_b.jsonl)"

echo "$digest_a"
echo
echo "$digest_b"

# Telegram：完整报告作为附件发（摘要作 caption）。其它渠道自动退化为纯文本。
if [ -f "$report_a" ]; then
    "$PY" -m nba_data.notify --file "$report_a" "NBA A轮 ${et_date}" "$digest_a" || true
else
    "$PY" -m nba_data.notify "NBA A轮 ${et_date}" "$digest_a" || true
fi
if [ -f "$report_b" ]; then
    "$PY" -m nba_data.notify --file "$report_b" "NBA B轮 ${et_date}" "$digest_b" || true
else
    "$PY" -m nba_data.notify "NBA B轮 ${et_date}" "$digest_b" || true
fi

# 任一轮异常就返回非零，便于 cron 邮件/监控发现问题
[ "$code_a" -eq 0 ] && [ "$code_b" -eq 0 ]
