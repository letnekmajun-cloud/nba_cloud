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


def http_get(url: str, timeout: int = 30, retries: int = 3, binary: bool = False,
             headers: dict | None = None):
    """GET。网络类错误（超时/重置）指数退避重试；HTTP 4xx/5xx 立刻抛出，
    由调用方区分（伤病 PDF 用 403 表示「该时刻未发布报告」）。"""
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
        except urllib.error.HTTPError:
            raise
        except Exception as e:  # 超时、连接重置等
            last = e
            time.sleep(1 + i)
    raise last  # type: ignore[misc]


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
    """美式赔率转十进制：+120 -> 2.20；-110 -> 1.909。None/0 -> None。"""
    if v is None:
        return None
    v = float(v)
    if v == 0:
        return None
    return round(1 + (v / 100 if v > 0 else 100 / abs(v)), 3)


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return round(r * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a)), 1)
