import bot


def event(id, date, **kw):
    return {"type": "wall_post_new", "object": {"id": id, "date": date, "text": "t", "post_type": "post", **kw}}


def fresh_state():
    return {"lp": None, "pending": {}, "sent": []}


def test_new_post_goes_to_pending():
    st = fresh_state()
    bot.accept_event(st, event(5, 100))
    assert "5" in st["pending"]


def test_ads_suggest_and_other_events_ignored():
    st = fresh_state()
    bot.accept_event(st, event(1, 0, marked_as_ads=1))
    bot.accept_event(st, event(2, 0, post_type="suggest"))
    bot.accept_event(st, {"type": "message_new", "object": {}})
    assert st["pending"] == {}


def test_already_sent_is_not_duplicated():
    st = fresh_state()
    st["sent"] = [5]
    bot.accept_event(st, event(5, 0))
    assert st["pending"] == {}


def test_delay_and_order(monkeypatch, tmp_path):
    monkeypatch.setattr(bot, "STATE_FILE", tmp_path / "s.json")
    sent = []
    monkeypatch.setattr(bot, "publish", lambda t, c, parsed: sent.append(parsed["text"]))
    monkeypatch.setattr(bot, "fetch_author_name", lambda tok, uid: None)
    monkeypatch.setattr(bot, "fetch_current_version", lambda tok, g, p: {**p, "text": f"v{p['id']}"})
    st = fresh_state()
    bot.accept_event(st, event(7, 900))   # свежий: прошло 100 с
    bot.accept_event(st, event(6, 100))   # старый: прошло 900 с
    bot.accept_event(st, event(5, 200))
    bot.flush_ready(st, "vk", "55", "tg", "@ch", delay=150, now=1000)
    assert sent == ["v5", "v6"]            # от старых к новым, свежий ждёт
    assert list(st["pending"]) == ["7"]
    assert st["sent"] == [5, 6]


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


def test_alias_links_become_urls():
    src = "Контакты: [#alias|vk.com/id42|vk.com/id42], [#alias|t.me/x|t.me/x] и [id1|Вася]"
    assert bot.clean_vk_text(src) == "Контакты: https://vk.com/id42, https://t.me/x и Вася"


def test_author_link_added_when_signed():
    r = bot.parse_post({"id": 1, "text": "Привет", "signer_id": 420525723}, "55")
    assert r["text"].endswith("Автор: https://vk.com/id420525723")
    assert "Автор" not in bot.parse_post({"id": 2, "text": "Привет"}, "55")["text"]


def test_truncated_alias_uses_full_url():
    src = "Заявки: [#alias|rating.chgk.info/tournament...|https://rating.chgk.info/tournaments/13848/requests]"
    assert bot.clean_vk_text(src) == "Заявки: https://rating.chgk.info/tournaments/13848/requests"


def test_author_name_before_link():
    r = bot.parse_post({"id": 1, "text": "Привет", "signer_id": 7}, "55", "Игорь Хруст")
    assert r["text"].endswith("Автор: Игорь Хруст https://vk.com/id7")
