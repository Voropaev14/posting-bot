"""Перенос новых постов из группы ВКонтакте в Телеграм-канал.

Бот работает с ключом СООБЩЕСТВА через Bots Long Poll: ВК сам сообщает
о новых постах группы. Один запуск слушает события LISTEN_SECONDS секунд
и публикует посты, которым исполнилась задержка DELAY_SECONDS.
Запускать нужно регулярно (GitHub Actions делает это сам,
см. .github/workflows/repost.yml). Между запусками состояние хранится
в state.json (позиция в Long Poll и посты, ждущие своей очереди).
"""
import json
import os
import re
import sys
import time
from pathlib import Path

import requests

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:  # на сервере .env может не использоваться
    pass

VK_API = "https://api.vk.com/method/"
VK_VERSION = "5.199"
STATE_FILE = Path(os.environ.get("STATE_FILE", "state.json"))
CAPTION_LIMIT = 1024   # лимит Телеграма на подпись к фото
MESSAGE_LIMIT = 4096   # лимит Телеграма на обычное сообщение


def env(name, default=None):
    value = os.environ.get(name, default)
    if value is None or value == "":
        sys.exit(f"Не задана настройка {name}. См. README.")
    return value


# ---------- Состояние (id последнего перенесённого поста) ----------

def load_state():
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    return {}


def save_state(state):
    STATE_FILE.write_text(json.dumps(state, indent=2), encoding="utf-8")


# ---------- ВКонтакте ----------

def vk_call(method, token, **params):
    r = requests.get(
        VK_API + method,
        params={**params, "access_token": token, "v": VK_VERSION},
        timeout=30,
    )
    data = r.json()
    if "error" in data:
        raise RuntimeError(f"Ошибка ВК ({method}): {data['error'].get('error_msg')}")
    return data["response"]


def lp_get_server(token, group_id):
    resp = vk_call("groups.getLongPollServer", token, group_id=group_id)
    return {"server": resp["server"], "key": resp["key"], "ts": resp["ts"]}


def fetch_current_version(token, group_id, post):
    """Пробуем получить актуальную версию поста (вдруг его поправили).
    Если ВК не разрешает ключу группы, берём версию из события."""
    try:
        resp = vk_call("wall.getById", token, posts=f"-{group_id}_{post['id']}")
        items = resp.get("items", []) if isinstance(resp, dict) else resp
        if items:
            return items[0]
    except Exception as e:  # noqa: BLE001
        print(f"Не удалось обновить пост {post['id']} ({e}), беру версию из события.")
    return post


def _alias_to_url(match):
    # [#alias|короткий текст (может быть обрезан …)|полная ссылка]
    url = (match.group(2) or match.group(1)).strip()
    return url if re.match(r"https?://", url) else "https://" + url


def fetch_author_name(token, user_id):
    """Имя и фамилия автора из ВК. Если не получилось, вернём None (будет только ссылка)."""
    try:
        users = vk_call("users.get", token, user_ids=user_id)
        return f"{users[0]['first_name']} {users[0]['last_name']}"
    except Exception as e:  # noqa: BLE001
        print(f"Не удалось получить имя автора {user_id}: {e}")
        return None


def clean_vk_text(text):
    text = text or ""
    # Ссылки в тексте ВК приходят как [#alias|vk.com/id1|vk.com/id1] -> https://vk.com/id1
    text = re.sub(r"\[#alias\|([^|\]]*)\|([^\]]*)\]", _alias_to_url, text)
    # [id123|Имя] и [club1|Название] -> просто имя
    return re.sub(r"\[(?:id|club|public)\d+\|([^\]]+)\]", r"\1", text)


def best_photo_url(photo):
    sizes = photo.get("sizes") or []
    if not sizes:
        return None
    return max(sizes, key=lambda s: s.get("width", 0) * s.get("height", 0))["url"]


def parse_post(post, group_id, author_name=None):
    """Достаёт из поста ВК текст, фото и ссылки."""
    post_url = f"https://vk.com/wall-{group_id}_{post['id']}"
    text = clean_vk_text(post.get("text"))
    photos, links, other = [], [], False

    sources = [post] + list(post.get("copy_history") or [])
    for src in sources:
        if src is not post and src.get("text"):
            text = (text + "\n\n" if text else "") + clean_vk_text(src["text"])
        for att in src.get("attachments") or []:
            kind = att.get("type")
            if kind == "photo":
                url = best_photo_url(att["photo"])
                if url:
                    photos.append(url)
            elif kind == "link":
                links.append(att["link"]["url"])
            else:  # видео, документы, опросы и т.п. Телеграм-версия не умеет
                other = True

    for url in links:
        if url not in text:
            text += ("\n\n" if text else "") + url
    if other:
        text += ("\n\n" if text else "") + f"Продолжение в ВК: {post_url}"
    signer = post.get("signer_id")  # подпись автора («От Имени Фамилии»)
    if signer and signer > 0:
        who = f"{author_name} " if author_name else ""
        text += ("\n\n" if text else "") + f"Автор: {who}https://vk.com/id{signer}"
    return {"text": text.strip(), "photos": photos[:10]}


# ---------- Телеграм ----------

def tg_call(token, method, **payload):
    r = requests.post(
        f"https://api.telegram.org/bot{token}/{method}", json=payload, timeout=60
    )
    data = r.json()
    if not data.get("ok"):
        raise RuntimeError(f"Ошибка Телеграма ({method}): {data.get('description')}")
    return data


def send_text(token, chat, text):
    for i in range(0, len(text), MESSAGE_LIMIT):
        tg_call(token, "sendMessage", chat_id=chat, text=text[i:i + MESSAGE_LIMIT])


def publish(token, chat, parsed):
    text, photos = parsed["text"], parsed["photos"]
    if not photos:
        if text:
            send_text(token, chat, text)
        return
    # подпись к фото ограничена, длинный текст отправляем отдельным сообщением
    caption = text if len(text) <= CAPTION_LIMIT else ""
    if len(photos) == 1:
        tg_call(token, "sendPhoto", chat_id=chat, photo=photos[0], caption=caption)
    else:
        media = [{"type": "photo", "media": u} for u in photos]
        if caption:
            media[0]["caption"] = caption
        tg_call(token, "sendMediaGroup", chat_id=chat, media=media)
    if text and not caption:
        send_text(token, chat, text)


# ---------- Основная логика ----------

def accept_event(state, update):
    """Кладёт новый пост из события Long Poll в очередь ожидания."""
    if update.get("type") != "wall_post_new":
        return
    post = update["object"]
    if post.get("post_type", "post") != "post" or post.get("marked_as_ads"):
        return  # предложка, реклама и т.п. пропускаем
    pid = str(post["id"])
    if pid in state["pending"] or post["id"] in state["sent"]:
        return
    state["pending"][pid] = post


def flush_ready(state, vk_token, group_id, tg_token, channel, delay, now):
    """Публикует посты, которым уже исполнилась задержка (от старых к новым)."""
    ready = sorted(
        (p for p in state["pending"].values() if now - p["date"] >= delay),
        key=lambda p: p["id"],
    )
    for post in ready:
        fresh = fetch_current_version(vk_token, group_id, post)
        signer = fresh.get("signer_id")
        name = fetch_author_name(vk_token, signer) if signer and signer > 0 else None
        publish(tg_token, channel, parse_post(fresh, group_id, name))
        print(f"Перенесён пост {post['id']}")
        del state["pending"][str(post["id"])]
        state["sent"] = (state["sent"] + [post["id"]])[-200:]
        save_state(state)  # после КАЖДОГО поста: при сбое дублей не будет


def new_state(raw):
    return {
        "lp": raw.get("lp"),
        "pending": raw.get("pending", {}),
        "sent": raw.get("sent", []),
    }


def listen(state, vk_token, group_id, deadline, on_tick):
    """Слушает Long Poll до deadline; on_tick вызывается после каждого ответа."""
    while True:
        wait = int(min(25, deadline - time.time()))
        if wait < 1:
            return
        lp = state["lp"]
        try:
            r = requests.get(
                lp["server"],
                params={"act": "a_check", "key": lp["key"], "ts": lp["ts"], "wait": wait},
                timeout=wait + 15,
            ).json()
        except requests.RequestException as e:
            print(f"Сеть: {e}. Закончу прослушивание, продолжим в следующий раз.")
            return
        failed = r.get("failed")
        if failed == 1:      # история устарела, ВК сообщает новый ts
            lp["ts"] = r["ts"]
        elif failed == 2:    # ключ устарел, ts сохраняем
            lp["key"] = lp_get_server(vk_token, group_id)["key"]
        elif failed == 3:    # потеряно всё
            state["lp"] = lp_get_server(vk_token, group_id)
        else:
            lp["ts"] = r["ts"]
            for update in r.get("updates", []):
                accept_event(state, update)
        on_tick()


def main():
    vk_token = env("VK_TOKEN")
    group_id = env("VK_GROUP_ID").lstrip("-")
    tg_token = env("TG_BOT_TOKEN")
    channel = env("TG_CHANNEL")
    delay = int(env("DELAY_SECONDS", "150"))
    listen_seconds = int(env("LISTEN_SECONDS", "270"))

    state = new_state(load_state())
    if not state["lp"]:
        # Первый запуск: запоминаем «точку отсчёта». Старые посты не переносим.
        state["lp"] = lp_get_server(vk_token, group_id)
        save_state(state)
        print("Первый запуск: подключились к ВК, переносить будем только новые посты.")

    deadline = time.time() + listen_seconds

    def tick():
        flush_ready(state, vk_token, group_id, tg_token, channel, delay, time.time())

    try:
        tick()  # посты, оставшиеся с прошлого запуска
        listen(state, vk_token, group_id, deadline, tick)
    finally:
        save_state(state)
    print("Готово.")


if __name__ == "__main__":
    main()
