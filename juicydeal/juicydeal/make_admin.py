"""Сделать пользователя админом:  python make_admin.py НИК"""
import sys
import run  # noqa: F401  (читает .env)
import db

if len(sys.argv) != 2:
    sys.exit("Использование: python make_admin.py НИК")
db.init()
cur = db.connect().execute("UPDATE users SET is_admin=1 WHERE username=?", (sys.argv[1],))
print("Готово, теперь это админ." if cur.rowcount else "Нет такого пользователя. Сначала зарегистрируйся на сайте.")
