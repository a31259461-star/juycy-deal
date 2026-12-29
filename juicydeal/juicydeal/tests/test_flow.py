"""Проверка всех денежных сценариев:  python -m unittest discover tests"""
import io
import os
import re
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["DATA_DIR"] = tempfile.mkdtemp()

from PIL import Image  # noqa: E402
import bot  # noqa: E402
import db  # noqa: E402
import money  # noqa: E402
from app import create_app  # noqa: E402

app = create_app()


class User:
    n = 0

    def __init__(self, name):
        User.n += 1
        self.c = app.test_client()
        self.c.environ_base["REMOTE_ADDR"] = f"10.0.0.{User.n}"
        r = self.post("/register", username=name, password="password123", agree="on")
        assert r.status_code == 302, r.data.decode()
        self.id = one("SELECT id FROM users WHERE username=?", name)

    def token(self):
        self.c.get("/rules")
        with self.c.session_transaction() as s:
            if "csrf" not in s:
                s["csrf"] = "t"
            return s["csrf"]

    def post(self, url, **data):
        data.setdefault("csrf", self.token())
        return self.c.post(url, data=data)


def one(sql, *args):
    con = db.connect()
    try:
        r = con.execute(sql, args).fetchone()
        return r[0] if r else None
    finally:
        con.close()


def balance(u):
    return one("SELECT balance FROM users WHERE id=?", u.id)


class Flow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.admin, cls.seller = User("boss"), User("seller")
        cls.buyer, cls.stranger = User("buyer"), User("stranger")
        db.connect().execute("UPDATE users SET is_admin=1 WHERE id=?", (cls.admin.id,))
        cls.admin.post("/admin/settings", payment_info="Kaspi test")
        cls.buyer.post("/wallet", action="topup", amount="10000", note="Иван 12:00")
        cls.admin.post(f"/admin/topup/{one('SELECT id FROM topups')}/yes")

    def listing(self, stock=1, price="1000"):
        buf = io.BytesIO()
        Image.new("RGB", (40, 40), "red").save(buf, "PNG")
        buf.seek(0)
        r = self.seller.post("/sell", category="perm", title="Перманент Kitsune",
                             description="Подарю в течение часа", price=price, stock=str(stock),
                             image=(buf, "a.png"))
        self.assertEqual(r.status_code, 302, r.data.decode())
        return int(r.location.rsplit("/", 1)[1])

    def order(self, lid):
        r = self.buyer.post(f"/item/{lid}/buy", price="100000", buyer_nick="Pirate")
        self.assertIn("/order/", r.location)
        return int(r.location.rsplit("/", 1)[1])

    def status(self, oid):
        return one("SELECT status FROM orders WHERE id=?", oid)

    def tearDown(self):
        # деньги не появляются и не исчезают
        held = one("SELECT COALESCE(SUM(price),0) FROM orders WHERE status IN ('paid','delivered','dispute')")
        fees = one("SELECT COALESCE(SUM(amount),0) FROM ledger WHERE user_id IS NULL")
        users = one("SELECT SUM(balance) FROM users")
        out = one("SELECT COALESCE(SUM(amount),0) FROM withdrawals WHERE status IN ('pending','paid')")
        came = one("SELECT COALESCE(SUM(amount),0) FROM topups WHERE status='approved'")
        self.assertEqual(users + held + fees + out, came)

    def test_deal_with_commission(self):
        b0, s0 = balance(self.buyer), balance(self.seller)
        oid = self.order(self.listing())
        self.assertEqual(balance(self.buyer), b0 - 100000)
        self.assertEqual(balance(self.seller), s0)  # заморожено
        self.seller.post(f"/order/{oid}/confirm")  # продавец не может подтвердить за покупателя
        self.assertEqual(self.status(oid), "paid")
        self.seller.post(f"/order/{oid}/delivered")
        self.buyer.post(f"/order/{oid}/confirm")
        self.buyer.post(f"/order/{oid}/confirm")  # второй раз не платит
        self.assertEqual(balance(self.seller), s0 + 97000)
        self.assertEqual(one("SELECT amount FROM ledger WHERE order_id=? AND user_id IS NULL", oid), 3000)
        self.buyer.post(f"/order/{oid}/review", rating="5", body="Отлично")
        self.assertEqual(one("SELECT COUNT(*) FROM reviews WHERE order_id=?", oid), 1)

    def test_cancel_returns_money_and_stock(self):
        lid = self.listing()
        b0 = balance(self.buyer)
        oid = self.order(lid)
        self.buyer.post(f"/order/{oid}/cancel")  # только продавец
        self.assertEqual(self.status(oid), "paid")
        self.seller.post(f"/order/{oid}/cancel")
        self.assertEqual(balance(self.buyer), b0)
        self.assertEqual(one("SELECT stock FROM listings WHERE id=?", lid), 1)

    def test_disputes(self):
        for winner, expected in (("buyer", "refunded"), ("seller", "completed")):
            oid = self.order(self.listing())
            self.buyer.post(f"/order/{oid}/dispute", reason="Фрукт так и не пришёл")
            self.assertEqual(self.status(oid), "dispute")
            self.seller.post(f"/order/{oid}/resolve", winner="seller", comment="хочу деньги")
            self.assertEqual(self.status(oid), "dispute")
            self.admin.post(f"/order/{oid}/resolve", winner=winner, comment="Проверил видео")
            self.assertEqual(self.status(oid), expected)

    def test_access_and_csrf(self):
        oid = self.order(self.listing())
        for url in (f"/order/{oid}", f"/order/{oid}/messages", "/admin"):
            self.assertEqual(self.stranger.c.get(url).status_code, 404, url)
        self.assertEqual(self.stranger.post(f"/order/{oid}/confirm").status_code, 404)
        self.assertEqual(self.buyer.post(f"/order/{oid}/confirm", csrf="bad").status_code, 400)
        self.buyer.post(f"/order/{oid}/message", body="<script>x</script>")
        page = self.seller.c.get(f"/order/{oid}").data.decode()
        self.assertNotIn("<script>x</script>", page)
        self.seller.post(f"/order/{oid}/cancel")

    def test_no_money_no_order_and_price_change(self):
        lid = self.listing(price="1000")
        n = one("SELECT COUNT(*) FROM orders")
        self.stranger.post(f"/item/{lid}/buy", price="100000", buyer_nick="Pirate")
        self.buyer.post(f"/item/{lid}/buy", price="50000", buyer_nick="Pirate")
        self.seller.post(f"/item/{lid}/buy", price="100000", buyer_nick="Pirate")
        self.assertEqual(one("SELECT COUNT(*) FROM orders"), n)

    def test_last_item_race(self):
        lid = self.listing()
        results = []

        def go():
            con = db.connect()
            try:
                results.append(money.buy(con, lid, self.buyer.id, 100000, "Pirate"))
            except money.DealError:
                results.append(None)
            finally:
                con.close()

        threads = [threading.Thread(target=go) for _ in range(6)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        won = [r for r in results if r]
        self.assertEqual(len(won), 1)
        self.seller.post(f"/order/{won[0]}/cancel")

    def test_withdrawals(self):
        b0 = balance(self.buyer)
        for decision, after in (("no", b0), ("yes", b0 - 50000)):
            self.buyer.post("/wallet", action="withdraw", amount="500", details="+7 700 test Ivan")
            self.assertEqual(balance(self.buyer), b0 - 50000)
            wid = one("SELECT MAX(id) FROM withdrawals")
            self.admin.post(f"/admin/withdraw/{wid}/{decision}")
            self.admin.post(f"/admin/withdraw/{wid}/{decision}")
            self.assertEqual(balance(self.buyer), after)
        self.buyer.post("/wallet", action="withdraw", amount="999999", details="+7 700 test Ivan")
        self.buyer.post("/wallet", action="withdraw", amount="-500", details="+7 700 test Ivan")
        self.assertEqual(balance(self.buyer), b0 - 50000)

    def test_pages_and_ban(self):
        lid = self.listing()
        for url in ("/", "/?cat=perm&q=KITSUNE", f"/item/{lid}", "/rules", "/orders", "/wallet",
                    "/profile", "/sell", f"/item/{lid}/edit"):
            self.assertEqual(self.seller.c.get(url).status_code, 200, url)
        self.assertEqual(self.admin.c.get("/admin").status_code, 200)
        self.assertEqual(self.stranger.c.get(f"/item/{lid}/edit").status_code, 404)
        self.admin.post(f"/admin/user/{self.stranger.id}/ban")
        self.assertEqual(self.stranger.c.get("/wallet").status_code, 302)

    def test_telegram_link(self):
        sent = []
        bot.api = lambda method, **p: sent.append(p)
        con = db.connect()
        con.execute("UPDATE users SET tg_token='abc' WHERE id=?", (self.seller.id,))
        bot.handle(con, {"message": {"chat": {"id": 7, "type": "private"}, "text": "/start abc"}})
        self.assertEqual(one("SELECT tg_chat_id FROM users WHERE id=?", self.seller.id), 7)
        money.notify(con, self.seller.id, "Тест", "/orders")
        for _ in range(20):
            bot.send_pending(con)
        self.assertTrue(any("Тест" in p["text"] for p in sent))


if __name__ == "__main__":
    unittest.main()
