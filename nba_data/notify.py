# -*- coding: utf-8 -*-
"""跨平台通知：本地有桌面就弹窗，VPS 上走 webhook / Telegram，都没有就落日志。

配置（.env 或环境变量）：

  NOTIFY_WEBHOOK_URL   通用 webhook。按域名自动适配报文格式：
      企业微信  qyapi.weixin.qq.com   -> {"msgtype":"text","text":{"content":...}}
      飞书      open.feishu.cn        -> {"msg_type":"text","content":{"text":...}}
      Server酱  sctapi.ftqq.com       -> 表单 title=/desp=
      ntfy.sh                         -> 纯文本 body + Title 头
      Discord                         -> {"content":...}
      Slack / 其它                     -> {"text":...}
  TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID   Telegram Bot API sendMessage

未配置任何渠道时：写 logs/notify_out.log（不抛异常，不影响主流程）。

用法（命令行，供 shell 脚本调用）：
  python -m nba_data.notify "标题" "正文"
"""
from __future__ import annotations

import json
import os
import sys
import urllib.parse
import urllib.request
from datetime import datetime

LOG_PATH = os.path.join("logs", "notify_out.log")


def _kind(url: str) -> str:
    low = url.lower()
    if "qyapi.weixin.qq.com" in low:
        return "wecom"
    if "open.feishu.cn" in low or "open.larksuite.com" in low:
        return "feishu"
    if "sctapi.ftqq.com" in low or "sc.ftqq.com" in low:
        return "serverchan"
    if "ntfy.sh" in low or "ntfy." in low:
        return "ntfy"
    if "discord.com" in low or "discordapp.com" in low:
        return "discord"
    return "generic"


def _encode(url: str, title: str, text: str) -> tuple[bytes, dict]:
    """按渠道产出 (body, headers)。"""
    kind = _kind(url)
    if kind == "wecom":
        body = {"msgtype": "text", "text": {"content": f"{title}\n{text}"}}
        return json.dumps(body, ensure_ascii=False).encode(), \
            {"Content-Type": "application/json"}
    if kind == "feishu":
        body = {"msg_type": "text", "content": {"text": f"{title}\n{text}"}}
        return json.dumps(body, ensure_ascii=False).encode(), \
            {"Content-Type": "application/json"}
    if kind == "serverchan":
        form = urllib.parse.urlencode({"title": title, "desp": text}).encode()
        return form, {"Content-Type": "application/x-www-form-urlencoded"}
    if kind == "ntfy":
        return text.encode(), {"Title": _ascii_header(title)}
    if kind == "discord":
        return json.dumps({"content": f"**{title}**\n{text}"},
                          ensure_ascii=False).encode(), \
            {"Content-Type": "application/json"}
    return json.dumps({"text": f"{title}\n{text}"},
                      ensure_ascii=False).encode(), {"Content-Type": "application/json"}


def _ascii_header(text: str) -> str:
    """HTTP 头只能是 latin-1；中文标题降级为 ASCII 占位，正文不受影响。"""
    try:
        text.encode("latin-1")
        return text
    except UnicodeEncodeError:
        return "NBA"


def _post(url: str, body: bytes, headers: dict, timeout: float = 10.0) -> None:
    req = urllib.request.Request(url, data=body, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        r.read()


def _telegram(token: str, chat: str, title: str, text: str) -> None:
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    body = json.dumps({"chat_id": chat, "text": f"{title}\n{text}",
                       "disable_web_page_preview": True},
                      ensure_ascii=False).encode()
    _post(url, body, {"Content-Type": "application/json"})


def send(title: str, text: str) -> list[str]:
    """尽力推送到所有已配置的渠道；返回成功送达的渠道名。"""
    sent: list[str] = []
    url = os.getenv("NOTIFY_WEBHOOK_URL", "").strip()
    if url:
        try:
            body, headers = _encode(url, title, text)
            _post(url, body, headers)
            sent.append(_kind(url))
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
        os.makedirs(os.path.dirname(LOG_PATH) or ".", exist_ok=True)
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
