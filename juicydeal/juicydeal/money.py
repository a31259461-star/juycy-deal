"""Все движения денег. Суммы хранятся в тиынах (1 ₸ = 100), без дробных чисел.
Каждая операция идёт одной транзакцией: либо всё, либо ничего."""
from contextlib import contextmanager
from db import now

FEE_PERCENT = 3
OPEN = ("paid", "delivered", "dispute")


class DealError(Exception):
    """Понятная пользователю причина отказа."""


@contextmanager
def tx(con):
    con.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        con.execute("ROLLBACK")
        raise
    con.execute("COMMIT")


def fee_for(price):
    return price * FEE_PERCENT // 100


def notify(con, user_id, text, link):
    con.execute("INSERT INTO notifications(user_id,text,link,created_at) VALUES(?,?,?,?)",
                (user_id, text, link, now()))


def system_message(con, order_id, body):
    con.execute("INSERT INTO messages(order_id,user_id,body,created_at) VALUES(?,NULL,?,?)",
                (order_id, body, now()))


def _move(con, user_id, amount, kind, order_id=None, note=""):
    """user_id=None это счёт площадки (комиссия)."""
    if user_id is not None:
        cur = con.execute("UPDATE users SET balance=balance+? WHERE id=? AND balance+?>=0",
                          (amount, user_id, amount))
        if cur.rowcount != 1:
            raise DealError("Недостаточно денег на балансе")
    con.execute("INSERT INTO ledger(user_id,amount,kind,order_id,note,created_at) VALUES(?,?,?,?,?,?)",
                (user_id, amount, kind, order_id, note, now()))


def buy(con, listing_id, buyer_id, expected_price, buyer_nick):
    with tx(con):
        item = con.execute(
            "SELECT l.*, u.banned FROM listings l JOIN users u ON u.id=l.seller_id WHERE l.id=?",
            (listing_id,)).fetchone()
        if not item or item["status"] != "active" or item["banned"] or item["stock"] < 1:
            raise DealError("Товар уже недоступен")
        if item["seller_id"] == buyer_id:
            raise DealError("Нельзя купить свой товар")
        if item["price"] != expected_price:
            raise DealError("Продавец изменил цену, проверь её ещё раз")
        price = item["price"]
        order_id = con.execute(
            "INSERT INTO orders(listing_id,buyer_id,seller_id,title,price,fee,buyer_nick,status,created_at)"
            " VALUES(?,?,?,?,?,?,?,'paid',?)",
            (listing_id, buyer_id, item["seller_id"], item["title"], price, fee_for(price),
             buyer_nick, now())).lastrowid
        _move(con, buyer_id, -price, "purchase", order_id)
        con.execute("UPDATE listings SET stock=stock-1 WHERE id=?", (listing_id,))
        system_message(con, order_id, "Заказ оплачен. Деньги заморожены на площадке.")
        notify(con, item["seller_id"], f"Новый заказ №{order_id}: {item['title']}", f"/order/{order_id}")
    return order_id


def _order(con, order_id, statuses):
    o = con.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
    if not o or o["status"] not in statuses:
        raise DealError("Это действие для заказа уже недоступно")
    return o


def mark_delivered(con, order_id, user_id):
    with tx(con):
        o = _order(con, order_id, ("paid",))
        if o["seller_id"] != user_id:
            raise DealError("Это может сделать только продавец")
        con.execute("UPDATE orders SET status='delivered', delivered_at=? WHERE id=?", (now(), order_id))
        system_message(con, order_id, "Продавец сообщил, что передал товар. Покупатель, проверь и подтверди.")
        notify(con, o["buyer_id"], f"Заказ №{order_id}: продавец передал товар, проверь", f"/order/{order_id}")


def _release(con, o):
    con.execute("UPDATE orders SET status='completed', closed_at=? WHERE id=?", (now(), o["id"]))
    _move(con, o["seller_id"], o["price"] - o["fee"], "sale", o["id"])
    _move(con, None, o["fee"], "fee", o["id"])
    notify(con, o["seller_id"], f"Заказ №{o['id']} завершён, деньги на балансе", f"/order/{o['id']}")


def _refund(con, o):
    con.execute("UPDATE orders SET status='refunded', closed_at=? WHERE id=?", (now(), o["id"]))
    _move(con, o["buyer_id"], o["price"], "refund", o["id"])
    notify(con, o["buyer_id"], f"Заказ №{o['id']}: деньги вернулись на баланс", f"/order/{o['id']}")


def confirm(con, order_id, user_id):
    with tx(con):
        o = _order(con, order_id, OPEN)
        if o["buyer_id"] != user_id:
            raise DealError("Подтвердить может только покупатель")
        _release(con, o)
        system_message(con, order_id, "Покупатель подтвердил получение. Деньги переведены продавцу.")


def seller_cancel(con, order_id, user_id):
    with tx(con):
        o = _order(con, order_id, OPEN)
        if o["seller_id"] != user_id:
            raise DealError("Это может сделать только продавец")
        _refund(con, o)
        con.execute("UPDATE listings SET stock=stock+1 WHERE id=?", (o["listing_id"],))
        system_message(con, order_id, "Продавец отменил заказ. Деньги вернулись покупателю.")


def open_dispute(con, order_id, user_id, reason):
    reason = reason.strip()
    if len(reason) < 10:
        raise DealError("Опиши проблему подробнее (хотя бы 10 символов)")
    with tx(con):
        o = _order(con, order_id, ("paid", "delivered"))
        if user_id not in (o["buyer_id"], o["seller_id"]):
            raise DealError("Это не твой заказ")
        con.execute("UPDATE orders SET status='dispute', dispute_reason=? WHERE id=?",
                    (reason[:1000], order_id))
        system_message(con, order_id, "Открыт спор. Деньги заморожены до решения администрации.")
        other = o["seller_id"] if user_id == o["buyer_id"] else o["buyer_id"]
        notify(con, other, f"По заказу №{order_id} открыт спор", f"/order/{order_id}")
        for a in con.execute("SELECT id FROM users WHERE is_admin=1").fetchall():
            notify(con, a["id"], f"Новый спор по заказу №{order_id}", f"/order/{order_id}")


def resolve(con, order_id, admin_id, winner, comment):
    comment = comment.strip()
    if winner not in ("buyer", "seller"):
        raise DealError("Выбери, в чью пользу решение")
    if len(comment) < 5:
        raise DealError("Напиши причину решения")
    with tx(con):
        o = _order(con, order_id, ("dispute",))
        admin = con.execute("SELECT is_admin FROM users WHERE id=?", (admin_id,)).fetchone()
        if not admin or not admin["is_admin"]:
            raise DealError("Только для администрации")
        if admin_id in (o["buyer_id"], o["seller_id"]):
            raise DealError("Нельзя решать спор по своему заказу")
        con.execute("UPDATE orders SET resolution=? WHERE id=?", (comment[:1000], order_id))
        if winner == "buyer":
            _refund(con, o)
        else:
            _release(con, o)
        side = "покупателя" if winner == "buyer" else "продавца"
        system_message(con, order_id, f"Администрация решила спор в пользу {side}: {comment[:1000]}")


def approve_topup(con, topup_id, approve):
    with tx(con):
        t = con.execute("SELECT * FROM topups WHERE id=? AND status='pending'", (topup_id,)).fetchone()
        if not t:
            raise DealError("Заявка уже обработана")
        con.execute("UPDATE topups SET status=? WHERE id=?", ("approved" if approve else "rejected", topup_id))
        if approve:
            _move(con, t["user_id"], t["amount"], "topup")
        notify(con, t["user_id"], "Баланс пополнен" if approve else "Пополнение отклонено", "/wallet")


def request_withdrawal(con, user_id, amount, details):
    with tx(con):
        _move(con, user_id, -amount, "withdraw")
        con.execute("INSERT INTO withdrawals(user_id,amount,details,created_at) VALUES(?,?,?,?)",
                    (user_id, amount, details, now()))


def process_withdrawal(con, wid, paid):
    with tx(con):
        w = con.execute("SELECT * FROM withdrawals WHERE id=? AND status='pending'", (wid,)).fetchone()
        if not w:
            raise DealError("Заявка уже обработана")
        con.execute("UPDATE withdrawals SET status=? WHERE id=?", ("paid" if paid else "rejected", wid))
        if not paid:
            _move(con, w["user_id"], w["amount"], "withdraw_return")
        notify(con, w["user_id"], "Вывод отправлен" if paid else "Вывод отклонён, деньги на балансе", "/wallet")
