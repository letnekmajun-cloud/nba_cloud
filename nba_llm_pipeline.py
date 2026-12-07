#!/usr/bin/env python3
"""
NBA 赛前预测流水线骨架（Command Code 等 OpenAI 兼容接口）

流程（每个时间快照触发一次）：
  ① 采集数据 → ② Prompt A 抽取事实 → ③ 校验/落库 → ④ 重跑量化基线
  → ⑤ Prompt B 修正（多次采样）→ ⑥ 后处理（剔除 priced_in、截断、收缩、融合、校准）
  → ⑦ 决策（与去水盘口比较，1/4 Kelly）

符号约定（全文统一）：
  spread / margin 一律指「主队预期净胜分」，正数 = 主队占优。
  盘口让分 spread_line 是主队视角，主队让 5.5 分写作 -5.5，对应 margin = +5.5。
  total = 两队总得分。

用法：
  pip install openai pydantic
  配置写在同目录 .env（加载器见下方 _load_dotenv）：
    LLM_API_KEY / LLM_BASE_URL / LLM_MODEL_A / LLM_MODEL_B
  前缀也可用 COMMANDCODE_* / CMD_* / 旧的 OPENCODE_*（取第一个设置了 *_API_KEY 的前缀）。
  默认服务商 Command Code：https://api.commandcode.ai/provider/v1（OpenAI 兼容，Bearer 鉴权）。
  python nba_llm_pipeline.py --list-models                 # 查看可用模型
  python nba_llm_pipeline.py --dry-run                     # 不调用 API，用假数据跑通流程

注意：本文件里的数值参数（上限、收缩系数、融合权重、阈值、先验表）全部是占位值，
必须用你自己的历史数据回测后拟合，不要直接用于真实下注。
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import sqlite3
import statistics
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from typing import Literal, Optional, Protocol

from pydantic import BaseModel, Field


def _read_dotenv_text(path) -> str:
    """读 .env，容忍各种编码。Windows 记事本另存可能变成 GBK/ANSI，
    读失败就在导入期抛 UnicodeDecodeError，连 --help 都跑不了。"""
    for enc in ("utf-8-sig", "gbk", "latin-1"):
        try:
            return path.read_text(encoding=enc)
        except UnicodeDecodeError:
            continue
    return path.read_text(encoding="utf-8", errors="replace")


def _parse_dotenv(path) -> dict:
    """解析出 KEY=VALUE（不写环境）。语法兼容 nba_data/dotenv.py。"""
    out: dict[str, str] = {}
    for raw in _read_dotenv_text(path).splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.lower().startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        elif " #" in value:                       # 未加引号时的行内注释
            value = value.split(" #", 1)[0].strip()
        if key:
            out[key] = value
    return out


def _load_dotenv() -> None:
    """在读取下面这些配置之前加载 .env（项目根或当前工作目录）。
    仅当环境变量未设置时才注入（override=False）。
    注意：不能 import nba_data（它反过来 import 本模块），所以这里内联一份最小实现。"""
    import pathlib
    seen: set = set()
    for cand in (pathlib.Path.cwd() / ".env",
                 pathlib.Path(__file__).resolve().parent / ".env"):
        if not cand.is_file():
            continue
        real = cand.resolve()
        if real in seen:            # 从项目目录启动时两个候选是同一个文件
            continue
        seen.add(real)
        kv = _parse_dotenv(cand)
        if not kv:
            # 常见事故：把一个报告/笔记存成了 .env。明确提示，别静默当没配。
            print(f"[warn] {cand} 里没有 KEY=VALUE 配置行，跳过（文件放错了？）")
            continue
        for key, value in kv.items():
            if not os.environ.get(key):             # 空串视为未设置
                os.environ[key] = value
        break


_load_dotenv()

# ============================== 配置 ==============================
DEFAULT_BASE_URL = "https://api.commandcode.ai/provider/v1"     # Command Code
# 配置变量前缀（按优先级）：LLM_*（推荐）> COMMANDCODE_* > CMD_* > OPENCODE_*（旧）。
# 取「第一个设置了 *_API_KEY 的前缀」，其余项（BASE_URL / MODEL_A / MODEL_B）都从同一前缀读，
# 避免旧服务商的残留变量与新服务商的 key 混用。
_PREFIXES = ("LLM", "COMMANDCODE", "CMD", "OPENCODE")


def _provider_prefix() -> str:
    for p in _PREFIXES:
        if os.getenv(f"{p}_API_KEY"):
            return p
    return _PREFIXES[0]


PROVIDER_PREFIX = _provider_prefix()


def _cfg(name: str, default: str = "") -> str:
    return os.getenv(f"{PROVIDER_PREFIX}_{name}", "") or default


BASE_URL = _cfg("BASE_URL", DEFAULT_BASE_URL)
API_KEY = _cfg("API_KEY")
# 注意：Command Code 的 Claude 系列只走 /messages，其余模型走 /chat/completions；
# 两种都已支持（见 LLMClient）。用 --list-models 查可用模型与各自支持的端点。
MODEL_A = _cfg("MODEL_A")      # 抽取任务，可用较便宜的模型
MODEL_B = _cfg("MODEL_B")      # 判断任务，建议用更强的模型
# 限速兜底：某个模型连续遇到该次数的 429 后，**本场比赛**余下调用改用兜底模型；
# 下一场比赛开始时自动切回主模型（见 LLMClient.begin_game）。
RATE_LIMIT_RETRIES = 3
FALLBACK_MODEL = _cfg("FALLBACK_MODEL", "deepseek/deepseek-v4-pro")
DB_PATH = os.getenv("NBA_DB", "llm_calls.sqlite")

PROMPT_VERSION = {"A": "a_v1", "B": "b_v1"}
TEMP_A, TEMP_B = 0.0, 0.3
N_SAMPLES_B = 5
MIN_SAMPLES_B = 3                      # 有效样本不足则不调整
CAPS = {"win_prob": 0.05, "spread": 3.0, "total": 5.0}   # 修正量硬上限
SHRINK_K = 0.5                         # LLM 修正的收缩系数（回测拟合）
W = {"p": 0.3, "spread": 0.3, "total": 0.3}              # 模型相对市场的权重（回测拟合）
PLATT_A, PLATT_B = 1.0, 0.0            # Platt 校准参数（回测拟合，默认恒等）
EDGE_THRESHOLD = 0.03                  # 与去水盘口的最小概率差
# 分市场门槛（回测 2026-11-09，25 场 walk-forward）：独赢市场 Brier 市场 0.139 vs
# 模型 0.207 且账本 ML 价值注 21 注 ROI -73% —— 模型对胜率的判断无独立信息，
# 1.0 = 停用独赢价值注；让分/大小维持 3pp 继续积累数据
MARKET_EDGE_THRESHOLD = {"moneyline": 1.0, "spread": 0.03, "total": 0.03}
KELLY_FRACTION = 0.125                 # 回测显示现策略负期望， quarter→eighth Kelly 降速
DEFAULT_ODDS = 1.909                   # -110 的十进制赔率

# 示意值！必须用你自己的「官方状态 → 实际出战」历史数据替换。
PLACEHOLDER_PRIOR = {"Out": 0.0, "Doubtful": 0.1, "Questionable": 0.5,
                     "Probable": 0.9, "Available": 1.0}
# 按证据来源等级限制 play_prob 偏离先验的最大幅度（数值同样需要回测调整）
MAX_MOVE_BY_TIER = {"T1": 1.0, "T2": 0.5, "T3": 0.35, "T4": 0.15}


# ============================== Schema ==============================
class PlayerFact(BaseModel):
    name: str
    team: str
    status_official: Literal["Out", "Doubtful", "Questionable", "Probable", "Available", "Unknown"]
    play_prob: float = Field(ge=0, le=1)
    adjust_reason: Optional[str] = None
    minutes_outlook: Literal["normal", "restricted", "increased", "unknown"]
    expected_minutes_delta: Optional[float] = None
    absence_reason: Literal["injury", "rest", "personal", "suspension", "trade",
                            "illness", "none", "unknown"]
    evidence: str
    source_tier: Literal["T1", "T2", "T3", "T4"]
    published_at: Optional[str] = None


class LineupChange(BaseModel):
    team: str
    type: Literal["starter_change", "rotation_change", "small_ball", "pace_change", "other"]
    detail: str
    confidence: float = Field(ge=0, le=1)


class MotivationFlag(BaseModel):
    team: str
    flag: Literal["clinched", "tank", "rest_stars", "must_win", "revenge", "none"]
    evidence: str
    confidence: float = Field(ge=0, le=1)


class FactsA(BaseModel):
    game_id: str
    as_of: str
    players: list[PlayerFact] = Field(default_factory=list)
    lineup_changes: list[LineupChange] = Field(default_factory=list)
    motivation_flags: list[MotivationFlag] = Field(default_factory=list)
    conflicts: list[str] = Field(default_factory=list)
    data_gaps: list[str] = Field(default_factory=list)


class Factor(BaseModel):
    description: str
    affects: Literal["win_prob", "spread", "total"]
    direction: Literal["home", "away", "over", "under"]
    magnitude: float = Field(ge=0)      # 恒为非负；方向由 direction 决定
    confidence: float = Field(ge=0, le=1)
    priced_in: bool
    evidence_ref: str


class Adjustments(BaseModel):           # LLM 自报的汇总，仅用于诊断，代码以 factors 为准
    home_win_prob_delta: float = 0.0
    spread_delta: float = 0.0
    total_delta: float = 0.0


class ReviewB(BaseModel):
    adjustments: Adjustments
    factors: list[Factor] = Field(default_factory=list)
    counter_argument: str
    overall_confidence: float = Field(ge=0, le=1)
    no_adjustment_reason: Optional[str] = None


# ============================== Prompt ==============================
SYSTEM_A = """你是 NBA 赛前信息抽取器。你只做信息抽取，不做比赛预测。

规则：
1. 只使用 <injury_report> 和 <news> 中提供的内容，不使用你记忆中的球员状态或战绩。
2. 来源等级：T1=官方 injury report/球队官宣；T2=全国性一线记者；T3=本地跟队记者；T4=聚合媒体/社交媒体传言。
3. 信息冲突时不要自行裁决，写入 conflicts。
4. 字段无法确认时填 "Unknown" 或 null，禁止编造具体数值。
5. evidence 摘录原文，不超过 20 字。
6. play_prob 的先验见 <prior>（按官方状态给出的历史出战概率）。只有新闻提供了额外证据（热身情况、教练明确表态等）才偏离先验，并在 adjust_reason 写明依据。
7. data_gaps 只写**真正阻碍判断**的缺口，最多 2 条，且必须具体（如"官方名单未含 Mitchell"）。禁止罗列"无发布时间戳""无首发信息""新闻无热身报道"这类常规缺失——伤停版本时间已在 <injury_report> 头部给出，首发由系统另行推断。宁可留空也不要凑数。
8. 只输出一个符合 schema 的 JSON 对象，不要任何额外文字，不要 markdown 代码块。"""

SYSTEM_B = """你是 NBA 赛前分析师。你的职责是用手头已有的信息做判断，而不是声明自己缺信息。

核心立场：**必须先给出判断，再谈不确定性**。你已经拥有：官方伤停名单（含版本时间）、伤停球员的产出缺口（injury_value_diff）、盘口开盘与当前线及其移动轨迹、主客休息天数与背靠背、旅行距离、海拔、裁判组、近期新闻。这些足以形成观点。"缺首发名单""无发布时间戳""信息不足"不是结论，是借口——真实赛场上没有分析师能等到全部信息齐备才判断。

原则：
1. 永远给出判断：factors 或判断依据必须从现有数据推出方向性结论（如"客队缺 3 名轮换，盘口未充分反映 → 看空主队让分"）。禁止把回答写成信息缺失清单。
2. 允许"不调整"，但理由必须是**基于证据的正面判断**，写进 no_adjustment_reason 时用固定前缀「判断依据：」，例如「判断依据：伤停与盘口移动一致（ATL 缺 3 人，线从 -6.5 到 -8.5），市场已充分定价，边际为零」。禁止「信息不足」「无法判断」「缺少X所以不能分析」「需要更多数据」等防御性表述——它们不计为有效答案。
3. 市场已消化的信息不重复计入：某条新闻发布后盘口已移动到位则 priced_in=true。
4. 出战概率与上场时间的直接影响已由量化基线计算，不要再计入。只考虑基线未覆盖、市场可能尚未完全反映的因素：阵容重组带来的节奏变化、教练对时间的明确限制、对位风格、动机、连续作战。
5. 盘口异动：让分相对开盘移动 ≥2 分且找不到可解释原因 → 强信号，必须按移动方向修正（affects=spread），幅度=移动幅度×0.3~0.5，factors 记 priced_in=false 的因子。
6. 伤停产出缺口：injury_value_diff = 主队缺阵净损失 − 客队缺阵净损失（正=主队损失更大）。
   已含**顶替者补偿**（缺阵球员场均 − 顶上来的替补场均），所以数值通常只有名义缺阵得分的
   1/3~1/5——这是对的：实证显示替补平均补回约 86% 的产出。若 |缺口| ≥ 10 分且盘口未相应
   移动，给出对应方向修正；已被盘口吸收则记 priced_in=true。
7. 单位：win_prob 的 magnitude 用 0-1 小数（0.02 = 2 个百分点）；spread/total 用"分"。magnitude 恒为非负，方向由 direction 表示（win_prob/spread 用 home|away，total 用 over|under）。
8. 同一因素只记一个 affects；同时影响胜率与让分时只记 spread。
9. 硬上限（代码截断）：胜率 ±0.05；让分 ±3 分；总分 ±5 分。
10. 禁止凭记忆引用统计数据，数值只能来自输入。
11. counter_argument 写"我的判断在什么情况下会错"（具体条件），不是"我可能错了因为信息不全"。
12. 避免叙事偏差：不因球队名气、明星效应、上一场爆冷而调整；但盘口异动是资金定价，不是叙事。
13. adjustments 是 factors 的汇总，仅供核对。
14. 只输出一个符合 schema 的 JSON 对象，不要额外文字或 markdown 代码块。"""


def _j(x) -> str:
    return json.dumps(x, ensure_ascii=False, default=str)


# ============================== 数据接口（需要你来实现）==============================
@dataclass
class Game:
    game_id: str
    home: str
    away: str
    tipoff: datetime


@dataclass
class Baseline:
    home_win_prob: float
    spread_mean: float      # 主队预期净胜分
    spread_sd: float
    total_mean: float
    total_sd: float
    top_drivers: list[str]


class DataProvider(Protocol):
    def injury_report(self, game: Game, as_of: datetime) -> str: ...
    def news(self, game: Game, as_of: datetime) -> list[dict]: ...
    # news 元素：{"published_at","source","tier","text"}
    def market(self, game: Game, as_of: datetime) -> dict: ...
    # market 必需键：spread_line(主队视角，如 -4.5), total_line, home_odds, away_odds(十进制赔率)
    # 可选键：open_spread_line, open_total, spread_home_odds, spread_away_odds,
    #         over_odds, under_odds, move_log
    def context(self, game: Game, as_of: datetime) -> dict: ...
    # 休息天数/背靠背/旅行/海拔/裁判组等，由代码计算好


class BaselineModel(Protocol):
    def predict(self, game: Game, facts: FactsA, as_of: datetime) -> Baseline: ...
    # 在这里用 facts.players 的 play_prob 重算阵容强度，输出胜率、让分和总分分布


# ============================== LLM 调用层 ==============================
class LLM(Protocol):
    def chat(self, model: str, messages: list[dict], temperature: float) -> str: ...


class LLMHTTPError(RuntimeError):
    """/messages 路径的 HTTP 错误（带 status_code，与 openai SDK 异常同一套重试判断）。"""

    def __init__(self, status_code: int, body: str):
        super().__init__(f"HTTP {status_code}: {body}")
        self.status_code = status_code


def messages_only(model: str) -> bool:
    """Command Code 的 Claude 模型 ID 不带服务商前缀（claude-sonnet-5-5），
    只支持 Anthropic /messages；其余（deepseek/…、gpt-…、z-ai/… 等）走 /chat/completions。"""
    m = (model or "").lower()
    return "/" not in m and m.startswith("claude")


# 这些状态码重试没有意义（配置/权限/请求本身的问题），直接抛出
FATAL_STATUS = (400, 401, 403, 404, 413, 422)


class LLMClient:
    """OpenAI 兼容客户端（默认对接 Command Code）。
    - 非 Claude 模型：OpenAI SDK -> {base}/chat/completions，Bearer 鉴权
    - Claude 模型：  {base}/messages（Anthropic 格式；Command Code 上 Claude 不支持 chat/completions）
    - 遇到 400 且报错提到 temperature 的模型（部分推理模型只接受默认值），自动去掉 temperature 重试
    - 若 base_url 指向 opencode.ai，则自动带其要求的 x-opencode-session 会话头（旧服务商兼容）"""

    def __init__(self, base_url: str = BASE_URL, api_key: str = API_KEY, retries: int = 6):
        """retries 默认 6：上游偶发超时/瞬时 429/502 时多给几次机会，单次最长退避 12s。"""
        from openai import OpenAI
        if not api_key:
            raise RuntimeError(f"缺少 API key（{PROVIDER_PREFIX}_API_KEY）")
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        # 推理型模型（gpt-6 / kimi / glm 等）阶段 B 可能超过 90s，可用 LLM_TIMEOUT 调大
        self.timeout = float(os.getenv("LLM_TIMEOUT", "90") or 90)
        self.retries = retries
        self.max_tokens = int(os.getenv("LLM_MAX_TOKENS", "8192"))   # 仅 /messages 必填
        self.fallback_model = FALLBACK_MODEL
        self._game_switch: dict[str, str] = {}   # 本场内 原模型 -> 兜底模型
        self._rl_hits: dict[str, int] = {}       # 本场内各模型连续 429 次数
        self.last_model_used: str | None = None
        self.rate_limit_fallback_used = False
        self.headers = {"User-Agent": os.getenv("LLM_USER_AGENT", "nba-llm-pipeline/1.0")}
        if "opencode.ai" in self.base_url:
            self.headers["x-opencode-session"] = (
                os.getenv("OPENCODE_SESSION_ID", "") or str(uuid.uuid4()))
        self.client = OpenAI(base_url=self.base_url, api_key=api_key, timeout=self.timeout,
                             max_retries=0, default_headers=self.headers)
        self.no_temperature: set[str] = set()

    # ---------------- 单次调用 ----------------
    def _call(self, model: str, messages: list[dict], temperature: float) -> str:
        temp = None if model in self.no_temperature else temperature
        if messages_only(model):
            return self._call_messages(model, messages, temp)
        kw = {} if temp is None else {"temperature": temp}
        r = self.client.chat.completions.create(model=model, messages=messages, **kw)
        return r.choices[0].message.content or ""

    def _call_messages(self, model: str, messages: list[dict], temperature: float | None) -> str:
        system = "\n\n".join(m["content"] for m in messages if m["role"] == "system")
        body: dict = {"model": model, "max_tokens": self.max_tokens,
                      "messages": [m for m in messages if m["role"] != "system"]}
        if system:
            body["system"] = system
        if temperature is not None:
            body["temperature"] = temperature
        req = urllib.request.Request(
            self.base_url + "/messages", data=json.dumps(body).encode("utf-8"),
            headers={**self.headers, "Authorization": f"Bearer {self.api_key}",
                     "anthropic-version": "2023-06-01", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                data = json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            raise LLMHTTPError(e.code, e.read().decode("utf-8", "replace")[:500]) from None
        return "".join(b.get("text", "") for b in data.get("content", [])
                       if b.get("type") == "text")

    # ---------------- 每场比赛的作用域 ----------------
    def begin_game(self) -> None:
        """每场比赛开始前调用：清掉上一场的限速兜底，回到主模型。"""
        self._game_switch.clear()
        self._rl_hits.clear()
        self.rate_limit_fallback_used = False

    # ---------------- 带重试的对外接口 ----------------
    def chat(self, model: str, messages: list[dict], temperature: float) -> str:
        if not model:
            raise RuntimeError(
                f"未设置模型 ID（{PROVIDER_PREFIX}_MODEL_A / {PROVIDER_PREFIX}_MODEL_B）")
        origin = model
        # 本场已切过兜底：该原模型余下调用直接走兜底
        model = self._game_switch.get(origin, origin)
        for i in range(self.retries):
            try:
                if i == 0:
                    print(f"[llm] {model} 请求…", flush=True)
                else:
                    print(f"[llm] {model} 重试 {i}/{self.retries - 1}…", flush=True)
                t0 = time.perf_counter()
                self.last_model_used = model
                out = self._call(model, messages, temperature)
                print(f"[llm] 完成，耗时 {time.perf_counter() - t0:.0f}s，"
                      f"{len(out)} 字符", flush=True)
                return out
            except Exception as e:
                status = getattr(e, "status_code", None)
                # 限速：先在本模型上退避重试，连续 RATE_LIMIT_RETRIES 次后本场改走兜底
                if status == 429 and self.fallback_model and model != self.fallback_model:
                    hits = self._rl_hits.get(origin, 0) + 1
                    self._rl_hits[origin] = hits
                    if hits >= RATE_LIMIT_RETRIES:
                        print(f"[llm] {origin} 连续 {hits} 次限速(429)，"
                              f"本场余下调用改用兜底模型 {self.fallback_model}"
                              f"（下一场自动切回）", flush=True)
                        self._game_switch[origin] = self.fallback_model
                        self._rl_hits[origin] = 0
                        self.rate_limit_fallback_used = True
                        model = self.fallback_model
                        continue
                    time.sleep(min(2 ** i, 12))
                    continue
                if (status == 400 and model not in self.no_temperature
                        and "temperature" in str(e).lower()):
                    self.no_temperature.add(model)      # 该模型不接受自定义 temperature
                    print(f"[llm] {model} 不接受 temperature，改用默认值重试", flush=True)
                    continue
                # 网络错误、5xx、429 → 指数退避；配置/权限类错误直接抛出
                if status in FATAL_STATUS or i == self.retries - 1:
                    raise
                time.sleep(min(2 ** i, 12))
        return ""

    def list_models(self) -> list[str]:
        """模型列表（含各模型支持的端点，便于挑选 chat/completions 或 /messages 可用的）。
        Command Code：{base}/models；opencode Go 的 models 端点根与 chat 不同（/openai/v1 -> /v1）。"""
        raw = self.base_url.replace("/openai/v1", "/v1") if "/openai/v1" in self.base_url \
            else self.base_url
        req = urllib.request.Request(
            raw.rstrip("/") + "/models",
            headers={"Authorization": f"Bearer {self.api_key}", **self.headers})
        with urllib.request.urlopen(req, timeout=60) as r:
            data = json.loads(r.read().decode("utf-8"))
        items = data.get("data") or data.get("models") or []
        out: list[str] = []
        for m in items:
            if isinstance(m, str):
                out.append(m)
                continue
            mid = m.get("id") or m.get("name")
            if not mid:
                continue
            eps = m.get("supported_endpoints")
            out.append(f"{mid}  [{', '.join(map(str, eps))}]" if eps else str(mid))
        return out


OpenCodeLLM = LLMClient        # 旧名兼容


def extract_json(raw: str) -> dict:
    raw = re.sub(r"<think>.*?</think>", "", raw, flags=re.S)   # 部分推理模型会带思考标签
    raw = re.sub(r"```(?:json)?", "", raw)
    start, end = raw.find("{"), raw.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("输出中没有 JSON 对象")
    return json.loads(raw[start:end + 1])


def log_call(stage: str, game_id: str, as_of: datetime, model: str,
             user: str, output: str, ok: bool) -> None:
    con = sqlite3.connect(DB_PATH)
    con.execute("""CREATE TABLE IF NOT EXISTS llm_calls(
        id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, game_id TEXT, as_of TEXT,
        stage TEXT, prompt_version TEXT, model TEXT, ok INTEGER, input TEXT, output TEXT)""")
    con.execute("INSERT INTO llm_calls(ts,game_id,as_of,stage,prompt_version,model,ok,input,output)"
                " VALUES (?,?,?,?,?,?,?,?,?)",
                (datetime.now(timezone.utc).isoformat(), game_id, as_of.isoformat(), stage,
                 PROMPT_VERSION[stage], model, int(ok), user, output))
    con.commit()
    con.close()


class SchemaError(RuntimeError):
    """模型多次输出都不符合 schema（内容问题，可容忍：该次采样作废）。
    与调用层错误（鉴权/权限/限流/网络，LLMHTTPError 等）严格区分：后者必须向上抛，
    否则阶段 B 会把全部采样静默吞掉，报告里变成"样本不足、不做修正"，看起来像克制，实为故障。"""


def call_json(llm: LLM, model: str, system: str, user: str, schema: type[BaseModel],
              temperature: float, *, stage: str, game_id: str, as_of: datetime,
              max_fix: int = 2) -> BaseModel:
    """调用并用 pydantic 严格校验；不合规则把错误回传给模型要求重写。"""
    msgs = [{"role": "system", "content": system}, {"role": "user", "content": user}]
    for _ in range(max_fix + 1):
        raw = llm.chat(model, msgs, temperature)
        used = getattr(llm, "last_model_used", None) or model   # 限速兜底后为实际模型
        try:
            obj = schema.model_validate(extract_json(raw))
            log_call(stage, game_id, as_of, used, user, raw, True)
            return obj
        except ValueError as e:         # JSONDecodeError 与 pydantic.ValidationError 均为其子类
            log_call(stage, game_id, as_of, used, user, raw, False)
            msgs += [{"role": "assistant", "content": raw},
                     {"role": "user", "content": f"输出不符合 schema：{str(e)[:500]}\n请只输出修正后的 JSON。"}]
    raise SchemaError(f"阶段 {stage} 多次输出不合规")


# ============================== 阶段 A：事实抽取 ==============================
def build_user_a(game: Game, as_of: datetime, injury_text: str, news: list[dict], prior: dict) -> str:
    news_txt = "\n".join(
        f"[{n['published_at']} | {n['source']} | {n['tier']}] {n['text']}" for n in news) or "(无)"
    return f"""<game>
game_id: {game.game_id}
tipoff_time: {game.tipoff.isoformat()}
as_of: {as_of.isoformat()}
home: {game.home}  away: {game.away}
</game>

<injury_report>
{injury_text}
</injury_report>

<prior>
{_j(prior)}
</prior>

<news>
{news_txt}
</news>

请输出 JSON，须符合以下 JSON Schema：
{_j(FactsA.model_json_schema())}"""


def extract_facts(llm: LLM, game: Game, as_of: datetime, injury_text: str,
                  news: list[dict], model: str | None = None) -> FactsA:
    user = build_user_a(game, as_of, injury_text, news, PLACEHOLDER_PRIOR)
    return call_json(llm, model or MODEL_A, SYSTEM_A, user, FactsA, TEMP_A,
                     stage="A", game_id=game.game_id, as_of=as_of)


def sanitize_facts(facts: FactsA, prior: dict = PLACEHOLDER_PRIOR) -> FactsA:
    """代码层兜底：官方 Out 一律为 0；偏离先验的幅度受证据来源等级限制。"""
    for p in facts.players:
        base = prior.get(p.status_official)
        if p.status_official == "Out":
            p.play_prob = 0.0
        elif base is not None:
            m = MAX_MOVE_BY_TIER[p.source_tier]
            p.play_prob = min(max(p.play_prob, base - m), base + m)
    return facts


# ============================== 市场与数学工具 ==============================
def devig_two_way(odds_a: float, odds_b: float) -> tuple[float, float]:
    """按比例法去水（十进制赔率）。更严谨可换 Shin 法。"""
    ia, ib = 1 / odds_a, 1 / odds_b
    s = ia + ib
    return ia / s, ib / s


def line_to_margin(home_line: float) -> float:
    return -home_line


def norm_cdf(x: float) -> float:
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def logit(p: float) -> float:
    p = min(max(p, 1e-6), 1 - 1e-6)
    return math.log(p / (1 - p))


def sigmoid(x: float) -> float:
    return 1 / (1 + math.exp(-x))


def market_summary(market: dict) -> dict:
    ph, _ = devig_two_way(market["home_odds"], market["away_odds"])
    return {**market, "no_vig_home_win_prob": round(ph, 4),
            "current_home_margin": line_to_margin(market["spread_line"])}


# ============================== 阶段 B：修正 ==============================
def build_user_b(base: Baseline, market: dict, facts: FactsA, context: dict) -> str:
    return f"""<baseline>
{_j(asdict(base))}
(spread_mean 为主队预期净胜分，正数=主队占优)
</baseline>

<market>
{_j(market_summary(market))}
(spread_line 为主队视角让分，-4.5 表示主队让 4.5 分)
</market>

<extracted_features>
{facts.model_dump_json()}
</extracted_features>

<context>
{_j(context)}
</context>

请输出 JSON，须符合以下 JSON Schema：
{_j(ReviewB.model_json_schema())}"""


def review(llm: LLM, game: Game, as_of: datetime, base: Baseline, market: dict,
           facts: FactsA, context: dict, model: str | None = None) -> list[ReviewB]:
    user = build_user_b(base, market, facts, context)
    out: list[ReviewB] = []
    for i in range(N_SAMPLES_B):        # 顺序采样；需要提速可改线程池，注意限流
        print(f"[B] 采样 {i + 1}/{N_SAMPLES_B}", flush=True)
        try:
            out.append(call_json(llm, model or MODEL_B, SYSTEM_B, user, ReviewB, TEMP_B,
                                 stage="B", game_id=game.game_id, as_of=as_of))
        except SchemaError:             # 只容忍"内容不合规"；调用失败（401/403/网络…）照常上抛
            print(f"[B] 采样 {i + 1} 输出不合规，作废", flush=True)
            continue
    return out


SIGN = {"home": 1, "away": -1, "over": 1, "under": -1}
VALID_DIR = {"win_prob": {"home", "away"}, "spread": {"home", "away"}, "total": {"over", "under"}}


def sample_deltas(r: ReviewB) -> dict[str, float]:
    d = {k: 0.0 for k in CAPS}
    for f in r.factors:
        if f.priced_in or f.direction not in VALID_DIR[f.affects]:   # 剔除已被市场消化/方向非法
            continue
        d[f.affects] += SIGN[f.direction] * f.magnitude * f.confidence
    return d


def aggregate(samples: list[ReviewB]) -> tuple[dict[str, float], dict]:
    """多次采样取中位数 → 按稳定性降权 → 乘收缩系数 → 截断。"""
    zero = {k: 0.0 for k in CAPS}
    if len(samples) < MIN_SAMPLES_B:
        return zero, {"note": f"有效样本 {len(samples)} < {MIN_SAMPLES_B}，不调整"}
    per = [sample_deltas(s) for s in samples]
    adj, diag = {}, {"n_samples": len(samples)}
    for k, cap in CAPS.items():
        vals = [p[k] for p in per]
        med, sd = statistics.median(vals), statistics.pstdev(vals)
        stability = 1 / (1 + sd / cap)           # 样本间分歧越大，权重越低
        adj[k] = max(-cap, min(cap, med * SHRINK_K * stability))
        diag[k] = {"median": round(med, 4), "sd": round(sd, 4), "stability": round(stability, 3)}
    return adj, diag


# ============================== 融合、校准、决策 ==============================
@dataclass
class Prediction:
    home_win_prob: float
    margin_mean: float
    margin_sd: float
    total_mean: float
    total_sd: float
    p_home_cover: float      # 主队覆盖盘口让分的概率（忽略走盘）
    p_over: float            # 大分概率（忽略走盘）
    adjustments: dict


def combine(base: Baseline, adj: dict, market: dict,
            weights: dict[str, float] | None = None) -> Prediction:
    w = weights or W
    m0, m1 = base.spread_mean, base.spread_mean + adj["spread"]
    # 让分修正按基线的分布传导到胜率，避免胜率与让分互相矛盾
    p_adj = (base.home_win_prob + adj["win_prob"]
             + norm_cdf(m1 / base.spread_sd) - norm_cdf(m0 / base.spread_sd))
    p_adj = min(max(p_adj, 0.01), 0.99)
    p_mkt, _ = devig_two_way(market["home_odds"], market["away_odds"])
    p_final = sigmoid(PLATT_A * logit(sigmoid(w["p"] * logit(p_adj) + (1 - w["p"]) * logit(p_mkt)))
                      + PLATT_B)                 # 先 logit 空间融合，再 Platt 校准

    margin = w["spread"] * m1 + (1 - w["spread"]) * line_to_margin(market["spread_line"])
    total = w["total"] * (base.total_mean + adj["total"]) + (1 - w["total"]) * market["total_line"]
    return Prediction(
        home_win_prob=p_final, margin_mean=margin, margin_sd=base.spread_sd,
        total_mean=total, total_sd=base.total_sd,
        p_home_cover=norm_cdf((margin + market["spread_line"]) / base.spread_sd),
        p_over=norm_cdf((total - market["total_line"]) / base.total_sd),
        adjustments=adj)


def kelly(p: float, dec_odds: float, frac: float = KELLY_FRACTION) -> float:
    b = dec_odds - 1
    return max(0.0, (p * b - (1 - p)) / b * frac)


def _two_way_bets(market_name: str, p_a: float, name_a: str, odds_a: float,
                  name_b: str, odds_b: float) -> list[dict]:
    pm_a, pm_b = devig_two_way(odds_a, odds_b)
    bets = []
    for name, p, pm, odds in ((name_a, p_a, pm_a, odds_a), (name_b, 1 - p_a, pm_b, odds_b)):
        edge, stake = p - pm, kelly(p, odds)
        if edge >= MARKET_EDGE_THRESHOLD.get(market_name, EDGE_THRESHOLD) and stake > 0:
            bets.append({"market": market_name, "pick": name, "model_p": round(p, 4),
                         "market_p": round(pm, 4), "edge": round(edge, 4), "odds": odds,
                         "kelly_stake_frac": round(stake, 4)})
    return bets


def decide(pred: Prediction, market: dict) -> list[dict]:
    d = DEFAULT_ODDS
    return (
        _two_way_bets("moneyline", pred.home_win_prob, "home", market["home_odds"],
                      "away", market["away_odds"])
        + _two_way_bets("spread", pred.p_home_cover, "home", market.get("spread_home_odds", d),
                        "away", market.get("spread_away_odds", d))
        + _two_way_bets("total", pred.p_over, "over", market.get("over_odds", d),
                        "under", market.get("under_odds", d)))


# ============================== 编排 ==============================
SNAPSHOTS = [timedelta(hours=24), timedelta(hours=3), timedelta(minutes=90), timedelta(minutes=30)]


def run_snapshot(llm: LLM, provider: DataProvider, baseline_model: BaselineModel,
                 game: Game, as_of: datetime, *,
                 model_a: str | None = None, model_b: str | None = None,
                 weights: dict[str, float] | None = None) -> dict:
    injury_text = provider.injury_report(game, as_of)                  # ① 采集
    news = provider.news(game, as_of)
    market = provider.market(game, as_of)
    context = provider.context(game, as_of)

    facts = sanitize_facts(extract_facts(llm, game, as_of, injury_text, news, model=model_a))   # ②③
    base = baseline_model.predict(game, facts, as_of)                  # ④ 用新的出战概率重算基线
    samples = review(llm, game, as_of, base, market, facts, context, model=model_b)   # ⑤
    adj, diag = aggregate(samples)                                     # ⑥
    diag["reasons"] = [s.no_adjustment_reason for s in samples]        # 零修正审计：逐采样原因
    pred = combine(base, adj, market, weights=weights)
    bets = decide(pred, market)                                        # ⑦
    return {"game_id": game.game_id, "as_of": as_of.isoformat(), "baseline": asdict(base),
            "prediction": asdict(pred), "aggregation": diag, "bets": bets,
            "extracted_features": facts.model_dump(),
            "conflicts": facts.conflicts, "data_gaps": facts.data_gaps}


# ============================== 回测辅助：匿名化 ==============================
class Anonymizer:
    """回测时把球队/球员名替换成代号，降低 LLM 凭训练记忆「知道」赛果的泄漏风险。
    用法：对 injury_text / news 文本 / baseline.top_drivers 统一套用。
    局限：别名、缩写、昵称要自己补全；日期和赛季特征仍可能暴露身份。"""

    def __init__(self, names: list[str]):
        self.fwd = {n: f"ENTITY_{i:03d}" for i, n in enumerate(sorted(names, key=len, reverse=True))}

    def __call__(self, text: str) -> str:
        for name, code in self.fwd.items():
            text = text.replace(name, code)
        return text


# ============================== 离线演示（--dry-run）==============================
class FakeLLM:
    def __init__(self):
        self.n = 0

    def chat(self, model: str, messages: list[dict], temperature: float) -> str:
        if "信息抽取器" in messages[0]["content"]:
            return """```json
{"game_id":"DEMO","as_of":"now","players":[{"name":"Guard X","team":"HOME","status_official":"Questionable",
"play_prob":0.9,"adjust_reason":"赛前热身","minutes_outlook":"restricted","expected_minutes_delta":-6,
"absence_reason":"injury","evidence":"已参加热身","source_tier":"T3","published_at":"2026-11-05T09:00:00Z"},
{"name":"Center Y","team":"HOME","status_official":"Out","play_prob":0.3,"minutes_outlook":"unknown",
"absence_reason":"injury","evidence":"官方 Out","source_tier":"T1"}],
"lineup_changes":[{"team":"HOME","type":"small_ball","detail":"中锋缺阵，改打小球","confidence":0.6}],
"motivation_flags":[],"conflicts":[],"data_gaps":["裁判组未公布"]}
```"""
        self.n += 1                      # 让 5 次采样略有差异，测试聚合逻辑
        mag = [1.5, 2.0, 2.0, 2.5, 1.0][(self.n - 1) % 5]
        return json.dumps({
            "adjustments": {"home_win_prob_delta": 0, "spread_delta": 0, "total_delta": mag},
            "factors": [
                {"description": "后卫出战概率上升", "affects": "spread", "direction": "home",
                 "magnitude": 1.0, "confidence": 0.7, "priced_in": True, "evidence_ref": "players[0]"},
                {"description": "小球阵容提速", "affects": "total", "direction": "over",
                 "magnitude": mag, "confidence": 0.5, "priced_in": False,
                 "evidence_ref": "lineup_changes[0]"}],
            "counter_argument": "若教练仍使用传统双大个，则节奏不会提升",
            "overall_confidence": 0.4, "no_adjustment_reason": None}, ensure_ascii=False)


class DemoProvider:
    def injury_report(self, game, as_of):
        return "HOME Guard X - Questionable (ankle); HOME Center Y - Out (knee)"

    def news(self, game, as_of):
        return [{"published_at": "2026-11-05T09:00:00Z", "source": "LocalBeat", "tier": "T3",
                 "text": "Guard X 已参加热身，状态良好。"}]

    def market(self, game, as_of):
        return {"open_spread_line": -5.5, "spread_line": -4.5, "open_total": 226.5,
                "total_line": 227.5, "home_odds": 1.62, "away_odds": 2.35,
                "move_log": [{"time": "09:05", "spread": -4.5, "total": 227.5}]}

    def context(self, game, as_of):
        return {"home_rest_days": 1, "away_rest_days": 0, "away_b2b": True, "altitude_m": 0}


class DemoBaseline:
    def predict(self, game, facts, as_of):
        return Baseline(home_win_prob=0.64, spread_mean=5.0, spread_sd=12.0,
                        total_mean=228.0, total_sd=18.0, top_drivers=["阵容强度差", "客队背靠背"])


def main() -> None:
    global MODEL_A, MODEL_B
    ap = argparse.ArgumentParser()
    ap.add_argument("--list-models", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    if args.list_models:
        print("\n".join(LLMClient().list_models()))
        return
    if args.dry_run:
        MODEL_A = MODEL_B = "fake-model"
        now = datetime.now(timezone.utc)
        game = Game("DEMO", "HOME", "AWAY", now + timedelta(minutes=90))
        result = run_snapshot(FakeLLM(), DemoProvider(), DemoBaseline(), game, now)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    print("实盘模式需要你实现 DataProvider 和 BaselineModel，然后调用 run_snapshot(LLMClient(), ...)")


if __name__ == "__main__":
    main()
