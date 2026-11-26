"""NBA 官方伤病报告 PDF（T1 权威源）。

发现路径（来自开源包 nbainjuries 的逆向，本机已实测可用）：
  https://ak-static.cms.nba.com/referee/injury/Injury-Report_<YYYY-MM-DD>_<hh_mmPP>.pdf
  - 2025-12-22 起为 15 分钟粒度文件名（05_30PM）；此前为整点（05PM）。
  - 全天候持续发布（官方页 2026-11-06 实测：00:00 AM ET 起每 15 分钟一版，通宵不断）。
    官方规则：前一天 5PM（当地时间）完成申报；比赛日 11AM-1PM（早场 8-10AM）
    提交比赛日报，之后全天持续更新。
  - 未发布的时刻返回 403（可用作存在性探测）。
  - 行内 Game Date 可能晚于报告日期（前一天 17:00 前申报次日出场状态）。

解析：pdfplumber 按词坐标分列（列 x 边界实测有效），不用 Java/tabula。
"""
from __future__ import annotations

import io
from datetime import datetime, timedelta

from .util import ET, http_get, utc_iso

URL = "https://ak-static.cms.nba.com/referee/injury/Injury-Report_{date}_{time}.pdf"

# 报告可能发布的 ET 时刻（文件名片段）：全天候每 15 分钟一版（AM/PM 全覆盖）
STAMPS = [datetime(2000, 1, 1, h, m).strftime("%I_%M%p")
          for h in range(24) for m in (0, 15, 30, 45)]

# 表格 7 列的 x 边界（points）。来自 tabula 24-25 版式参数，2026-11 实测仍然对齐。
# 若 NBA 改版 PDF，需要重新标定这组边界。
COL_EDGES = [0.0, 108.82, 183.55, 255.11, 371.93, 543.48, 655.04, 10_000.0]
COLS = ["game_date", "game_time", "matchup", "team", "player", "status", "reason"]


def stamp_to_dt(et_date: str, stamp: str) -> datetime:
    """'2026-11-04' + '05_30PM' -> ET 时间 2026-11-04 17:30。"""
    t = datetime.strptime(stamp, "%I_%M%p")
    d = datetime.strptime(et_date, "%Y-%m-%d")
    return datetime.combine(d.date(), t.time(), tzinfo=ET)


def probe_reports(et_now: datetime) -> list[tuple[str, str, str, str, datetime]]:
    """候选报告列表：今天（≤now 的时刻）+ 昨天全天。
    返回 [(report_ts_utc_iso, url, et_date, stamp, et_datetime)]。"""
    today = et_now.date()
    out: list[tuple[str, str, str, str, datetime]] = []
    for offset in (0, -1):
        day = today + timedelta(days=offset)
        for st in STAMPS:
            dt = stamp_to_dt(day.isoformat(), st)
            if dt > et_now:      # 未来的时刻必然未发布，不探测
                continue
            url = URL.format(date=day.isoformat(), time=st)
            out.append((utc_iso(dt), url, day.isoformat(), st, dt))
    return out


def fetch_pdf(url: str) -> bytes:
    """200 返回字节；未发布抛 HTTPError(403)。"""
    return http_get(url, binary=True)


# 文本行的版式（2026-27 实测）：
#   记录间距 36pt；Reason 为双行文本时，第一行在球员行上方 7pt、第二行在下方 7pt；
#   Reason 单行时与球员行同线；页眉 "Injury Report:" 在 top≈46，页脚 "Page x of y" 在 top≈538。
_TOP_MIN, _TOP_MAX, _ROW_TOL, _FRAG_GAP = 58.0, 536.0, 5.0, 10.0


def _extract_lines(data: bytes) -> list[dict]:
    """全部页 -> 文本行列表（每行 7 个列单元格 + top）。已滤掉页眉/页脚区域。"""
    import pdfplumber

    lines: list[dict] = []
    with pdfplumber.open(io.BytesIO(data)) as pdf:
        for pg in pdf.pages:
            words = [w for w in pg.extract_words(x_tolerance=1.5, y_tolerance=2)
                     if _TOP_MIN <= w["top"] <= _TOP_MAX]
            words.sort(key=lambda w: (w["top"], w["x0"]))
            rows: list[list[dict]] = []
            for w in words:
                if rows and w["top"] - rows[-1][0]["top"] <= _ROW_TOL:
                    rows[-1].append(w)
                else:
                    rows.append([w])
            for ws in rows:
                cells = [""] * len(COLS)
                for w in sorted(ws, key=lambda w: w["x0"]):
                    for i in range(len(COLS)):
                        if COL_EDGES[i] <= w["x0"] < COL_EDGES[i + 1]:
                            cells[i] = (cells[i] + " " + w["text"]).strip()
                            break
                lines.append({"top": ws[0]["top"], "cells": cells})
    return lines


def parse_pdf(data: bytes) -> list[dict]:
    """PDF -> 行字典列表。

    行类型：
      a) 球员行（有 player/status，可能同时带 Game Date/Time/Matchup/Team 段头）
      b) 段头/占位行（有 Team/Matchup 等、无球员，如 "Phoenix Suns — NOT YET SUBMITTED"）→ 丢弃
      c) 纯 Reason 行 → 若紧邻上一球员行下方 7pt 是其后半段(post)，否则是下一球员行的前半段(pre)
    Reason 双行 = pre(T-7) + post(T+7)。
    """
    lines = _extract_lines(data)
    state = {"game_date": "", "game_time": "", "matchup": "", "team": ""}
    pending_pre = ""
    records: list[dict] = []

    i = 0
    while i < len(lines):
        gd, gt, mu, team, player, status, reason = (c.strip() for c in lines[i]["cells"])
        top = lines[i]["top"]

        if gd == "Game Date":                       # 列头行
            i += 1
            continue
        for k, v in (("game_date", gd), ("game_time", gt), ("matchup", mu), ("team", team)):
            if v:
                state[k] = v

        if player or status:                        # ---- 球员行 ----
            post = ""
            if i + 1 < len(lines):
                n = lines[i + 1]["cells"]
                ngd, ngt, nmu, nteam, nplayer, nstatus, nreason = (c.strip() for c in n)
                # post 候选：纯 reason 行，且紧贴本行下方（≤10pt）
                if (nreason and not any((ngd, ngt, nmu, nteam, nplayer, nstatus))
                        and lines[i + 1]["top"] - top <= _FRAG_GAP):
                    post = nreason
                    i += 1                          # 消耗掉 post 行
            full_reason = " ".join(x for x in (pending_pre, reason, post) if x)
            pending_pre = ""
            records.append({**state, "player": player, "status": status,
                            "reason": full_reason})
        elif any((gd, gt, mu, team)):               # ---- 段头/占位行（无球员）----
            pending_pre = ""
        elif reason:                                # ---- 纯 reason 行（下一行的 pre）----
            pending_pre = (pending_pre + " " + reason).strip() if pending_pre else reason
        i += 1

    out = []
    for r in records:
        if not r["player"] or not r["status"]:
            continue
        if r["player"].lower().startswith("page"):  # 页脚残余防御
            continue
        gd = _norm_date(r["game_date"])
        if not gd:
            continue
        out.append({"game_date": gd, "matchup": r["matchup"], "team": r["team"],
                    "player": _norm_player(r["player"]),
                    "status": r["status"], "reason": (r["reason"] or "")[:100]})
    return out


def _is_pending_text(text: str) -> bool:
    """文本层判定：全部球队占位（NOT YET SUBMITTED）且无任何具体状态。

    注意 pdfplumber 的 extract_text 可能把单词间空格吞掉
    （实测出现 "NOTYETSUBMITTED"），故先去掉所有空白再匹配。
    """
    t = "".join((text or "").upper().split())
    if "NOTYETSUBMITTED" not in t:
        return False
    return not any(s in t for s in ("OUT", "QUESTIONABLE", "DOUBTFUL",
                                    "PROBABLE", "AVAILABLE"))


def is_pending_report(data: bytes) -> bool:
    """是否为「全部球队 NOT YET SUBMITTED」的合法空报告。

    官方报告在比赛日前一天 17:00 ET 前可能只有占位行（无任何球员状态），
    这种 PDF 解析出 0 行是正常的，不应计入版式失效告警。
    """
    import pdfplumber

    try:
        with pdfplumber.open(io.BytesIO(data)) as pdf:
            text = " ".join((pg.extract_text() or "") for pg in pdf.pages)
    except Exception:
        return False
    return _is_pending_text(text)


def _norm_date(s: str) -> str:
    """'11/04/2026' -> '2026-11-04'。"""
    try:
        return datetime.strptime(s, "%m/%d/%Y").date().isoformat()
    except ValueError:
        return ""


def _norm_player(s: str) -> str:
    """PDF 用 'Last, First'，转成 'First Last'。"""
    if "," in s:
        last, first = s.split(",", 1)
        return f"{first.strip()} {last.strip()}".strip()
    return s
