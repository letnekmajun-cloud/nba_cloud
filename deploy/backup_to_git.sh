#!/usr/bin/env bash
# 可选灾备：把 nba.sqlite 推到 GitHub 的 data 分支（纯备份，不承担采集）。
# 前提：VPS 上有可推送的凭据（SSH key 或 PAT），且 git remote 已配置。
# 只有在你希望保留云端快照时才启用；纯 VPS 方案可以不装。
set -euo pipefail
cd "$(dirname "$0")/.." || exit 1

test -s nba.sqlite || { echo "no nba.sqlite, skip"; exit 0; }

# 把 WAL 合并回主文件，保证单文件完整
python - <<'PY'
import sqlite3
c = sqlite3.connect("nba.sqlite")
c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
c.close()
PY

tmp=$(mktemp -d)
cp nba.sqlite "$tmp/"
cd "$tmp"
git init -q
git config user.name "nba-vps-backup"
git config user.email "nba-vps-backup@localhost"
git checkout -q -b data-publish
git add -f nba.sqlite
git commit -q -m "data backup $(date -u +%FT%TZ)"
git push -q --force origin data-publish:data
cd - >/dev/null
rm -rf "$tmp"
echo "backup pushed at $(date -u +%FT%TZ)"
