"""Визуальный редактор сцен и префабов pyengine.

Запуск::

    python editor.py access/scenes/scene1.json
    python editor.py access/prefabs/crate.json

Окно показывает мир так же, как рендерер: спрайты, слои, камеры, менеджеры
и триггер-зоны.  Слева — список объектов, справа — инспектор, сверху —
основные команды.  Правки пишутся прямо в JSON; у экземпляра префаба
меняется только override, ссылка ``prefab`` сохраняется.

Модуль зависит от Arcade, поэтому модель документа вынесена в
``model.py`` и покрыта обычными юнит-тестами.
"""

from __future__ import annotations

import argparse
import ctypes
import math
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import arcade

from ..config import PROJECT_DIR, resolve_project_path
from ..debug_tools import build_debug_command, build_network_command
from .model import (
    LIBRARY_KIND_LABELS,
    MAX_TEXT_FILE_BYTES,
    OBJECT_FORM_FIELDS,
    OBJECT_TYPES,
    PANEL_HIERARCHY,
    PANEL_INSPECTOR,
    TEXT_EXTENSIONS,
    EditorDocument,
    EditorTextBuffer,
    PanelLayout,
    build_recovery,
    clear_recovery,
    component_defaults,
    copy_library_entries,
    create_library_entry,
    default_library_name,
    delete_library_entry,
    duplicate_library_entry,
    filter_assets,
    format_component_value,
    list_library_directory,
    make_object_from_form,
    parse_component_value,
    parse_number,
    project_relative,
    read_recovery,
    recovery_document,
    recovery_file_states,
    recovery_scene_matches,
    rename_library_entry,
    resolve_library_path,
    scan_access_assets,
    write_recovery,
)
from ..scene import ENGINE_FIELDS, OBJECT_TYPE_RULES, custom_component_names

WINDOW_TITLE = "pyengine · редактор сцен"
WINDOW_WIDTH = 1500
WINDOW_HEIGHT = 900

TOOLBAR_H = 46
TOOLBAR_ROW_H = 28
TOOLBAR_ROW_GAP = 4
TOOLBAR_PADDING = 7
STATUS_H = 26
ROW_H = 23
HEADER_H = 34

MIN_ZOOM = 0.02
MAX_ZOOM = 32.0

CONTOUR_HANDLE_SIZE = 7.0
CONTOUR_HIT_RADIUS = 9.0
CONTOUR_EDGE_RADIUS = 7.0

COL_BG = (21, 25, 30)
COL_VIEW = (26, 31, 37)
COL_PANEL = (31, 37, 45)
COL_PANEL_ALT = (38, 45, 54)
COL_PANEL_HOVER = (49, 58, 70)
COL_BORDER = (54, 65, 78)
COL_TEXT = (230, 237, 243)
COL_MUTED = (137, 150, 164)
COL_DIM = (96, 107, 119)
COL_ACCENT = (4, 152, 187)
COL_ACCENT_SOFT = (53, 93, 166)
COL_SELECT = (138, 231, 238)
COL_CARET = (188, 246, 250)
COL_CONTOUR = (255, 176, 74)
COL_CONTOUR_HOVER = (255, 220, 150)
COL_ERROR = (238, 108, 108)
COL_OK = (126, 214, 160)
COL_GRID = (34, 41, 50)
COL_GRID_MAJOR = (48, 58, 70)

FONT = ("Segoe UI", "Arial")

SHORTCUTS = [
    ("ЛКМ", "выбрать объект и перетащить"),
    ("Shift + ЛКМ", "добавить объект к выделению"),
    ("ЛКМ по пустому месту", "рамка выделения"),
    ("СКМ / ПКМ", "захват и перетаскивание камеры"),
    ("Колесо", "масштаб (не при захвате камеры), в списках — прокрутка"),
    ("F", "показать всю сцену"),
    ("Стрелки", "сдвинуть на 1, Shift — на 10"),
    ("Вершины контура", "тянуть — изменить; Ctrl+клик по ребру — добавить"),
    ("Alt + клик по вершине", "удалить вершину контура"),
    ("Невыпуклый контур", "двигать можно, но внизу появится ошибка"),
    ("Delete", "удалить выделенные объекты"),
    ("Ctrl + D", "дублировать"),
    ("Ctrl + Z / Ctrl + Shift + Z", "отмена / повтор"),
    ("Ctrl + S / Ctrl + Shift + S", "сохранить / сохранить как"),
    ("F5", "сохранить и запустить тест сцены"),
    ("F6", "сохранить и запустить онлайн (хост / подключение)"),
    ("F11", "полноэкранный режим"),
    ("Ctrl + O", "открыть сцену или префаб"),
    ("Ctrl + N", "новая сцена"),
    ("Ctrl + Shift + N", "конструктор нового объекта"),
    ("Ctrl + A", "выделить всё"),
    ("L", "подписи выделения"),
    ("Клик по полю инспектора", "правка, Enter — применить"),
    ("Средний клик по полю", "сбросить override префаба"),
    ("Строка параметра компонента", "форма параметров; СКМ — умолчание"),
    ("Строка «Объекты»", "перетащить на другую — сделать дочерней"),
    ("Библиотека внизу", "файлы проекта: двойной клик — открыть"),
    ("Клик по текстовому файлу", "открыть его текст в инспекторе"),
    ("Ctrl + S в тексте", "сохранить файл, Esc — закрыть вкладку"),
    ("Ctrl + − / Ctrl + +", "уменьшить / увеличить шрифт текста"),
    ("Ctrl + 0 в тексте", "вернуть шрифт по умолчанию"),
    ("Ctrl + Space в тексте", "автодополнение (заготовка)"),
    ("ПКМ в библиотеке", "создать скрипт, компонент, сцену, префаб или папку"),
    ("Перетаскивание файлов", "бросьте файлы в библиотеку, чтобы скопировать"),
    ("Верхний край библиотеки", "перетащить, чтобы изменить высоту"),
    ("Край панели", "перетащить, чтобы изменить ширину"),
    ("Заголовок панели", "перетащить — открепить панель в отдельное окно"),
    ("Кнопка в заголовке", "открепить в отдельное окно / вернуть в док"),
    ("Крестик окна панели", "вернуть панель в док"),
    ("Выход без сохранения", "правки восстановятся при следующем запуске"),
    ("F1 / ?", "эта справка"),
]

OBJECT_TYPE_LABELS = {
    "static_object": "Статический",
    "dynamic_object": "Динамический",
    "background_object": "Фон",
    "camera": "Камера",
    "manager": "Менеджер",
    "trigger_object": "Триггер",
}

CONSTRUCTOR_FIELD_LABELS = {
    "name": "Имя",
    "class": "Класс",
    "x": "X",
    "y": "Y",
    "layer": "Слой",
    "sprite": "Спрайт",
    "scripts": "Скрипты",
}

CONSTRUCTOR_W = 620
CONSTRUCTOR_H = 640

ASSET_PICKER_W = 760
ASSET_PICKER_H = 600
GALLERY_W = 1040
GALLERY_H = 700
GALLERY_TILE_W = 196
GALLERY_TILE_H = 154
GALLERY_GAP = 12

LIBRARY_MIN_H = 124
LIBRARY_DEFAULT_H = 232
LIBRARY_HEADER_H = 34
LIBRARY_TILE_W = 150
LIBRARY_TILE_H = 70
LIBRARY_GAP = 8
LIBRARY_PAD = 10
LIBRARY_RESIZE_TOLERANCE = 4
LIBRARY_DOUBLE_CLICK = 0.45
LIBRARY_DRAG_KINDS = frozenset({"prefab", "scene"})
LIBRARY_DRAG_THRESHOLD = 4

# Текстовый редактор в инспекторе.  Consolas — моноширинный шрифт, поэтому
# ширина символа измеряется через arcade.Text: константа «на глаз» давала
# заметный сдвиг каретки на длинных строках.  Жирный вариант и размер 11
# выбраны, чтобы код выглядел плотнее и не вытягивался в высоту.
EDITOR_FONT = "Consolas"
EDITOR_FONT_BOLD = True
EDITOR_FONT_SIZE = 11
EDITOR_FONT_SIZE_MIN = 9
EDITOR_FONT_SIZE_MAX = 24
EDITOR_LINE_HEIGHT_RATIO = 1.42
EDITOR_GUTTER_W = 42
EDITOR_HEADER_H = 46

LIBRARY_CREATE_DIRS = {
    "script": ("access", "scripts"),
    "component": ("access", "components"),
    "scene": ("access", "scenes"),
    "prefab": ("access", "prefabs"),
}

LIBRARY_ICON_COLORS = {
    "folder": (205, 168, 92),
    "script": (92, 158, 220),
    "component": (158, 122, 220),
    "scene": (92, 190, 150),
    "prefab": (220, 150, 92),
    "image": (220, 112, 160),
    "json": (158, 178, 198),
    "file": (140, 150, 160),
}

LIBRARY_ICON_LABELS = {
    "folder": "DIR",
    "script": "PY",
    "component": "CMP",
    "scene": "SCN",
    "prefab": "PRF",
    "image": "IMG",
    "json": "{}",
    "file": "·",
}


def _is_no_sprite(path) -> bool:
    return path is None or (
        isinstance(path, str) and path.strip().casefold() == "none"
    )


def _clamp(value, low, high):
    return max(low, min(high, value))


def _fmt(value) -> str:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    if abs(number - round(number)) < 1e-9:
        return str(int(round(number)))
    return f"{number:.3f}".rstrip("0").rstrip(".")


class PanelWindow(arcade.Window):
    """Отдельное окно ОС с откреплённой панелью редактора.

    Панель рисуется теми же методами, что и в главном окне: виртуальный
    прямоугольник из ``PanelLayout`` просто сдвигается камерой так, чтобы
    его левый нижний угол попал в начало клиентской области окна.  Поэтому
    попадания мыши, прокрутка и текстовый редактор работают без второй
    реализации интерфейса.
    """

    def __init__(self, editor, name, width, height, x, y):
        title = f"{editor.doc.title} — {editor._panel_name(name)}"
        super().__init__(
            max(180, int(width)),
            max(160, int(height)),
            title,
            resizable=True,
            antialiasing=False,
        )
        self.editor = editor
        self.panel_name = name
        self._closing = False
        self._mouse = (0.0, 0.0)
        self._texts = {}
        self._window_drag = None
        try:
            self.set_minimum_size(180, 160)
        except AttributeError:
            pass
        try:
            self.set_location(int(x), int(y))
        except Exception:
            pass

    # -- координаты -------------------------------------------------------

    @staticmethod
    def _screen_cursor():
        """Курсор в экранных координатах (начало — левый верхний угол).

        Штатный ``get_location``/события мыши дают координаты внутри окна,
        а они меняются, пока само окно едет под курсором, — от этого окно
        дёргается.  Экранная позиция курсора от положения окна не зависит.
        """

        try:
            from pyglet.window import win32 as win32_window
        except Exception:
            return None
        try:
            point = win32_window.POINT(0, 0)
            if not win32_window._user32.GetCursorPos(ctypes.byref(point)):
                return None
            return int(point.x), int(point.y)
        except Exception:
            return None

    def _virtual(self, x, y):
        left, bottom, _right, _top = self.editor.panels.rect(
            self.panel_name
        )
        return left + x, bottom + y

    def _sync_rect(self):
        """Подгоняет виртуальный прямоугольник под размер окна."""

        editor = self.editor
        left, bottom, right, top = editor.panels.rect(self.panel_name)
        width = right - left
        height = top - bottom
        if (
            abs(width - self.width) > 0.5
            or abs(height - self.height) > 0.5
        ):
            editor.panels.set_float_rect(
                self.panel_name, left, bottom, self.width, self.height
            )

    # -- отрисовка --------------------------------------------------------

    def on_draw(self):
        editor = self.editor
        # Arcade хранит активное окно глобально; без этого draw-функции
        # берут ресурсы контекста главного окна и падают в отдельном окне.
        arcade.set_window(self)
        self.clear(color=COL_BG)
        self._sync_rect()
        left, bottom, _right, _top = editor.panels.rect(self.panel_name)
        camera = arcade.Camera2D(
            viewport=arcade.LBWH(0, 0, self.width, self.height),
            position=(left + self.width / 2, bottom + self.height / 2),
            window=self,
        )
        camera.use()

        # Тексты кэшируются отдельно: шрифтовые атласы привязаны к контексту
        # окна, и объекты из главного окна нельзя рисовать здесь.
        previous_texts = editor._texts
        previous_mouse = editor._mouse
        editor._texts = self._texts
        editor._mouse = (left + self._mouse[0], bottom + self._mouse[1])
        try:
            editor._draw_floating_frame(
                editor.panels.rect(self.panel_name)
            )
            editor._draw_panel(
                self.panel_name, editor.panels.rect(self.panel_name)
            )
        finally:
            editor._texts = previous_texts
            editor._mouse = previous_mouse

        title = f"{editor.doc.title} — {editor._panel_name(self.panel_name)}"
        try:
            self.set_caption(title)
        except Exception:
            pass

    # -- мышь -------------------------------------------------------------

    def on_mouse_motion(self, x, y, dx, dy):
        self._mouse = (x, y)

    def on_mouse_enter(self, x, y):
        self._mouse = (x, y)

    def on_mouse_leave(self, x, y):
        self._mouse = (-1e9, -1e9)

    def on_mouse_press(self, x, y, button, modifiers):
        self._mouse = (x, y)
        editor = self.editor
        vx, vy = self._virtual(x, y)
        previous_mouse = editor._mouse
        editor._mouse = (vx, vy)
        try:
            if (
                button == arcade.MOUSE_BUTTON_LEFT
                and editor._panel_button_hit(self.panel_name, vx, vy)
            ):
                editor._toggle_panel_dock(self.panel_name)
                return
            if (
                button == arcade.MOUSE_BUTTON_LEFT
                and editor._in_panel_title(self.panel_name, vx, vy)
            ):
                try:
                    location = self.get_location()
                except Exception:
                    location = (0, 0)
                self._window_drag = {
                    "cursor": self._screen_cursor(),
                    "start": (x, y),
                    "location": location,
                }
                return
            if self.panel_name == PANEL_HIERARCHY:
                if button == arcade.MOUSE_BUTTON_LEFT:
                    editor._hierarchy_press(vx, vy, modifiers)
            else:
                editor._inspector_press(vx, vy, button, modifiers)
        finally:
            editor._mouse = previous_mouse

    def on_mouse_drag(self, x, y, dx, dy, buttons, modifiers):
        self._mouse = (x, y)
        if self._window_drag is not None:
            drag = self._window_drag
            win_x, win_y = drag["location"]
            cursor = self._screen_cursor()
            start_cursor = drag.get("cursor")
            try:
                if cursor is not None and start_cursor is not None:
                    # Обе точки в экранных координатах, поэтому смещение
                    # не зависит от того, куда уже уехало окно.
                    self.set_location(
                        int(win_x + cursor[0] - start_cursor[0]),
                        int(win_y + cursor[1] - start_cursor[1]),
                    )
                else:
                    # Резерв для платформ без GetCursorPos: локальные
                    # координаты мыши.  Экранная ось Y смотрит вниз.
                    start_x, start_y = drag["start"]
                    self.set_location(
                        int(win_x + x - start_x),
                        int(win_y - (y - start_y)),
                    )
            except Exception:
                self._window_drag = None
            return
        editor = self.editor
        vx, vy = self._virtual(x, y)
        previous_mouse = editor._mouse
        editor._mouse = (vx, vy)
        try:
            editor.on_mouse_drag(vx, vy, dx, dy, buttons, modifiers)
        finally:
            editor._mouse = previous_mouse

    def on_mouse_release(self, x, y, button, modifiers):
        self._window_drag = None
        editor = self.editor
        vx, vy = self._virtual(x, y)
        previous_mouse = editor._mouse
        editor._mouse = (vx, vy)
        try:
            editor.on_mouse_release(vx, vy, button, modifiers)
        finally:
            editor._mouse = previous_mouse

    def on_mouse_scroll(self, x, y, scroll_x, scroll_y):
        editor = self.editor
        if self.panel_name == PANEL_HIERARCHY:
            editor._hier_scroll = max(
                0, editor._hier_scroll - int(scroll_y)
            )
            return
        if editor._file_editor is not None:
            editor._file_editor_scroll(scroll_y)

    # -- клавиатура -------------------------------------------------------

    def on_text(self, text):
        self.editor.on_text(text)

    def on_key_press(self, key, modifiers):
        self.editor.on_key_press(key, modifiers)

    def on_key_release(self, key, modifiers):
        self.editor.on_key_release(key, modifiers)

    # -- закрытие ---------------------------------------------------------

    def on_close(self):
        if not self._closing:
            self._closing = True
            try:
                self.editor._panel_window_closed(self.panel_name, self)
            except Exception:
                pass
        super().on_close()


class SceneEditor(arcade.Window):
    def __init__(self, scene_path=None, *, recover=True):
        super().__init__(
            WINDOW_WIDTH,
            WINDOW_HEIGHT,
            WINDOW_TITLE,
            resizable=True,
            update_rate=1 / 60,
            antialiasing=False,
        )
        self._enable_file_drops()
        try:
            self.set_minimum_size(1024, 640)
        except AttributeError:
            pass
        self.set_location(60, 40)
        self._fullscreen = False
        self._windowed_size = (WINDOW_WIDTH, WINDOW_HEIGHT)
        try:
            self._windowed_location = tuple(self.get_location())
        except Exception:
            self._windowed_location = (60, 40)
        self._toolbar_h = TOOLBAR_H
        self._help_scroll = 0
        self._online = None
        self._online_buttons = []
        self._online_replace = False
        self._process_label = "Тест"

        self.doc = (
            EditorDocument.load(scene_path)
            if scene_path
            else EditorDocument.new()
        )

        self.cam_x = 0.0
        self.cam_y = 0.0
        self.cam_zoom = 1.0
        self._make_cameras()

        self._library_height = int(LIBRARY_DEFAULT_H)
        self.panels = PanelLayout(
            self.width,
            self.height,
            margin_top=TOOLBAR_H,
            margin_bottom=STATUS_H + self._library_height,
        )

        self._texts: dict = {}
        self._textures: dict = {}
        self._fallback = arcade.make_soft_square_texture(
            64, (255, 0, 255, 255), center_alpha=255, outer_alpha=255
        )

        self._revision = -1
        self._structure_revision = -1
        self._dirty_indices: set[int] = set()
        self._sprites: list = []
        self._sprite_by_index: dict = {}
        self._placeholder_by_index: dict = {}
        self._sprite_layers: dict = {}
        self._placeholders: list = []
        self._hier_rows: list = []
        self._hier_scroll = 0
        self._hier_drag = None
        self._hier_drop = None
        self._insp_rows: list = []
        self._buttons: list = []
        self._mouse = (0.0, 0.0)
        self._drag = None
        self._vertex_drag = None
        self._pan = None
        self._box = None
        self._panel_drag = None
        self._panel_windows: dict[str, PanelWindow] = {}
        self._resize = None
        self._edit = None
        self._prompt = None
        self._picker = None
        self._asset_picker = None
        self._gallery = None
        self._constructor = None
        self._component_form = None
        self._help = False
        self._ctrl_down = False
        self._force_save = False
        self._show_labels = True
        self._window_title = None
        self._screenshot_path = None
        self._exit_after_draw = False
        self._self_test = False
        self._self_test_running = False
        self._self_test_result = None
        self._test_process = None

        self._library_dir = self._default_library_dir()
        self._library_entries: list[dict] = []
        self._library_tiles: list[tuple] = []
        self._library_breadcrumbs: list[tuple] = []
        self._library_scroll = 0
        self._library_selected = None
        self._library_context = None
        self._library_resize = None
        self._library_drag = None
        self._library_last_click = (0.0, None)

        # Текстовая вкладка инспектора.  Буферы кэшируются по пути: если
        # переключиться на объект и вернуться к файлу, несохранённый текст
        # останется на месте.
        self._file_editor = None
        self._file_editors: dict[Path, dict] = {}
        self._file_editor_layout = None
        self._file_editor_clipboard = ""
        self._file_editor_selecting = False
        self._file_editor_buttons = []
        self._file_editor_font_size = EDITOR_FONT_SIZE
        self._editor_metrics: dict[int, float] = {}

        self._recover_enabled = bool(recover)
        self._recovery_last = 0.0
        self._recovery_loaded = False
        self._recovered_camera = False

        self._status_text = ""
        self._status_color = COL_MUTED
        self._status_until = 0.0
        self._library_refresh()

        if self._recover_enabled:
            self._restore_recovery()

        self._rebuild_view_objects()
        self._revision = self.doc.revision
        self._structure_revision = self.doc.structural_revision
        if not self._recovered_camera:
            self.fit_view()
        if self._recovery_loaded:
            self.set_status(
                "Восстановлена несохранённая сессия. "
                "Ctrl+S сохранит её в файл.",
                ok=True,
                seconds=10.0,
            )
        else:
            self.set_status(
                f"Открыт {self.doc.title}. F1 — справка.", seconds=6.0
            )

    # -- служебное --------------------------------------------------------

    def _enable_file_drops(self):
        """Разрешает Windows бросать файлы в окно редактора."""

        self._file_drops = True
        hwnd = getattr(self, "_hwnd", None)
        if hwnd is None:
            return
        try:
            from pyglet.window import win32 as win32_window

            win32_window._shell32.DragAcceptFiles(hwnd, True)
            constants = win32_window.constants
            if getattr(constants, "WINDOWS_7_OR_GREATER", False):
                for name in (
                    "WM_DROPFILES", "WM_COPYDATA", "WM_COPYGLOBALDATA",
                ):
                    message = getattr(constants, name, None)
                    if message is None:
                        continue
                    win32_window._user32.ChangeWindowMessageFilterEx(
                        hwnd, message, constants.MSGFLT_ALLOW, None
                    )
        except Exception:
            # Не на Windows или изменился внутренний API pyglet:
            # остальные возможности редактора должны работать.
            pass

    def _make_cameras(self):
        width, height = self.get_size()
        self.world_camera = arcade.Camera2D(
            position=(self.cam_x, self.cam_y), zoom=self.cam_zoom
        )
        self.gui_camera = arcade.Camera2D(
            viewport=arcade.LBWH(0, 0, width, height),
            position=(width / 2, height / 2),
        )

    def _toolbar_layout(self):
        """Раскладывает кнопки по строкам, чтобы они не вылезали за окно."""

        hier_width = (
            self.panels.width_of(PANEL_HIERARCHY)
            if hasattr(self, "panels") else 250.0
        )
        available = max(140.0, self.width - hier_width - 20.0)
        rows = []
        current = []
        used = 0.0
        for label, action, enabled in self._toolbar_items():
            button_width = max(58, int(len(label) * 7.4) + 20)
            spec = (label, action, enabled, button_width)
            gap = 6.0 if current else 0.0
            if current and used + gap + button_width > available:
                rows.append(current)
                current = [spec]
                used = button_width
            else:
                current.append(spec)
                used += gap + button_width
        if current:
            rows.append(current)
        if len(rows) <= 1:
            height = TOOLBAR_H
        else:
            height = (
                TOOLBAR_PADDING * 2
                + len(rows) * TOOLBAR_ROW_H
                + (len(rows) - 1) * TOOLBAR_ROW_GAP
            )
        return height, rows

    def _sync_toolbar_height(self):
        if not hasattr(self, "doc") or not hasattr(self, "panels"):
            return
        height, _rows = self._toolbar_layout()
        if height != self._toolbar_h:
            self._toolbar_h = height
            self.panels.margin_top = height

    def action_fullscreen(self):
        """Переключает полноэкранный режим и возвращает прежний размер окна."""

        try:
            if self._fullscreen:
                self.set_fullscreen(False)
                self.set_size(*self._windowed_size)
                self.set_location(*self._windowed_location)
                self._fullscreen = False
            else:
                self._windowed_size = tuple(self.get_size())
                try:
                    self._windowed_location = tuple(self.get_location())
                except Exception:
                    pass
                self.set_fullscreen(True)
                self._fullscreen = True
        except Exception as error:
            self.set_status(f"Полный экран: {error}", error=True, seconds=8.0)

    def set_status(self, text, *, error=False, ok=False, seconds=4.0):
        self._status_text = text
        self._status_color = COL_ERROR if error else (COL_OK if ok else COL_MUTED)
        self._status_until = time.monotonic() + seconds

    def text(
        self,
        value,
        x,
        y,
        color=COL_TEXT,
        size=13,
        anchor_x="left",
        anchor_y="top",
        bold=False,
        font_name=FONT,
    ):
        key = (
            value, round(x, 1), round(y, 1), color, size, anchor_x,
            anchor_y, bold, font_name,
        )
        cached = self._texts.get(key)
        if cached is None:
            if len(self._texts) > 800:
                self._texts.clear()
            cached = arcade.Text(
                value,
                x,
                y,
                color=color,
                font_size=size,
                font_name=font_name,
                anchor_x=anchor_x,
                anchor_y=anchor_y,
                bold=bold,
            )
            self._texts[key] = cached
        cached.draw()

    def _truncate(self, value, max_pixels, size=13):
        value = str(value)
        if len(value) * size * 0.56 <= max_pixels:
            return value
        limit = max(1, int(max_pixels / (size * 0.56)))
        return value[: max(0, limit - 1)] + "…"

    # -- координаты -------------------------------------------------------

    def screen_to_world(self, x, y):
        return (
            self.cam_x + (x - self.width / 2) / self.cam_zoom,
            self.cam_y + (y - self.height / 2) / self.cam_zoom,
        )

    def world_to_screen(self, x, y):
        return (
            self.width / 2 + (x - self.cam_x) * self.cam_zoom,
            self.height / 2 + (y - self.cam_y) * self.cam_zoom,
        )

    def viewport_rect(self):
        return self.panels.viewport_rect()

    def in_viewport(self, x, y):
        left, bottom, right, top = self.viewport_rect()
        return left <= x <= right and bottom <= y <= top

    def visible_world_rect(self):
        left, bottom, right, top = self.viewport_rect()
        x0, y0 = self.screen_to_world(left, bottom)
        x1, y1 = self.screen_to_world(right, top)
        return (x0, y0, x1, y1)

    def fit_view(self):
        boxes = []
        for index in range(self.doc.object_count()):
            box = self.doc.bounds(index)
            if box is not None:
                boxes.append(box)
        for sprite in self._sprites:
            boxes.append(
                (sprite.left, sprite.bottom, sprite.right, sprite.top)
            )
        if not boxes:
            self.cam_x, self.cam_y, self.cam_zoom = 0.0, 0.0, 1.0
            return
        left = min(box[0] for box in boxes)
        bottom = min(box[1] for box in boxes)
        right = max(box[2] for box in boxes)
        top = max(box[3] for box in boxes)
        width = max(right - left, 64.0)
        height = max(top - bottom, 64.0)
        view_left, view_bottom, view_right, view_top = self.viewport_rect()
        zoom = min(
            (view_right - view_left) / width,
            (view_top - view_bottom) / height,
        ) * 0.82
        self.cam_zoom = _clamp(zoom, MIN_ZOOM, 16.0)
        center_x = (left + right) / 2
        center_y = (bottom + top) / 2
        viewport_cx = (view_left + view_right) / 2
        viewport_cy = (view_bottom + view_top) / 2
        self.cam_x = center_x - (viewport_cx - self.width / 2) / self.cam_zoom
        self.cam_y = center_y - (viewport_cy - self.height / 2) / self.cam_zoom

    # -- документ ---------------------------------------------------------

    def _open_document(self, document, message=None):
        self.doc = document
        self._revision = document.revision
        self._structure_revision = document.structural_revision
        self._dirty_indices.clear()
        self._hier_scroll = 0
        self._edit = None
        self._file_editor = None
        self._file_editor_layout = None
        self._file_editor_selecting = False
        self._component_form = None
        self._drag = None
        self._box = None
        self._rebuild_view_objects()
        self.fit_view()
        self.set_status(message or f"Открыт {document.title}", ok=True)

    def _clamp_selection(self):
        limit = self.doc.object_count()
        self.doc.selection = [
            index for index in self.doc.selection if 0 <= index < limit
        ]

    def _sync(self):
        if self._structure_revision != self.doc.structural_revision:
            self._structure_revision = self.doc.structural_revision
            self._revision = self.doc.revision
            self._dirty_indices.clear()
            self._clamp_selection()
            self._rebuild_view_objects()
            return
        if self._revision != self.doc.revision:
            self._revision = self.doc.revision
        if self._dirty_indices:
            for index in sorted(self._dirty_indices):
                self._refresh_index(index)
            self._dirty_indices.clear()

    # -- восстановление сессии --------------------------------------------

    def _restore_recovery(self) -> bool:
        """Поднимает снимок, если он относится к открываемой сцене."""

        try:
            payload = read_recovery()
        except Exception:
            return False
        if payload is None or not recovery_scene_matches(
            payload, self.doc.path
        ):
            return False
        scene_dirty = bool((payload.get("scene") or {}).get("dirty", True))
        if scene_dirty:
            try:
                self.doc = recovery_document(payload)
            except Exception:
                return False

        self._file_editors = recovery_file_states(payload)
        self._file_editor = None
        active = payload.get("active_file")
        if active:
            try:
                active_path = resolve_project_path(active)
            except (OSError, ValueError):
                active_path = None
            if active_path is not None:
                self._file_editor = self._file_editors.get(active_path)
        self._file_editor_layout = None
        self._file_editor_selecting = False
        self._file_editor_buttons = []

        camera = payload.get("camera")
        if isinstance(camera, dict):
            try:
                self.cam_x = float(camera["x"])
                self.cam_y = float(camera["y"])
                self.cam_zoom = _clamp(
                    float(camera["zoom"]), MIN_ZOOM, MAX_ZOOM
                )
                self._recovered_camera = True
            except (KeyError, TypeError, ValueError):
                pass

        self._recovery_loaded = True
        self._recovery_last = time.monotonic()
        return True

    def _dirty_file_states(self) -> list[dict]:
        return [
            state
            for state in self._file_editors.values()
            if state["buffer"].text != state.get("saved")
        ]

    def _save_recovery(self) -> None:
        """Пишет снимок несохранённых правок в пользовательский кэш."""

        if not self._recover_enabled:
            return
        try:
            files = self._dirty_file_states()
            if not self.doc.dirty and not files:
                existing = read_recovery()
                if existing is not None and recovery_scene_matches(
                    existing, self.doc.path
                ):
                    clear_recovery()
                self._recovery_last = time.monotonic()
                return
            active_file = None
            if self._file_editor is not None and self._file_editor_dirty():
                active_file = self._file_editor["path"]
            payload = build_recovery(
                self.doc,
                files=files,
                active_file=active_file,
                camera={
                    "x": self.cam_x,
                    "y": self.cam_y,
                    "zoom": self.cam_zoom,
                },
            )
            write_recovery(payload)
            self._recovery_last = time.monotonic()
        except Exception as error:
            # Восстановление не должно мешать закрытию или работе редактора.
            print(f"editor: не удалось сохранить сессию: {error}")

    def _maybe_save_recovery(self) -> None:
        if not self._recover_enabled:
            return
        if not self.doc.dirty and not self._dirty_file_states():
            return
        if time.monotonic() - self._recovery_last < 4.0:
            return
        self._save_recovery()

    # -- отдельные окна панелей -------------------------------------------

    def _open_panel_window(self, name) -> bool:
        """Создаёт окно ОС для откреплённой панели."""

        if (
            self._self_test
            or self._self_test_running
            or name in self._panel_windows
        ):
            return name in self._panel_windows
        if self.panels.is_docked(name):
            return False
        rect = self.panels.rect(name)
        width = max(180, int(rect[2] - rect[0]))
        height = max(160, int(rect[3] - rect[1]))
        try:
            main_x, main_y = self.get_location()
        except Exception:
            main_x, main_y = 60, 40
        offset = 90 if name == PANEL_HIERARCHY else 40
        try:
            window = PanelWindow(
                self, name, width, height, main_x + offset, main_y + 70
            )
        except Exception as error:
            print(f"editor: не удалось открыть окно панели: {error}")
            return False
        self._panel_windows[name] = window
        return True

    def _close_panel_window(self, name) -> None:
        window = self._panel_windows.pop(name, None)
        if window is None:
            return
        window._closing = True
        try:
            window.close()
        except Exception:
            pass

    def _toggle_panel_dock(self, name) -> None:
        if self.panels.is_docked(name):
            self.panels.detach(name)
            if self._open_panel_window(name):
                self.set_status(
                    f"Панель «{self._panel_name(name)}» откреплена "
                    "в отдельное окно",
                    ok=True,
                )
            else:
                self.set_status(
                    f"Панель «{self._panel_name(name)}» откреплена",
                    ok=True,
                )
            return
        self.panels.dock(name)
        self._close_panel_window(name)
        self.set_status(
            f"Панель «{self._panel_name(name)}» вернулась в док",
            ok=True,
        )

    def _panel_window_closed(self, name, window) -> None:
        if self._panel_windows.get(name) is not window:
            return
        self._panel_windows.pop(name, None)
        if self.panels.is_floating(name):
            self.panels.dock(name)
            self.set_status(
                f"Панель «{self._panel_name(name)}» вернулась в док",
                ok=True,
            )

    def _build_index(self, index):
        """Возвращает ``("sprite", sprite)`` или ``("placeholder", tuple)``."""

        try:
            view = self.doc.view(index)
        except Exception:
            return ("placeholder", (index, "error", None, None))

        visual = view.get("visual")
        if isinstance(visual, dict):
            position = visual.get("position") or [0, 0]
            if not _is_no_sprite(visual.get("sprite")):
                texture = self._texture(visual.get("sprite"))
                if texture is not None:
                    sprite = arcade.Sprite(
                        path_or_texture=texture,
                        scale=float(visual.get("scale", 1) or 1),
                        angle=float(visual.get("rotation", 0) or 0),
                    )
                    try:
                        sprite.center_x = float(position[0])
                        sprite.center_y = float(position[1])
                    except (TypeError, ValueError):
                        sprite.center_x = 0.0
                        sprite.center_y = 0.0
                    alpha = _clamp(float(visual.get("alpha", 1) or 0), 0.0, 1.0)
                    sprite.alpha = int(alpha * 255)
                    return ("sprite", sprite, float(visual.get("layer", 0) or 0))
            return (
                "placeholder",
                (index, "visual", self.doc.geometry(index), position),
            )

        if isinstance(view.get("trigger"), dict):
            return (
                "placeholder",
                (index, "trigger", self.doc.geometry(index), self.doc.position(index)),
            )
        if isinstance(view.get("scripting"), dict):
            return (
                "placeholder",
                (index, "manager", None, self.doc.position(index)),
            )
        return ("placeholder", (index, "empty", None, None))

    def _rebuild_view_objects(self):
        self._sprite_by_index = {}
        self._sprite_layers = {}
        self._placeholder_by_index = {}
        for index in range(self.doc.object_count()):
            self._apply_built(index, self._build_index(index))
        self._resort_sprites()

    def _apply_built(self, index, built):
        if built[0] == "sprite":
            self._sprite_by_index[index] = built[1]
            self._sprite_layers[index] = built[2]
        else:
            self._placeholder_by_index[index] = built[1]

    def _refresh_index(self, index):
        self._sprite_by_index.pop(index, None)
        self._sprite_layers.pop(index, None)
        self._placeholder_by_index.pop(index, None)
        self._apply_built(index, self._build_index(index))
        self._resort_sprites()

    def _resort_sprites(self):
        self._sprites = [
            self._sprite_by_index[index]
            for index in sorted(
                self._sprite_by_index,
                key=lambda index: (self._sprite_layers.get(index, 0.0), index),
            )
        ]

    def _move_sprite(self, index, x, y):
        sprite = self._sprite_by_index.get(index)
        if sprite is not None:
            sprite.center_x = float(x)
            sprite.center_y = float(y)

    def _hit_test(self, x, y):
        """Верхний объект под точкой: спрайт или геометрия сцены."""

        best = None
        best_key = None
        for index, sprite in self._sprite_by_index.items():
            if (sprite.left <= x <= sprite.right
                    and sprite.bottom <= y <= sprite.top):
                key = (self._sprite_layers.get(index, 0.0), index)
                if best_key is None or key > best_key:
                    best, best_key = index, key
        fallback = self.doc.hit_test(x, y)
        if fallback is not None:
            key = (self.doc.layer(fallback), fallback)
            if best_key is None or key > best_key:
                best, best_key = fallback, key
        return best

    def _texture(self, path):
        try:
            resolved = str(resolve_project_path(path))
        except Exception:
            return self._fallback
        if resolved in self._textures:
            return self._textures[resolved]
        try:
            texture = arcade.load_texture(resolved)
        except Exception:
            texture = self._fallback
        self._textures[resolved] = texture
        return texture

    # -- отрисовка --------------------------------------------------------

    def on_draw(self):
        arcade.set_window(self)
        self._sync()
        self._sync_toolbar_height()
        self.clear(color=COL_BG)
        self._draw_world()
        self.gui_camera.use()
        self._draw_chrome()
        self._draw_toolbar()
        for name in self.panels.docked_panels():
            self._draw_panel(name, self._panel_rect(name))
        self._draw_panel_resizers()
        self._draw_labels()
        self._draw_asset_library()
        if self._library_drag is not None:
            self._draw_library_drag_ghost()
        for name in self.panels.floating_panels():
            if name in self._panel_windows:
                continue
            rect = self._panel_rect(name)
            self._draw_floating_frame(rect)
            self._draw_panel(name, rect)
        self._draw_status()
        if self._library_context is not None:
            self._draw_library_context()
        if self._picker is not None:
            self._draw_picker()
        if self._help:
            self._draw_help()
        if self._prompt is not None:
            self._draw_prompt()
        if self._constructor is not None:
            self._draw_constructor()
        if self._component_form is not None:
            self._draw_component_form()
        if self._asset_picker is not None:
            self._draw_asset_picker()
        if self._gallery is not None:
            self._draw_gallery()
        if self._online is not None:
            self._draw_online()

        if self._screenshot_path is not None:
            image = arcade.get_image()
            image.save(self._screenshot_path)
            print(f"editor: снимок сохранён в {self._screenshot_path}")
            self._screenshot_path = None
        if self._self_test:
            self._self_test = False
            self._self_test_running = True
            try:
                self._self_test_result = _run_self_test(self)
            finally:
                self._self_test_running = False
            arcade.exit()
        if self._exit_after_draw:
            self._exit_after_draw = False
            arcade.exit()

    def on_resize(self, width, height):
        super().on_resize(width, height)
        if hasattr(self, "_texts"):
            self._texts.clear()
            self._make_cameras()
        panels = getattr(self, "panels", None)
        if panels is not None:
            panels.resize(width, height)
            self._sync_toolbar_height()
        if hasattr(self, "_library_height"):
            toolbar_h = getattr(self, "_toolbar_h", TOOLBAR_H)
            maximum = max(
                LIBRARY_MIN_H, height - toolbar_h - STATUS_H - 180
            )
            self._library_height = int(
                _clamp(self._library_height, LIBRARY_MIN_H, maximum)
            )
            if panels is not None:
                panels.margin_bottom = STATUS_H + self._library_height
            self._library_clamp_scroll()

    def _draw_world(self):
        self.world_camera.position = (self.cam_x, self.cam_y)
        self.world_camera.zoom = self.cam_zoom
        self.world_camera.use()

        self._draw_grid()
        for sprite in self._sprites:
            arcade.draw_sprite(sprite, alpha=sprite.alpha)
        self._draw_placeholders()
        self._draw_selection()

    def _draw_grid(self):
        left, bottom, right, top = self.visible_world_rect()
        step = 64.0
        while step * self.cam_zoom < 26:
            step *= 2
        while step * self.cam_zoom > 220:
            step /= 2

        if (right - left) / step < 400:
            x = math.floor(left / step) * step
            while x <= right:
                color = COL_GRID_MAJOR if abs(x) < 1e-9 else COL_GRID
                arcade.draw_line(x, bottom, x, top, color, 1)
                x += step
        if (top - bottom) / step < 400:
            y = math.floor(bottom / step) * step
            while y <= top:
                color = COL_GRID_MAJOR if abs(y) < 1e-9 else COL_GRID
                arcade.draw_line(left, y, right, y, color, 1)
                y += step

    def _draw_placeholders(self):
        for index, kind, polygon, position in self._placeholder_by_index.values():
            if kind == "trigger" and polygon:
                arcade.draw_polygon_filled(polygon, (*COL_ACCENT, 36))
                arcade.draw_polygon_outline(polygon, COL_ACCENT, 1.5)
                if position is not None:
                    arcade.draw_circle_filled(position[0], position[1], 3, COL_ACCENT)
            elif kind == "manager" and position is not None:
                x, y = position
                arcade.draw_polygon_filled(
                    [(x, y + 9), (x + 9, y), (x, y - 9), (x - 9, y)],
                    COL_ACCENT_SOFT,
                )
            elif kind == "visual" and position is not None:
                try:
                    half = 16.0
                    polygon = polygon or [
                        (position[0] - half, position[1] - half),
                        (position[0] + half, position[1] - half),
                        (position[0] + half, position[1] + half),
                        (position[0] - half, position[1] + half),
                    ]
                    arcade.draw_polygon_outline(polygon, COL_DIM, 1)
                except (TypeError, ValueError):
                    pass
            elif kind == "error" and position is None:
                continue

    def _draw_selection(self):
        for index in self.doc.selection:
            sprite = self._sprite_by_index.get(index)
            if sprite is not None:
                arcade.draw_lbwh_rectangle_outline(
                    sprite.left, sprite.bottom, sprite.width, sprite.height,
                    COL_SELECT, 2,
                )
            polygon = self.doc.geometry(index)
            if polygon:
                arcade.draw_polygon_outline(polygon, COL_CONTOUR, 1.5)
            position = self.doc.position(index)
            if position is not None:
                x, y = position
                arcade.draw_circle_filled(x, y, 4, COL_SELECT)
                arcade.draw_line(x - 10, y, x + 10, y, COL_SELECT, 1)
                arcade.draw_line(x, y - 10, x, y + 10, COL_SELECT, 1)

        if len(self.doc.selection) == 1:
            self._draw_contour_handles(self.doc.selection[0])

        if self._box is not None:
            x0, y0, x1, y1 = self._box
            arcade.draw_lbwh_rectangle_outline(
                min(x0, x1), min(y0, y1),
                abs(x1 - x0), abs(y1 - y0),
                COL_SELECT, 1,
            )

    def _single_selection(self):
        return self.doc.selection[0] if len(self.doc.selection) == 1 else None

    def _draw_contour_handles(self, index):
        polygon = self.doc.geometry(index)
        if not polygon:
            return
        size = CONTOUR_HANDLE_SIZE / self.cam_zoom
        hovered = self._contour_vertex_at(
            *self.screen_to_world(*self._mouse)
        )
        for vertex, (x, y) in enumerate(polygon):
            color = COL_CONTOUR_HOVER if vertex == hovered else COL_CONTOUR
            arcade.draw_lbwh_rectangle_filled(
                x - size / 2, y - size / 2, size, size, color
            )
            arcade.draw_lbwh_rectangle_outline(
                x - size / 2, y - size / 2, size, size,
                (22, 27, 33), 1,
            )

    def _contour_vertex_at(self, x, y):
        index = self._single_selection()
        if index is None:
            return None
        polygon = self.doc.geometry(index)
        if not polygon:
            return None
        limit = (CONTOUR_HIT_RADIUS / self.cam_zoom) ** 2
        best = None
        best_distance = None
        for vertex, (point_x, point_y) in enumerate(polygon):
            distance = (point_x - x) ** 2 + (point_y - y) ** 2
            if distance > limit:
                continue
            if best_distance is None or distance < best_distance:
                best, best_distance = vertex, distance
        return best

    def _contour_edge_at(self, x, y):
        index = self._single_selection()
        if index is None:
            return None
        polygon = self.doc.geometry(index)
        if not polygon:
            return None
        limit = (CONTOUR_EDGE_RADIUS / self.cam_zoom) ** 2
        best = None
        best_distance = None
        for edge, (start_x, start_y) in enumerate(polygon):
            end_x, end_y = polygon[(edge + 1) % len(polygon)]
            delta_x, delta_y = end_x - start_x, end_y - start_y
            length_sq = delta_x * delta_x + delta_y * delta_y
            if length_sq <= 1e-12:
                continue
            ratio = (
                (x - start_x) * delta_x + (y - start_y) * delta_y
            ) / length_sq
            if ratio < 0.0 or ratio > 1.0:
                continue
            point_x = start_x + delta_x * ratio
            point_y = start_y + delta_y * ratio
            distance = (point_x - x) ** 2 + (point_y - y) ** 2
            if distance > limit:
                continue
            if best_distance is None or distance < best_distance:
                best = (edge, point_x, point_y)
                best_distance = distance
        return best

    def _begin_vertex_drag(self, index, vertex):
        polygon = self.doc.geometry(index)
        if not polygon or not 0 <= vertex < len(polygon):
            return
        self._vertex_drag = {
            "index": index,
            "vertex": vertex,
            "snapshot": False,
        }
        self.set_status(
            "Тяните вершину контура; Ctrl+клик по ребру добавляет точку",
            seconds=2.5,
        )

    def _drag_contour_vertex(self, x, y):
        drag = self._vertex_drag
        if drag is None:
            return
        index = drag["index"]
        local = self.doc.world_to_local(index, x, y)
        if local is None:
            return
        try:
            # Первая правка создаёт точку отмены; ошибка структуры не
            # должна оставлять пустой шаг в истории. Невыпуклая форма
            # разрешена и просто подсвечивается в строке состояния.
            self.doc.set_polygon_vertex(
                index,
                drag["vertex"],
                local[0],
                local[1],
                snapshot=not drag["snapshot"],
            )
        except (ValueError, IndexError) as error:
            self.set_status(f"Контур: {error}", error=True, seconds=1.5)
            return
        drag["snapshot"] = True
        self._dirty_indices.add(index)

    def _insert_contour_vertex(self, index, edge, x, y):
        local = self.doc.world_to_local(index, x, y)
        if local is None:
            return
        try:
            self.doc.insert_polygon_vertex(
                index, edge, local[0], local[1]
            )
        except (ValueError, IndexError) as error:
            self.set_status(f"Контур: {error}", error=True)
            return
        self._dirty_indices.add(index)
        self.set_status("Вершина добавлена", ok=True, seconds=2.0)

    def _delete_contour_vertex(self, index, vertex):
        try:
            removed = self.doc.delete_polygon_vertex(index, vertex)
        except (ValueError, IndexError) as error:
            self.set_status(f"Контур: {error}", error=True)
            return
        if not removed:
            return
        self._dirty_indices.add(index)
        self.set_status("Вершина удалена", ok=True, seconds=2.0)

    def _draw_chrome(self):
        width, height = self.width, self.height
        toolbar_h = getattr(self, "_toolbar_h", TOOLBAR_H)
        panel_bottom = STATUS_H
        panel_top = height - toolbar_h

        arcade.draw_lbwh_rectangle_filled(0, panel_top, width, toolbar_h, COL_PANEL)
        arcade.draw_line(0, panel_top, width, panel_top, COL_BORDER, 1)

        for name in self.panels.docked_panels():
            left, bottom, right, top = self._panel_rect(name)
            arcade.draw_lbwh_rectangle_filled(
                left, bottom, right - left, top - bottom, COL_PANEL
            )
            border_x = right if left <= 0 else left
            arcade.draw_line(border_x, bottom, border_x, top, COL_BORDER, 1)

        arcade.draw_lbwh_rectangle_filled(0, 0, width, STATUS_H, COL_PANEL)
        arcade.draw_line(0, STATUS_H, width, STATUS_H, COL_BORDER, 1)

    # -- панели -----------------------------------------------------------

    def _toolbar_items(self):
        has_selection = bool(self.doc.selection)
        return [
            ("Новая", self.action_new, True),
            ("Открыть", self.action_open, True),
            ("Сохранить", self.action_save, True),
            ("Тест", self.action_test, self.doc.is_scene),
            ("Онлайн", self.action_online, self.doc.is_scene),
            ("Экран", self.action_fullscreen, True),
            ("Создать", self.action_add_object, self.doc.is_scene),
            (
                "В префаб",
                self.action_create_prefab,
                self.doc.is_scene and len(self.doc.selection) == 1,
            ),
            ("Дубль", self.action_duplicate, self.doc.is_scene and has_selection),
            ("Удалить", self.action_delete, self.doc.is_scene and has_selection),
            ("Отмена", self.action_undo, bool(self.doc.undo_stack)),
            ("Повтор", self.action_redo, bool(self.doc.redo_stack)),
            ("Проверить", self.action_validate, True),
            ("?", self.action_help, True),
        ]

    def _draw_toolbar(self):
        _width, height = self.width, self.height
        toolbar_h = getattr(self, "_toolbar_h", TOOLBAR_H)
        top = height - toolbar_h

        hier_width = self.panels.width_of(PANEL_HIERARCHY)
        mode = "префаб" if self.doc.is_prefab else "сцена"
        first_center = top + toolbar_h - TOOLBAR_PADDING - TOOLBAR_ROW_H / 2
        self.text(
            self._truncate(self.doc.title, hier_width - 96, 12),
            12, first_center,
            COL_TEXT, 12, anchor_y="center", bold=True,
        )
        self.text(
            mode, hier_width - 12, first_center,
            COL_MUTED, 10, anchor_x="right", anchor_y="center",
        )

        _height, rows = self._toolbar_layout()
        button_height = TOOLBAR_ROW_H - 4
        row_top = top + toolbar_h - TOOLBAR_PADDING
        self._buttons = []
        for row in rows:
            x = hier_width + 10
            y = row_top - TOOLBAR_ROW_H + 2
            for label, action, enabled, button_width in row:
                hover = (
                    x <= self._mouse[0] <= x + button_width
                    and y <= self._mouse[1] <= y + button_height
                )
                if not enabled:
                    fill = COL_PANEL_ALT
                    color = COL_DIM
                elif hover:
                    fill = COL_ACCENT
                    color = (255, 255, 255)
                else:
                    fill = COL_PANEL_ALT
                    color = COL_TEXT
                arcade.draw_lbwh_rectangle_filled(
                    x, y, button_width, button_height, fill
                )
                self.text(
                    label, x + button_width / 2, y + button_height / 2,
                    color, 12, anchor_x="center", anchor_y="center",
                )
                self._buttons.append(
                    ((x, y, x + button_width, y + button_height), action, enabled)
                )
                x += button_width + 6
            row_top -= TOOLBAR_ROW_H + TOOLBAR_ROW_GAP

    # -- панели и их заголовки -------------------------------------------

    def _panel_rect(self, name):
        return self.panels.rect(name)

    @staticmethod
    def _panel_button_rect(rect):
        _left, _bottom, right, top = rect
        size = 18.0
        center_y = top - HEADER_H / 2
        return (
            right - size - 6,
            center_y - size / 2,
            right - 6,
            center_y + size / 2,
        )

    def _draw_floating_frame(self, rect):
        left, bottom, right, top = rect
        width = right - left
        height = top - bottom
        arcade.draw_lbwh_rectangle_filled(
            left + 6, bottom - 6, width, height, (0, 0, 0, 90)
        )
        arcade.draw_lbwh_rectangle_filled(
            left, bottom, width, height, COL_PANEL
        )
        arcade.draw_lbwh_rectangle_filled(
            left, top - HEADER_H, width, HEADER_H, COL_PANEL_ALT
        )
        arcade.draw_lbwh_rectangle_outline(
            left, bottom, width, height, COL_BORDER, 1
        )
        arcade.draw_line(
            left, top - HEADER_H, right, top - HEADER_H, COL_BORDER, 1
        )

    def _draw_panel_button(self, name, rect):
        button = self._panel_button_rect(rect)
        bx, by, br, bt = button
        hover = bx <= self._mouse[0] <= br and by <= self._mouse[1] <= bt
        fill = COL_PANEL_HOVER if hover else COL_PANEL_ALT
        color = COL_TEXT if hover else COL_MUTED
        arcade.draw_lbwh_rectangle_filled(
            bx, by, br - bx, bt - by, fill
        )
        arcade.draw_lbwh_rectangle_outline(
            bx, by, br - bx, bt - by, COL_BORDER, 1
        )
        cx = (bx + br) / 2
        cy = (by + bt) / 2
        if self.panels.is_docked(name):
            # «Открепить»: два смещённых окошка.
            arcade.draw_lbwh_rectangle_outline(
                cx - 5, cy - 1, 7, 6, color, 1
            )
            arcade.draw_lbwh_rectangle_outline(
                cx - 1, cy - 4, 7, 6, color, 1
            )
        else:
            # «Вернуть в док»: окно с полосой у края.
            arcade.draw_lbwh_rectangle_outline(
                cx - 5, cy - 4, 10, 8, color, 1
            )
            arcade.draw_line(cx - 1, cy - 4, cx - 1, cy + 4, color, 1)

    def _draw_panel_header(self, name, rect):
        left, _bottom, right, top = rect
        title = "ОБЪЕКТЫ" if name == PANEL_HIERARCHY else "ИНСПЕКТОР"
        self.text(title, left + 12, top - 12, COL_MUTED, 11, bold=True)
        if name == PANEL_HIERARCHY:
            caption = str(self.doc.object_count())
        elif self._file_editor is not None:
            caption = self._file_editor["path"].name
        else:
            caption = "префаб" if self.doc.is_prefab else "сцена"
        self.text(
            caption, right - 34, top - 12, COL_DIM, 10,
            anchor_x="right",
        )
        self._draw_panel_button(name, rect)
        arcade.draw_line(
            left, top - HEADER_H, right, top - HEADER_H, COL_BORDER, 1
        )

    def _draw_panel(self, name, rect):
        self._draw_panel_header(name, rect)
        if name == PANEL_HIERARCHY:
            self._draw_hierarchy(rect)
        else:
            self._draw_inspector(rect)

    def _draw_panel_resizers(self):
        """Ручки на внутренних краях док-панелей."""

        hovered = self.panels.resize_edge_at(*self._mouse)
        for name in self.panels.docked_panels():
            edge = self.panels.edge_x(name)
            if edge is None:
                continue
            _left, bottom, _right, top = self._panel_rect(name)
            active = self._resize == name
            hover = hovered == name
            if active or hover:
                arcade.draw_line(edge, bottom, edge, top, COL_ACCENT, 3)
            grip = COL_ACCENT if (active or hover) else COL_BORDER
            center_y = (bottom + top) / 2
            for offset in (-18, 0, 18):
                arcade.draw_line(
                    edge - 4, center_y + offset, edge + 4, center_y + offset,
                    grip, 2,
                )

    # -- библиотека ассетов ----------------------------------------------

    @staticmethod
    def _default_library_dir():
        access = PROJECT_DIR / "access"
        return access.resolve() if access.is_dir() else PROJECT_DIR.resolve()

    def _library_rect(self):
        return (
            0.0, float(STATUS_H),
            float(self.width), float(STATUS_H + self._library_height),
        )

    def _library_max_height(self):
        return max(
            LIBRARY_MIN_H,
            self.height - getattr(self, "_toolbar_h", TOOLBAR_H)
            - STATUS_H - 180,
        )

    def _library_columns(self):
        width = self.width - 2 * LIBRARY_PAD
        return max(
            1,
            int((width + LIBRARY_GAP) // (LIBRARY_TILE_W + LIBRARY_GAP)),
        )

    def _library_visible_rows(self):
        top = STATUS_H + self._library_height - LIBRARY_HEADER_H
        bottom = STATUS_H + 6
        return max(
            1,
            int(
                (top - bottom + LIBRARY_GAP)
                // (LIBRARY_TILE_H + LIBRARY_GAP)
            ),
        )

    def _library_content_rows(self):
        if not self._library_entries:
            return 0
        return math.ceil(
            len(self._library_entries) / self._library_columns()
        )

    def _library_clamp_scroll(self):
        maximum = max(
            0,
            self._library_content_rows() - self._library_visible_rows(),
        )
        self._library_scroll = int(
            _clamp(self._library_scroll, 0, maximum)
        )

    def _library_refresh(self, *, reset_scroll=False):
        self._library_tiles = []
        try:
            self._library_entries = list_library_directory(
                self._library_dir
            )
        except OSError as error:
            self._library_entries = []
            self.set_status(
                f"Не удалось прочитать библиотеку: {error}",
                error=True, seconds=8.0,
            )
        if reset_scroll:
            self._library_scroll = 0
        self._library_clamp_scroll()
        if self._library_selected is not None and not any(
            entry["path"] == self._library_selected
            for entry in self._library_entries
        ):
            self._library_selected = None

    def _library_go(self, path):
        try:
            target = resolve_library_path(path)
        except ValueError as error:
            self.set_status(str(error), error=True)
            return
        if not target.is_dir():
            self.set_status(
                f"Каталог не найден: {project_relative(target)}",
                error=True,
            )
            return
        self._library_dir = target
        self._library_selected = None
        self._library_context = None
        self._library_refresh(reset_scroll=True)

    def _library_breadcrumbs_items(self):
        items = [("проект", PROJECT_DIR.resolve())]
        try:
            relative = self._library_dir.relative_to(PROJECT_DIR.resolve())
        except ValueError:
            return items
        current = PROJECT_DIR.resolve()
        for part in relative.parts:
            current = current / part
            items.append((part, current))
        return items

    def _in_library(self, x, y):
        left, bottom, right, top = self._library_rect()
        return left <= x <= right and bottom <= y <= top

    def _library_resize_edge_at(self, x, y):
        left, _bottom, right, top = self._library_rect()
        return (
            left <= x <= right
            and abs(y - top) <= LIBRARY_RESIZE_TOLERANCE
        )

    def _library_entry_at(self, x, y):
        for left, bottom, right, top, entry in self._library_tiles:
            if left <= x <= right and bottom <= y <= top:
                return entry
        return None

    def _draw_asset_library(self):
        left, bottom, right, top = self._library_rect()
        width = right - left
        height = top - bottom
        arcade.draw_lbwh_rectangle_filled(
            left, bottom, width, height, COL_PANEL
        )
        arcade.draw_line(left, bottom, right, bottom, COL_BORDER, 1)

        header_bottom = top - LIBRARY_HEADER_H
        arcade.draw_lbwh_rectangle_filled(
            left, header_bottom, width, LIBRARY_HEADER_H, COL_PANEL_ALT
        )
        arcade.draw_line(
            left, header_bottom, right, header_bottom, COL_BORDER, 1
        )

        active = self._library_resize is not None
        hover = self._library_resize_edge_at(*self._mouse)
        arcade.draw_line(
            left, top, right, top,
            COL_ACCENT if active or hover else COL_BORDER,
            3 if active else 1,
        )
        if active or hover:
            center_x = (left + right) / 2
            for offset in (-18, 0, 18):
                arcade.draw_line(
                    center_x + offset, top - 5,
                    center_x + offset, top + 5,
                    COL_ACCENT, 2,
                )

        header_y = header_bottom + LIBRARY_HEADER_H / 2
        self.text(
            "АССЕТЫ", left + 12, header_y, COL_MUTED, 11,
            anchor_y="center", bold=True,
        )
        self._draw_library_breadcrumbs(left + 80, header_y)
        caption = (
            f"{len(self._library_entries)} · ПКМ — действия · "
            "префаб или сцену можно перетащить в сцену"
        )
        self.text(
            self._truncate(caption, max(160, width - 520), 10),
            right - 12, header_y, COL_DIM, 10,
            anchor_x="right", anchor_y="center",
        )

        self._draw_library_tiles(header_bottom)

    def _draw_library_breadcrumbs(self, x, y):
        self._library_breadcrumbs = []
        self.text("⌂", x, y, COL_MUTED, 12, anchor_y="center")
        cursor = x + 17
        items = self._library_breadcrumbs_items()
        max_x = self.width - 540
        for index, (label, path) in enumerate(items):
            if cursor > max_x:
                self.text("…", cursor, y, COL_DIM, 11, anchor_y="center")
                break
            if index:
                self.text("›", cursor, y, COL_DIM, 11, anchor_y="center")
                cursor += 13
            last = index == len(items) - 1
            color = COL_TEXT if last else COL_MUTED
            self.text(label, cursor, y, color, 10, anchor_y="center")
            label_width = max(18, len(str(label)) * 5.9 + 8)
            self._library_breadcrumbs.append(
                (cursor - 3, y - 10, cursor + label_width - 5, y + 10, path)
            )
            cursor += label_width

    def _draw_library_tiles(self, body_top):
        self._library_tiles = []
        columns = self._library_columns()
        visible_rows = self._library_visible_rows()
        self._library_clamp_scroll()

        top = body_top - LIBRARY_PAD
        start = self._library_scroll * columns
        limit = columns * visible_rows
        for offset in range(limit):
            index = start + offset
            if index >= len(self._library_entries):
                break
            row, column = divmod(offset, columns)
            entry = self._library_entries[index]
            tile_left = LIBRARY_PAD + column * (LIBRARY_TILE_W + LIBRARY_GAP)
            tile_right = tile_left + LIBRARY_TILE_W
            tile_bottom = (
                top - row * (LIBRARY_TILE_H + LIBRARY_GAP)
                - LIBRARY_TILE_H
            )
            tile_top = tile_bottom + LIBRARY_TILE_H
            hover = (
                tile_left <= self._mouse[0] <= tile_right
                and tile_bottom <= self._mouse[1] <= tile_top
            )
            selected = self._library_selected == entry["path"]
            if selected:
                fill = COL_ACCENT_SOFT
            elif hover:
                fill = COL_PANEL_HOVER
            else:
                fill = COL_PANEL_ALT
            arcade.draw_lbwh_rectangle_filled(
                tile_left, tile_bottom, LIBRARY_TILE_W, LIBRARY_TILE_H,
                fill,
            )
            if selected:
                arcade.draw_lbwh_rectangle_outline(
                    tile_left, tile_bottom,
                    LIBRARY_TILE_W, LIBRARY_TILE_H,
                    COL_SELECT, 2,
                )
            self._draw_library_icon(
                entry,
                tile_left + LIBRARY_TILE_W / 2,
                tile_top - 25,
            )
            self.text(
                self._truncate(entry["name"], LIBRARY_TILE_W - 14, 10),
                tile_left + LIBRARY_TILE_W / 2,
                tile_bottom + 13,
                (255, 255, 255) if selected else COL_TEXT,
                10, anchor_x="center", anchor_y="center",
            )
            self._library_tiles.append(
                (tile_left, tile_bottom, tile_right, tile_top, entry)
            )

        if not self._library_entries:
            self.text(
                "Пусто — ПКМ, чтобы создать файл, или перетащите сюда файлы",
                LIBRARY_PAD + 4, top - 22, COL_DIM, 11,
            )

        content_rows = self._library_content_rows()
        if content_rows > visible_rows:
            track_x = self.width - 7
            track_bottom = STATUS_H + 8
            track_top = body_top - LIBRARY_PAD
            arcade.draw_line(
                track_x, track_bottom, track_x, track_top, COL_BORDER, 2
            )
            ratio = visible_rows / content_rows
            maximum = content_rows - visible_rows
            offset = self._library_scroll / maximum if maximum else 0.0
            thumb_height = max(18.0, (track_top - track_bottom) * ratio)
            thumb_bottom = (
                track_top - thumb_height
                - (track_top - track_bottom - thumb_height) * offset
            )
            arcade.draw_lbwh_rectangle_filled(
                track_x - 2, thumb_bottom, 5, thumb_height,
                COL_MUTED,
            )

    def _draw_library_icon(self, entry, center_x, center_y):
        kind = entry["kind"]
        color = LIBRARY_ICON_COLORS.get(
            kind, LIBRARY_ICON_COLORS["file"]
        )
        size = 28.0
        left = center_x - size / 2
        bottom = center_y - size / 2
        arcade.draw_lbwh_rectangle_filled(left, bottom, size, size, color)
        arcade.draw_lbwh_rectangle_outline(
            left, bottom, size, size, COL_BORDER, 1
        )
        self.text(
            LIBRARY_ICON_LABELS.get(kind, "·"),
            center_x, center_y, (250, 250, 252), 8,
            anchor_x="center", anchor_y="center", bold=True,
        )

    def _library_press(self, x, y, button, modifiers):
        if button == arcade.MOUSE_BUTTON_RIGHT:
            entry = self._library_entry_at(x, y)
            if entry is not None:
                self._library_selected = entry["path"]
                self._open_library_file_context(x, y, entry)
            else:
                self._open_library_context(x, y)
            return
        if button != arcade.MOUSE_BUTTON_LEFT:
            return

        self._library_context = None
        if self._library_resize_edge_at(x, y):
            self._library_resize = {
                "start_y": y,
                "start_height": self._library_height,
            }
            return

        for left, bottom, right, top, path in self._library_breadcrumbs:
            if left <= x <= right and bottom <= y <= top:
                self._library_go(path)
                return

        entry = self._library_entry_at(x, y)
        if entry is None:
            self._library_selected = None
            return

        self._library_selected = entry["path"]
        now = time.monotonic()
        last_time, last_path = self._library_last_click
        self._library_last_click = (now, entry["path"])
        if (
            last_path == entry["path"]
            and now - last_time <= LIBRARY_DOUBLE_CLICK
        ):
            self._library_last_click = (0.0, None)
            self._library_open(entry)
            return

        if entry["kind"] in LIBRARY_DRAG_KINDS:
            self._library_drag = {
                "entry": entry,
                "start": (x, y),
                "moved": False,
            }

        kind_label = LIBRARY_KIND_LABELS.get(entry["kind"], entry["kind"])
        self.set_status(
            f"{kind_label}: {project_relative(entry['path'])}",
            seconds=6.0,
        )
        # Текст открывается сразу по клику; перетаскивание сцены/префаба
        # при этом продолжает работать, а двойной клик откроет сцену.
        self._open_library_text(entry, quiet=True)

    def _library_open(self, entry):
        if entry["is_dir"]:
            self._library_go(entry["path"])
            return
        if entry["kind"] in ("scene", "prefab"):
            try:
                document = EditorDocument.load(entry["path"])
            except Exception as error:
                self.set_status(
                    f"Не удалось открыть: {error}", error=True
                )
                return
            self._open_document(document)
            return
        self.set_status(
            f"Файл: {project_relative(entry['path'])}", seconds=6.0
        )

    def _open_library_context(self, x, y):
        self._library_refresh()
        self._library_context = {
            "x": x,
            "y": y,
            "items": [
                ("Создать скрипт", lambda: self._library_begin_create("script")),
                (
                    "Создать компонент",
                    lambda: self._library_begin_create("component"),
                ),
                ("Создать сцену", lambda: self._library_begin_create("scene")),
                (
                    "Создать префаб",
                    lambda: self._library_begin_create("prefab"),
                ),
                ("Создать папку", lambda: self._library_begin_create("folder")),
                None,
                ("Обновить", self._library_refresh),
            ],
        }

    def _open_library_file_context(self, x, y, entry):
        items = []
        if self._is_text_path(entry["path"]):
            items.append(
                (
                    "Открыть в инспекторе",
                    lambda: self._open_library_text(entry),
                )
            )
            items.append(None)
        items.extend([
                ("Открыть", lambda: self._library_open(entry)),
                None,
                (
                    "Переименовать",
                    lambda: self._library_begin_rename(entry),
                ),
                ("Дублировать", lambda: self._library_duplicate(entry)),
                None,
                ("Скопировать путь", lambda: self._library_copy_path(entry)),
                (
                    "Показать в проводнике",
                    lambda: self._library_reveal(entry),
                ),
                None,
                ("Удалить", lambda: self._library_begin_delete(entry)),
        ])
        self._library_context = {
            "x": x,
            "y": y,
            "items": items,
        }

    def _library_begin_rename(self, entry):
        self._prompt = {
            "title": "Переименовать",
            "hint": (
                "Новое имя для "
                f"{project_relative(entry['path'])}; Esc — отмена"
            ),
            "buffer": entry["name"],
            "on_submit": lambda text: self._library_rename(entry, text),
        }

    def _library_rename(self, entry, text):
        target = rename_library_entry(entry["path"], text)
        if target == entry["path"]:
            self.set_status("Имя не изменилось", seconds=5.0)
            return
        self._library_update_open_path(entry["path"], target)
        self._file_editor_rename_path(entry["path"], target)
        self._library_dir = target.parent
        self._library_refresh()
        self._library_selected = target.resolve()
        self.set_status(
            f"Переименовано: {entry['name']} → {target.name}",
            ok=True, seconds=6.0,
        )

    def _library_duplicate(self, entry):
        target = duplicate_library_entry(entry["path"])
        self._library_dir = target.parent
        self._library_refresh()
        self._library_selected = target.resolve()
        self.set_status(
            f"Создана копия: {target.name}", ok=True, seconds=6.0
        )

    def _library_begin_delete(self, entry):
        self._prompt = {
            "title": f"Удалить «{entry['name']}»?",
            "hint": (
                "Введите имя, чтобы подтвердить; Esc — отмена"
            ),
            "buffer": entry["name"],
            "on_submit": lambda text: self._library_delete(entry, text),
        }

    def _library_delete(self, entry, text):
        if str(text).strip() != entry["name"]:
            raise ValueError("Имя не совпало — удаление отменено")
        delete_library_entry(entry["path"])
        forgot = self._library_forget_open_path(entry["path"])
        self._file_editor_forget_path(entry["path"])
        self._library_selected = None
        self._library_refresh()
        message = f"Удалено: {entry['name']}"
        if forgot:
            message += " · открытый документ остался без файла"
        self.set_status(message, ok=True, seconds=6.0)

    def _library_copy_path(self, entry):
        path = project_relative(entry["path"])
        setter = getattr(self, "set_clipboard_text", None)
        try:
            if setter is None:
                raise RuntimeError("буфер обмена недоступен")
            setter(path)
        except Exception as error:
            self.set_status(
                f"Не удалось скопировать путь: {error}",
                error=True, seconds=6.0,
            )
            return
        self.set_status(f"Путь скопирован: {path}", ok=True, seconds=6.0)

    def _library_reveal(self, entry):
        target = str(entry["path"])
        try:
            if sys.platform == "win32":
                subprocess.Popen(["explorer", "/select,", target])
            elif sys.platform == "darwin":
                subprocess.Popen(["open", "-R", target])
            else:
                subprocess.Popen(["xdg-open", target])
        except OSError as error:
            self.set_status(
                f"Не удалось открыть проводник: {error}",
                error=True, seconds=6.0,
            )
            return
        self.set_status(
            f"Открыто в проводнике: {entry['name']}", ok=True, seconds=5.0
        )

    def _library_update_open_path(self, source, target):
        path = self.doc.path
        if path is None:
            return
        if path == source:
            self.doc.path = target
            return
        try:
            relative = path.relative_to(source)
        except ValueError:
            return
        self.doc.path = target / relative

    def _library_forget_open_path(self, source):
        path = self.doc.path
        if path is None:
            return False
        try:
            path.relative_to(source)
        except ValueError:
            return False
        self.doc.path = None
        return True

    def _library_place_prefab(self, entry, x, y):
        if not self.doc.is_scene:
            self.set_status(
                "Префаб можно перетащить только в сцену", error=True
            )
            return
        world_x, world_y = self.screen_to_world(x, y)
        try:
            index = self.doc.add_prefab_instance(
                entry["path"], world_x, world_y
            )
        except Exception as error:
            self.set_status(
                f"Не удалось добавить префаб: {error}",
                error=True, seconds=8.0,
            )
            return
        self.doc.select(index)
        self._sync()
        self.set_status(
            f"Добавлен префаб: {entry['name']}", ok=True, seconds=6.0
        )

    def _library_release(self, x, y):
        drag = self._library_drag
        self._library_drag = None
        if drag is None or not drag["moved"]:
            return
        entry = drag["entry"]
        if not self.in_viewport(x, y):
            return
        if entry["kind"] == "prefab":
            self._library_place_prefab(entry, x, y)
        elif entry["kind"] == "scene":
            self._library_open(entry)

    def _draw_library_drag_ghost(self):
        drag = self._library_drag
        if drag is None or not drag["moved"]:
            return
        entry = drag["entry"]
        x, y = self._mouse
        in_view = self.in_viewport(x, y)

        if in_view:
            left, bottom, right, top = self.viewport_rect()
            arcade.draw_lbwh_rectangle_outline(
                left + 2, bottom + 2,
                max(1.0, right - left - 4),
                max(1.0, top - bottom - 4),
                COL_ACCENT, 2,
            )
            arcade.draw_line(x - 11, y, x + 11, y, COL_ACCENT, 2)
            arcade.draw_line(x, y - 11, x, y + 11, COL_ACCENT, 2)

        color = LIBRARY_ICON_COLORS.get(
            entry["kind"], LIBRARY_ICON_COLORS["file"]
        )
        width = min(
            max(150.0, len(entry["name"]) * 7.2 + 62), 280.0
        )
        height = 34.0
        left = _clamp(x + 14, 4, max(4, self.width - width - 4))
        bottom = _clamp(y - height / 2, 4, self.height - height - 4)
        arcade.draw_lbwh_rectangle_filled(
            left, bottom, width, height, (30, 36, 44, 235)
        )
        arcade.draw_lbwh_rectangle_outline(
            left, bottom, width, height,
            COL_ACCENT if in_view else COL_BORDER, 1,
        )
        arcade.draw_lbwh_rectangle_filled(
            left + 6, bottom + 8, 18, 18, color
        )
        self.text(
            self._truncate(entry["name"], width - 38, 10),
            left + 30, bottom + height / 2,
            COL_TEXT, 10, anchor_y="center",
        )
        if not in_view:
            hint = "перенесите в рабочую область"
        elif entry["kind"] == "prefab":
            hint = "отпустите в сцене"
        else:
            hint = "отпустите — сцена откроется"
        self.text(
            hint, left + 6, bottom - 12, COL_MUTED, 9,
        )

    def _library_menu_layout(self):
        state = self._library_context
        if state is None:
            return None
        row_h = 26
        separator_h = 9
        pad = 6
        width = 198
        height = pad * 2 + sum(
            separator_h if item is None else row_h
            for item in state["items"]
        )
        left = _clamp(
            state["x"], 4, max(4, self.width - width - 4)
        )
        bottom = state["y"] - height
        if bottom < STATUS_H + 4:
            bottom = state["y"]
        bottom = _clamp(
            bottom,
            STATUS_H + 4,
            max(STATUS_H + 4, self.height - height - 4),
        )
        rows = []
        separators = []
        cursor = bottom + height - pad
        for item in state["items"]:
            if item is None:
                separators.append(cursor - separator_h / 2)
                cursor -= separator_h
                continue
            label, action = item
            row_top = cursor
            row_bottom = cursor - row_h
            rows.append((
                left + 4, row_bottom, left + width - 4, row_top,
                label, action,
            ))
            cursor -= row_h
        return left, bottom, width, height, rows, separators

    def _draw_library_context(self):
        layout = self._library_menu_layout()
        if layout is None:
            return
        left, bottom, width, height, rows, separators = layout
        arcade.draw_lbwh_rectangle_filled(
            left + 4, bottom - 4, width, height, (0, 0, 0, 90)
        )
        arcade.draw_lbwh_rectangle_filled(
            left, bottom, width, height, COL_PANEL
        )
        arcade.draw_lbwh_rectangle_outline(
            left, bottom, width, height, COL_ACCENT, 1
        )
        for row_left, row_bottom, row_right, row_top, label, _action in rows:
            hover = (
                row_left <= self._mouse[0] <= row_right
                and row_bottom <= self._mouse[1] <= row_top
            )
            if hover:
                arcade.draw_lbwh_rectangle_filled(
                    row_left, row_bottom,
                    row_right - row_left, row_top - row_bottom,
                    COL_PANEL_HOVER,
                )
            self.text(
                label, row_left + 8, (row_bottom + row_top) / 2,
                COL_TEXT, 11, anchor_y="center",
            )
        for separator_y in separators:
            arcade.draw_line(
                left + 8, separator_y, left + width - 8, separator_y,
                COL_BORDER, 1,
            )

    def _library_context_press(self, x, y):
        layout = self._library_menu_layout()
        if layout is None:
            return
        left, bottom, width, height, rows, _separators = layout
        inside = (
            left <= x <= left + width
            and bottom <= y <= bottom + height
        )
        if not inside:
            self._library_context = None
            return
        for row_left, row_bottom, row_right, row_top, _label, action in rows:
            if row_left <= x <= row_right and row_bottom <= y <= row_top:
                self._library_context = None
                action()
                return

    def _library_begin_create(self, kind):
        if kind == "folder":
            directory = self._library_dir
        else:
            parts = LIBRARY_CREATE_DIRS.get(kind)
            if parts is None:
                return
            directory = PROJECT_DIR.joinpath(*parts)
        try:
            directory.mkdir(parents=True, exist_ok=True)
            default_name = default_library_name(directory, kind)
        except OSError as error:
            self.set_status(
                f"Не удалось подготовить каталог: {error}", error=True
            )
            return

        titles = {
            "script": "Новый скрипт",
            "component": "Новый компонент",
            "scene": "Новая сцена",
            "prefab": "Новый префаб",
            "folder": "Новая папка",
        }
        self._prompt = {
            "title": titles.get(kind, "Новый файл"),
            "hint": f"Будет создан: {project_relative(directory)}/",
            "buffer": default_name,
            "on_submit": lambda text: self._library_create(
                kind, directory, text
            ),
        }

    def _library_create(self, kind, directory, text):
        name = str(text).strip()
        if not name:
            raise ValueError("Пустое имя")
        target = create_library_entry(directory, kind, name)
        self._library_go(directory)
        self._library_selected = target.resolve()
        label = (
            "папка" if kind == "folder"
            else LIBRARY_KIND_LABELS.get(kind, "файл")
        )
        self.set_status(
            f"Создан {label}: {project_relative(target)}",
            ok=True, seconds=6.0,
        )

    def _library_drop(self, x, y, paths):
        self._library_context = None
        if not paths:
            return
        destination = self._library_dir
        entry = self._library_entry_at(x, y)
        if entry is not None and entry["is_dir"]:
            destination = entry["path"]
        try:
            copied = copy_library_entries(destination, paths)
        except (OSError, ValueError, shutil.Error) as error:
            self.set_status(
                f"Не удалось скопировать: {error}",
                error=True, seconds=8.0,
            )
            return
        if not copied:
            self.set_status("Нечего копировать", error=True)
            return
        self._library_go(destination)
        names = ", ".join(path.name for path in copied[:3])
        if len(copied) > 3:
            names += f" и ещё {len(copied) - 3}"
        self.set_status(
            f"Скопировано в {project_relative(destination)}: {names}",
            ok=True, seconds=6.0,
        )

    def on_file_drop(self, x, y, paths):
        if self._in_library(x, y):
            self._library_drop(x, y, paths)
            return
        self.set_status(
            "Перетащите файлы в библиотеку ассетов внизу",
            error=True,
        )

    def _draw_hierarchy(self, rect):
        left, bottom, right, top = rect
        width = right - left
        list_top = top - HEADER_H
        list_bottom = bottom + 4

        rows = self.doc.hierarchy_rows()
        count = len(rows)
        visible = max(1, int((list_top - list_bottom) // ROW_H))
        max_scroll = max(0, count - visible)
        self._hier_scroll = _clamp(self._hier_scroll, 0, max_scroll)
        self._hier_rows = []

        for row in range(visible):
            position = row + self._hier_scroll
            if position >= count:
                break
            index, depth = rows[position]
            row_top = list_top - row * ROW_H
            row_bottom = row_top - ROW_H
            if row_bottom < bottom:
                break
            hover = (
                left <= self._mouse[0] <= right
                and row_bottom <= self._mouse[1] <= row_top
            )
            if index in self.doc.selection:
                fill = COL_ACCENT_SOFT
            elif hover:
                fill = COL_PANEL_HOVER
            else:
                fill = COL_PANEL_ALT if row % 2 else COL_PANEL
            arcade.draw_lbwh_rectangle_filled(
                left + 4, row_bottom + 1, width - 8, ROW_H - 2, fill
            )
            if self._hier_drop == index:
                arcade.draw_lbwh_rectangle_outline(
                    left + 4, row_bottom + 1, width - 8, ROW_H - 2,
                    COL_ACCENT, 2,
                )

            indent = depth * 14
            self.text(
                str(position + 1), left + 10, (row_top + row_bottom) / 2,
                COL_DIM, 10, anchor_y="center",
            )
            if depth:
                arcade.draw_circle_filled(
                    left + 28 + indent,
                    (row_top + row_bottom) / 2,
                    2.0, COL_BORDER,
                )
            combined = self.doc.label(index)
            subtitle = self.doc.subtitle(index)
            if subtitle and subtitle != combined:
                combined = f"{combined} · {subtitle}"
            self.text(
                self._truncate(combined, width - 50 - indent, 12),
                left + 36 + indent, (row_top + row_bottom) / 2,
                COL_TEXT, 12, anchor_y="center",
            )
            self._hier_rows.append((row_bottom, row_top, index))

        if max_scroll > 0:
            track_top = list_top - 4
            track_bottom = list_bottom + 4
            track_height = track_top - track_bottom
            thumb_height = max(
                20.0, track_height * visible / max(1, count)
            )
            offset = (
                (track_height - thumb_height)
                * self._hier_scroll / max_scroll
            )
            arcade.draw_lbwh_rectangle_filled(
                right - 6, track_top - thumb_height - offset, 3, thumb_height,
                COL_BORDER,
            )

    # -- текстовый файл в инспекторе --------------------------------------

    @staticmethod
    def _is_text_path(path) -> bool:
        return Path(path).suffix.casefold() in TEXT_EXTENSIONS

    def _open_library_text(self, entry, *, quiet=False):
        """Открывает текстовый файл в правой панели вместо инспектора."""

        if entry["is_dir"]:
            return False
        if not self._is_text_path(entry["path"]):
            if not quiet:
                self.set_status(
                    f"Предпросмотр текста недоступен: {entry['name']}",
                    seconds=6.0,
                )
            return False
        self._open_file_editor(entry["path"])
        return True

    def _open_file_editor(self, path):
        path = Path(path).resolve()
        state = self._file_editors.get(path)
        if state is None:
            try:
                raw = path.read_bytes()
            except OSError as error:
                self.set_status(
                    f"Не удалось прочитать {path.name}: {error}",
                    error=True, seconds=8.0,
                )
                return
            if len(raw) > MAX_TEXT_FILE_BYTES:
                self.set_status(
                    f"{path.name}: файл больше "
                    f"{MAX_TEXT_FILE_BYTES // (1024 * 1024)} МБ",
                    error=True, seconds=8.0,
                )
                return
            try:
                text = raw.decode("utf-8-sig")
            except UnicodeDecodeError:
                self.set_status(
                    f"{path.name}: файл не в UTF-8, текстовый редактор "
                    "его не открывает",
                    error=True, seconds=8.0,
                )
                return
            buffer = EditorTextBuffer(text)
            state = {
                "path": path,
                "buffer": buffer,
                "saved": buffer.text,
                "newline": "\r\n" if b"\r\n" in raw else "\n",
                "scroll_y": 0,
                "scroll_x": 0,
            }
            self._file_editors[path] = state
        self._file_editor = state
        self._file_editor_selecting = False
        self._file_editor_layout = None
        self._file_editor_buttons = []
        self.set_status(
            f"{path.name} · Ctrl+S — сохранить · Esc — закрыть",
            seconds=6.0,
        )

    def _file_editor_dirty(self, state=None) -> bool:
        state = state or self._file_editor
        if state is None:
            return False
        return state["buffer"].text != state["saved"]

    def _save_file_editor(self):
        state = self._file_editor
        if state is None:
            return
        text = state["buffer"].text
        if state["newline"] == "\r\n":
            text = text.replace("\n", "\r\n")
        path = state["path"]
        try:
            path.write_bytes(text.encode("utf-8"))
        except OSError as error:
            self.set_status(
                f"Не удалось сохранить {path.name}: {error}",
                error=True, seconds=8.0,
            )
            return
        state["saved"] = state["buffer"].text
        self.set_status(
            f"Сохранено: {project_relative(path)}", ok=True, seconds=5.0
        )
        self._save_recovery()

    def _close_file_editor(self):
        state = self._file_editor
        if state is None:
            return
        if self._file_editor_dirty(state):
            self.set_status(
                f"{state['path'].name}: несохранённый текст остался "
                "в буфере — откройте файл снова или нажмите Ctrl+S",
                seconds=7.0,
            )
        self._file_editor = None
        self._file_editor_layout = None
        self._file_editor_selecting = False
        self._file_editor_buttons = []

    def _file_editor_rename_path(self, source, target):
        """Переносит кэш буферов при переименовании файла или папки."""

        source = Path(source).resolve()
        target = Path(target).resolve()
        for path, state in list(self._file_editors.items()):
            try:
                relative = path.relative_to(source)
            except ValueError:
                continue
            self._file_editors.pop(path, None)
            moved = (
                (target / relative).resolve()
                if relative.parts else target
            )
            state["path"] = moved
            self._file_editors[moved] = state

    def _file_editor_forget_path(self, source):
        source = Path(source).resolve()
        removed = False
        for path, state in list(self._file_editors.items()):
            try:
                path.relative_to(source)
            except ValueError:
                continue
            self._file_editors.pop(path, None)
            if self._file_editor is state:
                self._file_editor = None
                self._file_editor_layout = None
            removed = True
        return removed

    # Заглушки под будущую IDE.  Их специально вызывают и отрисовка, и
    # клавиатура, поэтому подсветку и автодополнение можно добавить, не
    # переписывая текстовый редактор.

    def _file_editor_syntax_spans(self, path, text):
        """Возвращает [(start, end, color), ...] для подсветки синтаксиса.

        Пока пусто: текст рисуется обычным цветом.  Будущая реализация
        может разобрать ``text`` по расширению ``path`` и вернуть диапазоны.
        """

        return []

    def _file_editor_completions(self, prefix, text, cursor):
        """Возвращает список вариантов автодополнения для слова ``prefix``.

        Пока пусто.  Вызывается по Ctrl+Space; интерфейс уже готов принять
        список строк и вставить выбранный вариант.
        """

        return []

    def _file_editor_autocomplete(self):
        state = self._file_editor
        if state is None:
            return
        buffer = state["buffer"]
        start = buffer.cursor
        text = buffer.text
        while start > 0 and (text[start - 1].isalnum() or text[start - 1] == "_"):
            start -= 1
        prefix = text[start:buffer.cursor]
        suggestions = self._file_editor_completions(
            prefix, text, buffer.cursor
        )
        if not suggestions:
            self.set_status(
                "Автодополнение: заготовка подключена, словарь пока пуст",
                seconds=4.0,
            )
            return
        buffer.insert(suggestions[0][len(prefix):])

    def _file_editor_copy(self, *, cut=False):
        state = self._file_editor
        if state is None:
            return
        selected = state["buffer"].selected_text()
        if not selected:
            return
        self._file_editor_clipboard = selected
        setter = getattr(self, "set_clipboard_text", None)
        if setter is not None:
            try:
                setter(selected)
            except Exception:
                pass
        if cut:
            state["buffer"].backspace()

    def _file_editor_paste(self):
        state = self._file_editor
        if state is None:
            return
        text = self._file_editor_clipboard
        getter = getattr(self, "get_clipboard_text", None)
        if getter is not None:
            try:
                clipboard = getter()
            except Exception:
                clipboard = ""
            if clipboard:
                text = clipboard
        if text:
            state["buffer"].insert(text)

    def _file_editor_key(self, key, modifiers) -> bool:
        """Обрабатывает клавиши текстового редактора.

        ``False`` означает «эту клавишу отдаём глобальным командам» (F1,
        F5, F6, F11), чтобы запуск теста и онлайн работали и из файла.
        """

        state = self._file_editor
        if state is None:
            return False
        buffer = state["buffer"]
        control = bool(modifiers & arcade.key.MOD_CTRL)
        shift = bool(modifiers & arcade.key.MOD_SHIFT)

        if control:
            if key == arcade.key.S:
                self._save_file_editor()
                return True
            if key == arcade.key.Z:
                if shift:
                    buffer.redo()
                else:
                    buffer.undo()
                return True
            if key == arcade.key.Y:
                buffer.redo()
                return True
            if key == arcade.key.A:
                buffer.select_all()
                return True
            if key == arcade.key.C:
                self._file_editor_copy()
                return True
            if key == arcade.key.X:
                self._file_editor_copy(cut=True)
                return True
            if key == arcade.key.V:
                self._file_editor_paste()
                return True
            if key == arcade.key.SPACE:
                self._file_editor_autocomplete()
                return True
            if key == arcade.key.MINUS:
                self._file_editor_font_shrink()
                return True
            if key in (arcade.key.EQUAL, arcade.key.PLUS):
                self._file_editor_font_grow()
                return True
            if key == arcade.key.KEY_0:
                self._file_editor_set_font_size(EDITOR_FONT_SIZE)
                return True

        if key in (
            arcade.key.F1, arcade.key.F5, arcade.key.F6, arcade.key.F11,
        ):
            return False
        if key == arcade.key.ESCAPE:
            self._close_file_editor()
        elif key == arcade.key.ENTER:
            buffer.insert("\n")
        elif key == arcade.key.TAB:
            buffer.insert("    ")
        elif key == arcade.key.BACKSPACE:
            buffer.backspace()
        elif key == arcade.key.DELETE:
            buffer.delete()
        elif key == arcade.key.LEFT:
            buffer.move(-1, extend=shift)
        elif key == arcade.key.RIGHT:
            buffer.move(1, extend=shift)
        elif key == arcade.key.UP:
            buffer.move_line(-1, extend=shift)
        elif key == arcade.key.DOWN:
            buffer.move_line(1, extend=shift)
        elif key == arcade.key.HOME:
            if control:
                buffer.move_document_start(extend=shift)
            else:
                buffer.move_home(extend=shift)
        elif key == arcade.key.END:
            if control:
                buffer.move_document_end(extend=shift)
            else:
                buffer.move_end(extend=shift)
        elif key == arcade.key.PAGEUP:
            buffer.move_line(-10, extend=shift)
        elif key == arcade.key.PAGEDOWN:
            buffer.move_line(10, extend=shift)
        return True

    def _file_editor_index_at(self, x, y) -> int:
        layout = self._file_editor_layout
        state = self._file_editor
        if layout is None or state is None:
            return state["buffer"].cursor if state is not None else 0
        line = layout["line_start"] + int(
            (layout["text_top"] - y) // layout["line_h"]
        )
        column = layout["col_start"] + int(
            (x - layout["text_left"]) / layout["char_w"] + 0.5
        )
        return state["buffer"].index_at(line, column)

    def _file_editor_press(self, x, y, button, modifiers=0) -> bool:
        if self._file_editor is None:
            return False
        for left, bottom, right, top, action in self._file_editor_buttons:
            if left <= x <= right and bottom <= y <= top:
                action()
                return True
        layout = self._file_editor_layout
        if layout is None:
            return False
        if not (
            layout["text_left"] <= x <= layout["text_right"]
            and layout["text_bottom"] <= y <= layout["text_top"]
        ):
            return False
        buffer = self._file_editor["buffer"]
        index = self._file_editor_index_at(x, y)
        extend = bool(modifiers & arcade.key.MOD_SHIFT)
        buffer.set_cursor(index, extend=extend)
        self._file_editor_selecting = True
        return True

    def _file_editor_drag(self, x, y):
        state = self._file_editor
        if state is None or not self._file_editor_selecting:
            return
        state["buffer"].set_cursor(
            self._file_editor_index_at(x, y), extend=True
        )

    def _file_editor_scroll(self, scroll_y):
        state = self._file_editor
        if state is None:
            return
        layout = self._file_editor_layout or {}
        visible = max(1, int(layout.get("visible_rows", 1)))
        lines = max(1, int(layout.get("line_count", 1)))
        maximum = max(0, lines - visible)
        state["scroll_y"] = int(_clamp(
            state["scroll_y"] - int(scroll_y), 0, maximum
        ))

    def _editor_char_width(self) -> float:
        """Реальная ширина моноширинного символа при текущем размере."""

        size = int(self._file_editor_font_size)
        cached = self._editor_metrics.get(size)
        if cached is None:
            sample = arcade.Text(
                "0" * 32, 0, 0, font_size=size, font_name=EDITOR_FONT,
                bold=EDITOR_FONT_BOLD,
            )
            cached = max(1.0, sample.content_width / 32)
            self._editor_metrics[size] = cached
        return cached

    def _editor_line_height(self) -> float:
        return max(
            10.0, round(self._file_editor_font_size * EDITOR_LINE_HEIGHT_RATIO)
        )

    def _file_editor_set_font_size(self, size):
        size = int(_clamp(
            int(size), EDITOR_FONT_SIZE_MIN, EDITOR_FONT_SIZE_MAX
        ))
        if size == self._file_editor_font_size:
            return
        self._file_editor_font_size = size
        self._file_editor_layout = None
        self.set_status(f"Шрифт редактора: {size} px", seconds=3.0)

    def _file_editor_font_shrink(self):
        self._file_editor_set_font_size(self._file_editor_font_size - 1)

    def _file_editor_font_grow(self):
        self._file_editor_set_font_size(self._file_editor_font_size + 1)

    def _inspector_fields(self, index):
        view = self.doc.view(index)
        rows = []

        def add(key, label, value, apply=None, path=None, on_pick=None):
            rows.append({
                "key": key,
                "label": label,
                "value": value,
                "apply": apply,
                "path": path,
                "on_pick": on_pick,
            })

        object_type = str(view.get("object_type", "?"))
        add("type", "Тип", object_type)

        identity = view.get("id")
        if isinstance(identity, dict):
            add(
                "name", "Имя", str(identity.get("name", "")),
                lambda text: self.doc.set_field(index, ("id", "name"), text),
                ("id", "name"),
            )
            add(
                "class", "Класс", str(identity.get("class", "")),
                lambda text: self.doc.set_field(index, ("id", "class"), text),
                ("id", "class"),
            )

        parent_name = self.doc.parent_name(index)
        add(
            "parent", "Родитель", parent_name or "",
            lambda text: self._set_parent(index, text),
            ("parent",),
        )

        visual = view.get("visual")
        if isinstance(visual, dict):
            position = visual.get("position") or [0, 0]
            try:
                pos_x, pos_y = float(position[0]), float(position[1])
            except (TypeError, ValueError, IndexError):
                pos_x, pos_y = 0.0, 0.0
            add("x", "X", _fmt(pos_x), lambda text: self._set_axis(index, 0, text), ("visual", "position"))
            add("y", "Y", _fmt(pos_y), lambda text: self._set_axis(index, 1, text), ("visual", "position"))
            add(
                "scale", "Масштаб", _fmt(visual.get("scale", 1)),
                lambda text: self._set_number(index, ("visual", "scale"), text),
                ("visual", "scale"),
            )
            add(
                "rotation", "Поворот", _fmt(visual.get("rotation", 0)),
                lambda text: self._set_number(index, ("visual", "rotation"), text),
                ("visual", "rotation"),
            )
            add(
                "alpha", "Альфа", _fmt(visual.get("alpha", 1)),
                lambda text: self._set_number(index, ("visual", "alpha"), text),
                ("visual", "alpha"),
            )
            add(
                "layer", "Слой", _fmt(visual.get("layer", 0)),
                lambda text: self._set_number(index, ("visual", "layer"), text),
                ("visual", "layer"),
            )
            sprite = str(visual.get("sprite", ""))
            add(
                "sprite", "Спрайт", sprite,
                path=("visual", "sprite"),
                on_pick=lambda value=sprite: self._open_sprite_gallery(
                    value,
                    lambda chosen: self._apply_field(
                        index, ("visual", "sprite"), chosen
                    ),
                ),
            )
            polygon = self.doc.polygon(index)
            if polygon is not None:
                has_collider = isinstance(view.get("transform"), dict)
                note = f"{len(polygon)} верш. · правка на сцене"
                if not has_collider:
                    note = f"{len(polygon)} верш. по умолчанию · правка на сцене"
                add(
                    "collision", "Контур", note,
                    path=("transform", "polygon"),
                )

        trigger = view.get("trigger")
        if isinstance(trigger, dict):
            position = trigger.get("position") or [0, 0]
            try:
                trig_x, trig_y = float(position[0]), float(position[1])
            except (TypeError, ValueError, IndexError):
                trig_x, trig_y = 0.0, 0.0
            add("tx", "X зоны", _fmt(trig_x), lambda text: self._set_axis(index, 0, text), ("trigger", "position"))
            add("ty", "Y зоны", _fmt(trig_y), lambda text: self._set_axis(index, 1, text), ("trigger", "position"))
            add(
                "tscale", "Масштаб зоны", _fmt(trigger.get("scale", 1)),
                lambda text: self._set_number(index, ("trigger", "scale"), text),
                ("trigger", "scale"),
            )
            polygon = self.doc.polygon(index)
            if polygon is not None:
                add(
                    "collision", "Контур",
                    f"{len(polygon)} верш. · правка на сцене",
                    path=("trigger", "polygon"),
                )
            activates = trigger.get("activates")
            if not isinstance(activates, dict):
                activates = {}
            for field_name, label in (
                ("class", "Класс"),
                ("name", "Имя"),
                ("type", "Тип"),
                ("layer", "Слой"),
            ):
                values = activates.get(field_name) or ()
                if field_name == "layer":
                    text = ", ".join(_fmt(value) for value in values)
                else:
                    text = ", ".join(str(value) for value in values)
                add(
                    f"filter_{field_name}",
                    f"Активируется: {label}",
                    text,
                    lambda value, field=field_name: self._set_trigger_filter(
                        index, field, value
                    ),
                    ("trigger", "activates", field_name),
                )

        scripting = view.get("scripting")
        if object_type == "camera":
            add("network_camera", "Сеть", "камера всегда локальная")
        supports_scripting = "scripting" in OBJECT_TYPE_RULES.get(
            object_type, {}
        ).get("allowed", ())
        if isinstance(scripting, dict) or supports_scripting:
            scripts = (
                list(scripting.get("scripts") or ())
                if isinstance(scripting, dict) else []
            )
            add(
                "scripts", "Скрипты",
                ", ".join(str(path) for path in scripts),
                path=("scripting", "scripts"),
                on_pick=lambda current=scripts: self._open_scripts_picker(
                    current,
                    lambda values: self._apply_field(
                        index, ("scripting", "scripts"), values
                    ),
                ),
            )
            if object_type != "camera":
                from net.directives import DEFAULT_NETWORK

                network = (
                    scripting.get("network")
                    if isinstance(scripting, dict) else None
                )
                values = dict(DEFAULT_NETWORK)
                if isinstance(network, dict):
                    values.update(network)
                for axis, label in (
                    ("authority", "Сеть: авторитет"),
                    ("replication", "Сеть: репликация"),
                    ("prediction", "Сеть: предсказание"),
                    ("input", "Сеть: ввод"),
                ):
                    current = values.get(axis, "—")
                    add(
                        f"network_{axis}", label, f"{current}  ⇄",
                        on_pick=lambda axis=axis: self._cycle_network_axis(
                            index, axis
                        ),
                        path=("scripting", "network", axis),
                    )

        components = [
            name for name in custom_component_names(view)
            if name != "prefab"
        ]
        add(
            "components", "Компоненты", ", ".join(components) or "—",
            on_pick=lambda current=components: self._open_components_picker(
                index, current
            ),
        )
        for component_name in components:
            values = self.doc.component_values(index, component_name)
            for property_name, value in values.items():
                add(
                    f"component:{component_name}:{property_name}",
                    f"{component_name}.{property_name}",
                    format_component_value(value),
                    on_pick=lambda name=component_name: (
                        self._open_component_form(index, name)
                    ),
                )
                rows[-1]["explicit"] = self.doc.has_component_property(
                    index, component_name, property_name
                )
                rows[-1]["component"] = component_name
                rows[-1]["property"] = property_name

        prefab = self.doc.prefab_path(index)
        if prefab:
            add("prefab", "Префаб", prefab)

        return rows


    def _draw_file_editor(self, rect):
        state = self._file_editor
        buffer = state["buffer"]
        path = state["path"]
        left, bottom, right, top = rect
        width = right - left
        dirty = self._file_editor_dirty(state)
        font_size = int(self._file_editor_font_size)
        char_w = self._editor_char_width()
        line_h = self._editor_line_height()
        gutter_size = max(8, font_size - 2)

        y = top - HEADER_H
        header_bottom = y - EDITOR_HEADER_H
        arcade.draw_lbwh_rectangle_filled(
            left, header_bottom, width, EDITOR_HEADER_H, COL_PANEL_ALT
        )
        arcade.draw_line(
            left, header_bottom, right, header_bottom, COL_BORDER, 1
        )

        title = ("● " if dirty else "") + path.name
        self.text(
            self._truncate(title, width - 140, 12),
            left + 12, y - 10, COL_CONTOUR if dirty else COL_TEXT, 12,
            bold=True,
        )
        self.text(
            self._truncate(project_relative(path), width - 40, 10),
            left + 12, y - 30, COL_DIM, 10,
        )

        self._file_editor_buttons = []

        def button(bx0, by0, bx1, by1, label, action, accent=False):
            hover = (
                bx0 <= self._mouse[0] <= bx1
                and by0 <= self._mouse[1] <= by1
            )
            fill = COL_PANEL_HOVER if hover else COL_BG
            color = COL_SELECT if accent else COL_MUTED
            arcade.draw_lbwh_rectangle_filled(
                bx0, by0, bx1 - bx0, by1 - by0, fill
            )
            arcade.draw_lbwh_rectangle_outline(
                bx0, by0, bx1 - bx0, by1 - by0, COL_BORDER, 1
            )
            self.text(
                label, (bx0 + bx1) / 2, (by0 + by1) / 2,
                color, 10, anchor_x="center", anchor_y="center",
            )
            self._file_editor_buttons.append((bx0, by0, bx1, by1, action))

        button(
            right - 94, y - 34, right - 34, y - 10,
            "Сохранить", self._save_file_editor, accent=True,
        )
        button(
            right - 28, y - 34, right - 8, y - 10,
            "×", self._close_file_editor,
        )

        body_top = header_bottom - 4
        body_bottom = bottom + 22
        arcade.draw_lbwh_rectangle_filled(
            left + 6, body_bottom, width - 12,
            max(1, body_top - body_bottom), COL_BG
        )
        arcade.draw_lbwh_rectangle_outline(
            left + 6, body_bottom, width - 12,
            max(1, body_top - body_bottom), COL_BORDER, 1
        )

        lines = buffer.text.split("\n")
        line_count = max(1, len(lines))
        starts = buffer.line_starts()
        available_height = max(1.0, body_top - body_bottom - 4)
        visible_rows = max(1, int(available_height // line_h))
        maximum_scroll = max(0, line_count - visible_rows)
        cursor_line, cursor_col = buffer.line_col()
        scroll_y = int(_clamp(
            state.get("scroll_y", 0), 0, maximum_scroll
        ))
        if cursor_line < scroll_y:
            scroll_y = cursor_line
        elif cursor_line >= scroll_y + visible_rows:
            scroll_y = cursor_line - visible_rows + 1
        state["scroll_y"] = scroll_y

        digits = max(2, len(str(line_count)))
        gutter_right = left + 10 + digits * char_w + 10
        text_left = gutter_right + 8
        text_right = right - 10
        visible_cols = max(1, int((text_right - text_left) // char_w))
        scroll_x = max(0, int(state.get("scroll_x", 0)))
        if cursor_col < scroll_x:
            scroll_x = cursor_col
        elif cursor_col >= scroll_x + visible_cols:
            scroll_x = cursor_col - visible_cols + 2
        state["scroll_x"] = scroll_x

        arcade.draw_line(
            gutter_right, body_bottom + 1, gutter_right, body_top - 1,
            COL_BORDER, 1,
        )

        selection_start, selection_end = buffer.selection_bounds()
        spans = self._file_editor_syntax_spans(path, buffer.text)
        for offset in range(visible_rows):
            line_index = scroll_y + offset
            if line_index >= line_count:
                break
            line_top = body_top - offset * line_h
            line_bottom = line_top - line_h
            line = lines[line_index]
            line_start = starts[line_index]
            line_end = line_start + len(line)

            select_from = max(selection_start, line_start)
            select_to = min(selection_end, line_end)
            if select_from < select_to:
                col_from = max(0, select_from - line_start - scroll_x)
                col_to = min(
                    visible_cols, select_to - line_start - scroll_x
                )
                if col_to > col_from:
                    arcade.draw_lbwh_rectangle_filled(
                        text_left + col_from * char_w,
                        line_bottom + 2,
                        (col_to - col_from) * char_w,
                        line_h - 2,
                        COL_ACCENT_SOFT,
                    )

            self.text(
                str(line_index + 1), left + 10, line_top - 2,
                COL_DIM, gutter_size, anchor_y="top", font_name=EDITOR_FONT,
            )

            pieces = []
            cursor_at = 0
            for span_start, span_end, color in spans:
                if span_end <= line_start or span_start >= line_end:
                    continue
                piece_from = max(cursor_at, span_start - line_start)
                piece_to = min(len(line), span_end - line_start)
                if piece_from > cursor_at:
                    pieces.append((cursor_at, piece_from, COL_TEXT))
                if piece_to > piece_from:
                    pieces.append((piece_from, piece_to, color))
                cursor_at = max(cursor_at, piece_to)
            if cursor_at < len(line):
                pieces.append((cursor_at, len(line), COL_TEXT))
            if not pieces and line:
                pieces = [(0, len(line), COL_TEXT)]

            for piece_from, piece_to, color in pieces:
                draw_from = max(piece_from, scroll_x)
                draw_to = min(piece_to, scroll_x + visible_cols)
                if draw_to <= draw_from:
                    continue
                self.text(
                    line[draw_from:draw_to],
                    text_left + (draw_from - scroll_x) * char_w,
                    line_top - 2, color, font_size,
                    anchor_y="top", font_name=EDITOR_FONT,
                    bold=EDITOR_FONT_BOLD,
                )

            if line_index == cursor_line:
                cursor_x = text_left + (
                    cursor_col - scroll_x
                ) * char_w
                if text_left <= cursor_x <= text_right:
                    # Каретка прижата к низу строки и заметно толще
                    # обычной линии: тонкая полоска терялась на тёмном
                    # фоне рядом с жирным шрифтом.
                    arcade.draw_line(
                        cursor_x, line_bottom + 1, cursor_x, line_top - 4,
                        COL_CARET, 3,
                    )

        if line_count > visible_rows:
            track_top = body_top - 2
            track_bottom = body_bottom + 2
            track_height = track_top - track_bottom
            thumb_height = max(
                14.0, track_height * visible_rows / line_count
            )
            maximum_scroll = max(1, line_count - visible_rows)
            thumb_top = track_top - (
                track_height - thumb_height
            ) * (scroll_y / maximum_scroll)
            arcade.draw_lbwh_rectangle_filled(
                right - 9, thumb_top - thumb_height, 3, thumb_height,
                COL_BORDER,
            )

        self._file_editor_layout = {
            "text_left": text_left,
            "text_right": text_right,
            "text_top": body_top,
            "text_bottom": body_bottom,
            "char_w": char_w,
            "line_h": line_h,
            "line_start": scroll_y,
            "col_start": scroll_x,
            "visible_rows": visible_rows,
            "line_count": line_count,
        }
        self.text(
            self._truncate(
                "Ctrl+S — сохранить · Esc — закрыть",
                width - 88, 9,
            ),
            left + 12, bottom + 7, COL_DIM, 9,
            anchor_y="bottom",
        )
        button(
            right - 62, bottom + 4, right - 36, bottom + 20,
            "A−", self._file_editor_font_shrink,
        )
        button(
            right - 32, bottom + 4, right - 8, bottom + 20,
            "A+", self._file_editor_font_grow,
        )

    def _draw_inspector(self, rect):
        left, bottom, right, top = rect
        width = right - left

        if self._file_editor is not None:
            self._draw_file_editor(rect)
            return

        y = top - HEADER_H
        self._insp_rows = []

        if not self.doc.selection:
            self.text(
                "Выберите объект на сцене", left + 12, y - 8, COL_MUTED, 12
            )
            self.text(
                "или в списке слева.", left + 12, y - 28, COL_MUTED, 12
            )
            self.text(
                "Правки пишутся в JSON.", left + 12, y - 48, COL_DIM, 11
            )
            return

        if len(self.doc.selection) > 1:
            self.text(
                f"Выбрано объектов: {len(self.doc.selection)}",
                left + 12, y - 8, COL_SELECT, 11,
            )
            y -= 22

        index = self.doc.selection[-1]
        rows = self._inspector_fields(index)

        for row in rows:
            row_top = y
            row_bottom = y - ROW_H
            if row_bottom < bottom + 4:
                break
            editable = (
                row["apply"] is not None or row.get("on_pick") is not None
            )
            hovered = (
                left <= self._mouse[0] <= right
                and row_bottom <= self._mouse[1] <= row_top
            )
            editing = (
                self._edit is not None
                and self._edit["index"] == index
                and self._edit["key"] == row["key"]
            )
            if editing:
                fill = COL_ACCENT_SOFT
            elif hovered and editable:
                fill = COL_PANEL_HOVER
            else:
                fill = COL_PANEL_ALT if len(self._insp_rows) % 2 else COL_PANEL
            arcade.draw_lbwh_rectangle_filled(
                left + 6, row_bottom + 1, width - 12, ROW_H - 2, fill
            )

            label_x = left + 14
            override = row.get("explicit", False) or (
                row["path"] is not None
                and self.doc.has_override(index, row["path"])
            )
            if override:
                arcade.draw_circle_filled(left + 9, row_bottom + ROW_H / 2, 2.5, COL_ACCENT)
                label_x = left + 18

            center = row_bottom + ROW_H / 2
            label_width = max(70, int(width * 0.48) - (label_x - left))
            self.text(
                self._truncate(row["label"], label_width, 11),
                label_x, center, COL_MUTED, 11, anchor_y="center",
            )

            value_width = max(70, width - label_width - (label_x - left) - 24)
            if editing:
                value_color = (255, 255, 255)
                value_text = self._truncate(
                    self._edit["buffer"] + "▏", value_width, 11
                )
            else:
                value_color = COL_TEXT if editable else COL_DIM
                value_text = self._truncate(row["value"], value_width, 11)
            if editable and not editing:
                value_color = COL_SELECT
            self.text(
                value_text, right - 14, center, value_color, 11,
                anchor_x="right", anchor_y="center",
            )
            self._insp_rows.append((row_bottom, row_top, row))
            y -= ROW_H

        self.text(
            f"#{index + 1} · {self.doc.object_type(index)}",
            left + 12, bottom + 12, COL_DIM, 10,
        )

    def _draw_labels(self):
        if not self._show_labels:
            return
        for index in self.doc.selection:
            position = self.doc.position(index)
            if position is None:
                continue
            x, y = self.world_to_screen(*position)
            left, bottom, right, top = self.viewport_rect()
            if not (left <= x <= right and bottom <= y <= top):
                continue
            text = self.doc.label(index)
            self.text(
                text, x, y + 16, COL_SELECT, 11,
                anchor_x="center", anchor_y="bottom", bold=True,
            )

    def _status_message(self):
        fresh = (
            bool(self._status_text)
            and time.monotonic() <= self._status_until
        )
        # Свежая ошибка (например, сохранение не прошло) важнее подсказки
        # о контуре; после её показа снова возвращается ошибка контура.
        if fresh and self._status_color == COL_ERROR:
            return self._status_text, self._status_color
        index = self._single_selection()
        if index is not None:
            problem = self.doc.polygon_problem(index)
            if problem:
                return f"Контур: {problem}", COL_ERROR
        if fresh:
            return self._status_text, self._status_color
        if self._status_text and self._status_color in (COL_ERROR, COL_OK):
            return self._status_text, self._status_color
        return (
            "ЛКМ — выбрать · СКМ — камера · колесо — масштаб · F1 — справка",
            COL_MUTED,
        )

    def _draw_status(self):
        width = self.width
        text, color = self._status_message()
        world_x, world_y = self.screen_to_world(*self._mouse)
        right = (
            f"x {world_x:.1f}   y {world_y:.1f}      "
            f"масштаб {self.cam_zoom * 100:.0f}%"
        )
        reserved = int(len(right) * 6.2) + 36
        self.text(
            self._truncate(text, max(80, width - reserved - 24), 11),
            12, STATUS_H / 2, color, 11, anchor_y="center",
        )
        self.text(
            right, width - 12, STATUS_H / 2, COL_DIM, 11,
            anchor_x="right", anchor_y="center",
        )

    # -- модальные окна ---------------------------------------------------

    def _modal_background(self):
        arcade.draw_lbwh_rectangle_filled(
            0, 0, self.width, self.height, (0, 0, 0, 150)
        )

    def _help_geometry(self):
        width = min(760, self.width - 40)
        height = min(680, self.height - 80)
        left = (self.width - width) / 2
        bottom = (self.height - height) / 2
        visible = max(1, int((height - 104) // 22))
        return left, bottom, width, height, visible

    def _help_max_scroll(self):
        _left, _bottom, _width, _height, visible = self._help_geometry()
        return max(0, len(SHORTCUTS) - visible)

    def _draw_help(self):
        self._modal_background()
        left, bottom, width, height, visible = self._help_geometry()
        maximum = max(0, len(SHORTCUTS) - visible)
        self._help_scroll = int(_clamp(
            self._help_scroll, 0, maximum
        ))
        arcade.draw_lbwh_rectangle_filled(left, bottom, width, height, COL_PANEL)
        arcade.draw_lbwh_rectangle_outline(left, bottom, width, height, COL_ACCENT, 1)

        self.text(
            "Редактор сцен pyengine", left + 24, bottom + height - 24,
            COL_TEXT, 16, bold=True,
        )
        key_column = 232
        description_x = left + 24 + key_column
        description_width = max(80, width - key_column - 48)
        y = bottom + height - 60
        for keys, description in SHORTCUTS[
            self._help_scroll:self._help_scroll + visible
        ]:
            self.text(
                self._truncate(keys, key_column - 16, 11),
                left + 24, y, COL_SELECT, 11,
            )
            self.text(
                self._truncate(description, description_width, 11),
                description_x, y, COL_TEXT, 11,
            )
            y -= 22
        if maximum > 0:
            track_top = bottom + height - 52
            track_bottom = bottom + 46
            track_height = max(1.0, track_top - track_bottom)
            thumb_height = max(
                18.0, track_height * visible / max(1, len(SHORTCUTS))
            )
            offset = (
                (track_height - thumb_height)
                * self._help_scroll / maximum
            )
            arcade.draw_lbwh_rectangle_filled(
                left + width - 10, track_top - thumb_height - offset,
                3, thumb_height, COL_BORDER,
            )
        self.text(
            "Колесо / ↑ ↓ — прокрутка · Esc или F1 — закрыть",
            left + 24, bottom + 16, COL_DIM, 11,
        )

    def _online_geometry(self):
        width = min(620, self.width - 40)
        height = min(430, self.height - 60)
        left = (self.width - width) / 2
        bottom = (self.height - height) / 2
        top = bottom + height
        mode_host = (left + 24, top - 114, left + 184, top - 84)
        mode_join = (left + 196, top - 114, left + 356, top - 84)
        field_top = top - 132
        fields = []
        for row in range(4):
            row_top = field_top - row * 46
            fields.append((
                left + 170, row_top - 30, left + width - 24, row_top
            ))
        cancel = (left + width - 112, bottom + 18, left + width - 24, bottom + 50)
        start = (
            left + width - 272, bottom + 18, left + width - 124, bottom + 50
        )
        return {
            "panel": (left, bottom, left + width, top),
            "mode_host": mode_host,
            "mode_join": mode_join,
            "fields": fields,
            "start": start,
            "cancel": cancel,
        }

    def _draw_online(self):
        self._modal_background()
        state = self._online
        geometry = self._online_geometry()
        left, bottom, right, top = geometry["panel"]
        arcade.draw_lbwh_rectangle_filled(
            left, bottom, right - left, top - bottom, COL_PANEL
        )
        arcade.draw_lbwh_rectangle_outline(
            left, bottom, right - left, top - bottom, COL_ACCENT, 1
        )

        self.text(
            "Сетевая игра", left + 24, top - 26, COL_TEXT, 16, bold=True
        )
        self.text(
            "Сцена сохраняется и запускается в отдельном окне.",
            left + 24, top - 52, COL_MUTED, 11,
        )

        for key, label in (("host", "Хост"), ("join", "Подключиться")):
            x0, y0, x1, y1 = geometry[f"mode_{key}"]
            active = state["mode"] == key
            arcade.draw_lbwh_rectangle_filled(
                x0, y0, x1 - x0, y1 - y0,
                COL_ACCENT if active else COL_PANEL_ALT,
            )
            arcade.draw_lbwh_rectangle_outline(
                x0, y0, x1 - x0, y1 - y0, COL_BORDER, 1
            )
            self.text(
                label, (x0 + x1) / 2, (y0 + y1) / 2,
                (255, 255, 255) if active else COL_TEXT, 12,
                anchor_x="center", anchor_y="center",
            )

        fields = (
            ("host", "Хост"),
            ("port", "Порт"),
            ("name", "Имя"),
            ("max_players", "Игроков"),
        )
        for position, (key, label) in enumerate(fields):
            x0, y0, x1, y1 = geometry["fields"][position]
            self.text(
                label, left + 24, (y0 + y1) / 2, COL_MUTED, 11,
                anchor_y="center",
            )
            focused = state["focus"] == position
            arcade.draw_lbwh_rectangle_filled(
                x0, y0, x1 - x0, y1 - y0, COL_BG
            )
            arcade.draw_lbwh_rectangle_outline(
                x0, y0, x1 - x0, y1 - y0,
                COL_ACCENT if focused else COL_BORDER, 1,
            )
            value = state[key] + ("▏" if focused else "")
            self.text(
                self._truncate(value, x1 - x0 - 16, 12),
                x0 + 8, (y0 + y1) / 2, COL_TEXT, 12, anchor_y="center",
            )

        start_left = geometry["start"][0]
        hint = "Tab — следующее поле · Enter — запустить · Esc — отмена"
        hint_width = max(80, start_left - (left + 24) - 16)
        self.text(
            self._truncate(hint, hint_width, 11),
            left + 24, bottom + 64, COL_DIM, 11,
        )
        if state["error"]:
            self.text(
                self._truncate(state["error"], right - left - 48, 11),
                left + 24, bottom + 86, COL_ERROR, 11,
            )

        for key, label, color in (
            ("cancel", "Отмена", COL_PANEL_ALT),
            ("start", "Запустить", COL_ACCENT),
        ):
            x0, y0, x1, y1 = geometry[key]
            hover = (
                x0 <= self._mouse[0] <= x1 and y0 <= self._mouse[1] <= y1
            )
            fill = COL_ACCENT if key == "start" and hover else color
            arcade.draw_lbwh_rectangle_filled(
                x0, y0, x1 - x0, y1 - y0, fill
            )
            arcade.draw_lbwh_rectangle_outline(
                x0, y0, x1 - x0, y1 - y0, COL_BORDER, 1
            )
            self.text(
                label, (x0 + x1) / 2, (y0 + y1) / 2,
                (255, 255, 255) if key == "start" else COL_TEXT, 12,
                anchor_x="center", anchor_y="center",
            )

    def _online_press(self, x, y):
        state = self._online
        geometry = self._online_geometry()

        for key, mode in (("mode_host", "host"), ("mode_join", "join")):
            x0, y0, x1, y1 = geometry[key]
            if x0 <= x <= x1 and y0 <= y <= y1:
                state["mode"] = mode
                state["replace"] = True
                state["focus"] = 1 if mode == "host" else 0
                state["error"] = ""
                return

        for position, (x0, y0, x1, y1) in enumerate(geometry["fields"]):
            if x0 <= x <= x1 and y0 <= y <= y1:
                state["focus"] = position
                state["replace"] = True
                state["error"] = ""
                return

        for key, action in (
            ("cancel", self._close_online),
            ("start", self._online_start),
        ):
            x0, y0, x1, y1 = geometry[key]
            if x0 <= x <= x1 and y0 <= y <= y1:
                action()
                return

    def _close_online(self):
        self._online = None
        self._online_buttons = []

    def _online_key(self, key, modifiers):
        state = self._online
        if key == arcade.key.ESCAPE:
            self._close_online()
            return
        if key == arcade.key.ENTER:
            self._online_start()
            return
        if key == arcade.key.TAB:
            shift = bool(modifiers & arcade.key.MOD_SHIFT)
            state["focus"] = (
                state["focus"] + (-1 if shift else 1)
            ) % 4
            state["replace"] = True
            return
        if key == arcade.key.BACKSPACE:
            field = self._online_field_key()
            state[field] = state[field][:-1]
            state["replace"] = False

    def _online_field_key(self):
        return ("host", "port", "name", "max_players")[
            self._online["focus"]
        ]

    def _online_text(self, text):
        state = self._online
        key = self._online_field_key()
        if key in ("port", "max_players"):
            text = "".join(character for character in text if character.isdigit())
        elif key == "host":
            text = text.replace(" ", "")
        if not text:
            return
        if state["replace"]:
            state[key] = text
            state["replace"] = False
        else:
            state[key] += text

    def _online_start(self):
        state = self._online
        try:
            command = build_network_command(
                self.doc.path,
                state["mode"],
                host=state["host"],
                port=state["port"],
                player_name=state["name"],
                max_players=state["max_players"],
            )
        except (TypeError, ValueError) as error:
            state["error"] = str(error)
            return
        try:
            self.doc.save()
        except (TypeError, ValueError, OSError) as error:
            state["error"] = f"Не удалось сохранить сцену: {error}"
            return
        self._force_save = False
        self._library_refresh()
        label = (
            "Онлайн (хост)" if state["mode"] == "host"
            else "Онлайн (подключение)"
        )
        self._close_online()
        self._launch_command(command, label, self.doc.title)

    def _draw_prompt(self):
        self._modal_background()
        width = 640
        height = 150
        left = (self.width - width) / 2
        bottom = (self.height - height) / 2
        arcade.draw_lbwh_rectangle_filled(left, bottom, width, height, COL_PANEL)
        arcade.draw_lbwh_rectangle_outline(left, bottom, width, height, COL_ACCENT, 1)

        prompt = self._prompt
        self.text(prompt["title"], left + 20, bottom + height - 22, COL_TEXT, 14, bold=True)
        self.text(prompt.get("hint", ""), left + 20, bottom + height - 46, COL_MUTED, 11)

        arcade.draw_lbwh_rectangle_filled(
            left + 20, bottom + 54, width - 40, 30, COL_BG
        )
        arcade.draw_lbwh_rectangle_outline(
            left + 20, bottom + 54, width - 40, 30, COL_ACCENT, 1
        )
        self.text(
            self._truncate(prompt["buffer"] + "▏", width - 60, 13),
            left + 30, bottom + 69, COL_TEXT, 13, anchor_y="center",
        )
        self.text(
            "Enter — подтвердить · Esc — отмена",
            left + 20, bottom + 20, COL_DIM, 11,
        )

    def _draw_constructor(self):
        self._modal_background()
        state = self._constructor
        width = min(CONSTRUCTOR_W, self.width - 60)
        height = min(CONSTRUCTOR_H, self.height - 80)
        left = (self.width - width) / 2
        bottom = (self.height - height) / 2
        top = bottom + height

        arcade.draw_lbwh_rectangle_filled(left, bottom, width, height, COL_PANEL)
        arcade.draw_lbwh_rectangle_outline(left, bottom, width, height, COL_ACCENT, 1)

        self.text("Новый объект", left + 22, top - 22, COL_TEXT, 16, bold=True)
        self.text(
            "Соберите объект и добавьте его в сцену — префаб не нужен.",
            left + 22, top - 50, COL_MUTED, 11,
        )

        self.text("Тип", left + 22, top - 78, COL_MUTED, 11, bold=True)

        state["type_rects"] = []
        x = left + 22
        y = top - 128
        type_height = 30
        for object_type in OBJECT_TYPES:
            label = OBJECT_TYPE_LABELS.get(object_type, object_type)
            button_width = max(66, int(len(label) * 7.2) + 20)
            if x + button_width > left + width - 22:
                x = left + 22
                y -= type_height + 8
            selected = state["type"] == object_type
            hover = (
                x <= self._mouse[0] <= x + button_width
                and y <= self._mouse[1] <= y + type_height
            )
            if selected:
                fill = COL_ACCENT
                color = (255, 255, 255)
            elif hover:
                fill = COL_PANEL_HOVER
                color = COL_TEXT
            else:
                fill = COL_PANEL_ALT
                color = COL_MUTED
            arcade.draw_lbwh_rectangle_filled(
                x, y, button_width, type_height, fill
            )
            self.text(
                label, x + button_width / 2, y + type_height / 2,
                color, 11, anchor_x="center", anchor_y="center",
            )
            state["type_rects"].append(
                ((x, y, x + button_width, y + type_height), object_type)
            )
            x += button_width + 8

        fields = self._constructor_fields()
        field_y = min(top - 176, y - 18)
        state["field_rects"] = []
        for key in fields:
            row_top = field_y
            row_bottom = row_top - 32
            focused = state["focus"] == key
            hover = (
                left + 16 <= self._mouse[0] <= left + width - 16
                and row_bottom <= self._mouse[1] <= row_top
            )
            if focused:
                fill = COL_ACCENT_SOFT
            elif hover:
                fill = COL_PANEL_HOVER
            else:
                fill = COL_PANEL_ALT
            arcade.draw_lbwh_rectangle_filled(
                left + 16, row_bottom + 1, width - 32, 30, fill
            )
            self.text(
                CONSTRUCTOR_FIELD_LABELS.get(key, key),
                left + 26, row_top - 16, COL_MUTED, 11, anchor_y="center",
            )
            value = str(state["values"].get(key, ""))
            if focused:
                value += "▏"
            self.text(
                self._truncate(value, width - 220, 12),
                left + width - 26, row_top - 16,
                COL_TEXT, 12, anchor_x="right", anchor_y="center",
            )
            state["field_rects"].append(
                ((left + 16, row_bottom, left + width - 16, row_top), key)
            )
            field_y -= 34

        if state.get("error"):
            self.text(
                self._truncate(state["error"], width - 44, 11),
                left + 22, bottom + 102, COL_ERROR, 11,
            )

        footer_y = bottom + 54
        button_height = 34
        cancel_width = 108
        create_width = 150
        create_x = left + width - 22 - create_width
        cancel_x = create_x - 10 - cancel_width
        state["button_rects"] = []
        for button_x, button_w, label, action, primary in (
            (cancel_x, cancel_width, "Отмена", self._constructor_cancel, False),
            (create_x, create_width, "Создать", self._constructor_submit, True),
        ):
            hover = (
                button_x <= self._mouse[0] <= button_x + button_w
                and footer_y <= self._mouse[1] <= footer_y + button_height
            )
            if primary:
                fill = (4, 180, 214) if hover else (0, 160, 195)
                color = (255, 255, 255)
            else:
                fill = COL_PANEL_HOVER if hover else COL_PANEL_ALT
                color = COL_TEXT
            arcade.draw_lbwh_rectangle_filled(
                button_x, footer_y, button_w, button_height, fill
            )
            self.text(
                label, button_x + button_w / 2,
                footer_y + button_height / 2,
                color, 12, anchor_x="center", anchor_y="center",
            )
            state["button_rects"].append(
                (
                    (button_x, footer_y, button_x + button_w, footer_y + button_height),
                    action,
                )
            )

        self.text(
            "Tab — следующее поле · Enter — создать · Esc — отмена",
            left + 22, bottom + 24, COL_DIM, 11,
        )

    def _draw_component_form(self):
        self._modal_background()
        state = self._component_form
        if state is None:
            return

        width = min(560, self.width - 60)
        row_height = 34
        fields = state["fields"]
        available = max(1, int((self.height - 260) // row_height))
        visible = max(1, min(len(fields), available))
        state["visible"] = visible
        height = min(self.height - 80, 196 + visible * row_height)
        left = (self.width - width) / 2
        bottom = (self.height - height) / 2
        top = bottom + height

        arcade.draw_lbwh_rectangle_filled(left, bottom, width, height, COL_PANEL)
        arcade.draw_lbwh_rectangle_outline(left, bottom, width, height, COL_ACCENT, 1)

        self.text(
            f"Параметры {state['name']}", left + 22, top - 24,
            COL_TEXT, 15, bold=True,
        )
        self.text(
            "Значения по умолчанию не пишутся в JSON · Tab — следующее поле",
            left + 22, top - 50, COL_MUTED, 11,
        )

        maximum = max(0, len(fields) - visible)
        state["scroll"] = _clamp(state.get("scroll", 0), 0, maximum)
        state["field_rects"] = []
        field_top = top - 82
        for row in range(visible):
            field_index = row + state["scroll"]
            if field_index >= len(fields):
                break
            key = fields[field_index]
            row_bottom = field_top - (row + 1) * row_height
            focused = state.get("focus") == key
            hover = (
                left + 16 <= self._mouse[0] <= left + width - 16
                and row_bottom <= self._mouse[1] <= row_bottom + row_height
            )
            if focused:
                fill = COL_ACCENT_SOFT
            elif hover:
                fill = COL_PANEL_HOVER
            else:
                fill = COL_PANEL_ALT if row % 2 else COL_PANEL
            arcade.draw_lbwh_rectangle_filled(
                left + 16, row_bottom + 1, width - 32, row_height - 2, fill
            )
            if key in state.get("explicit", ()):
                arcade.draw_circle_filled(
                    left + 8, row_bottom + row_height / 2, 2.5, COL_ACCENT
                )
            self.text(
                key, left + 26, row_bottom + row_height / 2, COL_MUTED, 11,
                anchor_y="center",
            )
            value = str(state["buffers"].get(key, ""))
            if focused:
                value += "▏"
            self.text(
                self._truncate(value, width - 240, 12),
                left + width - 26, row_bottom + row_height / 2,
                COL_TEXT, 12, anchor_x="right", anchor_y="center",
            )
            state["field_rects"].append(
                (
                    (
                        left + 16, row_bottom,
                        left + width - 16, row_bottom + row_height,
                    ),
                    key,
                )
            )

        if state.get("error"):
            self.text(
                self._truncate(state["error"], width - 44, 11),
                left + 22, bottom + 96, COL_ERROR, 11,
            )

        footer_y = bottom + 50
        button_height = 34
        reset_width = 170
        cancel_width = 100
        save_width = 130
        save_x = left + width - 22 - save_width
        cancel_x = save_x - 10 - cancel_width
        reset_x = left + 22
        state["button_rects"] = []
        for button_x, button_w, label, action, primary in (
            (reset_x, reset_width, "По умолчанию", self._component_form_reset, False),
            (cancel_x, cancel_width, "Отмена", self._component_form_cancel, False),
            (save_x, save_width, "Сохранить", self._component_form_submit, True),
        ):
            hover = (
                button_x <= self._mouse[0] <= button_x + button_w
                and footer_y <= self._mouse[1] <= footer_y + button_height
            )
            if primary:
                fill = (4, 180, 214) if hover else (0, 160, 195)
                color = (255, 255, 255)
            else:
                fill = COL_PANEL_HOVER if hover else COL_PANEL_ALT
                color = COL_TEXT
            arcade.draw_lbwh_rectangle_filled(
                button_x, footer_y, button_w, button_height, fill
            )
            self.text(
                label, button_x + button_w / 2,
                footer_y + button_height / 2,
                color, 12, anchor_x="center", anchor_y="center",
            )
            state["button_rects"].append(
                (
                    (
                        button_x, footer_y,
                        button_x + button_w, footer_y + button_height,
                    ),
                    action,
                )
            )

        self.text(
            "Enter — сохранить · Esc — отмена · СКМ по полю — по умолчанию",
            left + 22, bottom + 24, COL_DIM, 10,
        )

    def _draw_picker(self):
        self._modal_background()
        width = 640
        height = min(560, self.height - 80)
        left = (self.width - width) / 2
        bottom = (self.height - height) / 2
        arcade.draw_lbwh_rectangle_filled(left, bottom, width, height, COL_PANEL)
        arcade.draw_lbwh_rectangle_outline(left, bottom, width, height, COL_ACCENT, 1)

        picker = self._picker
        self.text("Открыть сцену или префаб", left + 20, bottom + height - 22, COL_TEXT, 14, bold=True)
        self.text(
            f"{len(picker['items'])} файлов · Enter — открыть · Esc — отмена",
            left + 20, bottom + height - 46, COL_MUTED, 11,
        )

        list_top = bottom + height - 66
        list_bottom = bottom + 24
        rows = max(1, int((list_top - list_bottom) // 24))
        picker["rows"] = rows
        max_scroll = max(0, len(picker["items"]) - rows)
        picker["scroll"] = _clamp(picker.get("scroll", 0), 0, max_scroll)
        picker["index"] = _clamp(picker.get("index", 0), 0, max(0, len(picker["items"]) - 1))
        picker["row_rects"] = []

        for row in range(rows):
            item_index = row + picker["scroll"]
            if item_index >= len(picker["items"]):
                break
            name, subtitle, _path = picker["items"][item_index]
            row_top = list_top - row * 24
            row_bottom = row_top - 24
            selected = item_index == picker["index"]
            hover = (
                left + 12 <= self._mouse[0] <= left + width - 12
                and row_bottom <= self._mouse[1] <= row_top
            )
            if selected:
                fill = COL_ACCENT_SOFT
            elif hover:
                fill = COL_PANEL_HOVER
            else:
                fill = COL_PANEL_ALT if row % 2 else COL_PANEL
            arcade.draw_lbwh_rectangle_filled(
                left + 12, row_bottom + 1, width - 24, 22, fill
            )
            self.text(name, left + 24, row_bottom + 12, COL_TEXT, 12, anchor_y="center")
            self.text(
                subtitle, left + width - 24, row_bottom + 12, COL_DIM, 10,
                anchor_x="right", anchor_y="center",
            )
            picker["row_rects"].append((row_bottom, row_top, item_index))

    def _draw_asset_picker(self):
        self._modal_background()
        state = self._asset_picker
        width = min(ASSET_PICKER_W, self.width - 60)
        height = min(ASSET_PICKER_H, self.height - 80)
        left = (self.width - width) / 2
        bottom = (self.height - height) / 2
        top = bottom + height

        arcade.draw_lbwh_rectangle_filled(left, bottom, width, height, COL_PANEL)
        arcade.draw_lbwh_rectangle_outline(left, bottom, width, height, COL_ACCENT, 1)
        self.text(
            state["title"], left + 22, top - 24, COL_TEXT, 15, bold=True
        )
        self.text(
            f"Найдено: {len(state['filtered'])} · выбрано: "
            f"{len(state['selected'])} · Пробел — отметить · Enter — применить",
            left + 22, top - 50, COL_MUTED, 11,
        )

        search_top = top - 82
        search_bottom = search_top - 30
        arcade.draw_lbwh_rectangle_filled(
            left + 22, search_bottom, width - 44, 30, COL_BG
        )
        arcade.draw_lbwh_rectangle_outline(
            left + 22, search_bottom, width - 44, 30,
            COL_ACCENT if state.get("search_focus") else COL_BORDER, 1,
        )
        state["search_rect"] = (
            left + 22, search_bottom, left + width - 22, search_top,
        )
        self.text("Поиск:", left + 32, search_bottom + 15, COL_DIM, 11, anchor_y="center")
        self.text(
            self._truncate(state["query"] + "▏", width - 140, 13),
            left + 90, search_bottom + 15, COL_TEXT, 13, anchor_y="center",
        )

        footer_h = 58
        list_top = search_bottom - 10
        list_bottom = bottom + footer_h + 8
        row_h = 24
        rows = max(1, int((list_top - list_bottom) // row_h))
        state["rows"] = rows
        filtered = state["filtered"]
        max_scroll = max(0, len(filtered) - rows)
        state["scroll"] = _clamp(state.get("scroll", 0), 0, max_scroll)
        state["index"] = _clamp(
            state.get("index", 0), 0, max(0, len(filtered) - 1)
        )
        state["row_rects"] = []

        if not filtered:
            self.text(
                "Ничего не найдено — измените запрос", left + 26,
                list_top - 18, COL_DIM, 12,
            )
        for row in range(rows):
            item_index = row + state["scroll"]
            if item_index >= len(filtered):
                break
            item = filtered[item_index]
            row_top = list_top - row * row_h
            row_bottom = row_top - row_h
            current = item_index == state["index"]
            selected = item["value"] in state["selected"]
            hover = (
                left + 12 <= self._mouse[0] <= left + width - 12
                and row_bottom <= self._mouse[1] <= row_top
            )
            if current:
                fill = COL_ACCENT_SOFT
            elif hover:
                fill = COL_PANEL_HOVER
            else:
                fill = COL_PANEL_ALT if row % 2 else COL_PANEL
            arcade.draw_lbwh_rectangle_filled(
                left + 12, row_bottom + 1, width - 24, row_h - 2, fill
            )
            mark_x = left + 26
            mark_y = row_bottom + row_h / 2
            arcade.draw_lbwh_rectangle_outline(
                mark_x - 6, mark_y - 6, 12, 12, COL_ACCENT, 1
            )
            if selected:
                arcade.draw_lbwh_rectangle_filled(
                    mark_x - 3, mark_y - 3, 6, 6, COL_SELECT
                )
            self.text(
                item["label"], mark_x + 14, mark_y, COL_TEXT, 12,
                anchor_y="center",
            )
            self.text(
                item["subtitle"], left + width - 24, mark_y, COL_DIM, 10,
                anchor_x="right", anchor_y="center",
            )
            state["row_rects"].append(
                (left + 12, row_bottom, left + width - 12, row_top, item_index)
            )

        button_height = 32
        button_y = bottom + 14
        apply_w = 134
        cancel_w = 112
        apply_x = left + width - 22 - apply_w
        cancel_x = apply_x - 10 - cancel_w
        state["button_rects"] = []
        for button_x, button_w, label, action, primary in (
            (cancel_x, cancel_w, "Отмена", self._asset_picker_cancel, False),
            (apply_x, apply_w, "Применить", self._asset_picker_apply, True),
        ):
            hover = (
                button_x <= self._mouse[0] <= button_x + button_w
                and button_y <= self._mouse[1] <= button_y + button_height
            )
            fill = (
                (4, 180, 214) if hover else (0, 160, 195)
            ) if primary else (
                COL_PANEL_HOVER if hover else COL_PANEL_ALT
            )
            color = (255, 255, 255) if primary else COL_TEXT
            arcade.draw_lbwh_rectangle_filled(
                button_x, button_y, button_w, button_height, fill
            )
            self.text(
                label, button_x + button_w / 2, button_y + button_height / 2,
                color, 12, anchor_x="center", anchor_y="center",
            )
            state["button_rects"].append(
                (button_x, button_y, button_x + button_w, button_y + button_height, action)
            )
        self.text(
            "Esc — отмена · Enter — применить",
            left + 22, button_y + button_height / 2, COL_DIM, 11,
            anchor_y="center",
        )

    def _draw_gallery(self):
        self._modal_background()
        state = self._gallery
        width = min(GALLERY_W, self.width - 60)
        height = min(GALLERY_H, self.height - 60)
        left = (self.width - width) / 2
        bottom = (self.height - height) / 2
        top = bottom + height

        arcade.draw_lbwh_rectangle_filled(left, bottom, width, height, COL_PANEL)
        arcade.draw_lbwh_rectangle_outline(left, bottom, width, height, COL_ACCENT, 1)
        self.text(
            state["title"], left + 22, top - 24, COL_TEXT, 15, bold=True
        )
        self.text(
            f"Найдено: {len(state['filtered'])} · мини-галерея из access · "
            "Enter — выбрать · Esc — отмена",
            left + 22, top - 50, COL_MUTED, 11,
        )

        search_top = top - 82
        search_bottom = search_top - 30
        arcade.draw_lbwh_rectangle_filled(
            left + 22, search_bottom, width - 44, 30, COL_BG
        )
        arcade.draw_lbwh_rectangle_outline(
            left + 22, search_bottom, width - 44, 30, COL_ACCENT, 1
        )
        state["search_rect"] = (
            left + 22, search_bottom, left + width - 22, search_top,
        )
        self.text("Поиск:", left + 32, search_bottom + 15, COL_DIM, 11, anchor_y="center")
        self.text(
            self._truncate(state["query"] + "▏", width - 140, 13),
            left + 90, search_bottom + 15, COL_TEXT, 13, anchor_y="center",
        )

        footer_h = 54
        grid_top = search_bottom - 12
        grid_bottom = bottom + footer_h + 6
        columns = max(
            1, int((width - 44 + GALLERY_GAP) // (GALLERY_TILE_W + GALLERY_GAP))
        )
        columns = min(columns, max(1, len(state["filtered"])))
        grid_width = (
            columns * GALLERY_TILE_W + (columns - 1) * GALLERY_GAP
        )
        grid_left = left + (width - grid_width) / 2
        row_height = GALLERY_TILE_H + GALLERY_GAP
        visible_rows = max(1, int((grid_top - grid_bottom + GALLERY_GAP) // row_height))
        total_rows = max(
            1, math.ceil(len(state["filtered"]) / columns)
        )
        max_scroll = max(0, total_rows - visible_rows)
        state["columns"] = columns
        state["visible_rows"] = visible_rows
        state["scroll"] = _clamp(state.get("scroll", 0), 0, max_scroll)
        state["index"] = _clamp(
            state.get("index", 0), 0, max(0, len(state["filtered"]) - 1)
        )
        state["tile_rects"] = []

        if not state["filtered"]:
            self.text(
                "Ничего не найдено — измените запрос", left + 26,
                grid_top - 20, COL_DIM, 12,
            )
        for row in range(visible_rows):
            for column in range(columns):
                item_index = (state["scroll"] + row) * columns + column
                if item_index >= len(state["filtered"]):
                    break
                item = state["filtered"][item_index]
                tile_left = grid_left + column * (GALLERY_TILE_W + GALLERY_GAP)
                tile_top = grid_top - row * row_height
                tile_bottom = tile_top - GALLERY_TILE_H
                current = item_index == state["index"]
                selected = item["value"] == state["value"]
                hover = (
                    tile_left <= self._mouse[0] <= tile_left + GALLERY_TILE_W
                    and tile_bottom <= self._mouse[1] <= tile_top
                )
                if current:
                    fill = COL_ACCENT_SOFT
                elif hover:
                    fill = COL_PANEL_HOVER
                else:
                    fill = COL_PANEL_ALT if (row + column) % 2 else COL_PANEL
                arcade.draw_lbwh_rectangle_filled(
                    tile_left, tile_bottom, GALLERY_TILE_W, GALLERY_TILE_H, fill
                )
                outline = COL_SELECT if selected else (
                    COL_ACCENT if current else COL_BORDER
                )
                arcade.draw_lbwh_rectangle_outline(
                    tile_left, tile_bottom, GALLERY_TILE_W, GALLERY_TILE_H,
                    outline, 2 if selected else 1,
                )

                preview_w = GALLERY_TILE_W - 16
                preview_h = 96
                preview_bottom = tile_bottom + GALLERY_TILE_H - 8 - preview_h
                if item.get("value") == "None":
                    arcade.draw_lbwh_rectangle_filled(
                        tile_left + 8, preview_bottom, preview_w, preview_h,
                        COL_BG,
                    )
                    self.text(
                        "∅", tile_left + GALLERY_TILE_W / 2,
                        preview_bottom + preview_h / 2, COL_DIM, 30,
                        anchor_x="center", anchor_y="center",
                    )
                else:
                    texture = self._texture(item["value"])
                    texture_w = max(1, int(getattr(texture, "width", 1)))
                    texture_h = max(1, int(getattr(texture, "height", 1)))
                    scale = min(preview_w / texture_w, preview_h / texture_h)
                    draw_w = max(1.0, texture_w * scale)
                    draw_h = max(1.0, texture_h * scale)
                    draw_x = tile_left + (GALLERY_TILE_W - draw_w) / 2
                    draw_y = preview_bottom + (preview_h - draw_h) / 2
                    arcade.draw_texture_rect(
                        texture,
                        arcade.LBWH(draw_x, draw_y, draw_w, draw_h),
                        alpha=255,
                    )
                self.text(
                    self._truncate(item["label"], GALLERY_TILE_W - 12, 10),
                    tile_left + 8, tile_bottom + 28, COL_TEXT, 10,
                )
                self.text(
                    self._truncate(item["subtitle"], GALLERY_TILE_W - 12, 9),
                    tile_left + 8, tile_bottom + 12, COL_DIM, 9,
                )
                state["tile_rects"].append(
                    (tile_left, tile_bottom, tile_left + GALLERY_TILE_W,
                     tile_top, item_index)
                )

        button_height = 32
        button_y = bottom + 12
        none_w = 130
        cancel_w = 112
        state["button_rects"] = []
        for button_x, button_w, label, action, primary in (
            (left + 22, none_w, "Без спрайта", self._gallery_pick_none, False),
            (
                left + width - 22 - cancel_w, cancel_w, "Отмена",
                self._gallery_cancel, False,
            ),
        ):
            hover = (
                button_x <= self._mouse[0] <= button_x + button_w
                and button_y <= self._mouse[1] <= button_y + button_height
            )
            fill = COL_PANEL_HOVER if hover else COL_PANEL_ALT
            arcade.draw_lbwh_rectangle_filled(
                button_x, button_y, button_w, button_height, fill
            )
            self.text(
                label, button_x + button_w / 2, button_y + button_height / 2,
                COL_TEXT, 12, anchor_x="center", anchor_y="center",
            )
            state["button_rects"].append(
                (button_x, button_y, button_x + button_w, button_y + button_height, action)
            )
        self.text(
            "Стрелки — выбор · Enter — выбрать · Esc — отмена",
            left + width / 2, button_y + button_height / 2, COL_DIM, 11,
            anchor_x="center", anchor_y="center",
        )

    # -- действия ---------------------------------------------------------

    def action_new(self):
        self._prompt = {
            "title": "Новый файл",
            "hint": "Путь сцены или префаба. Слово «prefab» в пути создаёт префаб.",
            "buffer": "access/scenes/new_scene.json",
            "on_submit": self._create_new,
        }

    def _create_new(self, path_text):
        path_text = path_text.strip()
        if not path_text:
            raise ValueError("Пустой путь")
        target = resolve_project_path(path_text)
        if target.exists():
            raise ValueError(f"Файл уже существует: {target.name}")
        if "prefab" in path_text.casefold():
            document = EditorDocument.new_prefab(target)
        else:
            document = EditorDocument.new(target)
        self._open_document(document, "Создан новый файл — не забудьте сохранить")

    def _view_center_world(self):
        left, bottom, right, top = self.viewport_rect()
        return self.screen_to_world(
            (left + right) / 2, (bottom + top) / 2
        )

    def action_add_object(self):
        if not self.doc.is_scene:
            self.set_status(
                "Объекты добавляются в сцену; префаб — это уже готовый объект",
                error=True,
            )
            return
        name = self.doc.unique_name("object")
        center_x, center_y = self._view_center_world()
        self._edit = None
        self._constructor = {
            "type": "static_object",
            "values": {
                "name": name,
                "class": name,
                "x": _fmt(center_x),
                "y": _fmt(center_y),
                "layer": "0",
                "sprite": "None",
                "scripts": "",
            },
            "focus": "name",
            "replace": True,
            "error": "",
            "type_rects": [],
            "field_rects": [],
            "button_rects": [],
        }

    def _constructor_fields(self, state=None):
        state = state or self._constructor
        if state is None:
            return []
        return list(OBJECT_FORM_FIELDS.get(state["type"], ()))

    def _constructor_cancel(self):
        self._constructor = None

    def _constructor_submit(self):
        state = self._constructor
        if state is None:
            return
        try:
            object_type = state["type"]
            values = state["values"]
            if "name" in OBJECT_FORM_FIELDS[object_type]:
                name = values.get("name", "").strip()
                if not name:
                    raise ValueError("Имя не может быть пустым")
                if name in self.doc.existing_names():
                    raise ValueError(f"Имя уже занято: {name}")
            data = make_object_from_form(object_type, values)
            index = self.doc.add_object(data)
            self.doc.selection = [index]
            self._constructor = None
            self.set_status(
                f"Добавлен {self.doc.label(index)} "
                f"({OBJECT_TYPE_LABELS.get(object_type, object_type)})",
                ok=True,
            )
        except (TypeError, ValueError) as error:
            state["error"] = str(error)

    def _constructor_text(self, text):
        state = self._constructor
        if state is None:
            return
        key = state.get("focus")
        if key is None:
            return
        if state["replace"]:
            state["values"][key] = text
            state["replace"] = False
        else:
            state["values"][key] = state["values"].get(key, "") + text
        state["error"] = ""

    def _constructor_key(self, key, modifiers):
        state = self._constructor
        if state is None:
            return
        if key == arcade.key.ESCAPE:
            self._constructor_cancel()
            return
        if key == arcade.key.ENTER:
            focus = state.get("focus")
            if focus == "scripts":
                current = [
                    part.strip()
                    for part in state["values"].get("scripts", "").split(",")
                    if part.strip()
                ]
                self._open_scripts_picker(
                    current,
                    lambda values: state["values"].update(
                        scripts=", ".join(values)
                    ),
                )
                return
            if focus == "sprite":
                self._open_sprite_gallery(
                    state["values"].get("sprite", "None"),
                    lambda value: state["values"].update(sprite=value),
                )
                return
            self._constructor_submit()
            return
        if key == arcade.key.BACKSPACE:
            state["replace"] = False
            focus = state.get("focus")
            if focus is not None:
                state["values"][focus] = state["values"].get(focus, "")[:-1]
                state["error"] = ""
            return
        if key in (arcade.key.TAB, arcade.key.UP, arcade.key.DOWN):
            fields = self._constructor_fields()
            if not fields:
                return
            focus = state.get("focus")
            position = fields.index(focus) if focus in fields else 0
            backward = key == arcade.key.UP or (
                key == arcade.key.TAB
                and modifiers & arcade.key.MOD_SHIFT
            )
            position += -1 if backward else 1
            state["focus"] = fields[position % len(fields)]
            state["replace"] = True
            state["error"] = ""

    def _open_component_form(self, index, name):
        values = self.doc.component_values(index, name)
        if not values:
            self.set_status(
                f"У компонента {name} нет параметров в теле класса",
                error=True,
            )
            return
        base = self.doc.component_base_values(index, name)
        self._edit = None
        self._component_form = {
            "index": index,
            "name": name,
            "fields": list(values),
            "buffers": {
                property_name: format_component_value(value)
                for property_name, value in values.items()
            },
            "current": dict(values),
            "defaults": base,
            "default_text": {
                property_name: format_component_value(value)
                for property_name, value in base.items()
            },
            "explicit": {
                property_name for property_name in values
                if self.doc.has_component_property(
                    index, name, property_name
                )
            },
            "focus": next(iter(values), None),
            "replace": True,
            "error": "",
            "field_rects": [],
            "button_rects": [],
            "scroll": 0,
            "visible": 0,
        }

    def _component_form_cancel(self):
        self._component_form = None

    def _component_form_reset(self):
        state = self._component_form
        if state is None:
            return
        for property_name in state["fields"]:
            if property_name in state["default_text"]:
                state["buffers"][property_name] = state["default_text"][
                    property_name
                ]
        state["error"] = ""

    def _component_form_submit(self):
        state = self._component_form
        if state is None:
            return
        values = {}
        try:
            for property_name in state["fields"]:
                if property_name in state["defaults"]:
                    default = state["defaults"][property_name]
                else:
                    default = state["current"].get(property_name)
                values[property_name] = parse_component_value(
                    state["buffers"].get(property_name, ""), default
                )
        except (TypeError, ValueError) as error:
            state["error"] = str(error)
            return
        index = state["index"]
        name = state["name"]
        try:
            self.doc.set_component_properties(
                index, name, values, state["defaults"]
            )
        except ValueError as error:
            state["error"] = str(error)
            return
        self._component_form = None
        self._after_field_change(index)
        self.set_status(f"Параметры {name} сохранены", ok=True)

    def _component_form_text(self, text):
        state = self._component_form
        if state is None:
            return
        key = state.get("focus")
        if key is None:
            return
        if state["replace"]:
            state["buffers"][key] = text
            state["replace"] = False
        else:
            state["buffers"][key] = state["buffers"].get(key, "") + text
        state["error"] = ""

    def _component_form_key(self, key, modifiers):
        state = self._component_form
        if state is None:
            return
        if key == arcade.key.ESCAPE:
            self._component_form_cancel()
            return
        if key == arcade.key.ENTER:
            self._component_form_submit()
            return
        if key == arcade.key.BACKSPACE:
            state["replace"] = False
            focus = state.get("focus")
            if focus is not None:
                state["buffers"][focus] = state["buffers"].get(focus, "")[:-1]
                state["error"] = ""
            return
        if key in (arcade.key.TAB, arcade.key.UP, arcade.key.DOWN):
            fields = state["fields"]
            if not fields:
                return
            focus = state.get("focus")
            position = fields.index(focus) if focus in fields else 0
            backward = key == arcade.key.UP or (
                key == arcade.key.TAB
                and modifiers & arcade.key.MOD_SHIFT
            )
            position += -1 if backward else 1
            state["focus"] = fields[position % len(fields)]
            state["replace"] = True
            state["error"] = ""

    def _component_form_press(self, x, y, button):
        state = self._component_form
        if state is None:
            return
        for left, bottom, right, top, action in state.get("button_rects", ()):
            if left <= x <= right and bottom <= y <= top:
                action()
                return
        for (left, bottom, right, top), key in state.get("field_rects", ()):
            if left <= x <= right and bottom <= y <= top:
                if button == arcade.MOUSE_BUTTON_MIDDLE:
                    if key in state["default_text"]:
                        state["buffers"][key] = state["default_text"][key]
                        state["error"] = ""
                    return
                if button != arcade.MOUSE_BUTTON_LEFT:
                    return
                state["focus"] = key
                state["replace"] = True
                state["error"] = ""
                return

    def _component_form_scroll(self, scroll_y):
        state = self._component_form
        if state is None:
            return
        visible = max(1, int(state.get("visible", 1)))
        maximum = max(0, len(state["fields"]) - visible)
        state["scroll"] = _clamp(
            state.get("scroll", 0) - int(scroll_y), 0, maximum
        )

    def _constructor_press(self, x, y, button):
        state = self._constructor
        if state is None or button != arcade.MOUSE_BUTTON_LEFT:
            return
        for (left, bottom, right, top), object_type in state["type_rects"]:
            if left <= x <= right and bottom <= y <= top:
                if state["type"] != object_type:
                    state["type"] = object_type
                    fields = self._constructor_fields()
                    state["focus"] = fields[0] if fields else None
                    state["replace"] = True
                    state["error"] = ""
                return
        for (left, bottom, right, top), field_name in state["field_rects"]:
            if left <= x <= right and bottom <= y <= top:
                if field_name in ("scripts", "sprite"):
                    state["focus"] = field_name
                    state["replace"] = True
                    state["error"] = ""
                if field_name == "scripts":
                    current = [
                        part.strip()
                        for part in state["values"].get("scripts", "").split(",")
                        if part.strip()
                    ]
                    self._open_scripts_picker(
                        current,
                        lambda values: state["values"].update(
                            scripts=", ".join(values)
                        ),
                    )
                    return
                if field_name == "sprite":
                    self._open_sprite_gallery(
                        state["values"].get("sprite", "None"),
                        lambda value: state["values"].update(sprite=value),
                    )
                    return
                state["focus"] = field_name
                state["replace"] = True
                state["error"] = ""
                return
        for (left, bottom, right, top), action in state["button_rects"]:
            if left <= x <= right and bottom <= y <= top:
                action()
                return

    def action_open(self):
        items = []
        for folder, tag in (
            (PROJECT_DIR / "access" / "scenes", "сцена"),
            (PROJECT_DIR / "access" / "prefabs", "префаб"),
        ):
            if not folder.is_dir():
                continue
            for path in sorted(folder.glob("*.json")):
                items.append(
                    (path.name, f"{tag} · {project_relative(path)}", path)
                )
        if not items:
            self.set_status("Нет файлов сцен или префабов", error=True)
            return
        self._picker = {"items": items, "index": 0, "scroll": 0}

    def _open_picker_item(self):
        picker = self._picker
        if not picker or not picker["items"]:
            return
        _name, _subtitle, path = picker["items"][picker["index"]]
        try:
            document = EditorDocument.load(path)
        except Exception as error:
            self.set_status(f"Не удалось открыть: {error}", error=True)
            self._picker = None
            return
        self._picker = None
        self._open_document(document)

    def action_save(self):
        if self.doc.path is None:
            self.action_save_as()
            return
        self._save_current()

    def action_save_as(self):
        default = (
            project_relative(self.doc.path)
            if self.doc.path is not None
            else "access/scenes/new_scene.json"
        )
        self._prompt = {
            "title": "Сохранить как",
            "hint": "Путь относительно каталога проекта",
            "buffer": default,
            "on_submit": self._save_as,
        }

    def _save_as(self, path_text):
        path_text = path_text.strip()
        if not path_text:
            raise ValueError("Пустой путь")
        self.doc.save(path_text, force=self._force_save)
        self._force_save = False
        self.set_status(f"Сохранено: {self.doc.title}", ok=True)
        self._library_refresh()
        self._save_recovery()

    def _save_current(self):
        try:
            self.doc.save(force=self._force_save)
        except ValueError as error:
            if "не проходит проверку" in str(error) and not self._force_save:
                self._force_save = True
                self.set_status(
                    f"{error} — Ctrl+S ещё раз, чтобы сохранить всё равно",
                    error=True, seconds=12.0,
                )
                return
            self.set_status(str(error), error=True, seconds=8.0)
            return
        self._force_save = False
        self.set_status(f"Сохранено: {self.doc.title}", ok=True)
        self._library_refresh()
        self._save_recovery()

    def action_test(self):
        """Сохраняет сцену и запускает её в отладочном режиме движка."""

        if not self.doc.is_scene:
            self.set_status(
                "Тест запускается только для сцены, не для префаба",
                error=True,
            )
            return
        if self.doc.path is None:
            self._prompt = {
                "title": "Запустить тест",
                "hint": "Сцена будет сохранена и открыта в движке с F2/F3.",
                "buffer": "access/scenes/new_scene.json",
                "on_submit": self._save_and_test,
            }
            return
        self._save_and_test()

    def action_online(self):
        """Открывает настройку сетевой игры для текущей сцены."""

        if not self.doc.is_scene:
            self.set_status(
                "Онлайн запускается только для сцены, не для префаба",
                error=True,
            )
            return
        if self.doc.path is None:
            self._prompt = {
                "title": "Сохранить сцену для онлайна",
                "hint": "Сцена будет сохранена, затем откроется настройка сети.",
                "buffer": "access/scenes/new_scene.json",
                "on_submit": self._save_then_online,
            }
            return
        self._open_online()

    def _open_online(self):
        self._online = {
            "mode": "host",
            "host": "127.0.0.1",
            "port": "7777",
            "name": "player",
            "max_players": "8",
            "focus": 0,
            "replace": True,
            "error": "",
        }
        self._online_buttons = []

    def _save_then_online(self, path_text):
        path_text = (path_text or "").strip()
        if not path_text:
            raise ValueError("Пустой путь")
        self.doc.save(path_text)
        self._force_save = False
        self._library_refresh()
        self._open_online()

    def _save_and_test(self, path_text=None):
        path_text = (path_text or "").strip() or None
        try:
            target = (
                self.doc.save(path_text) if path_text
                else self.doc.save()
            )
        except (TypeError, ValueError, OSError) as error:
            self.set_status(
                f"Тест не запущен: {error}", error=True, seconds=12.0
            )
            return
        self._force_save = False
        self._library_refresh()
        self._launch_test(target)

    def _launch_command(self, command, label, title):
        try:
            process = subprocess.Popen(
                command,
                cwd=str(PROJECT_DIR),
            )
        except OSError as error:
            self.set_status(
                f"Не удалось запустить {label.lower()}: {error}",
                error=True, seconds=10.0,
            )
            return
        self._test_process = process
        self._process_label = label
        self.set_status(
            f"{label} запущен: {title} (PID {process.pid})",
            ok=True, seconds=8.0,
        )

    def _launch_test(self, path):
        self._launch_command(
            build_debug_command(path), "Тест", self.doc.title
        )

    def action_create_prefab(self):
        if not self.doc.is_scene or len(self.doc.selection) != 1:
            return
        index = self.doc.selection[0]
        name = "".join(
            character if character.isalnum() or character in "-_" else "_"
            for character in self.doc.label(index)
        )
        self._prompt = {
            "title": "Вынести объект в префаб",
            "hint": "Будет создан JSON-префаб, а в сцене останется ссылка на него.",
            "buffer": f"access/prefabs/{name}.json",
            "on_submit": lambda text: self._create_prefab(index, text),
        }

    def _create_prefab(self, index, path_text):
        path_text = path_text.strip()
        if not path_text:
            raise ValueError("Пустой путь")
        relative = self.doc.create_prefab(index, path_text, overwrite=True)
        self.set_status(f"Объект вынесен в префаб: {relative}", ok=True)
        self._library_refresh()

    def action_duplicate(self):
        try:
            self.doc.duplicate()
        except ValueError as error:
            self.set_status(str(error), error=True)
            return
        self.set_status("Объекты продублированы", ok=True)

    def action_delete(self):
        try:
            count = self.doc.delete()
        except ValueError as error:
            self.set_status(str(error), error=True)
            return
        if count:
            self.set_status(f"Удалено объектов: {count}", ok=True)

    def action_undo(self):
        if self.doc.undo():
            self.set_status("Отменено", ok=True)
        else:
            self.set_status("Отменять нечего")

    def action_redo(self):
        if self.doc.redo():
            self.set_status("Повторено", ok=True)
        else:
            self.set_status("Повторять нечего")

    def action_validate(self):
        errors = self.doc.validate()
        if not errors:
            self.set_status("Проверка пройдена: ошибок нет", ok=True)
            return
        head = " · ".join(errors[:2])
        tail = f" (всего {len(errors)})" if len(errors) > 2 else ""
        self.set_status(f"Ошибки: {head}{tail}", error=True, seconds=10.0)

    def action_help(self):
        self._help = True
        self._help_scroll = 0

    # -- правка полей -----------------------------------------------------

    def _set_axis(self, index, axis, text):
        position = self.doc.position(index)
        if position is None:
            raise ValueError("У объекта нет позиции")
        value = parse_number(text, "X" if axis == 0 else "Y")
        x, y = position
        if axis == 0:
            new_x, new_y = value, y
        else:
            new_x, new_y = x, value
        delta_x, delta_y = new_x - x, new_y - y

        targets = self.doc.drag_indices([index])
        self.doc.begin_edit()
        for target in targets:
            target_position = self.doc.position(target)
            if target_position is None:
                continue
            if target == index:
                target_x, target_y = new_x, new_y
            else:
                target_x = target_position[0] + delta_x
                target_y = target_position[1] + delta_y
            self.doc.set_position(
                target, target_x, target_y, snapshot=False
            )
            self._move_sprite(target, target_x, target_y)

    def _set_number(self, index, path, text):
        self.doc.set_field(index, path, parse_number(text))

    def _set_parent(self, index, text):
        text = text.strip()
        if not text:
            self.doc.clear_parent(index)
            return
        self.doc.set_parent_name(index, text)

    def _cycle_network_axis(self, index, axis):
        """Переключает ось ``scripting.network`` на следующую совместимую опцию.

        Сетевые роли — фиксированный набор значений, поэтому ввод с
        клавиатуры здесь не нужен: клик по строке перебирает готовые
        варианты.  Несовместимые комбинации пропускаются, а если таких нет,
        в статусбар выводится причина.
        """

        from net.directives import (
            AXIS_VALUES,
            DEFAULT_NETWORK,
            parse_network_directives,
        )

        view = self.doc.view(index)
        scripting = view.get("scripting")
        network = (
            dict(scripting.get("network") or {})
            if isinstance(scripting, dict) else {}
        )
        values = dict(DEFAULT_NETWORK)
        values.update(network)
        options = list(AXIS_VALUES[axis])
        current = values.get(axis)
        if current in options:
            start = options.index(current)
            order = options[start + 1:] + options[:start + 1]
        else:
            order = list(options)

        last_error = None
        for candidate in order:
            if candidate == current:
                continue
            trial = dict(values)
            trial[axis] = candidate
            try:
                parse_network_directives(trial)
            except (TypeError, ValueError) as error:
                last_error = error
                continue
            network[axis] = candidate
            self.doc.set_field(index, ("scripting", "network"), network)
            self._after_field_change(index)
            self.set_status(
                f"{axis} → {candidate}", ok=True, seconds=2.0
            )
            return
        self.set_status(
            str(last_error) if last_error
            else f"{axis}: нет других значений",
            error=True, seconds=6.0,
        )

    def _set_trigger_filter(self, index, field_name, text):
        values = [part.strip() for part in text.split(",") if part.strip()]
        self.doc.set_trigger_filter(index, field_name, values)

    def _start_edit(self, index, row):
        self._edit = {
            "index": index,
            "key": row["key"],
            "buffer": str(row["value"]),
            "replace": True,
            "apply": row["apply"],
        }

    def _commit_edit(self):
        edit = self._edit
        self._edit = None
        if edit is None:
            return
        try:
            edit["apply"](edit["buffer"].strip())
        except Exception as error:
            self.set_status(f"Не удалось изменить: {error}", error=True)
            return
        self._after_field_change(edit["index"])

    def _after_field_change(self, index):
        """Пересобрать отображение объекта после правки без поля ввода.

        Галерея спрайтов, выбор скриптов и компонентов пишут документ напрямую,
        поэтому обычный путь через ``_commit_edit`` их не видит: без пометки
        объект остался бы с прежним спрайтом или плейсхолдером.
        """

        self._dirty_indices.add(index)
        position = self.doc.position(index)
        if position is not None:
            self._move_sprite(index, *position)

    def _apply_field(self, index, path, value):
        self.doc.set_field(index, path, value)
        self._after_field_change(index)

    def _cancel_edit(self):
        self._edit = None

    def _nudge(self, dx, dy):
        movable = [
            index for index in self.doc.drag_indices(self.doc.selection)
            if self.doc.position(index) is not None
        ]
        if not movable:
            return
        self.doc.begin_edit()
        for index in movable:
            x, y = self.doc.position(index)
            self.doc.set_position(index, x + dx, y + dy, snapshot=False)
            self._move_sprite(index, x + dx, y + dy)

    # -- ввод -------------------------------------------------------------

    def on_update(self, delta_time):
        title = f"pyengine · редактор — {self.doc.title}"
        if title != self._window_title:
            self._window_title = title
            try:
                self.set_caption(title)
            except Exception:
                pass
        if self._test_process is not None:
            code = self._test_process.poll()
            if code is not None:
                self._test_process = None
                self.set_status(
                    f"{self._process_label} завершён (код {code})",
                    ok=code == 0,
                    error=code != 0,
                    seconds=6.0,
                )
        self._sync()
        self._maybe_save_recovery()

    def on_close(self):
        self._save_recovery()
        for name in list(self._panel_windows):
            self._close_panel_window(name)
        super().on_close()

    def on_mouse_motion(self, x, y, dx, dy):
        self._mouse = (x, y)

    def on_mouse_press(self, x, y, button, modifiers):
        self._mouse = (x, y)
        self._file_editor_selecting = False
        if self._help:
            self._help = False
            return
        if self._online is not None:
            if button == arcade.MOUSE_BUTTON_LEFT:
                self._online_press(x, y)
            return
        if self._prompt is not None:
            return
        if self._component_form is not None:
            self._component_form_press(x, y, button)
            return
        if self._asset_picker is not None:
            self._asset_picker_press(x, y)
            return
        if self._gallery is not None:
            self._gallery_press(x, y)
            return
        if self._constructor is not None:
            self._constructor_press(x, y, button)
            return
        if self._picker is not None:
            self._picker_press(x, y)
            return
        if self._edit is not None:
            self._commit_edit()

        if self._library_context is not None:
            self._library_context_press(x, y)
            return
        if (
            button == arcade.MOUSE_BUTTON_LEFT
            and self._library_resize_edge_at(x, y)
        ):
            self._library_resize = {
                "start_y": y,
                "start_height": self._library_height,
            }
            return
        if self._in_library(x, y):
            self._library_press(x, y, button, modifiers)
            return

        panel = self._panel_at(x, y)
        resize = (
            self.panels.resize_edge_at(x, y)
            if button == arcade.MOUSE_BUTTON_LEFT else None
        )
        if resize is not None and (panel is None or panel == resize):
            self._resize = resize
            return
        if panel is not None:
            self._panel_press(panel, x, y, button, modifiers)
            return

        for (left, bottom, right, top), action, enabled in self._buttons:
            if left <= x <= right and bottom <= y <= top:
                if enabled:
                    action()
                return

        if not self.in_viewport(x, y):
            return

        if button in (arcade.MOUSE_BUTTON_MIDDLE, arcade.MOUSE_BUTTON_RIGHT):
            self._pan = (x, y, self.cam_x, self.cam_y)
            return

        if button != arcade.MOUSE_BUTTON_LEFT:
            return

        world_x, world_y = self.screen_to_world(x, y)
        selected = self._single_selection()
        if selected is not None:
            vertex = self._contour_vertex_at(world_x, world_y)
            if modifiers & arcade.key.MOD_ALT:
                if vertex is not None:
                    self._delete_contour_vertex(selected, vertex)
                    return
            elif vertex is not None:
                self._begin_vertex_drag(selected, vertex)
                return
            if modifiers & arcade.key.MOD_CTRL:
                edge = self._contour_edge_at(world_x, world_y)
                if edge is not None:
                    self._insert_contour_vertex(selected, *edge)
                    return

        index = self._hit_test(world_x, world_y)
        if index is None:
            if not (modifiers & arcade.key.MOD_SHIFT):
                self.doc.selection = []
            self._box = [world_x, world_y, world_x, world_y]
            return

        if self._file_editor is not None:
            self._close_file_editor()
        if modifiers & arcade.key.MOD_SHIFT:
            self.doc.select(index, add=True)
        elif index not in self.doc.selection:
            self.doc.select(index)
        self._begin_drag(world_x, world_y)

    def _begin_drag(self, world_x, world_y):
        items = {}
        for index in self.doc.drag_indices(self.doc.selection):
            position = self.doc.position(index)
            if position is not None:
                items[index] = position
        if not items:
            return
        self._drag = {
            "start": (world_x, world_y),
            "items": items,
            "snapshot": False,
        }

    def on_mouse_drag(self, x, y, dx, dy, buttons, modifiers):
        self._mouse = (x, y)
        if self._file_editor is not None and self._file_editor_selecting:
            self._file_editor_drag(x, y)
            return
        if self._library_resize is not None:
            start_y = self._library_resize["start_y"]
            start_height = self._library_resize["start_height"]
            maximum = self._library_max_height()
            self._library_height = int(_clamp(
                start_height + (y - start_y),
                LIBRARY_MIN_H,
                maximum,
            ))
            self.panels.margin_bottom = STATUS_H + self._library_height
            self._library_clamp_scroll()
            return
        if self._resize is not None:
            self.panels.resize_to(self._resize, x)
            return
        if self._panel_drag is not None:
            self._panel_drag_move(x, y)
            return
        if self._vertex_drag is not None:
            world_x, world_y = self.screen_to_world(x, y)
            self._drag_contour_vertex(world_x, world_y)
            return
        if self._library_drag is not None:
            start_x, start_y = self._library_drag["start"]
            if not self._library_drag["moved"]:
                if abs(x - start_x) + abs(y - start_y) < LIBRARY_DRAG_THRESHOLD:
                    return
                self._library_drag["moved"] = True
            return
        if self._hier_drag is not None:
            start_x, start_y = self._hier_drag["start"]
            if not self._hier_drag["moved"]:
                if abs(x - start_x) + abs(y - start_y) < 4:
                    return
                self._hier_drag["moved"] = True
            target = self._hier_row_at(y)
            dragged = self._hier_drag["index"]
            self._hier_drop = target if target != dragged else None
            return
        if self._pan is not None:
            # ``dx``/``dy`` — смещение с прошлого события, а не с момента
            # захвата.  Если считать камеру от них, она будет дёргаться назад
            # на каждом кадре.  Берём полное смещение курсора от точки нажатия.
            start_x, start_y, start_cam_x, start_cam_y = self._pan
            self.cam_x = start_cam_x - (x - start_x) / self.cam_zoom
            self.cam_y = start_cam_y - (y - start_y) / self.cam_zoom
            return
        if self._box is not None:
            world_x, world_y = self.screen_to_world(x, y)
            self._box[2], self._box[3] = world_x, world_y
            return
        if self._drag is None:
            return

        world_x, world_y = self.screen_to_world(x, y)
        delta_x = world_x - self._drag["start"][0]
        delta_y = world_y - self._drag["start"][1]
        if not self._drag["snapshot"]:
            if abs(delta_x) < 1e-9 and abs(delta_y) < 1e-9:
                return
            self.doc.begin_edit()
            self._drag["snapshot"] = True
        for index, (start_x, start_y) in self._drag["items"].items():
            self.doc.set_position(
                index, start_x + delta_x, start_y + delta_y, snapshot=False
            )
            self._move_sprite(index, start_x + delta_x, start_y + delta_y)

    def on_mouse_release(self, x, y, button, modifiers):
        self._file_editor_selecting = False
        if self._library_drag is not None and button == arcade.MOUSE_BUTTON_LEFT:
            self._library_release(x, y)
        if self._library_resize is not None:
            self._library_resize = None
        if self._resize is not None:
            self._resize = None
        if self._hier_drag is not None and button == arcade.MOUSE_BUTTON_LEFT:
            self._hier_release(x, y)
        if (
            self._panel_drag is not None
            and button == arcade.MOUSE_BUTTON_LEFT
        ):
            self._panel_release()
        self._pan = None
        self._drag = None
        self._vertex_drag = None
        if self._box is not None:
            x0, y0, x1, y1 = self._box
            self._box = None
            if abs(x1 - x0) > 2 or abs(y1 - y0) > 2:
                found = self.doc.hit_test_box(
                    min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)
                )
                if modifiers & arcade.key.MOD_SHIFT:
                    merged = list(self.doc.selection)
                    for index in found:
                        if index not in merged:
                            merged.append(index)
                    self.doc.selection = merged
                else:
                    self.doc.selection = found

    def on_mouse_scroll(self, x, y, scroll_x, scroll_y):
        if self._pan is not None:
            # Пока камера «схвачена» СКМ/ПКМ, колесо не должно менять
            # масштаб: иначе точка захвата уезжает под курсором.
            return
        if self._help:
            maximum = self._help_max_scroll()
            self._help_scroll = int(_clamp(
                self._help_scroll - int(scroll_y), 0, maximum
            ))
            return
        if self._online is not None:
            return
        if self._component_form is not None:
            self._component_form_scroll(scroll_y)
            return
        if self._asset_picker is not None:
            state = self._asset_picker
            rows = max(1, int(state.get("rows", 10)))
            maximum = max(0, len(state["filtered"]) - rows)
            state["scroll"] = _clamp(
                state.get("scroll", 0) - int(scroll_y), 0, maximum
            )
            return
        if self._gallery is not None:
            state = self._gallery
            columns = max(1, int(state.get("columns", 1)))
            visible = max(1, int(state.get("visible_rows", 1)))
            total_rows = max(1, math.ceil(len(state["filtered"]) / columns))
            maximum = max(0, total_rows - visible)
            state["scroll"] = _clamp(
                state.get("scroll", 0) - int(scroll_y), 0, maximum
            )
            return
        if self._constructor is not None:
            return
        if self._picker is not None:
            self._picker["index"] = _clamp(
                self._picker["index"] - int(scroll_y),
                0, max(0, len(self._picker["items"]) - 1),
            )
            self._follow_picker_scroll()
            return
        if self._library_context is not None:
            return
        if self._in_library(x, y):
            maximum = max(
                0,
                self._library_content_rows() - self._library_visible_rows(),
            )
            self._library_scroll = int(_clamp(
                self._library_scroll - int(scroll_y), 0, maximum
            ))
            return
        panel = self._panel_at(x, y)
        if panel == PANEL_HIERARCHY:
            self._hier_scroll = max(0, self._hier_scroll - int(scroll_y))
            return
        if panel == PANEL_INSPECTOR and self._file_editor is not None:
            self._file_editor_scroll(scroll_y)
            return
        if panel is not None:
            return
        if not self.in_viewport(x, y):
            return

        before = self.screen_to_world(x, y)
        factor = 1.15 ** scroll_y
        self.cam_zoom = _clamp(self.cam_zoom * factor, MIN_ZOOM, MAX_ZOOM)
        after = self.screen_to_world(x, y)
        self.cam_x += before[0] - after[0]
        self.cam_y += before[1] - after[1]

    # -- выбор ассетов ----------------------------------------------------

    @staticmethod
    def _asset_label(path):
        return Path(str(path)).name or str(path)

    def _open_scripts_picker(self, current, on_apply):
        assets = scan_access_assets()
        component_paths = set(assets["components"])
        items = []
        seen = set()
        for path in assets["scripts"]:
            if path in seen:
                continue
            seen.add(path)
            tag = "компонент" if path in component_paths else "скрипт"
            items.append({
                "value": path,
                "label": self._asset_label(path),
                "subtitle": f"{tag} · {path}",
            })
        for path in current:
            path = str(path)
            if not path or path in seen:
                continue
            seen.add(path)
            items.append({
                "value": path,
                "label": self._asset_label(path),
                "subtitle": f"текущий · {path}",
            })
        self._asset_picker = {
            "title": "Скрипты",
            "items": items,
            "selected": [str(path) for path in current],
            "query": "",
            "filtered": [],
            "index": 0,
            "scroll": 0,
            "row_rects": [],
            "button_rects": [],
            "on_apply": on_apply,
        }
        self._asset_picker_refresh()

    def _open_components_picker(self, index, current):
        assets = scan_access_assets()
        items = []
        seen = set()
        for path in assets["components"]:
            name = Path(path).stem
            if name in seen:
                continue
            seen.add(name)
            items.append({
                "value": name,
                "label": name,
                "subtitle": path,
            })
        for name in current:
            name = str(name)
            if not name or name in seen:
                continue
            seen.add(name)
            items.append({
                "value": name,
                "label": name,
                "subtitle": "текущий компонент",
            })

        def apply(names):
            added = [
                str(name).strip() for name in names
                if str(name).strip() and str(name).strip() not in current
            ]
            changed = self.doc.set_components(index, names)
            self._after_field_change(index)
            if not changed:
                return
            for name in added:
                if component_defaults(name):
                    self._open_component_form(index, name)
                    break

        self._asset_picker = {
            "title": "Компоненты",
            "items": items,
            "selected": [str(name) for name in current],
            "query": "",
            "filtered": [],
            "index": 0,
            "scroll": 0,
            "row_rects": [],
            "button_rects": [],
            "on_apply": apply,
        }
        self._asset_picker_refresh()

    def _asset_picker_refresh(self):
        state = self._asset_picker
        if state is None:
            return
        query = state.get("query", "").strip().casefold()
        terms = query.split()
        state["filtered"] = [
            item for item in state["items"]
            if all(
                term in (
                    f"{item['value']} {item['label']} {item['subtitle']}"
                ).casefold()
                for term in terms
            )
        ]
        state["index"] = 0
        state["scroll"] = 0
        self._asset_picker_follow()

    def _asset_picker_follow(self):
        state = self._asset_picker
        if state is None:
            return
        rows = max(1, int(state.get("rows", 10)))
        index = state.get("index", 0)
        if index < state.get("scroll", 0):
            state["scroll"] = index
        elif index >= state.get("scroll", 0) + rows:
            state["scroll"] = index - rows + 1

    def _asset_picker_toggle(self, item_index=None):
        state = self._asset_picker
        if state is None or not state["filtered"]:
            return
        if item_index is None:
            item_index = state["index"]
        item_index = _clamp(item_index, 0, len(state["filtered"]) - 1)
        value = state["filtered"][item_index]["value"]
        if value in state["selected"]:
            state["selected"].remove(value)
        else:
            state["selected"].append(value)
        state["index"] = item_index

    def _asset_picker_apply(self):
        state = self._asset_picker
        self._asset_picker = None
        if state is None:
            return
        try:
            state["on_apply"](list(state["selected"]))
        except Exception as error:
            self.set_status(f"Не удалось применить: {error}", error=True, seconds=8.0)

    def _asset_picker_cancel(self):
        self._asset_picker = None

    def _open_sprite_gallery(self, current, on_pick):
        assets = scan_access_assets()
        current = str(current or "None")
        items = [{
            "value": "None",
            "label": "Без спрайта",
            "subtitle": "None",
        }]
        seen = {"None"}
        for path in assets["images"]:
            seen.add(path)
            items.append({
                "value": path,
                "label": self._asset_label(path),
                "subtitle": path,
            })
        if current not in seen:
            items.append({
                "value": current,
                "label": self._asset_label(current),
                "subtitle": f"текущий · {current}",
            })
        self._gallery = {
            "title": "Спрайт",
            "items": items,
            "value": current,
            "query": "",
            "filtered": [],
            "index": 0,
            "scroll": 0,
            "tile_rects": [],
            "button_rects": [],
            "on_pick": on_pick,
        }
        self._gallery_refresh()
        for position, item in enumerate(self._gallery["filtered"]):
            if item["value"] == current:
                self._gallery["index"] = position
                break

    def _gallery_refresh(self):
        state = self._gallery
        if state is None:
            return
        query = state.get("query", "").strip().casefold()
        terms = query.split()
        state["filtered"] = [
            item for item in state["items"]
            if all(
                term in (
                    f"{item['value']} {item['label']} {item['subtitle']}"
                ).casefold()
                for term in terms
            )
        ]
        state["index"] = 0
        state["scroll"] = 0

    def _gallery_follow(self):
        state = self._gallery
        if state is None:
            return
        columns = max(1, int(state.get("columns", 1)))
        visible_rows = max(1, int(state.get("visible_rows", 1)))
        row = state.get("index", 0) // columns
        if row < state.get("scroll", 0):
            state["scroll"] = row
        elif row >= state.get("scroll", 0) + visible_rows:
            state["scroll"] = row - visible_rows + 1

    def _gallery_pick(self, value):
        state = self._gallery
        self._gallery = None
        if state is None:
            return
        try:
            state["on_pick"](value)
        except Exception as error:
            self.set_status(f"Не удалось выбрать: {error}", error=True, seconds=8.0)

    def _gallery_pick_none(self):
        self._gallery_pick("None")

    def _gallery_cancel(self):
        self._gallery = None

    def _asset_picker_press(self, x, y):
        state = self._asset_picker
        if state is None:
            return
        search = state.get("search_rect")
        if search and search[0] <= x <= search[2] and search[1] <= y <= search[3]:
            state["search_focus"] = True
            return
        for left, bottom, right, top, action in state.get("button_rects", ()):
            if left <= x <= right and bottom <= y <= top:
                action()
                return
        for left, bottom, right, top, item_index in state.get("row_rects", ()):
            if left <= x <= right and bottom <= y <= top:
                state["index"] = item_index
                self._asset_picker_toggle(item_index)
                return

    def _gallery_press(self, x, y):
        state = self._gallery
        if state is None:
            return
        search = state.get("search_rect")
        if search and search[0] <= x <= search[2] and search[1] <= y <= search[3]:
            return
        for left, bottom, right, top, action in state.get("button_rects", ()):
            if left <= x <= right and bottom <= y <= top:
                action()
                return
        for left, bottom, right, top, item_index in state.get("tile_rects", ()):
            if left <= x <= right and bottom <= y <= top:
                state["index"] = item_index
                item = state["filtered"][item_index]
                self._gallery_pick(item["value"])
                return

    def _asset_picker_key(self, key):
        state = self._asset_picker
        if state is None:
            return
        if key == arcade.key.ESCAPE:
            self._asset_picker_cancel()
            return
        if key == arcade.key.ENTER:
            self._asset_picker_apply()
            return
        if key == arcade.key.SPACE:
            self._asset_picker_toggle()
            return
        if key == arcade.key.BACKSPACE:
            state["query"] = state.get("query", "")[:-1]
            self._asset_picker_refresh()
            return
        if key == arcade.key.UP:
            state["index"] = max(0, state.get("index", 0) - 1)
            self._asset_picker_follow()
            return
        if key == arcade.key.DOWN:
            state["index"] = min(
                max(0, len(state["filtered"]) - 1),
                state.get("index", 0) + 1,
            )
            self._asset_picker_follow()
            return

    def _gallery_key(self, key):
        state = self._gallery
        if state is None:
            return
        if key == arcade.key.ESCAPE:
            self._gallery_cancel()
            return
        if key == arcade.key.ENTER:
            if state["filtered"]:
                self._gallery_pick(state["filtered"][state["index"]]["value"])
            return
        if key == arcade.key.BACKSPACE:
            state["query"] = state.get("query", "")[:-1]
            self._gallery_refresh()
            return
        columns = max(1, int(state.get("columns", 1)))
        if key in (arcade.key.LEFT, arcade.key.RIGHT):
            delta = -1 if key == arcade.key.LEFT else 1
            state["index"] = _clamp(
                state.get("index", 0) + delta,
                0, max(0, len(state["filtered"]) - 1),
            )
            self._gallery_follow()
        elif key in (arcade.key.UP, arcade.key.DOWN):
            delta = -columns if key == arcade.key.UP else columns
            state["index"] = _clamp(
                state.get("index", 0) + delta,
                0, max(0, len(state["filtered"]) - 1),
            )
            self._gallery_follow()

    def _follow_picker_scroll(self):
        picker = self._picker
        rows = picker.get("rows", 10)
        if picker["index"] < picker["scroll"]:
            picker["scroll"] = picker["index"]
        elif picker["index"] >= picker["scroll"] + rows:
            picker["scroll"] = picker["index"] - rows + 1

    def _picker_press(self, x, y):
        picker = self._picker
        for row_bottom, row_top, item_index in picker.get("row_rects", []):
            if row_bottom <= y <= row_top:
                picker["index"] = item_index
                self._open_picker_item()
                return
        self._picker = None

    def _panel_at(self, x, y):
        name = self.panels.panel_at(x, y)
        # Панели в отдельных окнах ОС не перехватывают клики главного окна.
        if name in self._panel_windows:
            return None
        return name

    def _in_panel_title(self, name, x, y):
        left, _bottom, right, top = self._panel_rect(name)
        return left <= x <= right and top - HEADER_H <= y <= top

    def _panel_button_hit(self, name, x, y):
        left, bottom, right, top = self._panel_button_rect(
            self._panel_rect(name)
        )
        return left <= x <= right and bottom <= y <= top

    @staticmethod
    def _panel_name(name):
        return "Список объектов" if name == PANEL_HIERARCHY else "Инспектор"

    def _panel_press(self, name, x, y, button, modifiers):
        if self.panels.is_floating(name):
            self.panels.raise_panel(name)

        if button == arcade.MOUSE_BUTTON_LEFT and self._panel_button_hit(
            name, x, y
        ):
            self._toggle_panel_dock(name)
            return

        if button == arcade.MOUSE_BUTTON_LEFT and self._in_panel_title(
            name, x, y
        ):
            rect = self._panel_rect(name)
            self._panel_drag = {
                "name": name,
                "offset_x": x - rect[0],
                "offset_top": rect[3] - y,
                "start": (x, y),
                "moved": False,
            }
            return

        if name == PANEL_HIERARCHY:
            if button == arcade.MOUSE_BUTTON_LEFT:
                self._hierarchy_press(x, y, modifiers)
            return
        self._inspector_press(x, y, button, modifiers)

    def _panel_drag_move(self, x, y):
        drag = self._panel_drag
        if drag is None:
            return
        name = drag["name"]
        if not drag["moved"]:
            start_x, start_y = drag["start"]
            if abs(x - start_x) + abs(y - start_y) < 4:
                return
            drag["moved"] = True
            if self.panels.is_docked(name):
                self.panels.detach(name)
                if self._open_panel_window(name):
                    # Панель уже в отдельном окне ОС; тянуть её дальше
                    # внутри главного окна не нужно.
                    self._panel_drag = None
                    self.set_status(
                        f"Панель «{self._panel_name(name)}» откреплена "
                        "в отдельное окно",
                        ok=True,
                    )
                    return
        if self.panels.is_docked(name):
            return
        rect = self._panel_rect(name)
        height = rect[3] - rect[1]
        left = x - drag["offset_x"]
        bottom = y + drag["offset_top"] - height
        self.panels.move_float(name, left, bottom)

    def _panel_release(self):
        drag = self._panel_drag
        self._panel_drag = None
        if drag is None or not drag["moved"]:
            return False
        name = drag["name"]
        if self.panels.should_dock(name):
            self.panels.dock(name)
            self.set_status(
                f"{self._panel_name(name)} вернулась в док", ok=True
            )
        return True

    def _hier_row_at(self, y):
        for row_bottom, row_top, index in self._hier_rows:
            if row_bottom <= y <= row_top:
                return index
        return None

    def _hierarchy_press(self, x, y, modifiers):
        self._hier_drop = None
        for row_bottom, row_top, index in self._hier_rows:
            if row_bottom <= y <= row_top:
                if self._file_editor is not None:
                    self._close_file_editor()
                if modifiers & arcade.key.MOD_SHIFT:
                    self.doc.select(index, add=True)
                else:
                    self.doc.select(index)
                self._hier_drag = {
                    "index": index,
                    "start": (x, y),
                    "moved": False,
                }
                return
        if not (modifiers & arcade.key.MOD_SHIFT):
            self.doc.selection = []

    def _hier_release(self, x, y):
        drag = self._hier_drag
        self._hier_drag = None
        self._hier_drop = None
        if drag is None or not drag["moved"]:
            return
        index = drag["index"]
        target = self._hier_row_at(y)
        left, bottom, right, top = self._panel_rect(PANEL_HIERARCHY)
        inside = left <= x <= right and bottom <= y <= top
        try:
            if target is not None:
                if target == index:
                    return
                self.doc.set_parent(index, target)
                self.set_status(
                    f"{self.doc.label(index)} теперь дочерний у "
                    f"{self.doc.label(target)}",
                    ok=True,
                )
            elif inside:
                if self.doc.clear_parent(index):
                    self.set_status(
                        f"{self.doc.label(index)} больше не дочерний",
                        ok=True,
                    )
        except ValueError as error:
            self.set_status(str(error), error=True)

    def _inspector_press(self, x, y, button, modifiers=0):
        if self._file_editor is not None:
            if button == arcade.MOUSE_BUTTON_LEFT:
                self._file_editor_press(x, y, button, modifiers)
            return
        index = self.doc.selection[-1] if self.doc.selection else None
        if index is None:
            return
        for row_bottom, row_top, row in self._insp_rows:
            if not (row_bottom <= y <= row_top):
                continue
            if button == arcade.MOUSE_BUTTON_MIDDLE:
                if row.get("component") and row.get("property"):
                    if self.doc.clear_component_property(
                        index, row["component"], row["property"]
                    ):
                        self._after_field_change(index)
                        self.set_status(
                            "Параметр сброшен — значение по умолчанию",
                            ok=True,
                        )
                    return
                if row["path"] is not None and self.doc.has_override(index, row["path"]):
                    self.doc.clear_field(index, row["path"])
                    self._after_field_change(index)
                    self.set_status("Override сброшен — значение берётся из префаба", ok=True)
                return
            if row.get("on_pick") is not None:
                row["on_pick"]()
                return
            if row["apply"] is not None:
                self._start_edit(index, row)
            return

    def on_text(self, text):
        if self._ctrl_down:
            return
        text = "".join(ch for ch in text if ch >= " ")
        if not text:
            return
        if self._component_form is not None:
            self._component_form_text(text)
            return
        if self._asset_picker is not None:
            state = self._asset_picker
            state["query"] = state.get("query", "") + text.replace(" ", "")
            self._asset_picker_refresh()
            return
        if self._gallery is not None:
            state = self._gallery
            state["query"] = state.get("query", "") + text
            self._gallery_refresh()
            return
        if self._constructor is not None:
            self._constructor_text(text)
            return
        if self._online is not None:
            self._online_text(text)
            return
        if self._prompt is not None:
            self._prompt["buffer"] += text
            return
        if self._file_editor is not None:
            self._file_editor["buffer"].insert(text)
            return
        if self._edit is not None:
            if self._edit["replace"]:
                self._edit["buffer"] = text
                self._edit["replace"] = False
            else:
                self._edit["buffer"] += text

    def on_key_press(self, key, modifiers):
        if key in (arcade.key.LCTRL, arcade.key.RCTRL):
            self._ctrl_down = True
            return

        if key == arcade.key.F11:
            self.action_fullscreen()
            return

        if self._help:
            maximum = self._help_max_scroll()
            if key in (arcade.key.ESCAPE, arcade.key.F1, arcade.key.SLASH):
                self._help = False
            elif key == arcade.key.UP:
                self._help_scroll = max(0, self._help_scroll - 1)
            elif key == arcade.key.DOWN:
                self._help_scroll = min(maximum, self._help_scroll + 1)
            elif key in (arcade.key.PAGEUP, arcade.key.PAGEDOWN):
                step = 10
                direction = -1 if key == arcade.key.PAGEUP else 1
                self._help_scroll = int(_clamp(
                    self._help_scroll + direction * step, 0, maximum
                ))
            else:
                self._help = False
            return
        if self._online is not None:
            self._online_key(key, modifiers)
            return
        if self._library_context is not None:
            if key == arcade.key.ESCAPE:
                self._library_context = None
            return
        if self._component_form is not None:
            self._component_form_key(key, modifiers)
            return
        if self._prompt is not None:
            self._prompt_key(key)
            return
        if self._asset_picker is not None:
            self._asset_picker_key(key)
            return
        if self._gallery is not None:
            self._gallery_key(key)
            return
        if self._constructor is not None:
            self._constructor_key(key, modifiers)
            return
        if self._picker is not None:
            self._picker_key(key)
            return
        if self._edit is not None:
            self._edit_key(key)
            return
        if self._file_editor is not None and self._file_editor_key(
            key, modifiers
        ):
            return

        control = bool(modifiers & arcade.key.MOD_CTRL)
        shift = bool(modifiers & arcade.key.MOD_SHIFT)

        if control:
            if key == arcade.key.S:
                if shift:
                    self.action_save_as()
                else:
                    self.action_save()
            elif key == arcade.key.O:
                self.action_open()
            elif key == arcade.key.N:
                if shift:
                    self.action_add_object()
                else:
                    self.action_new()
            elif key == arcade.key.Z:
                if shift:
                    self.action_redo()
                else:
                    self.action_undo()
            elif key == arcade.key.Y:
                self.action_redo()
            elif key == arcade.key.D:
                self.action_duplicate()
            elif key == arcade.key.A:
                self.doc.select_all()
            return

        step = 10.0 if shift else 1.0
        if key == arcade.key.LEFT:
            self._nudge(-step, 0)
        elif key == arcade.key.RIGHT:
            self._nudge(step, 0)
        elif key == arcade.key.UP:
            self._nudge(0, step)
        elif key == arcade.key.DOWN:
            self._nudge(0, -step)
        elif key in (arcade.key.DELETE, arcade.key.BACKSPACE):
            self.action_delete()
        elif key in (arcade.key.F1, arcade.key.SLASH):
            self.action_help()
        elif key == arcade.key.F5:
            self.action_test()
        elif key == arcade.key.F6:
            self.action_online()
        elif key == arcade.key.F:
            self.fit_view()
        elif key == arcade.key.L:
            self._show_labels = not self._show_labels
        elif key == arcade.key.ESCAPE:
            self.doc.selection = []

    def on_key_release(self, key, modifiers):
        if key in (arcade.key.LCTRL, arcade.key.RCTRL):
            self._ctrl_down = False

    def _edit_key(self, key):
        if key == arcade.key.ENTER:
            self._commit_edit()
        elif key == arcade.key.ESCAPE:
            self._cancel_edit()
        elif key == arcade.key.BACKSPACE:
            self._edit["replace"] = False
            self._edit["buffer"] = self._edit["buffer"][:-1]

    def _prompt_key(self, key):
        prompt = self._prompt
        if key == arcade.key.ESCAPE:
            self._prompt = None
            self._force_save = False
            return
        if key == arcade.key.BACKSPACE:
            prompt["buffer"] = prompt["buffer"][:-1]
            return
        if key != arcade.key.ENTER:
            return
        callback = prompt["on_submit"]
        buffer = prompt["buffer"]
        self._prompt = None
        try:
            callback(buffer)
        except Exception as error:
            self.set_status(str(error), error=True, seconds=8.0)

    def _picker_key(self, key):
        picker = self._picker
        if key == arcade.key.ESCAPE:
            self._picker = None
            return
        if key == arcade.key.UP:
            picker["index"] = max(0, picker["index"] - 1)
            self._follow_picker_scroll()
        elif key == arcade.key.DOWN:
            picker["index"] = min(
                len(picker["items"]) - 1, picker["index"] + 1
            )
            self._follow_picker_scroll()
        elif key == arcade.key.ENTER:
            self._open_picker_item()


def _run_self_test(window):
    """Синтетические клики и клавиши: проверка ввода без ручного участия."""

    problems = []
    document = window.doc

    def check(condition, message):
        if not condition:
            problems.append(message)

    movable = [
        index for index in range(document.object_count())
        if document.position(index) is not None
    ]
    check(bool(movable), "в сцене нет объектов с позицией")
    if not movable:
        return problems

    index = movable[-1]
    start = document.position(index)
    screen_x, screen_y = window.world_to_screen(*start)
    check(window.in_viewport(screen_x, screen_y), "объект вне видимой области")

    window.on_mouse_press(
        screen_x, screen_y, arcade.MOUSE_BUTTON_LEFT, 0
    )
    check(
        len(document.selection) == 1,
        f"выбор под курсором: {document.selection}",
    )
    if len(document.selection) == 1:
        index = document.selection[0]
    start = document.position(index)

    window.on_mouse_drag(
        screen_x + 40, screen_y + 20, 40, 20,
        arcade.MOUSE_BUTTON_LEFT, 0,
    )
    window.on_mouse_release(
        screen_x + 40, screen_y + 20, arcade.MOUSE_BUTTON_LEFT, 0
    )
    moved = document.position(index)
    expected_x = start[0] + 40 / window.cam_zoom
    expected_y = start[1] + 20 / window.cam_zoom
    check(
        abs(moved[0] - expected_x) < 0.01 and abs(moved[1] - expected_y) < 0.01,
        f"перетаскивание: {start} -> {moved}",
    )

    check(document.undo(), "отмена перетаскивания не сработала")
    check(document.position(index) == start, "после отмены позиция не вернулась")

    # Панорама СКМ: камера должна следовать за полным смещением курсора от
    # точки захвата.  Раньше здесь бралась дельта последнего события, и вид
    # дёргался назад вместо плавного движения.
    view_left, view_bottom, view_right, view_top = window.viewport_rect()
    pan_x = (view_left + view_right) / 2
    pan_y = (view_bottom + view_top) / 2
    start_cam = (window.cam_x, window.cam_y)
    window.on_mouse_press(pan_x, pan_y, arcade.MOUSE_BUTTON_MIDDLE, 0)
    window.on_mouse_drag(
        pan_x + 20, pan_y + 10, 20, 10, arcade.MOUSE_BUTTON_MIDDLE, 0
    )
    window.on_mouse_drag(
        pan_x + 50, pan_y + 25, 30, 15, arcade.MOUSE_BUTTON_MIDDLE, 0
    )
    zoom_before = window.cam_zoom
    cam_before_wheel = (window.cam_x, window.cam_y)
    window.on_mouse_scroll(pan_x + 50, pan_y + 25, 0, 2)
    check(
        window.cam_zoom == zoom_before
        and (window.cam_x, window.cam_y) == cam_before_wheel,
        "колесо во время захвата камеры изменило вид",
    )
    window.on_mouse_release(
        pan_x + 50, pan_y + 25, arcade.MOUSE_BUTTON_MIDDLE, 0
    )
    expected_cam_x = start_cam[0] - 50 / window.cam_zoom
    expected_cam_y = start_cam[1] - 25 / window.cam_zoom
    check(
        abs(window.cam_x - expected_cam_x) < 1e-6
        and abs(window.cam_y - expected_cam_y) < 1e-6,
        f"панорама: {start_cam} -> {(window.cam_x, window.cam_y)}",
    )
    window.cam_x, window.cam_y = start_cam

    # Панели: заголовок можно перетащить, панель открепляется, расширяет
    # область мира и возвращается в док у своего края.
    check(
        window.panels.is_docked(PANEL_HIERARCHY),
        "список объектов должен быть в доке",
    )
    docked_rect = window._panel_rect(PANEL_HIERARCHY)
    grab_x = (docked_rect[0] + docked_rect[2]) / 2
    grab_y = docked_rect[3] - HEADER_H / 2
    window.on_mouse_press(grab_x, grab_y, arcade.MOUSE_BUTTON_LEFT, 0)
    window.on_mouse_drag(
        grab_x + 180, grab_y - 100, 180, -100,
        arcade.MOUSE_BUTTON_LEFT, 0,
    )
    window.on_mouse_release(
        grab_x + 180, grab_y - 100, arcade.MOUSE_BUTTON_LEFT, 0
    )
    check(
        window.panels.is_floating(PANEL_HIERARCHY),
        "панель не открепилась при перетаскивании за заголовок",
    )
    check(
        window.viewport_rect()[0] == 0,
        "плавающая панель не расширила область мира",
    )

    floating_rect = window._panel_rect(PANEL_HIERARCHY)
    grab_x = (floating_rect[0] + floating_rect[2]) / 2
    grab_y = floating_rect[3] - HEADER_H / 2
    window.on_mouse_press(grab_x, grab_y, arcade.MOUSE_BUTTON_LEFT, 0)
    window.on_mouse_drag(
        4, grab_y, -grab_x + 4, 0, arcade.MOUSE_BUTTON_LEFT, 0
    )
    window.on_mouse_release(4, grab_y, arcade.MOUSE_BUTTON_LEFT, 0)
    check(
        window.panels.is_docked(PANEL_HIERARCHY),
        "панель не вернулась в док у своего края",
    )
    check(
        window.viewport_rect()[0]
        == window.panels.width_of(PANEL_HIERARCHY),
        "после возврата в док область мира не сузилась",
    )

    button = window._panel_button_rect(window._panel_rect(PANEL_HIERARCHY))
    button_x = (button[0] + button[2]) / 2
    button_y = (button[1] + button[3]) / 2
    window.on_mouse_press(
        button_x, button_y, arcade.MOUSE_BUTTON_LEFT, 0
    )
    check(
        window.panels.is_floating(PANEL_HIERARCHY),
        "кнопка в заголовке не открепила панель",
    )
    button = window._panel_button_rect(window._panel_rect(PANEL_HIERARCHY))
    button_x = (button[0] + button[2]) / 2
    button_y = (button[1] + button[3]) / 2
    window.on_mouse_press(
        button_x, button_y, arcade.MOUSE_BUTTON_LEFT, 0
    )
    check(
        window.panels.is_docked(PANEL_HIERARCHY),
        "кнопка в заголовке не вернула панель в док",
    )

    # Ширина панели: внутренний край списка объектов тянется мышью.
    edge_rect = window._panel_rect(PANEL_HIERARCHY)
    edge_x = edge_rect[2]
    edge_y = (edge_rect[1] + edge_rect[3]) / 2
    start_width = window.panels.width_of(PANEL_HIERARCHY)
    window.on_mouse_press(edge_x, edge_y, arcade.MOUSE_BUTTON_LEFT, 0)
    window.on_mouse_drag(
        edge_x + 60, edge_y, 60, 0, arcade.MOUSE_BUTTON_LEFT, 0
    )
    window.on_mouse_release(
        edge_x + 60, edge_y, arcade.MOUSE_BUTTON_LEFT, 0
    )
    check(
        window.panels.width_of(PANEL_HIERARCHY) > start_width,
        "перетаскивание края не изменило ширину списка объектов",
    )
    check(
        window.viewport_rect()[0]
        == window.panels.width_of(PANEL_HIERARCHY),
        "область мира не учла новую ширину панели",
    )
    window.panels.set_docked_width(PANEL_HIERARCHY, start_width)

    # Левый край инспектора тоже меняет ширину.
    edge_rect = window._panel_rect(PANEL_INSPECTOR)
    edge_x = edge_rect[0]
    start_width = window.panels.width_of(PANEL_INSPECTOR)
    window.on_mouse_press(edge_x, edge_y, arcade.MOUSE_BUTTON_LEFT, 0)
    window.on_mouse_drag(
        edge_x - 40, edge_y, -40, 0, arcade.MOUSE_BUTTON_LEFT, 0
    )
    window.on_mouse_release(
        edge_x - 40, edge_y, arcade.MOUSE_BUTTON_LEFT, 0
    )
    check(
        window.panels.width_of(PANEL_INSPECTOR) > start_width,
        "перетаскивание края не изменило ширину инспектора",
    )
    window.panels.set_docked_width(PANEL_INSPECTOR, start_width)

    document.selection = [index]
    window.on_key_press(arcade.key.RIGHT, 0)
    nudged = document.position(index)
    check(
        abs(nudged[0] - start[0] - 1.0) < 1e-9,
        f"стрелка вправо: {start} -> {nudged}",
    )
    document.undo()

    # Контур: вершина тянется мышью, Ctrl+клик по ребру добавляет точку,
    # Alt+клик по вершине удаляет её.
    window.fit_view()
    document.selection = [index]
    polygon = document.polygon(index)
    check(polygon is not None, "у выделенного объекта нет контура")
    if polygon:
        center_x = sum(point[0] for point in polygon) / len(polygon)
        center_y = sum(point[1] for point in polygon) / len(polygon)
        vertex_x, vertex_y = polygon[0]
        direction_x, direction_y = vertex_x - center_x, vertex_y - center_y
        length = math.hypot(direction_x, direction_y)
        if length > 1e-9:
            target_x = vertex_x + direction_x / length * 8
            target_y = vertex_y + direction_y / length * 8
            press_x, press_y = window.world_to_screen(vertex_x, vertex_y)
            drag_x, drag_y = window.world_to_screen(target_x, target_y)
            check(
                window.in_viewport(press_x, press_y),
                "вершина контура вне области мира",
            )
            window.on_mouse_press(
                press_x, press_y, arcade.MOUSE_BUTTON_LEFT, 0
            )
            check(
                window._vertex_drag is not None,
                "вершина контура не захватилась мышью",
            )
            window.on_mouse_drag(
                drag_x, drag_y, drag_x - press_x, drag_y - press_y,
                arcade.MOUSE_BUTTON_LEFT, 0,
            )
            window.on_mouse_release(
                drag_x, drag_y, arcade.MOUSE_BUTTON_LEFT, 0
            )
            moved = document.polygon(index)
            check(
                moved is not None and moved[0] != polygon[0],
                "перетаскивание не изменило вершину контура",
            )
            document.undo()

        polygon = document.polygon(index)
        if polygon:
            start_x, start_y = polygon[0]
            end_x, end_y = polygon[1]
            middle_x = (start_x + end_x) / 2
            middle_y = (start_y + end_y) / 2
            click_x, click_y = window.world_to_screen(middle_x, middle_y)
            before_count = len(polygon)
            window.on_mouse_press(
                click_x, click_y, arcade.MOUSE_BUTTON_LEFT,
                arcade.key.MOD_CTRL,
            )
            check(
                len(document.polygon(index)) == before_count + 1,
                "Ctrl+клик по ребру не добавил вершину контура",
            )
            document.undo()

        polygon = document.polygon(index)
        if polygon and len(polygon) > 3:
            vertex_x, vertex_y = polygon[0]
            click_x, click_y = window.world_to_screen(vertex_x, vertex_y)
            before_count = len(polygon)
            window.on_mouse_press(
                click_x, click_y, arcade.MOUSE_BUTTON_LEFT,
                arcade.key.MOD_ALT,
            )
            check(
                len(document.polygon(index)) == before_count - 1,
                "Alt+клик не удалил вершину контура",
            )
            document.undo()

    # Невыпуклый контур разрешён при правке, но ошибка видна внизу.
    polygon = document.polygon(index)
    if polygon is not None:
        document.set_polygon(
            index, [[-16, -16], [16, -16], [-16, 16], [16, 16]]
        )
        check(
            document.polygon_problem(index) is not None,
            "невыпуклый контур не помечен ошибкой",
        )
        status_text, status_color = window._status_message()
        check(
            "Контур" in status_text and status_color == COL_ERROR,
            "ошибка контура не попала в строку состояния",
        )
        document.undo()

    # Инспектор: правка поля «Имя» через буфер ввода.
    rows = window._inspector_fields(index)
    name_row = next((row for row in rows if row["key"] == "name"), None)
    if name_row is not None and name_row["apply"] is not None:
        document.selection = [index]
        window._start_edit(index, name_row)
        window.on_text("probe_name")
        window.on_key_press(arcade.key.ENTER, 0)
        check(
            document.identity(index).get("name") == "probe_name",
            "правка имени в инспекторе",
        )
        document.undo()

    # Инспектор: числовое поле принимает запятую с другого устройства.
    rows = window._inspector_fields(index)
    x_row = next((row for row in rows if row["key"] == "x"), None)
    if x_row is not None and x_row["apply"] is not None:
        before_x, before_y = document.position(index)
        document.selection = [index]
        window._start_edit(index, x_row)
        window.on_text("1,5")
        window.on_key_press(arcade.key.ENTER, 0)
        after_x, after_y = document.position(index)
        check(
            abs(after_x - 1.5) < 1e-9 and abs(after_y - before_y) < 1e-9,
            f"правка X с запятой: {before_x} -> {after_x}",
        )
        document.undo()

    # Выбор скрипта из access: поиск, отметка пробелом и применение.
    picker_values = []
    window._open_scripts_picker(
        [], lambda values: picker_values.extend(values)
    )
    check(window._asset_picker is not None, "список скриптов не открылся")
    if window._asset_picker is not None:
        window._draw_asset_picker()
        rows = window._asset_picker["row_rects"]
        check(bool(rows), "список скриптов не отрисовался")
        if rows:
            row_left, row_bottom, row_right, row_top, row_index = rows[0]
            expected = window._asset_picker["filtered"][row_index]["value"]
            window.on_mouse_press(
                (row_left + row_right) / 2,
                (row_bottom + row_top) / 2,
                arcade.MOUSE_BUTTON_LEFT,
                0,
            )
            check(
                expected in window._asset_picker["selected"],
                "клик по строке не отметил скрипт",
            )
        window.on_text("camera")
        filtered = window._asset_picker["filtered"]
        check(bool(filtered), "поиск скриптов ничего не нашёл")
        if filtered:
            window.on_key_press(arcade.key.SPACE, 0)
            window.on_key_press(arcade.key.ENTER, 0)
            check(
                bool(picker_values),
                "выбранный скрипт не применился",
            )
        else:
            window._asset_picker_cancel()

    # Галерея спрайтов: поиск картинки и выбор по Enter.
    gallery_values = []
    window._open_sprite_gallery(
        "None", lambda value: gallery_values.append(value)
    )
    check(window._gallery is not None, "галерея спрайтов не открылась")
    if window._gallery is not None:
        window._draw_gallery()
        check(
            bool(window._gallery["tile_rects"]),
            "плитки галереи не отрисовались",
        )
        window.on_text("img")
        filtered = window._gallery["filtered"]
        check(bool(filtered), "поиск картинок ничего не нашёл")
        if filtered:
            window.on_key_press(arcade.key.ENTER, 0)
            check(
                gallery_values and gallery_values[0] != "None",
                "спрайт из галереи не применился",
            )
        else:
            window._gallery_cancel()

    # Клик по плитке сразу применяет спрайт.
    clicked = []
    window._open_sprite_gallery("None", clicked.append)
    window._draw_gallery()
    tiles = window._gallery["tile_rects"] if window._gallery else []
    check(bool(tiles), "плитки галереи не отрисовались для клика")
    if tiles:
        tile_left, tile_bottom, tile_right, tile_top, _index = tiles[0]
        window.on_mouse_press(
            (tile_left + tile_right) / 2,
            (tile_bottom + tile_top) / 2,
            arcade.MOUSE_BUTTON_LEFT,
            0,
        )
        check(
            clicked == ["None"],
            "клик по плитке не применил спрайт",
        )

    if document.is_scene:
        # Конструктор: добавить объект напрямую, без префаба.
        before = document.object_count()
        window.action_add_object()
        state = window._constructor
        check(state is not None, "конструктор не открылся")
        if state is not None:
            zone_name = document.unique_name("self_test_zone")
            state["type"] = "trigger_object"
            state["values"].update({
                "name": zone_name,
                "class": "SelfTestZone",
                "x": "12",
                "y": "34",
                "scripts": "access/scripts/self_test_zone.py",
            })
            window._constructor_submit()
            check(
                document.object_count() == before + 1,
                "конструктор не добавил объект",
            )
            if document.object_count() == before + 1:
                added = document.object_count() - 1
                check(
                    document.object_type(added) == "trigger_object",
                    "конструктор добавил не тот тип",
                )
                check(
                    document.position(added) == (12.0, 34.0),
                    "конструктор: позиция не применилась",
                )
                check(
                    document.identity(added).get("name") == zone_name,
                    "конструктор: имя не применилось",
                )
                check(
                    document.view(added).get("scripting", {}).get("scripts")
                    == ["access/scripts/self_test_zone.py"],
                    "конструктор: скрипты триггера не применились",
                )
                document.undo()
                check(
                    document.object_count() == before,
                    "конструктор: отмена не убрала объект",
                )

        # Иерархия: объект становится дочерним через поле инспектора,
        # а панель объектов показывает его с отступом.
        named = [
            index for index in range(document.object_count())
            if document.identity(index).get("name")
        ]
        if len(named) >= 2:
            parent_index, child_index = named[0], named[1]
            parent_name = document.identity(parent_index)["name"]
            window._set_parent(child_index, parent_name)
            check(
                document.parent_name(child_index) == parent_name,
                "поле «Родитель» не сделало объект дочерним",
            )
            check(
                (child_index, 1) in document.hierarchy_rows(),
                "дочерний объект не получил отступ в списке",
            )
            fields = window._inspector_fields(child_index)
            check(
                any(row["key"] == "parent" for row in fields),
                "в инспекторе нет поля «Родитель»",
            )
            document.undo()

        # Назначение спрайта объекту без спрайта сразу меняет отображение:
        # плейсхолдер убирается, спрайт появляется без перезапуска.
        blank = [
            index for index in range(document.object_count())
            if isinstance(document.view(index).get("visual"), dict)
            and _is_no_sprite(document.view(index)["visual"].get("sprite"))
        ]
        images = scan_access_assets()["images"]
        if blank and images:
            target = blank[0]
            check(
                target in window._placeholder_by_index,
                "объект без спрайта должен рисоваться плейсхолдером",
            )
            sprite_row = next(
                (
                    row for row in window._inspector_fields(target)
                    if row["key"] == "sprite"
                ),
                None,
            )
            check(sprite_row is not None, "в инспекторе нет поля «Спрайт»")
            if sprite_row is not None:
                sprite_row["on_pick"]()
                check(
                    window._gallery is not None,
                    "галерея спрайта не открылась из инспектора",
                )
                window._gallery_pick(images[0])
            check(
                target in window._dirty_indices,
                "выбор спрайта не пометил объект для обновления",
            )
            window._sync()
            check(
                target in window._sprite_by_index,
                "назначенный спрайт не появился на экране",
            )
            check(
                target not in window._placeholder_by_index,
                "после назначения спрайта остался плейсхолдер",
            )
            document.undo()

        # Параметры компонента: строки в инспекторе открывают форму, а
        # значения по умолчанию не попадают в JSON.
        if component_defaults("rotate_on_click") and document.object_count():
            target = next(
                (
                    index for index in range(document.object_count())
                    if "rotate_on_click" in document.component_names(index)
                ),
                None,
            )
            added_component = target is None
            if added_component:
                target = 0
                window._open_components_picker(
                    target, document.component_names(target)
                )
                if window._asset_picker is not None:
                    window._asset_picker["selected"].append("rotate_on_click")
                    window._asset_picker_apply()
                check(
                    window._component_form is not None,
                    "после добавления компонента форма параметров не открылась",
                )

            rows = window._inspector_fields(target)
            check(
                any(
                    row.get("component") == "rotate_on_click"
                    and row.get("property") == "degrees"
                    for row in rows
                ),
                "в инспекторе нет параметра компонента degrees",
            )
            if window._component_form is None:
                window._open_component_form(target, "rotate_on_click")
            form = window._component_form
            check(form is not None, "форма параметров компонента не открылась")
            if form is not None:
                window._draw_component_form()
                check(
                    bool(form["field_rects"]),
                    "поля формы параметров не отрисовались",
                )
                had_degrees = document.has_component_property(
                    target, "rotate_on_click", "degrees"
                )
                form["focus"] = "degrees"
                form["replace"] = True
                window.on_text("45")
                window.on_key_press(arcade.key.ENTER, 0)
                check(
                    window._component_form is None,
                    "форма параметров не закрылась",
                )
                check(
                    not document.has_component_property(
                        target, "rotate_on_click", "degrees"
                    ),
                    "значение по умолчанию записалось в JSON",
                )
                if had_degrees:
                    document.undo()

                value_before = document.component_values(
                    target, "rotate_on_click"
                ).get("degrees")
                had_before = document.has_component_property(
                    target, "rotate_on_click", "degrees"
                )
                window._open_component_form(target, "rotate_on_click")
                form = window._component_form
                if form is not None:
                    form["focus"] = "degrees"
                    form["replace"] = True
                    window.on_text("90")
                    window.on_key_press(arcade.key.ENTER, 0)
                stored = document.entry(target).get("rotate_on_click")
                check(
                    isinstance(stored, dict) and stored.get("degrees") == 90,
                    "явное значение параметра не записалось",
                )
                if value_before != 90 or not had_before:
                    document.undo()
                if added_component:
                    document.undo()

    # Библиотека ассетов: нижняя область, прокрутка, выделение,
    # изменение высоты, меню файла и перетаскивание в сцену.
    library_left, library_bottom, library_right, library_top = (
        window._library_rect()
    )
    check(
        library_bottom == STATUS_H
        and library_top == window.panels.margin_bottom,
        "библиотека ассетов не занимает нижнюю область",
    )
    check(
        window.viewport_rect()[1] == window.panels.margin_bottom,
        "область мира не учла высоту библиотеки",
    )

    original_dir = window._library_dir
    window._draw_asset_library()
    check(bool(window._library_tiles), "библиотека не показала файлы проекта")

    tile_x = (library_left + library_right) / 2
    tile_y = library_top - LIBRARY_HEADER_H - 20
    if window._library_tiles:
        tile = window._library_tiles[-1]
        tile_x = (tile[0] + tile[2]) / 2
        tile_y = (tile[1] + tile[3]) / 2
        window._library_last_click = (0.0, None)
        window.on_mouse_press(
            tile_x, tile_y, arcade.MOUSE_BUTTON_LEFT, 0
        )
        check(
            window._library_selected == tile[4]["path"],
            "клик по плитке библиотеки не выбрал файл",
        )

    if window._library_tiles:
        window._library_last_click = (0.0, None)
        window._library_press(
            tile_x, tile_y, arcade.MOUSE_BUTTON_RIGHT, 0
        )
        labels = []
        if window._library_context is not None:
            layout = window._library_menu_layout()
            labels = [row[4] for row in layout[4]] if layout else []
        check(
            "Переименовать" in labels and "Дублировать" in labels
            and "Удалить" in labels,
            "ПКМ по файлу не открыла меню действий с файлом",
        )
        check(
            "Создать сцену" not in labels,
            "ПКМ по файлу показала меню создания, а не действий",
        )
        if window._library_context is not None:
            window._draw_library_context()
            window._library_context_press(2, window.height - 2)
            check(
                window._library_context is None,
                "клик вне меню файла не закрыл меню",
            )

    empty_x = library_left + 2
    empty_y = library_top - LIBRARY_HEADER_H - 30
    window._library_press(
        empty_x, empty_y, arcade.MOUSE_BUTTON_RIGHT, 0
    )
    labels = []
    if window._library_context is not None:
        layout = window._library_menu_layout()
        labels = [row[4] for row in layout[4]] if layout else []
    check(
        "Создать сцену" in labels,
        "ПКМ по пустому месту не открыла меню создания",
    )
    if window._library_context is not None:
        window._draw_library_context()
        window._library_context_press(2, window.height - 2)
        check(
            window._library_context is None,
            "клик вне меню создания не закрыл меню",
        )

    start_height = window._library_height
    edge_y = STATUS_H + start_height
    window.on_mouse_press(
        window.width / 2, edge_y, arcade.MOUSE_BUTTON_LEFT, 0
    )
    window.on_mouse_drag(
        window.width / 2, edge_y + 30, 0, 30,
        arcade.MOUSE_BUTTON_LEFT, 0,
    )
    window.on_mouse_release(
        window.width / 2, edge_y + 30, arcade.MOUSE_BUTTON_LEFT, 0
    )
    check(
        window._library_height > start_height,
        "перетаскивание верхнего края не изменило высоту библиотеки",
    )
    check(
        window.panels.margin_bottom
        == STATUS_H + window._library_height,
        "высота библиотеки не обновила нижнюю границу панелей",
    )
    window._library_height = start_height
    window.panels.margin_bottom = STATUS_H + start_height

    scripts_dir = PROJECT_DIR / "access" / "scripts"
    if scripts_dir.is_dir():
        window._library_go(scripts_dir)
        window._library_refresh()
        check(
            window._library_dir == scripts_dir.resolve(),
            "библиотека не перешла в каталог скриптов",
        )
    window._library_go(original_dir)

    prefabs_dir = PROJECT_DIR / "access" / "prefabs"
    added_prefab = None
    if prefabs_dir.is_dir():
        window._library_go(prefabs_dir)
        window._draw_asset_library()
        prefab_tile = next(
            (
                item for item in window._library_tiles
                if item[4]["kind"] == "prefab"
            ),
            None,
        )
        if prefab_tile is not None:
            before = document.object_count()
            tile_x = (prefab_tile[0] + prefab_tile[2]) / 2
            tile_y = (prefab_tile[1] + prefab_tile[3]) / 2
            view_left, view_bottom, view_right, view_top = (
                window.viewport_rect()
            )
            drop_x = (view_left + view_right) / 2
            drop_y = (view_bottom + view_top) / 2
            window._library_last_click = (0.0, None)
            window.on_mouse_press(
                tile_x, tile_y, arcade.MOUSE_BUTTON_LEFT, 0
            )
            check(
                window._library_drag is not None,
                "префаб не начал перетаскивание из библиотеки",
            )
            window.on_mouse_drag(
                drop_x, drop_y, drop_x - tile_x, drop_y - tile_y,
                arcade.MOUSE_BUTTON_LEFT, 0,
            )
            window.on_mouse_release(
                drop_x, drop_y, arcade.MOUSE_BUTTON_LEFT, 0
            )
            check(
                window._library_drag is None,
                "перетаскивание из библиотеки не завершилось",
            )
            check(
                document.object_count() == before + 1,
                "префаб из библиотеки не добавился в сцену: "
                f"{window._status_text}",
            )
            if document.object_count() == before + 1:
                instance = document.entry(before)
                check(
                    instance.get("prefab")
                    == project_relative(prefab_tile[4]["path"]),
                    "экземпляр префаба не ссылается на файл библиотеки",
                )
                added_prefab = document.entry(before)
        window._library_go(original_dir)

    if added_prefab is not None:
        document.undo()
        window._sync()

    scenes_dir = PROJECT_DIR / "access" / "scenes"
    if scenes_dir.is_dir():
        window._library_go(scenes_dir)
        window._draw_asset_library()
        scene_tile = next(
            (
                item for item in window._library_tiles
                if item[4]["kind"] == "scene"
                and item[4]["path"].name == "scene1.json"
            ),
            None,
        )
        if scene_tile is not None:
            tile_x = (scene_tile[0] + scene_tile[2]) / 2
            tile_y = (scene_tile[1] + scene_tile[3]) / 2
            view_left, view_bottom, view_right, view_top = (
                window.viewport_rect()
            )
            drop_x = (view_left + view_right) / 2
            drop_y = (view_bottom + view_top) / 2
            window._library_last_click = (0.0, None)
            window.on_mouse_press(
                tile_x, tile_y, arcade.MOUSE_BUTTON_LEFT, 0
            )
            window.on_mouse_drag(
                drop_x, drop_y, drop_x - tile_x, drop_y - tile_y,
                arcade.MOUSE_BUTTON_LEFT, 0,
            )
            window.on_mouse_release(
                drop_x, drop_y, arcade.MOUSE_BUTTON_LEFT, 0
            )
            check(
                window.doc is not document
                and window.doc.path == scene_tile[4]["path"].resolve(),
                "перетаскивание сцены в область мира не открыло её",
            )
            window._open_document(document)
        window._library_go(original_dir)

    # Онлайн-окно: поля переключаются, текст вводится, запуск валидируется.
    window._open_online()
    check(window._online is not None, "окно онлайн не открылось")
    if window._online is not None:
        geometry = window._online_geometry()
        check(len(geometry["fields"]) == 4, "у окна онлайн не 4 поля")
        window._online_text("12")
        check(window._online["host"] == "12", "текст не попал в поле хоста")
        window.on_key_press(arcade.key.TAB, 0)
        check(window._online["focus"] == 1, "Tab не переключил поле")
        if window.doc.path is not None:
            window._online["port"] = "0"
            window._online_start()
            check(bool(window._online["error"]), "неверный порт не дал ошибку")
        window._close_online()
        check(window._online is None, "окно онлайн не закрылось")

    # Справка: прокрутка не выходит за границы и не перекрывает футер.
    window.action_help()
    maximum = window._help_max_scroll()
    window.on_mouse_scroll(window.width / 2, window.height / 2, 0, -1000)
    check(window._help_scroll == maximum, "справка не прокрутилась до конца")
    window.on_mouse_scroll(window.width / 2, window.height / 2, 0, 1000)
    check(window._help_scroll == 0, "справка не прокрутилась в начало")
    window._help = False

    # Toolbar укладывается в ширину и не оставляет кнопок за окном.
    _toolbar_height, rows = window._toolbar_layout()
    check(bool(rows), "toolbar пуст")
    for row in rows:
        used = sum(item[3] for item in row) + 6 * (len(row) - 1)
        check(used <= window.width, "кнопки toolbar выходят за окно")

    # Сетевые строки инспектора переключаются кликом, без ввода с клавиатуры.
    for object_index in range(document.object_count()):
        view = document.view(object_index)
        scripting = view.get("scripting")
        network = (
            scripting.get("network")
            if isinstance(scripting, dict) else None
        )
        if not isinstance(network, dict) or network.get("authority") != "server":
            continue
        fields = window._inspector_fields(object_index)
        row = next(
            (item for item in fields if item["key"] == "network_replication"),
            None,
        )
        if row is None:
            continue
        before = network.get("replication")
        row["on_pick"]()
        updated = document.view(object_index).get("scripting", {}).get(
            "network", {}
        )
        check(
            updated.get("replication") != before,
            "переключение сетевой оси не изменило значение",
        )
        document.undo()
        break

    # Текстовый предпросмотр в инспекторе: файл читается, клик ставит
    # курсор, ввод меняет буфер, Ctrl+S пишет файл, Esc закрывает вкладку.
    temp_dir = Path(tempfile.mkdtemp(prefix="pyengine_editor_"))
    try:
        sample = temp_dir / "note.txt"
        sample.write_text("alpha\nbeta\n", encoding="utf-8")
        entry = {
            "name": sample.name,
            "path": sample.resolve(),
            "kind": "file",
            "is_dir": False,
            "size": sample.stat().st_size,
        }
        check(
            window._open_library_text(entry),
            "текстовый файл не открылся в инспекторе",
        )
        check(window._file_editor is not None, "буфер файла не создан")
        if window._file_editor is not None:
            window._draw_file_editor(window._panel_rect(PANEL_INSPECTOR))
            layout = window._file_editor_layout
            check(layout is not None, "лейаут текстового файла не построен")
            if layout is not None:
                window.on_mouse_press(
                    layout["text_left"] + 2,
                    layout["text_top"] - 4,
                    arcade.MOUSE_BUTTON_LEFT,
                    0,
                )
                check(
                    window._file_editor["buffer"].cursor == 0,
                    "клик по тексту не поставил курсор в начало",
                )
            window.on_text("ZZ")
            check(
                window._file_editor["buffer"].text.startswith("ZZalpha"),
                "ввод не попал в текстовый буфер",
            )
            window.on_key_press(arcade.key.S, arcade.key.MOD_CTRL)
            check(
                "ZZalpha" in sample.read_text(encoding="utf-8"),
                "Ctrl+S не сохранил текстовый файл",
            )
            # Ширина панели меняется — каретка должна остаться в той же
            # колонке, а размер шрифта — уменьшаться по Ctrl+−.
            buffer = window._file_editor["buffer"]
            buffer.set_cursor(0)
            panel = window._panel_rect(PANEL_INSPECTOR)
            window._draw_file_editor(
                (panel[0], panel[1], panel[2] - 90, panel[3])
            )
            narrow = window._file_editor_layout
            check(narrow is not None, "лейаут после смены ширины не построен")
            if narrow is not None:
                click_x = narrow["text_left"] + narrow["char_w"] * 2
                click_y = narrow["text_top"] - narrow["line_h"] / 2
                window.on_mouse_press(
                    click_x, click_y, arcade.MOUSE_BUTTON_LEFT, 0
                )
                window.on_mouse_release(
                    click_x, click_y, arcade.MOUSE_BUTTON_LEFT, 0
                )
                check(
                    buffer.cursor == 2,
                    "после изменения ширины клик попал не в ту колонку",
                )
            before_char = narrow["char_w"] if narrow else 0
            window.on_key_press(arcade.key.MINUS, arcade.key.MOD_CTRL)
            window._draw_file_editor(window._panel_rect(PANEL_INSPECTOR))
            shrunk = window._file_editor_layout
            check(
                shrunk is not None
                and shrunk["char_w"] < before_char,
                "Ctrl+− не уменьшил шрифт",
            )
            window._file_editor_set_font_size(EDITOR_FONT_SIZE)
            window.on_key_press(arcade.key.ESCAPE, 0)
            check(
                window._file_editor is None,
                "Esc не закрыл текстовый файл",
            )
    finally:
        shutil.rmtree(temp_dir, True)

    return problems


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Визуальный редактор сцен и префабов pyengine"
    )
    parser.add_argument(
        "scene", nargs="?", default=None,
        help="сцена или префаб (JSON), например access/scenes/scene1.json",
    )
    parser.add_argument(
        "--smoke", action="store_true",
        help="нарисовать один кадр и закрыть окно (проверка запуска)",
    )
    parser.add_argument(
        "--screenshot", default=None,
        help="нарисовать один кадр, сохранить PNG и закрыть окно",
    )
    parser.add_argument(
        "--self-test", action="store_true",
        help="проверить выбор, перетаскивание и инспектор синтетическими событиями",
    )
    args = parser.parse_args(argv)

    window = SceneEditor(
        args.scene,
        recover=not (args.smoke or args.screenshot or args.self_test),
    )
    window._screenshot_path = args.screenshot
    window._exit_after_draw = bool(args.smoke or args.screenshot)
    window._self_test = args.self_test
    arcade.run()
    if args.self_test:
        problems = window._self_test_result
        if problems is None:
            print("editor: self-test не запустился")
            return 1
        if problems:
            for problem in problems:
                print(f"editor: self-test FAILED: {problem}")
            return 1
        print("editor: self-test ok")
    if args.smoke:
        print("editor: smoke ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
