from __future__ import annotations

import argparse
import math
import multiprocessing
import os
import queue
import subprocess
import sys
import threading
import time
import traceback
from bisect import bisect_left
from collections import deque
from pathlib import Path

import arcade
import pyglet

from . import console
from . import debug_tools
from . import stream
from .audio import AudioManager
from .collision import polygon_bounds, transform_polygon, validate_convex_polygon
from .config import (
    DIRTY_RING_CAPACITY,
    ENGINE_STATE_SEGMENT_BYTES,
    ENGINE_STATE_STRUCT,
    FIXED_DT,
    KEYBOARD_EVENT_BYTES,
    KEYBOARD_EVENT_STRUCT,
    MOUSE_MOTION_BYTES,
    MOUSE_MOTION_STRUCT,
    POSITION_HISTORY_SIZE as CONFIG_POSITION_HISTORY_SIZE,
    POSITION_INTERPOLATION_DELAY as CONFIG_POSITION_INTERPOLATION_DELAY,
    SCRIPT_UPDATE_PERIOD,
    SNAPSHOT_ACTIVE_WINDOW,
)
from .caches import IdCache, VisualCache
from .memory_lib import FieldView, ObjectCache, ValueCache

from net.directives import is_camera_object


_PROJECT_DIR = Path(__file__).resolve().parent.parent
NO_SPRITE = "None"

DEBUG_WINDOW_WIDTH = 1280
DEBUG_WINDOW_HEIGHT = 720
DEBUG_FONT = ("Segoe UI", "Arial")
DEBUG_MOVE_KEYS = frozenset({
    "W", "A", "S", "D", "LEFT", "RIGHT", "UP", "DOWN",
})
DEBUG_CAMERA_SPEED = 420.0
DEBUG_WHEEL_ZOOM = 1.15
DEBUG_MIN_ZOOM = 0.02
DEBUG_MAX_ZOOM = 32.0
DEBUG_REQUEST_TIMEOUT = 15.0
DEBUG_COLORS = {
    "info": (225, 232, 240),
    "command": (110, 220, 255),
    "error": (255, 130, 130),
}
DEBUG_PANEL = (12, 16, 22, 235)
DEBUG_MUTED = (150, 163, 176)
DEBUG_ACCENT = (255, 214, 102)

# Сетевой клиент живёт в процессе рендера: сокет неблокирующий, поэтому
# приём снапшотов и отправка ввода укладываются в обычный on_update.
NET_INPUT_HZ = 100
NET_INPUT_PERIOD = 1.0 / NET_INPUT_HZ
NET_PING_PERIOD = 1.0
NET_CONNECT_TIMEOUT = 15.0

# Проверка попадания мыши раньше шла по всем render id на каждом событии
# движения.  Равномерная сетка ограничивает её спрайтами возле указателя.
# Плотным сценам выгодны мелкие ячейки: при 32 единицах сетка на 1000
# спрайтов оставляет лишь несколько кандидатов на запрос вместо сотни.
HIT_TEST_CELL_SIZE = 32.0
# Огромные спрайты (фоны) задевали бы тысячи ячеек.  Держим их в отдельном
# коротком списке, который проверяется при каждом запросе.
HIT_TEST_MAX_CELLS = 32


def _is_no_sprite(path):
    """Возвращает True, если сцена использует текстовый маркер отсутствия спрайта."""

    return path is None or (
        isinstance(path, str) and path.strip().casefold() == NO_SPRITE.casefold()
    )


def _event_float(value, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


class Game(arcade.Window):
    POSITION_INTERPOLATION_DELAY = CONFIG_POSITION_INTERPOLATION_DELAY
    POSITION_HISTORY_SIZE = CONFIG_POSITION_HISTORY_SIZE
    SIMULATION_TICK = FIXED_DT
    ACTIVE_SNAPSHOT_WINDOW = SNAPSHOT_ACTIVE_WINDOW
    # Объект, не публиковавший позицию дольше этого времени, считается статичным.
    INTERPOLATION_IDLE_TICKS = max(
        1, int(round(ACTIVE_SNAPSHOT_WINDOW / SIMULATION_TICK))
    )
    # Повторные коррекции одного объекта не должны заливать консоль.
    CORRECTION_LOG_PERIOD = 0.5
    PROJECT_DIR = _PROJECT_DIR

    def print(self, *args):
        print(f"[RENDER  : {self.Time.get():.4f}]", *args, flush=True)

    def __init__(
        self,
        data,
        Time,
        width=1280,
        height=720,
        title='Arcade Window',
        clock_origin=None,
        tick_cache=None,
        overlay_settings=None,
        net_client=None,
        net_owner_render_id=0,
        debug=False,
        console_out_stream=None,
        debug_console_open=False,
        smoke=False,
        screenshot_path=None,
    ):
        super().__init__(
            width,
            height,
            title,
            vsync=False,
            update_rate=SCRIPT_UPDATE_PERIOD,
            draw_rate=SCRIPT_UPDATE_PERIOD,
        )

        self.Time = Time if hasattr(Time, "get") else ValueCache(Time)
        self.tick_cache = (
            tick_cache
            if tick_cache is None or hasattr(tick_cache, "get")
            else ValueCache(tick_cache)
        )
        self.clock_origin = (
            clock_origin
            if clock_origin is not None
            else time.monotonic() - self.Time.get()
        )

        self.render_in_stream = data[0]
        self.main_in_stream = data[1]
        # data[2] — общий input_cache; рендереру он не нужен, статическая
        # информация приходит вместе с командой add.
        self.overlay_settings = overlay_settings or console.OverlaySettings()
        self.visual_cache = ObjectCache(*data[3])
        # Если кэш отдаёт счётчики полос, активные render id хранятся заранее
        # сгруппированными по полосам.  Тогда опрос обходит только грязные полосы
        # и не перестраивает словарь группировки на 10k записей каждый кадр.
        self._render_ids_by_stripe = None
        if self.visual_cache.dirty_counts is not None:
            self._render_ids_by_stripe = [
                set() for _ in range(len(self.visual_cache.locks))
            ]
        self.camera_target_cache = data[4]
        self.camera_scale_cache = data[5]
        # Если он есть, снимки указателя публикуются сразу в разделяемую
        # память.  Отправка каждого объединённого события движения через очередь
        # Manager добавляла полный IPC-обмен на каждый отрисованный кадр.
        self.motion_cache = data[6] if len(data) > 6 else None
        self._motion_sequence = (
            int(self.motion_cache.get(0, "seq"))
            if self.motion_cache is not None else 0
        )

        self.renders = arcade.SpriteList()
        self._sprites_by_render_id = {}
        self._render_order_dirty = False
        self._hit_cells = {}
        self._hit_geometry_by_render_id = {}
        self._hit_bounds_by_render_id = {}
        self._hit_max_extent = 0.0
        self._hit_max_count = 0
        self._hit_large_ids = set()
        self._hit_dirty_ids = set()
        self._world_data_by_render_id = {}
        self._position_history_by_render_id = {}
        self._moving_render_ids = set()
        self._latest_tick_by_render_id = {}
        self._scripted_render_ids = set()
        self._waiting_updates = {}
        self._textures = {}
        self._failed_textures = set()
        # Звук живёт только в процессе рендера: скрипты отправляют события,
        # а менеджер здесь лениво подгружает arcade и проигрывает их.
        self.audio = AudioManager()
        self._fallback_texture = arcade.make_soft_square_texture(
            64, (255, 0, 255, 255), center_alpha=255, outer_alpha=255
        )
        self._no_sprite_texture = arcade.Texture.create_empty(
            "__engine_no_sprite__", (1, 1)
        )
        self._colliders_by_render_id = {}
        self._trigger_zones_by_render_id = {}
        self._trigger_labels_by_render_id = {}
        self._info_text_by_render_id = {}
        self._info_static_cache = {}
        self._camera_target_id = -1
        self._fps_elapsed = 0.0
        self._pending_mouse_motion = None

        # -- сетевой режим --------------------------------------------------
        # None — одиночная игра.  В join/host клиент получает снапшоты,
        # подтверждает их и отправляет ввод с заявками на проверку.
        self.net_client = net_client
        self._net_owner_render_id = int(net_owner_render_id or 0)
        # Динамические объекты ``spawn_for`` с ``prediction=owner``: клиент
        # симулирует их локально и защищает от снапшотов, как owner-слот.
        self._net_predicted_ids = set()
        self._net_authoritative_ids = set()
        self._net_pending_render_state = {}
        self._net_applied_tick = 0
        self._net_pressed_keys = set()
        self._net_buttons = 0
        self._net_mouse_world = (0.0, 0.0)
        self._net_hovered_render_id = 0
        self._net_pending_clicks = []
        self._net_input_accumulator = 0.0
        # Тик локальной симуляции, для которого уже ушёл кадр ввода. Повторно
        # слать тот же тик нельзя: сервер потребит два кадра на разных тиках,
        # и сверка приращений даст ложный desync (0 движения против 1 тика).
        self._net_last_input_tick = -1
        self._net_last_ping = 0.0
        self._net_disconnect_reported = False
        self._net_sprite_paths = {}
        self._net_last_sample_tick = 0
        # Последний тик, на котором удалённый объект действительно сдвинулся.
        # История обновляется и «неподвижными» отсчётами, поэтому для перевода
        # спрайта в статику нельзя опираться на её свежесть.
        self._net_last_motion_tick = {}
        # Снапшоты приходят реже тиков симуляции.  Короткая задержка
        # интерполяции упиралась в новейший отсчёт и давала рывок раз в
        # снапшот; для авторитетных объектов держим буфер размером больше
        # интервала снапшотов и ограниченную экстраполяцию на потерю пакета.
        self._net_interp_delay_ticks = 0.0
        self._net_extrapolation_ticks = 0.0
        self._net_correction_snap_distance = 0.0
        if net_client is not None:
            from net.config import (
                CORRECTION_SNAP_DISTANCE,
                INTERP_DELAY_TICKS,
                SNAPSHOT_INTERVAL_TICKS,
            )
            from net.reconcile import CorrectionBuffer

            # render_tick уже отстаёт на POSITION_INTERPOLATION_DELAY,
            # поэтому добавляем только разницу до желаемой сетевой задержки.
            base_ticks = (
                self.POSITION_INTERPOLATION_DELAY / self.SIMULATION_TICK
            )
            total_ticks = max(
                INTERP_DELAY_TICKS,
                SNAPSHOT_INTERVAL_TICKS + 2,
            )
            self._net_interp_delay_ticks = float(
                max(0.0, total_ticks - base_ticks)
            )
            self._net_extrapolation_ticks = float(
                max(1, SNAPSHOT_INTERVAL_TICKS)
            )
            self._net_correction_snap_distance = float(
                CORRECTION_SNAP_DISTANCE
            )
            self._net_corrections = CorrectionBuffer()
        else:
            self._net_corrections = None

        self.net_text = arcade.Text(
            text='',
            x=10,
            y=height - 45,
            color=arcade.color.YELLOW,
            font_size=12,
        )

        self.fps_text = arcade.Text(
            text='FPS: 0',
            x=10,
            y=height - 25,
            color=arcade.color.GREEN,
            font_size=14,
            bold=True,
        )

        self.camera = arcade.Camera2D()
        self.gui_camera = arcade.Camera2D()

        # -- отладочный режим ----------------------------------------------
        # Мини-консоль работает в процессе рендера: команды уходят в Stream
        # по тому же протоколу, что и у внешней консоли, но ответы читает окно.
        self.debug = bool(debug)
        self.console_out_stream = console_out_stream
        self._debug_console = (
            debug_tools.DebugConsole() if self.debug else None
        )
        self._debug_free_cam = False
        self._debug_keys = set()
        self._debug_pan = None
        self._debug_requests = {}
        self._debug_poll_elapsed = 0.0
        self._debug_text_cache = {}
        # Arcade присылает on_text для обратного апострофа; при открытии
        # консоли этой же клавишей символ не должен попасть в строку ввода.
        self._debug_ignore_grave = False
        if self._debug_console is not None:
            self._debug_console.write(
                "Отладка: F2 — свободная камера, F3 — консоль, help — команды"
            )
            if debug_console_open:
                self._debug_console.open = True

        # Служебный режим для CI: даём сцене загрузиться, рисуем отладочный
        # оверлей и сохраняем кадр средствами самого Arcade.
        self._debug_smoke = bool(smoke or screenshot_path)
        self._debug_screenshot_path = screenshot_path
        self._debug_smoke_ready = False
        self._debug_smoke_done = False
        self._debug_smoke_commands = bool(debug_console_open)
        self._debug_smoke_deadline = (
            time.monotonic() + 1.5 if self._debug_smoke else 0.0
        )

    def on_update(self, delta_time):
        if (getattr(self, "_debug_smoke", False)
                and not getattr(self, "_debug_smoke_ready", False)
                and time.monotonic() >= self._debug_smoke_deadline):
            if (getattr(self, "_debug_smoke_commands", False)
                    and self._debug_console is not None):
                self._debug_execute("help")
            self._debug_smoke_ready = True

        self._fps_elapsed += delta_time
        if self._fps_elapsed >= 0.25 and delta_time > 0:
            self.fps_text.text = (
                f'FPS: {round(1 / delta_time)}'
            )
            self._fps_elapsed %= 0.25

        fps_y = self.height - 25
        if self.fps_text.y != fps_y:
            self.fps_text.y = fps_y

        self._render_queue()
        self._read_camera_state()
        if getattr(self, "debug", False):
            self._update_debug_camera(delta_time)
        self._flush_mouse_motion()
        self._net_update(delta_time)
        if getattr(self, "debug", False):
            self._poll_debug_console(delta_time)



    @staticmethod
    def _key_name(key):
        try:
            return pyglet.window.key.symbol_string(key).upper().replace('_', '')
        except ValueError:
            return str(key)

    def _send_key_event(self, event_type, key_name, modifiers):
        self.main_in_stream.put({
            'command': 'input',
            'type': event_type,
            'key': key_name,
            'modifiers': modifiers,
        })

    def on_text(self, text):
        console = getattr(self, "_debug_console", None)
        if console is None or not console.open:
            self._debug_ignore_grave = False
            return
        if getattr(self, "_debug_ignore_grave", False):
            self._debug_ignore_grave = False
            if text == "`":
                return
        text = "".join(character for character in text if character >= " ")
        if text:
            console.insert(text)

    def on_key_press(self, key, modifiers):
        key_name = self._key_name(key)
        console = getattr(self, "_debug_console", None)

        if getattr(self, "debug", False):
            if key == arcade.key.F2:
                self._debug_toggle_free_camera()
                return
            if key in (arcade.key.F3, arcade.key.GRAVE):
                if key == arcade.key.GRAVE:
                    self._debug_ignore_grave = True
                self._debug_toggle_console()
                return
            if console is not None and console.open:
                self._debug_console_key(key, modifiers)
                return
            if (getattr(self, "_debug_free_cam", False)
                    and key_name in DEBUG_MOVE_KEYS):
                self._debug_keys.add(key_name)
                return

        self._net_pressed().add(key_name)
        self._send_key_event('key_down', key_name, modifiers)

    def on_key_release(self, key, modifiers):
        key_name = self._key_name(key)
        console = getattr(self, "_debug_console", None)
        if getattr(self, "debug", False):
            if key in (arcade.key.F2, arcade.key.F3, arcade.key.GRAVE):
                return
            if key_name in getattr(self, "_debug_keys", ()):
                self._debug_keys.discard(key_name)
                return
            if console is not None and console.open:
                return
            if (getattr(self, "_debug_free_cam", False)
                    and key_name in DEBUG_MOVE_KEYS):
                return

        self._net_pressed().discard(key_name)
        self._send_key_event('key_up', key_name, modifiers)

    @staticmethod
    def _mouse_button_name(button):
        return {1: "left", 2: "middle", 4: "right"}.get(button, str(button))

    def _net_pressed(self):
        """Набор нажатых клавиш; у объектов из тестов его может не быть."""

        pressed = getattr(self, "_net_pressed_keys", None)
        if pressed is None:
            pressed = set()
            self._net_pressed_keys = pressed
        return pressed

    def _sort_render_layers(self):
        # Перестройка бывает только при добавлении/удалении/смене слоя.  Каждый
        # спрайт кэширует свой ключ (layer, -render_id), чтобы сортировка не
        # создавала заново тот же кортеж и не искала его в словаре для каждого
        # спрайта при каждой перестройке.  Бакетная сортировка всё равно потребовала
        # бы перестроить индексный буфер GPU в arcade, поэтому небольшой выигрыш
        # на стороне Python не стоит вмешательства во внутренности SpriteList.
        if not self._render_order_dirty:
            return
        self.renders.sort(key=lambda sprite: sprite._engine_sort_key)
        self._render_order_dirty = False

    def _hit_drop_cells(self, render_id):
        """Удаляет один спрайт из пространственной сетки проверки попаданий."""

        geometry = self._hit_geometry_by_render_id.pop(render_id, None)
        bounds = self._hit_bounds_by_render_id.pop(render_id, None)
        if bounds is not None:
            extent = max(-bounds[0], bounds[1], -bounds[2], bounds[3])
            if extent == self._hit_max_extent and self._hit_max_count:
                self._hit_max_count -= 1
        if geometry is None:
            self._hit_large_ids.discard(render_id)
            return
        cells = self._hit_cells
        for cell_x in range(geometry[0], geometry[2] + 1):
            for cell_y in range(geometry[1], geometry[3] + 1):
                cell = (cell_x, cell_y)
                ids = cells.get(cell)
                if ids is None:
                    continue
                ids.discard(render_id)
                if not ids:
                    cells.pop(cell, None)

    def _hit_remove(self, render_id):
        self._hit_drop_cells(render_id)
        self._hit_dirty_ids.discard(render_id)
        # Пересчитываем, только когда исчез последний спрайт с текущим
        # максимумом.  Совпадения и переиндексация не должны превращать выгрузку
        # большой сцены в полный перебор всех оставшихся hit box за O(n^2).
        if self._hit_max_count:
            return
        best_extent = 0.0
        best_count = 0
        for bounds in self._hit_bounds_by_render_id.values():
            extent = max(-bounds[0], bounds[1], -bounds[2], bounds[3])
            if extent > best_extent:
                best_extent = extent
                best_count = 1
            elif extent == best_extent:
                best_count += 1
        self._hit_max_extent = best_extent
        self._hit_max_count = best_count

    def _hit_mark_dirty(self, render_id):
        """Ставит спрайт в очередь на переиндексацию при следующем запросе hit-test.

        У движущихся спрайтов позиция меняется каждый кадр, поэтому индексация
        заранее добавляла бы работу, даже когда указатель не двигается.  Набор
        «грязных» сбрасывается, лишь когда кто-то спрашивает, что под курсором.
        """

        if render_id in self._sprites_by_render_id:
            self._hit_dirty_ids.add(render_id)

    def _hit_mark_position(self, render_id, x, y):
        """Ставит перемещённый спрайт в очередь, только если его hit box вышел из ячеек.

        Перемещение внутри тех же ячеек не меняет ячейку указателя, накрывающую
        спрайт, поэтому полный цикл удаления и повторного добавления — лишняя
        работа.  Упакованная геометрия хранит диапазон центров, остающихся внутри
        индексированных ячеек, поэтому проверка перемещённого спрайта стоит четыре
        сравнения вместо четырёх делений с округлением вниз и умножений.
        """

        if render_id in self._hit_dirty_ids:
            return
        # Большие спрайты проверяются напрямую при каждом запросе, поэтому их
        # перемещение вообще не должно трогать сетку.
        if render_id in self._hit_large_ids:
            return

        geometry = self._hit_geometry_by_render_id.get(render_id)
        if geometry is None:
            self._hit_mark_dirty(render_id)
            return

        # Упакованный кортеж уже хранит диапазон центров, при которых
        # hit box спрайта остаётся внутри проиндексированных ячеек.
        if (geometry[4] <= x < geometry[5]
                and geometry[6] <= y < geometry[7]):
            return
        self._hit_mark_dirty(render_id)

    def _hit_index_dirty(self, point=None):
        dirty = self._hit_dirty_ids
        moving = self._moving_render_ids
        if moving:
            # Обновления позиции и интерполяция отслеживают только движение.
            # Сетка обновляется лениво, когда она действительно нужна запросу
            # указателя, поэтому неподвижный указатель не платит проверкой
            # ячейки за каждый спрайт в каждом отрисованном кадре.
            sprites = self._sprites_by_render_id
            geometry_by_id = self._hit_geometry_by_render_id
            large_ids = self._hit_large_ids
            if point is None:
                pointer_x = pointer_y = 0.0
                max_extent = float("inf")
            else:
                pointer_x, pointer_y = point
                max_extent = self._hit_max_extent
            # Проверки принадлежности нужны, только когда эти наборы непусты.
            # В обычном случае оба пусты, и цикл остаётся быстрой проверкой
            # расстояния по движущимся спрайтам.
            check_dirty = bool(dirty)
            check_large = bool(large_ids)
            for render_id in moving:
                if check_dirty and render_id in dirty:
                    continue
                if check_large and render_id in large_ids:
                    continue
                sprite = sprites.get(render_id)
                if sprite is None:
                    continue
                x, y = sprite.position
                # Спрайт, удалённый от указателя дальше максимального
                # полуразмера hit box, не может его накрыть.  Устаревшая запись
                # в сетке не влияет на этот запрос; она обновится, когда указатель
                # приблизится, или при следующем проходе индексации без привязки.
                if (abs(x - pointer_x) > max_extent
                        or abs(y - pointer_y) > max_extent):
                    continue
                geometry = geometry_by_id.get(render_id)
                if geometry is None:
                    dirty.add(render_id)
                    continue
                if not (geometry[4] <= x < geometry[5]
                        and geometry[6] <= y < geometry[7]):
                    dirty.add(render_id)

        if not dirty:
            return
        self._hit_dirty_ids = set()
        cell_size = HIT_TEST_CELL_SIZE
        for render_id in dirty:
            self._hit_drop_cells(render_id)
            sprite = self._sprites_by_render_id.get(render_id)
            if sprite is None:
                continue

            points = sprite.hit_box.get_adjusted_points()
            if not points:
                continue
            xs = [point[0] for point in points]
            ys = [point[1] for point in points]
            min_x, max_x = min(xs), max(xs)
            min_y, max_y = min(ys), max(ys)
            min_cell_x = int(min_x // cell_size)
            max_cell_x = int(max_x // cell_size)
            min_cell_y = int(min_y // cell_size)
            max_cell_y = int(max_y // cell_size)
            center_x = sprite.center_x
            center_y = sprite.center_y
            local_left = min_x - center_x
            local_right = max_x - center_x
            local_bottom = min_y - center_y
            local_top = max_y - center_y
            self._hit_bounds_by_render_id[render_id] = (
                local_left, local_right, local_bottom, local_top,
            )
            # Наибольшее расстояние от центра спрайта до края его hit box.
            # _hit_test() использует его, чтобы пропускать спрайты, которые не
            # могут накрыть указатель, не трогая их полный полигон.
            extent = max(
                -local_left, local_right, -local_bottom, local_top,
            )
            if extent > self._hit_max_extent:
                self._hit_max_extent = extent
                self._hit_max_count = 1
            elif extent == self._hit_max_extent:
                self._hit_max_count += 1
            if ((max_cell_x - min_cell_x + 1)
                    * (max_cell_y - min_cell_y + 1) > HIT_TEST_MAX_CELLS):
                self._hit_large_ids.add(render_id)
                continue

            for cell_x in range(min_cell_x, max_cell_x + 1):
                for cell_y in range(min_cell_y, max_cell_y + 1):
                    self._hit_cells.setdefault(
                        (cell_x, cell_y), set()
                    ).add(render_id)
            # (cell_min_x, cell_min_y, cell_max_x, cell_max_y,
            #  centre_min_x, centre_max_x, centre_min_y, centre_max_y).
            # Диапазон центров вычислен заранее, поэтому движущемуся спрайту нужно
            # сравнить четыре float, а не умножать границы ячеек на размер ячейки
            # и прибавлять локальные смещения hit box при каждом запросе.
            self._hit_geometry_by_render_id[render_id] = (
                min_cell_x,
                min_cell_y,
                max_cell_x,
                max_cell_y,
                min_cell_x * cell_size - local_left,
                (max_cell_x + 1) * cell_size - local_right,
                min_cell_y * cell_size - local_bottom,
                (max_cell_y + 1) * cell_size - local_top,
            )

    def _hit_test(self, point):
        """Возвращает самый верхний видимый render id под точкой в мировых координатах."""

        self._hit_index_dirty(point)
        cell_size = HIT_TEST_CELL_SIZE
        cell = (int(point[0] // cell_size), int(point[1] // cell_size))
        candidates = self._hit_cells.get(cell, ())
        best_id = None
        best_key = None
        sprites = self._sprites_by_render_id
        world_data = self._world_data_by_render_id
        bounds_by_id = self._hit_bounds_by_render_id
        pointer_x, pointer_y = point

        def consider(render_id):
            nonlocal best_id, best_key
            sprite = sprites[render_id]
            if sprite.alpha <= 0:
                return
            bounds = bounds_by_id.get(render_id)
            if bounds is not None:
                # Сначала дешёвое отсечение по AABB: одна проверка полигона
                # стоит больше, чем все сравнения в плотной ячейке вместе.
                offset_x = pointer_x - sprite.center_x
                if offset_x < bounds[0] or offset_x > bounds[1]:
                    return
                offset_y = pointer_y - sprite.center_y
                if offset_y < bounds[2] or offset_y > bounds[3]:
                    return
            if not sprite.collides_with_point(point):
                return
            # Тот же порядок, что в списке спрайтов: побеждает старший слой,
            # а при равных слоях — меньший render id.
            layer = world_data[render_id]["layer"]
            key = (layer, -render_id)
            if best_key is None or key > best_key:
                best_key = key
                best_id = render_id

        for render_id in candidates:
            consider(render_id)
        for render_id in self._hit_large_ids:
            consider(render_id)
        return best_id

    def _publish_pointer_snapshot(self, event_type, render_id, point,
                                  screen_x, screen_y, dx, dy):
        """Записывает последнее состояние указателя в разделяемую память.

        Возвращает ``True``, если снимок опубликован.  После этого событиям
        движения очередь Manager вообще не нужна; дискретные события по-прежнему
        идут туда для списков событий кликов и клавиатуры.
        """

        motion_cache = getattr(self, "motion_cache", None)
        if motion_cache is None:
            return False
        if event_type == "mouse_move":
            self._motion_sequence += 1
        motion_cache.set_many(0, {
            "seq": self._motion_sequence,
            "x": point[0],
            "y": point[1],
            "dx": dx,
            "dy": dy,
            "screen_x": screen_x,
            "screen_y": screen_y,
            "hovered": -1 if render_id is None else int(render_id),
        })
        return True

    def _send_mouse_event(self, event_type, x, y, button=None, dx=0, dy=0, scroll_x=0, scroll_y=0):
        world_position = self.camera.unproject((x, y))
        point = (world_position.x, world_position.y)
        target_render_id = self._hit_test(point)
        # Сетевой кадр описывает указатель в мировых координатах: сервер не
        # доверяет клиентскому hit-test и передаёт render_id клика отдельно.
        self._net_mouse_world = point
        self._net_hovered_render_id = int(target_render_id or 0)
        published = self._publish_pointer_snapshot(
            event_type, target_render_id, point, x, y, dx, dy
        )
        if event_type == "mouse_down" and self._net_suppresses_local_click():
            # Клик обрабатывает сервер: он крутит ту же сцену и раздаёт
            # событие по render_id.  Локальная копия не должна сработать
            # второй раз, иначе эффект применится дважды, а созданные
            # объекты останутся только на клиенте.
            return
        if event_type == "mouse_move" and published:
            return
        self.main_in_stream.put({
            "command": "input",
            "type": event_type,
            "render_id": target_render_id,
            "x": point[0],
            "y": point[1],
            "screen_x": x,
            "screen_y": y,
            "button": self._mouse_button_name(button) if button is not None else None,
            "delta_x": dx,
            "delta_y": dy,
            "scroll_x": scroll_x,
            "scroll_y": scroll_y,
            "pointer_published": published,
        })

    def _net_suppresses_local_click(self):
        """Клик в сетевом режиме авторитетно обрабатывает сервер.

        Сервер выполняет те же скрипты, что и клиент, и сам раздаёт клик
        объекту по ``render_id``.  Поэтому локальная копия компонента не
        должна повторять обработчик: иначе вращение применилось бы дважды,
        а созданные объекты существовали бы только на этом клиенте.
        """

        return getattr(self, "net_client", None) is not None

    def _queue_mouse_motion(self, x, y, dx, dy):
        """Объединяет события движения, чтобы hit-test выполнялся раз в кадр.

        Мышь с высокой частотой опроса может порождать сотни событий движения
        за кадр.  Проверка каждого спрайта на каждое событие заставляла рендерер
        всё время проводить внутри ``on_mouse_motion`` и роняла FPS до нуля на
        большой сцене.  Сохранение только новейшей позиции и накопленной дельты
        сохраняет смысл события на уровне кадра.
        """

        pending = self._pending_mouse_motion
        if pending is None:
            self._pending_mouse_motion = [x, y, dx, dy]
        else:
            pending[0] = x
            pending[1] = y
            pending[2] += dx
            pending[3] += dy

    def _flush_mouse_motion(self):
        if self._pending_mouse_motion is None:
            return
        x, y, dx, dy = self._pending_mouse_motion
        self._pending_mouse_motion = None
        self._send_mouse_event("mouse_move", x, y, dx=dx, dy=dy)

    def on_mouse_press(self, x, y, button, modifiers):
        debug = getattr(self, "debug", False)
        console = getattr(self, "_debug_console", None)
        if debug and console is not None and console.open:
            return
        if (debug and getattr(self, "_debug_free_cam", False)
                and button in (
                    arcade.MOUSE_BUTTON_MIDDLE, arcade.MOUSE_BUTTON_RIGHT,
                )):
            position = self.camera.position
            self._debug_pan = (x, y, position[0], position[1])
            return

        # Сохраняем порядок входа/выхода перед кликом в той же позиции.
        self._flush_mouse_motion()
        self._send_mouse_event("mouse_down", x, y, button)
        if getattr(self, "net_client", None) is not None:
            bit = int(button) & 0xFF
            self._net_buttons |= bit
            self._net_pending_clicks.append(
                (self._net_hovered_render_id, bit)
            )
            if len(self._net_pending_clicks) > 8:
                del self._net_pending_clicks[:-8]

    def on_mouse_release(self, x, y, button, modifiers):
        debug = getattr(self, "debug", False)
        if (debug and getattr(self, "_debug_pan", None) is not None
                and button in (
                    arcade.MOUSE_BUTTON_MIDDLE, arcade.MOUSE_BUTTON_RIGHT,
                )):
            self._debug_pan = None
            return
        console = getattr(self, "_debug_console", None)
        if debug and console is not None and console.open:
            return
        self._flush_mouse_motion()
        self._send_mouse_event("mouse_up", x, y, button)
        if getattr(self, "net_client", None) is not None:
            self._net_buttons &= ~(int(button) & 0xFF)

    def on_mouse_motion(self, x, y, dx, dy):
        console = getattr(self, "_debug_console", None)
        if getattr(self, "debug", False) and console is not None and console.open:
            return
        self._queue_mouse_motion(x, y, dx, dy)

    def on_mouse_drag(self, x, y, dx, dy, buttons, modifiers):
        pan = getattr(self, "_debug_pan", None)
        if getattr(self, "debug", False) and pan is not None:
            start_x, start_y, camera_x, camera_y = pan
            zoom = max(DEBUG_MIN_ZOOM, float(self.camera.zoom))
            self.camera.position = (
                camera_x - (x - start_x) / zoom,
                camera_y - (y - start_y) / zoom,
            )
            return
        console = getattr(self, "_debug_console", None)
        if getattr(self, "debug", False) and console is not None and console.open:
            return
        self._queue_mouse_motion(x, y, dx, dy)

    def on_mouse_scroll(self, x, y, scroll_x, scroll_y):
        debug = getattr(self, "debug", False)
        console = getattr(self, "_debug_console", None)
        # Колесо над самой панелью листает журнал, а над игрой — управляет
        # камерой.  Иначе открытая консоль «съедала» бы зум, хотя курсор
        # находится над сценой.
        if debug and self._debug_console_hit_test(x, y):
            if scroll_y:
                amount = int(scroll_y * 3) or (1 if scroll_y > 0 else -1)
                console.scroll_by(amount)
            return
        if debug and scroll_y:
            # Колесо всегда работает как масштаб отладочной камеры, даже если
            # свободную камеру ещё не включили вручную.
            if not getattr(self, "_debug_free_cam", False):
                self._debug_toggle_free_camera(True)
            zoom = float(self.camera.zoom) * (DEBUG_WHEEL_ZOOM ** scroll_y)
            self.camera.zoom = max(
                DEBUG_MIN_ZOOM, min(DEBUG_MAX_ZOOM, zoom)
            )
            return
        self._flush_mouse_motion()
        self._send_mouse_event("mouse_scroll", x, y, scroll_x=scroll_x, scroll_y=scroll_y)

    def _render_queue(self):
        while True:
            try:
                data = self.render_in_stream.get_nowait()
            except queue.Empty:
                break
            except (EOFError, BrokenPipeError, OSError):
                return
 
            if data == 'rshow':
                print(self._sprites_by_render_id)
                continue

            if type(data) != dict:
                continue

            command = data.get('command')
            match command:

                case 'add':
                    try:
                        self._add_sprite(data)
                    except Exception:
                        # Некорректный ресурс или неверная команда рендера не должны
                        # обрывать весь цикл отрисовки.
                        self.print("Ошибка добавления спрайта")
                        traceback.print_exc()

                case 'remove':
                    self._remove_sprite(data)

                case 'trigger_add':
                    self._apply_trigger_zone(data)

                case 'trigger_remove':
                    self._remove_trigger_zone(data.get('render_id'))

                case 'net_spawn_failed':
                    predicted = getattr(self, "_net_predicted_ids", None)
                    if predicted is not None:
                        try:
                            predicted.discard(int(data.get('render_id')))
                        except (TypeError, ValueError):
                            pass

                case 'clear':
                    self._clear(data)

                case 'engine_event':
                    self._apply_engine_event(
                        data.get('name', ''), data.get('payload') or {}
                    )

                case 'client_command':
                    client = getattr(self, 'net_client', None)
                    if client is not None:
                        try:
                            client.send_command(
                                data.get('name', ''),
                                data.get('payload'),
                            )
                        except Exception:
                            self.print("Ошибка отправки команды серверу")
                            traceback.print_exc()

        # Проверяем только активные спрайты; сканирование всей ёмкости кэша
        # каждый кадр дорого.  Со счётчиками полос активные id хранятся заранее
        # сгруппированными, поэтому грязный кадр задевает только грязные полосы.
        buckets = getattr(self, "_render_ids_by_stripe", None)
        if self._sprites_by_render_id:
            counts = getattr(self.visual_cache, "dirty_counts", None)
            if buckets is not None and counts is not None:
                if any(counts):
                    updates = self.visual_cache.get_changed_values_by_stripe(
                        buckets
                    )
                else:
                    updates = {}
            else:
                has_pending = getattr(
                    self.visual_cache, "has_pending_changes", None
                )
                if has_pending is None or has_pending():
                    updates = self.visual_cache.get_changed_values_many(
                        self._sprites_by_render_id
                    )
                else:
                    updates = {}
            if updates:
                sprites_by_id = self._sprites_by_render_id
                apply_update = self._apply_update
                authoritative = getattr(self, "_net_authoritative_ids", None)
                for render_id, entry in updates.items():
                    if authoritative and render_id in authoritative:
                        # Удалённые объекты движет только сервер: локальные
                        # скрипты этого клиента не знают чужой ввод.
                        continue
                    sprite = sprites_by_id.get(render_id)
                    if sprite is None:
                        continue
                    try:
                        apply_update(render_id, sprite, entry)
                    except Exception:
                        self.print(f"Ошибка обновления спрайта {render_id}")
                        traceback.print_exc()
        self._sort_render_layers()

    def _read_camera_state(self):
        if getattr(self, "_debug_free_cam", False):
            return
        self._camera_target_id = self.camera_target_cache.get()
        scale = max(0.01, self.camera_scale_cache.get())
        if self.camera.zoom != scale:
            self.camera.zoom = scale

    def _current_tick(self):
        """Возвращает текущий общий tick симуляции в виде float."""

        if self.tick_cache is not None:
            return float(self.tick_cache.get())
        return (time.monotonic() - self.clock_origin) / self.SIMULATION_TICK

    def _append_position_sample(self, render_id, tick, x, y):
        """Добавляет уже нормализованный отсчёт в одну историю позиций.

        Это горячий путь, используемый ``_apply_update``: значения приходят из
        visual cache или из ``world_data``, поэтому они уже числовые и не требуют
        приведения к float/int на каждом движущемся спрайте.
        """

        history = self._position_history_by_render_id.get(render_id)
        if history is None:
            history = deque(maxlen=self.POSITION_HISTORY_SIZE)
            self._position_history_by_render_id[render_id] = history
        elif history:
            last_tick = history[-1][0]
            if tick < last_tick:
                return
            if tick == last_tick:
                history[-1] = (tick, x, y)
                return
        history.append((tick, x, y))

    def _record_position(self, render_id, position, tick=None):
        """Сохраняет отсчёт позиции с привязкой к tick симуляции.

        Все сущности используют одно пространство tick, поэтому нет независимых
        меток системного времени, которые могли бы разойтись.
        """

        if tick is None:
            tick = self._current_tick()
        tick = int(tick)
        x, y = float(position[0]), float(position[1])
        history = self._position_history_by_render_id.get(render_id)
        if history is None:
            history = deque(maxlen=self.POSITION_HISTORY_SIZE)
            self._position_history_by_render_id[render_id] = history
        elif history:
            last_tick = history[-1][0]
            if tick < last_tick:
                return
            if tick == last_tick:
                history[-1] = (tick, x, y)
                return
        history.append((tick, x, y))

    @staticmethod
    def _position_from_history(history, query_tick, extrapolate_ticks=0.0):
        """Интерполирует одну историю без дополнительного поиска в словаре.

        ``extrapolate_ticks`` разрешает продолжить движение по скорости
        последнего отрезка, когда запрос ушёл за новейший отсчёт (например,
        снапшот задержался).  Без него поведение прежнее: удержание последней
        позиции.
        """

        if not history:
            return None

        # Сначала ограничиваем диапазоном: большинство запросов лежат вне его или у
        # новейшего отсчёта, и обычный путь обходится без bisect и проверок диапазона.
        last = history[-1]
        if query_tick >= last[0]:
            if extrapolate_ticks > 0.0 and len(history) >= 2:
                previous = history[-2]
                span = last[0] - previous[0]
                if span > 0:
                    ahead = min(query_tick - last[0], extrapolate_ticks)
                    return (
                        last[1] + (last[1] - previous[1]) * ahead / span,
                        last[2] + (last[2] - previous[2]) * ahead / span,
                    )
            return last[1], last[2]
        first = history[0]
        if query_tick <= first[0]:
            return first[1], first[2]

        index = bisect_left(history, (query_tick,))
        current = history[index]
        previous = history[index - 1]
        interval = current[0] - previous[0]
        if interval <= 0:
            return current[1], current[2]
        fraction = (query_tick - previous[0]) / interval
        return (
            previous[1] + (current[1] - previous[1]) * fraction,
            previous[2] + (current[2] - previous[2]) * fraction,
        )

    def _position_at_tick(self, render_id, query_tick):
        """Возвращает позицию сущности на заданном общем tick симуляции."""

        return self._position_from_history(
            self._position_history_by_render_id.get(render_id),
            query_tick,
        )

    def _resolve_render_tick(self):
        """Возвращает общий tick интерполяции для этого кадра.

        Часы рендера — это плавная шкала системного времени.  Каждый спрайт
        отсчитывается на этом tick; ``_position_at_tick`` удерживает новейший
        отсчёт для объекта, который ещё не успел опубликовать позицию так далеко.
        Отставший скрипт поэтому удерживает только свои объекты, а не замораживает
        весь кадр с последующим скачком вперёд.
        """

        now = time.monotonic()
        render_tick = (
            (now - self.clock_origin) / self.SIMULATION_TICK
            - self.POSITION_INTERPOLATION_DELAY / self.SIMULATION_TICK
        )
        return max(0.0, render_tick)

    def _interpolate_sprite_positions(self, render_tick):
        """Интерполирует только спрайты, недавно публиковавшие позицию.

        Статичные спрайты уже находятся в конечной позиции, поэтому трогать
        каждый спрайт каждый кадр — пустая работа: сцена с тысячами стен платила
        столько же за кадр, сколько сцена, где всё движется.
        """

        moving = self._moving_render_ids
        if not moving:
            return

        sprites = self._sprites_by_render_id
        histories = self._position_history_by_render_id
        interpolate = self._position_from_history
        mark_position = self._hit_mark_position
        corrections = getattr(self, "_net_corrections", None)
        authoritative = getattr(self, "_net_authoritative_ids", None)
        net_delay = getattr(self, "_net_interp_delay_ticks", 0.0)
        net_extrapolation = getattr(self, "_net_extrapolation_ticks", 0.0)
        last_motion_ticks = getattr(self, "_net_last_motion_tick", None)
        idle_ticks = self.INTERPOLATION_IDLE_TICKS
        stale = None
        for render_id in moving:
            history = histories.get(render_id)
            if not history:
                if stale is None:
                    stale = []
                stale.append(render_id)
                continue

            # Локальные объекты и предсказание владельца идут без
            # дополнительной задержки: ввод должен отзываться сразу.
            # Чужие реплицируемые объекты живут на 20 Гц, поэтому им нужен
            # буфер больше интервала снапшотов и небольшая экстраполяция.
            target_tick = render_tick
            extrapolate = 0.0
            # Для статики важна не свежесть последнего отсчёта, а момент, когда
            # объект последний раз реально сдвинулся.
            last_activity_tick = history[-1][0]
            if authoritative and render_id in authoritative:
                target_tick -= net_delay
                extrapolate = net_extrapolation
                if last_motion_ticks is not None:
                    last_activity_tick = last_motion_ticks.get(
                        render_id, last_activity_tick
                    )

            sprite = sprites.get(render_id)
            if sprite is not None:
                position = interpolate(
                    history, target_tick, extrapolate
                )
                if corrections is not None and self._is_predicted_render_id(
                    render_id
                ):
                    dx, dy, _drot = corrections.sample(render_id)
                    if dx or dy:
                        position = (position[0] + dx, position[1] + dy)
                if sprite.position != position:
                    # Один установщик позиции обновляет hit box arcade и слот в
                    # списке спрайтов за раз; center_x/center_y сделали бы это дважды.
                    # Обновление сетки попаданий ленивое: _hit_index_dirty() проверяет
                    # текущий центр каждого движущегося спрайта при запросе.
                    sprite.position = position

            if last_activity_tick < target_tick - idle_ticks:
                if stale is None:
                    stale = []
                stale.append(render_id)

        if not stale:
            return

        world_positions = self._world_data_by_render_id
        for render_id in stale:
            moving.discard(render_id)
            sprite = sprites.get(render_id)
            world_data = world_positions.get(render_id)
            if sprite is not None and world_data is not None:
                # Фиксируем последний полученный отсчёт перед переходом в статику.
                sprite.position = world_data["position"]
                # Для этого id интерполяция с этого момента пропускается, поэтому
                # сетку попаданий нужно обновить здесь.
                mark_position(
                    render_id, sprite.center_x, sprite.center_y
                )

    def _is_camera_render_id(self, render_id) -> bool:
        """``render_id`` принадлежит объекту-камере (а не игровому объекту)."""

        cache = getattr(self, "_info_static_cache", None) or {}
        info = cache.get(render_id)
        if not info:
            return False
        return str(info.get("type", "")).strip().lower() == "camera"

    def _first_camera_render_id(self) -> int:
        """Первая локальная камера сцены или ``-1``.

        Нужна как запасной вариант, когда в сцене нет скрипта, который
        выбирает цель камеры.  Иначе рендерер оставался бы в точке ``(0, 0)``
        и выглядел как «камера не работает».
        """

        cache = getattr(self, "_info_static_cache", None) or {}
        sprites = getattr(self, "_sprites_by_render_id", None) or {}
        candidates = [
            render_id
            for render_id, info in cache.items()
            if str(info.get("type", "")).strip().lower() == "camera"
            and render_id in sprites
        ]
        return min(candidates) if candidates else -1

    def _is_predicted_render_id(self, render_id) -> bool:
        """Предсказывает ли этот клиент объект локально.

        ``owner_render_id`` сам по себе недостаточен: при ``input=owner`` без
        ``prediction=owner`` скрипт на клиенте не исполняется, и позицию
        должен обновлять снапшот.  Иначе собственная платформа замирает.
        """

        predicted = getattr(self, "_net_predicted_ids", None)
        if predicted and render_id in predicted:
            return True
        info = (getattr(self, "_info_static_cache", None) or {}).get(
            render_id
        )
        if not info or not info.get("predict"):
            return False
        owner_id = int(getattr(self, "_net_owner_render_id", 0) or 0)
        # render_id 0 в протоколе означает «наблюдатель», поэтому первый
        # объект сцены предсказывать нельзя — его ведёт сервер.
        return owner_id > 0 and int(render_id) == owner_id

    def _track_camera_target(self, render_tick):
        if getattr(self, "_debug_free_cam", False):
            return
        # Отслеживаемый объект могли удалить без обновления рендерера
        # (например, пока обрабатывалась очередь рендера). Не держим
        # камеру на устаревшем render id.
        if (self._camera_target_id >= 0
                and self._camera_target_id not in self._sprites_by_render_id):
            self._camera_target_id = -1
            self.camera_target_cache.set(-1)

        # Если сцена не назначила цель камеры скриптом, следуем за первой
        # камерой локально.  Сетевые снапшоты к камере не применяются, так
        # что в онлайне она не может «уехать» от чужого клиента.
        if self._camera_target_id < 0:
            fallback = self._first_camera_render_id()
            if fallback >= 0:
                self._camera_target_id = fallback
                self.camera_target_cache.set(fallback)

        if self._camera_target_id >= 0:
            position = self._position_at_tick(self._camera_target_id, render_tick)
            if position is not None:
                # Камера за своим объектом должна ехать вместе с ним: после
                # принятой коррекции спрайт плавно уходит на новую базу, и
                # камера без того же смещения дала бы рывок кадра.
                corrections = getattr(self, "_net_corrections", None)
                if (corrections is not None
                        and self._is_predicted_render_id(
                            self._camera_target_id
                        )):
                    dx, dy, _drot = corrections.sample(self._camera_target_id)
                    if dx or dy:
                        position = (position[0] + dx, position[1] + dy)
                self.camera.position = position

    # -- отладочный режим --------------------------------------------------

    def _debug_write(self, text, kind="info"):
        console = getattr(self, "_debug_console", None)
        if console is not None:
            console.write(text, kind)

    def _debug_console_hit_test(self, x, y):
        """Попадает ли курсор в открытую панель мини-консоли."""

        console = getattr(self, "_debug_console", None)
        if console is None or not console.open:
            return False
        rect = debug_tools.console_panel_rect(self.width, self.height)
        return debug_tools.point_in_rect(x, y, rect)

    def _debug_text(
        self, value, x, y, color, size,
        anchor_x="left", anchor_y="top", bold=False,
    ):
        """Рисует строку через кэш ``arcade.Text``.

        ``draw_text`` создаёт текстовый объект на каждый вызов; для журнала,
        который перерисовывается каждый кадр, это заметно дороже.
        """

        cache = getattr(self, "_debug_text_cache", None)
        if cache is None:
            cache = {}
            self._debug_text_cache = cache
        key = (value, color, size, anchor_x, anchor_y, bold)
        cached = cache.get(key)
        if cached is None:
            if len(cache) > 400:
                cache.clear()
            cached = arcade.Text(
                value, x, y, color=color, font_size=size,
                font_name=DEBUG_FONT, anchor_x=anchor_x,
                anchor_y=anchor_y, bold=bold,
            )
            cache[key] = cached
        else:
            cached.x = x
            cached.y = y
        cached.draw()

    def _release_forwarded_keys(self):
        """Отпускает клавиши, которые уже ушли скриптам.

        Иначе после открытия консоли или включения свободной камеры игра
        продолжит считать, что удерживаемая клавиша ещё нажата.
        """

        pressed = getattr(self, "_net_pressed_keys", None)
        if not pressed:
            return
        stream = getattr(self, "main_in_stream", None)
        if stream is not None:
            for name in list(pressed):
                stream.put({
                    'command': 'input',
                    'type': 'key_up',
                    'key': name,
                    'modifiers': 0,
                })
        pressed.clear()

    def _debug_toggle_free_camera(self, enabled=None):
        console = getattr(self, "_debug_console", None)
        if console is None:
            return
        current = bool(getattr(self, "_debug_free_cam", False))
        new_state = (not current) if enabled is None else bool(enabled)
        if new_state == current:
            return

        if new_state:
            # Клавиши движения, которые были зажаты до переключения, теперь
            # принадлежат камере, а не скриптам.
            for name in list(self._net_pressed()):
                if name in DEBUG_MOVE_KEYS:
                    self._debug_keys.add(name)
            self._release_forwarded_keys()
        else:
            # Возвращаем игре физически зажатые клавиши движения.
            for name in sorted(self._debug_keys):
                self._net_pressed().add(name)
                self._send_key_event('key_down', name, 0)
            self._debug_keys.clear()

        self._debug_free_cam = new_state
        self._debug_pan = None
        self._debug_write(
            f"Свободная камера: {'вкл' if new_state else 'выкл'} (F2)"
        )

    def _debug_toggle_console(self):
        console = getattr(self, "_debug_console", None)
        if console is None:
            return
        if console.open:
            console.open = False
            console.scroll = 0
            return
        console.open = True
        self._debug_keys.clear()
        self._debug_pan = None
        self._release_forwarded_keys()

    def _debug_console_key(self, key, modifiers):
        console = getattr(self, "_debug_console", None)
        if console is None:
            return
        if key == arcade.key.ESCAPE:
            console.open = False
            console.scroll = 0
        elif key == arcade.key.ENTER:
            text = console.submit()
            if text:
                self._debug_execute(text)
        elif key == arcade.key.BACKSPACE:
            console.backspace()
        elif key == arcade.key.UP:
            console.history_previous()
        elif key == arcade.key.DOWN:
            console.history_next()
        elif key == arcade.key.PAGEUP:
            console.scroll_by(max(1, console.visible))
        elif key == arcade.key.PAGEDOWN:
            console.scroll_by(-max(1, console.visible))
        elif key == arcade.key.HOME:
            console.scroll_top()
        elif key == arcade.key.END:
            console.scroll_bottom()
        elif key == arcade.key.L and modifiers & arcade.key.MOD_CTRL:
            console.clear()

    def _update_debug_camera(self, delta_time):
        if not getattr(self, "_debug_free_cam", False):
            return
        keys = getattr(self, "_debug_keys", ())
        if not keys:
            return
        horizontal = int("D" in keys or "RIGHT" in keys) - int(
            "A" in keys or "LEFT" in keys
        )
        vertical = int("W" in keys or "UP" in keys) - int(
            "S" in keys or "DOWN" in keys
        )
        if not horizontal and not vertical:
            return
        length = math.hypot(horizontal, vertical)
        zoom = max(DEBUG_MIN_ZOOM, float(self.camera.zoom))
        distance = DEBUG_CAMERA_SPEED * min(delta_time, 0.1) / zoom
        x, y = self.camera.position
        self.camera.position = (
            x + horizontal / length * distance,
            y + vertical / length * distance,
        )

    def _debug_camera_status(self):
        x, y = self.camera.position
        mode = (
            "свободная" if getattr(self, "_debug_free_cam", False)
            else "слежение"
        )
        return (
            f"Камера: x={x:.2f}, y={y:.2f}, "
            f"zoom={float(self.camera.zoom):.3f} ({mode})"
        )

    def _debug_apply_zoom(self, value):
        try:
            value = float(value)
        except (TypeError, ValueError):
            self._debug_write("Масштаб должен быть числом", "error")
            return
        if not math.isfinite(value) or value <= 0:
            self._debug_write("Масштаб должен быть положительным числом", "error")
            return
        if not getattr(self, "_debug_free_cam", False):
            self._debug_toggle_free_camera(True)
        self.camera.zoom = max(DEBUG_MIN_ZOOM, min(DEBUG_MAX_ZOOM, value))
        self._debug_write(
            f"Масштаб: {float(self.camera.zoom):.3f} "
            "(дальше — колесом или zoom)"
        )

    def _debug_zoom_command(self, args):
        if not args or args[0].lower() in {"status", "?"}:
            self._debug_write(
                f"Масштаб: {float(self.camera.zoom):.3f} "
                f"({DEBUG_MIN_ZOOM:g}..{DEBUG_MAX_ZOOM:g})"
            )
            return
        option = args[0].lower()
        current = float(self.camera.zoom)
        if option == "in":
            self._debug_apply_zoom(current * 1.25)
        elif option == "out":
            self._debug_apply_zoom(current / 1.25)
        else:
            self._debug_apply_zoom(option)

    def _debug_camera_command(self, args):
        if not args or args[0].lower() in {"status", "?"}:
            self._debug_write(self._debug_camera_status())
            return
        option = args[0].lower()
        if option == "follow":
            self._debug_toggle_free_camera(False)
            self._debug_write("Камера снова следит за целью")
            return
        if option == "reset":
            if not getattr(self, "_debug_free_cam", False):
                self._debug_toggle_free_camera(True)
            self.camera.position = (0.0, 0.0)
            self._debug_write(self._debug_camera_status())
            return
        if len(args) < 2:
            self._debug_write(
                "Использование: camera <x> <y> | camera follow | camera status",
                "error",
            )
            return
        try:
            x = float(args[0])
            y = float(args[1])
        except ValueError:
            self._debug_write("Координаты камеры должны быть числами", "error")
            return
        if not math.isfinite(x) or not math.isfinite(y):
            self._debug_write("Координаты камеры должны быть конечными", "error")
            return
        if not getattr(self, "_debug_free_cam", False):
            self._debug_toggle_free_camera(True)
        self.camera.position = (x, y)
        self._debug_write(self._debug_camera_status())

    def _debug_send(self, command, payload=None, detail=None):
        stream = getattr(self, "main_in_stream", None)
        out_stream = getattr(self, "console_out_stream", None)
        if stream is None or out_stream is None:
            self._debug_write("Очередь команд движка недоступна", "error")
            return
        request_id = f"debug:{command}:{time.monotonic_ns()}"
        message = {
            "command": command,
            "request_id": request_id,
            "reply": "console",
        }
        if payload:
            message.update(payload)
        self._debug_requests[request_id] = {
            "kind": command,
            "detail": dict(detail or {}),
            "sent": time.monotonic(),
        }
        try:
            stream.put(message)
        except Exception as error:
            self._debug_requests.pop(request_id, None)
            self._debug_write(f"Не удалось отправить {command}: {error}", "error")

    def _poll_debug_console(self, delta_time):
        console = getattr(self, "_debug_console", None)
        if console is None:
            return
        self._debug_poll_elapsed += delta_time
        if self._debug_poll_elapsed < 0.05:
            return
        self._debug_poll_elapsed = 0.0

        out_stream = getattr(self, "console_out_stream", None)
        if out_stream is not None:
            while True:
                try:
                    message = out_stream.get_nowait()
                except queue.Empty:
                    break
                except (EOFError, BrokenPipeError, OSError):
                    break
                if not isinstance(message, dict):
                    continue
                for request_id, payload in message.items():
                    info = self._debug_requests.pop(request_id, None)
                    if info is None:
                        continue
                    text = debug_tools.format_response(
                        info["kind"], payload, info.get("detail")
                    )
                    kind = (
                        "error"
                        if isinstance(payload, dict) and "error" in payload
                        else "info"
                    )
                    self._debug_write(text, kind)

        now = time.monotonic()
        for request_id, info in list(self._debug_requests.items()):
            if now - info["sent"] <= DEBUG_REQUEST_TIMEOUT:
                continue
            self._debug_requests.pop(request_id, None)
            self._debug_write(
                f"Stream не ответил на команду {info['kind']}", "error"
            )

    def _debug_help(self):
        self._debug_write(
            "Команды отладочной консоли:\n"
            "  help — эта справка\n"
            "  freecam [on|off|toggle|status] — свободная камера (F2)\n"
            "  camera [x y | follow | reset | status] — камера\n"
            "  zoom [value|in|out|status] — масштаб\n"
            "  scene status|reset|load <path> — управление сценой\n"
            "  overlay ... — оверлеи (overlay help)\n"
            "  clear <class|name|type|layer> <value> — удалить объекты\n"
            "  clear — очистить этот журнал\n"
            "  stats | show — объекты и отрисовка\n"
            "  quit — закрыть окно"
        )

    def _debug_scene_command(self, args):
        if not args or args[0].lower() in {"help", "?"}:
            self._debug_write(
                "Использование: scene status | scene reset | "
                "scene load <path>"
            )
            return
        action = args[0].lower()
        if action == "status":
            self._debug_send(
                "scene", {"action": "status"}, {"action": "status"}
            )
            return
        if action == "reset":
            self._debug_send(
                "scene", {"action": "reset"}, {"action": "reset"}
            )
            return
        if action in {"load", "switch"}:
            if len(args) < 2:
                self._debug_write(
                    "Использование: scene load <path>", "error"
                )
                return
            path = " ".join(args[1:])
            self._debug_send(
                "scene", {"action": "load", "path": path},
                {"action": "load", "path": path},
            )
            return
        self._debug_write(
            "Использование: scene status | scene reset | scene load <path>",
            "error",
        )

    def _debug_clear_command(self, args):
        debug_console = getattr(self, "_debug_console", None)
        if not args or args[0].lower() in {"console", "log"}:
            if debug_console is not None:
                debug_console.clear()
            return
        # Имена и классы чувствительны к регистру, поэтому значение не
        # нормализуем: в Stream уходит исходная строка.
        field = console._CLEAR_SELECTORS.get(args[0].lower())
        if field is None or len(args) < 2:
            self._debug_write(
                "Использование: clear <class|layer|name|type> <value>",
                "error",
            )
            return
        raw_value = " ".join(args[1:])
        if field == "layer":
            try:
                value = float(raw_value)
            except ValueError:
                self._debug_write(
                    f"Слой должен быть числом: {raw_value!r}", "error"
                )
                return
            if not math.isfinite(value):
                self._debug_write(
                    f"Слой должен быть конечным числом: {raw_value!r}",
                    "error",
                )
                return
        else:
            value = raw_value
        self._debug_send(
            "clear",
            {"field": field, "value": value},
            {"field": field, "value": raw_value},
        )

    def _debug_execute(self, text):
        command, args = debug_tools.parse_command(text)
        if not command:
            return
        if command in {"help", "?"}:
            self._debug_help()
        elif command in {"freecam", "camera_free"}:
            option = args[0].lower() if args else "toggle"
            if option in {"on", "off", "toggle"}:
                enabled = (
                    None if option == "toggle" else option == "on"
                )
                self._debug_toggle_free_camera(enabled)
            elif option in {"status", "?"}:
                self._debug_write(
                    "Свободная камера: "
                    f"{'вкл' if self._debug_free_cam else 'выкл'}"
                )
            else:
                self._debug_write(
                    "Использование: freecam [on|off|toggle|status]", "error"
                )
        elif command == "camera":
            self._debug_camera_command(args)
        elif command == "zoom":
            self._debug_zoom_command(args)
        elif command == "scene":
            self._debug_scene_command(args)
        elif command == "overlay":
            console._overlay_command(
                [str(arg) for arg in args],
                getattr(self, "overlay_settings", None),
                output=self._debug_write,
            )
        elif command == "clear":
            self._debug_clear_command(args)
        elif command == "cls":
            debug_console = getattr(self, "_debug_console", None)
            if debug_console is not None:
                debug_console.clear()
        elif command in {"stats", "show"}:
            self._debug_send("stats")
        elif command in {"quit", "exit"}:
            self._debug_write("Закрываю окно")
            self.close()
        else:
            self._debug_write(
                f"Неизвестная команда: {command}. Введите 'help'.", "error"
            )

    def _update_audio_listener(self):
        """Синхронизирует слушателя звука с камерой текущего клиента."""

        audio = getattr(self, "audio", None)
        if audio is None:
            return
        camera = getattr(self, "camera", None)
        if camera is None:
            return
        try:
            position = camera.position
        except Exception:
            return
        if position is not None:
            audio.set_listener(position)

    def _get_collider_polygon(self, data):
        return validate_convex_polygon(data)

    def _draw_collision_overlay(self, render_tick):
        settings = self.overlay_settings.get("collision")
        if settings is None or not settings["enabled"]:
            return
        for render_id, polygon in self._colliders_by_render_id.items():
            world_data = self._world_data_by_render_id.get(render_id)
            if world_data is None:
                continue
            position = self._position_at_tick(render_id, render_tick)
            if position is None:
                position = world_data["position"]
            world_polygon = transform_polygon(
                polygon, position, world_data["rotation"], world_data["scale"]
            )
            if world_polygon:
                arcade.draw_polygon_outline(
                    world_polygon, settings["color"], line_width=settings["width"]
                )

    def _apply_trigger_zone(self, data):
        """Запоминает триггер-зону, присланную Stream, для оверлея."""

        render_id = data.get("render_id")
        points = data.get("points")
        if render_id is None or not points:
            self._remove_trigger_zone(render_id)
            return
        render_id = int(render_id)
        try:
            normalized = validate_convex_polygon(points)
        except (TypeError, ValueError) as error:
            self.print(
                f"Некорректная триггер-зона render_id {render_id}: {error}"
            )
            return
        zones = getattr(self, "_trigger_zones_by_render_id", None)
        if zones is None:
            zones = {}
            self._trigger_zones_by_render_id = zones
        zones[render_id] = {
            "points": normalized,
            "bounds": polygon_bounds(normalized),
            "name": str(data.get("name") or ""),
            "class": str(data.get("class") or ""),
            "type": str(data.get("type") or "trigger_object"),
            "activates": dict(data.get("activates") or {}),
        }
        labels = getattr(self, "_trigger_labels_by_render_id", None)
        if labels is not None:
            labels.pop(render_id, None)

    def _remove_trigger_zone(self, render_id):
        if render_id is None:
            return
        render_id = int(render_id)
        zones = getattr(self, "_trigger_zones_by_render_id", None)
        if zones is not None:
            zones.pop(render_id, None)
        labels = getattr(self, "_trigger_labels_by_render_id", None)
        if labels is not None:
            labels.pop(render_id, None)

    def _draw_trigger_overlay(self):
        """Рисует контуры триггер-зон поверх мира.

        Зоны не имеют спрайта, поэтому рисуются отдельно от ``renders``.
        Контур берётся из уже готовых мировых вершин, а имя зоны кэшируется
        как ``arcade.Text``, чтобы не создавать текст каждый кадр.
        """

        settings = self.overlay_settings.get("trigger")
        if settings is None or not settings["enabled"]:
            return
        zones = getattr(self, "_trigger_zones_by_render_id", None)
        if not zones:
            return
        labels = getattr(self, "_trigger_labels_by_render_id", None)
        if labels is None:
            labels = {}
            self._trigger_labels_by_render_id = labels
        color = settings["color"]
        width = settings["width"]
        for render_id, zone in zones.items():
            points = zone["points"]
            if not points:
                continue
            arcade.draw_polygon_outline(points, color, line_width=width)
            name = zone["name"]
            if not name:
                continue
            label = labels.get(render_id)
            if label is None or label.text != name:
                min_x, max_x, _min_y, max_y = zone["bounds"]
                label = arcade.Text(
                    name,
                    (min_x + max_x) * 0.5,
                    max_y + 4,
                    color=color,
                    font_size=10,
                    anchor_x="center",
                    anchor_y="bottom",
                )
                labels[render_id] = label
            label.draw()

    def _info_static_for(self, render_id, now=None):
        """Возвращает статическую идентичность и скрипты из команды add."""

        return self._info_static_cache.get(render_id)

    def _draw_info_categories(self, render_tick):
        categories = ("id", "name", "coords", "scripts", "transform")
        enabled = {
            category: self.overlay_settings.get(f"info_{category}")["enabled"]
            for category in categories
        }
        if self.overlay_settings.get("info")["enabled"]:
            enabled = {category: True for category in categories}
        if not any(enabled.values()):
            return

        for render_id, sprite in self._sprites_by_render_id.items():
            if sprite.alpha <= 0:
                continue
            static = self._info_static_for(render_id)
            if static is None:
                continue
            world = self._world_data_by_render_id.get(render_id, {})
            position = self._position_at_tick(render_id, render_tick)
            if position is None:
                position = world.get("position", (0, 0))

            lines = []
            if enabled["id"]:
                lines.append(
                    f"ID: {static['object_id']} / render {render_id}"
                )
            if enabled["name"]:
                lines.append(
                    f"{static['name']} | {static['class']} | "
                    f"{static['type']} | "
                    f"layer: {world.get('layer', 0):g}"
                )
            if enabled["coords"]:
                lines.append(f"x={position[0]:.0f}, y={position[1]:.0f}")
            if enabled["scripts"]:
                lines.append(f"scripts: {static['scripts']}")
            if enabled["transform"]:
                lines.append(
                    f"angle={world.get('rotation', 0):.1f}, "
                    f"scale={world.get('scale', 1):.2f}"
                )
            if not lines:
                continue

            screen_position = self.camera.project(position)
            sprite_top = screen_position.y + sprite.height * self.camera.zoom / 2
            label_y = sprite_top + 5
            label_content = "\n".join(lines)
            label = self._info_text_by_render_id.get(render_id)
            if label is None:
                label = arcade.Text(
                    label_content, screen_position.x, label_y,
                    color=(255, 255, 255, 255), font_size=10,
                    width=max(100, self.width - 12), align="center",
                    multiline=True, anchor_x="center", anchor_y="bottom",
                )
                self._info_text_by_render_id[render_id] = label
            elif label.text != label_content:
                label.text = label_content
            label.x = screen_position.x
            label.y = label_y
            label.draw()

    def _resolve_asset_path(self, path):
        asset_path = Path(path).expanduser()
        if not asset_path.is_absolute():
            asset_path = self.PROJECT_DIR / asset_path
        return str(asset_path.resolve())

    def _texture_for_path(self, path):
        """Разрешает путь к спрайту или возвращает прозрачную текстуру для "None"."""

        if _is_no_sprite(path):
            return self._no_sprite_texture
        return self._load_texture(self._resolve_asset_path(path))

    def _load_texture(self, path):
        """Загружает текстуру, возвращая видимую заглушку при ошибке."""

        texture = self._textures.get(path)
        if texture is not None:
            return texture
        if path in self._failed_textures:
            return self._fallback_texture

        try:
            texture = arcade.load_texture(path)
        except Exception as error:
            self._failed_textures.add(path)
            self.print(f"Не удалось загрузить текстуру {path!r}: {error}")
            return self._fallback_texture

        self._textures[path] = texture
        return texture

    def _clear(self, data):
        clear_changes = getattr(self.visual_cache, "clear_changes", None)
        if clear_changes is not None:
            for render_id in self._sprites_by_render_id:
                clear_changes(render_id)
        self.renders.clear()

        self._sprites_by_render_id.clear()
        buckets = getattr(self, "_render_ids_by_stripe", None)
        if buckets is not None:
            for bucket in buckets:
                bucket.clear()
        self._render_order_dirty = False
        self._hit_cells.clear()
        self._hit_geometry_by_render_id.clear()
        self._hit_bounds_by_render_id.clear()
        self._hit_max_extent = 0.0
        self._hit_max_count = 0
        self._hit_large_ids.clear()
        self._hit_dirty_ids.clear()
        self._world_data_by_render_id.clear()
        self._position_history_by_render_id.clear()
        self._moving_render_ids.clear()
        self._latest_tick_by_render_id.clear()
        self._scripted_render_ids.clear()
        self._waiting_updates.clear()
        self._colliders_by_render_id.clear()
        trigger_zones = getattr(self, "_trigger_zones_by_render_id", None)
        if trigger_zones is not None:
            trigger_zones.clear()
        trigger_labels = getattr(self, "_trigger_labels_by_render_id", None)
        if trigger_labels is not None:
            trigger_labels.clear()
        self._info_text_by_render_id.clear()
        self._info_static_cache.clear()
        self._failed_textures.clear()
        audio = getattr(self, "audio", None)
        if audio is not None:
            # Сцена сменилась: музыка и звуковые петли прошлой сцены не
            # должны пережить её очистку.
            audio.stop_all()
        authoritative = getattr(self, "_net_authoritative_ids", None)
        if authoritative is not None:
            authoritative.clear()
        predicted = getattr(self, "_net_predicted_ids", None)
        if predicted is not None:
            predicted.clear()
        pending_net = getattr(self, "_net_pending_render_state", None)
        if pending_net is not None:
            pending_net.clear()
        paths = getattr(self, "_net_sprite_paths", None)
        if paths is not None:
            paths.clear()
        self._camera_target_id = -1
        self.camera_target_cache.set(-1)

    def _visual_bucket_add(self, render_id):
        buckets = getattr(self, "_render_ids_by_stripe", None)
        if buckets is not None:
            buckets[render_id % len(buckets)].add(render_id)

    def _visual_bucket_discard(self, render_id):
        buckets = getattr(self, "_render_ids_by_stripe", None)
        if buckets is not None:
            buckets[render_id % len(buckets)].discard(render_id)

    def _store_static_info(self, render_id, data):
        """Сохраняет идентичность и скрипты из команды add для оверлея."""

        identity = data.get('identity') or {}
        scripts = data.get('scripts') or ()
        self._info_static_cache[render_id] = {
            "object_id": data.get('object_id', "?"),
            "name": identity.get("name", "-"),
            "class": identity.get("class", "-"),
            "type": identity.get("type") or data.get('object_type') or "-",
            "scripts": ", ".join(Path(path).name for path in scripts) or "-",
            "predict": bool(data.get('predict')),
        }

    def _add_sprite(self, data):

        render_id = data['render_id']
        # Снапшот мог прийти раньше, чем Stream прислал команду add.  Забираем
        # состояние до _remove_sprite: он очищает тот же словарь ожиданий.
        pending_net = getattr(self, "_net_pending_render_state", None)
        network_state = (
            pending_net.pop(render_id, None) if pending_net else None
        )
        # Авторитетный объект уже нарисован по снапшоту.  Запоздавшая
        # локальная команда add для того же render_id не должна перетирать
        # серверное состояние; исключение — наш собственный сетевой спавн.
        authoritative = getattr(self, "_net_authoritative_ids", None)
        if (not data.get("__net_spawn__")
                and authoritative is not None
                and render_id in authoritative
                and render_id in self._sprites_by_render_id):
            return
        self._remove_sprite(data, reset_camera=False)

        world_data = {
            'position': (data['x'], data['y']),
            'scale':    data.get('scale',1.0),
            'rotation': data.get('rotation', 0.0),
            'alpha':    data.get('alpha', 1.0),
            'layer':    float(data.get('layer', 0.0)),
        }

        predicted_here = render_id in getattr(self, "_net_predicted_ids", ())
        if not predicted_here and data.get('predict'):
            owner_id = int(getattr(self, "_net_owner_render_id", 0) or 0)
            predicted_here = owner_id > 0 and render_id == owner_id

        if (
            network_state is not None
            and not is_camera_object(data)
            and not predicted_here
        ):
            self._net_authoritative_ids.add(render_id)
            self._net_sprite_paths[render_id] = network_state.sprite
            world_data.update({
                'position': (network_state.x, network_state.y),
                'scale': network_state.scale,
                'rotation': network_state.rotation,
                'alpha': network_state.alpha,
                'layer': network_state.layer,
            })

        image_path = data.get('path')
        texture = self._texture_for_path(image_path)
        sprite = arcade.Sprite(
            path_or_texture=texture,
            scale=world_data['scale'],
            angle=world_data['rotation'],
        )
        sprite._engine_render_id = render_id
        sprite._engine_sort_key = (world_data['layer'], -render_id)

        self.renders.append(sprite)

        self._sprites_by_render_id[render_id] = sprite
        self._world_data_by_render_id[render_id] = world_data
        self._visual_bucket_add(render_id)
        if data.get('scripted'):
            self._scripted_render_ids.add(render_id)
        self._render_order_dirty = True

        self._store_static_info(render_id, data)
        collider = data.get('collider')
        if collider is not None:
            try:
                self._colliders_by_render_id[render_id] = (
                    self._get_collider_polygon(collider)
                )
            except (TypeError, ValueError) as error:
                self.print(
                    f"Некорректный коллайдер render_id {render_id}: {error}"
                )
        record_tick = data.get('tick', round(
            float(data.get('sim_time', self.Time.get())) / self.SIMULATION_TICK
        ))
        if network_state is not None and self._net_last_sample_tick:
            record_tick = self._net_last_sample_tick
        self._record_position(
            render_id,
            world_data['position'],
            record_tick,
        )

        self._apply_world_transform(sprite, world_data)
        self._hit_mark_dirty(render_id)

    def _remove_sprite(self, data, reset_camera=True):

        render_id = data['render_id']
        clear_changes = getattr(self.visual_cache, "clear_changes", None)
        if clear_changes is not None:
            clear_changes(render_id)
        sprite = (self._sprites_by_render_id.pop(render_id, None))
        self._visual_bucket_discard(render_id)

        if sprite is not None:
            self.renders.remove(sprite)
            self._render_order_dirty = True

        if reset_camera and self._camera_target_id == render_id:
            self._camera_target_id = -1
            self.camera_target_cache.set(-1)

        self._hit_remove(render_id)
        self._info_static_cache.pop(render_id, None)
        self._world_data_by_render_id.pop(render_id, None)
        self._position_history_by_render_id.pop(render_id, None)
        self._moving_render_ids.discard(render_id)
        self._latest_tick_by_render_id.pop(render_id, None)
        self._scripted_render_ids.discard(render_id)
        self._waiting_updates.pop(render_id, None)
        self._colliders_by_render_id.pop(render_id, None)
        self._remove_trigger_zone(render_id)
        self._info_text_by_render_id.pop(render_id, None)
        authoritative = getattr(self, "_net_authoritative_ids", None)
        if authoritative is not None:
            authoritative.discard(render_id)
        pending_net = getattr(self, "_net_pending_render_state", None)
        if pending_net is not None:
            pending_net.pop(render_id, None)
        paths = getattr(self, "_net_sprite_paths", None)
        if paths is not None:
            paths.pop(render_id, None)
        motion_ticks = getattr(self, "_net_last_motion_tick", None)
        if motion_ticks is not None:
            motion_ticks.pop(render_id, None)

    def _apply_update(self, id, sprite, object_data):
        world_data = self._world_data_by_render_id.get(id)
        if world_data is None:
            return

        # Движущиеся спрайты публикуют ровно {'x', 'y'} или {'x', 'y', 'tick'}.
        # Для этого случая обходимся без девяти проверок наличия в словаре и без
        # приведения к float/int в _record_position.
        key_count = len(object_data)

        # Обновления одного поля часты при изменениях, не связанных с позицией
        # (смена слоя, затухание alpha, поворот коллайдера).  Обрабатываем их до
        # общего пути, чтобы они пропускали семь проверок наличия и учёт позиции,
        # который к ним неприменим.
        if key_count == 1:
            if 'tick' in object_data:
                tick = int(object_data['tick'])
                latest_tick = self._latest_tick_by_render_id.get(id)
                if latest_tick is None or tick > latest_tick:
                    self._latest_tick_by_render_id[id] = tick
                return
            if 'rotation' in object_data:
                rotation = object_data['rotation']
                if rotation != world_data['rotation']:
                    world_data['rotation'] = rotation
                    self._hit_mark_dirty(id)
                sprite.angle = rotation
                return
            if 'scale' in object_data:
                scale = object_data['scale']
                if scale != world_data['scale']:
                    world_data['scale'] = scale
                    self._hit_mark_dirty(id)
                sprite.scale = scale
                return
            if 'alpha' in object_data:
                alpha = object_data['alpha']
                world_data['alpha'] = alpha
                sprite.alpha = int(alpha * 255)
                return
            if 'layer' in object_data:
                layer = float(object_data['layer'])
                world_data['layer'] = layer
                sprite._engine_sort_key = (layer, -id)
                self._render_order_dirty = True
                return
            if 'sprite' in object_data:
                sprite.texture = self._texture_for_path(object_data['sprite'])
                self._hit_mark_dirty(id)
                return

        if (key_count <= 3
                and 'x' in object_data
                and 'y' in object_data
                and (key_count == 2 or 'tick' in object_data)):
            tick = object_data.get('tick')
            latest_ticks = self._latest_tick_by_render_id
            if tick is not None:
                tick = int(tick)
                latest_tick = latest_ticks.get(id)
                if latest_tick is None or tick > latest_tick:
                    latest_ticks[id] = tick

            current_x, current_y = world_data['position']
            new_x = object_data['x']
            new_y = object_data['y']
            if new_x != current_x or new_y != current_y:
                world_data['position'] = (new_x, new_y)
                self._moving_render_ids.add(id)
                if tick is None:
                    tick = latest_ticks.get(id)
                    if tick is None:
                        tick = int(self._current_tick())
                self._append_position_sample(id, tick, new_x, new_y)
                # Сетка попаданий обновляется лениво при следующем запросе указателя;
                # отметка здесь повторяла бы одну и ту же проверку ячейки на обновление.
            return

        if 'sprite' in object_data:
            sprite.texture = self._texture_for_path(object_data['sprite'])

        tick = object_data.get('tick')
        if tick is not None:
            tick = int(tick)
            latest_tick = self._latest_tick_by_render_id.get(id)
            if latest_tick is None or tick > latest_tick:
                self._latest_tick_by_render_id[id] = tick

        current_x, current_y = world_data['position']
        position_changed = False

        if 'x' in object_data:
            new_x = object_data['x']
            if new_x != current_x:
                current_x = new_x
                position_changed = True

        if 'y' in object_data:
            new_y = object_data['y']
            if new_y != current_y:
                current_y = new_y
                position_changed = True

        world_data['position'] = (current_x, current_y)

        geometry_changed = 'sprite' in object_data

        if 'scale' in object_data:
            if object_data['scale'] != world_data['scale']:
                geometry_changed = True
            world_data['scale'] = object_data['scale']

        if 'rotation' in object_data:
            if object_data['rotation'] != world_data['rotation']:
                geometry_changed = True
            world_data['rotation'] = object_data['rotation']

        if 'alpha' in object_data:
            world_data['alpha'] = object_data['alpha']

        if 'layer' in object_data:
            layer = float(object_data['layer'])
            world_data['layer'] = layer
            sprite._engine_sort_key = (layer, -id)
            self._render_order_dirty = True

        if position_changed:
            # Повторяющиеся одинаковые позиции — шум heartbeat, а не движение.
            # Их отправка в историю навсегда оставила бы статичный спрайт в
            # наборе интерполяции.
            self._moving_render_ids.add(id)
            record_tick = tick
            if record_tick is None:
                record_tick = self._latest_tick_by_render_id.get(id)
            self._record_position(id, world_data['position'], record_tick)

        if 'scale' in object_data:
            sprite.scale = world_data['scale']
        if 'rotation' in object_data:
            sprite.angle = world_data['rotation']
        if 'alpha' in object_data:
            sprite.alpha = int(world_data['alpha'] * 255)
        if geometry_changed:
            self._hit_mark_dirty(id)
        # Обновления только позиции переиндексируются лениво в _hit_index_dirty();
        # см. быстрый путь выше.

    def _apply_world_transform(self, sprite, world_data):
        world_x, world_y = world_data['position']

        sprite.center_x = world_x
        sprite.center_y = world_y
        sprite.scale = world_data['scale']
        sprite.angle = world_data['rotation']
        sprite.alpha = int(world_data['alpha'] * 255)

    def _draw_debug_overlay(self):
        console = getattr(self, "_debug_console", None)
        if console is None:
            return
        width, height = self.width, self.height
        self.gui_camera.use()

        if console.open:
            left, bottom, panel_width, panel_height = (
                debug_tools.console_panel_rect(width, height)
            )
            arcade.draw_lbwh_rectangle_filled(
                left, bottom, panel_width, panel_height, DEBUG_PANEL
            )
            arcade.draw_lbwh_rectangle_outline(
                left, bottom, panel_width, panel_height,
                (80, 100, 120, 220), 1,
            )

            header = 28.0
            line_height = 17.0
            input_bottom = bottom + 26.0
            input_height = 26.0
            content_top = bottom + panel_height - header
            content_bottom = input_bottom + input_height + 8.0
            visible = max(
                1, int(max(0.0, content_top - content_bottom) / line_height)
            )
            # Прокрутка не должна оставлять в панели меньше одной страницы
            # и не должна заходить под строку ввода.
            console.clamp_scroll(visible)

            scroll = (
                f" · прокрутка {console.scroll}" if console.scroll else ""
            )
            self._debug_text(
                f"КОНСОЛЬ · {len(console.lines)} строк{scroll}",
                left + 12, bottom + panel_height - 10,
                DEBUG_MUTED, 11, anchor_y="top", bold=True,
            )

            y = content_top
            for kind, text in console.tail(visible):
                self._debug_text(
                    text, left + 12, y,
                    DEBUG_COLORS.get(kind, DEBUG_COLORS["info"]),
                    11, anchor_y="top",
                )
                y -= line_height

            arcade.draw_lbwh_rectangle_filled(
                left + 8, input_bottom, panel_width - 16, input_height,
                (24, 30, 39, 255),
            )
            max_characters = max(8, int((panel_width - 40) / (12 * 0.56)))
            input_text = console.input
            if len(input_text) > max_characters:
                input_text = input_text[-max_characters:]
            self._debug_text(
                "> " + input_text + "▏",
                left + 14, input_bottom + input_height / 2,
                (255, 255, 255), 12, anchor_y="center",
            )
            self._debug_text(
                "Enter — выполнить · ↑/↓ — история · "
                "PgUp/PgDn — журнал · Esc — закрыть",
                left + 12, bottom + 12, DEBUG_MUTED, 9,
                anchor_y="bottom",
            )
        else:
            hint = "F2 — свободная камера · F3 — консоль"
            hint_width = len(hint) * 5.9 + 16
            arcade.draw_lbwh_rectangle_filled(
                8, 8, hint_width, 20, (12, 16, 22, 190)
            )
            self._debug_text(
                hint, 16, 13, DEBUG_MUTED, 10, anchor_y="bottom",
            )

        if getattr(self, "_debug_free_cam", False):
            self._debug_text(
                "СВОБОДНАЯ КАМЕРА · WASD/стрелки · колесо — масштаб · "
                "СКМ/ПКМ — панорама",
                width - 10, height - 28, DEBUG_ACCENT, 11,
                anchor_x="right", anchor_y="center", bold=True,
            )

    def on_draw(self):
        self.clear()

        render_tick = self._resolve_render_tick()
        self._interpolate_sprite_positions(render_tick)
        self._apply_net_rotation_offsets()
        self._track_camera_target(render_tick)
        self._update_audio_listener()

        self.camera.use()
        self.renders.draw()
        self._draw_collision_overlay(render_tick)
        self._draw_trigger_overlay()

        self.gui_camera.use()
        self._draw_info_categories(render_tick)
        self.fps_text.draw()
        if getattr(self, "net_client", None) is not None:
            self.net_text.draw()
        if getattr(self, "debug", False):
            self._draw_debug_overlay()

        if (getattr(self, "_debug_smoke_ready", False)
                and not getattr(self, "_debug_smoke_done", False)):
            self._debug_smoke_done = True
            screenshot_path = getattr(self, "_debug_screenshot_path", None)
            if screenshot_path:
                target = Path(screenshot_path)
                target.parent.mkdir(parents=True, exist_ok=True)
                arcade.get_image().save(target)
                print(f"render: снимок сохранён в {target}", flush=True)
            print("render: smoke ok", flush=True)
            arcade.exit()

    # -- сетевой клиент ---------------------------------------------------

    def _apply_net_rotation_offsets(self):
        """Дорисовывает затухающий поворот после CORRECTION."""

        corrections = getattr(self, "_net_corrections", None)
        if corrections is None:
            return
        sprites = self._sprites_by_render_id
        world_data = self._world_data_by_render_id
        for render_id, (_dx, _dy, drot) in corrections.sample_all().items():
            sprite = sprites.get(render_id)
            world = world_data.get(render_id)
            if sprite is not None and world is not None and drot:
                sprite.angle = world['rotation'] + drot

    def _net_update(self, delta_time):
        """Принимает снапшоты/коррекции и отправляет ввод с заявками."""

        client = getattr(self, "net_client", None)
        if client is None:
            return

        client.pump(0.0)
        if not client.connected:
            if not self._net_disconnect_reported:
                self._net_disconnect_reported = True
                rejected = getattr(client, "rejected", None)
                reason = str(rejected[1] or "") if rejected else ""
                if reason:
                    self.print(f"сервер отключил клиента: {reason}")
                else:
                    self.print("соединение с сервером потеряно")
            self.net_text.text = "NET: disconnected"
            return

        if self._apply_net_scene_changes():
            # Сообщения пришли одним пакетом: всё, что было до SCENE, уже
            # относится к выброшенному миру.
            client.drain_events()
        self._apply_net_events()
        self._apply_net_snapshots()
        self._apply_net_corrections()
        self._update_net_status_text(client)

        now = time.monotonic()
        if now - self._net_last_ping >= NET_PING_PERIOD:
            self._net_last_ping = now
            client.ping()

        # Arcade вызывает on_update ~100 раз в секунду, но темп не гарантирован.
        # Считаем по времени и шлём не больше двух кадров за проход, чтобы не
        # копить очередь на сервере.
        self._net_input_accumulator += max(0.0, float(delta_time))
        sent = 0
        tick = int(self._current_tick())
        last_tick = getattr(self, "_net_last_input_tick", -1)
        while (
            self._net_input_accumulator >= NET_INPUT_PERIOD
            and sent < 2
        ):
            self._net_input_accumulator -= NET_INPUT_PERIOD
            # Один кадр на тик симуляции. Если тик не сменился, кадр был бы
            # дублем: сервер применил бы его на следующем тике, а заявка
            # клиента не изменилась бы.
            if tick == last_tick:
                continue
            last_tick = tick
            self._net_last_input_tick = tick
            self._send_net_input(client)
            sent += 1
        if self._net_input_accumulator > NET_INPUT_PERIOD * 3:
            self._net_input_accumulator = NET_INPUT_PERIOD * 3

    def _update_net_status_text(self, client):
        welcome = getattr(client, "welcome", None)
        players = welcome.max_players if welcome is not None else 0
        # ``owner_render_id == 0`` одновременно означает и первый owner-слот,
        # и наблюдателя, поэтому роль для него не показываем: иначе хост
        # видел бы «observer», хотя его платформа управляется.
        role = (
            f" owner={self._net_owner_render_id}"
            if self._net_owner_render_id
            else ""
        )
        self.net_text.text = (
            f"NET: {client.name} id={client.client_id}{role} "
            f"rtt={client.rtt_us // 1000}ms/{players}p"
        )

    def _send_net_input(self, client):
        from net.keys import pack_keys
        from net.protocol import make_input_frame, state_crc

        keys = tuple(self._net_pressed_keys)
        mouse_x, mouse_y = self._net_mouse_world
        claims = []
        for render_id in self._net_claimed_ids():
            world = self._world_data_by_render_id.get(render_id)
            if world is None:
                continue
            x, y = world['position']
            rotation = world['rotation']
            claims.append((
                render_id,
                float(x),
                float(y),
                float(rotation),
                state_crc(x, y, rotation),
            ))
        claims = tuple(claims)
        clicks = self._net_pending_clicks
        self._net_pending_clicks = []
        frame = make_input_frame(
            0,
            0,
            keys,
            mouse_x=mouse_x,
            mouse_y=mouse_y,
            buttons=self._net_buttons,
            clicks=clicks,
            claims=claims,
        )
        client.send_input(frame)

    def _apply_net_corrections(self):
        corrections = getattr(self, "_net_corrections", None)
        if corrections is None:
            return
        claimed = set(self._net_claimed_ids())
        if not claimed:
            return
        for correction in self.net_client.drain_corrections():
            render_id = int(correction.render_id)
            if render_id not in claimed:
                continue
            world = self._world_data_by_render_id.get(render_id)
            if world is None:
                continue
            old_x, old_y = world['position']
            old_rotation = world['rotation']
            new_x = float(correction.x)
            new_y = float(correction.y)
            new_rotation = float(correction.rotation)
            dx = new_x - old_x
            dy = new_y - old_y
            drot = (new_rotation - old_rotation + 180.0) % 360.0 - 180.0

            # Симуляцию не перематываем: клиент не может откатить чужие
            # скрипты.  Предсказанный объект переводим на серверную базу,
            # чтобы расхождение не повторялось каждый кадр.
            self._send_net_correction(render_id, correction)
            # Рендер тоже сразу считает базой серверное состояние.  Тогда
            # визуальная поправка — это СТАРОЕ минус НОВОЕ: спрайт остаётся
            # на прежнем месте и плавно доезжает до новой базы.  Если
            # прибавить сюда прежнюю разницу (новое минус старое), объект
            # прыгнул бы мимо цели на величину коррекции.
            self._rebase_net_base(
                render_id, world, new_x, new_y, new_rotation
            )
            # Слишком большую ошибку (телепорт) не сглаживаем: база уже
            # новая, а плавный проезд через полкарты выглядел бы хуже
            # мгновенного перехода.
            snap = getattr(self, "_net_correction_snap_distance", 0.0)
            if not snap or dx * dx + dy * dy <= snap * snap:
                corrections.add(render_id, -dx, -dy, -drot)
            self._log_net_correction(render_id, dx, dy, drot)

    def _rebase_net_base(self, render_id, world, x, y, rotation):
        """Переставляет базу рендера объекта на серверное состояние.

        Историю позиций правим на месте: последний отсчёт заменяем серверным,
        иначе в кадре между коррекцией и следующим ``fixed_update`` рендер
        продолжил бы интерполировать от старого места и дёрнулся бы.
        """

        world['position'] = (x, y)
        world['rotation'] = rotation
        histories = getattr(self, '_position_history_by_render_id', None)
        if not histories:
            return
        history = histories.get(render_id)
        if not history:
            return
        last = history[-1]
        tick = last[0]
        if len(last) >= 3:
            history[-1] = (tick, x, y)
        else:
            history[-1] = (tick, (x, y))

    def _send_net_correction(self, render_id, correction):
        """Передаёт предсказанному объекту истинное состояние сервера.

        Клиент продолжает симуляцию с принятой позиции: ``VisualCache``
        обновляется в клиентском ``Stream``, а ближайший ``fixed_update``
        прочитает новую позицию.  Без этого коррекции были бы только
        визуальными: предсказание навсегда осталось бы сдвинутым, и сервер
        присылал бы новую ``CORRECTION`` на каждый кадр.
        """

        stream = getattr(self, "main_in_stream", None)
        if stream is None:
            return
        try:
            stream.put({
                "command": "net_correction",
                "render_id": int(render_id),
                "x": float(correction.x),
                "y": float(correction.y),
                "rotation": float(correction.rotation),
                "scale": float(correction.scale),
                "alpha": float(correction.alpha),
            })
        except Exception as error:
            self.print(f"не передать коррекцию {render_id}: {error}")

    def _log_net_correction(self, render_id, dx, dy, drot):
        """Печатает коррекции не чаще раза в ``CORRECTION_LOG_PERIOD``."""

        now = time.monotonic()
        log_times = getattr(self, "_net_correction_log_times", None)
        if log_times is None:
            log_times = self._net_correction_log_times = {}
        last = log_times.get(render_id, 0.0)
        if now - last < self.CORRECTION_LOG_PERIOD:
            return
        log_times[render_id] = now
        self.print(
            f"коррекция {render_id}: dx={dx:.3f} dy={dy:.3f} "
            f"drot={drot:.2f}"
        )

    def _apply_net_scene_changes(self):
        """Реакция на серверную смену сцены.

        Сервер уже очистил мир, поэтому локальный рендер и предсказание
        должны забыть старые ``render_id`` до прихода первого полного
        снапшота.  Локальный Stream перечитывает ту же сцену: он исполняет
        только локальные скрипты и предсказание собственного объекта.
        """

        client = getattr(self, "net_client", None)
        if client is None:
            return False
        drain = getattr(client, "drain_scene_changes", None)
        if drain is None:
            return False
        changed = False
        for change in drain():
            changed = True
            # Владелец мог смениться вместе со сценой: сервер выдаёт новый
            # owner-слот, и Stream обязан передать его скриптовым процессам.
            self._net_owner_render_id = int(
                getattr(change, "owner_render_id", 0) or 0
            )
            self._net_applied_tick = 0
            self._net_last_input_tick = -1
            self._net_input_accumulator = 0.0
            self._net_pending_clicks = []
            self._net_last_sample_tick = 0
            corrections = getattr(self, "_net_corrections", None)
            if corrections is not None:
                corrections.clear()
            self._clear({"command": "clear"})
            self._reload_local_scene(change)
        return changed

    def _apply_net_events(self):
        """Разбирает EVENT-сообщения сервера (звук, UI, ошибки сцены)."""

        client = getattr(self, "net_client", None)
        if client is None:
            return
        drain = getattr(client, "drain_events", None)
        if drain is None:
            return
        for name, payload in drain():
            try:
                self._apply_engine_event(name, payload)
            except Exception:
                self.print(f"Ошибка сетевого события {name!r}")
                traceback.print_exc()

    def _apply_engine_event(self, name, payload):
        """Общая обработка событий скриптов и сервера."""

        if not isinstance(payload, dict):
            payload = {"value": payload}
        audio = getattr(self, "audio", None)

        if name == "audio.play":
            path = payload.get("path")
            if not path or audio is None:
                return
            kwargs = {
                "volume": _event_float(payload.get("volume"), 1.0),
                "pan": _event_float(payload.get("pan"), 0.0),
                "loop": bool(payload.get("loop", False)),
                "speed": _event_float(payload.get("speed"), 1.0),
            }
            if payload.get("spatial"):
                # Источник пришёл с сервера; затухание и панораму каждый
                # клиент считает сам относительно своей камеры.
                kwargs["source"] = payload.get("source")
                kwargs["spatial"] = True
            audio.play(path, **kwargs)
        elif name == "audio.music":
            path = payload.get("path")
            if not path or audio is None:
                return
            audio.play_music(
                path,
                volume=_event_float(payload.get("volume"), 1.0),
                loop=bool(payload.get("loop", True)),
            )
        elif name == "audio.stop":
            path = payload.get("path")
            if audio is not None:
                audio.stop(path)
        elif name == "audio.stop_music":
            if audio is not None:
                audio.stop_music()
        elif name == "audio.stop_all":
            if audio is not None:
                audio.stop_all()
        elif name == "audio.volume":
            if audio is not None:
                audio.set_volume(_event_float(payload.get("volume"), 1.0))
        elif name == "audio.spatial":
            if audio is not None:
                audio.set_spatial(bool(payload.get("enabled", True)))
        elif name == "engine.scene":
            if not payload.get("ok", True):
                self.print(
                    f"scene: {payload.get('error') or 'неизвестная ошибка'}"
                )
        elif name == "engine.net_spawn":
            # Служебный спавн предсказываемого объекта: рендерер создаёт
            # локальную копию с серверным ``render_id`` и дальше ведёт её как
            # owner-объект (заявки и коррекции).
            self._apply_net_spawn(payload)
            return
        elif name == "engine.net_despawn":
            self._apply_net_despawn(payload)
            return

        # Прикладные события — до скриптов: они адресованы сцене, а не
        # рендереру.  Служебные audio.*/engine.* уже обработаны выше и в
        # скрипты не возвращаются, иначе обработчик звука мог бы зациклиться.
        if name.startswith("audio.") or name.startswith("engine."):
            return
        stream = getattr(self, "main_in_stream", None)
        if stream is None:
            return
        try:
            stream.put({
                "command": "dispatch_event",
                "name": name,
                "payload": payload,
            })
        except (EOFError, BrokenPipeError, OSError, ValueError):
            pass

    def _apply_net_spawn(self, payload):
        """Просит Stream создать предсказываемый объект с серверным id."""

        try:
            render_id = int(payload.get("render_id") or 0)
        except (TypeError, ValueError):
            return
        object_data = payload.get("object")
        if render_id <= 0 or not isinstance(object_data, dict):
            return
        predicted = getattr(self, "_net_predicted_ids", None)
        if predicted is None:
            predicted = set()
            self._net_predicted_ids = predicted
        predicted.add(render_id)
        # Снапшот мог прийти раньше события и уже нарисовать объект как
        # авторитетный.  Убираем его, чтобы локальная копия Stream заняла
        # тот же слот без конфликта двух спрайтов.
        authoritative = getattr(self, "_net_authoritative_ids", None)
        was_authoritative = (
            authoritative is not None and render_id in authoritative
        )
        if authoritative is not None:
            authoritative.discard(render_id)
        pending = getattr(self, "_net_pending_render_state", None)
        if pending is not None:
            pending.pop(render_id, None)
        # Спрайт слота снимаем только если он авторитетный (пришёл снапшотом
        # раньше события).  Локальный объект в этом слоте не трогаем: если
        # слот действительно занят, Stream ответит ``net_spawn_failed``, и
        # предсказание снимется без потери чужого спрайта.
        if (
            was_authoritative
            and render_id in getattr(self, "_sprites_by_render_id", {})
        ):
            self._remove_sprite({"render_id": render_id})
        stream = getattr(self, "main_in_stream", None)
        if stream is None:
            return
        item = {
            "render_id": render_id,
            "data": object_data,
        }
        object_key = payload.get("object_key")
        if object_key:
            item["object_key"] = str(object_key)
        try:
            stream.put({"command": "net_spawn", "objects": [item]})
        except (EOFError, BrokenPipeError, OSError, ValueError):
            pass

    def _apply_net_despawn(self, payload):
        """Удаляет локальную копию предсказанного объекта."""

        try:
            render_id = int(payload.get("render_id") or 0)
        except (TypeError, ValueError):
            return
        predicted = getattr(self, "_net_predicted_ids", None)
        if predicted is None:
            return
        if render_id not in predicted:
            return
        predicted.discard(render_id)
        authoritative = getattr(self, "_net_authoritative_ids", None)
        if authoritative is not None:
            authoritative.discard(render_id)
        if render_id in getattr(self, "_sprites_by_render_id", {}):
            self._remove_sprite({"render_id": render_id})
        stream = getattr(self, "main_in_stream", None)
        if stream is None:
            return
        try:
            stream.put({"command": "net_despawn", "render_id": render_id})
        except (EOFError, BrokenPipeError, OSError, ValueError):
            pass

    def _net_claimed_ids(self):
        """render_id, за которые клиент шлёт заявки."""

        owner_id = int(getattr(self, "_net_owner_render_id", 0) or 0)
        candidates = set(getattr(self, "_net_predicted_ids", ()) or ())
        if owner_id > 0:
            candidates.add(owner_id)
        # Заявки имеет смысл слать только для объектов, которые клиент
        # действительно симулирует локально.  Для server-only владельца
        # позицию ведёт снапшот, и заявка только мешала бы.
        return [
            render_id
            for render_id in sorted(candidates)
            if render_id and self._is_predicted_render_id(render_id)
        ]

    def _reload_local_scene(self, change):
        stream = getattr(self, "main_in_stream", None)
        if stream is None:
            return
        action = "load" if int(getattr(change, "action", 1)) == 1 else "reset"
        message = {
            "command": "scene",
            "action": action,
            "remote": True,
            "owner_render_id": int(
                getattr(self, "_net_owner_render_id", 0) or 0
            ),
        }
        scene = str(getattr(change, "scene", "") or "")
        if action == "load" and scene:
            message["path"] = scene
        try:
            stream.put(message)
        except Exception:
            self.print("не удалось перечитать локальную сцену")

    def _apply_net_snapshots(self):
        client = self.net_client
        snapshot = client.last_snapshot
        if snapshot is None:
            return
        tick = int(snapshot.tick)
        if tick == self._net_applied_tick:
            return
        self._net_applied_tick = tick

        state = client.state
        # Переводим серверный тик в локальную шкалу рендера: снапшот уже
        # устарел на несколько тиков, и интерполяция должна это учитывать.
        age = max(0, int(client.next_tick()) - tick)
        sample_tick = int(round(self._current_tick() - age))
        self._net_last_sample_tick = sample_tick

        sprites = self._sprites_by_render_id
        for render_id, object_state in state.objects.items():
            if self._is_camera_render_id(render_id):
                # Камера локальна для окна: даже ошибочная запись в снапшоте
                # не должна двигать её у этого клиента.
                authoritative = getattr(
                    self, "_net_authoritative_ids", None
                )
                if authoritative is not None:
                    authoritative.discard(render_id)
                pending = getattr(
                    self, "_net_pending_render_state", None
                )
                if pending is not None:
                    pending.pop(render_id, None)
                continue
            if self._is_predicted_render_id(render_id):
                # Предсказанные объекты ведёт локальная симуляция: снапшот
                # подтверждает только присутствие, но не перетирает позицию.
                continue
            if render_id not in self._net_authoritative_ids:
                self._net_authoritative_ids.add(render_id)
                # Локальная история могла уйти вперёд; серверная правда
                # начинает новую ветку.
                history = self._position_history_by_render_id.get(render_id)
                if history is not None:
                    history.clear()
            sprite = sprites.get(render_id)
            if sprite is None:
                if not self._net_spawn_remote_sprite(
                    render_id, object_state, sample_tick
                ):
                    self._net_pending_render_state[render_id] = object_state
                    continue
                sprite = sprites.get(render_id)
                if sprite is None:
                    continue
            self._apply_net_object_state(
                render_id, sprite, object_state, sample_tick
            )

        # Объект исчез из снапшота — сервер его удалил.  Список копируем,
        # потому что _remove_sprite чистит то же множество.
        missing = [
            render_id
            for render_id in tuple(self._net_authoritative_ids)
            if render_id not in state.objects
        ]
        for render_id in missing:
            self._remove_sprite({"render_id": render_id})

    def _net_spawn_remote_sprite(self, render_id, object_state, tick):
        """Рисует объект, который создан только на сервере.

        Серверный скрипт (например, компонент) может создать реплицируемый
        объект, которого нет в локальном Stream клиента.  Снапшот уже содержит
        все поля визуала, поэтому спрайт создаётся сразу, не дожидаясь команды
        ``add`` — иначе такие объекты оставались бы невидимыми.
        """

        if not getattr(object_state, "sprite", ""):
            return False
        if not hasattr(self, "renders"):
            return False

        render_id = int(render_id)
        pending = getattr(self, "_net_pending_render_state", None)
        if pending is not None:
            pending.pop(render_id, None)
        data = {
            "render_id": render_id,
            "path": object_state.sprite,
            "x": float(object_state.x),
            "y": float(object_state.y),
            "scale": float(object_state.scale),
            "rotation": float(object_state.rotation),
            "alpha": float(object_state.alpha),
            "layer": float(object_state.layer),
            "tick": int(tick),
            "object_id": f"net:{render_id}",
            "object_type": "dynamic_object",
            "identity": {},
            "scripts": (),
            "scripted": True,
            "__net_spawn__": True,
        }
        try:
            self._add_sprite(data)
        except Exception as error:
            self.print(
                f"не удалось создать сетевой спрайт {render_id}: {error}"
            )
            return False
        self._net_authoritative_ids.add(render_id)
        self._net_sprite_paths[render_id] = object_state.sprite
        if pending is not None:
            pending.pop(render_id, None)
        return True

    def _apply_net_object_state(self, render_id, sprite, object_state, tick):
        if self._is_camera_render_id(render_id):
            return
        world_data = self._world_data_by_render_id.get(render_id)
        if world_data is None:
            return

        old_x, old_y = world_data['position']
        x = float(object_state.x)
        y = float(object_state.y)
        rotation = float(object_state.rotation)
        scale = float(object_state.scale)
        alpha = float(object_state.alpha)
        layer = float(object_state.layer)

        old_path = self._net_sprite_paths.get(render_id)
        if object_state.sprite and object_state.sprite != old_path:
            self._net_sprite_paths[render_id] = object_state.sprite
            sprite.texture = self._texture_for_path(object_state.sprite)

        geometry_changed = (
            rotation != world_data['rotation']
            or scale != world_data['scale']
        )
        world_data['position'] = (x, y)
        world_data['rotation'] = rotation
        world_data['scale'] = scale
        world_data['alpha'] = alpha
        if layer != world_data['layer']:
            world_data['layer'] = layer
            sprite._engine_sort_key = (layer, -render_id)
            self._render_order_dirty = True

        sprite.position = (x, y)
        sprite.angle = rotation
        sprite.scale = scale
        sprite.alpha = int(alpha * 255)
        if geometry_changed:
            self._hit_mark_dirty(render_id)

        if x != old_x or y != old_y:
            self._moving_render_ids.add(render_id)
            motion_ticks = getattr(self, "_net_last_motion_tick", None)
            if motion_ticks is not None:
                motion_ticks[render_id] = tick
        # Отсчёт пишем и для неподвижного объекта: снапшот подтверждает, что он
        # стоит на месте.  Иначе история обрывается на последнем движении,
        # рендер уходит за её конец, экстраполирует объект вперёд, а затем
        # откатывает назад, когда тот считается простаивающим.
        self._record_position(render_id, (x, y), tick)


class ManagedQueue:
    """Очередь команд на обычном ``multiprocessing.Queue``.

    Manager-очередь добавляла два запроса к серверу Manager на каждое
    сообщение (``put`` и ``get``).  Для команд движка достаточно штатной
    межпроцессной очереди: она уже потокобезопасна и поддерживает несколько
    производителей.
    """

    def __init__(self, maxsize=1024):
        self._queue = multiprocessing.Queue(maxsize=maxsize)

    def put(self, item, *args, **kwargs):
        return self._queue.put(item, *args, **kwargs)
    def get(self, *args, **kwargs):
        return self._queue.get(*args, **kwargs)
    def get_nowait(self):
        return self._queue.get(False)
    def empty(self):
        return self._queue.empty()
    def qsize(self):
        return self._queue.qsize()
    def close(self):
        return self._queue.close()


class RenderInQueue(ManagedQueue):
    pass

class RenderOutQueue(ManagedQueue):
    pass

class MainInQueue(ManagedQueue):
    pass

class MainOutQueue(ManagedQueue):
    pass

class ProccesInQueue(ManagedQueue):
    pass

def tact_counter(start, tact_time, EngineState, stop_event):

    while not stop_event.wait(tact_time):
        elapsed = time.monotonic() - start
        EngineState.set_many(0, {
            "time": round(elapsed, 5),
            "tick": int(elapsed / tact_time),
        })

def _client_ssl_context(args):
    """Собирает TLS-контекст клиента по флагам CLI или ``None`` для TCP."""

    enabled = getattr(args, "ssl", False) or bool(getattr(args, "ssl_cert", None))
    if not enabled:
        return None
    from net.tls import create_client_context

    cafile = getattr(args, "ssl_ca", None)
    if not cafile and getattr(args, "ssl_cert", None):
        # В режиме host сертификат сервера — самодостаточная точка доверия.
        cafile = args.ssl_cert
    if cafile and not os.path.isfile(cafile):
        raise SystemExit(f"TLS: файл сертификата не найден: {cafile}")
    try:
        return create_client_context(
            cafile, insecure=bool(getattr(args, "ssl_insecure", False))
        )
    except (OSError, ValueError) as error:
        raise SystemExit(
            f"TLS: не удалось загрузить сертификат "
            f"{cafile or 'из системного хранилища'}: {error}"
        ) from error


def _connect_net_client(args, scene_arg, ssl_context=None):
    """Подключается к серверу с повторами: host-сервер стартует не мгновенно."""

    from net.client import NetClient
    from net.hashes import compute_hashes

    scene_hash, scripts_hash = compute_hashes(scene_arg)
    if ssl_context is None:
        ssl_context = _client_ssl_context(args)
    client = NetClient(
        args.host,
        args.port,
        name=args.name,
        scene_hash=scene_hash,
        scripts_hash=scripts_hash,
        token=args.token,
        ssl_context=ssl_context,
        server_hostname=getattr(args, "ssl_hostname", None),
    )
    deadline = time.monotonic() + NET_CONNECT_TIMEOUT
    last_error = None
    while time.monotonic() < deadline:
        try:
            welcome = client.connect(timeout=2.0)
            return client, welcome
        except (ConnectionRefusedError, TimeoutError, OSError) as error:
            last_error = error
            time.sleep(0.25)
        except ConnectionError:
            # Сервер ответил и отклонил вход (хэши, токен, лимит игроков).
            # Повторять бессмысленно.
            client.close()
            raise
    client.close()
    raise SystemExit(
        f"не удалось подключиться к {args.host}:{args.port}: {last_error}"
    )


def _start_host_server(args, scene_arg):
    """Запускает headless-сервер отдельным процессом для режима host."""

    command = [
        sys.executable,
        str(_PROJECT_DIR / "server_main.py"),
        "--port", str(args.port),
        "--max-players", str(args.max_players),
        "--anticheat", args.anticheat,
        "--no-console",
    ]
    if scene_arg:
        command.append(scene_arg)
    if args.token:
        command.extend(["--token", args.token])
    if args.aoi_radius is not None:
        command.extend(["--aoi-radius", str(args.aoi_radius)])
    if args.ssl_cert:
        command.extend(["--ssl-cert", args.ssl_cert])
        if args.ssl_key:
            command.extend(["--ssl-key", args.ssl_key])
    env = os.environ.copy()
    if scene_arg:
        env["PYENGINE_SCENE"] = scene_arg
    return subprocess.Popen(
        command,
        cwd=str(_PROJECT_DIR),
        env=env,
    )


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Клиент pyengine: одиночная игра или мультиплеер"
    )
    parser.add_argument(
        "--mode", choices=("solo", "join", "host"), default="solo",
        help="solo — без сети; join — подключиться; host — поднять сервер и войти",
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=7777)
    parser.add_argument("--name", default="player")
    parser.add_argument("--token", default="")
    parser.add_argument("--scene", default=None,
                        help="файл сцены (по умолчанию PYENGINE_SCENE)")
    parser.add_argument(
        "--ui", default=None,
        help="запустить UI-документ *.ui.html без сцены и симуляции",
    )
    parser.add_argument(
        "--ui-size", default="960x640",
        help="размер окна для --ui в формате 960x640",
    )
    parser.add_argument(
        "--debug", action="store_true",
        help="свободная камера, мини-консоль и увеличенное окно",
    )
    parser.add_argument(
        "--no-console", action="store_true",
        help="не запускать внешний консольный поток",
    )
    parser.add_argument(
        "--smoke", action="store_true", help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--screenshot", default=None, help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--debug-console", action="store_true", help=argparse.SUPPRESS,
    )
    parser.add_argument("--max-players", type=int, default=8)
    parser.add_argument("--anticheat", choices=("log", "kick"), default="log")
    parser.add_argument(
        "--aoi-radius", type=float, default=None,
        help="радиус зоны интереса для host-сервера; 0 — слать всё",
    )
    parser.add_argument(
        "--ssl", action="store_true",
        help="подключаться к серверу по TLS (join)",
    )
    parser.add_argument(
        "--ssl-ca", default=None,
        help="PEM-файл с доверенным сертификатом/цепочкой для проверки",
    )
    parser.add_argument(
        "--ssl-insecure", action="store_true",
        help="не проверять сертификат сервера (только для отладки)",
    )
    parser.add_argument(
        "--ssl-hostname", default=None,
        help="имя хоста для проверки сертификата (по умолчанию --host)",
    )
    parser.add_argument(
        "--ssl-cert", default=None,
        help="PEM-сертификат для host-сервера; включает TLS и для клиента",
    )
    parser.add_argument(
        "--ssl-key", default=None,
        help="PEM-ключ сертификата host-сервера",
    )
    args = parser.parse_args(argv)

    # UI-режим не поднимает симуляцию, сеть и Manager: это отдельное окно
    # нативного UI.  Ошибки схемы печатаются до создания окна.
    if args.ui:
        from .ui_runtime import run_ui

        return run_ui(
            args.ui,
            args.ui_size,
            screenshot=args.screenshot,
            smoke=args.smoke,
        )

    # TLS проверяем до создания Manager и процессов, чтобы опечатка в пути
    # не оставляла после себя висящие shared memory и воркеры.
    if args.ssl_cert:
        keyfile = args.ssl_key or args.ssl_cert
        for label, path in (("сертификат", args.ssl_cert), ("ключ", keyfile)):
            if not os.path.isfile(path):
                raise SystemExit(f"TLS: {label} не найден: {path}")
    client_ssl_context = _client_ssl_context(args)

    # Manager остаётся только для событий ввода, которые читают скрипты.
    # Очереди команд, блокировки, статусы воркеров и реестр объектов больше
    # не ходят через его сервер.
    manager = multiprocessing.Manager()

    render_in_stream = RenderInQueue()
    render_out_stream = RenderOutQueue()
    main_in_stream = MainInQueue()
    main_out_stream = MainOutQueue()
    console_out_stream = MainOutQueue()

    # Один процесс симуляции с кооперативным планировщиком.  Очередь и
    # status-list пока сохранены для совместимости Stream, но воркеры больше
    # не размножаются по числу ядер: скрипты выполняет один поток.
    worker_count = 1
    worker_queues = [ProccesInQueue() for _ in range(worker_count)]
    worker_ready = multiprocessing.Array("b", worker_count, lock=False)

    # Реестр объектов теперь принадлежит процессу Stream.  Общий словарь
    # остаётся только для событий мыши/клавиатуры, которые читают скрипты.
    input_cache = manager.dict()
    object_lock = multiprocessing.Lock()
    visual_struct =  {
        'x' : float,
        'y' : float,
        # tick идёт сразу за x/y, поэтому самая горячая запись в visual — один
        # непрерывный диапазон, и ObjectCache.set_position() упаковывает его за вызов.
        'tick' : int,
        'sim_time': float,
        'rotation' : float,
        'scale' : float,
        'alpha' : float,
        'sprite' : str,
        'layer' : float,
    }
    visual_locks = [multiprocessing.Lock() for _ in range(64)]
    visual_dirty_counts = multiprocessing.Array(
        "i", len(visual_locks), lock=False
    )
    visual_dirty_queue = multiprocessing.Array(
        "i",
        len(visual_locks) * (3 + DIRTY_RING_CAPACITY),
        lock=False,
    )
    raw_visual_cache = VisualCache(
        1024 * 1024,
        visual_struct,
        visual_locks,
        visual_dirty_counts,
        dirty_queue=visual_dirty_queue,
        dirty_ring_size=DIRTY_RING_CAPACITY,
    )
    visual_cache = [
        raw_visual_cache.key,
        visual_struct,
        visual_locks,
        visual_dirty_counts,
        raw_visual_cache.capacity,
        visual_dirty_queue,
        DIRTY_RING_CAPACITY,
    ]

    id_struct =  {
        'name' : str,
        'type' : str,
        'class' : str,
        'id' : str,
        'generation' : int,
    }
    id_locks = [multiprocessing.Lock() for _ in range(64)]
    raw_id_cache = IdCache(1024*256, id_struct, id_locks)
    id_cache = [
        raw_id_cache.key, id_struct, id_locks, None, raw_id_cache.capacity,
    ]

    proccess_status_info = multiprocessing.Array(
        "i", worker_count, lock=False
    )
    # Счётчики движка лежат в одном сегменте; скрипты читают их под одной блокировкой.
    raw_engine_state = ObjectCache(
        ENGINE_STATE_SEGMENT_BYTES,
        ENGINE_STATE_STRUCT,
        [multiprocessing.Lock() for _ in range(4)],
    )
    engine_state = [
        raw_engine_state.key,
        ENGINE_STATE_STRUCT,
        raw_engine_state.locks,
        None,
        raw_engine_state.capacity,
    ]
    raw_motion_cache = ObjectCache(
        MOUSE_MOTION_BYTES,
        MOUSE_MOTION_STRUCT,
        [multiprocessing.Lock() for _ in range(8)],
    )
    # Обнулённая разделяемая память сообщала бы ``hovered=0`` до первого события
    # мыши, а скриптам это выглядит как наведение на render_id 0.
    raw_motion_cache.set_many(0, {
        "seq": 0,
        "x": 0.0,
        "y": 0.0,
        "dx": 0.0,
        "dy": 0.0,
        "screen_x": 0.0,
        "screen_y": 0.0,
        "hovered": -1,
    })
    motion_cache_data = [
        raw_motion_cache.key,
        MOUSE_MOTION_STRUCT,
        raw_motion_cache.locks,
        None,
        raw_motion_cache.capacity,
    ]
    raw_keyboard_events = ObjectCache(
        KEYBOARD_EVENT_BYTES,
        KEYBOARD_EVENT_STRUCT,
        [multiprocessing.Lock() for _ in range(16)],
    )
    keyboard_ring_data = [
        raw_keyboard_events.key,
        KEYBOARD_EVENT_STRUCT,
        raw_keyboard_events.locks,
        None,
        raw_keyboard_events.capacity,
    ]
    camera_target_cache = ValueCache(-1)
    camera_scale_cache = ValueCache(1.0)
    camera_state = [camera_target_cache.name, camera_scale_cache.name]
    overlay_settings = console.OverlaySettings()
    lock = multiprocessing.Lock()

    net_client = None
    host_process = None
    net_owner_render_id = 0
    net_player_id = None
    net_max_players = 0
    # Роль процесса Stream определяется режимом.  В сети сервер — единственный
    # источник истины, поэтому клиентский Stream не запускает реплицируемые
    # скрипты: он получает готовое состояние снапшотами.
    net_role = "solo"
    if args.mode != "solo":
        try:
            if args.mode == "host":
                host_process = _start_host_server(args, args.scene)
            net_client, welcome = _connect_net_client(
                args, args.scene, client_ssl_context
            )
            net_owner_render_id = int(
                getattr(welcome, "owner_render_id", 0) or 0
            )
            net_player_id = int(getattr(welcome, "client_id", 0) or 0) or None
            net_max_players = int(getattr(welcome, "max_players", 0) or 0)
            net_role = "client"
            print(
                f"[NET] клиент {welcome.client_id}, "
                f"owner_render_id={net_owner_render_id}, "
                f"max_players={welcome.max_players}",
                flush=True,
            )
        except Exception:
            if host_process is not None:
                host_process.terminate()
            raise

    # Stream стартует после рукопожатия: роль и render_id собственного объекта
    # должны быть известны до запуска скриптов, иначе клиент успел бы
    # предсказать чужие объекты или выполнить серверный скрипт локально.
    logic_process = multiprocessing.Process(
        target=stream.Stream,
        args=(
            engine_state,
            render_in_stream,
            render_out_stream,
            main_in_stream,
            main_out_stream,
            input_cache,
            proccess_status_info,
            worker_queues,
            worker_ready,
            lock,
            visual_cache,
            id_cache,
            object_lock,
            camera_state,
            motion_cache_data,
            keyboard_ring_data,
            console_out_stream,
        ),
        kwargs={
            "scene_file": args.scene,
            "net_role": net_role,
            "net_owner_render_id": net_owner_render_id,
            "net_player_id": net_player_id,
            "net_max_players": net_max_players,
        },
        daemon=False,
    )
    logic_process.start()

    # В отладочном режиме команды принимает мини-консоль окна.  Второй
    # читатель той же очереди ответов мог бы забрать чужие reply.
    if not args.no_console and not args.debug:
        threading.Thread(
            target=console.console,
            args=(
                render_in_stream,
                input_cache,
                proccess_status_info,
                visual_cache,
                id_cache,
                overlay_settings,
                main_in_stream,
                console_out_stream,
                net_client,
            ),
            daemon=True,
        ).start()

    tact_time = FIXED_DT
    game_clock_origin = time.monotonic()
    tact_stop_event = threading.Event()
    tact_thread = threading.Thread(
        target=tact_counter,
        args=(
            game_clock_origin,
            tact_time,
            raw_engine_state,
            tact_stop_event,
        ),
        daemon=True,
    )
    tact_thread.start()

    debug_width = DEBUG_WINDOW_WIDTH if args.debug else 400
    debug_height = DEBUG_WINDOW_HEIGHT if args.debug else 400
    try:
        Game([
            render_in_stream,
            main_in_stream,
            input_cache,
            visual_cache,
            camera_target_cache,
            camera_scale_cache,
            raw_motion_cache,
        ], FieldView(raw_engine_state, "time"),
            width=debug_width, height=debug_height,
            clock_origin=game_clock_origin,
            tick_cache=FieldView(raw_engine_state, "tick"),
            overlay_settings=overlay_settings,
            net_client=net_client,
            net_owner_render_id=net_owner_render_id,
            debug=args.debug,
            console_out_stream=console_out_stream,
            debug_console_open=args.debug_console,
            smoke=args.smoke,
            screenshot_path=args.screenshot)
        arcade.run()

    finally:
        tact_stop_event.set()
        tact_thread.join()

        if net_client is not None:
            try:
                net_client.close()
            except Exception:
                traceback.print_exc()
        if host_process is not None:
            host_process.terminate()
            try:
                host_process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                host_process.kill()

        if logic_process.is_alive():
            logic_process.terminate()

        logic_process.join(timeout=2)

        manager.shutdown()
        raw_visual_cache.close()
        raw_id_cache.close()
        raw_engine_state.close()
        raw_motion_cache.close()
        raw_keyboard_events.close()
        camera_target_cache.close()
        camera_scale_cache.close()


if __name__ == '__main__':
    main()
