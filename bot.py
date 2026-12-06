"""Перенос новых постов из группы ВКонтакте в Телеграм-канал.

Один запуск = одна проверка группы. Запускать нужно регулярно
(GitHub Actions делает это сам, см. .github/workflows/repost.yml).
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

def vk_get_posts(token, group_id, count=20):
    r = requests.get(
        VK_API + "wall.get",
        params={
            "owner_id": -int(group_id),
            "count": count,
            "filter": "owner",  # только посты от имени группы
            "access_token": token,
            "v": VK_VERSION,
        },
        timeout=30,
    )
    data = r.json()
    if "error" in data:
        raise RuntimeError(f"Ошибка ВК: {data['error'].get('error_msg')}")
    return data["response"]["items"]


def clean_vk_text(text):
    # [id123|Имя] и [club1|Название] -> просто имя
    return re.sub(r"\[(?:id|club|public)\d+\|([^\]]+)\]", r"\1", text or "")


def best_photo_url(photo):
    sizes = photo.get("sizes") or []
    if not sizes:
        return None
    return max(sizes, key=lambda s: s.get("width", 0) * s.get("height", 0))["url"]


def parse_post(post, group_id):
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

def select_ready(posts, last_id, delay, now):
    """Новые посты (id > last_id), которым уже исполнилась задержка.
    Идём от старых к новым и останавливаемся на первом «ещё свежем»,
    чтобы сохранить порядок публикации."""
    ready = []
    for post in sorted(posts, key=lambda p: p["id"]):
        if post["id"] <= last_id:
            continue
        if post.get("marked_as_ads"):
            ready.append((post, False))  # реклама: пропускаем, но запоминаем id
            continue
        if now - post["date"] < delay:
            break
        ready.append((post, True))
    return ready


def main():
    vk_token = env("VK_TOKEN")
    group_id = env("VK_GROUP_ID").lstrip("-")
    tg_token = env("TG_BOT_TOKEN")
    channel = env("TG_CHANNEL")
    delay = int(env("DELAY_SECONDS", "150"))

    posts = vk_get_posts(vk_token, group_id)
    state = load_state()

    if "last_post_id" not in state:
        # Первый запуск: старые посты не переносим, просто запоминаем самый свежий.
        state["last_post_id"] = max((p["id"] for p in posts), default=0)
        save_state(state)
        print(f"Первый запуск. Старые посты пропущены, начинаем после поста {state['last_post_id']}.")
        return

    for post, do_send in select_ready(posts, state["last_post_id"], delay, time.time()):
        if do_send:
            publish(tg_token, channel, parse_post(post, group_id))
            print(f"Перенесён пост {post['id']}")
        # сохраняем после КАЖДОГО поста: при сбое на следующем дублей не будет
        state["last_post_id"] = post["id"]
        save_state(state)
    print("Готово.")


if __name__ == "__main__":
    main()
