"""Совместимый реэкспорт UI-рантайма.

Оставлен для старых UI-контроллеров и документации: ``from ui_runtime
import UIView`` продолжает работать, хотя реализация теперь живёт в
``pyengine.ui_runtime``.
"""

from pyengine.ui_runtime import *  # noqa: F401,F403
from pyengine.ui_runtime import __all__  # noqa: F401
