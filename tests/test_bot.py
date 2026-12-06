import bot


def P(id, date, **kw):
    return {"id": id, "date": date, "text": "t", **kw}


def test_old_posts_skipped():
    out = bot.select_ready([P(1, 0), P(2, 0)], last_id=2, delay=150, now=1000)
    assert out == []


def test_delay_respected_and_order_kept():
    posts = [P(5, 900), P(4, 100)]  # 5 свежий (100с назад), 4 старый
    out = bot.select_ready(posts, last_id=3, delay=150, now=1000)
    assert [p["id"] for p, _ in out] == [4]


def test_ads_skipped_but_remembered():
    out = bot.select_ready([P(7, 0, marked_as_ads=1)], 6, 150, 1000)
    assert out == [(P(7, 0, marked_as_ads=1), False)]


def test_parse_post():
    post = {"id": 9, "text": "Привет [id1|Вася]",
            "attachments": [
                {"type": "photo", "photo": {"sizes": [
                    {"url": "small", "width": 10, "height": 10},
                    {"url": "big", "width": 100, "height": 100}]}},
                {"type": "link", "link": {"url": "https://ex.com"}},
                {"type": "video", "video": {}}]}
    r = bot.parse_post(post, "55")
    assert r["photos"] == ["big"]
    assert "Привет Вася" in r["text"]
    assert "https://ex.com" in r["text"]
    assert "vk.com/wall-55_9" in r["text"]
