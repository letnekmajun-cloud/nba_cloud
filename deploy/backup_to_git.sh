#!/usr/bin/env bash
# 灾备：把 nba.sqlite 推到 Git 的 data 分支（纯备份，不承担采集）。
#
# 与 GitHub Actions 原来的做法一致：每次用「孤儿提交」强制覆盖 data 分支，
# 只保留最新一份快照，仓库不会随历史膨胀。
#
# 前提：
#   1. 项目本身已有可推送的 origin（SSH key 或带 PAT 的 HTTPS）。
#      HTTPS + PAT 时建议 `git config credential.helper store` 或把 PAT 写进 remote。
#   2. data 分支可以不存在 —— 第一次推会自动创建。
#
# 失败会通过 nba_data.notify 推送告警：备份悄悄坏掉比没有备份更糟。
set -uo pipefail
APP_DIR="$(cd "$(dirname "$0")/.." && pwd)"
cd "$APP_DIR" || exit 1

log() { echo "[$(date -u +%FT%TZ)] $*"; }

if [ ! -s nba.sqlite ]; then
    log "no nba.sqlite, skip"
    exit 0
fi

REMOTE="${BACKUP_REMOTE:-}"
if [ -z "$REMOTE" ]; then
    REMOTE="$(git remote get-url origin 2>/dev/null)" || true
fi
if [ -z "$REMOTE" ]; then
    log "ERROR: 没有可用的 git remote（设置 BACKUP_REMOTE 或在项目里配置 origin）"
    python -m nba_data.notify "NBA 备份失败" "没有可用的 git remote" 2>/dev/null || true
    exit 1
fi

# 把 WAL 合并回主文件，保证单文件完整
python - <<'PY' || true
import sqlite3
c = sqlite3.connect("nba.sqlite")
c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
c.close()
PY

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
cp nba.sqlite "$tmp/"
cd "$tmp" || exit 1

git init -q
git config user.name "nba-vps-backup"
git config user.email "nba-vps-backup@localhost"
git remote add origin "$REMOTE"
git checkout -q -b data-publish
git add -f nba.sqlite
git commit -q -m "data backup $(date -u +%FT%TZ)"

size=$(du -h nba.sqlite | cut -f1)
# GIT_TERMINAL_PROMPT=0：没有凭据时立刻失败，别挂在 cron 里等输入
if GIT_TERMINAL_PROMPT=0 git push -q --force origin data-publish:data 2>"$tmp/err"; then
    log "backup pushed ($size) -> data branch"
    exit 0
fi

err="$(tail -3 "$tmp/err" | tr '\n' ' ')"
log "ERROR: push failed: $err"
python -m nba_data.notify "NBA 备份失败" "推 data 分支失败：$err" 2>/dev/null || true
exit 1
