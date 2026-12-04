from nba_data.store import Store
from nba_data.ratings import PowerRatingsBaseline, NotEnoughData
from datetime import datetime, timezone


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
