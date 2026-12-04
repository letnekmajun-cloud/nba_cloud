# -*- coding: utf-8 -*-
"""数据源连通性诊断：区分「源站真的封了这台机器」和「只是此刻没新数据」。

用法：
  python scripts/probe_sources.py

判读（看第一项）：
  伤停PDF(历史参考) 200  -> 站点可达，403 只是「该时刻未发布」，不是封禁
  伤停PDF(历史参考) 403  -> 源 IP 被封（Akamai WAF），需要等解封或换 IP
"""
from __future__ import annotations

import os
import sys
import urllib.error
import urllib.request
from datetime import timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from nba_data import injpdf  # noqa: E402
from nba_data.util import UA, et_now  # noqa: E402

ESPN = ("https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard",
        # robots.txt 通常不被风控拦，适合用来判断「主机是否可达」。
        # 注意 www.nba.com 的 HTML 页面即使正常访问也会 403（Akamai 拦非浏览器），
        # 那个 403 不代表本机被封。
        "https://www.nba.com/robots.txt")


def probe(name: str, url: str) -> tuple[bool | None, str]:
    req = urllib.request.Request(url, headers=UA)
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            r.read(1024)
            return True, f"HTTP {r.status}  Server={r.headers.get('Server')}"
    except urllib.error.HTTPError as e:
        return False, f"HTTP {e.code}  Server={e.headers.get('Server')}"
    except Exception as e:
        return None, f"{type(e).__name__}: {str(e)[:80]}"


def main() -> None:
    et = et_now()
    print(f"当前美东时间 {et:%Y-%m-%d %H:%M}（服务器本地影响不到这里）\n")

    # 1. 必定已发布的历史报告 —— 决定性判据
    day = (et - timedelta(days=1)).date().isoformat()
    ref = injpdf.URL.format(date=day, time="05_00PM")
    ok_ref, info = probe(f"伤停PDF(历史参考 {day} 17:00)", ref)
    print(f"1. 伤停PDF(历史参考)   {info}")

    # 2. 今天最近一个「早该发布」的时点（可能确实没发布）
    stamps = [s for s in injpdf.STAMPS
              if injpdf.stamp_to_dt(et.date().isoformat(), s) <= et - timedelta(minutes=30)]
    if stamps:
        url = injpdf.URL.format(date=et.date().isoformat(), time=stamps[-1])
        ok_now, info2 = probe(f"伤停PDF(今日 {stamps[-1]})", url)
        print(f"2. 伤停PDF(今日最新)   {info2}")
    else:
        ok_now = None
        print("2. 伤停PDF(今日最新)   今天还没有到发布窗口的时点")

    # 3. 其它源，确认不是整体断网
    for i, (name, url) in enumerate(
            [("ESPN 比分接口", ESPN[0]), ("NBA 主机(robots)", ESPN[1])], start=3):
        ok, info = probe(name, url)
        print(f"{i}. {name:<20} {info}")

    print("\n结论：")
    if ok_ref is True:
        print("  ✅ 站点可达。之前那种「全站 403」的告警是误判——")
        print("     403 在本项目里的含义就是「该时刻还没发布报告」，不是封禁。")
    elif ok_ref is False:
        print("  ❌ 连必定存在的历史报告都 403：本机 IP 很可能被 Akamai WAF 封了。")
        print("     处理：等 24-48 小时自然解封；或换 IP（重建 VPS / 换机房）；")
        print("     临时可用代理：给 python 设 HTTPS_PROXY 环境变量后重试。")
    else:
        print("  ⚠️ 网络层就不通（超时/连接失败），先查出口网络与 DNS。")


if __name__ == "__main__":
    main()
