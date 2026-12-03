#!/usr/bin/env bash
# 一轮采集（对应 Windows 的 run_collect.bat）。
# 各步互不影响：一个源失败不阻断其余源，也不阻断后续轮次。
set -o pipefail
cd "$(dirname "$0")" || exit 1
mkdir -p logs

failed=0
for step in "games" "players" \
            "results --results-days 3" \
            "boxscores --results-days 6" \
            "teamstats --results-days 6" \
            "summaries" "lineups" "injuries" "news"; do
    # shellcheck disable=SC2086
    python collector.py $step || { echo "WARN: collector.py $step failed"; failed=1; }
done
python collector.py status || true
exit $failed
