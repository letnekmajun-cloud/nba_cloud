"""本地数据面板：把拉取的数据渲染成单文件 HTML（总览 + 每队档案）。

用法：
  python -m nba_data.dashboard             # 生成 dashboard\\index.html
  python -m nba_data.dashboard --open      # 生成后用默认浏览器打开

总览：数据新鲜度 / 即将开赛（含盘口）/ 最新赛果 / 预测战绩。
每队档案：战绩与场均得分 / 攻防评级 / 近期赛果 / 未来赛程（本队视角盘口）/
伤停名单（最新一期官方报告）/ 最新新闻。纯静态零依赖，开机例行同步后自动刷新。
"""
from __future__ import annotations

import html
import json
import os
import re
import sqlite3
from datetime import datetime, timedelta, timezone

from nba_data.store import Store
from nba_data.teams import TEAMS
from nba_data.util import parse_iso

BJ = timezone(timedelta(hours=8))
STATUS_ORDER = {"Out": 0, "Doubtful": 1, "Questionable": 2, "Probable": 3, "Available": 4}


def _esc(x) -> str:
    return html.escape("" if x is None else str(x))


def _zh(tri: str) -> str:
    """ESPN tricode -> 中文队名；未知 tricode 原样返回。"""
    return TEAMS.get(tri, {}).get("zh") or tri


def _bj(iso: str | None) -> str:
    try:
        return parse_iso(iso).astimezone(BJ).strftime("%m-%d %H:%M") if iso else "—"
    except (ValueError, TypeError):
        return "—"


def _latest_quotes(con) -> dict[str, sqlite3.Row]:
    rows = con.execute("""SELECT q.* FROM market_quotes q
                          JOIN (SELECT game_id, MAX(fetched_at) m FROM market_quotes
                                GROUP BY game_id) t
                            ON t.game_id=q.game_id AND t.m=q.fetched_at""")
    return {r["game_id"]: r for r in rows}


def _records(con) -> dict[str, dict]:
    rec: dict[str, dict] = {}
    for r in con.execute("""SELECT g.home, g.away, res.score_home sh, res.score_away sa
                            FROM results res JOIN games g ON g.game_id=res.game_id"""):
        for tri, pf, pa in ((r["home"], r["sh"], r["sa"]), (r["away"], r["sa"], r["sh"])):
            d = rec.setdefault(tri, {"w": 0, "l": 0, "pf": 0.0, "pa": 0.0, "n": 0})
            d["n"] += 1
            d["pf"] += pf
            d["pa"] += pa
            if pf > pa:
                d["w"] += 1
            elif pa > pf:
                d["l"] += 1
    return rec


def _team_games(con):
    """每队的 (已赛, 未赛) 列表，按开赛时间排序。"""
    rows = con.execute("""SELECT g.game_id, g.tipoff_utc, g.home, g.away,
                                 res.score_home sh, res.score_away sa
                          FROM games g LEFT JOIN results res ON res.game_id=g.game_id
                          ORDER BY g.tipoff_utc""").fetchall()
    played: dict[str, list] = {}
    upcoming: dict[str, list] = {}
    for r in rows:
        bucket = played if r["sh"] is not None else upcoming
        for tri in (r["home"], r["away"]):
            bucket.setdefault(tri, []).append(r)
    return played, upcoming


def _latest_injuries(con) -> dict[str, list]:
    row = con.execute("SELECT MAX(report_ts) FROM injury_reports").fetchone()
    if not row or not row[0]:
        return {}
    out: dict[str, list] = {}
    for r in con.execute("SELECT team, player, status, reason FROM injury_reports "
                         "WHERE report_ts=?", (row[0],)):
        out.setdefault(r["team"], []).append(r)
    for lst in out.values():
        lst.sort(key=lambda x: STATUS_ORDER.get(x["status"] or "", 9))
    return out


def _team_predictions(con, report_dirs: tuple[str, str]) -> dict[str, dict]:
    """按场次关联双方，每轮每队取最近报告，无法关联的内容不展示。"""
    games = {r['game_id']: (r['home'], r['away']) for r in
             con.execute('SELECT game_id, home, away FROM games')}
    result: dict[str, dict] = {}
    for arm, directory in zip(('A', 'B'), report_dirs):
        try:
            files = sorted((f for f in os.listdir(directory)
                            if re.fullmatch(r'analysis_\d{4}-\d{2}-\d{2}\.md', f)),
                           reverse=True)
        except OSError:
            continue
        for filename in files:
            try:
                with open(os.path.join(directory, filename), encoding='utf-8-sig') as f:
                    content = f.read()
            except (OSError, UnicodeError):
                continue
            blocks = re.split(r'(?m)(?=^## )', content)
            for block in reversed(blocks):
                if not block.startswith('## '):
                    continue
                match = re.search(r'(?m)^- 开赛（ET）：[^\n]*｜场次\s+(\d+)\s*$', block)
                if not match or match.group(1) not in games:
                    continue
                home, away = games[match.group(1)]
                for tri in (home, away):
                    rounds = result.setdefault(tri, {})
                    if arm not in rounds:
                        rounds[arm] = (filename[9:19], block.strip().removesuffix('---').strip())
    return result


def _espn_injuries(con, now: datetime) -> dict[str, tuple[str, list]]:
    """每队取最近赛前比赛的最新可用 ESPN 快照。"""
    out = {}
    rows = con.execute("""SELECT g.home, g.away, d.fetched_at, d.injuries_json
        FROM games g JOIN game_details d ON d.game_id=g.game_id
        WHERE g.status='pre' AND g.tipoff_utc>=? AND d.fetched_at<=?
        ORDER BY g.tipoff_utc ASC, d.fetched_at DESC""", (now.isoformat(), now.isoformat()))
    for row in rows:
        if row['injuries_json'] is None:
            continue
        try:
            items = json.loads(row['injuries_json'])
            if not isinstance(items, list) or any(not isinstance(x, dict) for x in items):
                continue
        except (ValueError, TypeError):
            continue
        for tri in (row['home'], row['away']):
            if tri in out or tri not in TEAMS:
                continue
            full = TEAMS[tri]['full']
            selected = [x for x in items if x.get('team') == full and x.get('player')]
            selected.sort(key=lambda x: STATUS_ORDER.get(x.get('status') or '', 9))
            out[tri] = (row['fetched_at'], selected)
    return out


def _latest_news(con, per_team: int = 6) -> dict[str, list]:
    out: dict[str, list] = {}
    for r in con.execute("""SELECT team, published_at, tier, title, link, source
                            FROM news_items ORDER BY published_at DESC"""):
        if r["team"]:
            lst = out.setdefault(r["team"], [])
            if len(lst) < per_team:
                lst.append(r)
    return out


def _rosters(con) -> dict[str, list]:
    """每队球员档案（按位置 G/F/C 排序，再按球衣号）。"""
    out: dict[str, list] = {}
    for r in con.execute("""
            SELECT team, player, jersey, position, height, weight, age, college,
                   experience_years, status
            FROM players
            ORDER BY CASE position WHEN 'G' THEN 0 WHEN 'F' THEN 1
                                   WHEN 'C' THEN 2 ELSE 3 END, jersey"""):
        out.setdefault(r["team"], []).append(r)
    return out


def _ratings(store):
    try:
        from nba_data.ratings import PowerRatingsBaseline
        return PowerRatingsBaseline(store)._fit(datetime.now(timezone.utc))
    except Exception:
        return None


def _strategy_lines(analysis_path: str | None) -> list[str]:
    try:
        from nba_data import grading
        con = grading.analysis_db(analysis_path) if analysis_path else grading.analysis_db()
        lines = []
        for strat, label in (("value", "价值注(正期望)"), ("flat_fav", "热门平注(跟胜率)")):
            t = grading._totals(con, strat)
            if t["n"]:
                lines.append(f"{label}：{t['w']}胜{t['l']}负{t['p']}走 ｜ "
                             f"盈亏 {t['units']:+.2f} ｜ ROI {t['roi'] * 100:+.1f}%")
        con.close()
        return lines or ["暂无已结算注单"]
    except Exception as e:                       # 面板不因战绩库缺失而失败
        return [f"战绩读取失败：{type(e).__name__} {e}"]


def _ab_strategy_html(analysis_path: str | None = None,
                      analysis_b_path: str | None = None) -> str:
    """并列展示 A/B 两轮账本战绩；缺失库时不主动新建空文件。"""
    try:
        from nba_data import grading
        arms = [
            ("A 轮", analysis_path or grading.ANALYSIS_DB),
            ("B 轮", analysis_b_path or grading.ANALYSIS_DB_B),
        ]
        rows_html = []
        for label, db_path in arms:
            if not db_path or not os.path.exists(db_path):
                rows_html.append(
                    f"<tr><td><b>{_esc(label)}</b></td><td class='num'>0 场</td>"
                    f"<td class='tag'>暂无已结算注单</td><td class='tag'>暂无已结算注单</td></tr>"
                )
                continue
            con = grading.analysis_db(db_path)
            try:
                n_pred = con.execute("SELECT COUNT(*) FROM predictions").fetchone()[0]
                cells = []
                for strat in ("value", "flat_fav"):
                    t = grading._totals(con, strat)
                    if t["n"]:
                        cells.append(
                            f"<td class='num'>{t['w']}胜{t['l']}负{t['p']}走 ｜ "
                            f"{t['units']:+.2f}u ｜ ROI {t['roi'] * 100:+.1f}%</td>"
                        )
                    else:
                        cells.append("<td class='tag'>暂无已结算注单</td>")
            finally:
                con.close()
            rows_html.append(
                f"<tr><td><b>{_esc(label)}</b></td><td class='num'>{n_pred} 场</td>"
                f"{''.join(cells)}</tr>"
            )
        return (
            "<table><tr><th>分组</th><th>预测场次</th>"
            "<th>价值注(正期望)</th><th>热门平注(跟胜率)</th></tr>"
            f"{''.join(rows_html)}</table>"
        )
    except Exception as e:
        return f"<div class='tag'>战绩读取失败：{_esc(type(e).__name__)} {_esc(e)}</div>"


_CSS = """
*{box-sizing:border-box} body{margin:0;background:#f5f7fa;color:#202b3b;
 font-family:'Segoe UI',system-ui,'Microsoft YaHei',sans-serif;font-size:14px}
a{color:#2457a6;text-decoration:none} a:hover{text-decoration:underline}
header{padding:14px 20px;background:#ffffff;border-bottom:1px solid #dce2ea}
h1{font-size:18px;margin:0 0 6px} .muted{color:#596779;font-size:12px}
nav{position:sticky;top:0;padding:8px 16px;background:#fffffff2;backdrop-filter:blur(4px);
 border-bottom:1px solid #dce2ea;z-index:9}
nav a{display:inline-block;margin:2px 4px;padding:2px 8px;border-radius:10px;
 background:#edf2f8;font-size:12px}
main{padding:14px 20px;max-width:1180px;margin:0 auto}
section{margin-bottom:26px} h2{font-size:16px;border-left:3px solid #4f7dd9;
 padding-left:8px;margin:18px 0 10px}
table{border-collapse:collapse;width:100%;margin:6px 0} th,td{padding:5px 8px;
 text-align:left;border-bottom:1px solid #e1e6ed;font-size:13px}
th{color:#596779;font-weight:600;white-space:nowrap}
.chip{display:inline-block;margin:2px 6px 2px 0;padding:3px 10px;border-radius:12px;
 background:#edf2f8;font-size:12px}
.card{background:#ffffff;border:1px solid #dce2ea;border-radius:10px;padding:12px 14px;
 margin-bottom:14px}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:14px}
@media(max-width:900px){.grid{grid-template-columns:1fr}}
.team h2{margin-top:0} .tag{color:#596779;font-weight:400;font-size:12px}
.st-out{color:#b42318;font-weight:600}.st-doubtful{color:#a44908;font-weight:600}
.st-questionable{color:#856000}.st-probable{color:#287238}.st-available{color:#2457a6}
.win{color:#287238}.loss{color:#b42318} .num{font-variant-numeric:tabular-nums}
"""


def _status_html(status: str | None) -> str:
    s = status or "Unknown"
    return f'<span class="st-{s.lower()}">{_esc(s)}</span>'


def _game_line(quote, home_tri: str, view_tri: str) -> str:
    """某场比赛在该队视角下的盘口文案（让分/总分/独赢赔率）。"""
    if quote is None:
        return '<span class="tag">暂无盘口</span>'
    sl = quote["spread_line"]
    home_view = view_tri == home_tri
    spread = sl if home_view else (-sl if sl is not None else None)
    odds = quote["home_odds"] if home_view else quote["away_odds"]
    total = quote["total_line"]
    parts = []
    if spread is not None:
        parts.append(f"让 {spread:+g}")
    if total is not None:
        parts.append(f"总 {total:g}")
    if odds:
        parts.append(f"赔 {odds:g}")
    return _esc(" ｜ ".join(parts)) or "—"


def render(db: str = "nba.sqlite", out_dir: str = "dashboard",
           analysis_path: str | None = None,
           report_dirs: tuple[str, str] = ("reports", "reports_b"),
           analysis_b_path: str | None = None) -> str:
    store = Store(db, readonly=True)
    con = store.con
    con.row_factory = sqlite3.Row
    now = datetime.now(timezone.utc)

    teams = {r["tricode"]: r for r in con.execute("SELECT * FROM teams")}
    quotes = _latest_quotes(con)
    rec = _records(con)
    played, upcoming = _team_games(con)
    inj_by_full = _latest_injuries(con)
    espn_inj = _espn_injuries(con, now)
    predictions = _team_predictions(con, report_dirs)
    full_to_tri = {r["full_name"]: t for t, r in teams.items()}
    news = _latest_news(con)
    rosters = _rosters(con)
    # 球员赛季场均（用于名单里标注产出）
    ppg = {(r["team"], r["player"]): (r["ppg"], r["n"]) for r in con.execute(
        """SELECT pg.team, pg.player, AVG(pg.points) ppg, COUNT(*) n
           FROM player_games pg GROUP BY pg.team, pg.player""")}
    fit = _ratings(store)

    def meta_val(key: str):
        r = con.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return r[0] if r else None

    mk_ts = con.execute("SELECT MAX(fetched_at) FROM market_quotes").fetchone()[0]
    inj_ts = con.execute("SELECT MAX(report_ts) FROM injury_reports").fetchone()[0]
    n_news = con.execute("SELECT COUNT(*) FROM news_items").fetchone()[0]
    n_results = con.execute("SELECT COUNT(*) FROM results").fetchone()[0]

    # ---- 总览 ----
    def _status(name: str) -> str:
        try:
            with open(os.path.join("logs", name), encoding="utf-8-sig") as f:
                line = f.readline().strip()
            return _esc(line) if line else "尚未运行"
        except OSError:
            return "尚未运行"

    a_status = _status("analyze_a_status.txt")
    b_status = _status("analyze_b_status.txt")
    chips = "".join(f'<span class="chip">{_esc(k)}：{_esc(v)}</span>' for k, v in [
        ("上次采集", _bj(meta_val("last_collect")) + " BJ"),
        ("盘口更新", _bj(mk_ts) + " BJ"),
        ("官方伤停报告", _bj(inj_ts) + " BJ"),
        ("新闻条数", n_news),
        ("已入库赛果", n_results),
    ])
    slate_rows = []
    for g in con.execute("""SELECT game_id, tipoff_utc, home, away FROM games
                            WHERE status='pre' ORDER BY tipoff_utc LIMIT 15"""):
        q = quotes.get(g["game_id"])
        qtxt = _esc("让 %(s)+g / 总 %(t)g" % {"s": q["spread_line"], "t": q["total_line"]}
                    if q and q["spread_line"] is not None else "—")
        odds = (f'{q["away_odds"]:g}/{q["home_odds"]:g}' if q and q["home_odds"]
                else "—")  # 客/主
        slate_rows.append(f"<tr><td class='num'>{_bj(g['tipoff_utc'])}</td>"
                          f"<td>{_esc(_zh(g['away']))} @ <b>{_esc(_zh(g['home']))}</b></td>"
                          f"<td class='num'>{qtxt}</td><td class='num'>{odds}</td></tr>")
    res_rows = []
    for r in con.execute("""SELECT g.home, g.away, res.score_home sh, res.score_away sa,
                                   g.tipoff_utc FROM results res
                            JOIN games g ON g.game_id=res.game_id
                            ORDER BY g.tipoff_utc DESC LIMIT 12"""):
        win_tri = r["home"] if r["sh"] > r["sa"] else r["away"]
        home_txt = (f"<b>{_esc(_zh(r['home']))}</b>" if win_tri == r["home"]
                    else _esc(_zh(r["home"])))
        away_txt = (f"<b>{_esc(_zh(r['away']))}</b>" if win_tri == r["away"]
                    else _esc(_zh(r["away"])))
        res_rows.append(f"<tr><td class='num'>{_bj(r['tipoff_utc'])}</td>"
                        f"<td>{away_txt} @ {home_txt}</td>"
                        f"<td class='num'>{r['sa']:g} - {r['sh']:g}</td></tr>")
    ab_html = _ab_strategy_html(analysis_path, analysis_b_path)

    overview = f"""
<section id="overview">
<h2>分析任务状态</h2>
<table><tr><th>任务</th><th>最近一次运行</th></tr>
<tr><td><b>A 轮 06:32</b>（主报告）</td><td>{a_status}</td></tr>
<tr><td>B 轮 06:32（实验）</td><td>{b_status}</td></tr>
</table>
<h2>数据新鲜度</h2><div>{chips}</div>
<div class="grid">
<div class="card"><h2>即将开赛（未来 15 场，客/主赔率）</h2>
<table><tr><th>开赛(北京)</th><th>对阵</th><th>让分/总分</th><th>赔率</th></tr>
{''.join(slate_rows) or '<tr><td colspan=4>暂无</td></tr>'}</table></div>
<div class="card"><h2>最新赛果</h2>
<table><tr><th>开赛(北京)</th><th>对阵</th><th>比分(客-主)</th></tr>
{''.join(res_rows) or '<tr><td colspan=3>暂无</td></tr>'}</table></div>
</div>
<div class="card"><h2>预测战绩（A/B 对等双账本）</h2>{ab_html}</div>
</section>"""

    # ---- 每队档案 ----
    nav = "".join(f'<a href="#t-{_esc(t)}">{_esc(t)}</a>' for t in sorted(teams))
    sections = []
    for tri in sorted(teams):
        full = teams[tri]["full_name"] or tri
        r = rec.get(tri, {"w": 0, "l": 0, "pf": 0.0, "pa": 0.0, "n": 0})
        ppm = (f"场均 {r['pf'] / r['n']:.1f} 得 / {r['pa'] / r['n']:.1f} 失"
               if r["n"] else "尚未开赛")
        rating = ""
        if fit and tri in fit.get("att", {}):
            rating = (f'<span class="chip">攻 {fit["att"][tri]:g} / 防 {fit["dfn"][tri]:g}'
                      f'（{fit["ng"][tri]} 场）</span>')

        played_rows = []
        for g in reversed(played.get(tri, [])[-6:]):
            home = g["home"] == tri
            opp = g["away"] if home else g["home"]
            my, opp_s = (g["sh"], g["sa"]) if home else (g["sa"], g["sh"])
            cls = "win" if my > opp_s else "loss"
            mark = "胜" if my > opp_s else "负"
            venue = "主" if home else "客"
            played_rows.append(f"<tr><td class='num'>{_bj(g['tipoff_utc'])}</td>"
                               f"<td>{venue} vs {_esc(_zh(opp))}</td>"
                               f"<td class='num'>{my:g}-{opp_s:g}</td>"
                               f"<td class='{cls}'>{mark}</td></tr>")
        up_rows = []
        for g in upcoming.get(tri, [])[:5]:
            home = g["home"] == tri
            opp = g["away"] if home else g["home"]
            venue = "主" if home else "客"
            up_rows.append(f"<tr><td class='num'>{_bj(g['tipoff_utc'])}</td>"
                           f"<td>{venue} vs {_esc(_zh(opp))}</td>"
                           f"<td class='num'>{_game_line(quotes.get(g['game_id']), g['home'], tri)}</td></tr>")
        if tri in espn_inj:
            injury_time, inj = espn_inj[tri]
            injury_label = f"ESPN 采集 {_bj(injury_time)} BJ"
            empty_text = "ESPN 此次快照没有伤停记录"
        else:
            inj = inj_by_full.get(full, [])
            injury_label = f"官方报告 {_bj(inj_ts)} BJ" if inj_ts else "暂无伤停数据"
            empty_text = "该报告没有此球队记录" if inj_ts else "暂无伤停数据"
        inj_rows = "".join(
            f"<tr><td>{_status_html(x['status'])}</td><td>{_esc(x['player'])}</td>"
            f"<td class='tag'>{_esc(x['reason'] or '')}</td></tr>"
            for x in inj[:15]) or f"<tr><td colspan=3 class='tag'>{_esc(empty_text)}</td></tr>"
        news_rows = []
        for n in news.get(tri, []):
            title = (n["title"] or "").strip() or "(无标题)"
            link = f'<a href="{_esc(n["link"])}" target="_blank" rel="noopener">{_esc(title)}</a>' \
                if n["link"] else _esc(title)
            news_rows.append(f"<tr><td class='num tag'>{_bj(n['published_at'])}</td>"
                             f"<td><span class='tag'>[{_esc(n['tier'] or 'T?')}]</span> {link}</td></tr>")
        roster_rows = []
        for x in rosters.get(tri, []):
            stat = ppg.get((tri, x["player"]))
            avg = f"{stat[0]:.1f}" if stat else "—"
            cls = "tag" if (x["status"] or "Active") != "Active" else ""
            roster_rows.append(
                f"<tr><td class='num'>{x['jersey'] if x['jersey'] is not None else '—'}</td>"
                f"<td>{_esc(x['player'])}</td>"
                f"<td class='num'>{_esc(x['position'] or '?')}</td>"
                f"<td class='num'>{_esc(x['height'] or '?')}</td>"
                f"<td class='num'>{_esc(x['age'] or '—')}</td>"
                f"<td class='num'>{avg}</td>"
                f"<td class='tag'>{_esc((x['college'] or '')[:14])}</td>"
                f"<td class='{cls}'>{_esc(x['status'] or '')}</td></tr>")
        sections.append(f"""
<section id="t-{_esc(tri)}" class="team card">
<h2>{_esc(_zh(tri))}（{_esc(tri)}）<span class="tag"> {_esc(full)} ｜ {r['w']}胜{r['l']}负 ｜ {ppm}</span></h2>
<div>{rating}</div>
<h2>最近相关预测</h2>
{''.join(f'<details><summary>{arm} 轮 · 报告日期 {_esc(date)}（美东）</summary><pre style="white-space:pre-wrap;overflow-wrap:anywhere">{_esc(body)}</pre></details>' for arm, (date, body) in predictions.get(tri, {}).items()) or '<p class="tag">暂无预测报告</p>'}
<div class="grid">
<div><h2>近期赛果</h2><table><tr><th>开赛(北京)</th><th>对阵</th><th>比分</th><th></th></tr>
{''.join(played_rows) or '<tr><td colspan=4 class=tag>暂无</td></tr>'}</table></div>
<div><h2>未来赛程（本队视角盘口）</h2><table><tr><th>开赛(北京)</th><th>对阵</th><th>盘口</th></tr>
{''.join(up_rows) or '<tr><td colspan=3 class=tag>暂无</td></tr>'}</table></div>
<div><h2>伤停名单（{_esc(injury_label)}）</h2>
<table><tr><th>状态</th><th>球员</th><th>原因</th></tr>{inj_rows}</table></div>
<div><h2>最新新闻</h2><table>{''.join(news_rows) or '<tr><td class=tag>暂无</td></tr>'}</table></div>
</div>
<h2>球员名单（{len(roster_rows)} 人 · 按位置排序）</h2>
<table><tr><th>#</th><th>球员</th><th>位置</th><th>身高</th><th>年龄</th>
<th>场均分</th><th>大学</th><th>状态</th></tr>
{''.join(roster_rows) or '<tr><td colspan=8 class=tag>暂无名单</td></tr>'}</table>
</section>""")

    page = f"""<!doctype html><html lang="zh"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>NBA 数据面板</title><style>{_CSS}</style>
<header><h1>NBA 预测系统 · 数据面板</h1>
<div class="muted">生成于 {utc_iso_bj(now)}（北京时间）｜ 数据截至上次采集 ｜
服务器采集后更新；重新加载页面可查看最新数据</div></header>
<nav><a href="#overview">总览</a>{nav}</nav>
<main>{overview}{''.join(sections)}
<p class="muted">来源：nba.sqlite（ESPN 采集 + 云端 data 分支合并）与 analysis.sqlite（预测账本）。
盘口为主队视角，档案中已换算为该队视角。</p></main></html>"""

    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, "index.html")
    import tempfile
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=out_dir,
                                         prefix=".dashboard-", suffix=".tmp", delete=False) as f:
            tmp_path = f.name
            f.write(page)
        os.replace(tmp_path, path)
    finally:
        if tmp_path and os.path.exists(tmp_path):
            os.unlink(tmp_path)
        store.close()
    return path


def utc_iso_bj(dt: datetime) -> str:
    """供标题用的本地（北京）时间文本。"""
    return dt.astimezone(BJ).strftime("%Y-%m-%d %H:%M")


def main() -> None:
    import argparse
    import webbrowser
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", default=os.getenv("NBA_DATA_DB", "nba.sqlite"))
    ap.add_argument("--out", default="dashboard")
    ap.add_argument("--open", action="store_true", help="生成后用默认浏览器打开")
    args = ap.parse_args()
    path = os.path.abspath(render(args.db, args.out))
    print(f"dashboard -> {path}")
    if args.open:
        webbrowser.open("file:///" + path.replace(os.sep, "/"))


if __name__ == "__main__":
    main()
