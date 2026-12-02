"""Публичный API движка pyengine.

Пакет сохраняет прежние импорты ``from pyengine import Component`` и
``from pyengine import *``. Внутренние модули живут рядом и доступны как
``pyengine.render``, ``pyengine.stream``, ``pyengine.editor`` и т. д.
"""

from .api import *  # noqa: F401,F403
from .api import _Camera  # noqa: F401
