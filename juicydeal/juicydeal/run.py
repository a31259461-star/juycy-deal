"""Запуск сайта и бота:  python run.py"""
import os


def load_env():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    if os.path.exists(path):
        with open(path, encoding="utf-8-sig") as f:
            for line in f:
                if "=" in line and not line.lstrip().startswith("#"):
                    k, v = line.strip().split("=", 1)
                    os.environ.setdefault(k.strip(), v.strip())


load_env()

from waitress import serve  # noqa: E402
import bot  # noqa: E402
from app import create_app  # noqa: E402

if __name__ == "__main__":
    application = create_app()
    bot.start()
    port = int(os.environ.get("PORT", "8000"))
    host = os.environ.get("HOST", "127.0.0.1")
    print(f"Juicy Deal запущен: http://127.0.0.1:{port}")
    proxy = os.environ.get("TRUSTED_PROXY")
    extra = dict(trusted_proxy=proxy, trusted_proxy_headers={"x-forwarded-for"}) if proxy else {}
    serve(application, host=host, port=port, threads=8, **extra)
