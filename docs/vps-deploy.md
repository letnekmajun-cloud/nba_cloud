# 把 NBA 预测系统搬到 VPS 上 · 保姆级指南

这份指南假设你**从来没碰过 Linux**。每一步都会说清楚：要敲什么、为什么敲、
敲完应该看到什么、看不到怎么办。

全程大约 40 分钟，其中一半时间是在等下载。

---

## 零、先搞清楚几个词

| 词 | 大白话 |
|---|---|
| **VPS** | 一台放在机房里、永不关机的电脑，你花几美元一个月租它。你在自己电脑上远程控制它。 |
| **SSH** | 「远程登录」的通道。用它你能在自己电脑上敲命令，实际执行的是那台远程电脑。 |
| **终端 / 命令行** | 一个只有文字的黑色窗口，你打字、它执行。没有鼠标点击，全靠输入命令。 |
| **cron** | Linux 自带的「定时闹钟」。你告诉它「每 20 分钟干一次某事」，它就一直照做，不用你管。 |
| **路径** | 文件的位置，像 `C:\nba_forecast` 是 Windows 的写法，Linux 写成 `/opt/nba_forecast`。 |

**本指南里所有 `代码块` 里的内容，都是要你原样敲进终端的**（除了以 `#` 开头的说明文字）。

---

## 一、买一台 VPS

### 选什么配置

| 项目 | 要求 | 说明 |
|---|---|---|
| 系统 | **Ubuntu 22.04 或 24.04** | 最常见，本指南全程按它写 |
| 内存 | **1 GB 就够** | 程序很轻，主要吃内存的是 SQLite 和 PDF 解析 |
| 硬盘 | **20 GB** | 现在数据库约 73 MB，每天增长几 MB，够用很久 |
| 地区 | 新加坡 / 香港 / 日本 / 美国都行 | 主要看访问 ESPN 和你的 LLM 服务快不快 |

便宜的 1 核 1G 方案（约 5 美元/月）完全够。别买太贵的，这套程序不挑机器。

### 买完你会拿到三样东西

1. **IP 地址**，形如 `123.45.67.89`
2. **root 密码**，或者一个 SSH 密钥文件
3. 可能还有 SSH 端口号（默认 22，有的服务商给别的）

**把这三样记下来，下一步要用。**

---

## 二、从你的 Windows 连上去

### 做法

按 `Win + R`，输入 `cmd`，回车。会弹出一个黑色窗口。

然后敲（把 IP 换成你自己的）：

```bash
ssh root@123.45.67.89
```

**这句话在干什么**：`ssh` 是远程登录程序，`root` 是要登录的用户名（Linux 的超级管理员），
`@` 后面那串是那台机器的地址。

### 第一次连接会问你

```
Are you sure you want to continue connecting (yes/no)?
```

输入 `yes` 回车。这是 SSH 在说「我没见过这台机器，你确定信任它吗」，第一次连都要确认一次。

### 接着要密码

```
root@123.45.67.89's password:
```

**注意：输入密码时屏幕上什么都不显示**，不会出现 `***`。这是正常的，Linux 就是这样。
照样敲完按回车即可。

### 成功的样子

你会看到类似：

```
Welcome to Ubuntu 24.04 LTS
root@vps:~#
```

最后那个 `#` 号就是命令提示符，意思是「我在等你的命令」。

> **以后每次要操作 VPS，都是这三步：开 cmd → ssh 登录 → 敲命令。**
> 关掉这个窗口 = 断开连接，但 VPS 上的定时任务照常在跑。

---

## 三、把时区改成 UTC

**这一步不能跳过。**

程序内部按「北京时间」和「美东时间」算比赛日程，但**定时的钟（cron）是按服务器本地时间走的**。
如果你的服务器是北京时间，而 crontab 里写的是 UTC 时刻，任务就会差 8 小时——预测会在下午跑。

所以先把服务器时区统一成 UTC（世界标准时间），后面所有定时都以它为准。

```bash
timedatectl set-timezone UTC
```

**验证一下**：

```bash
date
```

应该输出带 `UTC` 字样，例如 `Wed Dec  3 10:30:00 UTC 2026`。
如果还带 `CST` 或 `+0800`，说明没成功，重新执行上面那条。

---

## 四、装必备软件

Ubuntu 刚装好是很干净的，需要先装几个基础工具。

```bash
apt update
```

**干什么**：刷新「软件清单」。就像手机应用商店先检查有没有新版本。
会刷出一堆文字，正常。

```bash
apt install -y git python3 python3-venv python3-pip cron
```

**干什么**：一次装齐下面这些东西——

| 装的东西 | 用途 |
|---|---|
| `git` | 从 GitHub 下载代码 |
| `python3` | 运行程序（我们用的是 Python 写的） |
| `python3-venv` | 给这个项目单独隔一个 Python 环境，不污染系统 |
| `python3-pip` | 下载 Python 的第三方库 |
| `cron` | 定时任务（闹钟） |

`-y` 的意思是「所有询问都自动回答 yes」，省得它一条条问你。

**验证**：

```bash
python3 --version
```

应该打印 `Python 3.10` 以上（Ubuntu 24.04 一般自带 3.12，够用）。

---

## 五、把代码下载到服务器

### 先建一个放代码的目录

```bash
mkdir -p /opt
```

**干什么**：`/opt` 是 Linux 里约定俗成放「第三方软件」的地方。
`-p` 表示「如果已经有了就别报错」。

### 下载代码

**先在你的 GitHub 上找到仓库地址**，形如：

```
https://github.com/letnekmajun-cloud/nba_cloud.git
```

然后：

```bash
cd /opt
git clone https://github.com/letnekmajun-cloud/nba_cloud.git nba_forecast
```

**这两句在干什么**：

- `cd /opt`：切换当前所在的目录（Change Directory），相当于在文件管理器里双击进某个文件夹
- `git clone 地址 nba_forecast`：把网上那份代码下载下来，存成名为 `nba_forecast` 的文件夹

**成功的样子**：最后会打印 `Resolving deltas: 100% ... done.`

**验证**：

```bash
ls /opt/nba_forecast
```

会列出 `collector.py`、`run_live.py`、`README.md` 等一堆文件。看到它们就说明代码到位了。

### 进入项目目录

```bash
cd /opt/nba_forecast
```

**重要**：后面几乎所有命令都要在这个目录里执行。如果中途你迷路了，敲
`cd /opt/nba_forecast` 就能回来。

提示符会变成：

```
root@vps:/opt/nba_forecast#
```

---

## 六、配置密钥和通知

程序运行需要两样东西：**LLM 的密钥**（做分析用）和**通知渠道**（发报告给你）。

### 复制一份配置模板

```bash
cp deploy/nba.env.example .env
```

**干什么**：把模板文件复制成 `.env`。`.env` 是「环境变量文件」，
里面存密钥这类不能公开的东西——它已经被 git 忽略，不会被上传到 GitHub。

### 打开它来编辑

```bash
nano .env
```

**nano 是最简单的命令行文本编辑器**。用法只有几个：

| 操作 | 怎么做 |
|---|---|
| 移动光标 | 用方向键 |
| 修改文字 | 直接打字，跟记事本一样 |
| 保存 | 按 `Ctrl + O`，然后按回车 |
| 退出 | 按 `Ctrl + X` |

### 填什么

**① LLM 密钥**——从你 Windows 那台机器上照抄。
如果你之前在本地跑过，`C:\nba_forecast\.env` 里就有现成的，把这几行复制过来：

```ini
LLM_API_KEY=你的密钥
LLM_BASE_URL=https://api.commandcode.ai/provider/v1
LLM_MODEL_A=deepseek/deepseek-v4.1-flash-fast
LLM_MODEL_B=gpt-6.1-terra
LLM_FALLBACK_MODEL=deepseek/deepseek-v4-pro
```

> 注意：本地那台用的是 `OPENCODE_` 前缀（`OPENCODE_API_KEY` 等），
> 程序两种前缀都认。你直接用本地的原样内容也行，只要别漏了 `API_KEY`。

**② Telegram 通知**（推荐，能收完整报告附件）

先在 Telegram 里搜 **@BotFather**，跟它说 `/newbot`，按提示起个名字，
它会给你一串 token，长这样：`7712345678:AAH...`

填进 `.env`：

```ini
TELEGRAM_BOT_TOKEN=刚才那串 token
```

**chat_id 先空着**，下一步我们一起查。

保存退出（`Ctrl+O` 回车，`Ctrl+X`）。

### 查 chat_id

**先打开 Telegram，找到你刚建的 bot，给它随便发一句话**（比如 `hi`）。

然后回到服务器终端：

```bash
.venv/bin/python -m nba_data.notify --whoami
```

（如果这一步报「找不到 .venv」，说明虚拟环境还没建——第六章末尾会讲，你可以先跳到「九、初始化」跑完再回来。）

它会列出：

```
找到以下 chat，把 id 填到 TELEGRAM_CHAT_ID：
  123456789   YourName
```

把这串数字填回 `.env` 的 `TELEGRAM_CHAT_ID=`，再存一次。

### 给配置文件上锁

```bash
chmod 600 .env
```

**干什么**：把权限改成「只有 root 能读」。
里面是密钥，不能让别的用户看到。

---

## 七、初始化环境（一键脚本）

前面配好了 `.env`，现在跑一个脚本把剩下的活干完：建虚拟环境、装依赖、跑一遍测试、装定时任务。

```bash
bash deploy/install.sh
```

**它会依次做这些事**，你可以对着看：

| 步骤 | 在做什么 |
|---|---|
| 1 | 检查 python3 / git 在不在，版本够不够 |
| 2 | 检查时区是不是 UTC（不是就退出，让你先改） |
| 3 | 建 `.venv` 虚拟环境，装 `pdfplumber`、`pydantic`、`openai` |
| 4 | 建 `logs`、`reports`、`reports_b`、`dashboard` 目录 |
| 5 | 跑一遍单元测试（应该看到 `99 passed`） |
| 6 | 把定时任务写进 crontab |

**成功的样子**：最后会打印一段「下一步建议」。

### 如果卡在 `pip install`

国内网络装 Python 包可能很慢或超时。换成国内镜像：

```bash
.venv/bin/pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple
.venv/bin/pip install "openai>=1.0" -i https://pypi.tuna.tsinghua.edu.cn/simple
```

然后再跑一次 `bash deploy/install.sh`（它会跳过已装好的部分）。

---

## 八、首次建仓（不搬旧数据）

我们**不把本地数据库搬到 VPS**。服务器从空库开始，所有表（包括新增的
`news_teams`）都由代码在第一次写入时自动创建。

但空库不能直接分析——程序要先用历史比赛算出「球队实力评级」，
每队至少 6 场才够。所以第一次必须回填一段历史。

### 一条命令搞定

```bash
bash deploy/first_run.sh
```

**它会依次做这些事**：

| 步骤 | 干什么 | 耗时 |
|---|---|---|
| 0 | 打开数据库（建表，包括 `news_teams`） | 1 秒 |
| 1 | 抓当前赛程 + 30 队球员名单 | 1 分钟 |
| 2 | **回填 45 天完赛比分**（评级的原料） | 1–2 分钟 |
| 3 | 回填 45 天球员单场数据（B 轮要用） | 8–15 分钟 |
| 4 | 回填 45 天球队统计（回合效率研究用） | 8–15 分钟 |
| 5 | 抓当天伤停和新闻 | 1 分钟 |
| 6 | 自检：打印入库了多少场、覆盖多少队 | — |

**总共约 20–35 分钟**，大部分时间在第 3、4 步（每场比赛要单独请求一次）。

**中途断了不要紧**：脚本是幂等的，已经抓过的会跳过，重跑会接着做。

### 成功的样子

最后会打印：

```
   已入库完赛 412 场 | 有球员数据的比赛 398 场 | 覆盖 30 队
== 完成。接着跑一次分析验证： ./run_analyze.sh ==
```

### 如果比分偏少

自检会提示 `⚠️ 比分偏少`。加大天数重跑：

```bash
bash deploy/first_run.sh 60
```

> **为什么不用旧库？**
> 旧库里有 174 场是 `first_seen` 为空的早期回填数据，新代码会把这些排除掉
> （避免回测读到"当时还不知道"的比分）。从零建仓反而干净：每一场都有真实
> 的首次采集时间。
>
> 代价是：历史预测记录（A/B 对比样本）不延续，从上线这天重新开始积累。

---

## 九、第一次手动跑一遍（重要）

**别急着等定时任务**。先手动跑一次，确认整条链路通。

### 第一步：跑一轮采集

```bash
./run_collect.sh
```

**干什么**：抓最新赛程、比分、伤停、新闻、球员名单。

> 如果你已经跑过第八章的 `first_run.sh`，这一步可选——它只是把数据更新到此刻。

**成功的样子**：最后几行类似
`players: upserted 531 change(s); players table now has 532`

### 第二步：跑一次分析

```bash
./run_analyze.sh
```

**干什么**：A/B 两轮同时分析今天的比赛，然后推送报告到 Telegram。

**成功的样子**（大约 5–15 分钟后）：

```
A 轮 覆盖 8 场，下注建议 2 条
· 孟菲斯灰熊@底特律活塞 | 主胜58% | 模型51%/市场59% | 净+3 | 总216
...
B 轮 覆盖 8 场，下注建议 1 条
...
sent to: telegram:document
```

**同时你的 Telegram 应该收到两条带附件的消息。**

### 如果 Telegram 没收到

单独测一次推送：

```bash
.venv/bin/python -m nba_data.notify "测试" "这是一条测试消息"
```

- 打印 `sent to: telegram` → 通了，分析那边可能没生成报告
- 打印 `sent to: none (logged only)` → `.env` 里没配好
- 打印一行红色报错 → 把报错发我，常见原因：
  - `401 Unauthorized`：token 写错了
  - `400 Bad Request: chat not found`：chat_id 错了，或者你**还没给 bot 发过消息**

---

## 十、确认定时任务装好了

```bash
crontab -l
```

**干什么**：列出当前所有定时任务。应该能看到四行：

```
*/20 * * * *  ... run_collect.sh      ← 每 20 分钟采集一次
2 23 * * *    ... run_analyze.sh      ← 每天 UTC 23:02（北京次日 07:02）分析
0 9 * * 1     ... run_weekly.sh       ← 每周一 UTC 09:00（北京 17:00）周报
0 10 * * *    ... backup_to_git.sh    ← 每天 UTC 10:00（北京 18:00）备份
```

**这四行的时刻都是 UTC**，换算成北京时间就是：

| 任务 | UTC | 北京时间 |
|---|---|---|
| 采集 | 每 20 分钟 | 每 20 分钟（不看时区） |
| 分析 | 23:02 | **次日 07:02** |
| 周报 | 周一 09:00 | **周一 17:00** |
| 备份 | 10:00 | **18:00** |

> 因为 UTC 比北京晚 8 小时，「UTC 23:02」其实是北京的「第二天早上 7:02」。

---

## 十一、关掉 Windows 上原来的定时任务

**这一步别忘了。** 如果两边都在跑，会同时写数据库、互相打架。

在你的 **Windows cmd** 里执行（不是 SSH 里）：

```bash
schtasks /change /tn nba_collect /disable
schtasks /change /tn nba_analyze /disable
schtasks /change /tn nba_analyze_b /disable
schtasks /change /tn weekly_review /disable
schtasks /change /tn daily_kickoff /disable
```

**干什么**：把本地这 5 个计划任务停掉。`/disable` 是禁用，随时能用 `/enable` 恢复。

电脑本身照常用，只是不再自动采集和分析了。

---

## 十二、日常怎么查看

### 看任务有没有在跑

```bash
tail -f logs/collect.log
```

**干什么**：`tail -f` 是「实时看文件末尾」。有新内容会自动滚出来。
**按 `Ctrl + C` 退出**（这只退出查看，不影响程序）。

### 看今天分析得怎么样

```bash
cat logs/analyze_a.log | tail -30
```

**干什么**：看 A 轮日志的最后 30 行。

### 看数据面板

```bash
.venv/bin/python -m nba_data.dashboard
```

**干什么**：生成一个 `dashboard/index.html` 文件（数据面板，含 30 队档案、球员名单、赛程盘口）。
生成后你可以在自己电脑上用 `scp` 把它下载下来，双击打开看：

```bash
# 在 Windows cmd 里执行
scp root@123.45.67.89:/opt/nba_forecast/dashboard/index.html C:\Users\你的用户名\Desktop\
```

### 看最近的通知记录

```bash
tail -20 logs/notify_out.log
```

**干什么**：所有推送（成功或失败）都会在这里留一行。

---

## 十三、出问题怎么办

### 分析没跑 / 没收到消息

**第一步：看有没有报错**

```bash
tail -50 logs/analyze_a.log
tail -50 logs/analyze_b.log
```

**第二步：看报告生成没**

```bash
ls -lh reports/ reports_b/
```

文件名是**美东日期**的。比如北京时间 12-04 早上 7 点，文件名会是 `2026-12-03.md`
（因为那时美国还是 12 月 3 日傍晚）——**不是出错，是设计如此**。

**第三步：看定时任务有没有执行**

```bash
grep CRON /var/log/syslog | tail -20
```

### 常见错误对照表

| 现象 | 原因 | 怎么办 |
|---|---|---|
| `No such file or directory` 提到 `.venv/bin/python` | 虚拟环境没建 | 跑 `bash deploy/install.sh` |
| `ModuleNotFoundError: No module named 'pdfplumber'` | 用了系统 python 而不是 `.venv` 里的 | 命令前加 `.venv/bin/`，或用 `./run_xxx.sh` 脚本 |
| `another run_live instance is running` | 上一次还没跑完 | 等几分钟；确实卡死了就 `rm run_live*.lock` |
| Telegram 401 | token 错 | 重新找 @BotFather 复制 |
| Telegram `chat not found` | 没给 bot 发过消息，或 chat_id 错 | 先给 bot 发一句话，再跑 `--whoami` |
| 采集日志里 `WinError 10061` / `handshake timed out` | 服务器访问 ESPN 不通 | 检查 VPS 商家是否限制出境，或换机房 |
| 报告里说「分析为空」 | LLM 密钥没配好 | 检查 `.env` 的 `API_KEY` |

### 磁盘满了

```bash
df -h /
```

看 `Use%` 那一列。超过 85% 就要清理了。最占地方的是：

```bash
# 看谁最占地方
du -sh /opt/nba_forecast/*
```

`llm_calls.sqlite`（LLM 调用审计）会一直长，可以定期清空旧记录。

---

## 十四、以后要改代码怎么办

**不要直接 `git pull`。** 用这个：

```bash
cd /opt/nba_forecast
bash deploy/update.sh
```

它会按顺序做六件事，每一步都会打印：

```
使用解释器: .venv/bin/python
== 1. 工作区检查 ==      有未提交改动就罢工，不会覆盖你的手改
== 2. 备份数据库 =="      -> nba.sqlite.bak-20261204-101500 (56M)，只留最近 3 份
== 3. 拉取代码 ==         git pull --ff-only，有分叉就停
   本次变更：
     3a49830 Fix point-in-time data and news associations
== 4. 依赖 ==            requirements.txt 变了才重装；缺 openai 会补装
== 5. 数据库结构变更 ==   用写模式打开一次库（关键，见下）
== 6. 测试 ==            ❌ 不过就提示你回滚
```

### 如果服务器落后很多版本 / 有本地改动

`update.sh` 遇到「有未提交改动」或「本地有提交」会直接停下——这是刻意的，
免得覆盖掉你或别人在服务器上直接改的东西。这种情况手动处理：

```bash
cd /opt/nba_forecast

# 1. 先看清现状：有没有本地改动、落后多少个提交
git status --short
git log --oneline -3
git fetch origin
git log --oneline HEAD..origin/main | wc -l      # 落后几个提交

# 2. 把本地改动留个底（万一要回头看）
git diff > /tmp/local-$(date +%F).patch

# 3. 确认不要了，就对齐到远程（会丢弃本地改动与本地提交）
git reset --hard origin/main

# 4. 应用数据库结构变更 —— 关键，只读连接不会建表
.venv/bin/python collector.py status

# 5. 依赖（requirements.txt 变了才有必要）
.venv/bin/pip install -r requirements.txt
.venv/bin/pip install "openai>=1.0"

# 6. 跑测试，应为 124 passed（Linux 上另有 1 skipped）
.venv/bin/python -m pytest tests/ -q
```

### 最容易踩的坑：改了表结构却"没生效"

分析、面板、结算**全部用只读连接打开数据库**（`Store(..., readonly=True)`），
而建表和迁移只在**写模式**打开时执行（`collector.py`）。

所以只 `git pull` 不跑采集，新表/新列永远不会出现，然后分析在某个字段上报
`no such column`。

`update.sh` 第 5 步就是干这个的——用 `collector.py status` 触发一次写模式打开
（幂等，几毫秒）。

> 手动操作时等价于：`python collector.py status`。**只要跑过任何 `collector.py`
> 命令就行**，因为它一启动就会建表。

### 其它注意事项

| 事项 | 说明 |
|---|---|
| **系统升级后 venv 可能失效** | `apt upgrade` 把 python3.12 换成 3.13 后，`.venv` 里的解释器就没了。`update.sh` 会检测并提示 `rm -rf .venv && bash deploy/install.sh` |
| **crontab 不会自动更新** | `install.sh` 只在没装过时追加。如果仓库里改了定时时刻，要手动 `crontab -e` 合并新条目，保留原有任务 |

| **`.env` 不受影响** | 它在 `.gitignore` 里，`git pull` 不会覆盖，放心改 |
| **不需要重启任何东西** | 采集和分析都是 cron 每次新起进程；面板是静态文件，重新生成即生效 |
| **面板服务只在改端口时需要动** | 改了 `DASHBOARD_PORT` 要重写 systemd unit；只换 `index.html` 不用 |

面板预测报告刷新安排在北京时间 07:20 至 09:00，每五分钟一次（服务器 UTC 时区）。已有服务器须将 `deploy/crontab.txt` 中三条 `dashboard-refresh.log` 条目合并到现有 crontab，并替换旧版面板刷新条目以免重复；这只生成面板，不触发分析或发送。生成中的报告会逐步出现，浏览器需要重新加载才能看到最新页面。
| **确认时区没被改** | `timedatectl` 输出应为 `UTC`。某些系统升级会动它 |
| **别在采集/分析进行中更新** | 改到一半的文件可能被正在跑的进程读到。先 `crontab -l` 看时刻，避开整点 |
| **`llm_calls.sqlite` 会一直长** | 定期看 `du -sh llm_calls.sqlite`，必要时删旧记录 |

### 回滚

`update.sh` 失败时会打印回滚命令，通常是：

```bash
git reset --hard <更新前的提交>
.venv/bin/pip install -r requirements.txt
```

数据库要回滚的话，用它第 2 步生成的 `nba.sqlite.bak-*` 覆盖 `nba.sqlite`。

---

### 数据源报警怎么判断真伪

如果收到「采集源 [injuries] 已连续 N 次失败」，先跑：

```bash
.venv/bin/python scripts/probe_sources.py
```

看第一项（**伤停PDF 历史参考**）：

| 结果 | 含义 | 处理 |
|---|---|---|
| `HTTP 200` | 站点可达。之前的 403 只是「该时刻还没发布报告」 | 忽略告警 |
| `HTTP 403` | 连必定存在的历史报告都拒了 → **本机 IP 被 Akamai WAF 封** | 等 24–48 小时自然解封；或重建 VPS 换 IP；临时可设 `HTTPS_PROXY` 走代理 |
| 超时/连接失败 | 出口网络问题 | 查商家是否限制出境 |

**注意**：`www.nba.com` 的 HTML 页面即使访问正常也会 403（Akamai 拦非浏览器 UA），
那个 403 **不代表**本机被封。判断依据只看 `ak-static` 上的 PDF。

另外 `cmd_injuries` 已经内置了防误判：连续多个「早该发布」的时点都 403 时，
它会先去取一份**必定已存在**的历史报告做裁决，只有那份也 403 才判定为封禁；
判定为封禁时**不写负缓存**，解封后会自动补抓。

---

### 如果 IP 被封且换不了

Akamai 按源 IP 封了 nba.com 时（`probe_sources.py` 第一项 403），系统会自动降级，
**不需要人工干预**：

1. 检测到连历史报告也 403 → 写入降级标记（`meta.inj_blocked_until` = 现在 + 48 小时）
2. 降级期内**不访问 nba.com**（继续打只会加重封禁，也避免告警刷屏）
3. 伤停自动改用 ESPN（`provider.injury_report` 的兜底分支），
   报告里每条带 `[via ESPN]`，A/B 看得到来源降级
4. 48 小时后自动复检一次官方源；仍失败就再延 48 小时（**这就是长期降级态**）

> 2026-12-04 起本机 IP 被封，到 12-14 仍 403，已按**长期降级**接受：
> 伤停长期走 ESPN 兜底，48 小时自动复检只是"万一解封能自动切回"的保险，
> 不再是等它恢复的临时措施。

随时查看当前状态：

```bash
.venv/bin/python collector.py status
# injury source:  ESPN 兜底（官方 PDF 不可用：nba.com 403；下次自动复检 ...）
```

想提前确认是否解封（会真实请求一次 nba.com）：

```bash
.venv/bin/python scripts/probe_sources.py        # 只看，不改状态
.venv/bin/python collector.py injuries --force   # 立即探测；若通了会自动切回官方 PDF
```

**代价**：官方 PDF 是 T1（含 Questionable/Doubtful/Probable 细分与申报时点），
ESPN 只有 Out/Day-To-Day。伤停判断的精度会下降，但不会中断。

---

## 十五、最后检查清单

部署完成后，对着这张表确认一遍：

| 检查项 | 命令 | 期望结果 |
|---|---|---|
| 时区是 UTC | `date` | 带 `UTC` 字样 |
| 代码在 | `ls /opt/nba_forecast/run_live.py` | 文件存在 |
| 配置在 | `ls -l /opt/nba_forecast/.env` | 权限 `-rw-------` |
| 依赖装好 | `.venv/bin/python -c "import pdfplumber"` | 无报错 |
| 测试通过 | `.venv/bin/python -m pytest tests/ -q` | `102 passed` |
| 数据库在且已建仓 | ``.venv/bin/python -c "import sqlite3;c=sqlite3.connect('nba.sqlite');print(c.execute('SELECT COUNT(*) FROM results').fetchone()[0])"` | 输出 > 60（完赛场次） |
| 表已建全 | `.venv/bin/python -c "import sqlite3;print([r[0] for r in sqlite3.connect('nba.sqlite').execute(\"SELECT name FROM sqlite_master WHERE type='table'\")])"` | 含 `news_teams` |
| 通知通 | `.venv/bin/python -m nba_data.notify "测试" "ok"` | `sent to: telegram` |
| 定时任务在 | `crontab -l` | 四行任务 |
| 本地已停 | Windows cmd: `schtasks /query /tn nba_collect` | 状态 `Disabled` |

全部打勾，就完成了。第二天早上 7 点，你的 Telegram 会收到第一份自动报告。

---

## 附：这套东西到底在干什么（给非技术的你）

如果你想知道每天发生了什么，一句话版本：

1. **每 20 分钟**，程序去 ESPN 的公开接口拿：赛程、比分、盘口、伤停名单、新闻、球员数据
2. **每天早上 7:02**，程序根据历史战绩算出一套「球队实力评分」，再让 AI 结合伤停和新闻做修正
3. 把 AI 的判断和博彩市场的价格**按 2:8 的权重混合**
4. 如果混合后的概率和市场价格差得够多，就建议下注，并按比例算出建议金额
5. 把结果整理成报告，发到你 Telegram
6. **每周一**，统计这周赚了还是亏了；**每天 18:00**，把数据库备份到 GitHub

同时还在偷偷跑一个 **A/B 实验**：A 轮用老算法，B 轮用一个「敢给极端概率」的新算法，
两轮每天同时跑同一批比赛，看谁的判断更准、更赚钱。

### 公网查看浅色面板（HTTPS + 登录）

面板数据由服务器生成，Caddy 提供 HTTPS 和浏览器登录框。需要一个指向服务器公网 IP 的域名、可从公网访问的 80 和 443 端口，以及已安装并运行的 Caddy。80 端口用于证书申请和跳转；不要直接公开 8765 端口。下面命令在服务器上执行。

1. 从 GitHub 更新到包含本功能的版本，进入项目目录，安装本机面板服务：

```bash
cd /opt/nba_forecast
git pull
sudo bash deploy/install_dashboard.sh
```

脚本启动只监听 `127.0.0.1:8765` 的服务。每次采集后页面自动更新；用户需刷新浏览器查看新内容。若用 `DASHBOARD_PORT` 更改端口，请同时修改下面的代理端口。

2. 运行 `caddy hash-password`，按提示输入一个强密码并复制输出的哈希值。不要把明文密码或哈希提交到 GitHub。复制仓库中的 `deploy/Caddyfile.example` 站点块，合并到服务器 `/etc/caddy/Caddyfile`：将 `nba.example.com` 改为实际域名，`dashboard` 改为登录用户名，将 `REPLACE_WITH_CADDY_PASSWORD_HASH` 改为上一步的完整哈希。不要覆盖服务器上已有的其他站点配置；配置文件需仅允许管理员修改。

```bash
sudo chmod 600 /etc/caddy/Caddyfile
sudo caddy validate --config /etc/caddy/Caddyfile
sudo systemctl reload caddy
```

如果 Caddy 尚未运行，先根据服务器环境安装并启动 Caddy；如果验证失败，不要重载。Caddy 会为域名自动申请和续期 HTTPS 证书。登录用户名和密码在浏览器提示框中输入；增加用户或撤销用户需在服务器 Caddy 配置中修改并重新验证、重载。HTTP Basic 登录依赖 HTTPS，浏览器可能缓存凭据，请避免在公共设备保存密码。

3. 访问 `https://你的域名/`，应先看到登录提示；输入正确凭据后才显示面板。可在自己的终端验证未登录请求返回 401：

```bash
curl -I https://你的域名/
```

服务状态和日志分别使用 `systemctl status nba-dashboard caddy`、`journalctl -u nba-dashboard -n 50` 和 `journalctl -u caddy -n 50` 查看。证书申请失败时检查 DNS 指向、80/443 防火墙与端口占用；不应绕过 HTTPS 暴露面板。
