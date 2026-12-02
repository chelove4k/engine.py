"""Запуск визуального редактора сцен и префабов pyengine.

Логика редактора живёт в ``pyengine.editor``; этот файл оставлен тонкой
точкой входа, чтобы по-прежнему работал ``python editor.py``.
"""

from pyengine.editor.app import main


if __name__ == "__main__":
    raise SystemExit(main())
