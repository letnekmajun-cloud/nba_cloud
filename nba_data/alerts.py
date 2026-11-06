"""采集连击告警：同一源连续多轮失败/异常时屏幕弹窗 + 记录状态。

- 弹窗是主通道：ctypes 原生 MessageBoxW（无边框置顶），非守护线程保活到用户点击
- 状态存 meta 表：streak:<source>（连击计数）/ streak_last_error:<source>
- 恢复（某轮该源零失败）会清零并允许下一次再告警，避免"响一次就永远静音"
- 归告警事件还写入 alert:<source>，status 与开机例行都会显示
"""
from __future__ import annotations

import sys
import threading
from datetime import datetime, timezone

from nba_data.util import UTC, utc_iso

# 各源告警阈值（连击次数；30 分钟一轮 → news/games ≈2.5 小时即可确认"不是抖动"）
THRESH: dict[str, int] = {"games": 5, "results": 5, "summaries": 5,
                          "injuries": 8, "news": 5}


def _popup(msg: str, title: str) -> None:
    """非阻塞启动弹窗线程；非 daemon 线程让进程等到用户点击为止。
    非 Windows（如 GitHub Actions）没有桌面：改为输出 Actions 错误注解，在运行页面可见。"""
    if not sys.platform.startswith("win"):
        flat = msg.replace("\n", " ")
        print(f"::error title={title}::{flat}")
        return
    try:
        import ctypes
        flags = 0x30 | 0x40000 | 0x10000    # ICONWARNING | TOPMOST | SETFOREGROUND
        threading.Thread(
            target=ctypes.windll.user32.MessageBoxW,
            args=(0, msg, title, flags),
            daemon=False,
        ).start()
    except Exception as e:                   # 无桌面/失败时降级为仅记录
        print(f"popup failed: {e} :: {title} :: {msg}")


def record(store, source: str, n_fail: int, last_error: str = "") -> dict | None:
    """一轮采集结束后对某源记账；返回本次弹出的告警消息（或 None）。
    n_fail>0 累加连击；==0 视为恢复（清连击与告警已显示标志）。"""
    streak = int(store.meta(f"streak:{source}") or 0)
    shown = (store.meta(f"alert_shown:{source}") or "")
    if n_fail <= 0:
        if streak or shown:
            store.set_meta(f"streak:{source}", "0")
            store.set_meta(f"alert_shown:{source}", "")
        return None
    streak += n_fail
    store.set_meta(f"streak:{source}", str(streak))
    store.set_meta(f"streak_last_error:{source}", (last_error or "")[:300])

    alert = None
    if streak >= THRESH.get(source, 5) and not shown:
        last = store.meta(f"streak_last_error:{source}") or "(无错误详情)"
        alert = (f"采集源 [{source}] 已连续 {streak} 次失败。\n"
                 f"最近错误：{last}\n\n"
                 "可能原因：网络抖动 / 源临时抽风 / ESPN 接口改版。\n"
                 "若 1-2 小时后仍失败，把上面这行报错发给开发助手更新解析器。")
        _popup(alert, "NBA 采集告警")
        store.set_meta(f"alert_shown:{source}", utc_iso(datetime.now(UTC)))
        store.set_meta(f"alert:{source}", f"{utc_iso(datetime.now(UTC))} streak={streak}")
    return alert


def active(store) -> list[tuple[str, int, str]]:
    """当前处于告警状态的源：[(source, streak, 置顶时间)]。"""
    out = []
    for source in THRESH:
        streak = int(store.meta(f"streak:{source}") or 0)
        if streak >= THRESH.get(source, 5):
            out.append((source, streak, store.meta(f"alert:{source}") or ""))
    return out
