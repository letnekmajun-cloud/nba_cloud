"""采集连击告警：同一源连续多轮失败/异常时屏幕弹窗 + 记录状态。

- 弹窗是主通道：**独立子进程**跑 ctypes MessageBoxW（无边框置顶）。
  用独立进程而不是线程，是因为模态框会一直阻塞到用户点击；若在本进程内等，
  定时采集会一直挂着（20 分钟一轮 + 任务时限 1h），后面的轮次全被拒。
  经验教训：2026-11 曾因采集进程卡住不退，计划任务连续拒绝新实例 9.5 小时。
- 状态存 meta 表：streak:<source>（连击轮数）/ streak_last_error:<source>
- 恢复（某轮该源零失败）会清零并允许下一次再告警，避免"响一次就永远静音"
- 归告警事件还写入 alert:<source>，status 与开机例行都会显示
"""
from __future__ import annotations

import os
import subprocess
import sys
from datetime import datetime, timezone

from nba_data.util import UTC, utc_iso

# 各源告警阈值（连续失败的**轮数**；采集 20 分钟一轮 → 5 轮 ≈ 100 分钟，
# 用来区分"真故障"和"一次网络抖动"）
THRESH: dict[str, int] = {"games": 5, "results": 5, "summaries": 5,
                          "injuries": 8, "news": 5, "boxscores": 5,
                          "teamstats": 5, "players": 5, "espn_injuries": 3}

# 子进程里执行的弹窗代码；消息作为 argv 传入，避免引号转义问题
_POPUP_SNIPPET = (
    "import ctypes, sys\n"
    "ctypes.windll.user32.MessageBoxW(0, sys.argv[1], sys.argv[2], "
    "0x30 | 0x40000 | 0x10000)\n"     # ICONWARNING | TOPMOST | SETFOREGROUND
)


def _popup(msg: str, title: str) -> None:
    """弹窗提醒，**不阻塞采集进程**。
    Windows 有桌面 → 独立子进程弹 MessageBox；
    其它平台（VPS / GitHub Actions）→ 走 nba_data.notify 的推送渠道。"""
    if not sys.platform.startswith("win"):
        from nba_data import notify
        notify.send(title, msg)
        return
    exe = sys.executable
    pythonw = os.path.join(os.path.dirname(exe), "pythonw.exe")
    if os.path.isfile(pythonw):
        exe = pythonw                      # 避免闪出控制台窗口
    try:
        subprocess.Popen(
            [exe, "-c", _POPUP_SNIPPET, msg, title],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, close_fds=True,
            creationflags=getattr(subprocess, "DETACHED_PROCESS", 0x8)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200))
    except Exception as e:                 # 弹窗失败不影响采集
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
