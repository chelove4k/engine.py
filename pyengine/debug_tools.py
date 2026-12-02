"""Состояние отладочной мини-консоли и запуск сцены на тест.

Модуль намеренно не импортирует Arcade: буфер команд, история ввода и сборка
команды запуска проверяются обычными юнит-тестами.  Окно ``render.Game``
использует ``DebugConsole`` для ввода и отрисовки, а редактор —
``build_debug_command()`` для запуска настоящего движка подпроцессом.
"""

from __future__ import annotations

import sys
from collections import deque
from pathlib import Path


DEFAULT_MAX_LINES = 200
DEFAULT_MAX_HISTORY = 100

# Геометрия панели мини-консоли.  Храним её здесь, чтобы отрисовка и
# попадание колеса мыши в панель считались по одним и тем же числам.
CONSOLE_PANEL_MARGIN = 10.0
CONSOLE_PANEL_MIN_WIDTH = 100.0
CONSOLE_PANEL_MIN_HEIGHT = 180.0
CONSOLE_PANEL_MAX_HEIGHT = 320.0
CONSOLE_PANEL_HEIGHT_RATIO = 0.45


def console_panel_rect(width, height):
    """Возвращает ``(left, bottom, width, height)`` панели консоли."""

    width = float(width)
    height = float(height)
    panel_width = max(
        CONSOLE_PANEL_MIN_WIDTH, width - CONSOLE_PANEL_MARGIN * 2
    )
    panel_height = min(
        CONSOLE_PANEL_MAX_HEIGHT,
        max(CONSOLE_PANEL_MIN_HEIGHT, height * CONSOLE_PANEL_HEIGHT_RATIO),
    )
    return CONSOLE_PANEL_MARGIN, CONSOLE_PANEL_MARGIN, panel_width, panel_height


def point_in_rect(x, y, rect):
    """Проверяет, лежит ли точка внутри ``(left, bottom, width, height)``."""

    left, bottom, width, height = rect
    return left <= x <= left + width and bottom <= y <= bottom + height


def split_command(text):
    """Разбивает строку команды на токены с поддержкой кавычек.

    Обычный ``str.split()`` не позволяет передать путь с пробелами, а
    ``shlex`` на Windows трактует обратные слэши как escape-символы.  Здесь
    достаточно простого парсера: кавычки убираются, всё остальное остаётся
    как есть.
    """

    parts = []
    current = []
    quote = None
    for character in str(text):
        if quote is not None:
            if character == quote:
                quote = None
            else:
                current.append(character)
            continue
        if character in {'"', "'"}:
            quote = character
        elif character.isspace():
            if current:
                parts.append("".join(current))
                current = []
        else:
            current.append(character)
    if current:
        parts.append("".join(current))
    return parts


def parse_command(text):
    """Возвращает ``(команда, аргументы)``; команда приводится к нижнему регистру."""

    parts = split_command(text)
    if not parts:
        return "", []
    return parts[0].lower(), parts[1:]


class DebugConsole:
    """Буфер мини-консоли, строка ввода и история команд.

    ``open`` хранит видимость панели, ``lines`` — пары ``(вид, текст)``.
    Виды используются только для цвета: ``info``, ``command``, ``error``.
    """

    def __init__(self, max_lines=DEFAULT_MAX_LINES, max_history=DEFAULT_MAX_HISTORY):
        self.max_lines = max(1, int(max_lines))
        self.max_history = max(1, int(max_history))
        self.open = False
        self.input = ""
        self.lines = deque(maxlen=self.max_lines)
        self.history = []
        self.scroll = 0
        # Сколько строк реально помещается в панели; выставляет отрисовка.
        self.visible = 1
        self._history_index = None

    def write(self, text, kind="info"):
        """Добавляет одну или несколько строк в журнал."""

        lines = str(text).splitlines() or [""]
        for line in lines:
            self.lines.append((kind, line))

    def clear(self):
        self.lines.clear()
        self.scroll = 0

    def toggle(self):
        self.open = not self.open
        if not self.open:
            self.scroll = 0
        return self.open

    def insert(self, text):
        self.input += str(text)
        self._history_index = None

    def backspace(self):
        self.input = self.input[:-1]
        self._history_index = None

    def submit(self):
        """Фиксирует введённую строку и возвращает её для выполнения."""

        text = self.input.strip()
        self.input = ""
        self.scroll = 0
        self._history_index = None
        if not text:
            return None
        if not self.history or self.history[-1] != text:
            self.history.append(text)
            if len(self.history) > self.max_history:
                del self.history[0]
        self.write("> " + text, "command")
        return text

    def history_previous(self):
        if not self.history:
            return
        if self._history_index is None:
            self._history_index = len(self.history)
        if self._history_index > 0:
            self._history_index -= 1
            self.input = self.history[self._history_index]

    def history_next(self):
        if self._history_index is None:
            return
        if self._history_index < len(self.history) - 1:
            self._history_index += 1
            self.input = self.history[self._history_index]
        else:
            self._history_index = None
            self.input = ""

    def scroll_by(self, amount):
        """Прокручивает журнал вверх (положительное число) или вниз."""

        maximum = max(0, len(self.lines) - 1)
        self.scroll = max(0, min(maximum, self.scroll + int(amount)))

    def clamp_scroll(self, visible=None):
        """Не даёт прокрутке увести за верх журнала больше одной страницы.

        ``scroll`` измеряется в строках от конца.  Если разрешить ему дойти
        до ``len(lines) - 1``, в панели останется одна строка и верхние
        строки «съедятся».  Поэтому максимум — ``len(lines) - visible``:
        наверху всегда видна полная страница.
        """

        if visible is not None:
            self.visible = max(1, int(visible))
        maximum = max(0, len(self.lines) - max(1, self.visible))
        self.scroll = max(0, min(maximum, self.scroll))
        return maximum

    def scroll_top(self):
        """Показывает самую старую полную страницу журнала."""

        self.scroll = max(0, len(self.lines) - max(1, self.visible))

    def scroll_bottom(self):
        """Возвращает журнал к последним строкам."""

        self.scroll = 0

    def tail(self, count):
        """Возвращает ``count`` строк с учётом прокрутки, старые сверху."""

        count = max(0, int(count))
        if not count:
            return []
        # Прокрутка не должна оставлять в панели меньше одной страницы.
        self.clamp_scroll(count)
        end = len(self.lines) - self.scroll
        if end <= 0:
            return []
        start = max(0, end - count)
        return list(self.lines)[start:end]


def build_debug_command(scene_path, python_executable=None):
    """Собирает команду запуска сцены в отладочном режиме движка."""

    path = Path(scene_path)
    if not path.is_absolute():
        path = path.resolve()
    executable = str(python_executable or sys.executable)
    render_script = Path(__file__).resolve().parent.parent / "render.py"
    return [
        executable,
        str(render_script),
        "--mode", "solo",
        "--scene", str(path),
        "--debug",
        "--no-console",
    ]


def _network_int(value, label, low, high):
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        raise ValueError(f"{label}: нужно целое число") from None
    if not low <= number <= high:
        raise ValueError(f"{label}: допустимо от {low} до {high}")
    return number


def build_network_command(
    scene_path,
    mode,
    *,
    host="127.0.0.1",
    port=7777,
    player_name="player",
    max_players=8,
    python_executable=None,
):
    """Собирает команду запуска сцены в режиме ``host`` или ``join``.

    Редактор использует эту же команду, поэтому проверки порта, числа
    игроков и имени живут здесь и покрываются обычными юнит-тестами.
    """

    normalized_mode = str(mode or "").strip().lower()
    if normalized_mode not in ("host", "join"):
        raise ValueError("Режим сети: допустимо host или join")
    path = Path(scene_path)
    if not path.is_absolute():
        path = path.resolve()
    executable = str(python_executable or sys.executable)
    render_script = Path(__file__).resolve().parent.parent / "render.py"
    port = _network_int(port, "Порт", 1, 65535)
    max_players = _network_int(max_players, "Игроки", 1, 64)
    host = str(host or "").strip() or "127.0.0.1"
    name = str(player_name or "").strip() or "player"
    return [
        executable,
        str(render_script),
        "--mode", normalized_mode,
        "--scene", str(path),
        "--host", host,
        "--port", str(port),
        "--name", name,
        "--max-players", str(max_players),
        "--debug",
        "--no-console",
    ]


def format_response(kind, payload, detail=None):
    """Форматирует ответ ``Stream`` для журнала мини-консоли."""

    detail = detail or {}
    if not isinstance(payload, dict):
        return str(payload)
    if "error" in payload:
        return f"Ошибка {kind}: {payload['error']}"

    if kind == "stats":
        return (
            f"Объектов: {payload.get('objects', 0)}, "
            f"отрисовано: {payload.get('rendered', 0)}"
        )

    if kind == "clear":
        value = detail.get("value", "?")
        field = detail.get("field", "?")
        return (
            f"clear {field} {value}: удалено объектов — "
            f"{payload.get('removed', 0)}"
        )

    if kind == "scene":
        action = str(detail.get("action") or "status").lower()
        if action == "status":
            pending = " (выполняется смена)" if payload.get("pending") else ""
            return (
                f"Сцена: {payload.get('scene', '?')}, "
                f"объектов: {payload.get('objects', 0)}, "
                f"поколение: {payload.get('epoch', 0)}, "
                f"режим: {payload.get('mode', '?')}{pending}"
            )
        return (
            f"Сцена загружена: {payload.get('scene', '?')}, "
            f"объектов: {payload.get('objects', 0)}"
        )

    return str(payload)
