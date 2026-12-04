#!/usr/bin/env bash
# 安全更新：在 VPS 上拉新代码时用这个，不要直接 git pull。
#
# 它做这几件事（顺序有讲究）：
#   1. 检查工作区是否被手改过（避免 pull 覆盖掉你的临时改动）
#   2. 备份 nba.sqlite（保留最近 3 份）
#   3. git pull --ff-only（有分叉就停，不会自动合并出乱子）
#   4. 依赖文件变了就重装依赖
#   5. **用写模式打开一次数据库**——表结构变更加载点在这里，
#      分析/面板/结算都是只读连接，不会建表
#   6. 跑测试；不过就提示你回滚
#
# 用法：bash deploy/update.sh
set -uo pipefail
cd "$(dirname "$0")/.." || exit 1

# 挑一个真能用的解释器：venv 优先；venv 坏了（比如系统 Python 升级过）
# 就回退，并给出明确提示，而不是抛一堆 ModuleNotFoundError。
pick_py() {
    for c in .venv/bin/python .venv/Scripts/python.exe python python3; do
        if [ -x "$c" ] || command -v "$c" >/dev/null 2>&1; then
            if "$c" -c "import sqlite3, pdfplumber" >/dev/null 2>&1; then
                echo "$c"; return 0
            fi
        fi
    done
    return 1
}
if ! PY=$(pick_py); then
    echo "❌ 找不到可用的 Python（sqlite3/pdfplumber 至少缺一个）。"
    echo "   若刚升级过系统 Python，venv 会失效，重建即可："
    echo "     rm -rf .venv && bash deploy/install.sh"
    exit 1
fi
echo "使用解释器: $PY"

echo "== 1. 工作区检查 =="
if [ -n "$(git status --porcelain --untracked-files=no)" ]; then
    echo "⚠️ 有未提交的改动："
    git status --short --untracked-files=no
    echo "   这些文件会被 pull 覆盖或造成冲突。"
    echo "   确认不要了：git checkout -- .    想保留：git stash"
    exit 1
fi
echo "   干净，继续。"

OLD=$(git rev-parse --short HEAD)

echo "== 2. 备份数据库 =="
if [ -s nba.sqlite ]; then
    BK="nba.sqlite.bak-$(date -u +%Y%m%d-%H%M%S)"
    # 备份失败必须中止：没有备份就迁移数据库是不可接受的
    if ! "$PY" - "$BK" <<'PY'
import sqlite3, sys
src = sqlite3.connect("nba.sqlite"); dst = sqlite3.connect(sys.argv[1])
with dst:
    src.backup(dst)          # WAL 模式下必须用 backup API，不能直接 copy 文件
dst.close(); src.close()
PY
    then
        echo "❌ 备份失败，已中止（不会在没备份的情况下改动数据库）"
        exit 1
    fi
    [ -s "$BK" ] || { echo "❌ 备份文件为空，已中止"; rm -f "$BK"; exit 1; }
    echo "   -> $BK ($(du -h "$BK" | cut -f1))"
    # 只保留最近 3 份，别把盘塞满
    ls -1t nba.sqlite.bak-* 2>/dev/null | tail -n +4 | while read -r f; do
        rm -f "$f"; echo "   清理旧备份 $f"
    done
else
    echo "   没有 nba.sqlite，跳过（首次部署属正常）"
fi

echo "== 3. 拉取代码 =="
if ! git pull --ff-only; then
    echo "❌ 拉取失败：本地与远程有分叉，或网络问题。"
    echo "   分叉时请先确认本地提交是否需要： git log --oneline origin/main..HEAD"
    exit 1
fi
NEW=$(git rev-parse --short HEAD)
if [ "$OLD" = "$NEW" ]; then
    # 不在此 exit 0：手工 git pull 后 OLD==NEW，但表结构可能尚未应用
    # （分析/面板/结算都是只读连接，不会建表）。迁移幂等、测试便宜，照跑。
    echo "   已是最新（$NEW），无新提交。"
    echo "   仍执行第 4~6 步：兜住手工 git pull 后漏掉的数据库迁移。"
else
    echo "   $OLD -> $NEW"
    echo "   本次变更："
    git log --oneline "$OLD..$NEW" | sed 's/^/     /'
fi

echo "== 4. 依赖 =="
# 一律用 "$PY" -m pip：不要硬编码 .venv/bin/pip —— 当 PY 回退到系统解释器
# （venv 不存在或已失效）时，那条路径根本不存在，会误报安装失败。
if git diff --name-only "$OLD" "$NEW" | grep -q '^requirements.txt$'; then
    echo "   requirements.txt 有变动，重装依赖…"
    "$PY" -m pip install -r requirements.txt || { echo "❌ 依赖安装失败"; exit 1; }
else
    echo "   依赖文件未变，跳过。"
fi
# openai 不在 requirements 里（注释掉了），但真实 LLM 模式必须有
if ! "$PY" -c "import openai" 2>/dev/null; then
    echo "   补装 openai…"
    "$PY" -m pip install "openai>=1.0" || echo "⚠️ openai 安装失败，LLM 模式会报错"
fi

echo "== 5. 数据库结构变更（关键） =="
if git diff --name-only "$OLD" "$NEW" | grep -q '^nba_data/store.py$'; then
    echo "   store.py 有变动，用写模式打开数据库以应用建表/迁移…"
else
    echo "   store.py 未变，仍跑一次写模式打开（幂等，几毫秒）。"
fi
"$PY" collector.py status || { echo "❌ 数据库迁移失败，请检查上面报错"; exit 1; }

echo "== 6. 测试 =="
if "$PY" -m pytest tests/ -q; then
    echo "✅ 更新完成（$OLD -> $NEW）"
    echo "   如需回滚： git reset --hard $OLD && \"$PY\" -m pip install -r requirements.txt"
    echo "   数据库回滚： 用第 2 步的备份文件覆盖 nba.sqlite"
else
    echo "❌ 测试未通过。建议回滚： git reset --hard $OLD"
    echo "   原因：新代码在这台机器上跑不通，别让它进定时任务。"
    exit 1
fi
