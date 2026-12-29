"""Telegram-бот: привязка аккаунта и уведомления. Работает, если задан BOT_TOKEN."""
import json
import os
import threading
import time
import urllib.error
import urllib.request

import db

TOKEN = os.environ.get("BOT_TOKEN", "").strip()
SITE_URL = os.environ.get("SITE_URL", "http://127.0.0.1:8000").rstrip("/")


def api(method, **params):
    req = urllib.request.Request(f"https://api.telegram.org/bot{TOKEN}/{method}",
                                 data=json.dumps(params).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=40) as r:
        return json.load(r)["result"]


def handle(con, update):
    msg = update.get("message") or {}
    chat = msg.get("chat") or {}
    if chat.get("type") != "private":
        return
    parts = (msg.get("text") or "").split()
    reply = f"Juicy Deal: {SITE_URL}\nЧтобы получать уведомления, нажми «Подключить Telegram» в профиле на сайте."
    if len(parts) == 2 and parts[0] == "/start":
        user = con.execute("SELECT id, username FROM users WHERE tg_token=?", (parts[1],)).fetchone()
        if user:
            con.execute("UPDATE users SET tg_chat_id=?, tg_token=NULL WHERE id=?", (chat["id"], user["id"]))
            reply = f"Готово, {user['username']}! Буду писать о заказах и сообщениях."
    elif parts[:1] == ["/stop"]:
        con.execute("UPDATE users SET tg_chat_id=NULL WHERE tg_chat_id=?", (chat["id"],))
        reply = "Уведомления отключены."
    api("sendMessage", chat_id=chat["id"], text=reply)


def send_pending(con):
    rows = con.execute(
        "SELECT n.id, n.text, n.link, u.tg_chat_id FROM notifications n JOIN users u ON u.id=n.user_id"
        " WHERE n.tg_sent=0 ORDER BY n.id LIMIT 20").fetchall()
    for r in rows:
        if r["tg_chat_id"]:
            try:
                api("sendMessage", chat_id=r["tg_chat_id"], text=f"{r['text']}\n{SITE_URL}{r['link']}")
            except urllib.error.HTTPError as e:
                if e.code == 429 or e.code >= 500:
                    return  # повторим позже
        con.execute("UPDATE notifications SET tg_sent=1 WHERE id=?", (r["id"],))


def _loop(step, pause):
    con = db.connect()
    while True:
        try:
            step(con)
        except Exception as e:  # сеть моргнула: не роняем бота
            print("Бот:", type(e).__name__)  # без текста ошибки, чтобы не светить токен
            time.sleep(10)
        time.sleep(pause)


def start():
    if not TOKEN:
        print("BOT_TOKEN не задан: сайт работает без Telegram-бота.")
        return
    offset = [0]

    def poll(con):
        for u in api("getUpdates", offset=offset[0], timeout=25):
            offset[0] = u["update_id"] + 1
            handle(con, u)

    threading.Thread(target=_loop, args=(poll, 0), daemon=True).start()
    threading.Thread(target=_loop, args=(send_pending, 3), daemon=True).start()
