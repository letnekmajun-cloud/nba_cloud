#!/usr/bin/env bash
# 周报（对应 Windows 的 run_weekly.bat + weekly_notify.ps1）。
set -o pipefail
cd "$(dirname "$0")" || exit 1
mkdir -p logs reports

# cron 不激活虚拟环境：必须自己挑对的解释器
if [ -x .venv/bin/python ]; then PY=.venv/bin/python; else PY=python3; fi

# 1) 结算 B 轮账本（周报开头的 A/B 判定段落要读它的累计 ROI）
NBA_ANALYSIS_DB=analysis_b.sqlite "$PY" -m nba_data.grading --summary-ascii \
    > logs/record_b.log 2>&1 || true

# 2) 生成周报（内部会先结算 A 轮）
"$PY" -m nba_data.grading --weekly > logs/weekly_build.log 2>&1
code=$?

today=$(date -u +%Y-%m-%d)
report="reports/weekly_${today}.md"

# 3) 推送摘要（Telegram 直接发周报文件作附件）
if [ -f "$report" ]; then
    msg=$(grep -m1 '累计 ROI' "$report" || true)
    "$PY" -m nba_data.notify --file "$report" "NBA 周报 ${today}" "$msg" || true
else
    msg="周报生成失败（退出码 ${code}），见 logs/weekly_build.log"
    "$PY" -m nba_data.notify "NBA 周报 ${today}" "$msg" || true
fi
echo "$msg"
exit $code
