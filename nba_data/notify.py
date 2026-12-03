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
import uuid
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


# ---------------- Telegram 附件 ----------------
TG_CAPTION_MAX = 1024          # Telegram caption 上限（字符）
TG_FILE_MAX = 50 * 1024 * 1024  # Bot API 上传上限 50 MB
_CRLF = b"\r\n"


def _multipart(fields: dict, name: str, filename: str, content: bytes,
               mime: str) -> tuple[bytes, str]:
    """手搓 multipart/form-data（不引入 requests 依赖）。"""
    boundary = "----NBABoundary" + uuid.uuid4().hex
    b = boundary.encode()
    out = bytearray()
    for k, v in fields.items():
        out += b"--" + b + _CRLF
        out += f'Content-Disposition: form-data; name="{k}"'.encode() + _CRLF + _CRLF
        out += str(v).encode("utf-8") + _CRLF
    out += b"--" + b + _CRLF
    out += (f'Content-Disposition: form-data; name="{name}"; filename="{filename}"'
            .encode("utf-8")) + _CRLF
    out += f"Content-Type: {mime}".encode() + _CRLF + _CRLF
    out += content + _CRLF
    out += b"--" + b + b"--" + _CRLF
    return bytes(out), f"multipart/form-data; boundary={boundary}"


def telegram_ready() -> bool:
    return bool(os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
                and os.getenv("TELEGRAM_CHAT_ID", "").strip())


def telegram_whoami() -> int:
    """列出最近给 bot 发过消息的 chat（用于拿 chat_id）。

    用法：先给 bot 发一句话，再 `python -m nba_data.notify --whoami`。
    """
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        print("未设置 TELEGRAM_BOT_TOKEN（先在 .env 里填 bot token）", file=sys.stderr)
        return 2
    url = f"https://api.telegram.org/bot{token}/getUpdates"
    with urllib.request.urlopen(url, timeout=20) as r:
        data = json.loads(r.read().decode("utf-8"))
    if not data.get("ok"):
        print(f"getUpdates 失败: {data}", file=sys.stderr)
        return 1
    seen = {}
    for u in data.get("result", []):
        msg = (u.get("message") or u.get("channel_post")
               or u.get("my_chat_member") or {})
        chat = msg.get("chat") or {}
        if chat.get("id"):
            name = (chat.get("title") or chat.get("username")
                    or chat.get("first_name") or "?")
            seen[chat["id"]] = name
    if not seen:
        print("没有找到 chat。请先在 Telegram 里给 bot 发一条消息，再重试。")
        return 1
    print("找到以下 chat，把 id 填到 TELEGRAM_CHAT_ID：")
    for cid, name in seen.items():
        print(f"  {cid}   {name}")
    return 0


def send_document(path: str, caption: str = "") -> list[str]:
    """把文件作为附件发到 Telegram（摘要作 caption）。

    没配 Telegram、文件不存在或超 50 MB 时，退化成纯文本推送。
    """
    if not telegram_ready():
        return send("NBA 报告", caption or os.path.basename(path))
    if not os.path.isfile(path):
        return send("NBA 报告缺失", caption or path)
    size = os.path.getsize(path)
    if size == 0 or size > TG_FILE_MAX:
        return send("NBA 报告", f"{caption}\n（文件异常：{size} 字节，未作为附件发送）")

    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    cap = caption if len(caption) <= TG_CAPTION_MAX else caption[:TG_CAPTION_MAX - 1] + "…"
    with open(path, "rb") as f:
        data = f.read()
    body, ctype = _multipart({"chat_id": chat, "caption": cap,
                              "disable_notification": "false"},
                             "document", os.path.basename(path), data,
                             "text/markdown")
    url = f"https://api.telegram.org/bot{token}/sendDocument"
    sent: list[str] = []
    try:
        _post(url, body, {"Content-Type": ctype}, timeout=60.0)
        sent.append("telegram:document")
    except Exception as e:
        print(f"notify telegram file failed: {type(e).__name__} {e}", file=sys.stderr)
        return send("NBA 报告", cap)      # 附件失败至少把摘要发出去
    try:
        os.makedirs(os.path.dirname(LOG_PATH) or ".", exist_ok=True)
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] 附件 {path} "
                    f"({size} 字节) -> telegram\n")
    except OSError:
        pass
    return sent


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
    import argparse
    ap = argparse.ArgumentParser(description="推送通知；Telegram 支持附件")
    ap.add_argument("title", nargs="?", default="", help="标题")
    ap.add_argument("text", nargs="?", default="", help="正文")
    ap.add_argument("--file", default=None, help="把该文件作为附件发（Telegram）")
    ap.add_argument("--whoami", action="store_true",
                    help="列出最近和 bot 聊过的 chat（拿 chat_id 用）")
    args = ap.parse_args()

    if args.whoami:
        raise SystemExit(telegram_whoami())

    if args.file:
        # 有附件时：摘要作 caption，完整内容随文件发过去
        caption = (f"{args.title}\n{args.text}".strip()
                   if args.title else args.text)
        got = send_document(args.file, caption)
    elif args.title:
        got = send(args.title, args.text)
    else:
        print("用法: python -m nba_data.notify <标题> <正文>"
              " | --file <路径> [标题] [正文]", file=sys.stderr)
        raise SystemExit(2)
    print("sent to:", ", ".join(got) if got else "none (logged only)")


if __name__ == "__main__":
    main()
