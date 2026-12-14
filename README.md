# NBA 赛前预测流水线 —— 数据层（nba_data）

为 `nba_llm_pipeline.py` 实现 `DataProvider` 的完整数据采集层。
**全部免费源、零 API key、已在本机逐项实测可用（2026-11-05）。**

## 架构

```
源适配器（nba_data/espn.py, nba_data/injpdf.py）
  ├─ 赛程   ESPN scoreboard（按 ET 日期，昨天/今天/明天）     ──► games
  ├─ 盘口   ESPN summary → pickcenter（DraftKings，含开盘价） ──► market_quotes (append-only)
  ├─ 裁判   ESPN summary → gameInfo.officials                 ──► game_details  (append-only)
  ├─ 伤病   NBA 官方报告 PDF（T1 权威源）                      ──► injury_reports(append-only)
  └─ 新闻   ESPN news API（按队过滤，T2）                      ──► news_items    (去重+tier)
                     │  全部带 fetched_at(UTC) + 原始数据
                     ▼
           SQLite 点时库 nba.sqlite（append-only 快照）
                     │  按 as_of 过滤（"≤ as_of 的最新一条"）
                     ▼
      StoreProvider(DataProvider)   ← 实盘传 now，回测传历史时间，同一份代码
```

关键性质：

- **项目分两部分，库是唯一合同**：`collector.py`（日常采集，全天候，
  append-only 写库）与 `run_live.py`（赛前分析，只读）完全解耦——
  采集不懂分析，分析不碰采集；分析侧用 `Store(..., readonly=True)` 物理只读，
  误写会直接报错而不是污染快照。哪天要把采集搬去云服务器/另一台机器，
  只需挪走 collector.py + nba_data 的采集模块 + nba.sqlite。
- **回测无泄漏**：快照表只追加不修改；`StoreProvider` 的所有查询都带 `as_of`，
  回测时传历史时刻即可重放当时所见（数据要从现在开始积累）。
- **盘口历史自建**：`move_log` / 开盘线靠反复运行 `collector.py summaries` 积累
  （ESPN 每次快照自带 open/close，即使只抓一次也有开盘价可对照）。
- **tier 在采集时打标**：ESPN 新闻固定 T2（全国性媒体）；官方伤病报告单独走
  `injury_report()` 通道（Prompt A 的 `<injury_report>` 输入）。

## 已验证的数据源细节

| 数据 | 端点 | 备注 |
|---|---|---|
| 赛程 | `site.api.espn.com/.../nba/scoreboard?dates=YYYYMMDD` | ET 日期；含 venue/状态 |
| 盘口 | `.../nba/summary?event=<id>` → `pickcenter[0]` | DraftKings；`spread` 已是主队视角（主让4.5=-4.5，已实测）；含 `moneyline`/`total`/`pointSpread` 的 open+close |
| 伤病 | `ak-static.cms.nba.com/referee/injury/Injury-Report_<YYYY-MM-DD>_<hh_mmPP>.pdf` | 2025-12-22 起 15 分钟粒度；未发布返回 403（用作存在性探测）；约 17:30 ET 后有当日主报告 |
| 新闻 | `.../nba/news?limit=50&team=<espn_id>` | ESPN = T2 |
| 裁判 | summary → `gameInfo.officials` | 一般比赛日当天才有 |

PDF 表格版式（已逆向）：记录间距 36pt；**Reason 双行文本分布在球员行上/下 7pt**；
列 x 边界 `COL_EDGES` 在 `injpdf.py`（NBA 改版 PDF 时需重新标定）。

## 快速开始

```bash
pip install -r requirements.txt       # openai 仅真实 LLM 模式需要（见该文件注释）
python collector.py all                # 采集：赛程/盘口/伤病/新闻
python run_live.py --hours 18 --fake-llm   # 端到端验证（显式 FakeLLM，不调 LLM API）
```

配置一律写在项目根目录的 **`.env`**（零依赖加载器 `nba_data/dotenv.py`，
必须放在 import 之前生效——本项目两入口已处理好；语法支持
`KEY=value`、带引号带 `#` 的值、`export` 前缀、`#` 注释）：

```ini
# LLM 服务商：默认 Command Code（OpenAI 兼容 + Anthropic /messages，Bearer 鉴权）
CMD_API_KEY=
# CMD_BASE_URL=https://api.commandcode.ai/provider/v1     # 默认值，一般不用写
CMD_MODEL_A=               # 阶段 A 抽取，可用便宜/快的模型
CMD_MODEL_B=               # 阶段 B 判断，建议强模型
# 可选
# LLM_TIMEOUT=90           # 单次请求超时秒数；推理型模型阶段 B 较慢时调大（如 240）
# LLM_MAX_TOKENS=8192      # 仅 Claude 的 /messages 路径使用
NBA_DATA_DB=nba.sqlite
NBA_DB=llm_calls.sqlite
```

变量前缀按优先级取 `LLM_*` > `COMMANDCODE_*` > `CMD_*` > `OPENCODE_*`（旧）：
取**第一个设置了 `*_API_KEY` 的前缀**，`BASE_URL` / `MODEL_A` / `MODEL_B` 都从同一前缀读，
所以 `.env` 里残留的旧 `OPENCODE_*` 不会和新 key 串用。**新增 `CMD_API_KEY` 的同时，
务必把 `CMD_MODEL_A` / `CMD_MODEL_B` 也写进去**。

**配置不全不会产生假数据。** 缺 key、缺模型或没装 `openai` 包时，`run_live.py` 不做任何分析：
写一份「分析为空」报告（`reports/analysis_<日期>.md`，注明缺哪几项；若模型留在旧前缀下会提示改名），
打印 `ANALYSIS EMPTY: …` 并以退出码 2 结束，每天 07:02 的弹窗也会显示原因。
只有显式加 `--fake-llm` 才会使用 FakeLLM（仅用于验证数据链路，输出不是真实预测）。

Command Code 的路由规则（`LLMClient` 已自动处理）：
- **Claude 系列**（模型 ID 不带 `/`，如 `claude-sonnet-5-5`）只支持 Anthropic `/messages`，
  发到 `/chat/completions` 会返回 400；其余模型（`deepseek/…`、`gpt-…`、`z-ai/…` 等）走 `/chat/completions`。
- 某些模型不接受自定义 `temperature`（400 且报错含 temperature）：自动去掉后重试，并记住该模型。
- 401/403/413 等配置、权限类错误不重试，直接报错（阶段 B 不会把它当成"样本不足"吞掉）；429/5xx 指数退避重试。
- 用 `python nba_llm_pipeline.py --list-models` 查可用模型及各自支持的端点。

真实环境变量可覆盖 `.env` 同名键（方便临时调试不改文件）。
选好模型填入后，无需 `set` 环境变量即可直接真实运行：

```bash
python nba_llm_pipeline.py --list-models
python run_live.py --hours 18
```

指定单场：`python run_live.py --game-id 401909936`。
结果逐场打印并追加到 `results.jsonl`（UTF-8）。

分析窗口按北京时间自动限定（2026-11-16 起）：**13:00–23:59 运行 → 未来 24 小时内
开赛的比赛；0:00–12:59 运行 → 仅当天北京时间 15:00 前开赛的比赛**；36 小时为硬顶。
手动/定时一视同仁：`--game-id` 指定单场同样按当前时间算窗口，窗口外直接拒绝；
`--hours` 只能把窗口进一步收窄，不能越过规则上限。
定时分析每天 07:02 运行一次，**错过不补跑**（StartWhenAvailable 已关闭）。

## 独立基线（真实观点源）

要产生能和盘口对抗的"真观点"，基线不能抄盘口。`python collector.py results
--results-days 45` 回填完赛比分（首次建仓，日常增量用默认 3 天）后，
`PowerRatingsBaseline`（`nba_data/ratings.py`）只用历史比赛结果计算：

- 每队攻/防评分（场均得/失分向联盟均值收缩，场次越少收缩越强）
- 主场优势 hca、残差 sd（从结果拟合）
- 预期比分 → 独立的胜率/让分/总分 —— 与市场分歧才是 edge 的来源

run_live.py 默认启用它（数据不足自动降级 market 占位基线）。

### A/B 实验：评级算法之争（B 轮，2026-12-07 起改版）

A 轮（07:02）保持**原始场均得分**评级，**仍是主报告**；B 轮在**同一时点 07:02**
用 `nba_data/efficiency_baseline.py` 的 `EfficiencyBaseline` 并行跑：

```
POSS  = FGA + 0.44·FTA − OREB + TOV      每队单场回合数
ORtg  = 100·得分/POSS ，DRtg = 100·失分/POSS
P     = (Pace_H + Pace_A)/2              预计本场回合数
E_H   = ORtg_H · DRtg_A / L              乘法模型（L = 联盟每百回合得分）
S_H   = P · E_H / 100 ± hca/2
```

**为什么换成这个**：原始场均分把「节奏快」和「进攻强」混在一起——跑得快的队
场均分天然高，但每回合未必更有效率。效率口径能把两者分开，直接影响让分与总分。

**两轮只差「评级怎么算」**：其余参数完全一致（shrink=6、prob_temp=1、
球员伤停修正 k_net=0.20），这样结果可归因。

**已知劣势**：效率模型依赖 `team_stats`，样本比 A 少（实测 187 场 vs 209 场，
差的是缺球队统计的老比赛）。

**先验判断（不乐观）**：P1 的 walk-forward 检验中，效率口径让分 MAE 10.92
vs 原始 11.16，t=-0.94，未达显著；且 t 值随样本增大在**持续衰减**
（-1.47 → -1.25 → -0.94）。所以这只是实验，不动 A。

> **上一版 B 轮（球员级伤停 + 离散度校准）已下线**：检验发现 `prob_temp` 只作用于
> 胜负概率，而胜负盘因 Brier 差已被停用；把温度套到让分/大小分上会让 Brier 单调变差
> （详见下文「温度缩放为什么只作用于胜负概率」）。

隔离方式（两轮可同时运行）：

| 项目 | A 轮 07:02 | B 轮 07:02 |
|---|---|---|
| 评级 | 原始场均得分（PowerRatings） | **回合数 × 攻防效率** |
| 报告 | `reports\analysis_*.md` | `reports_b\analysis_*.md` |
| 预测库 | `analysis.sqlite` | `analysis_b.sqlite` |
| 结果 | `results.jsonl` | `results_b.jsonl` |
| 锁 | `run_live.lock` | `run_live_b.lock` |
| 弹窗 | 有（模态） | 无（仅气泡通知） |

对比工具：`python scripts/ab_compare.py` —— 只比较两轮**共同覆盖**的比赛，
输出胜率 Brier / 让分 MAE / 与市场分歧。样本 ≥30 场且 B 持续更优才考虑切换。

手动复核两轮的数值差：`--baseline efficiency` 可单独跑 B 的评级口径。

**B 轮怎么知道跑完了**：全程静默（无控制台窗口、无弹窗），结束时有三种查看方式——
1. Windows 通知区**气泡提醒**（不阻塞，十几秒后自动消失）
2. `logs\analyze_b_status.txt` 一行状态：结束时刻 / 完成或异常 / 用时 / 覆盖场次与下注条数 / 报告路径
3. 数据面板顶部「分析任务状态」表，A、B 两行并列（`daily_kickoff` 每次刷新）

A 轮跑完照旧弹模态框（它是主报告），同样写 `logs\analyze_a_status.txt` 供面板读取。

#### B 轮新增：离散度校准（2026-11-30 起）

B 轮在球员级伤停修正之外，再加一层**概率温度** `prob_temp`：
`p = Φ(prob_temp × margin / sd)`，配合 `shrink=1.0`（取消向联盟均值收缩）。

依据是 236 场 walk-forward 实测：模型**预测让分的标准差只有 3.61**，而实际净胜分
标准差约 14——概率被压在 0.30~0.76，等于永远不给强队高概率。

| λ (prob_temp) | 70%+ 桶预测 | 70%+ 桶实际 | 偏差 | Brier |
|---|---|---|---|---|
| 1.0（A 轮现状） | 71.5% | 88.9% | **+17.4%** | 0.2241 |
| 1.4 | 74.8% | 79.4% | +4.6% | 0.2198 |
| 1.6 | 76.4% | 79.1% | +2.6% | 0.2188 |
| **1.8** | 78.0% | 78.0% | **0.0%** | **0.2183** |

对即将开赛比赛的实测：概率标准差 A 0.085 → B 0.181（市场 0.206），
平均与市场分歧 A 8.7 → B 7.8 个百分点，护栏触发 A 2/7 → B 1/7。
典型改善：`OKC@BKN` A 给 42.5%（市场 26.6%，差 16 点），B 给 26.1%（差 0.5 点）。

A 轮代码路径完全未变（`prob_temp` 默认 1.0，有回归测试保证输出逐位一致）。
B 轮参数通过 `PlayerBaseline(shrink=1.0, prob_temp=1.7)` 传入。

#### B 轮模型选择（2026-11-30 实测）

`run_live.py --model-a/--model-b` 可按分组覆盖模型；`analyze_b_notify.ps1` 顶部
`$ModelA`/`$ModelB` 留空即沿用 `.env`。

| 模型 | 结果 |
|---|---|
| `zai-org/glm-5.3` | 真实 prompt 下每次 >90s 超时，5 次重试全失败 ❌ |
| `z-ai/glm-5.3-flashx` | 41~54s，合规；但偶发单次 450s，单场约 13 分钟 |
| **`gpt-6.1-terra`** | **约 8s，5/5 一次通过 schema，单场约 50 秒** ✅ |

`gpt-6.1-terra` 还表现出正确的方法论：给它「伤停缺口 -18 分 + 盘口已从 -1.5 移到
-5.5」的强信号，它判断该变化已被消化、不重复计入，只对未定价的「背靠背 →
休息差」给出 -0.8~-1.0 分的独立修正。

自 2026-11-30 起 **A、B 两轮都用 `gpt-6.1-terra`**（`.env` 的 `OPENCODE_MODEL_B`），
抽取仍用便宜的 `deepseek-v4.1-flash-fast`。

**限速兜底（每场一次，不跨场）**：某模型连续 **3 次** 429 后，**本场比赛**余下调用
改走 `FALLBACK_MODEL`（`.env` 的 `OPENCODE_FALLBACK_MODEL` =
`deepseek/deepseek-v4-pro`）；下一场开始时 `LLMClient.begin_game()` 自动切回主模型。
报告第三节会标出 `gpt-6.1-terra → deepseek/deepseek-v4-pro（本场限速兜底）`，
`llm_calls.model` 记的是**实际使用的模型**，事后可查。
非 429 的瞬时错误（5xx）仍按原样在同模型上重试 + 指数退避。

**注意**：B 轮同时差两个变量（离散度校准 + 球员伤停修正），赢了也无法归因。

#### 温度缩放为什么只作用于胜负概率（2026-12-07 检验）

有人会问：既然模型概率过度集中，为什么不把 `prob_temp` 也套到让分/大小分上？
**数据不支持，别套。** 复检命令：`python scripts/prob_calib.py`

| λ（缩放） | 大小分 Brier | 让分 Brier |
|---|---|---|
| 0.6 | **0.2518** | **0.2506** |
| 1.0（现状） | 0.2534 | 0.2519 |
| 1.6 | 0.2565 | 0.2548 |
| 2.0 | 0.2589 | 0.2573 |

单调变差。拟合 `P = Φ(β·z)`：大小分 β=-1.37(±1.45)、让分 β=+0.09(±1.09)，
**都远小于 1** —— 不是过度集中，而是已经偏自信。

原因在 z 的离散度：`z =（融合估计 − 盘口）/ sd` 的 sd 只有 **0.086 / 0.119**。
融合后总分与盘口平均只差 **0.53 分**、净胜只差 **0.08 分** —— 半个点的分歧
本来就只值 P≈0.52。硬放大到 0.6，是在制造数据支撑不了的信心。

所以：**胜负概率（模型独立观点）需要摊开，让分/大小分（80% 市场权重）不需要。**
这也意味着 B 轮在「实际下注的两个市场」上已经没有有效杠杆了。

#### A/B 的判定口径（2026-12-03 起，写进周报）

**只看两个指标：概率离散度 + 累计 ROI。不看 Brier。**

理由：要检出回测里 0.006 量级的 Brier 差异需要**上万场**样本，一个赛季只有
~1230 场，这个指标在可预见的未来都给不出答案。而离散度是**确定性的**——
它衡量模型有没有能力表达强观点，不需要样本量支撑；ROI 虽然噪声大，
但累计到 100 注以上才有参考价值。

周报开头固定输出：

| 指标 | 说明 |
|---|---|
| 概率离散度 sd | 基线概率的标准差。A 目前 ~0.10（19 场里 0 场强观点），B ~0.24（10/19 强观点） |
| 强观点场次 | \|p-0.5\| ≥ 0.25 的场次数，直接反映"敢不敢给极端概率" |
| 累计 ROI | 价值注累计盈亏 / 风险敞口；<100 注时明确标注"看不出东西" |

B 轮每天跑完会自动结算自己的账本（`analysis_b.sqlite`），周报再汇总一次。

### 部署：Windows 本地 / Linux VPS 两套等价实现

Python 部分（采集、解析、评级、报告、结算、面板）跨平台，约 4400 行；
Windows 专属的只有约 240 行 .bat/.ps1（定时 + 弹窗 + 同步）。两套入口功能一一对应：

| 功能 | Windows | Linux / VPS |
|---|---|---|
| 采集（每 20 分钟） | `run_collect.bat` → 计划任务 | `run_collect.sh` → cron |
| 分析（北京 07:02，A+B 同时） | `run_analyze.bat` + `run_live_b.bat` | `run_analyze.sh`（两轮并行） |
| 周报（周一 17:00） | `run_weekly.bat` | `run_weekly.sh` |
| 通知 | 屏幕 MessageBox | `nba_data.notify`（webhook / Telegram / 日志） |
| 云端数据 | `sync_cloud.bat` + data 分支合并 | 不需要（VPS 常驻，库在本地盘） |

**VPS 安装**（Ubuntu/Debian，系统时区必须是 UTC）：

```bash
git clone <repo> /opt/nba_forecast && cd /opt/nba_forecast
cp deploy/nba.env.example .env && chmod 600 .env   # 填 LLM_API_KEY 与通知渠道
bash deploy/install.sh                              # 建 venv、装依赖、跑测试、写 crontab
./run_collect.sh                                    # 首次拉数据（2-3 分钟）
```

`deploy/crontab.txt` 的时刻按 **UTC** 写：北京 07:02 = 前一日 23:02 UTC，
周一 17:00 北京 = 周一 09:00 UTC。系统时区不是 UTC 时 `install.sh` 会拒绝安装。

**通知**（VPS 无桌面，替代 MessageBox）：填 `NOTIFY_WEBHOOK_URL`，按域名自动适配报文——

| 渠道 | 填什么 | 报文 |
|---|---|---|
| 企业微信机器人 | `https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=…` | `msgtype/text.content` |
| 飞书机器人 | `https://open.feishu.cn/open-apis/bot/v2/hook/…` | `msg_type/content.text` |
| Server酱 | `https://sctapi.ftqq.com/<SENDKEY>.send` | 表单 `title/desp` |
| ntfy.sh | `https://ntfy.sh/<主题名>` | 纯文本 + `Title` 头 |
| Discord / Slack | 直接填 webhook URL | `content` / `text` |

也可改用 `TELEGRAM_BOT_TOKEN` + `TELEGRAM_CHAT_ID`。都不填时只写
`logs/notify_out.log`，不推送也不报错。命令行手测：
`python -m nba_data.notify "标题" "正文"`。

**每日报告怎么发**：Telegram 会把**完整报告作为附件**发（`.md` 文件，可直接打开），
摘要作 caption。其它渠道（企业微信/飞书/Server酱等）附件会退化成纯文本摘要。

摘要由 `scripts/daily_digest.py` 从机器档 + 采集库压成每场一行：

```
A 轮 覆盖 11 场，下注建议 4 条
· 孟菲斯灰熊@底特律活塞 | 主胜58% | 模型51%/市场59% | 净+3 | 总216
· 夏洛特黄蜂@波士顿凯尔特人 | 主胜80% | 模型70%/市场82% | 净+12 | 总207 | 下注让分客@1.917、大小大@1.909
合计下注 4 条
```

Telegram 配置三步：

```bash
# 1. @BotFather 建 bot，拿 token，填进 .env
TELEGRAM_BOT_TOKEN=123456:ABC...
# 2. 先给 bot 发一句话，然后查 chat_id
python -m nba_data.notify --whoami
# 3. 把查到的 id 填进 .env
TELEGRAM_CHAT_ID=123456789
```

手测一条带附件的推送：

```bash
python -m nba_data.notify --file reports/analysis_2026-12-03.md "测试" "摘要正文"
```

附件上限 50 MB（Bot API 限制），报告只有 20–30 KB。推送失败会自动退化成纯文本，
不会因为附件发不出去而丢掉摘要。

**灾备**：`deploy/crontab.txt` 里 `0 10 * * *` = 北京 18:00，跑
`deploy/backup_to_git.sh` 把 `nba.sqlite` 以孤儿提交强制覆盖推到 `data` 分支
（只留最新快照，仓库不膨胀）。推送失败会走通知渠道告警——备份悄悄坏掉比没有更难发现。
需要 VPS 上有可推送的凭据（SSH key，或 HTTPS+PAT 并配置 credential helper）。

`*.sh` 在 `.gitattributes` 里锁定 LF —— 否则 Linux 检出会因 CRLF 报
`bad interpreter`。

### 从 Windows 迁到 VPS 的步骤

1. 本地停止计划任务：`schtasks /end /tn nba_collect` 等（避免两边同时写库）
2. 传数据：`nba.sqlite`、`analysis.sqlite`、`analysis_b.sqlite`、`llm_calls.sqlite`
   到 VPS 的项目根目录（共约 73 MB），可选带上 `reports/`、`reports_b/` 历史
3. VPS 上 `bash deploy/install.sh`，把 `.env` 从本地复制过去（改 `NBA_ANALYSIS_DB_B` 等项）
4. 手动跑一次 `./run_analyze.sh` 验证，确认 `reports[_b]/analysis_<ET日期>.md` 生成
5. 确认无误后，Windows 侧的计划任务全部禁用（`schtasks /change /tn <name> /disable`）

GitHub Actions 的定时采集已停（`.github/workflows/collect.yml` 只保留
`workflow_dispatch`），需要应急补采时手动 Run workflow 即可。

### 三项方法学检验（2026-11-29，全部未通过，故未接入）

依据外部文献建议做了三次样本外检验，结论都是**不改**——先有证据再上线：

| 检验 | 做法 | 结果 | 结论 |
|---|---|---|---|
| P1 回合效率 | `POSS=FGA+0.44FTA−OREB+TOV`，`ORtg×DRtg/L` | 让分 11.41 vs **11.85**（t=-1.47，不显著）；总分 15.67 vs **15.44**（更差） | **已关闭（2026-12-14）**，见下 |
| P2 近因加权 | 指数衰减半衰期 7~45 天网格 | 等权 **11.29** 最优；半衰期越短越差（7 天 11.68） | 等权更好，不改 |
| P3 概率校准 | Platt 缩放，walk-forward 重拟合 | 原始 Brier **0.2303** vs 校准后 0.2425 | 校准参数在噪声上过拟合，不改（各桶偏差正负跳变，非系统偏差） |

P1 之所以最初失败（缺进攻篮板时 11.92 vs 11.53），确认是**数据缺口**而非方法问题：
补齐 `team_stats`（ESPN 25 项球队统计）后方向反转。

**P1 已关闭（2026-12-14）**：随样本增长，t 值单调衰减——
`-1.465(144) → -1.254(153) → -0.943(190) → -0.77(222)`，
让分 MAE 11.50 vs 11.32、总分 MAE 14.96 vs 15.12（t=+0.25）。
四次采样方向一致地往 0 收敛，是小样本假象的典型形态，不再等待 600 场。
已从周报附录与 Telegram 摘要中移除每周复检；`scripts/pace_check.py` 保留作记录，
需要时可手动复跑。B 轮线上 A/B 已改为 EfficiencyBaseline（同一条假设的实盘对照），
按 A/B 规则独立观察。

### 观察周判定（2026-11-30）与根因诊断

四项预登记标准：① 价值注 ROI 收敛 —— **未**（-44.6%）；② 三方 Brier Δ ≤ +0.02 ——
**未**（+0.0237）；③ llm_adj 转正 —— **未**（-43.8%）；④ 护栏拦截 34 次 / 90 个下注场次。

根因不是「没有 edge」，而是**模型概率离散度过窄**：

| 来源 | 概率标准差 | 概率范围 |
|---|---|---|
| 市场（去水） | **0.2059** | 0.106 ~ 0.911 |
| 独立模型 | **0.1018** | 0.301 ~ 0.762 |
| 融合（w=0.2） | 0.1730 | 0.158 ~ 0.867 |

模型几乎不给极端概率。于是对任何热门，`model_p < market_p`（不押）；对任何冷门，
`model_p > market_p`（押）。结果价值注 **73.2% 押在冷门**，126 注命中率 37.3%，
平均赔率 2.21 需要 45.2% 才保本 ⇒ 结构性亏损，与预测能力无关。

对照：热门平注 79 注命中 72.2%、赔率 1.417（保本 70.6%）、ROI -1.3%——市场定价是准的，
亏损集中在「模型与市场分歧」的那一侧。

### 现有概率是怎么算出来的（可追溯）

以真实记录 `401910050` 为例：

| 层级 | 主队胜率 |
|---|---|
| 统计基线（PowerRatings + 正态 CDF） | 59.22% |
| LLM 修正（5 次采样中位数） | 0.000 |
| 市场隐含（去水） | 84.22% |
| 最终 = 0.2×模型 + 0.8×市场 | **79.22%** |

概率由程序计算，不由 LLM 主观给出。180 场已结算的校准：≥70% 置信度 38 场，
预测均值 76.4%、实际 76.3%；三方 Brier 市场 0.2135 / 独立 0.2225 / 融合 0.2131。

### 数据表：team_stats

`python collector.py teamstats --results-days 90`（已并入 `all` 日常采集）。
字段：`fgm/fga, tpm/tpa, ftm/fta, off_reb/def_reb/tot_reb, assists, steals, blocks,
turnovers, fouls, paint_points, fast_break_points`，主键 `(game_id, team)`，按期幂等。

### 回测校准（2026-11-09，walk-forward；2026-11-23 观察周复核）
- **纯模型胜率校准良好**（52 场历史逐日回测：60-65% 桶实际 75%，65%+ 桶 78%，
  shrink=6 已最优），但**与市场分歧处无信息优势**：分歧注（edge≥3pp）模拟 ROI
  全负，Brier 随模型权重单调变差（市场 0.139 → 纯模型 0.207，25 场有盘口样本）。
  根因：ratings 只看比分，不知道伤病（盘口已 price in）。
- 依据回测：融合权重定 **模型 0.30 / 市场 0.70**；**停用独赢价值注**
  （MARKET_EDGE_THRESHOLD）；Kelly 0.25 → 0.125 降速。
- **2026-11-23 观察周复核（111 注）**：三方 Brier 独立 0.2827 / 市场 0.2263 /
  融合 0.2536（Δ+0.0273，未收敛）；最近 19 注的权重敏感性仍单调（w=0 最优、
  0.3 最差）。故权重再降至 **0.20**。B 层已激活（llm_adj 由 4 → 6），
  护栏 54 场触发 20 次（异动 4 + 独立分歧 16）。
- 下一步（真正提高成功率的路径）：把市场没有的信息量化进模型——伤病申报的
  结构化数据（injury_value_diff 已记录，系数待 n≥100 定稿）、rest/背靠背/旅行
  语境、先发阵容（推断版已上线，赛后自动打分）。

诚实声明：v1 评级模型是最简形式——等权、无对位调整、无伤病修正（伤病影响
交给 Prompt B 的 LLM 因子）、hca/sd 为取样内拟合；正式回测要改 walk-forward。

## 定时采集（Windows 任务计划程序）

```bat
:: 每 30 分钟采集一次（盘口历史从第一天开始积累）
schtasks /create /tn nba_collect /tr "python C:\nba_forecast\collector.py all" /sc minute /mo 30
```

对应流水线 SNAPSHOTS（开赛前 24h/3h/90m/30m 各跑一次 run_live.py，或手动）。
注意：ESPN 接口免费无配额，`summaries` 每次只抓未来 36h 内 pre 状态的比赛。

## 机器作息适配（2026-11-05）

收集侧用 schtasks 任务 `nba_collect`：每 30 分钟运行 + 登录触发 +
`StartWhenAvailable`（错过补跑）+ `WakeToRun`（可从睡眠唤醒运行）。
**建议开机习惯用睡眠替代关机**——比赛时段锁屏睡眠，夜里 ET 盘口轨迹照常入库。

已知映射（本地=UTC+8，ET≈本地-13）：早晨 07:02 分析 ≈ ET 18:02（前一日的傍晚）——
5:30PM ET 当日主报告（北京 06:30 发布）已在库内，比分/开盘线齐备；
而晚间 Out 确认（ET 19:00-23:45 ≈ 北京 08:00-12:45）与临场修正
在分析之后发生，由 20 分钟采集器入库供次日复盘。

## 数据库表

- `games` / `teams` —— 参考数据（upsert）
- `injury_reports` —— (report_ts, game_date, team, player) 主键；`game_date` 是行内
  Game Date（报告会包含次日比赛的申报行），Provider 按比赛 ET 日期过滤
- `market_quotes` —— (game_id, book, fetched_at) 主键；赔率为十进制
- `news_items` —— link 哈希去重
- `game_details` —— 裁判 + ESPN 伤病兜底
- `meta` —— 探测缓存（如已确认不存在的 PDF 时刻不再重复探测）

## 云端备份采集（GitHub Actions，免费）

本地睡眠/关机不再丢数据：Actions 按下方节拍自动采集，并把 `nba.sqlite` 发布到 **`data` 分支**
（`main` 只放代码）。每次运行先从 `data` 分支取回上一次的库，在其上追加新快照，
所以盘口轨迹、伤病/缺失缓存、告警计数都会跨运行累积。

一次性开通（约 5 分钟）：
1. 注册/登录 github.com，新建**公开仓库**（如 `nba-forecast`），不要用初始化向导
2. 本机 push（Git for Windows 凭据管理器会引导登录）：
   ```bat
   git remote add origin https://github.com/<你的用户名>/nba-forecast.git
   git push -u origin main
   ```
3. Push 后在仓库 Actions 页启用 workflow（公开仓库默认启用）
4. 仓库里没有 `.env`（已 gitignore）；云端不需要任何 API key——ESPN/NBA 源全免费。
   注意：**公开仓库里 nba.sqlite（含盘口/伤病数据）和代码策略公开可见**

日常可用性（本机）：
```bat
sync_cloud.bat            % 把云端最新数据合入本地库（幂等；games 以较新者为准，其余快照表取并集）
python collector.py status
```

`data` 分支每次用全新的孤儿提交强制覆盖（只保留最新一份库，同步端也只读最新），
所以仓库体积不会随快照提交膨胀。各采集步骤互不影响：一个源失败不会阻断其余源，
也不会阻断发布；失败会在运行页面以 warning 注解出现，连击告警以 error 注解出现。
已知风险：Actions 的 cron 可能延迟几分钟；NBA 官方源在 Actions 美国 IP 下反而全部解锁。
频率设计（只覆盖关机窗口）：
  北京 08:00-15:30 每 30 分钟一次（cron `0,30 0-7 * * *`，UTC 00:00-07:30，16 次/天）
  = ET 19:00-次日 02:30：覆盖赛前临场盘口与完赛后比分（供自动对账）
  北京 15:30 之后到次日 08:00 由本地电脑接力（17:00 开机后每 30 分钟采集）
  单次约 1-2 分钟，约 720-1000 分钟/月（公开仓库免费；私有仓库在 2000 分钟/月额度内）；
  GitHub 的 cron 不准点，高峰期可能延迟数十分钟；
  美东切夏令时（3 月）后窗口偏移 1 小时，按需调整 cron 的小时位。

## 每日例行（实际作息：北京 17:00-次日 08:00 开机，08:00-17:00 关机）

开机窗口覆盖 ET 04:00-19:00：美国白天新闻、17:30 ET 官方伤病报告、
19:00 ET 前的盘口移动与分数全部在窗口内 → 07:02 分析（≈ET 18:00）原料零缺口。
关机窗口（=NBA 比赛时段）由 GitHub Actions 按上述节拍云端兜底。

全自动：登录触发采集（20 分钟一次）；每天凌晨 07:02 `nba_analyze` + `nba_analyze_b`
同时跑（A 弹窗为主报告、B 静默为实验组），A 写 `reports\analysis_<当日>.md`。
开关机动作不需要任何配置触发。

建议手动（17:00 开机后，各约 1 分钟）：现在也自动化了——
`daily_kickoff`（登录触发）：合并云端数据 + 自检 + **屏幕弹窗汇报**；
07:02 分析完成时同样**弹窗通知**，弹窗内可选"立即打开完整报告"。

```bat
sync_cloud.bat                  :: 手动兜底（若弹窗提示云端同步失败）
python collector.py status      :: 手动兜底自检
```
凌晨 07:02 分析后：读 `reports\analysis_*.md`；对照开奖记录 bet 成色。
异常排查：`logs\collect.log`（弹窗会自动来）/ Actions 页。
连击告警：同一源连续 ~5 轮失败（≈2.5 小时）会屏幕弹窗提醒"ESPN 接口可能改版"，
并把最后报错带上——此时把弹窗里的错误行发给开发助手即可；恢复后自动清零，
下次再坏会重新告警。`collector.py status` 会显示当前告警状态。

## 已知限制与下一步

1. **单一盘口（DraftKings via ESPN）**：无多书中位数/尖锐线对照。可加
   The Odds API（付费）作第二来源，接口留好了：新增一个写 `market_quotes` 的适配器即可。
2. **新闻只有 ESPN（T2）**：没有跟队记者（T3）的实时消息，X/Bluesky 受网络与
   API 限制暂不可用。ESPN 的比赛预览（含战绩/排名）质量尚可。
3. **基线模型**：默认 `PowerRatingsBaseline`（独立观点源）。赛季初每队样本只有
   6-9 场，评级噪声大；`MarketBaseline`（基线=盘口）仅作数据
   不足时的降级占位——它永远不会和市场有分歧。
4. **所有占位参数必须回测拟合**（先验表/收缩系数/融合权重/model-weight/Kelly 等）——
   这正是点时库从现在开始积累的价值。回测要做成 walk-forward（每个历史时刻
   只用当时已知数据），`StoreProvider` 的 as_of 语义已为此准备好。
5. ESPN 隐藏接口无官方保障，改版时需更新 `espn.py` 的解析函数。
6. 部分模型有平台限制：如 `gpt-6-luna` 对部分地区 403、`kimi-k3.1-pro` 拒绝
   temperature=0（需要在 LLM.chat 里按模型调温度）；上游偶发 429，重跑即可。

## 测试

```bash
python -m unittest discover -t . -s tests -v
```

覆盖赔率/线值解析（含 `EVEN`/`PK` 脏值）、HTTP 重试、点时可见性（比分 `first_seen`、
新闻 `fetched_at`）、伤病快照 append-only、库合并、账本去重、采集器的故障隔离。
