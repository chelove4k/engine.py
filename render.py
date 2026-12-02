"""Запуск игры pyengine.

Вся логика рендерера живёт в ``pyengine.render``; этот файл оставлен
тонкой точкой входа, чтобы по-прежнему работал ``python render.py``.
"""

from pyengine.render import main


if __name__ == "__main__":
    main()
