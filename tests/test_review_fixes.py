from datetime import datetime, timedelta, timezone
import json
import os
import tempfile
from unittest import mock

from nba_data import grading
from nba_data.ratings import PowerRatingsBaseline, NotEnoughData
from nba_data.store import Store


def test_delayed_injury_and_shared_news():
    s = Store(':memory:')
    early = '2026-11-01T10:00:00+00:00'
    late = '2026-11-01T12:00:00+00:00'
    s.add_injury_rows('2026-11-01T09:00:00+00:00', [dict(game_date='2026-11-01', matchup='A@B', team='A', player='P', status='Out', reason='')], late)
    assert not s.injury_rows('2026-11-01', ('A', 'B'), early)
    assert len(s.injury_rows('2026-11-01', ('A', 'B'), late)) == 1
    article = dict(published_at=early, title='shared', link='url', team='A')
    s.add_news_items([article], early)
    s.add_news_items([dict(article, team='B')], late)
    assert not s.news_for_teams(('B','C'), early, early)
    assert len(s.news_for_teams(('B','C'), late, early)) == 1
    s.close()


def test_rating_cache_respects_minute():
    s = Store(':memory:')
    s.upsert_game('g', '2026-11-01T00:00:00+00:00', 'A', 'B', None, None, 'post', None)
    s.con.execute("INSERT INTO results VALUES(?,?,?,?,?)", ('g', 100, 90, '2026-11-02T10:30:00+00:00', '2026-11-02T10:30:00+00:00'))
    b = PowerRatingsBaseline(s)
    b._fit(datetime(2026,11,2,10,50,tzinfo=timezone.utc))
    try:
        b._fit(datetime(2026,11,2,10,10,tzinfo=timezone.utc))
    except NotEnoughData:
        pass
    else:
        raise AssertionError('未来数据被复用')
    s.close()


def test_rating_cache_same_second_hits_and_bounded():
    s = Store(':memory:')
    s.upsert_game('g', '2026-11-01T00:00:00+00:00', 'A', 'B', None, None, 'post', None)
    s.con.execute("INSERT INTO results VALUES(?,?,?,?,?)", ('g', 100, 90, '2026-11-02T10:00:00+00:00', '2026-11-02T10:00:00+00:00'))
    b = PowerRatingsBaseline(s)
    t1 = datetime(2026, 11, 2, 10, 50, 0, 111111, tzinfo=timezone.utc)
    t2 = datetime(2026, 11, 2, 10, 50, 0, 999999, tzinfo=timezone.utc)
    assert b._fit(t1) is b._fit(t2)
    for i in range(270):
        b._fit(datetime(2026, 11, 2, 11, 0, 0, tzinfo=timezone.utc) + timedelta(seconds=i))
    assert len(b._cache) <= 256
    s.close()


def test_grade_pending_flat_fav_when_no_value_bets_and_no_flip_duplicate():
    with tempfile.TemporaryDirectory() as tmp:
        store = Store(os.path.join(tmp, "nba.sqlite"))
        ana_db = os.path.join(tmp, "analysis.sqlite")
        tip = datetime(2026, 11, 10, 0, 0, tzinfo=timezone.utc)
        store.upsert_game("g_flat", tip.isoformat(), "BOS", "NYK", None, None, "post", None)
        store.upsert_result("g_flat", 112, 100)
        q_ts = (tip - timedelta(hours=3)).isoformat()
        store.add_market_quote("g_flat", "draftkings", q_ts, spread_line=-4.5, total_line=215.5,
                               home_odds=1.5, away_odds=2.6)
        orig_db = grading.analysis_db
        with mock.patch.object(grading, "analysis_db", side_effect=lambda p=ana_db: orig_db(p)):
            # 第一次无价值注，胜率偏向主队
            grading.record_prediction(
                "g_flat", (tip - timedelta(hours=2)).isoformat(),
                json.dumps({"bets": [], "prediction": {"home_win_prob": 0.55}}),
                path=ana_db,
            )
            # 第二次重跑胜率翻向客队，不应再插入第二条 flat_fav
            grading.record_prediction(
                "g_flat", (tip - timedelta(hours=1)).isoformat(),
                json.dumps({"bets": [], "prediction": {"home_win_prob": 0.45}}),
                path=ana_db,
            )
            graded = grading.grade_pending(store)
            con = orig_db(ana_db)
            rows = con.execute("SELECT strategy, pick, outcome FROM bet_ledger WHERE game_id='g_flat'").fetchall()
            con.close()
        store.close()
        assert graded == 1
        assert [(r["strategy"], r["pick"], r["outcome"]) for r in rows] == [("flat_fav", "home", "win")]
