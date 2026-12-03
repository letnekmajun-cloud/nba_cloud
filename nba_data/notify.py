# -*- coding: utf-8 -*-
"""跨平台通知：本地有桌面就弹窗，VPS 上走 webhook / Telegram，都没有就落日志。

配置（.env 或环境变量，按顺序尝试，先命中先用）：
  NOTIFY_WEBHOOK_URL   通用 JSON POST：{"text": "..."}。适配 Slack / Discord / ntfy /
                       Server酱 / 飞书 / 企业微信 机器人（这些都能接受 text 字段；
                       若你的渠道字段名不同，见 _payload 里的适配分支）
  TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID   Telegram Bot API sendMessage
未配置任何渠道时：写 logs/notify_out.log（不抛异常，不影响主流程）。

用法（命令行，供 shell 脚本调用）：
  python -m nba_data.notify "标题" "正文"
"""
from __future__ import annotations

import json
import os
import sys
import urllib.request
from datetime import datetime

LOG_PATH = os.path.join("logs", "notify_out.log")


def _payload(url: str, title: str, text: str) -> dict:
    """按渠道猜字段名。Discord 要 content，ntfy 用纯文本 body，其余用 text。"""
    low = url.lower()
    if "discord.com" in low or "discordapp.com" in low:
        return {"content": f"**{title}**\n{text}"}
    if "ntfy.sh" in low or low.endswith("/ntfy"):
        return {"topic": "", "title": title, "message": text}   # 一般放在 URL 里
    return {"text": f"{title}\n{text}"}


def _post(url: str, body: dict, timeout: float = 10.0) -> None:
    req = urllib.request.Request(
        url, data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        r.read()


def _telegram(token: str, chat: str, title: str, text: str) -> None:
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    body = {"chat_id": chat, "text": f"{title}\n{text}",
            "disable_web_page_preview": True}
    _post(url, body)


def send(title: str, text: str) -> list[str]:
    """尽力推送到所有已配置的渠道；返回成功送达的渠道名。"""
    sent: list[str] = []
    url = os.getenv("NOTIFY_WEBHOOK_URL", "").strip()
    if url:
        try:
            _post(url, _payload(url, title, text))
            sent.append("webhook")
        except Exception as e:
            print(f"notify webhook failed: {type(e).__name__} {e}", file=sys.stderr)
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if token and chat:
        try:
            _telegram(token, chat, title, text)
            sent.append("telegram")
        except Exception as e:
            print(f"notify telegram failed: {type(e).__name__} {e}", file=sys.stderr)
    # 无论成功与否都留一份本地记录：VPS 上排查时最可靠的就是这个文件
    try:
        os.makedirs("logs", exist_ok=True)
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {title} | "
                    f"{text.replace(chr(10), ' / ')}"
                    f"{'' if sent else '  (未配置通知渠道)'}\n")
    except OSError:
        pass
    return sent


def main() -> None:
    if len(sys.argv) < 3:
        print("用法: python -m nba_data.notify <标题> <正文>", file=sys.stderr)
        raise SystemExit(2)
    got = send(sys.argv[1], sys.argv[2])
    print("sent to:", ", ".join(got) if got else "none (logged only)")


if __name__ == "__main__":
    main()
