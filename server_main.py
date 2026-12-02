"""Запуск headless-сервера мультиплеера pyengine.

Логика сервера живёт в ``pyengine.server``; этот файл оставлен тонкой
точкой входа, чтобы по-прежнему работал ``python server_main.py``.
"""

from pyengine.server import main


if __name__ == "__main__":
    raise SystemExit(main())
