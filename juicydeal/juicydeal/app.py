import hmac
import os
import re
import secrets
import time
from datetime import datetime, timedelta, timezone
from functools import wraps

from flask import (Flask, abort, flash, g, jsonify, redirect, render_template, request,
                   send_from_directory, session, url_for)
from PIL import Image
from werkzeug.security import check_password_hash, generate_password_hash

import db
import money
from money import DealError

CATEGORIES = {
    "fruit": ("Фрукты", "Физические фрукты, передача трейдом"),
    "perm": ("Перманенты", "Фрукты навсегда"),
    "boost": ("Буст", "Уровни, белли, фрагменты, мастери"),
    "raid": ("Рейды и пробуждение", "Помощь в рейдах, V4, боссы"),
    "account": ("Аккаунты", "Готовые прокачанные аккаунты"),
    "pass": ("Геймпассы", "Подарки: 2x Mastery, Dark Blade и другие"),
    "items": ("Мечи и предметы", "Квесты на мечи, стили боя, аксессуары"),
    "other": ("Другое", "Всё остальное по Blox Fruits"),
}
STATUSES = {"paid": "Оплачен", "delivered": "Передан, ждёт проверки", "completed": "Завершён",
            "refunded": "Возврат", "dispute": "Спор"}
KINDS = {"topup": "Пополнение", "purchase": "Покупка", "sale": "Продажа", "refund": "Возврат",
         "withdraw": "Вывод", "withdraw_return": "Возврат вывода"}
MIN_PRICE, MAX_AMOUNT = 100, 2_000_000  # тенге
SUPPORT = os.environ.get("SUPPORT_CONTACT", "")


def secret_key():
    if os.environ.get("SECRET_KEY"):
        return os.environ["SECRET_KEY"]
    os.makedirs(db.DATA_DIR, exist_ok=True)
    path = os.path.join(db.DATA_DIR, "secret.key")
    if not os.path.exists(path):
        with open(path, "w") as f:
            f.write(secrets.token_hex(32))
    with open(path) as f:
        return f.read().strip()


def create_app():
    db.init()
    app = Flask(__name__)
    app.config.update(SECRET_KEY=secret_key(), MAX_CONTENT_LENGTH=5 * 1024 * 1024,
                      SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                      SESSION_COOKIE_SECURE=os.environ.get("HTTPS") == "1",
                      PERMANENT_SESSION_LIFETIME=timedelta(days=14))
    uploads = os.path.join(db.DATA_DIR, "uploads")
    os.makedirs(uploads, exist_ok=True)
    attempts = {}

    # ---------- общее ----------
    @app.before_request
    def load():
        g.db = db.connect()
        g.user = None
        if session.get("uid"):
            u = g.db.execute("SELECT * FROM users WHERE id=?", (session["uid"],)).fetchone()
            # смена пароля или бан сразу разлогинивают
            if u and not u["banned"] and u["password_hash"][-16:] == session.get("ph"):
                g.user = u
            else:
                session.clear()
        if request.method == "POST":
            sent = request.form.get("csrf", "")
            if not session.get("csrf") or not hmac.compare_digest(sent.encode(), session["csrf"].encode()):
                abort(400, "Страница устарела, обнови её и попробуй ещё раз")

    @app.teardown_request
    def close(_):
        if "db" in g:
            g.db.close()

    @app.after_request
    def headers(r):
        r.headers["X-Content-Type-Options"] = "nosniff"
        r.headers["X-Frame-Options"] = "DENY"
        r.headers["Referrer-Policy"] = "same-origin"
        return r

    def csrf():
        if "csrf" not in session:
            session["csrf"] = secrets.token_hex(16)
        return session["csrf"]

    @app.context_processor
    def ctx():
        unread = 0
        if g.get("user"):
            unread = g.db.execute("SELECT COUNT(*) FROM notifications WHERE user_id=? AND is_read=0",
                                  (g.user["id"],)).fetchone()[0]
        return dict(me=g.get("user"), csrf=csrf, CATEGORIES=CATEGORIES, STATUSES=STATUSES,
                    KINDS=KINDS, unread=unread, FEE=money.FEE_PERCENT, SUPPORT=SUPPORT)

    @app.template_filter("tg")
    def tenge(v):
        whole, rest = divmod(abs(v), 100)
        s = f"{whole:,}".replace(",", " ") + (f",{rest:02d}" if rest else "")
        return ("−" if v < 0 else "") + s + " ₸"

    @app.template_filter("when")
    def when(s):
        tz = timezone(timedelta(hours=int(os.environ.get("TZ_HOURS", "5"))))
        return datetime.strptime(s, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).astimezone(tz).strftime("%d.%m %H:%M")

    def login_required(f):
        @wraps(f)
        def w(*a, **kw):
            if not g.user:
                flash("Сначала войди в аккаунт", "err")
                return redirect(url_for("login"))
            return f(*a, **kw)
        return w

    def admin_required(f):
        @wraps(f)
        def w(*a, **kw):
            if not g.user or not g.user["is_admin"]:
                abort(404)
            return f(*a, **kw)
        return w

    def parse_tenge(raw, low):
        raw = (raw or "").replace(" ", "")
        if not re.fullmatch(r"[0-9]{1,8}", raw) or not low <= int(raw) <= MAX_AMOUNT:
            raise DealError(f"Сумма: целое число от {low} до {MAX_AMOUNT} ₸")
        return int(raw) * 100

    def setting(key, default=""):
        r = g.db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return r["value"] if r else default

    def sign_in(u):
        session.clear()
        session.permanent = True
        session["uid"], session["ph"] = u["id"], u["password_hash"][-16:]

    def throttled(bucket, limit, seconds):
        key = (bucket, request.remote_addr)
        recent = [t for t in attempts.get(key, []) if time.time() - t < seconds]
        attempts[key] = recent + [time.time()]
        return len(recent) >= limit

    # ---------- аккаунт ----------
    @app.route("/register", methods=["GET", "POST"])
    def register():
        if request.method == "POST":
            name = request.form.get("username", "").strip()
            pw = request.form.get("password", "")
            if throttled("reg", 5, 3600):
                flash("Слишком много регистраций, попробуй позже", "err")
            elif not re.fullmatch(r"[A-Za-z0-9_]{3,20}", name):
                flash("Ник: 3–20 латинских букв, цифр или _", "err")
            elif len(pw) < 8:
                flash("Пароль: минимум 8 символов", "err")
            elif not request.form.get("agree"):
                flash("Нужно принять правила", "err")
            elif g.db.execute("SELECT 1 FROM users WHERE username=?", (name,)).fetchone():
                flash("Такой ник уже занят", "err")
            else:
                g.db.execute("INSERT OR IGNORE INTO users(username,password_hash,created_at) VALUES(?,?,?)",
                             (name, generate_password_hash(pw), db.now()))
                u = g.db.execute("SELECT * FROM users WHERE username=?", (name,)).fetchone()
                if check_password_hash(u["password_hash"], pw):
                    sign_in(u)
                    return redirect(url_for("index"))
        return render_template("auth.html", register=True)

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if request.method == "POST":
            if throttled("login", 10, 600):
                flash("Слишком много попыток, подожди 10 минут", "err")
            else:
                u = g.db.execute("SELECT * FROM users WHERE username=?",
                                 (request.form.get("username", "").strip(),)).fetchone()
                if u and not u["banned"] and check_password_hash(u["password_hash"], request.form.get("password", "")):
                    sign_in(u)
                    return redirect(url_for("index"))
                flash("Неверный ник или пароль", "err")
        return render_template("auth.html", register=False)

    @app.post("/logout")
    def logout():
        session.clear()
        return redirect(url_for("index"))

    @app.route("/profile", methods=["GET", "POST"])
    @login_required
    def profile():
        if request.method == "POST":
            action = request.form.get("action")
            if action == "nick":
                g.db.execute("UPDATE users SET roblox_nick=? WHERE id=?",
                             (request.form.get("roblox_nick", "").strip()[:30], g.user["id"]))
                flash("Сохранено", "ok")
            elif action == "password":
                if not check_password_hash(g.user["password_hash"], request.form.get("old", "")):
                    flash("Старый пароль неверный", "err")
                elif len(request.form.get("new", "")) < 8:
                    flash("Новый пароль: минимум 8 символов", "err")
                else:
                    h = generate_password_hash(request.form["new"])
                    g.db.execute("UPDATE users SET password_hash=? WHERE id=?", (h, g.user["id"]))
                    session["ph"] = h[-16:]
                    flash("Пароль изменён", "ok")
            elif action == "telegram":
                bot_name = os.environ.get("BOT_USERNAME", "").lstrip("@")
                if not bot_name or not os.environ.get("BOT_TOKEN"):
                    flash("Бот пока не настроен", "err")
                else:
                    token = secrets.token_urlsafe(24)
                    g.db.execute("UPDATE users SET tg_token=? WHERE id=?", (token, g.user["id"]))
                    return redirect(f"https://t.me/{bot_name}?start={token}")
            return redirect(url_for("profile"))
        notes = g.db.execute("SELECT * FROM notifications WHERE user_id=? ORDER BY id DESC LIMIT 30",
                             (g.user["id"],)).fetchall()
        g.db.execute("UPDATE notifications SET is_read=1 WHERE user_id=?", (g.user["id"],))
        return render_template("profile.html", notes=notes)

    # ---------- каталог ----------
    LIST_SQL = ("SELECT l.*, u.username,"
                " (SELECT AVG(rating) FROM reviews r WHERE r.seller_id=u.id) AS rating,"
                " (SELECT COUNT(*) FROM reviews r WHERE r.seller_id=u.id) AS reviews"
                " FROM listings l JOIN users u ON u.id=l.seller_id"
                " WHERE l.status='active' AND l.stock>0 AND u.banned=0")

    @app.route("/")
    def index():
        cat = request.args.get("cat", "")
        q = request.args.get("q", "").strip()[:60]
        sort = request.args.get("sort", "new")
        sql, args = LIST_SQL, []
        if cat in CATEGORIES:
            sql += " AND l.category=?"
            args.append(cat)
        order = {"cheap": "l.price", "expensive": "l.price DESC", "rating": "rating DESC, reviews DESC"}.get(sort, "l.id DESC")
        items = g.db.execute(f"{sql} ORDER BY {order}", args).fetchall()
        if q:  # SQLite не умеет без учёта регистра для кириллицы
            items = [i for i in items if q.casefold() in (i["title"] + " " + i["description"]).casefold()]
        page = max(request.args.get("page", 1, type=int), 1)
        more = len(items) > page * 24
        return render_template("index.html", items=items[(page - 1) * 24:page * 24], cat=cat, q=q,
                               sort=sort, page=page, more=more)

    @app.route("/item/<int:lid>")
    def item(lid):
        it = g.db.execute(LIST_SQL.replace("WHERE l.status='active' AND l.stock>0 AND u.banned=0", "WHERE l.id=?"),
                          (lid,)).fetchone()
        mine = it and g.user and (g.user["id"] == it["seller_id"] or g.user["is_admin"])
        if not it or (it["status"] != "active" and not mine):
            abort(404)
        reviews = g.db.execute("SELECT r.*, u.username FROM reviews r JOIN users u ON u.id=r.author_id"
                               " WHERE r.seller_id=? ORDER BY r.id DESC LIMIT 10", (it["seller_id"],)).fetchall()
        return render_template("item.html", it=it, reviews=reviews)

    @app.route("/uploads/<name>")
    def upload(name):
        return send_from_directory(uploads, name, max_age=86400)

    def save_image(file):
        if not file or not file.filename:
            return None
        try:
            img = Image.open(file.stream)
            if img.format not in ("JPEG", "PNG", "WEBP") or img.width * img.height > 40_000_000:
                raise ValueError
            img = img.convert("RGB")
            img.thumbnail((1200, 1200))
        except Exception:
            raise DealError("Фото: нужен JPG, PNG или WEBP до 5 МБ")
        name = secrets.token_hex(12) + ".jpg"
        img.save(os.path.join(uploads, name), "JPEG", quality=85)  # пересохранение убирает EXIF
        return name

    @app.route("/sell", methods=["GET", "POST"], defaults={"lid": None})
    @app.route("/item/<int:lid>/edit", methods=["GET", "POST"])
    @login_required
    def sell(lid):
        it = None
        if lid:
            it = g.db.execute("SELECT * FROM listings WHERE id=? AND seller_id=?", (lid, g.user["id"])).fetchone()
            if not it or it["status"] == "removed":
                abort(404)
        if request.method == "POST":
            try:
                title = request.form.get("title", "").strip()
                desc = request.form.get("description", "").strip()
                cat = request.form.get("category")
                stock = request.form.get("stock", "1")
                if not 5 <= len(title) <= 80:
                    raise DealError("Название: от 5 до 80 символов")
                if not 10 <= len(desc) <= 2000:
                    raise DealError("Описание: от 10 до 2000 символов")
                if cat not in CATEGORIES:
                    raise DealError("Выбери категорию")
                if not re.fullmatch(r"[0-9]{1,3}", stock) or int(stock) > 999:
                    raise DealError("Количество: от 0 до 999")
                price = parse_tenge(request.form.get("price"), MIN_PRICE)
                image = save_image(request.files.get("image"))
                if it:
                    g.db.execute("UPDATE listings SET category=?,title=?,description=?,price=?,stock=?,image=? WHERE id=?",
                                 (cat, title, desc, price, int(stock), image or it["image"], lid))
                else:
                    lid = g.db.execute(
                        "INSERT INTO listings(seller_id,category,title,description,price,stock,image,created_at)"
                        " VALUES(?,?,?,?,?,?,?,?)",
                        (g.user["id"], cat, title, desc, price, int(stock), image, db.now())).lastrowid
                return redirect(url_for("item", lid=lid))
            except DealError as e:
                flash(str(e), "err")
        return render_template("sell.html", it=it, form=request.form, min_price=MIN_PRICE)

    @app.post("/item/<int:lid>/remove")
    @login_required
    def remove(lid):
        g.db.execute("UPDATE listings SET status='removed' WHERE id=? AND (seller_id=? OR ?)",
                     (lid, g.user["id"], g.user["is_admin"]))
        flash("Товар снят с продажи", "ok")
        return redirect(url_for("orders"))

    # ---------- сделки ----------
    @app.post("/item/<int:lid>/buy")
    @login_required
    def buy(lid):
        try:
            nick = request.form.get("buyer_nick", "").strip()[:30]
            if len(nick) < 3:
                raise DealError("Укажи свой ник в Roblox")
            oid = money.buy(g.db, lid, g.user["id"], request.form.get("price", type=int), nick)
            return redirect(url_for("order", oid=oid))
        except DealError as e:
            flash(str(e), "err")
            return redirect(url_for("item", lid=lid))

    @app.route("/orders")
    @login_required
    def orders():
        uid = g.user["id"]
        def q(col):
            return g.db.execute(f"SELECT * FROM orders WHERE {col}=? ORDER BY id DESC", (uid,)).fetchall()
        mine = g.db.execute("SELECT * FROM listings WHERE seller_id=? AND status!='removed' ORDER BY id DESC",
                            (uid,)).fetchall()
        return render_template("orders.html", bought=q("buyer_id"), sold=q("seller_id"), mine=mine)

    def get_order(oid):
        o = g.db.execute("SELECT o.*, b.username AS buyer, s.username AS seller FROM orders o"
                         " JOIN users b ON b.id=o.buyer_id JOIN users s ON s.id=o.seller_id WHERE o.id=?",
                         (oid,)).fetchone()
        if not o or not (g.user["is_admin"] or g.user["id"] in (o["buyer_id"], o["seller_id"])):
            abort(404)
        return o

    def messages_after(oid, after):
        return g.db.execute("SELECT m.*, u.username, u.is_admin FROM messages m LEFT JOIN users u ON u.id=m.user_id"
                            " WHERE m.order_id=? AND m.id>? ORDER BY m.id", (oid, after)).fetchall()

    @app.route("/order/<int:oid>")
    @login_required
    def order(oid):
        o = get_order(oid)
        review = g.db.execute("SELECT * FROM reviews WHERE order_id=?", (oid,)).fetchone()
        return render_template("order.html", o=o, msgs=messages_after(oid, 0), review=review)

    @app.get("/order/<int:oid>/messages")
    @login_required
    def poll(oid):
        o = get_order(oid)
        rows = messages_after(oid, request.args.get("after", 0, type=int))
        return jsonify(status=o["status"], messages=[
            dict(id=m["id"], body=m["body"], mine=m["user_id"] == g.user["id"],
                 who="" if m["user_id"] is None else m["username"] + (" · админ" if m["is_admin"] else ""),
                 at=when(m["created_at"])) for m in rows])

    @app.post("/order/<int:oid>/<action>")
    @login_required
    def act(oid, action):
        o = get_order(oid)
        uid = g.user["id"]
        try:
            if action == "delivered":
                money.mark_delivered(g.db, oid, uid)
            elif action == "confirm":
                money.confirm(g.db, oid, uid)
                flash("Сделка завершена. Оставь отзыв!", "ok")
            elif action == "cancel":
                money.seller_cancel(g.db, oid, uid)
            elif action == "dispute":
                money.open_dispute(g.db, oid, uid, request.form.get("reason", ""))
            elif action == "resolve":
                money.resolve(g.db, oid, uid, request.form.get("winner"), request.form.get("comment", ""))
            elif action == "message":
                body = request.form.get("body", "").strip()[:1500]
                if body:
                    if throttled(f"msg{uid}", 20, 60):
                        raise DealError("Слишком часто, подожди минуту")
                    with money.tx(g.db):
                        g.db.execute("INSERT INTO messages(order_id,user_id,body,created_at) VALUES(?,?,?,?)",
                                     (oid, uid, body, db.now()))
                        for other in {o["buyer_id"], o["seller_id"]} - {uid}:
                            money.notify(g.db, other, f"Сообщение в заказе №{oid}", f"/order/{oid}")
            elif action == "review":
                rating = request.form.get("rating", type=int)
                if o["buyer_id"] != uid or o["status"] != "completed" or rating not in range(1, 6):
                    raise DealError("Отзыв можно оставить после завершённой покупки")
                g.db.execute("INSERT OR IGNORE INTO reviews(order_id,seller_id,author_id,rating,body,created_at)"
                             " VALUES(?,?,?,?,?,?)", (oid, o["seller_id"], uid, rating,
                                                      request.form.get("body", "").strip()[:600], db.now()))
                flash("Спасибо за отзыв", "ok")
            else:
                abort(404)
        except DealError as e:
            flash(str(e), "err")
        return redirect(url_for("order", oid=oid))

    # ---------- кошелёк ----------
    @app.route("/wallet", methods=["GET", "POST"])
    @login_required
    def wallet():
        uid = g.user["id"]
        if request.method == "POST":
            try:
                if request.form.get("action") == "topup":
                    amount = parse_tenge(request.form.get("amount"), MIN_PRICE)
                    note = request.form.get("note", "").strip()[:200]
                    if not setting("payment_info"):
                        raise DealError("Пополнение пока не открыто")
                    if len(note) < 4:
                        raise DealError("Укажи имя отправителя и время перевода или номер чека")
                    if g.db.execute("SELECT COUNT(*) FROM topups WHERE user_id=? AND status='pending'", (uid,)).fetchone()[0] >= 3:
                        raise DealError("Дождись проверки прошлых заявок")
                    g.db.execute("INSERT INTO topups(user_id,amount,note,created_at) VALUES(?,?,?,?)",
                                 (uid, amount, note, db.now()))
                    flash("Заявка отправлена. Баланс пополнится после проверки перевода", "ok")
                else:
                    amount = parse_tenge(request.form.get("amount"), 500)
                    details = request.form.get("details", "").strip()[:120]
                    if len(details) < 8:
                        raise DealError("Укажи номер Kaspi и имя получателя")
                    money.request_withdrawal(g.db, uid, amount, details)
                    flash("Заявка на вывод создана", "ok")
            except DealError as e:
                flash(str(e), "err")
            return redirect(url_for("wallet"))
        def rows(table):
            return g.db.execute(f"SELECT * FROM {table} WHERE user_id=? ORDER BY id DESC LIMIT 50", (uid,)).fetchall()
        frozen = g.db.execute("SELECT COALESCE(SUM(price),0) FROM orders WHERE buyer_id=? AND status IN ('paid','delivered','dispute')",
                              (uid,)).fetchone()[0]
        return render_template("wallet.html", history=rows("ledger"), topups=rows("topups"),
                               withdrawals=rows("withdrawals"), frozen=frozen,
                               payment_info=setting("payment_info"))

    @app.route("/rules")
    def rules():
        return render_template("rules.html")

    # ---------- админка ----------
    @app.route("/admin")
    @admin_required
    def admin():
        q = lambda sql: g.db.execute(sql).fetchall()
        one = lambda sql: g.db.execute(sql).fetchone()[0]
        return render_template(
            "admin.html",
            disputes=q("SELECT * FROM orders WHERE status='dispute' ORDER BY id"),
            topups=q("SELECT t.*, u.username FROM topups t JOIN users u ON u.id=t.user_id WHERE t.status='pending' ORDER BY t.id"),
            withdrawals=q("SELECT w.*, u.username FROM withdrawals w JOIN users u ON u.id=w.user_id WHERE w.status='pending' ORDER BY w.id"),
            users=q("SELECT * FROM users ORDER BY id DESC LIMIT 200"),
            revenue=one("SELECT COALESCE(SUM(amount),0) FROM ledger WHERE user_id IS NULL"),
            frozen=one("SELECT COALESCE(SUM(price),0) FROM orders WHERE status IN ('paid','delivered','dispute')"),
            balances=one("SELECT COALESCE(SUM(balance),0) FROM users"),
            payment_info=setting("payment_info"))

    @app.post("/admin/<what>/<int:key>/<decision>")
    @admin_required
    def admin_act(what, key, decision):
        try:
            if what == "topup" and decision in ("yes", "no"):
                money.approve_topup(g.db, key, decision == "yes")
            elif what == "withdraw" and decision in ("yes", "no"):
                money.process_withdrawal(g.db, key, decision == "yes")
            elif what == "user" and decision in ("ban", "unban"):
                g.db.execute("UPDATE users SET banned=? WHERE id=? AND is_admin=0", (int(decision == "ban"), key))
            else:
                abort(404)
        except DealError as e:
            flash(str(e), "err")
        return redirect(url_for("admin"))

    @app.post("/admin/settings")
    @admin_required
    def admin_settings():
        g.db.execute("INSERT INTO settings(key,value) VALUES('payment_info',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                     (request.form.get("payment_info", "").strip()[:600],))
        flash("Реквизиты сохранены", "ok")
        return redirect(url_for("admin"))

    @app.errorhandler(400)
    @app.errorhandler(404)
    @app.errorhandler(413)
    def error(e):
        if "db" not in g:  # ошибка до before_request
            return "Файл слишком большой", e.code
        text = {404: "Такой страницы нет", 413: "Файл больше 5 МБ"}.get(e.code, e.description)
        return render_template("error.html", code=e.code, text=text), e.code

    return app
