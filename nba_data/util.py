"""通用工具：HTTP（重试/UA）、ET/UTC 时区、赔率换算、地理距离。仅标准库。"""
from __future__ import annotations

import math
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
UTC = timezone.utc

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/120.0 Safari/537.36",
      "Accept": "application/json,text/plain,*/*"}


RETRY_HTTP = {429, 500, 502, 503, 504}


def http_get(url: str, timeout: int = 30, retries: int = 3, binary: bool = False,
             headers: dict | None = None):
    """GET。网络类错误（超时/重置）与瞬时 HTTP 错误（429/5xx）指数退避重试；
    其余 4xx 立刻抛出，由调用方区分（伤病 PDF 用 403 表示「该时刻未发布报告」）。"""
    last: Exception | None = None
    for i in range(retries):
        try:
            req_headers = dict(UA)
            if headers:
                req_headers.update(headers)
            req = urllib.request.Request(url, headers=req_headers)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                data = r.read()
            return data if binary else data.decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            if e.code not in RETRY_HTTP:
                raise
            last = e
        except Exception as e:  # 超时、连接重置等
            last = e
        if i < retries - 1:
            time.sleep(2 ** i)          # 1s, 2s, 4s...
    raise last  # type: ignore[misc]


def season_year(dt: datetime | None = None) -> int:
    """NBA 赛季起始年（2026-27 赛季 = 2026）。8 月起算新赛季。"""
    dt = dt or datetime.now(ET)
    d = dt.astimezone(ET)
    return d.year if d.month >= 8 else d.year - 1


def season_start_iso(dt: datetime | None = None) -> str:
    """该时刻所在赛季的常规赛起点（10 月 20 日 UTC，用于把季前赛挡在评级样本外）。"""
    return f"{season_year(dt)}-10-20T00:00:00+00:00"


# ---------------- 时区（NBA 世界跑在 ET，库内统一 UTC） ----------------
def et_now() -> datetime:
    return datetime.now(ET)


def in_et(dt: datetime) -> datetime:
    return dt.astimezone(ET)


def utc_iso(dt: datetime) -> str:
    """统一的存库时间格式：UTC + 秒精度 + '+00:00' 后缀。
    全库只用这个格式，保证字符串比较 == 时间比较。"""
    return dt.astimezone(UTC).isoformat(timespec="seconds")


def parse_iso(s: str) -> datetime:
    """解析 ISO 字符串（兼容 'Z' 后缀），无时区按 UTC。"""
    dt = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


def et_date_of(dt: datetime) -> str:
    """该时刻/比赛对应的 ET 日期（YYYY-MM-DD）。"""
    return in_et(dt).date().isoformat()


# ---------------- 赔率 / 地理 ----------------
def american_to_decimal(v) -> float | None:
    """美式赔率转十进制：+120 -> 2.20；-110 -> 1.909；"EVEN" -> 2.0。
    None/0/无法解析 -> None（绝不抛异常：脏数据不应让整轮采集崩溃）。"""
    if v is None:
        return None
    if isinstance(v, str):
        s = v.strip().upper().replace("+", "")
        if s in ("EVEN", "EV", "PK"):
            return 2.0
        v = s
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    if v == 0 or v != v:                 # 0 或 NaN
        return None
    return round(1 + (v / 100 if v > 0 else 100 / abs(v)), 3)


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return round(r * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a)), 1)
