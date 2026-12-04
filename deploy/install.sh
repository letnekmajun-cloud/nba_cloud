#!/usr/bin/env bash
# 一次性部署脚本：把仓库装到 VPS 上并注册 crontab。
#
# 前提：Ubuntu/Debian 系，已装 python3(>=3.11) / git / cron。
# 用法：
#   git clone <repo> /opt/nba_forecast && cd /opt/nba_forecast
#   cp deploy/nba.env.example .env    # 填 API key / 通知渠道
#   bash deploy/install.sh
set -euo pipefail

APP_DIR="${APP_DIR:-/opt/nba_forecast}"
PY="${PY:-python3}"

cd "$APP_DIR"

echo "== 1. 检查依赖 =="
command -v "$PY" >/dev/null || { echo "缺少 python3"; exit 1; }
command -v git >/dev/null || { echo "缺少 git"; exit 1; }
"$PY" -c 'import sys; sys.exit(0 if sys.version_info >= (3,11) else 1)' \
    || { echo "需要 Python >= 3.11（代码用了 X | None 语法）"; exit 1; }

echo "== 2. 时区必须是 UTC =="
tz=$(timedatectl show -p Timezone --value 2>/dev/null || echo unknown)
if [ "$tz" != "UTC" ]; then
    echo "当前时区 $tz，crontab.txt 里的时刻是按 UTC 写的。"
    echo "请先执行: sudo timedatectl set-timezone UTC   然后重跑本脚本"
    exit 1
fi

echo "== 3. 虚拟环境 + 依赖 =="
[ -d .venv ] || "$PY" -m venv .venv
# shellcheck disable=SC1091
. .venv/bin/activate
pip install --upgrade pip -q
pip install -r requirements.txt
# 真实 LLM 模式需要 openai
pip install "openai>=1.0" -q

echo "== 4. 目录与权限 =="
mkdir -p logs reports reports_b dashboard
# 可执行位必须落在文件上，不能只存在 git 索引里：cron 用 ./run_xxx.sh 调用，
# 没有 x 位会「静默失败」——报错进 cron 自己的 stderr，不落我们的日志。
chmod +x run_collect.sh run_analyze.sh run_weekly.sh deploy/*.sh 2>/dev/null || true

echo "== 5. 自检（不联网的部分）=="
python -m pytest tests/ -q

echo "== 6. 注册 crontab =="
# 只在已有 crontab 里没有本项目时才追加，避免重复
if crontab -l 2>/dev/null | grep -q "$APP_DIR"; then
    echo "crontab 里已存在 $APP_DIR 的条目，跳过。请手动核对: crontab -e"
else
    { crontab -l 2>/dev/null || true
      sed "s#/opt/nba_forecast#$APP_DIR#g" deploy/crontab.txt | grep -v '^#' | grep -v '^$'
    } | crontab -
    echo "已写入 crontab："
    crontab -l | grep "$APP_DIR" || true
fi

cat <<EOF

== 完成 ==
下一步建议：
  1) 首次建仓（回填 45 天历史，约 20-35 分钟，幂等可重跑）：
       cd $APP_DIR && bash deploy/first_run.sh
  2) 确认 .env 里 LLM_API_KEY / MODEL_A / MODEL_B / Telegram 都填好
  3) 跑一次分析验证链路：
       ./run_analyze.sh
  4) 看日志：logs/collect.log, logs/analyze_a.log, logs/analyze_b.log
  5) 通知记录：logs/notify_out.log（未配置渠道时全部落这里）
EOF
