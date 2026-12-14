"""核心行为回归测试（仅标准库 unittest，无网络）。

运行：  python -m unittest discover -t . -s tests -v
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from unittest import mock

# grading 在 import 时绑定账本库路径，必须在 import 前指向临时目录
_TMP = tempfile.mkdtemp(prefix="nba_test_")
os.environ["NBA_ANALYSIS_DB"] = os.path.join(_TMP, "analysis.sqlite")

import collector  # noqa: E402
import nba_llm_pipeline as pipe  # noqa: E402
import run_live  # noqa: E402
from nba_data import alerts, dashboard, espn, grading, merge_db, util  # noqa: E402
from nba_data.efficiency_baseline import EfficiencyBaseline as EffBaseline  # noqa: E402
from nba_data.player_baseline import PlayerBaseline  # noqa: E402
from nba_data.ratings import PowerRatingsBaseline  # noqa: E402
from nba_data.store import Store  # noqa: E402

utc_iso = util.utc_iso

UTC = timezone.utc


def iso(dt: datetime) -> str:
    return util.utc_iso(dt)


def tmpdb(name: str) -> str:
    return os.path.join(tempfile.mkdtemp(dir=_TMP), name)


class TestParsing(unittest.TestCase):
    def test_american_to_decimal(self):
        self.assertEqual(util.american_to_decimal(-110), 1.909)
        self.assertEqual(util.american_to_decimal("+120"), 2.2)
        self.assertEqual(util.american_to_decimal("EVEN"), 2.0)
        self.assertIsNone(util.american_to_decimal(None))
        self.assertIsNone(util.american_to_decimal(0))
        self.assertIsNone(util.american_to_decimal("N/A"))        # 脏数据不抛异常

    def test_line_parsing(self):
        self.assertEqual(espn._f("o220.5"), 220.5)
        self.assertEqual(espn._f("u-3"), -3.0)
        self.assertEqual(espn._f("PK"), 0.0)
        self.assertEqual(espn._f(-4.5), -4.5)
        self.assertIsNone(espn._f("abc"))
        self.assertIsNone(espn._f(None))

    def test_parse_market_survives_even_money(self):
        summary = {"pickcenter": [{
            "provider": {"name": "DraftKings"}, "spread": -4.5, "overUnder": 220.5,
            "homeTeamOdds": {"moneyLine": "EVEN", "spreadOdds": -110, "favorite": True},
            "awayTeamOdds": {"moneyLine": 120, "spreadOdds": -110, "favorite": False},
            "moneyline": {"home": {"open": {"odds": "EVEN"}}, "away": {"open": {"odds": "+110"}}},
        }]}
        mk = espn.parse_market(summary)          # 以前这里会抛 ValueError 让整轮采集崩溃
        self.assertEqual(mk["home_odds"], 2.0)
        self.assertEqual(mk["open_home_odds"], 2.0)
        self.assertEqual(mk["open_away_odds"], 2.1)

    def test_season_year(self):
        et = util.ET
        self.assertEqual(util.season_year(datetime(2026, 11, 6, tzinfo=et)), 2026)
        self.assertEqual(util.season_year(datetime(2027, 3, 1, tzinfo=et)), 2026)
        self.assertEqual(util.season_year(datetime(2027, 10, 25, tzinfo=et)), 2027)
        self.assertTrue(util.season_start_iso(datetime(2027, 3, 1, tzinfo=et))
                        .startswith("2026-10-20"))


class TestHttpRetry(unittest.TestCase):
    def _http_error(self, code):
        return urllib.error.HTTPError("http://x", code, "err", {}, None)

    def test_retries_5xx_then_succeeds(self):
        ok = mock.MagicMock()
        ok.__enter__.return_value.read.return_value = b"hello"
        with mock.patch("urllib.request.urlopen",
                        side_effect=[self._http_error(503), self._http_error(429), ok]), \
                mock.patch("time.sleep") as sl:
            self.assertEqual(util.http_get("http://x"), "hello")
        self.assertEqual([c.args[0] for c in sl.call_args_list], [1, 2])   # 指数退避

    def test_403_raises_immediately(self):
        with mock.patch("urllib.request.urlopen", side_effect=self._http_error(403)) as uo, \
                mock.patch("time.sleep"):
            with self.assertRaises(urllib.error.HTTPError):
                util.http_get("http://x")
        self.assertEqual(uo.call_count, 1)        # 伤病 PDF 的 403 = 未发布，不可重试

    def test_gives_up_after_retries(self):
        with mock.patch("urllib.request.urlopen", side_effect=self._http_error(500)) as uo, \
                mock.patch("time.sleep"):
            with self.assertRaises(urllib.error.HTTPError):
                util.http_get("http://x", retries=3)
        self.assertEqual(uo.call_count, 3)


class TestStorePointInTime(unittest.TestCase):
    def setUp(self):
        self.store = Store(tmpdb("nba.sqlite"))
        self.now = datetime.now(UTC).replace(microsecond=0)

    def tearDown(self):
        self.store.close()

    def _game(self, gid, tip, home="BOS", away="NYK", status="post"):
        self.store.upsert_game(gid, iso(tip), home, away, None, None, status, None)

    def test_live_result_not_visible_before_it_was_known(self):
        # 1 小时前开赛、刚刚才入库比分：回测在 30 分钟前看不到这场的最终比分
        self._game("g1", self.now - timedelta(hours=1))
        self.store.upsert_result("g1", 110, 100)
        rows = self.store.rating_results(iso(self.now - timedelta(days=5)),
                                         iso(self.now - timedelta(minutes=30)))
        self.assertEqual(rows, [])
        rows = self.store.rating_results(iso(self.now - timedelta(days=5)),
                                         iso(self.now + timedelta(minutes=1)))
        self.assertEqual(len(rows), 1)

    def test_backfilled_result_is_not_visible_historically(self):
        # 3 天前的比赛今天才回填：当时其实早已公开，回测在 2 天前应能看到
        self._game("g2", self.now - timedelta(days=3))
        self.store.upsert_result("g2", 101, 99)
        rows = self.store.rating_results(iso(self.now - timedelta(days=10)),
                                         iso(self.now - timedelta(days=2)))
        self.assertEqual(len(rows), 0)

    def test_first_seen_not_overwritten_on_refresh(self):
        self._game("g3", self.now - timedelta(hours=1))
        self.store.upsert_result("g3", 90, 80)
        fs = self.store.con.execute("SELECT first_seen FROM results").fetchone()[0]
        self.store.upsert_result("g3", 91, 80)               # 比分修正
        row = self.store.con.execute("SELECT * FROM results").fetchone()
        self.assertEqual(row["first_seen"], fs)
        self.assertEqual(row["score_home"], 91)

    def test_news_requires_fetched_before_as_of(self):
        pub = iso(self.now - timedelta(hours=5))               # 5 小时前发布，刚刚才抓到
        self.store.add_news_items([{"published_at": pub, "title": "t", "text": "x",
                                   "link": "L", "team": "BOS"}], iso(self.now))
        since = iso(self.now - timedelta(days=1))
        teams = ("BOS", "NYK")
        # as_of 在抓取之前：虽然新闻已"发布"，当时库里并没有它
        self.assertEqual(self.store.news_for_teams(teams, iso(self.now - timedelta(hours=1)),
                                                   since), [])
        self.assertEqual(len(self.store.news_for_teams(teams, iso(self.now + timedelta(hours=1)),
                                                       since)), 1)

    def test_injury_rows_append_only(self):
        row = {"game_date": "2026-11-06", "matchup": "A@B", "team": "Boston Celtics",
               "player": "X Y", "status": "Out", "reason": "knee"}
        self.assertEqual(self.store.add_injury_rows("2026-11-05T22:00:00+00:00", [row], "T1"), 1)
        self.assertEqual(self.store.add_injury_rows("2026-11-05T22:00:00+00:00", [row], "T2"), 0)
        fa = self.store.con.execute("SELECT fetched_at FROM injury_reports").fetchone()[0]
        self.assertEqual(fa, "T1")                           # 保留最早的抓取时间

    def test_old_schema_is_migrated(self):
        path = tmpdb("old.sqlite")
        con = sqlite3.connect(path)
        con.execute("CREATE TABLE results(game_id TEXT PRIMARY KEY, score_home REAL, "
                    "score_away REAL, updated_at TEXT)")
        con.execute("INSERT INTO results VALUES('old',1,2,'x')")
        con.commit()
        con.close()
        s = Store(path)
        cols = [r[1] for r in s.con.execute("PRAGMA table_info(results)")]
        self.assertIn("first_seen", cols)
        self.assertEqual(s.con.execute("SELECT COUNT(*) FROM results").fetchone()[0], 1)
        s.close()


class TestMergeDb(unittest.TestCase):
    def test_merge(self):
        a, b = tmpdb("local.sqlite"), tmpdb("cloud.sqlite")
        la, cb = Store(a), Store(b)
        old = iso(datetime(2026, 11, 5, 12, tzinfo=UTC))
        new = iso(datetime(2026, 11, 6, 12, tzinfo=UTC))
        la.upsert_game("g1", old, "BOS", "NYK", None, None, "pre", None)
        cb.upsert_game("g1", old, "BOS", "NYK", None, None, "post", None)
        cb.con.execute("UPDATE games SET updated_at=? WHERE game_id='g1'", (new,))
        cb.con.execute("UPDATE games SET updated_at=? WHERE game_id='g1'", (new,))
        cb.con.commit()
        la.con.execute("UPDATE games SET updated_at=? WHERE game_id='g1'", (old,))
        la.con.commit()
        cb.add_market_quote("g1", "draftkings", new, spread_line=-3.5)
        cb.set_meta("injmiss:2026-11-05_01_00PM", "miss")
        cb.set_meta("streak:games", "9")                      # 云端告警状态不应被搬运
        cb.set_meta("last_collect", "cloud")
        la.set_meta("last_collect", "local")
        la.close()
        cb.close()

        merge_db.merge(b, a)
        merge_db.merge(b, a)                                   # 幂等

        s = Store(a, readonly=True)
        self.assertEqual(s.game_by_id("g1")["status"], "post")           # 较新的一方为准
        self.assertEqual(s.con.execute("SELECT COUNT(*) FROM market_quotes").fetchone()[0], 1)
        self.assertEqual(s.meta("injmiss:2026-11-05_01_00PM"), "miss")
        self.assertIsNone(s.meta("streak:games"))
        self.assertEqual(s.meta("last_collect"), "local")
        s.close()


class TestEspnParsing(unittest.TestCase):
    def test_parse_games_normalizes_espn_aliases(self):
        # ESPN 记分牌的尼克斯缩写是 NY：必须归一化为 NYK，否则整场被 TEAMS 过滤丢弃
        ev = {"id": "401909999", "date": "2026-11-06T19:00:00Z", "name": "BOS at NY",
              "competitions": [{"status": {"type": {"state": "pre"}},
                                "venue": {"fullName": "Madison Square Garden"},
                                "competitors": [
                                    {"homeAway": "home", "score": "",
                                     "team": {"abbreviation": "NY", "id": "18"}},
                                    {"homeAway": "away", "score": "",
                                     "team": {"abbreviation": "BOS", "id": "2"}},
                                ]}]}
        out = espn.parse_games([ev])
        self.assertEqual(len(out), 1)
        self.assertEqual((out[0]["home"], out[0]["away"]), ("NYK", "BOS"))
        self.assertEqual(out[0]["venue_city"], "New York")

    def test_parse_boxscore(self):
        s = {"boxscore": {"players": [
            {"team": {"abbreviation": "BOS"}, "statistics": [
                {"labels": ["MIN", "PTS", "FG", "FT", "TO", "REB"],
                 "athletes": [
                     {"athlete": {"displayName": "Star A"},
                      "stats": ["34", "25", "9-18", "5-6", "2", "7"]},
                     {"athlete": {"displayName": "Bench B"},
                      "stats": ["--", "--", "--", "--", "--", "--"]},
                     {"athlete": {"displayName": "Only Min"},
                      "stats": ["8", "--", "0-1", "--", "1", "1"]},
                 ]}]}]}}
        out = espn.parse_boxscore(s)
        self.assertEqual([(r["player"], r["minutes"], r["points"]) for r in out],
                         [("Star A", 34.0, 25.0), ("Only Min", 8.0, None)])
        star = out[0]
        self.assertEqual((star["fgm"], star["fga"], star["ftm"], star["fta"], star["tov"]),
                         (9.0, 18.0, 5.0, 6.0, 2.0))
        only_min = out[1]
        self.assertEqual((only_min["fgm"], only_min["fga"], only_min["fta"], only_min["tov"]),
                         (0.0, 1.0, None, 1.0))


class TestBigMoveGuard(unittest.TestCase):
    def test_big_move_points(self):
        self.assertAlmostEqual(run_live._big_move_points(
            {"spread_line": 8.5, "open_spread_line": -1.5}), 10.0, places=6)
        self.assertAlmostEqual(run_live._big_move_points(
            {"spread_line": -4.5, "open_spread_line": -5.5}), 1.0, places=6)
        self.assertIsNone(run_live._big_move_points({"spread_line": -4.5}))
        self.assertIsNone(run_live._big_move_points(None))

    def test_independent_divergence_points(self):
        # DAL@CLE 第二轮实证：独立 +1.7 vs 市场线 -8.5 → 分歧 10.2
        self.assertAlmostEqual(run_live._independent_divergence_points(1.7, 8.5),
                               10.2, places=6)
        self.assertAlmostEqual(run_live._independent_divergence_points(10.5, -15.5),
                               5.0, places=6)
        self.assertIsNone(run_live._independent_divergence_points(None, -15.5))


class TestInjuryValue(unittest.TestCase):
    def test_replacement_credit_reduces_loss(self):
        """顶替者补偿：缺阵损失应显著小于名义场均。"""
        from nba_data.injury_value import (adjusted_value_diff, missing_points,
                                           replacement_adjusted_loss)
        store = Store(tmpdb("nba.sqlite"))
        ss = "2026-10-20T00:00:00+00:00"
        # BOS：Star A 场均 30（首发），Bench B 场均 12（替补）
        for i, day in enumerate(("2026-11-10", "2026-11-11", "2026-11-12")):
            gid = f"r{i}"
            store.upsert_game(gid, f"{day}T00:30:00+00:00", "BOS", "NYK",
                              None, None, "post", None)
            store.add_player_games(gid, [
                {"team": "BOS", "player": "Star A", "minutes": 34, "points": 30, "starter": 1},
                {"team": "BOS", "player": "Star B", "minutes": 32, "points": 18, "starter": 1},
                {"team": "BOS", "player": "Star C", "minutes": 30, "points": 15, "starter": 1},
                {"team": "BOS", "player": "Star D", "minutes": 28, "points": 12, "starter": 1},
                {"team": "BOS", "player": "Star E", "minutes": 26, "points": 10, "starter": 1},
                {"team": "BOS", "player": "Bench B", "minutes": 20, "points": 12, "starter": 0},
            ])
        store.add_injury_rows("2026-11-13T21:00:00+00:00",
                              [{"game_date": "2026-11-14", "matchup": "NYK@BOS",
                                "team": "Boston Celtics", "player": "Star A",
                                "status": "Out", "reason": "ankle"}],
                              "2026-11-13T21:05:00+00:00")
        nominal = missing_points(store.con, "BOS", "Boston Celtics", "2026-11-14",
                                 "2026-11-14T00:00:00+00:00", ss)
        net = replacement_adjusted_loss(store.con, "BOS", "Boston Celtics", "2026-11-14",
                                        "2026-11-14T00:00:00+00:00", ss)
        store.close()
        self.assertAlmostEqual(nominal, 30.0, places=1)      # 名义：缺阵者场均
        # 净：满员前五 30+18+15+12+12=87 − 缺阵后前五 18+15+12+12+10=67 → 20
        self.assertAlmostEqual(net, 20.0, places=1)
        self.assertLess(net, nominal)                        # 补偿生效

    def test_value_diff_weights_missing_scoring(self):
        import json
        store = Store(tmpdb("nba.sqlite"))
        season_start = "2026-10-20T00:00:00+00:00"
        t0 = datetime.now(UTC) - timedelta(days=5)
        # Star A（BOS）三场 20/10/15 分 → 场均 15；无数据的缺阵者按替补默认 2.0
        for gid, pts in (("p1", 20.0), ("p2", 10.0), ("p3", 15.0)):
            store.upsert_game(gid, util.utc_iso(t0 - timedelta(days=1)), "BOS", "NYK",
                              None, None, "post", None)
            store.add_player_games(gid, [{"team": "BOS", "player": "Star A",
                                          "minutes": 30.0, "points": pts}])
        store.add_injury_rows("2026-11-09T18:00:00+00:00",
                              [{"game_date": "2026-11-10", "matchup": "NYK@BOS",
                                "team": "Boston Celtics", "player": "Star A",
                                "status": "Out", "reason": "ankle"},
                               {"game_date": "2026-11-10", "matchup": "NYK@BOS",
                                "team": "New York Knicks", "player": "Role C",
                                "status": "Out", "reason": "illness"}],
                              "2026-11-09T18:05:00+00:00")
        from nba_data.injury_value import value_diff
        vd = value_diff(store.con, "BOS", "NYK", "Boston Celtics", "New York Knicks",
                        "2026-11-10", "2026-11-09T19:00:00+00:00", season_start)
        store.close()
        self.assertAlmostEqual(vd, 15.0 - 2.0, places=6)

    def test_value_diff_none_without_injury_data(self):
        store = Store(tmpdb("nba.sqlite"))
        from nba_data.injury_value import value_diff
        vd = value_diff(store.con, "BOS", "NYK", "Boston Celtics", "New York Knicks",
                        "2026-11-10", "2026-11-09T19:00:00+00:00",
                        "2026-10-20T00:00:00+00:00")
        store.close()
        self.assertIsNone(vd)


class TestLineupProjection(unittest.TestCase):
    def test_projection_excludes_out_players_and_scores(self):
        db = tmpdb("nba.sqlite")
        store = Store(db)
        # 历史比赛用固定过去日期（不与"分析时刻"相对，避免随时间漂移）
        for i, day in enumerate(("2026-11-10", "2026-11-11", "2026-11-12")):
            gid = f"L{i}"
            store.upsert_game(gid, f"{day}T00:30:00+00:00", "BOS", "NYK",
                              None, None, "post", None)
            store.add_player_games(gid, [
                {"team": "BOS", "player": "Star A", "minutes": 34, "points": 20, "starter": 1},
                {"team": "BOS", "player": "Star B", "minutes": 32, "points": 15, "starter": 1},
                {"team": "BOS", "player": "Bench C", "minutes": 18, "points": 6, "starter": 0},
            ])
        # 官方报告：Star A 缺阵
        store.add_injury_rows("2026-11-17T21:00:00+00:00",
                              [{"game_date": "2026-11-18", "matchup": "NYK@BOS",
                                "team": "Boston Celtics", "player": "Star A",
                                "status": "Out", "reason": "ankle"}],
                              "2026-11-17T21:05:00+00:00")
        from nba_data.lineup import projected_starters, score_projection
        proj = projected_starters(store.con, "BOS", "Boston Celtics", "2026-11-18",
                                  "2026-11-18T00:00:00+00:00", "2026-10-20T00:00:00+00:00")
        store.close()
        names = [p["player"] for p in proj["starters"]]
        self.assertNotIn("Star A", names)          # Out 被排除
        self.assertIn("Star B", names)
        self.assertIn("Star A", proj["unavailable"])
        sc = score_projection(["Star B", "X", "Y", "Z", "W"], ["Star B", "Star C"])
        self.assertEqual(sc["hit"], 1)
        self.assertAlmostEqual(sc["rate"], 0.5)


class TestPendingReport(unittest.TestCase):
    def test_pending_report_detection(self):
        """占位判定：只含 NOT YET SUBMITTED、无任何具体状态 → 合法占位。"""
        from nba_data import injpdf

        self.assertTrue(injpdf._is_pending_text(
            "INJURY REPORT 11/26/26 01:00 AM GAME DATE MATCHUP TEAM "
            "11/27/2026 MIA@NYK MIAMI HEAT NOT YET SUBMITTED "
            "11/27/2026 MIA@NYK NEW YORK KNICKS NOT YET SUBMITTED"))
        # 出现具体状态 → 不是占位（即使还有个别 NOT YET SUBMITTED）
        self.assertFalse(injpdf._is_pending_text(
            "11/27/2026 MIA@NYK MIAMI HEAT MITCHELL - OUT (KNEE) "
            "NEW YORK KNICKS NOT YET SUBMITTED"))
        # 完全没有占位字样 → 不是占位
        self.assertFalse(injpdf._is_pending_text("INJURY REPORT 11/26/26"))


class TestPlayersRoster(unittest.TestCase):
    def test_parse_roster_maps_fields(self):
        athletes = [{
            "id": "4431680", "fullName": "Onyeka Okongwu", "jersey": "17",
            "position": {"id": "7", "name": "Forward", "abbreviation": "F"},
            "displayHeight": "6' 10\"", "displayWeight": "240 lbs", "age": 25,
            "dateOfBirth": "2000-12-11T08:00Z",
            "birthPlace": {"city": "Chino", "state": "CA", "country": "USA"},
            "college": {"name": "USC"}, "experience": {"years": 7},
            "status": {"name": "Active"},
        }]
        rows = espn.parse_roster(athletes, "ATL")
        self.assertEqual(len(rows), 1)
        r = rows[0]
        self.assertEqual(r["espn_id"], 4431680)
        self.assertEqual(r["team"], "ATL")
        self.assertEqual(r["player"], "Onyeka Okongwu")
        self.assertEqual((r["jersey"], r["position"]), (17, "F"))
        self.assertEqual((r["height"], r["weight"], r["age"]),
                         ("6' 10\"", "240 lbs", 25))
        self.assertEqual(r["birth_date"], "2000-12-11")
        self.assertEqual(r["birth_place"], "Chino, CA, USA")
        self.assertEqual((r["college"], r["experience_years"], r["status"]),
                         ("USC", 7, "Active"))

    def test_players_upsert_is_idempotent_and_updates_team(self):
        store = Store(tmpdb("nba.sqlite"))
        row = {"espn_id": 1, "team": "ATL", "player": "Test Guy", "jersey": 9,
               "position": "G", "height": "6' 2\"", "weight": "190 lbs", "age": 24,
               "birth_date": "2001-01-01", "birth_place": "X, Y", "college": "Z",
               "experience_years": 2, "status": "Active"}
        store.upsert_players([row], "t1")
        store.upsert_players([row], "t2")            # 重复写入不产生新行
        n = store.con.execute("SELECT COUNT(*) FROM players").fetchone()[0]
        self.assertEqual(n, 1)
        moved = dict(row, team="BOS")                # 交易后 team 应更新
        store.upsert_players([moved], "t3")
        r = store.con.execute(
            "SELECT team, updated_at FROM players WHERE espn_id=1").fetchone()
        store.close()
        self.assertEqual(r["team"], "BOS")
        self.assertEqual(r["updated_at"], "t3")


class TestPlayerBaseline(unittest.TestCase):
    """B 轮：球员级伤停修正。只修正让分，总分保持不动。"""

    def _store(self):
        store = Store(tmpdb("pb.sqlite"))
        # 8 场历史，两队各 5 名主力 + 2 名替补
        base = datetime(2026, 11, 1, tzinfo=timezone.utc)
        for i in range(8):
            gid = f"g{i}"
            t = base + timedelta(days=i)
            store.con.execute(
                "INSERT INTO games(game_id, tipoff_utc, home, away, venue, status) "
                "VALUES(?,?,?,?,?,?)",
                (gid, utc_iso(t), "AAA" if i % 2 == 0 else "BBB",
                 "BBB" if i % 2 == 0 else "AAA", "V", "final"))
            store.con.execute("INSERT INTO results(game_id, score_home, score_away, first_seen) "
                              "VALUES(?,?,?,?)", (gid, 110, 105, utc_iso(t + timedelta(hours=3))))
            for team in ("AAA", "BBB"):
                for k in range(5):
                    store.con.execute(
                        """INSERT INTO player_games(game_id, team, player, minutes,
                               points, fgm, fga, ftm, fta, tov, starter)
                           VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                        (gid, team, f"{team}P{k}", 36.0, 20.0 - k, 5, 10, 2, 2, 1, 1))
                store.con.execute(
                    """INSERT INTO player_games(game_id, team, player, minutes,
                           points, fgm, fga, ftm, fta, tov, starter)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                    (gid, team, f"{team}Bench", 12.0, 4.0, 2, 5, 0, 0, 0, 0))
            store.con.commit()
        for tri, full in (("AAA", "Alpha Team"), ("BBB", "Beta Team")):
            store.con.execute(
                "INSERT OR REPLACE INTO teams(tricode, espn_id, full_name, city) "
                "VALUES(?,?,?,?)", (tri, 1, full, "C"))
        store.con.commit()
        return store

    def test_no_injury_means_no_adjustment(self):
        store = self._store()
        b = PlayerBaseline(store)
        # 23:00 UTC -> 美东同日 18:00，避免跨日导致伤停日期错位
        tip = datetime(2026, 11, 20, 23, 0, tzinfo=timezone.utc)
        g = pipe.Game(game_id="g0", home="AAA", away="BBB", tipoff=tip)
        et = "2026-11-20"
        self.assertEqual(b.nominal_loss("AAA", et, g.tipoff), 0.0)
        base = b._team.predict(g, None, g.tipoff)
        out = b.predict(g, None, g.tipoff)
        store.close()
        self.assertAlmostEqual(out.spread_mean, base.spread_mean, places=2)
        self.assertAlmostEqual(out.home_win_prob, base.home_win_prob, places=4)

    def test_injury_raises_away_if_home_star_out(self):
        store = self._store()
        b = PlayerBaseline(store)
        tip = datetime(2026, 11, 20, 23, 0, tzinfo=timezone.utc)
        g = pipe.Game(game_id="g0", home="AAA", away="BBB", tipoff=tip)
        store.con.execute(
            """INSERT INTO injury_reports(game_date, team, player, status, reason,
                   report_ts, fetched_at) VALUES(?,?,?,?,?,?,?)""",
            ("2026-11-20", "Alpha Team", "AAAP0", "Out", "Ankle",
             utc_iso(tip - timedelta(hours=3)), utc_iso(tip - timedelta(hours=2))))
        store.con.commit()
        loss = b.nominal_loss("AAA", "2026-11-20", tip)
        base = b._team.predict(g, None, tip)
        out = b.predict(g, None, tip)
        store.close()
        self.assertGreater(loss, 0)
        # 主队缺人 → 主队净胜下降 → 主队胜率下降
        self.assertLess(out.spread_mean, base.spread_mean)
        self.assertLess(out.home_win_prob, base.home_win_prob)
        # 总分不修正
        self.assertAlmostEqual(out.total_mean, base.total_mean, places=4)

    def test_g_league_absence_not_counted(self):
        store = self._store()
        b = PlayerBaseline(store)
        tip = datetime(2026, 11, 20, 23, 0, tzinfo=timezone.utc)
        store.con.execute(
            """INSERT INTO injury_reports(game_date, team, player, status, reason,
                   report_ts) VALUES(?,?,?,?,?,?)""",
            ("2026-11-20", "Alpha Team", "AAAP0", "Out",
             "G League - Two-Way", utc_iso(tip - timedelta(hours=3))))
        store.con.commit()
        loss = b.nominal_loss("AAA", "2026-11-20", tip)
        store.close()
        self.assertEqual(loss, 0.0)


class TestDotenvParsing(unittest.TestCase):
    """.env 可能是 GBK（记事本另存），也可能被误存成一篇报告 —— 都不能崩。"""

    def test_gbk_env_is_readable(self):
        p = tmpdb("env_gbk.txt")
        with open(p, "wb") as f:
            f.write("# 中文注释\nLLM_API_KEY=abc123\nLLM_MODEL_B=gpt-6.1-terra\n"
                    .encode("gbk"))
        kv = pipe._parse_dotenv(__import__("pathlib").Path(p))
        self.assertEqual(kv["LLM_API_KEY"], "abc123")
        self.assertEqual(kv["LLM_MODEL_B"], "gpt-6.1-terra")

    def test_bom_and_quotes_and_inline_comment(self):
        p = tmpdb("env_bom.txt")
        with open(p, "w", encoding="utf-8-sig") as f:
            f.write('A="quoted"\nB=bare # 注释\nC=1\n')
        kv = pipe._parse_dotenv(__import__("pathlib").Path(p))
        self.assertEqual(kv["A"], "quoted")
        self.assertEqual(kv["B"], "bare")
        self.assertEqual(kv["C"], "1")

    def test_repeated_load_does_not_false_warn(self):
        """重复调用时变量已在环境里，不能因此误报「没有配置行」。"""
        import contextlib
        import io

        from nba_data import dotenv as nd
        p = tmpdb("env_rep.txt")
        with open(p, "w", encoding="utf-8") as f:
            f.write("NBA_REP_TEST_KEY=v1\n")
        try:
            for _ in range(3):
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    nd.load_dotenv(p, override=False)
                self.assertNotIn("[warn]", buf.getvalue())
            self.assertEqual(os.environ.get("NBA_REP_TEST_KEY"), "v1")
        finally:
            os.environ.pop("NBA_REP_TEST_KEY", None)

    def test_empty_file_warns(self):
        import contextlib
        import io

        from nba_data import dotenv as nd
        p = tmpdb("env_empty.txt")
        open(p, "w", encoding="utf-8").write("只是一段说明文字\n没有配置\n")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            nd.load_dotenv(p)
        self.assertIn("[warn]", buf.getvalue())

    def test_report_saved_as_env_yields_no_keys(self):
        """误把报告存成 .env：解析结果为空，调用方据此报警而不是静默。"""
        p = tmpdb("env_report.txt")
        with open(p, "wb") as f:
            f.write("**预测报告 V3.6**\n数据截止：2026-12-06 07:30\n".encode("gbk"))
        self.assertEqual(pipe._parse_dotenv(__import__("pathlib").Path(p)), {})


class TestInjuryWafBlock(unittest.TestCase):
    """全站 403（IP 被封）不能被当成「该时刻没发布」写死负缓存。"""

    def setUp(self):
        self.store = Store(tmpdb("waf.sqlite"))
        self._orig = (collector.injpdf.probe_reports,
                      collector.injpdf.fetch_pdf,
                      collector.injpdf.parse_pdf,
                      collector.injpdf.is_pending_report)
        collector.STATS["injuries"] = 0
        collector.LAST_ERR.pop("injuries", None)

    def tearDown(self):
        (collector.injpdf.probe_reports, collector.injpdf.fetch_pdf,
         collector.injpdf.parse_pdf, collector.injpdf.is_pending_report) = self._orig
        collector.STATS["injuries"] = 0
        collector.LAST_ERR.pop("injuries", None)
        self.store.close()

    def _probes(self, n):
        from datetime import timedelta
        now = datetime.now(timezone.utc)
        return [(utc_iso(now - timedelta(hours=i + 1)),
                 f"http://x/{i}.pdf", "2026-12-04", f"{i:02d}",
                 now - timedelta(hours=i + 1)) for i in range(n)]

    def test_all_403_does_not_poison_cache(self):
        collector.injpdf.probe_reports = lambda et: self._probes(5)

        def boom(url):
            raise urllib.error.HTTPError(url, 403, "Forbidden", {}, None)

        collector.injpdf.fetch_pdf = boom
        with mock.patch("nba_data.notify.send"):
            collector.cmd_injuries(self.store)

        keys = [r["key"] for r in self.store.con.execute(
            "SELECT key FROM meta WHERE key LIKE 'injmiss:%'")]
        self.assertEqual(keys, [], "封禁期间不能写负缓存")
        self.assertEqual(collector.STATS["injuries"], 1)   # 记一次失败，触发告警
        self.assertIn("403", collector.LAST_ERR["injuries"])

    def test_all_403_with_reachable_reference_is_not_a_block(self):
        """今天确实还没发布（403），但历史报告能取到 -> 不是封禁，照常缓存。"""
        collector.injpdf.probe_reports = lambda et: self._probes(4)

        def fetch(url):
            if "05_00PM" in url:            # 判定用的历史参考报告
                return b"placeholder"
            raise urllib.error.HTTPError(url, 403, "Forbidden", {}, None)

        collector.injpdf.fetch_pdf = fetch
        collector.cmd_injuries(self.store)

        keys = [r["key"] for r in self.store.con.execute(
            "SELECT key FROM meta WHERE key LIKE 'injmiss:%'")]
        self.assertEqual(len(keys), 4)          # 站点可达 -> 如实记为「该时刻没发布」
        self.assertEqual(collector.STATS["injuries"], 0)

    def test_block_enters_observation_window(self):
        """确认封禁后进入观察期：之后 48 小时内不再探测 nba.com。"""
        collector.injpdf.probe_reports = lambda et: self._probes(4)

        def boom(url):
            raise urllib.error.HTTPError(url, 403, "Forbidden", {}, None)

        collector.injpdf.fetch_pdf = boom
        with mock.patch("nba_data.notify.send"):
            collector.cmd_injuries(self.store)
        until = self.store.meta(collector.BLOCK_META)
        self.assertTrue(until, "封禁后应写入观察期截止时间")

        # 观察期内再跑一轮：必须一次探测都不做
        calls = []

        def spy(et):
            calls.append(1)
            return self._probes(4)

        collector.injpdf.probe_reports = spy
        collector.cmd_injuries(self.store)
        self.assertEqual(calls, [], "观察期内不应探测 nba.com")

        # --force 可以强制重试
        collector.cmd_injuries(self.store, force=True)
        self.assertEqual(len(calls), 1)

    def test_recheck_failure_extends_degraded_state_silently(self):
        """长期降级：48 小时复检仍 403 只静默续期，不再每两天推送一次。"""
        collector.injpdf.probe_reports = lambda et: self._probes(4)

        def boom(url):
            raise urllib.error.HTTPError(url, 403, "Forbidden", {}, None)

        collector.injpdf.fetch_pdf = boom
        # 首次进入降级：要通知一次
        with mock.patch("nba_data.notify.send") as n1:
            collector.cmd_injuries(self.store)
        self.assertTrue(n1.called, "首次降级应通知一次")
        self.assertTrue(self.store.meta(collector.BLOCK_META))

        # 模拟 48 小时后窗口过期，复检仍失败
        self.store.set_meta(collector.BLOCK_META, "2020-01-01T00:00:00+00:00")
        with mock.patch("nba_data.notify.send") as n2:
            collector.cmd_injuries(self.store)
        self.assertFalse(n2.called, "例行复检失败不应重复通知")
        self.assertNotEqual(self.store.meta(collector.BLOCK_META),   # 已续期
                            "2020-01-01T00:00:00+00:00")

    def test_recovery_clears_degraded_and_notifies_once(self):
        """官方源恢复：清掉降级标记并通知一次。"""
        self.store.set_meta(collector.BLOCK_META, "2020-01-01T00:00:00+00:00")
        collector.injpdf.probe_reports = lambda et: self._probes(1)
        collector.injpdf.fetch_pdf = lambda url: b"pdf"
        collector.injpdf.parse_pdf = lambda data: [
            {"team": "BOS", "player": "X", "status": "Out", "reason": ""}]
        with mock.patch("nba_data.notify.send") as n:
            with mock.patch("nba_data.store.Store.add_injury_rows", return_value=1):
                collector.cmd_injuries(self.store)
        self.assertEqual(self.store.meta(collector.BLOCK_META), "")
        self.assertTrue(n.called, "恢复时应通知一次")
        self.assertIn("恢复", n.call_args[0][0] if n.call_args[0] else "")

    def test_single_403_with_success_still_cached(self):
        """站点可达时的个别 403 仍是「该时刻没发布」，照常缓存。"""
        from datetime import timedelta
        now = datetime.now(timezone.utc)
        probes = [
            (utc_iso(now - timedelta(hours=1)), "http://x/ok.pdf", "2026-12-04",
             "01_00AM", now - timedelta(hours=1)),
            (utc_iso(now - timedelta(hours=2)), "http://x/miss.pdf", "2026-12-04",
             "02_00AM", now - timedelta(hours=2)),
        ]
        collector.injpdf.probe_reports = lambda et: probes

        def fetch(url):
            if url.endswith("ok.pdf"):
                return b"placeholder"
            raise urllib.error.HTTPError(url, 403, "Forbidden", {}, None)

        collector.injpdf.fetch_pdf = fetch
        collector.injpdf.parse_pdf = lambda data: []
        collector.injpdf.is_pending_report = lambda data: True
        collector.cmd_injuries(self.store)

        keys = [r["key"] for r in self.store.con.execute(
            "SELECT key FROM meta WHERE key LIKE 'injmiss:%'")]
        self.assertEqual(len(keys), 1)          # 只有那个缺失的时点被缓存
        self.assertIn("02_00AM", keys[0])
        self.assertEqual(collector.STATS["injuries"], 0)


class TestNewsSchemaFallback(unittest.TestCase):
    """分析侧只读、不建表：遇到没有 news_teams 的旧库必须回退，不能整轮崩。"""

    def test_fallback_to_single_team_column(self):
        db = tmpdb("nf.sqlite")
        st = Store(db)
        st.con.execute(
            "INSERT INTO news_items(link_hash, published_at, source, tier, title, "
            "text, link, team, fetched_at) VALUES(?,?,?,?,?,?,?,?,?)",
            ("h1", "2026-12-03T10:00:00+00:00", "ESPN", "T1", "标题", "正文",
             "http://x", "AAA", "2026-12-03T10:00:00+00:00"))
        st.con.execute("DROP TABLE news_teams")      # 模拟未迁移的旧库
        st.con.commit()
        st.close()

        ro = Store(db, readonly=True)                # 分析侧：只读
        rows = ro.news_for_teams(("AAA", "BBB"), "2026-12-04T00:00:00+00:00",
                                 "2026-12-01T00:00:00+00:00")
        ro.close()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["title"], "标题")

    def test_uses_news_teams_when_present(self):
        db = tmpdb("nf2.sqlite")
        st = Store(db)
        st.con.execute(
            "INSERT INTO news_items(link_hash, published_at, source, tier, title, "
            "text, link, team, fetched_at) VALUES(?,?,?,?,?,?,?,?,?)",
            ("h2", "2026-12-03T10:00:00+00:00", "ESPN", "T1", "标题2", "正文",
             "http://y", "AAA", "2026-12-03T10:00:00+00:00"))
        st.con.execute(
            "INSERT OR IGNORE INTO news_teams(link_hash, team, fetched_at) "
            "VALUES(?,?,?)", ("h2", "AAA", "2026-12-03T10:00:00+00:00"))
        st.con.commit()
        st.close()

        ro = Store(db, readonly=True)
        rows = ro.news_for_teams(("AAA", "BBB"), "2026-12-04T00:00:00+00:00",
                                 "2026-12-01T00:00:00+00:00")
        ro.close()
        self.assertEqual(len(rows), 1)


class TestDailyDigest(unittest.TestCase):
    """日报摘要：从机器档 + 采集库拼出可推送的短文本。"""

    def _fixture(self):
        db = tmpdb("dg.sqlite")
        store = Store(db)
        store.con.execute(
            "INSERT INTO games(game_id, tipoff_utc, home, away, venue, status) "
            "VALUES(?,?,?,?,?,?)", ("g1", "2026-12-03T00:00:00+00:00",
                                    "LAL", "BOS", "V", "final"))
        store.con.execute(
            "INSERT INTO market_quotes(game_id, book, fetched_at, home_odds, "
            "away_odds) VALUES(?,?,?,?,?)",
            ("g1", "x", "2026-12-03T00:00:00+00:00", 2.0, 1.8))
        store.con.commit()
        store.close()
        res = tmpdb("dg.jsonl")
        with open(res, "w", encoding="utf-8") as f:
            f.write(json.dumps({
                "game_id": "g1", "as_of": "2026-12-03T07:02:00+00:00",
                "baseline": {"home_win_prob": 0.40},
                "prediction": {"home_win_prob": 0.45, "margin_mean": -3.0,
                               "total_mean": 220.0},
                "bets": [{"market": "total", "pick": "under", "odds": 1.9}],
            }, ensure_ascii=False) + "\n")
        return db, res

    def test_digest_contains_game_and_bet(self):
        sys.path.insert(0, os.path.join(os.path.dirname(
            os.path.dirname(os.path.abspath(__file__))), "scripts"))
        import daily_digest
        db, res = self._fixture()
        text = daily_digest.digest(res, db, "A 轮", None, 900)
        self.assertIn("A 轮", text)
        self.assertIn("波士顿凯尔特人@洛杉矶湖人", text)   # 客@主，中文全称
        self.assertIn("主胜45%", text)
        self.assertIn("市场", text)                   # devig 后的市场概率
        self.assertIn("大小小", text)                 # 下注方向
        self.assertIn("合计下注 1 条", text)

    def test_digest_truncates(self):
        sys.path.insert(0, os.path.join(os.path.dirname(
            os.path.dirname(os.path.abspath(__file__))), "scripts"))
        import daily_digest
        db, res = self._fixture()
        text = daily_digest.digest(res, db, "A 轮", None, 40)
        self.assertLessEqual(len(text), 60)
        self.assertIn("已截断", text)


class TestNotify(unittest.TestCase):
    """VPS 没有桌面：通知要能走 webhook/Telegram，都没有就落日志且不报错。"""

    _VARS = ("NOTIFY_WEBHOOK_URL", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID")

    def setUp(self):
        # 显式隔离：不依赖 mock.patch.dict 的还原语义，避免变量在用例间泄漏
        self._saved = {k: os.environ.get(k) for k in self._VARS}
        for k in self._VARS:
            os.environ.pop(k, None)

    def tearDown(self):
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def test_no_channel_logs_only(self):
        from nba_data import notify
        with mock.patch.object(notify, "LOG_PATH", tmpdb("n.log")):
            sent = notify.send("t", "body")
        self.assertEqual(sent, [])

    def test_webhook_channel_used(self):
        from nba_data import notify
        os.environ["NOTIFY_WEBHOOK_URL"] = "https://example.test/h"
        with mock.patch.object(notify, "_post") as post, \
             mock.patch.object(notify, "LOG_PATH", tmpdb("n2.log")):
            sent = notify.send("标题", "正文")
        self.assertEqual(sent, ["generic"])          # 非已知渠道走通用 text 报文
        self.assertEqual(post.call_count, 1)
        self.assertIn("正文", post.call_args[0][1].decode("utf-8"))

    def test_telegram_channel_used(self):
        from nba_data import notify
        os.environ["TELEGRAM_BOT_TOKEN"] = "tok"
        os.environ["TELEGRAM_CHAT_ID"] = "42"
        with mock.patch.object(notify, "_post") as post, \
             mock.patch.object(notify, "LOG_PATH", tmpdb("n3.log")):
            sent = notify.send("t", "b")
        self.assertEqual(sent, ["telegram"])
        self.assertIn("sendMessage", post.call_args[0][0])

    def test_multipart_has_boundary_and_filename(self):
        from nba_data import notify
        body, ctype = notify._multipart({"chat_id": "42", "caption": "摘要"},
                                        "document", "analysis.md",
                                        b"# report", "text/markdown")
        self.assertTrue(ctype.startswith("multipart/form-data; boundary="))
        self.assertIn(b'name="chat_id"', body)
        self.assertIn(b'filename="analysis.md"', body)
        self.assertIn(b"# report", body)
        self.assertIn("摘要".encode(), body)
        self.assertTrue(body.endswith(b"--\r\n"))

    def test_send_document_without_telegram_falls_back_to_text(self):
        from nba_data import notify
        path = tmpdb("r.md")
        with open(path, "w", encoding="utf-8") as f:
            f.write("# x")
        os.environ["NOTIFY_WEBHOOK_URL"] = "https://example.test/h"
        with mock.patch.object(notify, "_post") as post, \
             mock.patch.object(notify, "LOG_PATH", tmpdb("n4.log")):
            got = notify.send_document(path, "摘要")
        self.assertEqual(got, ["generic"])
        self.assertEqual(post.call_count, 1)

    def test_send_document_uploads_to_telegram(self):
        from nba_data import notify
        path = tmpdb("r2.md")
        with open(path, "w", encoding="utf-8") as f:
            f.write("# report body")
        os.environ["TELEGRAM_BOT_TOKEN"] = "tok"
        os.environ["TELEGRAM_CHAT_ID"] = "42"
        with mock.patch.object(notify, "_post") as post, \
             mock.patch.object(notify, "LOG_PATH", tmpdb("n5.log")):
            got = notify.send_document(path, "摘要")
        self.assertEqual(got, ["telegram:document"])
        url = post.call_args[0][0]
        self.assertIn("sendDocument", url)
        self.assertIn(b"report body", post.call_args[0][1])

    def test_missing_file_degrades(self):
        from nba_data import notify
        os.environ["TELEGRAM_BOT_TOKEN"] = "tok"
        os.environ["TELEGRAM_CHAT_ID"] = "42"
        with mock.patch.object(notify, "_post") as post, \
             mock.patch.object(notify, "LOG_PATH", tmpdb("n6.log")):
            got = notify.send_document(tmpdb("nope.md"), "摘要")
        self.assertEqual(got, ["telegram"])        # 退化成纯文本
        self.assertIn("sendMessage", post.call_args[0][0])

    def test_webhook_payload_per_provider(self):
        """各渠道报文字段不同：企业微信/飞书/Server酱/ntfy 都要能对上。"""
        from nba_data import notify
        cases = {
            "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=x": b"msgtype",
            "https://open.feishu.cn/open-apis/bot/v2/hook/x": b"msg_type",
            "https://sctapi.ftqq.com/KEY.send": b"desp=",
            "https://ntfy.sh/mytopic": "正文".encode(),
            "https://discord.com/api/webhooks/x": b"content",
            "https://hooks.slack.com/services/x": b"text",
        }
        for url, expect in cases.items():
            body, headers = notify._encode(url, "标题", "正文")
            self.assertIn(expect, body, f"{url} -> {body[:60]!r}")
            if "ntfy" in url:
                self.assertEqual(headers.get("Title"), "NBA")   # 中文标题降级
            else:
                self.assertIn("Content-Type", headers)


class TestPidAlive(unittest.TestCase):
    def test_self_is_alive(self):
        self.assertTrue(run_live._pid_alive(os.getpid()))

    def test_bogus_pid_is_dead(self):
        self.assertFalse(run_live._pid_alive(0))
        self.assertFalse(run_live._pid_alive(-1))


class TestEfficiencyBaseline(unittest.TestCase):
    """B 轮：回合数 × 攻防效率（替代原始场均得分）。"""

    def _store(self):
        store = Store(tmpdb("eff.sqlite"))
        base = datetime(2026, 11, 1, tzinfo=timezone.utc)
        for i in range(8):
            gid = f"e{i}"
            t = base + timedelta(days=i)
            home, away = ("AAA", "BBB") if i % 2 == 0 else ("BBB", "AAA")
            store.con.execute(
                "INSERT INTO games(game_id, tipoff_utc, home, away, venue, status) "
                "VALUES(?,?,?,?,?,?)", (gid, utc_iso(t), home, away, "V", "final"))
            store.con.execute(
                "INSERT INTO results(game_id, score_home, score_away, first_seen) "
                "VALUES(?,?,?,?)", (gid, 110, 100, utc_iso(t + timedelta(hours=3))))
            for team in ("AAA", "BBB"):
                store.con.execute(
                    """INSERT INTO team_stats(game_id, team, fga, fta, off_reb,
                           turnovers) VALUES(?,?,?,?,?,?)""",
                    (gid, team, 80, 20, 10, 12))
        store.con.commit()
        return store

    def test_possessions_formula(self):
        row = {"hfga": 80, "hfta": 20, "horeb": 10, "htov": 12,
               "afga": 88, "afta": 11, "aoreb": 8, "atov": 11}
        self.assertAlmostEqual(EffBaseline.possessions(row, "h"),
                               80 + 0.44 * 20 - 10 + 12, places=3)
        self.assertAlmostEqual(EffBaseline.possessions(row, "a"),
                               88 + 0.44 * 11 - 8 + 11, places=3)

    def test_fit_produces_ratings(self):
        store = self._store()
        m = EffBaseline(store)
        f = m._fit(datetime(2026, 11, 20, tzinfo=timezone.utc))
        store.close()
        self.assertEqual(f["n_rows"], 8)
        self.assertIn("AAA", f["ortg"])
        self.assertGreater(f["L"], 90)          # 联盟每百回合得分量级
        self.assertLess(f["L"], 130)
        self.assertGreaterEqual(f["sd_m"], 9.0)  # 下限生效
        self.assertGreaterEqual(f["sd_t"], 13.0)

    def test_predict_returns_baseline(self):
        store = self._store()
        m = EffBaseline(store)
        tip = datetime(2026, 11, 20, 23, 0, tzinfo=timezone.utc)
        g = pipe.Game(game_id="e0", home="AAA", away="BBB", tipoff=tip)
        out = m.predict(g, None, tip)
        store.close()
        self.assertTrue(0.05 <= out.home_win_prob <= 0.95)
        self.assertGreater(out.total_mean, 150)
        self.assertLess(out.total_mean, 300)
        self.assertTrue(any("ORtg" in d for d in out.top_drivers))

    def test_point_in_time_filter_excludes_future_first_seen(self):
        """比分在 as_of 之后才入库的比赛，不能进入评级样本。"""
        store = self._store()
        later = datetime(2026, 11, 30, tzinfo=timezone.utc)
        store.con.execute(
            "INSERT INTO games(game_id, tipoff_utc, home, away, venue, status) "
            "VALUES(?,?,?,?,?,?)",
            ("late", utc_iso(later - timedelta(days=5)), "AAA", "BBB", "V", "final"))
        store.con.execute(
            "INSERT INTO results(game_id, score_home, score_away, first_seen) "
            "VALUES(?,?,?,?)", ("late", 120, 90, utc_iso(later + timedelta(days=1))))
        for team in ("AAA", "BBB"):
            store.con.execute(
                """INSERT INTO team_stats(game_id, team, fga, fta, off_reb, turnovers)
                   VALUES(?,?,?,?,?,?)""", ("late", team, 80, 20, 10, 12))
        store.con.commit()

        m = EffBaseline(store)
        before = m._fit(datetime(2026, 11, 20, tzinfo=timezone.utc))["n_rows"]
        after = m._fit(datetime(2026, 12, 2, tzinfo=timezone.utc))["n_rows"]
        store.close()
        self.assertEqual(before, 8)          # 未来入库的那场不算
        self.assertEqual(after, 9)           # as_of 之后才可见

    def test_injected_into_player_baseline(self):
        store = self._store()
        eff = EffBaseline(store)
        pb = PlayerBaseline(store, team_model=eff, k_net=0.2)
        tip = datetime(2026, 11, 20, 23, 0, tzinfo=timezone.utc)
        g = pipe.Game(game_id="e0", home="AAA", away="BBB", tipoff=tip)
        out = pb.predict(g, None, tip)
        store.close()
        self.assertIs(pb._team, eff)
        self.assertTrue(0.05 <= out.home_win_prob <= 0.95)


class TestArmStats(unittest.TestCase):
    """A/B 判定口径：概率离散度 + 累计 ROI（不看 Brier）。"""

    def test_dispersion_counts_strong_opinions(self):
        path = tmpdb("arm.sqlite")
        con = grading.analysis_db(path)
        for gid, p in (("g1", 0.10), ("g2", 0.50), ("g3", 0.90)):
            con.execute(
                "INSERT INTO predictions(game_id, as_of, machine_json, saved_at) "
                "VALUES(?,?,?,?)",
                (gid, "t", json.dumps({"baseline": {"home_win_prob": p}}), "t"))
        con.commit()
        con.close()

        st = grading.arm_stats(path)
        self.assertEqual(st["n_pred"], 3)
        self.assertAlmostEqual(st["sd"], 0.3266, places=3)   # pstdev(0.1,0.5,0.9)
        self.assertEqual(st["strong"], 2)                    # |p-0.5|>=0.25 只有 0.1/0.9
        self.assertEqual((st["lo"], st["hi"]), (0.10, 0.90))
        self.assertEqual(st["n"], 0)                         # 无下注
        self.assertEqual(st["roi"], 0.0)

    def test_missing_db_returns_none(self):
        self.assertIsNone(grading.arm_stats(tmpdb("nope.sqlite")))

    def test_margin_mae_against_results(self):
        """让分 MAE 是「评级算法」实验的作用面，必须能从库算出来。"""
        adb = tmpdb("mm.sqlite")
        ddb = tmpdb("mm_data.sqlite")
        data = Store(ddb)
        data.con.execute("INSERT INTO results(game_id, score_home, score_away) "
                         "VALUES(?,?,?)", ("g1", 110, 100))   # 实际净胜 10
        data.con.commit()
        data.close()

        con = grading.analysis_db(adb)
        con.execute("INSERT INTO predictions(game_id, as_of, machine_json, saved_at) "
                    "VALUES(?,?,?,?)",
                    ("g1", "t", json.dumps({
                        "baseline": {"home_win_prob": 0.7},
                        "prediction": {"margin_mean": 12.0,   # 预测净胜 12 → 误差 2
                                       "home_win_prob": 0.66}}), "t"))
        con.commit()
        con.close()

        with mock.patch.dict(os.environ, {"NBA_DATA_DB": ddb}):
            st = grading.arm_stats(adb)
        self.assertEqual(st["n_pred"], 1)
        self.assertEqual(st["n_margin"], 1)
        self.assertAlmostEqual(st["mae_margin"], 2.0, places=3)
        # 未结算的比赛不该进 MAE
        with mock.patch.dict(os.environ, {"NBA_DATA_DB": tmpdb("empty.sqlite")}):
            st2 = grading.arm_stats(adb)
        self.assertEqual(st2["n_margin"], 0)
        self.assertIsNone(st2["mae_margin"])


class TestCollectorAlerts(unittest.TestCase):
    """连击告警必须按「轮」计数；弹窗不得阻塞采集进程。"""

    def setUp(self):
        self.store = Store(tmpdb("al.sqlite"))

    def tearDown(self):
        self.store.close()

    def test_streak_counts_rounds_then_alerts_once(self):
        thr = alerts.THRESH["players"]
        with mock.patch.object(alerts, "_popup") as pop:
            for _ in range(thr - 1):                 # 前 thr-1 轮失败：不告警
                alerts.record(self.store, "players", 1, "CHI roster fetch failed")
            self.assertEqual(pop.call_count, 0)
            alerts.record(self.store, "players", 1, "CHI roster fetch failed")
            self.assertEqual(pop.call_count, 1)      # 达阈值：弹一次
            alerts.record(self.store, "players", 1, "CHI roster fetch failed")
            self.assertEqual(pop.call_count, 1)      # 已提示过，不重复骚扰

    def test_successful_round_clears_streak(self):
        with mock.patch.object(alerts, "_popup"):
            for _ in range(alerts.THRESH["players"]):
                alerts.record(self.store, "players", 1, "boom")
        self.assertGreaterEqual(int(self.store.meta("streak:players") or 0),
                                alerts.THRESH["players"])
        self.assertIsNone(alerts.record(self.store, "players", 0))
        self.assertEqual(int(self.store.meta("streak:players") or 0), 0)
        self.assertEqual(alerts.active(self.store), [])

    def test_one_bad_round_cannot_reach_threshold(self):
        """回归：过去按失败条目数累加，一轮 5 队失败就会误报。"""
        with mock.patch.object(alerts, "_popup") as pop:
            alerts.record(self.store, "players", 1, "CHI roster fetch failed")
            self.assertEqual(pop.call_count, 0)
            self.assertEqual(int(self.store.meta("streak:players")), 1)

    def test_popup_does_not_block(self):
        """跨平台：_popup 必须立刻返回，绝不能等用户点击。"""
        sent = []

        def fake_send(title, text):
            sent.append((title, text))
            return ["stub"]

        import time
        with mock.patch.object(alerts, "sys") as fake_sys, \
             mock.patch.object(alerts.subprocess, "Popen") as popen, \
             mock.patch("nba_data.notify.send", fake_send):
            fake_sys.platform = "linux"          # 统一走非阻塞分支
            t0 = time.perf_counter()
            alerts._popup("msg", "title")
            elapsed = time.perf_counter() - t0
        self.assertLess(elapsed, 1.0)
        self.assertEqual(popen.call_count, 0)     # 非 Windows 不该起弹窗进程
        self.assertEqual(len(sent), 1)            # 而是走通知渠道

    @unittest.skipUnless(sys.platform.startswith("win"), "Windows 专属：弹窗用独立子进程")
    def test_popup_windows_uses_detached_subprocess(self):
        with mock.patch.object(alerts.subprocess, "Popen") as popen:
            alerts._popup("msg", "title")
        self.assertEqual(popen.call_count, 1)
        args, kwargs = popen.call_args
        self.assertIn("MessageBoxW", " ".join(args[0]))


class TestRateLimitFallback(unittest.TestCase):
    """429 限速：先同模型重试 3 次，仍限速则本场改走兜底，下一场自动切回。"""

    def _client(self):
        c = pipe.LLMClient(base_url="http://127.0.0.1:9/v1", api_key="dummy",
                           retries=6)
        c.fallback_model = "deepseek/deepseek-v4-pro"
        return c

    def test_switches_only_after_three_429s(self):
        c = self._client()
        seen = []

        def fake_call(model, messages, temperature):
            seen.append(model)
            if model == "gpt-6.1-terra":
                raise pipe.LLMHTTPError(429, "rate limited")
            return '{"ok":1}'

        c._call = fake_call
        c.begin_game()
        with mock.patch("time.sleep"):
            out = c.chat("gpt-6.1-terra", [], 0.0)
        self.assertEqual(out, '{"ok":1}')
        # 主模型连续 3 次 429 后才切兜底
        self.assertEqual(seen.count("gpt-6.1-terra"), 3)
        self.assertEqual(seen.count("deepseek/deepseek-v4-pro"), 1)
        self.assertTrue(c.rate_limit_fallback_used)
        self.assertEqual(c.last_model_used, "deepseek/deepseek-v4-pro")

    def test_next_game_reverts_to_primary(self):
        c = self._client()
        seen = []
        state = {"rl": True}

        def fake_call(model, messages, temperature):
            seen.append(model)
            if model == "gpt-6.1-terra" and state["rl"]:
                raise pipe.LLMHTTPError(429, "rate limited")
            return '{"ok":1}'

        c._call = fake_call
        c.begin_game()
        with mock.patch("time.sleep"):
            c.chat("gpt-6.1-terra", [], 0.0)      # 本场：3 次后切兜底
        self.assertEqual(seen.count("gpt-6.1-terra"), 3)
        # 同一场内后续调用直接用兜底，不再碰主模型
        c.chat("gpt-6.1-terra", [], 0.0)
        self.assertEqual(seen.count("gpt-6.1-terra"), 3)

        # 下一场：限速已解除，begin_game 清场 -> 回到主模型
        state["rl"] = False
        c.begin_game()
        seen.clear()
        with mock.patch("time.sleep"):
            c.chat("gpt-6.1-terra", [], 0.0)
        self.assertEqual(seen, ["gpt-6.1-terra"])
        self.assertFalse(c.rate_limit_fallback_used)

    def test_non_429_error_does_not_switch(self):
        c = self._client()

        def fake_call(model, messages, temperature):
            raise pipe.LLMHTTPError(500, "boom")

        c._call = fake_call
        c.begin_game()
        with mock.patch("time.sleep"), self.assertRaises(pipe.LLMHTTPError):
            c.chat("gpt-6.1-terra", [], 0.0)
        self.assertEqual(c._game_switch, {})

    def test_no_switch_when_already_fallback(self):
        c = self._client()

        def fake_call(model, messages, temperature):
            raise pipe.LLMHTTPError(429, "rate limited")

        c._call = fake_call
        c.begin_game()
        with mock.patch("time.sleep"), self.assertRaises(pipe.LLMHTTPError):
            c.chat("deepseek/deepseek-v4-pro", [], 0.0)
        self.assertEqual(c._game_switch, {})


class TestProbTemp(unittest.TestCase):
    """离散度校准：默认 1.0 必须与旧行为完全一致。"""

    def _store(self):
        store = Store(tmpdb("pt.sqlite"))
        base = datetime(2026, 11, 1, tzinfo=timezone.utc)
        for i in range(10):
            gid = f"t{i}"
            t = base + timedelta(days=i)
            home, away = ("AAA", "BBB") if i % 2 == 0 else ("BBB", "AAA")
            store.con.execute(
                "INSERT INTO games(game_id, tipoff_utc, home, away, venue, status) "
                "VALUES(?,?,?,?,?,?)", (gid, utc_iso(t), home, away, "V", "final"))
            store.con.execute("INSERT INTO results(game_id, score_home, score_away, first_seen) "
                              "VALUES(?,?,?,?)", (gid, 118, 104, utc_iso(t + timedelta(hours=3))))
            store.con.commit()
        return store

    def test_default_temp_is_identity(self):
        store = self._store()
        tip = datetime(2026, 11, 20, 23, 0, tzinfo=timezone.utc)
        g = pipe.Game(game_id="t0", home="AAA", away="BBB", tipoff=tip)
        b1 = PowerRatingsBaseline(store)
        b2 = PowerRatingsBaseline(store, prob_temp=1.0)
        r1, r2 = b1.predict(g, None, tip), b2.predict(g, None, tip)
        store.close()
        self.assertEqual(r1.home_win_prob, r2.home_win_prob)
        self.assertAlmostEqual(r1.spread_mean, r2.spread_mean, places=4)

    def test_higher_temp_pushes_away_from_half(self):
        store = self._store()
        tip = datetime(2026, 11, 20, 23, 0, tzinfo=timezone.utc)
        g = pipe.Game(game_id="t0", home="AAA", away="BBB", tipoff=tip)
        lo = PowerRatingsBaseline(store, prob_temp=1.0).predict(g, None, tip)
        hi = PowerRatingsBaseline(store, prob_temp=1.8).predict(g, None, tip)
        store.close()
        self.assertGreater(lo.home_win_prob, 0.5)      # 主队更强
        self.assertGreater(hi.home_win_prob, lo.home_win_prob)
        # 让分预测本身不受温度影响
        self.assertAlmostEqual(lo.spread_mean, hi.spread_mean, places=4)

    def test_player_baseline_forwards_temp(self):
        store = self._store()
        tip = datetime(2026, 11, 20, 23, 0, tzinfo=timezone.utc)
        g = pipe.Game(game_id="t0", home="AAA", away="BBB", tipoff=tip)
        b = PlayerBaseline(store, prob_temp=1.7)
        out = b.predict(g, None, tip)
        store.close()
        self.assertEqual(b.prob_temp, 1.7)
        self.assertEqual(b._team.prob_temp, 1.7)
        self.assertLessEqual(out.home_win_prob, 0.95)


class TestTeamStats(unittest.TestCase):
    def test_parse_team_stats_reads_display_values(self):
        summary = {"boxscore": {"teams": [{
            "team": {"abbreviation": "PHI"}, "homeAway": "away",
            "statistics": [
                {"name": "fieldGoalsMade-fieldGoalsAttempted", "displayValue": "38-88"},
                {"name": "threePointFieldGoalsMade-threePointFieldGoalsAttempted",
                 "displayValue": "9-34"},
                {"name": "freeThrowsMade-freeThrowsAttempted", "displayValue": "8-11"},
                {"name": "offensiveRebounds", "displayValue": "8"},
                {"name": "defensiveRebounds", "displayValue": "27"},
                {"name": "totalRebounds", "displayValue": "35"},
                {"name": "turnovers", "displayValue": "11"},
                {"name": "blocks", "displayValue": "1"},
            ]}]}}
        rows = espn.parse_team_stats(summary)
        self.assertEqual(len(rows), 1)
        r = rows[0]
        self.assertEqual(r["team"], "PHI")
        self.assertEqual((r["fgm"], r["fga"]), (38, 88))
        self.assertEqual((r["tpm"], r["tpa"]), (9, 34))
        self.assertEqual((r["ftm"], r["fta"]), (8, 11))
        self.assertEqual((r["off_reb"], r["def_reb"], r["tot_reb"]), (8, 27, 35))
        self.assertEqual((r["turnovers"], r["blocks"]), (11, 1))

    def test_team_stats_upsert_is_idempotent(self):
        store = Store(tmpdb("ts.sqlite"))
        row = {"team": "PHI", "fgm": 38, "fga": 88, "off_reb": 8, "turnovers": 11}
        store.add_team_stats("g1", [row], "t1")
        store.add_team_stats("g1", [dict(row, off_reb=9)], "t2")
        rows = store.con.execute("SELECT COUNT(*) n FROM team_stats").fetchone()["n"]
        got = store.con.execute(
            "SELECT off_reb, fetched_at FROM team_stats").fetchone()
        store.close()
        self.assertEqual(rows, 1)
        self.assertEqual(got["off_reb"], 9)
        self.assertEqual(got["fetched_at"], "t2")

    def test_possessions_with_oreb(self):
        """POSS = FGA + 0.44*FTA - OREB + TOV（论文口径）。"""
        fga, fta, oreb, tov = 88, 11, 8, 11
        poss = fga + 0.44 * fta - oreb + tov
        self.assertAlmostEqual(poss, 95.84, places=2)


class TestInjuryReportText(unittest.TestCase):
    def test_dashboard_uses_espn_snapshot_for_upcoming_team(self):
        import json
        store = Store(tmpdb("dashboard-espn.sqlite"))
        now = datetime.now(UTC)
        store.upsert_game("dash-g", iso(now + timedelta(hours=2)), "BOS", "NYK", None, None, "pre", None)
        store.add_game_details("dash-g", iso(now - timedelta(minutes=1)), None,
                               json.dumps([{"team": "Boston Celtics", "player": "Example Player",
                                            "status": "Out", "reason": "Ankle"}]))
        result = dashboard._espn_injuries(store.con, now)
        self.assertEqual(result["BOS"][1][0]["player"], "Example Player")
        self.assertEqual(result["NYK"][1], [])
        store.close()

    def test_espn_injury_health_detects_loss_and_invalid_structure(self):
        from unittest import mock
        import collector
        summary = {"injuries": [{"team": {"displayName": "Boston Celtics"},
                    "injuries": [{"athlete": {"displayName": "Test Player"},
                                  "status": "Out"}]}]}
        self.assertEqual(collector.inspect_espn_injuries(summary)[:2], (1, 1))
        with mock.patch.object(collector.espn, "parse_injuries_fallback", return_value=[]):
            self.assertEqual(collector.inspect_espn_injuries(summary)[:2], (1, 0))
        self.assertEqual(collector.inspect_espn_injuries({})[:2], (0, 0))
        with self.assertRaises(ValueError):
            collector.inspect_espn_injuries({"injuries": [{"unknown": []}]})

    def test_espn_health_alert_recovers_only_after_nonempty_sample(self):
        from unittest import mock
        import collector
        store = Store(tmpdb("espn-health.sqlite"))
        now = datetime.now(UTC)
        store.upsert_game("gH", iso(now + timedelta(hours=2)), "BOS", "NYK", None, None, "pre", None)
        summary = {"injuries": [{"team": {"displayName": "Boston Celtics"},
                    "injuries": [{"athlete": {"displayName": "Test Player"}, "status": "Out"}]}]}
        with mock.patch.object(collector.espn, "fetch_summary", return_value=summary), \
             mock.patch.object(collector.espn, "parse_market", return_value=None), \
             mock.patch.object(collector.time, "sleep"), \
             mock.patch.object(collector.alerts, "_popup"):
            with mock.patch.object(collector.espn, "parse_injuries_fallback", return_value=[]):
                for _ in range(3):
                    collector.cmd_summaries(store)
            self.assertEqual(store.meta("streak:espn_injuries"), "3")
            with mock.patch.object(collector.espn, "fetch_summary", return_value={}):
                collector.cmd_summaries(store)
            self.assertEqual(store.meta("streak:espn_injuries"), "3")
            collector.cmd_summaries(store)
            self.assertEqual(store.meta("streak:espn_injuries"), "0")
        store.close()

    def test_espn_nested_injuries_reach_fallback_report(self):
        from nba_llm_pipeline import Game
        from nba_data.provider import StoreProvider
        from nba_data import espn
        import json
        summary = {"injuries": [{"team": {"displayName": "Boston Celtics"},
                    "injuries": [{"athlete": {"displayName": "Test Player"},
                                  "status": "Out", "details": {"type": "Ankle"}}]}]}
        parsed = espn.parse_injuries_fallback(summary)
        self.assertEqual(parsed, [{"team": "Boston Celtics", "player": "Test Player",
                                   "status": "Out", "reason": "Ankle"}])
        self.assertEqual(espn.parse_injuries_fallback({}), [])
        store = Store(tmpdb("espn-injury.sqlite"))
        tip = datetime.now(UTC) + timedelta(hours=8)
        store.add_game_details("gE", iso(tip - timedelta(hours=1)), None, json.dumps(parsed))
        text = StoreProvider(store).injury_report(
            Game(game_id="gE", home="BOS", away="NYK", tipoff=tip), tip)
        store.close()
        self.assertIn("BOS Test Player - Out (Ankle) [via ESPN]", text)

    def test_injury_report_includes_edition_header(self):
        from nba_llm_pipeline import Game
        from nba_data.provider import StoreProvider
        store = Store(tmpdb("nba.sqlite"))
        tip = datetime.now(UTC) + timedelta(hours=8)
        ed_ts = "2026-11-17T21:00:00+00:00"
        store.upsert_game("gI", iso(tip), "BOS", "NYK", None, None, "pre", None)
        store.add_injury_rows(ed_ts,
                              [{"game_date": util.in_et(tip).strftime("%Y-%m-%d"),
                                "matchup": "NYK@BOS", "team": "Boston Celtics",
                                "player": "Star A", "status": "Out",
                                "reason": "ankle"}], iso(tip))
        from nba_data.provider import StoreProvider as _SP
        text = _SP(store).injury_report(
            Game(game_id="gI", home="BOS", away="NYK", tipoff=tip),
            tip + timedelta(hours=1))
        store.close()
        self.assertIn("官方伤停报告 版本 2026-11-17T21:00", text)
        self.assertIn("北京", text)          # 版本时间换算了北京时间
        self.assertIn("Star A", text)        # 球员行保留


class TestGrading(unittest.TestCase):
    def test_outcome(self):
        self.assertEqual(grading._outcome("moneyline", "home", 100, 90, 0, 0), "win")
        self.assertEqual(grading._outcome("spread", "home", 100, 97, -3, 0), "push")
        self.assertEqual(grading._outcome("spread", "away", 100, 99, -3, 0), "win")
        self.assertEqual(grading._outcome("total", "over", 110, 110, 0, 220), "push")
        self.assertEqual(grading._outcome("total", "under", 100, 100, 0, 220), "win")

    def test_no_duplicate_bets_across_reruns(self):
        import json
        store = Store(tmpdb("nba.sqlite"))
        tip = datetime.now(UTC) - timedelta(days=1)
        store.upsert_game("g9", iso(tip), "BOS", "NYK", None, None, "post", None)
        store.upsert_result("g9", 110, 100)
        for t in (tip - timedelta(hours=20), tip - timedelta(hours=3)):
            store.add_market_quote("g9", "draftkings", iso(t), spread_line=-4.5, total_line=215.5,
                                   home_odds=1.5, away_odds=2.6)
        bet = {"market": "moneyline", "pick": "home", "odds": 1.5, "kelly_stake_frac": 0.02}
        for hours_before in (20, 3):          # 同一场被分析两次（不同 as_of）
            as_of = iso(tip - timedelta(hours=hours_before) + timedelta(minutes=1))
            grading.record_prediction("g9", as_of, json.dumps({"bets": [bet], "prediction": {}}))
        graded = grading.grade_pending(store)
        con = grading.analysis_db()
        n = con.execute("SELECT COUNT(*) FROM bet_ledger WHERE game_id='g9'").fetchone()[0]
        con.close()
        self.assertEqual(graded, 1)
        self.assertEqual(n, 1)
        self.assertEqual(grading.grade_pending(store), 0)      # 再跑一遍也不新增
        store.close()

    def test_flat_favorite_companion_bet(self):
        import json
        store = Store(tmpdb("nba.sqlite"))
        tip = datetime.now(UTC) - timedelta(days=1)
        store.upsert_game("g8", iso(tip), "BOS", "NYK", None, None, "post", None)
        store.upsert_result("g8", 110, 100)          # 主队赢 10 分
        t = tip - timedelta(hours=3)
        store.add_market_quote("g8", "draftkings", iso(t), spread_line=-4.5, total_line=215.5,
                               home_odds=1.5, away_odds=2.6)
        # 价值注押客队冷门，模型胜率却看好主队 → 应另记一笔 flat_fav 主队平注
        pred = {"bets": [{"market": "moneyline", "pick": "away", "odds": 2.6,
                          "kelly_stake_frac": 0.02}],
                "prediction": {"home_win_prob": 0.6}}
        as_of = iso(t + timedelta(minutes=1))
        grading.record_prediction("g8", as_of, json.dumps(pred))
        graded = grading.grade_pending(store)
        con = grading.analysis_db()
        rows = con.execute("SELECT strategy, pick, outcome, profit FROM bet_ledger "
                           "WHERE game_id='g8' ORDER BY strategy").fetchall()
        self.assertEqual(graded, 2)                  # 价值注 + 对照注各一笔
        self.assertEqual([(r["strategy"], r["pick"], r["outcome"]) for r in rows],
                         [("flat_fav", "home", "win"), ("value", "away", "loss")])
        self.assertAlmostEqual(rows[0]["profit"], grading.FLAT_STAKE * 0.5, places=6)
        self.assertEqual(grading.grade_pending(store), 0)      # 再跑一遍也不新增
        con.close()
        store.close()

    def test_migration_dedups_legacy_duplicates(self):
        p = tmpdb("legacy.sqlite")
        con = sqlite3.connect(p)
        con.executescript("""
            CREATE TABLE bet_ledger(
              game_id TEXT NOT NULL, as_of TEXT NOT NULL, market TEXT, pick TEXT,
              odds REAL, stake REAL, outcome TEXT, profit REAL,
              score_home REAL, score_away REAL, graded_at TEXT, mode TEXT,
              PRIMARY KEY(game_id, as_of, market, pick));
            INSERT INTO bet_ledger VALUES
              ('x', '2026-11-05T10:00:00+00:00', 'moneyline', 'home',
               1.5, 0.02, 'win', 0.01, 110, 100, 't', 'llm_adj'),
              ('x', '2026-11-05T14:00:00+00:00', 'moneyline', 'home',
               1.5, 0.02, 'win', 0.01, 110, 100, 't', 'llm_adj');
        """)
        con.commit()
        con.close()
        con = grading.analysis_db(p)                 # 打开即触发重建迁移
        rows = con.execute("SELECT as_of, strategy FROM bet_ledger").fetchall()
        con.close()
        self.assertEqual(len(rows), 1)               # 重复注只保留最早一次
        self.assertEqual(rows[0]["as_of"], "2026-11-05T10:00:00+00:00")
        self.assertEqual(rows[0]["strategy"], "value")

    def test_weekly_three_way_accuracy(self):
        import json
        store = Store(tmpdb("nba.sqlite"))
        tip = datetime.now(UTC) - timedelta(days=1)
        store.upsert_game("g7", iso(tip), "BOS", "NYK", None, None, "post", None)
        store.upsert_result("g7", 110, 100)                    # 主队赢
        t = tip - timedelta(hours=3)
        store.add_market_quote("g7", "draftkings", iso(t), spread_line=-4.5,
                               total_line=215.5, home_odds=1.5, away_odds=2.6)
        bet = {"market": "moneyline", "pick": "home", "odds": 1.5,
               "kelly_stake_frac": 0.02, "model_p": 0.6, "market_p": 0.55}
        pred = {"home_win_prob": 0.58, "p_home_cover": 0.55, "p_over": 0.5}
        as_of = iso(t + timedelta(minutes=1))
        grading.record_prediction("g7", as_of, json.dumps({"bets": [bet], "prediction": pred}))
        grading.grade_pending(store)
        text = grading.weekly_report_text()
        store.close()
        self.assertIn("三方准确率", text)
        self.assertIn("融合(当前系统)", text)
        self.assertIn("判定", text)


class TestCollector(unittest.TestCase):
    def setUp(self):
        for k in collector.STATS:
            collector.STATS[k] = 0
        collector.LAST_ERR.clear()

    def test_summary_parse_error_does_not_abort_round(self):
        store = Store(tmpdb("nba.sqlite"))
        now = datetime.now(UTC)
        for gid in ("a", "b"):
            store.upsert_game(gid, iso(now + timedelta(hours=3)), "BOS", "NYK", None, None,
                              "pre", None)
        calls = []

        def fake_summary(gid):
            calls.append(gid)
            return {"id": gid}

        def fake_market(s):
            if s["id"] == "a":
                raise ValueError("boom")
            return None

        with mock.patch.object(espn, "fetch_summary", fake_summary), \
                mock.patch.object(espn, "parse_market", fake_market), \
                mock.patch("time.sleep"):
            collector.cmd_summaries(store)
        self.assertEqual(sorted(calls), ["a", "b"])            # 第二场照常处理
        self.assertEqual(collector.STATS["summaries"], 1)      # 失败计入告警连击
        store.close()

    def test_crashing_step_is_isolated_and_reported(self):
        path = tmpdb("nba.sqlite")
        ran = []
        with mock.patch.object(collector, "cmd_games", side_effect=RuntimeError("x")), \
                mock.patch.object(collector, "cmd_results", lambda *a, **k: ran.append("results")), \
                mock.patch.object(collector, "cmd_summaries", lambda *a, **k: ran.append("summaries")), \
                mock.patch.object(collector, "cmd_injuries", lambda *a, **k: ran.append("injuries")), \
                mock.patch.object(collector, "cmd_news", lambda *a, **k: ran.append("news")), \
                mock.patch("sys.argv", ["collector.py", "all", "--db", path]):
            with self.assertRaises(SystemExit):
                collector.main()
        self.assertEqual(ran, ["results", "summaries", "injuries", "news"])   # 其余步骤照跑
        s = Store(path)
        self.assertIsNotNone(s.meta("last_collect"))                          # 心跳仍记录
        self.assertEqual(s.meta("streak:games"), "1")                         # 崩溃计入连击
        s.close()

    def test_injury_reports_not_refetched_once_ingested(self):
        store = Store(tmpdb("nba.sqlite"))
        et = datetime(2026, 11, 5, 23, 0, tzinfo=util.ET)
        row = {"game_date": "2026-11-05", "matchup": "A@B", "team": "Boston Celtics",
               "player": "X Y", "status": "Out", "reason": "knee"}
        fetches = []

        def fake_fetch(url):
            fetches.append(url)
            return b"pdf"

        with mock.patch.object(collector, "et_now", return_value=et), \
                mock.patch.object(collector.injpdf, "fetch_pdf", fake_fetch), \
                mock.patch.object(collector.injpdf, "parse_pdf", return_value=[row]):
            collector.cmd_injuries(store)
            first = len(fetches)
            collector.cmd_injuries(store)
        self.assertGreater(first, 0)
        self.assertEqual(len(fetches), first)                  # 第二轮不再重复下载
        store.close()

    def test_zero_row_pdf_counts_as_failure_and_is_retried(self):
        store = Store(tmpdb("nba.sqlite"))
        et = datetime(2026, 11, 5, 14, 0, tzinfo=util.ET)      # 只有 01_00PM 一份候选(今天)+昨天
        with mock.patch.object(collector, "et_now", return_value=et), \
                mock.patch.object(collector.injpdf, "fetch_pdf", return_value=b"pdf"), \
                mock.patch.object(collector.injpdf, "parse_pdf", return_value=[]):
            collector.cmd_injuries(store)
        self.assertGreater(collector.STATS["injuries"], 0)
        self.assertIsNone(store.meta("injok:2026-11-05_01_00PM"))
        store.close()


class TestDashboard(unittest.TestCase):
    def test_team_reports_link_both_teams_and_escape_content(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as temp:
            db = os.path.join(temp, 'nba.sqlite')
            store = Store(db)
            now = datetime.now(UTC)
            store.upsert_game('12345', iso(now + timedelta(hours=3)), 'BOS', 'ATL',
                              None, None, 'pre', None)
            store.close()
            a, b = Path(temp) / 'a', Path(temp) / 'b'
            a.mkdir(); b.mkdir()
            for directory, label in ((a, 'A'), (b, 'B')):
                (directory / 'analysis_2026-12-04.md').write_text(
                    f'## ATL @ BOS\n- 开赛（ET）：12-04 19:00｜场次 12345\n'
                    f'### 最终观点\n{label} <script>alert(1)</script>\n---\n', encoding='utf-8')
            output = dashboard.render(db, os.path.join(temp, 'out'), report_dirs=(str(a), str(b)))
            text = Path(output).read_text(encoding='utf-8')
            self.assertEqual(text.count('A 轮 · 报告日期 2026-12-04'), 2)
            self.assertEqual(text.count('B 轮 · 报告日期 2026-12-04'), 2)
            self.assertIn('&lt;script&gt;alert(1)&lt;/script&gt;', text)
            self.assertIn('暂无预测报告', text)

    def test_renders_overview_and_team_sections(self):
        db = tmpdb("nba.sqlite")
        store = Store(db)
        now = datetime.now(UTC)
        store.upsert_game("d1", iso(now - timedelta(days=1)), "BOS", "ATL",
                          None, None, "post", None)
        store.upsert_result("d1", 110, 105)                    # 客队 BOS 赢 5 分
        store.upsert_game("d2", iso(now + timedelta(days=1)), "ATL", "BOS",
                          None, None, "pre", None)
        store.add_market_quote("d2", "draftkings", iso(now), spread_line=-3.5,
                               total_line=222.5, home_odds=1.9, away_odds=1.95)
        store.add_injury_rows("2026-11-06T12:00:00+00:00",
                              [{"game_date": "2026-11-07", "matchup": "BOS@ATL",
                                "team": "Atlanta Hawks", "player": "Star X",
                                "status": "Questionable", "reason": "knee"}],
                              iso(now))
        store.add_news_items([{"published_at": iso(now), "source": "ESPN", "tier": "T2",
                               "title": "Star X tweak", "link": "http://example.com/x",
                               "team": "ATL"}], iso(now))
        store.close()
        out = os.path.join(_TMP, f"dash_{now.strftime('%H%M%S%f')}")
        path = dashboard.render(db, out)
        text = open(path, encoding="utf-8").read()
        self.assertIn("NBA 数据面板", text)
        self.assertIn("亚特兰大老鹰（ATL）", text)               # 队档案标题（中文队名）
        self.assertIn("Atlanta Hawks", text)                     # 英文全名保留为副标
        self.assertIn("Questionable", text)                     # 伤停进入档案
        self.assertIn("Star X tweak", text)                     # 新闻进入档案
        self.assertIn("110-105", text)                          # 赛果与比分
        self.assertIn("预测战绩", text)                          # 双账本区块
        self.assertIn("让 -3.5", text)                          # 未来赛程盘口（主队视角）

    def test_empty_db_renders_placeholder(self):
        empty = tmpdb("empty.sqlite")
        Store(empty).close()
        path = dashboard.render(empty, os.path.join(_TMP, "dash_empty"))
        self.assertTrue(os.path.exists(path))


if __name__ == "__main__":
    unittest.main()
