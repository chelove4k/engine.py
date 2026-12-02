import contextlib
import io
import json
import math
import multiprocessing
import os
import queue
import shutil
import tempfile
import threading
import time
import types
import unittest
from collections import deque
from pathlib import Path
from unittest.mock import patch

import pyengine.console as console
import pyengine.render as render
import pyengine.scripter_runner as scripter_runner
from pyengine.collision import convex_polygons_overlap, polygon_bounds, transform_polygon
from pyengine.memory_lib import FieldView, ObjectCache, ValueCache
from pyengine import (
    GameObject,
    IdCache,
    Keyboard,
    Mouse,
    REGISTRATION_STASH_PREFIX,
    ClientCommandEvent,
    PlayerEvent,
    TriggerEvent,
    Vector2,
    VisualCache,
    _Camera,
    create_object,
    creat_object,
    load_prefab,
    script,
    stash_stream_responses,
    take_stashed_stream_response,
)
from pyengine.prefabs import collect_prefab_paths, resolve_prefab
from pyengine.scene import validate_object_data
from pyengine.stream import Stream
from pyengine.triggers import filter_matches, validate_trigger
from pyengine.config import (
    ENGINE_STATE_LOOP_FIELDS,
    ENGINE_STATE_SEGMENT_BYTES,
    ENGINE_STATE_STRUCT,
    FIXED_DT,
    KEYBOARD_EVENT_DOWN,
    KEYBOARD_EVENT_FIELDS,
    MAX_CACHE_STRING_BYTES,
    PRESSED_KEY_FIELDS,
    PROJECT_DIR,
    pack_pressed_keys,
    resolve_project_path,
    unpack_input_state,
    unpack_pressed_keys,
)


VISUAL_STRUCT = {
    "x": float,
    "y": float,
    "tick": int,
    "sim_time": float,
    "rotation": float,
    "scale": float,
    "alpha": float,
    "sprite": str,
    "layer": float,
}
ID_STRUCT = {
    "name": str,
    "type": str,
    "class": str,
    "id": str,
    "generation": int,
}


class FakeResponseQueue:
    def __init__(self):
        self.items = []
        self._queue = queue.Queue()

    def put(self, value):
        self.items.append(value)
        self._queue.put(value)

    def get(self, timeout=None):
        return self._queue.get(timeout=timeout)


class FakeRequestQueue:
    def __init__(self, responses, render_id=0, object_id=0, generation=1):
        self.responses = responses
        self.render_id = render_id
        self.object_id = object_id
        self.generation = generation
        self.messages = []

    def put(self, message):
        self.messages.append(message)
        if message["command"] == "register":
            self.responses.put({
                message["request_id"]: {
                    "object_id": self.object_id,
                    "render_id": self.render_id,
                    "generation": self.generation,
                }
            })
        elif message["command"] == "register_many":
            results = [
                {
                    "object_id": self.object_id + offset,
                    "render_id": self.render_id + offset,
                    "generation": self.generation + offset,
                }
                for offset, _item in enumerate(message["objects"])
            ]
            self.responses.put({
                message["request_id"]: {"objects": results},
            })


class CacheTestCase(unittest.TestCase):
    def make_caches(self, size=1024 * 8):
        visual = VisualCache(size, VISUAL_STRUCT)
        identity = IdCache(size, ID_STRUCT)
        self.addCleanup(visual.close)
        self.addCleanup(identity.close)
        return visual, identity

    def make_deps(self, visual, identity):
        responses = FakeResponseQueue()
        requests = FakeRequestQueue(responses)
        deps = {
            "main_in_stream": requests,
            "main_out_stream": responses,
            "objects_cache": {},
            "lock": threading.Lock(),
            "visual_cache": visual,
            "id_cache": identity,
        }
        return deps, requests, responses


class Vector2Tests(unittest.TestCase):
    def test_add_and_subtract_pairs(self):
        self.assertEqual((Vector2(1, 2) + [3, 4]).__repr__(), "Vector2(4, 6)")
        self.assertEqual((Vector2(1, 2) - (3, 4)).__repr__(), "Vector2(-2, -2)")

    def test_invalid_operand_raises_type_error(self):
        with self.assertRaises(TypeError):
            Vector2(1, 2) + 3
        with self.assertRaises(TypeError):
            Vector2(1, 2) + [1, 2, 3]


class ProjectPathTests(unittest.TestCase):
    def test_script_paths_work_from_another_working_directory(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            original_cwd = os.getcwd()
            os.chdir(temp_dir)
            try:
                stream = Stream.__new__(Stream)
                stream._script_complexity_cache = {}

                resolved = resolve_project_path("access/scripts/test.py")
                self.assertEqual(
                    resolved,
                    PROJECT_DIR / "access" / "scripts" / "test.py",
                )
                self.assertGreater(
                    stream.get_script_diff("access/scripts/test.py"), 0
                )

                from pyengine.scripter_runner import scripter_runner as Runner
                runner = Runner.__new__(Runner)
                runner._script_modules = {}
                module = runner._scripter_runner__load_script_module(
                    "access/scripts/test.py"
                )
                self.assertTrue(hasattr(module, "test"))
            finally:
                os.chdir(original_cwd)


class TextureFailureTests(unittest.TestCase):
    class FakeGame:
        def __init__(self):
            self._textures = {}
            self._failed_textures = set()
            self._fallback_texture = object()
            self.messages = []

        def print(self, *args):
            self.messages.append(args)

    def test_failed_texture_returns_placeholder_and_is_cached(self):
        game = self.FakeGame()
        with patch(
            "pyengine.render.arcade.load_texture",
            side_effect=RuntimeError("broken texture"),
        ) as loader:
            first = render.Game._load_texture(game, "bad.png")
            second = render.Game._load_texture(game, "bad.png")

        self.assertIs(first, game._fallback_texture)
        self.assertIs(second, game._fallback_texture)
        loader.assert_called_once()
        self.assertTrue(game.messages)


class NoSpriteTests(unittest.TestCase):
    class FakeGame:
        _no_sprite_texture = object()

        def _resolve_asset_path(self, path):
            return "resolved:" + path

        def _load_texture(self, path):
            return ("loaded", path)

        _texture_for_path = render.Game._texture_for_path

    def test_none_sprite_uses_transparent_texture(self):
        game = self.FakeGame()
        self.assertIs(game._texture_for_path("None"), game._no_sprite_texture)
        self.assertIs(game._texture_for_path("  none  "), game._no_sprite_texture)

    def test_real_sprite_path_is_still_loaded(self):
        game = self.FakeGame()
        self.assertEqual(
            game._texture_for_path("img.png"),
            ("loaded", "resolved:img.png"),
        )


class KeyboardTests(unittest.TestCase):
    class Owner:
        def is_pressed(self, key):
            return False

    def test_was_pressed_does_not_use_dispatch_cursor(self):
        cache = {Keyboard.EVENTS_KEY: []}
        keyboard = Keyboard(self.Owner(), cache)
        cache[Keyboard.EVENTS_KEY] = [
            {"sequence": 1, "type": "key_down", "key": "SPACE"},
            {"sequence": 2, "type": "key_up", "key": "SPACE"},
        ]
        keyboard._poll_events()

        self.assertTrue(keyboard.was_pressed("space"))
        self.assertFalse(keyboard.was_pressed("space"))


class InputStateTests(unittest.TestCase):
    def test_dict_form_keeps_every_shared_handle(self):
        state = unpack_input_state({
            "sequence": "seq",
            "motion": ["motion"],
            "generation": "gen",
            "keyboard_events": ["ring"],
            "keyboard_sequence": "key_seq",
        })
        self.assertEqual(state["sequence"], "seq")
        self.assertEqual(state["motion"], ["motion"])
        self.assertEqual(state["generation"], "gen")
        self.assertEqual(state["keyboard_events"], ["ring"])
        self.assertEqual(state["keyboard_sequence"], "key_seq")

    def test_legacy_tuple_and_string_forms_are_still_accepted(self):
        state = unpack_input_state(("seq", ["motion"], "gen"))
        self.assertEqual(state["sequence"], "seq")
        self.assertEqual(state["motion"], ["motion"])
        self.assertEqual(state["generation"], "gen")
        self.assertIsNone(state["keyboard_events"])
        self.assertIsNone(state["keyboard_sequence"])

        legacy = unpack_input_state("seq")
        self.assertEqual(legacy["sequence"], "seq")
        self.assertIsNone(legacy["motion"])
        self.assertIsNone(legacy["keyboard_events"])


class EngineStateTests(unittest.TestCase):
    def test_engine_counters_share_one_segment(self):
        cache = ObjectCache(
            ENGINE_STATE_SEGMENT_BYTES,
            ENGINE_STATE_STRUCT,
            [threading.Lock()],
        )
        self.addCleanup(cache.close)
        self.assertEqual(cache.capacity, 1)

        cache.set_many(0, {
            "time": 3.5,
            "tick": 350,
            "input_sequence": 4,
            "object_generation": 2,
            "keyboard_sequence": 7,
            "key_count": 1,
            "keys_0": "W",
        })
        state = cache.get_many(0, ENGINE_STATE_LOOP_FIELDS)
        self.assertEqual(state["time"], 3.5)
        self.assertEqual(state["tick"], 350)
        self.assertEqual(state["input_sequence"], 4)
        self.assertEqual(state["object_generation"], 2)
        self.assertEqual(state["keyboard_sequence"], 7)
        self.assertEqual(state["key_count"], 1)

    def test_lockless_read_matches_locked_read_without_the_lock(self):
        cache = ObjectCache(
            ENGINE_STATE_SEGMENT_BYTES,
            ENGINE_STATE_STRUCT,
            [threading.Lock()],
        )
        self.addCleanup(cache.close)
        cache.set_many(0, {
            "time": 3.5,
            "tick": 350,
            "input_sequence": 4,
            "object_generation": 2,
            "keyboard_sequence": 7,
            "key_count": 1,
        })

        # Удержание блокировки сегмента доказывает, что чтение без блокировки
        # её никогда не берёт; обычный threading.Lock не реентерабелен,
        # поэтому чтение с блокировкой зависло бы здесь навсегда.
        with cache.locks[0]:
            state = cache.get_many_lockless(0, ENGINE_STATE_LOOP_FIELDS)
        self.assertEqual(state["time"], 3.5)
        self.assertEqual(state["tick"], 350)
        self.assertEqual(state["input_sequence"], 4)
        self.assertEqual(state["object_generation"], 2)
        self.assertEqual(state["keyboard_sequence"], 7)
        self.assertEqual(state["key_count"], 1)

    def test_lockless_read_rejects_string_fields(self):
        cache = ObjectCache(
            ENGINE_STATE_SEGMENT_BYTES,
            ENGINE_STATE_STRUCT,
            [threading.Lock()],
        )
        self.addCleanup(cache.close)
        with self.assertRaises(TypeError):
            cache.get_many_lockless(0, ("keys_0",))

    def test_pressed_keys_round_trip_across_chunks(self):
        keys = {
            "W", "A", "S", "D", "LEFTSHIFT", "SPACE", "LEFTCTRL",
            "Q", "E", "R", "F", "TAB", "ESCAPE", "ENTER",
        }
        chunks = pack_pressed_keys(keys)
        self.assertLessEqual(len(chunks), len(PRESSED_KEY_FIELDS))
        self.assertTrue(all(
            len(chunk.encode("utf-8")) <= MAX_CACHE_STRING_BYTES
            for chunk in chunks
        ))
        self.assertEqual(unpack_pressed_keys(chunks), keys)
        self.assertEqual(unpack_pressed_keys([]), frozenset())


class MouseMotionTests(unittest.TestCase):
    def test_motion_events_are_coalesced_per_frame(self):
        game = render.Game.__new__(render.Game)
        game._pending_mouse_motion = None
        calls = []
        game._send_mouse_event = lambda *args, **kwargs: calls.append((args, kwargs))

        for index in range(1000):
            game.on_mouse_motion(index, index * 2, 1, 2)

        self.assertEqual(calls, [])
        game._flush_mouse_motion()
        self.assertEqual(len(calls), 1)
        args, kwargs = calls[0]
        self.assertEqual(args, ("mouse_move", 999, 1998))
        self.assertEqual(kwargs, {"dx": 1000, "dy": 2000})
        self.assertIsNone(game._pending_mouse_motion)

    def test_click_flushes_pending_motion_first(self):
        game = render.Game.__new__(render.Game)
        game._pending_mouse_motion = None
        calls = []
        game._send_mouse_event = lambda *args, **kwargs: calls.append((args, kwargs))

        game.on_mouse_motion(10, 20, 1, 2)
        game.on_mouse_press(10, 20, 1, 0)

        self.assertEqual(
            [call[0][0] for call in calls],
            ["mouse_move", "mouse_down"],
        )


class FakeMotionCache:
    def __init__(self):
        self.values = {}
        self.writes = []

    def get(self, segment_id, field):
        return self.values.get(field, 0)

    def get_many(self, segment_id, fields):
        return {name: self.values.get(name, 0) for name in fields}

    def set_many(self, segment_id, values):
        self.writes.append(dict(values))
        self.values.update(values)


class FakeInputSequence:
    def __init__(self):
        self.value = 0

    def get(self):
        return self.value

    def set(self, value):
        self.value = value


class FakeEngineState:
    """Заменитель общего сегмента состояния движка в памяти."""

    def __init__(self, **values):
        self.values = {
            "time": 0.0,
            "tick": 0,
            "input_sequence": 0,
            "object_generation": 0,
            "keyboard_sequence": 0,
            "key_count": 0,
        }
        self.values.update(values)

    def _default(self, field):
        return "" if field.startswith("keys_") else 0

    def _field(self, field):
        # FieldView просит кэш проверить имя поля.
        if field not in self.values:
            raise TypeError(f"Запрошен незаданый обьект: {field!r}")
        return (0, 0)

    def get(self, segment_id, field):
        return self.values.get(field, self._default(field))

    def set(self, segment_id, field, value):
        self.values[field] = value

    def get_many(self, segment_id, fields):
        return {
            name: self.values.get(name, self._default(name))
            for name in fields
        }

    def get_many_lockless(self, segment_id, fields):
        return self.get_many(segment_id, fields)

    def set_many(self, segment_id, values):
        self.values.update(values)


class FakeKeyboardRing:
    def __init__(self, capacity=8):
        self.capacity = capacity
        self.segments = {}

    def set_many(self, segment_id, values):
        self.segments[segment_id] = dict(values)

    def get_many(self, segment_id, fields):
        values = self.segments[segment_id]
        return {
            name: values.get(name, "" if name == "key" else 0)
            for name in fields
        }


class MouseEventCoalescingTests(unittest.TestCase):
    def make_stream(self, motion=True):
        stream = Stream.__new__(Stream)
        stream.input_cache = {}
        stream.engine_state = FakeEngineState()
        stream._pressed_keys = set()
        stream._input_sequence = 0
        stream._object_generation = 0
        stream.motion_cache = FakeMotionCache() if motion else None
        stream._motion_sequence = 0
        stream.keyboard_ring = None
        stream._keyboard_sequence = 0
        return stream

    def mouse_event(self, event_type, x, button=None, render_id=None):
        return {
            "type": event_type,
            "render_id": render_id,
            "x": x,
            "y": 0.0,
            "screen_x": x,
            "screen_y": 0.0,
            "button": button,
            "delta_x": 1.0,
            "delta_y": 0.0,
            "scroll_x": 0.0,
            "scroll_y": 0.0,
        }

    def test_motion_uses_shared_memory_without_waking_scripts(self):
        stream = self.make_stream()
        register = stream._Stream__register_input_button

        register(self.mouse_event("mouse_move", 10))
        register(self.mouse_event("mouse_move", 20))

        self.assertNotIn(Mouse.EVENTS_KEY, stream.input_cache)
        self.assertEqual(stream.motion_cache.values["seq"], 2)
        self.assertEqual(stream.motion_cache.values["x"], 20.0)
        self.assertEqual(stream.motion_cache.values["dx"], 1.0)
        self.assertEqual(stream.engine_state.get(0, "input_sequence"), 0)

    def test_clicks_are_not_dropped_and_still_wake_scripts(self):
        stream = self.make_stream()
        register = stream._Stream__register_input_button

        register(self.mouse_event("mouse_move", 10))
        register(self.mouse_event("mouse_down", 10, button="left", render_id=7))
        self.assertEqual(stream.motion_cache.values["hovered"], 7)
        register(self.mouse_event("mouse_move", 20))

        events = stream.input_cache[Mouse.EVENTS_KEY]
        self.assertEqual([event["type"] for event in events], ["mouse_down"])
        self.assertEqual(stream.motion_cache.values["seq"], 2)
        self.assertEqual(stream.motion_cache.values["hovered"], -1)
        self.assertEqual(stream.engine_state.get(0, "input_sequence"), 1)

    def test_direct_pointer_publication_is_not_repeated(self):
        stream = self.make_stream()
        event = self.mouse_event("mouse_move", 10, render_id=7)
        event["pointer_published"] = True

        stream._Stream__register_input_button(event)

        self.assertEqual(stream.motion_cache.writes, [])
        self.assertNotIn(Mouse.EVENTS_KEY, stream.input_cache)
        self.assertEqual(stream.engine_state.get(0, "input_sequence"), 0)

    def test_keyboard_events_still_wake_scripts(self):
        stream = self.make_stream()
        register = stream._Stream__register_input_button

        register({"type": "key_down", "key": "W", "modifiers": 0})
        register({"type": "key_up", "key": "W", "modifiers": 0})

        events = stream.input_cache[Keyboard.EVENTS_KEY]
        self.assertEqual([event["type"] for event in events], ["key_down", "key_up"])
        self.assertEqual(stream.engine_state.get(0, "input_sequence"), 2)
        self.assertEqual(stream.engine_state.get(0, "key_count"), 0)

    def test_keyboard_events_use_shared_ring_when_attached(self):
        stream = self.make_stream()
        stream.keyboard_ring = FakeKeyboardRing(capacity=8)
        register = stream._Stream__register_input_button

        register({"type": "key_down", "key": "W", "modifiers": 5})
        self.assertEqual(stream.engine_state.get(0, "key_count"), 1)
        self.assertEqual(
            stream.engine_state.get(0, "keys_0"), "W"
        )
        self.assertIn("W", stream._pressed_keys)
        register({"type": "key_up", "key": "W", "modifiers": 0})

        self.assertNotIn(Keyboard.EVENTS_KEY, stream.input_cache)
        self.assertEqual(stream.engine_state.get(0, "keyboard_sequence"), 2)
        self.assertEqual(stream.engine_state.get(0, "key_count"), 0)
        self.assertNotIn("W", stream._pressed_keys)
        first = stream.keyboard_ring.get_many(1, KEYBOARD_EVENT_FIELDS)
        second = stream.keyboard_ring.get_many(2, KEYBOARD_EVENT_FIELDS)
        self.assertEqual(first["sequence"], 1)
        self.assertEqual(first["type"], KEYBOARD_EVENT_DOWN)
        self.assertEqual(first["key"], "W")
        self.assertEqual(first["modifiers"], 5)
        self.assertEqual(second["type"], 2)
        self.assertEqual(stream.engine_state.get(0, "input_sequence"), 2)

    def test_legacy_path_keeps_only_latest_mouse_move(self):
        stream = self.make_stream(motion=False)
        register = stream._Stream__register_input_button

        register(self.mouse_event("mouse_move", 1))
        first = stream.input_cache[Mouse.EVENTS_KEY]
        self.assertEqual(len(first), 1)
        self.assertEqual(first[0]["x"], 1.0)

        register(self.mouse_event("mouse_move", 2))
        second = stream.input_cache[Mouse.EVENTS_KEY]
        self.assertEqual(len(second), 1)
        self.assertEqual(second[0]["x"], 2.0)
        self.assertGreater(second[0]["sequence"], first[0]["sequence"])
        self.assertEqual(stream.engine_state.get(0, "input_sequence"), 2)


class MouseSharedStateTests(unittest.TestCase):
    def make_mouse(self, **values):
        cache = FakeMotionCache()
        cache.values.update({
            "seq": 0,
            "x": 0.0,
            "y": 0.0,
            "dx": 0.0,
            "dy": 0.0,
            "screen_x": 0.0,
            "screen_y": 0.0,
            "hovered": -1,
        })
        cache.values.update(values)
        return Mouse(None, {}, cache), cache

    def test_poll_motion_returns_each_snapshot_once(self):
        mouse, cache = self.make_mouse()
        cache.values.update({"seq": 1, "x": 5.0, "y": 6.0, "hovered": 3})

        event = mouse._poll_motion()
        self.assertEqual(event["type"], "mouse_move")
        self.assertEqual((event["x"], event["y"]), (5.0, 6.0))
        self.assertEqual(event["render_id"], 3)
        self.assertIsNone(mouse._poll_motion())

        cache.values.update({"seq": 2, "x": 7.0, "hovered": -1})
        event = mouse._poll_motion()
        self.assertEqual(event["x"], 7.0)
        self.assertIsNone(event["render_id"])

    def test_position_and_hover_read_shared_memory(self):
        mouse, cache = self.make_mouse(
            seq=3, x=12.0, y=-4.0, screen_x=100.0, screen_y=50.0, hovered=9,
        )

        self.assertEqual((mouse.position.x, mouse.position.y), (12.0, -4.0))
        self.assertEqual(
            (mouse.screen_position.x, mouse.screen_position.y),
            (100.0, 50.0),
        )
        self.assertTrue(mouse.is_over(type("Target", (), {"_render_id": 9})()))

        cache.values.update({"x": -1.0, "hovered": 4})
        self.assertEqual(mouse.position.x, -1.0)
        self.assertFalse(mouse.is_over(type("Target", (), {"_render_id": 9})()))


class CameraZoomTests(unittest.TestCase):
    class Cache:
        def __init__(self, value=0.0):
            self.value = value

        def get(self):
            return self.value

        def set(self, value):
            self.value = value

    def make_camera(self, scale=1.0):
        owner = type("Owner", (), {})()
        owner.GlobalTime = 0.0
        owner.__dict__["_script__id_cache"] = None
        owner.__dict__["_script__objects_cache"] = {}
        owner.__dict__["_script__visual_cache"] = None
        scale_cache = self.Cache(scale)
        return _Camera(owner, self.Cache(-1), scale_cache), scale_cache

    def test_scale_camera_updates_shared_state_and_clamps_low_values(self):
        camera, cache = self.make_camera()
        camera.scale_camera(2.5)
        self.assertEqual(cache.value, 2.5)
        self.assertEqual(camera.scale, 2.5)

        camera.scale_camera(0.0)
        self.assertEqual(cache.value, 0.01)

    def test_scale_camera_rejects_non_finite_values(self):
        camera, cache = self.make_camera()
        for value in (float("nan"), float("inf"), float("-inf")):
            with self.assertRaises(ValueError):
                camera.scale_camera(value)
        self.assertEqual(cache.value, 1.0)

    def test_renderer_applies_shared_scale_to_camera_zoom(self):
        game = render.Game.__new__(render.Game)
        game.camera_target_cache = self.Cache(7)
        game.camera_scale_cache = self.Cache(2.5)
        game.camera = type("Camera", (), {"zoom": 1.0})()
        game._camera_target_id = -1

        game._read_camera_state()
        self.assertEqual(game._camera_target_id, 7)
        self.assertEqual(game.camera.zoom, 2.5)

        game.camera_scale_cache.value = 0.001
        game._read_camera_state()
        self.assertEqual(game.camera.zoom, 0.01)

    def test_zoom_scales_projection_and_unproject_roundtrips(self):
        import arcade
        from types import SimpleNamespace

        fake_window = SimpleNamespace(
            ctx=SimpleNamespace(
                screen=SimpleNamespace(viewport=(0, 0, 800, 600))
            )
        )
        camera = arcade.Camera2D(window=fake_window)
        camera.position = (400, 300)
        self.assertAlmostEqual(camera.project((500, 300)).x, 500.0)

        camera.zoom = 2.0
        zoomed = camera.project((500, 300))
        unprojected = camera.unproject(zoomed)
        self.assertAlmostEqual(zoomed.x, 600.0)
        self.assertAlmostEqual(unprojected.x, 500.0)
        self.assertAlmostEqual(unprojected.y, 300.0)

        camera.zoom = 0.5
        self.assertAlmostEqual(camera.project((500, 300)).x, 450.0)


class KeyboardRingTests(unittest.TestCase):
    class Owner:
        def is_pressed(self, key):
            return False

    def make_stream(self):
        stream = Stream.__new__(Stream)
        stream.input_cache = {}
        stream.engine_state = FakeEngineState()
        stream._pressed_keys = set()
        stream._input_sequence = 0
        stream._object_generation = 0
        stream.keyboard_ring = FakeKeyboardRing(capacity=8)
        stream._keyboard_sequence = 0
        return stream

    def test_poll_and_was_pressed_read_shared_ring(self):
        stream = self.make_stream()
        register = stream._Stream__register_input_button
        keyboard = Keyboard(
            self.Owner(),
            {},
            stream.keyboard_ring,
            FieldView(stream.engine_state, "keyboard_sequence"),
        )

        register({"type": "key_down", "key": "W", "modifiers": 0})
        events = keyboard._poll_events()
        self.assertEqual([event["type"] for event in events], ["key_down"])
        self.assertFalse(keyboard._poll_events())
        self.assertTrue(keyboard.was_pressed("w"))
        self.assertFalse(keyboard.was_pressed("w"))

        register({"type": "key_up", "key": "W", "modifiers": 0})
        events = keyboard._poll_events()
        self.assertEqual([event["type"] for event in events], ["key_up"])
        self.assertTrue(keyboard.was_released("w"))


class ConsoleClearTests(unittest.TestCase):
    class VisualCache:
        def __init__(self, layers):
            self.layers = layers

        def get(self, render_id, field):
            if field != "layer":
                raise KeyError(field)
            return self.layers[render_id]

    class CommandSink:
        def __init__(self):
            self.commands = []

        def put(self, value):
            self.commands.append(value)

    def setUp(self):
        self.cache = {
            "runner": {
                "_render_id": 1,
                "dict_data": {
                    "object_type": "dynamic_object",
                    "_components": ["id", "visual", "scripting"],
                    "_identity": {
                        "name": "runner",
                        "class": "test",
                        "type": "dynamic_object",
                    },
                },
            },
            "wall": {
                "_render_id": 2,
                "dict_data": {
                    "object_type": "static_object",
                    "_components": ["id", "visual"],
                    "_identity": {"name": "wall", "class": "Wall"},
                },
            },
            "camera_manager": {
                "_render_id": 3,
                "dict_data": {
                    "object_type": "manager",
                    "_components": ["id", "scripting"],
                    "_identity": {
                        "name": "camera_manager",
                        "class": "CameraManager",
                        "type": "manager",
                    },
                },
            },
            ("__engine_index__", "class", "test"): ["runner"],
        }
        self.vcache = self.VisualCache({1: 1.0, 2: 2.0})
        self.sink = self.CommandSink()

    def run_clear(self, *args):
        with contextlib.redirect_stdout(io.StringIO()):
            console._clear_command(
                list(args), self.cache, self.vcache, self.sink
            )
        return self.sink.commands

    def test_clear_by_class(self):
        self.assertEqual(
            self.run_clear("class", "test"),
            [{"command": "remove", "id": "runner"}],
        )

    def test_clear_by_name(self):
        self.assertEqual(
            self.run_clear("name", "wall"),
            [{"command": "remove", "id": "wall"}],
        )

    def test_clear_by_layer(self):
        self.assertEqual(
            self.run_clear("layer", "2"),
            [{"command": "remove", "id": "wall"}],
        )

    def test_clear_by_type_uses_object_type_fallback(self):
        self.assertEqual(
            self.run_clear("type", "static_object"),
            [{"command": "remove", "id": "wall"}],
        )

    def test_short_selector_and_russian_alias(self):
        self.assertEqual(
            self.run_clear("c", "test"),
            [{"command": "remove", "id": "runner"}],
        )
        self.sink.commands.clear()
        self.assertEqual(
            self.run_clear("класс", "Wall"),
            [{"command": "remove", "id": "wall"}],
        )

    def test_unknown_selector_and_bad_layer_do_nothing(self):
        self.assertEqual(self.run_clear("unknown", "x"), [])
        self.assertEqual(self.run_clear("layer", "not-a-number"), [])
        self.assertEqual(self.run_clear("class"), [])


class ConsoleStreamClearTests(unittest.TestCase):
    class InStream:
        def __init__(self, out):
            self.out = out
            self.messages = []

        def put(self, message):
            self.messages.append(message)
            self.out.put({message["request_id"]: {"removed": 2}})

    def test_clear_uses_stream_command(self):
        out = queue.Queue()
        stream = self.InStream(out)
        with contextlib.redirect_stdout(io.StringIO()) as captured:
            console._clear_command(
                ["class", "Unit"], {}, None, stream, out
            )

        self.assertEqual(len(stream.messages), 1)
        message = stream.messages[0]
        self.assertEqual(message["command"], "clear")
        self.assertEqual(message["field"], "class")
        self.assertEqual(message["value"], "Unit")
        self.assertEqual(message["reply"], "console")
        self.assertIn("удалено объектов — 2", captured.getvalue())


class ValidationTests(unittest.TestCase):
    def test_valid_static_object(self):
        validate_object_data({
            "object_type": "static_object",
            "id": {"name": "wall", "class": "Wall"},
        })

    def test_static_object_may_carry_network_scripting(self):
        # Кликабельный триггер остаётся static_object, но ему нужна сетевая
        # роль, чтобы клик по нему обрабатывался сервером.
        validate_object_data({
            "object_type": "static_object",
            "id": {"name": "trigger", "class": "Trigger"},
            "visual": {
                "sprite": "None",
                "position": [0, 0],
                "scale": 1,
                "rotation": 0,
                "alpha": 1,
            },
            "scripting": {
                "scripts": [],
                "network": {
                    "authority": "server",
                    "replication": "all",
                },
            },
        })

    def test_engine_owned_fields_are_rejected(self):
        for field_name in (
            "_id", "object_id", "render_id", "_object_id", "_render_id",
            "_generation",
        ):
            with self.subTest(field=field_name):
                with self.assertRaises(ValueError):
                    validate_object_data({
                        "object_type": "static_object",
                        "id": {"name": "wall", "class": "Wall"},
                        field_name: 1,
                    })

    def test_no_sprite_marker_is_valid(self):
        validate_object_data({
            "object_type": "background_object",
            "visual": {
                "sprite": "None",
                "position": [0, 0],
                "scale": 1,
                "rotation": 0,
                "alpha": 1,
            },
        })

    def test_type_mismatch_is_rejected(self):
        with self.assertRaises(ValueError):
            validate_object_data({
                "object_type": "static_object",
                "id": {"name": "wall", "class": "Wall", "type": "dynamic_object"},
            })

    def test_non_finite_position_is_rejected(self):
        with self.assertRaises(ValueError):
            validate_object_data({
                "object_type": "background_object",
                "visual": {
                    "sprite": "img.png",
                    "position": [math.inf, 0],
                    "scale": 1,
                    "rotation": 0,
                    "alpha": 1,
                },
            })

    def test_too_long_identity_name_is_rejected(self):
        with self.assertRaises(ValueError):
            validate_object_data({
                "object_type": "static_object",
                "id": {
                    "name": "x" * (MAX_CACHE_STRING_BYTES + 1),
                    "class": "Wall",
                },
            })

    def test_network_must_be_an_object(self):
        with self.assertRaises(ValueError):
            validate_object_data({
                "object_type": "manager",
                "id": {"name": "manager", "class": "Manager"},
                "scripting": {"scripts": [], "network": "tcp"},
            })
        with self.assertRaises(ValueError):
            validate_object_data({
                "object_type": "manager",
                "id": {"name": "manager", "class": "Manager"},
                "scripting": {"scripts": [], "network": ["replicate"]},
            })

    def test_top_level_component_is_valid(self):
        validate_object_data({
            "object_type": "static_object",
            "id": {"name": "tilt_trigger", "class": "TiltTrigger"},
            "rotate_on_click": {"degrees": 90},
        })

    def test_top_level_component_properties_must_be_object(self):
        with self.assertRaises(ValueError):
            validate_object_data({
                "object_type": "static_object",
                "id": {"name": "tilt_trigger", "class": "TiltTrigger"},
                "rotate_on_click": [90],
            })

    def test_unknown_component_is_rejected(self):
        with self.assertRaises(ValueError):
            validate_object_data({
                "object_type": "static_object",
                "id": {"name": "wall", "class": "Wall"},
                "definitely_missing_component": {},
            })

    def test_component_properties_wrapper_is_rejected(self):
        with self.assertRaises(ValueError):
            validate_object_data({
                "object_type": "static_object",
                "id": {"name": "tilt_trigger", "class": "TiltTrigger"},
                "rotate_on_click": {"properties": {"degrees": 90}},
            })

    def test_component_path_wrapper_is_rejected(self):
        with self.assertRaises(ValueError):
            validate_object_data({
                "object_type": "static_object",
                "id": {"name": "tilt_trigger", "class": "TiltTrigger"},
                "rotate_on_click": {
                    "path": "access/components/rotate_on_click.py",
                    "degrees": 90,
                },
            })

    def test_reserved_component_property_is_rejected(self):
        with self.assertRaises(ValueError):
            validate_object_data({
                "object_type": "static_object",
                "id": {"name": "tilt_trigger", "class": "TiltTrigger"},
                "rotate_on_click": {"update": 90},
            })

    def test_legacy_components_list_is_still_valid(self):
        validate_object_data({
            "object_type": "static_object",
            "id": {"name": "tilt_trigger", "class": "TiltTrigger"},
            "components": [{
                "path": "access/components/rotate_on_click.py",
                "properties": {"degrees": 90},
            }],
        })

    def test_legacy_components_list_is_valid_for_trigger_object(self):
        # Массив components — устаревшая, но поддерживаемая форма записи
        # пользовательских компонентов; она допустима у всех типов.
        validate_object_data({
            "object_type": "trigger_object",
            "id": {"name": "arena", "class": "Zone"},
            "trigger": {
                "polygon": [[-1, -1], [1, -1], [1, 1], [-1, 1]],
            },
            "components": [{
                "path": "access/components/rotate_on_click.py",
                "properties": {"degrees": 90},
            }],
        })

    def test_trigger_object_is_valid(self):
        validate_object_data({
            "object_type": "trigger_object",
            "id": {"name": "arena", "class": "Zone"},
            "trigger": {
                "polygon": [[-50, -50], [50, -50], [50, 50], [-50, 50]],
                "position": [10, 20],
                "rotation": 0,
                "scale": 1,
                "activates": {
                    "class": ["player", "enemy"],
                    "name": ["runner"],
                    "layer": [1, 2],
                },
            },
        })

    def test_trigger_object_requires_polygon(self):
        with self.assertRaises(ValueError):
            validate_object_data({
                "object_type": "trigger_object",
                "id": {"name": "arena", "class": "Zone"},
                "trigger": {
                    "position": [0, 0],
                    "activates": {},
                },
            })

    def test_trigger_object_rejects_unknown_filter_field(self):
        with self.assertRaises(ValueError):
            validate_object_data({
                "object_type": "trigger_object",
                "id": {"name": "arena", "class": "Zone"},
                "trigger": {
                    "polygon": [[-1, -1], [1, -1], [1, 1], [-1, 1]],
                    "activates": {"team": ["red"]},
                },
            })

    def test_trigger_object_cannot_have_visual(self):
        with self.assertRaises(ValueError):
            validate_object_data({
                "object_type": "trigger_object",
                "id": {"name": "arena", "class": "Zone"},
                "visual": {
                    "sprite": "None",
                    "position": [0, 0],
                    "scale": 1,
                    "rotation": 0,
                    "alpha": 1,
                },
                "trigger": {
                    "polygon": [[-1, -1], [1, -1], [1, 1], [-1, 1]],
                },
            })

    def test_trigger_object_allows_scripting(self):
        validate_object_data({
            "object_type": "trigger_object",
            "id": {"name": "arena", "class": "Zone"},
            "trigger": {
                "polygon": [[-1, -1], [1, -1], [1, 1], [-1, 1]],
                "activates": {"class": ["Player"]},
            },
            "scripting": {
                "scripts": ["access/scripts/zone.py"],
            },
        })

    def test_dynamic_object_allows_transform_collider(self):
        validate_object_data({
            "object_type": "dynamic_object",
            "id": {"name": "runner", "class": "Player"},
            "visual": {
                "sprite": "None",
                "position": [0, 0],
                "scale": 1,
                "rotation": 0,
                "alpha": 1,
            },
            "transform": {
                "polygon": [[-8, -8], [8, -8], [8, 8], [-8, 8]],
            },
        })

    def test_transform_requires_visual(self):
        with self.assertRaises(ValueError):
            validate_object_data({
                "object_type": "dynamic_object",
                "id": {"name": "runner", "class": "Player"},
                "transform": {
                    "polygon": [[-8, -8], [8, -8], [8, 8], [-8, 8]],
                },
            })

    def test_object_allows_parent_name(self):
        validate_object_data({
            "object_type": "static_object",
            "id": {"name": "child", "class": "Part"},
            "parent": "root",
            "visual": {
                "sprite": "None",
                "position": [0, 0],
                "scale": 1,
                "rotation": 0,
                "alpha": 1,
            },
        })

    def test_parent_rejects_empty_and_self_reference(self):
        base = {
            "object_type": "static_object",
            "id": {"name": "child", "class": "Part"},
            "visual": {
                "sprite": "None",
                "position": [0, 0],
                "scale": 1,
                "rotation": 0,
                "alpha": 1,
            },
        }
        with self.assertRaises(ValueError):
            validate_object_data({**base, "parent": ""})
        with self.assertRaises(ValueError):
            validate_object_data({**base, "parent": "child"})

    def test_stress_motion_scene_is_valid(self):
        scene_path = (
            PROJECT_DIR / "access" / "scenes" / "stress_motion.json"
        )
        with scene_path.open(encoding="utf-8") as scene_file:
            scene = json.load(scene_file)

        self.assertEqual(
            [item["object_type"] for item in scene],
            ["camera", "manager"],
        )
        for item in scene:
            validate_object_data(item)

        config = scene[1]["stress_scene"]
        self.assertGreaterEqual(config["count"], 100)
        self.assertGreater(config["columns"], 0)
        self.assertFalse(config["per_object_scripts"])


class PrefabTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.directory, True)

    def write_json(self, name, data):
        path = Path(self.directory) / name
        path.write_text(json.dumps(data), encoding="utf-8")
        return str(path)

    def base_prefab(self):
        return {
            "object_type": "static_object",
            "visual": {
                "sprite": "crate.png",
                "position": [0, 0],
                "scale": 1,
                "rotation": 0,
                "alpha": 1,
            },
            "transform": {
                "polygon": [[-10, -10], [10, -10], [10, 10], [-10, 10]]
            },
            "rotate_on_click": {"degrees": 15},
        }

    def test_scene_instance_overrides_prefab_fields(self):
        prefab_path = self.write_json("crate.json", self.base_prefab())

        data = resolve_prefab({
            "prefab": prefab_path,
            "id": {"name": "crate_01", "class": "Crate"},
            "visual": {"position": [12, 34]},
            "rotate_on_click": {"degrees": 90},
        })

        self.assertNotIn("prefab", data)
        self.assertEqual(data["id"], {"name": "crate_01", "class": "Crate"})
        self.assertEqual(data["visual"]["sprite"], "crate.png")
        self.assertEqual(data["visual"]["position"], [12, 34])
        self.assertEqual(
            data["transform"]["polygon"],
            self.base_prefab()["transform"]["polygon"],
        )
        self.assertEqual(data["rotate_on_click"], {"degrees": 90})

    def test_resolve_does_not_mutate_input(self):
        prefab_path = self.write_json("crate.json", self.base_prefab())
        source = {"prefab": prefab_path, "visual": {"position": [1, 2]}}

        resolve_prefab(source)

        self.assertEqual(source, {"prefab": prefab_path, "visual": {"position": [1, 2]}})

    def test_nested_prefabs_are_merged(self):
        base_path = self.write_json("base.json", self.base_prefab())
        middle_path = self.write_json(
            "middle.json",
            {"prefab": base_path, "visual": {"scale": 2}},
        )
        top_path = self.write_json(
            "top.json",
            {"prefab": middle_path, "visual": {"position": [5, 6]}},
        )

        data = load_prefab(top_path)

        self.assertEqual(data["visual"]["sprite"], "crate.png")
        self.assertEqual(data["visual"]["scale"], 2)
        self.assertEqual(data["visual"]["position"], [5, 6])

    def test_prefab_cycle_is_rejected(self):
        first = Path(self.directory) / "first.json"
        second = Path(self.directory) / "second.json"
        first.write_text(json.dumps({"prefab": str(second)}), encoding="utf-8")
        second.write_text(json.dumps({"prefab": str(first)}), encoding="utf-8")

        with self.assertRaisesRegex(ValueError, "Циклическая ссылка"):
            load_prefab(str(first))

    def test_missing_and_non_object_prefabs_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "не найден"):
            load_prefab(str(Path(self.directory) / "missing.json"))

        path = Path(self.directory) / "list.json"
        path.write_text("[]", encoding="utf-8")
        with self.assertRaisesRegex(TypeError, "JSON-объект"):
            load_prefab(str(path))

    def test_collect_prefab_paths_includes_nested_files_once(self):
        base_path = self.write_json("base.json", self.base_prefab())
        top_path = self.write_json(
            "top.json",
            {"prefab": base_path, "visual": {"scale": 2}},
        )

        found = collect_prefab_paths([
            {"prefab": top_path, "id": {"name": "a", "class": "A"}},
            {"prefab": top_path, "id": {"name": "b", "class": "A"}},
        ])

        self.assertEqual(
            {str(path) for path in found},
            {str(Path(base_path).resolve()), str(Path(top_path).resolve())},
        )

    def test_script_helper_reads_prefab(self):
        prefab_path = self.write_json("crate.json", self.base_prefab())

        template = script.__new__(script).load_prefab(prefab_path)

        self.assertEqual(template["visual"]["sprite"], "crate.png")

    def test_prefabs_demo_scene_is_valid(self):
        scene_path = PROJECT_DIR / "access" / "scenes" / "prefabs_demo.json"
        with scene_path.open(encoding="utf-8") as scene_file:
            scene = json.load(scene_file)

        self.assertEqual(len(scene), 4)
        for item in scene:
            validate_object_data(resolve_prefab(item))

    def test_prefab_content_changes_scene_hash(self):
        from net.hashes import compute_hashes

        prefab_path = self.write_json("crate.json", self.base_prefab())
        scene_path = Path(self.directory) / "scene.json"
        scene_path.write_text(
            json.dumps([{
                "prefab": prefab_path,
                "id": {"name": "crate_01", "class": "Crate"},
            }]),
            encoding="utf-8",
        )

        before = compute_hashes(str(scene_path))
        changed = self.base_prefab()
        changed["visual"]["position"] = [99, 99]
        Path(prefab_path).write_text(json.dumps(changed), encoding="utf-8")
        after = compute_hashes(str(scene_path))

        self.assertNotEqual(before[0], after[0])


class MemoryCacheTests(unittest.TestCase):
    def test_object_cache_roundtrip_and_capacity(self):
        cache = ObjectCache(100 * 4, VISUAL_STRUCT)
        self.addCleanup(cache.close)
        self.assertEqual(cache.capacity, 4)

        cache.set_many(2, {"x": 1.5, "y": -2.0, "sprite": "img.png"})
        values = cache.get_many(2, ("x", "y", "sprite"))
        self.assertEqual(values, {"x": 1.5, "y": -2.0, "sprite": "img.png"})

        changes = cache.get_changed_values(2)
        self.assertEqual(changes["x"], 1.5)
        self.assertEqual(cache.get_changed_values(2), {})

    def test_object_cache_position_fast_path_roundtrip(self):
        cache = ObjectCache(100 * 4, VISUAL_STRUCT)
        self.addCleanup(cache.close)
        self.assertIsNotNone(cache._position_struct)

        cache.get_changed_values_many(range(4))
        cache.set_position(1, 12.5, -3.25, 7)
        self.assertEqual(cache.get_position(1), (12.5, -3.25, 7))
        changes = cache.get_changed_values(1)
        self.assertEqual(set(changes), {"x", "y", "tick"})
        self.assertEqual(cache.get_changed_values(1), {})

        # Запись того же упакованного участка не должна снова помечать сегмент изменённым.
        cache.set_position(1, 12.5, -3.25, 7)
        self.assertEqual(cache.get_changed_values(1), {})

        self.assertEqual(cache.move_position(1, 0.5, 2.0), (13.0, -1.25))
        self.assertEqual(cache.get_position(1), (13.0, -1.25, 7))
        self.assertEqual(set(cache.get_changed_values(1)), {"x", "y", "tick"})

        # Отсутствующий tick сохраняет текущий под той же блокировкой.
        self.assertEqual(cache.move_position(1, -1.0, 1.0), (12.0, -0.25))
        self.assertEqual(cache.get_position(1), (12.0, -0.25, 7))

    def test_object_cache_position_falls_back_for_noncontiguous_layout(self):
        struct_def = {
            "x": float,
            "scale": float,
            "y": float,
            "tick": int,
            "sprite": str,
        }
        cache = ObjectCache(100 * 2, struct_def)
        self.addCleanup(cache.close)
        self.assertIsNone(cache._position_struct)

        cache.set_position(0, 1.5, 2.5, 3)
        self.assertEqual(cache.get_position(0), (1.5, 2.5, 3))
        self.assertEqual(cache.move_position(0, 1.0, -0.5), (2.5, 2.0))
        self.assertEqual(cache.get_position(0), (2.5, 2.0, 3))


        # 130 сегментов делят 64 блокировки полос, поэтому 0 и 64 должны
        # читаться в рамках одного захвата блокировки.
        cache = ObjectCache(100 * 130, VISUAL_STRUCT)
        self.addCleanup(cache.close)
        cache.set_many(0, {"x": 1.0, "y": 2.0, "sprite": "a.png"})
        cache.set_many(64, {"x": 3.0, "rotation": 45.0})
        cache.set_many(2, {"y": -4.0})

        changes = cache.get_changed_values_many((0, 1, 2, 64))
        self.assertEqual(set(changes), {0, 2, 64})
        self.assertEqual(changes[0]["x"], 1.0)
        self.assertEqual(changes[0]["y"], 2.0)
        self.assertEqual(changes[0]["sprite"], "a.png")
        self.assertEqual(changes[2]["y"], -4.0)
        self.assertEqual(changes[64]["x"], 3.0)
        self.assertEqual(changes[64]["rotation"], 45.0)

        self.assertEqual(cache.get_changed_values_many((0, 1, 2, 64)), {})
        with self.assertRaises(IndexError):
            cache.get_changed_values_many((0, 130))

    def test_dirty_counters_follow_stripe_transitions(self):
        locks = [multiprocessing.Lock() for _ in range(8)]
        counts = multiprocessing.Array("i", len(locks), lock=False)
        cache = ObjectCache(100 * 16, VISUAL_STRUCT, locks, counts)
        self.addCleanup(cache.close)
        self.assertIs(cache.dirty_counts, counts)

        # Сегменты 0 и 8 делят полосу 0.
        cache.set(0, "x", 1.0)
        cache.set(8, "y", 2.0)
        self.assertEqual(counts[0], 2)
        self.assertEqual(counts[1], 0)

        # Вторая запись в уже изменённый сегмент не должна учитываться дважды.
        cache.set_many(0, {"x": 2.0, "rotation": 5.0})
        self.assertEqual(counts[0], 2)

        changes = cache.get_changed_values_many((0, 8))
        self.assertEqual(set(changes), {0, 8})
        self.assertEqual(counts[0], 0)

        # Запись неизменённых значений должна оставлять полосу чистой.
        cache.set_many(0, {"x": 2.0, "rotation": 5.0, "y": 0.0})
        self.assertEqual(counts[0], 0)
        self.assertEqual(cache.get_changed_values_many((0, 8)), {})

    def test_changed_values_many_skips_clean_stripes(self):
        locks = [multiprocessing.Lock() for _ in range(4)]
        counts = multiprocessing.Array("i", len(locks), lock=False)
        cache = ObjectCache(100 * 8, VISUAL_STRUCT, locks, counts)
        self.addCleanup(cache.close)
        cache.set_many(0, {"x": 1.0})

        scanned = []
        original = cache._changed_values_locked

        def spy(segment_id, current_mask=None, lock_index=None):
            scanned.append(segment_id)
            return original(segment_id, current_mask, lock_index)

        cache._changed_values_locked = spy

        # 0 и 4 соответствуют полосе 0, 1 и 5 — полосе 1.  Сканироваться
        # должна только изменённая полоса.
        changes = cache.get_changed_values_many((0, 1, 4, 5))
        self.assertEqual(set(changes), {0})
        self.assertNotIn(1, scanned)
        self.assertNotIn(5, scanned)

    def test_get_changed_values_by_stripe_skips_clean_groups(self):
        locks = [multiprocessing.Lock() for _ in range(4)]
        counts = multiprocessing.Array("i", len(locks), lock=False)
        cache = ObjectCache(100 * 8, VISUAL_STRUCT, locks, counts)
        self.addCleanup(cache.close)
        groups = [set(), set(), set(), set()]
        groups[0].update((0, 4))
        groups[1].update((1, 5))
        groups[2].add(2)
        groups[3].add(3)

        cache.set_many(0, {"x": 1.0})
        cache.set_many(5, {"y": 2.0})

        changes = cache.get_changed_values_by_stripe(groups)
        self.assertEqual(set(changes), {0, 5})
        self.assertEqual(changes[0]["x"], 1.0)
        self.assertEqual(changes[5]["y"], 2.0)
        self.assertEqual(counts[0], 0)
        self.assertEqual(counts[1], 0)
        self.assertEqual(cache.get_changed_values_by_stripe(groups), {})

        with self.assertRaises(ValueError):
            cache.get_changed_values_by_stripe([set()])

    def test_dirty_queue_visits_only_newly_dirty_segments(self):
        locks = [multiprocessing.Lock() for _ in range(4)]
        counts = multiprocessing.Array("i", len(locks), lock=False)
        ring_size = 8
        queue_data = multiprocessing.Array(
            "i", len(locks) * (3 + ring_size), lock=False
        )
        cache = ObjectCache(
            100 * 8,
            VISUAL_STRUCT,
            locks,
            counts,
            dirty_queue=queue_data,
            dirty_ring_size=ring_size,
        )
        self.addCleanup(cache.close)
        groups = [set() for _ in range(len(locks))]
        # Держим полосу разреженной относительно её активного набора, чтобы
        # использовался путь через кольцо, а не плотное последовательное сканирование.
        groups[1].update((1, 5, 9, 13, 17))
        stride = 3 + ring_size

        cache.set(1, "x", 1.0)
        cache.set(1, "y", 2.0)
        # Вторая запись — не новый переход в изменённое состояние, поэтому
        # для сегмента 1 должна существовать только одна запись кольца.
        self.assertEqual(queue_data[stride], 0)
        self.assertEqual(queue_data[stride + 1], 1)
        changes = cache.get_changed_values_by_stripe(groups)
        self.assertEqual(set(changes), {1})
        self.assertEqual(changes[1]["x"], 1.0)
        self.assertEqual(changes[1]["y"], 2.0)
        self.assertEqual(queue_data[stride:stride + 3], [0, 0, 0])

        cache.set(5, "rotation", 45.0)
        self.assertEqual(queue_data[stride + 1], 1)
        changes = cache.get_changed_values_by_stripe(groups)
        self.assertEqual(set(changes), {5})
        self.assertEqual(changes[5]["rotation"], 45.0)
        self.assertEqual(cache.get_changed_values_by_stripe(groups), {})

    def test_dirty_queue_overflow_scans_whole_stripe(self):
        locks = [multiprocessing.Lock() for _ in range(2)]
        counts = multiprocessing.Array("i", len(locks), lock=False)
        ring_size = 1
        queue_data = multiprocessing.Array(
            "i", len(locks) * (3 + ring_size), lock=False
        )
        cache = ObjectCache(
            100 * 8,
            VISUAL_STRUCT,
            locks,
            counts,
            dirty_queue=queue_data,
            dirty_ring_size=ring_size,
        )
        self.addCleanup(cache.close)
        groups = [set(), set()]

        # 0 и 2 делят полосу 0.  Кольцо вмещает один id, поэтому второй
        # переход ставит флаг переполнения вместо перезаписи.
        cache.set(0, "x", 1.0)
        cache.set(2, "x", 2.0)
        self.assertEqual(queue_data[2], 1)

        changes = cache.get_changed_values_by_stripe(groups)
        self.assertEqual(set(changes), {0, 2})
        self.assertEqual(changes[0]["x"], 1.0)
        self.assertEqual(changes[2]["x"], 2.0)
        self.assertEqual(queue_data[0:3], [0, 0, 0])
        self.assertEqual(counts[0], 0)
        self.assertEqual(cache.get_changed_values_by_stripe(groups), {})

    def test_dense_stripe_scans_inactive_segments_and_resets_ring(self):
        locks = [multiprocessing.Lock() for _ in range(4)]
        counts = multiprocessing.Array("i", len(locks), lock=False)
        ring_size = 8
        queue_data = multiprocessing.Array(
            "i", len(locks) * (3 + ring_size), lock=False
        )
        cache = ObjectCache(
            100 * 8,
            VISUAL_STRUCT,
            locks,
            counts,
            dirty_queue=queue_data,
            dirty_ring_size=ring_size,
        )
        self.addCleanup(cache.close)
        groups = [set(), set(), set(), set()]
        groups[0].add(0)

        # Сегмент 4 находится в той же полосе, но вне активного набора вызывающего кода.
        # Плотная полоса сканируется последовательно, и это тоже должно её очищать.
        cache.set(0, "x", 1.0)
        cache.set(4, "y", 2.0)
        self.assertEqual(counts[0], 2)

        changes = cache.get_changed_values_by_stripe(groups)
        self.assertEqual(set(changes), {0, 4})
        self.assertEqual(changes[0]["x"], 1.0)
        self.assertEqual(changes[4]["y"], 2.0)
        self.assertEqual(counts[0], 0)

        base = 0
        self.assertEqual(queue_data[base:base + 3], [0, 0, 0])
        self.assertEqual(cache.get_changed_values_by_stripe(groups), {})

    def test_attached_cache_shares_dirty_queue(self):
        locks = [multiprocessing.Lock() for _ in range(4)]
        counts = multiprocessing.Array("i", len(locks), lock=False)
        ring_size = 4
        queue_data = multiprocessing.Array(
            "i", len(locks) * (3 + ring_size), lock=False
        )
        owner = ObjectCache(
            100 * 8,
            VISUAL_STRUCT,
            locks,
            counts,
            dirty_queue=queue_data,
            dirty_ring_size=ring_size,
        )
        self.addCleanup(owner.close)
        attached = ObjectCache(
            owner.key,
            VISUAL_STRUCT,
            locks,
            counts,
            owner.capacity,
            queue_data,
            ring_size,
        )
        self.addCleanup(attached.detach)
        groups = [set() for _ in range(len(locks))]
        groups[0].update((0, 4, 8))

        attached.set(0, "x", 3.0)
        self.assertEqual(
            owner.get_changed_values_by_stripe(groups),
            {0: {"x": 3.0}},
        )
        self.assertEqual(counts[0], 0)

    def test_dirty_queue_requires_matching_ring_size(self):
        locks = [multiprocessing.Lock() for _ in range(4)]
        counts = multiprocessing.Array("i", len(locks), lock=False)
        with self.assertRaises(ValueError):
            ObjectCache(
                100 * 8,
                VISUAL_STRUCT,
                locks,
                counts,
                dirty_queue=multiprocessing.Array("i", 4, lock=False),
                dirty_ring_size=8,
            )
        with self.assertRaises(ValueError):
            ObjectCache(
                100 * 8, VISUAL_STRUCT, locks, counts, dirty_ring_size=8
            )

    def test_clear_changes_clears_mask_and_stripe_counter(self):
        locks = [multiprocessing.Lock() for _ in range(4)]
        counts = multiprocessing.Array("i", len(locks), lock=False)
        cache = ObjectCache(100 * 8, VISUAL_STRUCT, locks, counts)
        self.addCleanup(cache.close)

        cache.set_many(2, {"x": 5.0})
        self.assertEqual(counts[2], 1)
        self.assertTrue(cache.clear_changes(2))
        self.assertEqual(counts[2], 0)
        self.assertFalse(cache.clear_changes(2))
        self.assertEqual(cache.get_changed_values_many((2,)), {})

    def test_attached_cache_shares_dirty_counters(self):
        locks = [multiprocessing.Lock() for _ in range(4)]
        counts = multiprocessing.Array("i", len(locks), lock=False)
        owner = ObjectCache(100 * 8, VISUAL_STRUCT, locks, counts)
        self.addCleanup(owner.close)
        attached = ObjectCache(
            owner.key, VISUAL_STRUCT, locks, counts, owner.capacity
        )
        self.addCleanup(attached.detach)

        attached.set_many(0, {"x": 3.0})
        self.assertEqual(counts[0], 1)
        self.assertEqual(
            owner.get_changed_values_many((0,)),
            {0: {"x": 3.0}},
        )
        self.assertEqual(counts[0], 0)

    def test_cache_without_counters_falls_back_to_full_scan(self):
        cache = ObjectCache(100 * 4, VISUAL_STRUCT)
        self.addCleanup(cache.close)
        self.assertIsNone(cache.dirty_counts)
        self.assertTrue(cache.has_pending_changes())

        cache.set_many(0, {"x": 1.0})
        self.assertEqual(
            cache.get_changed_values_many((0,)),
            {0: {"x": 1.0}},
        )

    def test_has_pending_changes_reads_counters(self):
        locks = [multiprocessing.Lock() for _ in range(4)]
        counts = multiprocessing.Array("i", len(locks), lock=False)
        cache = ObjectCache(100 * 8, VISUAL_STRUCT, locks, counts)
        self.addCleanup(cache.close)

        self.assertFalse(cache.has_pending_changes())
        cache.set_many(0, {"x": 1.0})
        self.assertTrue(cache.has_pending_changes())
        cache.get_changed_values_many((0,))
        self.assertFalse(cache.has_pending_changes())

        cache.set_many(2, {"y": 2.0})
        self.assertTrue(cache.has_pending_changes())
        cache.clear_changes(2)
        self.assertFalse(cache.has_pending_changes())

    def test_dirty_counts_must_match_lock_stripes(self):
        locks = [multiprocessing.Lock() for _ in range(4)]
        counts = multiprocessing.Array("i", 3, lock=False)
        with self.assertRaises(ValueError):
            ObjectCache(100 * 8, VISUAL_STRUCT, locks, counts)

    def test_object_cache_get_many_reuses_plan_across_segments(self):
        cache = ObjectCache(100 * 8, VISUAL_STRUCT)
        self.addCleanup(cache.close)
        fields = ("x", "y", "sprite")
        cache.set_many(0, {"x": 1.0, "y": 2.0, "sprite": "a.png"})
        cache.set_many(5, {"x": 3.0, "y": 4.0, "sprite": "b.png"})

        self.assertEqual(
            cache.get_many(0, fields),
            {"x": 1.0, "y": 2.0, "sprite": "a.png"},
        )
        plan = cache._many_plans[fields]
        self.assertEqual(
            cache.get_many(5, fields),
            {"x": 3.0, "y": 4.0, "sprite": "b.png"},
        )
        self.assertIs(cache._many_plans[fields], plan)

    def test_object_cache_set_many_marks_only_changed_fields(self):
        cache = ObjectCache(100 * 4, VISUAL_STRUCT)
        self.addCleanup(cache.close)
        cache.set_many(1, {"x": 1.0, "y": 2.0})
        self.assertEqual(set(cache.get_changed_values(1)), {"x", "y"})

        # Повторение тех же значений не должно ничего помечать как изменённое.
        cache.set_many(1, {"x": 1.0, "y": 2.0})
        self.assertEqual(cache.get_changed_values(1), {})

        cache.set_many(1, {"x": 1.0, "rotation": 45.0})
        self.assertEqual(set(cache.get_changed_values(1)), {"rotation"})
        self.assertEqual(cache.get(1, "x"), 1.0)

    def test_object_cache_set_many_validates_before_writing(self):
        cache = ObjectCache(100 * 4, VISUAL_STRUCT)
        self.addCleanup(cache.close)
        with self.assertRaises(TypeError):
            cache.set_many(0, {"x": 9.0, "missing": 1})
        self.assertEqual(cache.get(0, "x"), 0.0)
        self.assertEqual(cache.get_changed_values(0), {})

    def test_object_cache_single_set_and_get(self):
        cache = ObjectCache(100 * 4, VISUAL_STRUCT)
        self.addCleanup(cache.close)
        cache.set(3, "sprite", "hero.png")
        cache.set(3, "x", 7.5)
        self.assertEqual(cache.get(3, "sprite"), "hero.png")
        self.assertEqual(cache.get(3, "x"), 7.5)
        with self.assertRaises(IndexError):
            cache.get(4, "x")
        with self.assertRaises(TypeError):
            cache.get(0, "missing")

    def test_value_cache_attach_keeps_format(self):
        owner = ValueCache(2.5)
        self.addCleanup(owner.close)
        attached = ValueCache(owner.name)
        self.addCleanup(attached.detach)
        self.assertEqual(attached.get(), 2.5)
        attached.set(4.5)
        self.assertEqual(owner.get(), 4.5)

        text_owner = ValueCache("start")
        self.addCleanup(text_owner.close)
        text = ValueCache(text_owner.name)
        self.addCleanup(text.detach)
        self.assertEqual(text.get(), "start")
        text.set("next")
        self.assertEqual(text_owner.get(), "next")

    def test_field_view_reads_one_engine_segment(self):
        cache = ObjectCache(
            ENGINE_STATE_SEGMENT_BYTES,
            ENGINE_STATE_STRUCT,
        )
        self.addCleanup(cache.close)
        view = FieldView(cache, "time")
        view.set(12.5)
        self.assertEqual(view.get(), 12.5)
        self.assertEqual(cache.get(0, "time"), 12.5)
        self.assertEqual(view.name, (cache.key, 0, "time"))

    def test_missing_field_does_not_poison_get_many_plan(self):
        cache = ObjectCache(100 * 2, VISUAL_STRUCT)
        self.addCleanup(cache.close)
        with self.assertRaises(TypeError):
            cache.get_many(0, ("x", "missing"))
        self.assertNotIn(("x", "missing"), cache._many_plans)
        self.assertEqual(cache.get_many(0, ("x",)), {"x": 0.0})

    def test_string_limit(self):
        cache = ValueCache("ok")
        self.addCleanup(cache.close)
        cache.set("short")
        self.assertEqual(cache.get(), "short")
        with self.assertRaises(ValueError):
            cache.set("x" * (MAX_CACHE_STRING_BYTES + 1))


class CollisionTests(unittest.TestCase):
    square = ((-1.0, -1.0), (1.0, -1.0), (1.0, 1.0), (-1.0, 1.0))

    def test_polygon_bounds_and_precomputed_bounds(self):
        left = transform_polygon(self.square, (0, 0), 0, 1)
        touching = transform_polygon(self.square, (2, 0), 0, 1)
        apart = transform_polygon(self.square, (5, 0), 0, 1)

        self.assertEqual(polygon_bounds(left), (-1.0, 1.0, -1.0, 1.0))
        self.assertTrue(convex_polygons_overlap(
            left, touching, polygon_bounds(left), polygon_bounds(touching)
        ))
        self.assertFalse(convex_polygons_overlap(
            left, apart, polygon_bounds(left), polygon_bounds(apart)
        ))


class TriggerTests(CacheTestCase):
    square = [[-5, -5], [5, -5], [5, 5], [-5, 5]]

    def make_stream(self):
        visual, identity = self.make_caches()
        stream = Stream.__new__(Stream)
        stream.visual_cache = visual
        stream.id_cache = identity
        stream.objects_cache = {}
        stream.object_lock = threading.Lock()
        stream.worker_queues = [queue.Queue()]
        stream.tick_cache = ValueCache(1)
        self.addCleanup(stream.tick_cache.close)
        stream.trigger_evaluation_enabled = True
        stream._triggers = {}
        stream._trigger_contacts = {}
        stream._last_trigger_tick = None
        return stream, visual, identity

    @staticmethod
    def add_target(stream, visual, identity, render_id, name, class_name,
                   x, y, layer=1, with_transform=True):
        identity.set_many(render_id, {
            "id": name,
            "name": name,
            "class": class_name,
            "type": "dynamic_object",
            "generation": 1,
        })
        visual.set_many(render_id, {
            "sprite": "img.png",
            "x": x,
            "y": y,
            "rotation": 0.0,
            "scale": 1.0,
            "alpha": 1.0,
            "layer": layer,
        })
        dict_data = {
            "object_type": "dynamic_object",
            "_components": ["visual"],
        }
        if with_transform:
            dict_data["_components"].append("transform")
            dict_data["transform"] = {"polygon": TriggerTests.square}
        stream.objects_cache[name] = {
            "_render_id": render_id,
            "_object_id": render_id,
            "_generation": 1,
            "dict_data": dict_data,
        }

    def test_filter_is_and_between_fields_or_inside_lists(self):
        activates = validate_trigger({
            "polygon": self.square,
            "activates": {
                "class": ["Player", "Enemy"],
                "name": ["runner"],
            },
        })["activates"]
        self.assertTrue(filter_matches(
            activates,
            {"class": "Player", "name": "runner"},
        ))
        self.assertTrue(filter_matches(
            activates,
            {"class": "Enemy", "name": "runner"},
        ))
        self.assertFalse(filter_matches(
            activates,
            {"class": "Player", "name": "npc"},
        ))
        self.assertTrue(filter_matches({}, {"class": "Anything"}))

    def test_enter_and_exit_events_are_emitted_once(self):
        stream, visual, identity = self.make_stream()
        stream._Stream__remember_trigger(
            10,
            "arena",
            1,
            {"name": "arena", "class": "Zone"},
            {
                "polygon": self.square,
                "activates": {"class": ["Player"]},
            },
        )
        self.add_target(
            stream, visual, identity, 20, "runner", "Player", 0, 0
        )

        self.assertEqual(stream._Stream__evaluate_triggers(1), 1)
        command = stream.worker_queues[0].get_nowait()
        self.assertEqual(command["command"], "trigger_events")
        enter = command["events"][0]
        self.assertEqual(enter["type"], "enter")
        self.assertEqual(enter["trigger"]["name"], "arena")
        self.assertEqual(enter["object"]["render_id"], 20)

        self.assertEqual(stream._Stream__evaluate_triggers(2), 0)

        visual.set_many(20, {"x": 100.0, "y": 0.0})
        self.assertEqual(stream._Stream__evaluate_triggers(3), 1)
        exit_event = stream.worker_queues[0].get_nowait()["events"][0]
        self.assertEqual(exit_event["type"], "exit")
        self.assertEqual(exit_event["object"]["render_id"], 20)

    def test_filter_rejects_wrong_class(self):
        stream, visual, identity = self.make_stream()
        stream._Stream__remember_trigger(
            10,
            "arena",
            1,
            {"name": "arena", "class": "Zone"},
            {
                "polygon": self.square,
                "activates": {"class": ["Player"]},
            },
        )
        self.add_target(
            stream, visual, identity, 20, "wall", "Wall", 0, 0
        )

        self.assertEqual(stream._Stream__evaluate_triggers(1), 0)

    def test_target_without_transform_uses_point(self):
        stream, visual, identity = self.make_stream()
        stream._Stream__remember_trigger(
            10,
            "arena",
            1,
            {"name": "arena", "class": "Zone"},
            {"polygon": self.square},
        )
        self.add_target(
            stream, visual, identity, 20, "runner", "Player", 0, 0,
            with_transform=False,
        )
        self.assertEqual(stream._Stream__evaluate_triggers(1), 1)
        enter = stream.worker_queues[0].get_nowait()["events"][0]
        self.assertEqual(enter["type"], "enter")

        visual.set_many(20, {"x": 500.0})
        self.assertEqual(stream._Stream__evaluate_triggers(2), 1)
        exit_event = stream.worker_queues[0].get_nowait()["events"][0]
        self.assertEqual(exit_event["type"], "exit")

    def test_removing_trigger_emits_exit(self):
        stream, visual, identity = self.make_stream()
        stream._Stream__remember_trigger(
            10,
            "arena",
            1,
            {"name": "arena", "class": "Zone"},
            {"polygon": self.square},
        )
        self.add_target(
            stream, visual, identity, 20, "runner", "Player", 0, 0
        )
        self.assertEqual(stream._Stream__evaluate_triggers(1), 1)
        stream.worker_queues[0].get_nowait()

        stream._Stream__forget_trigger(10)
        exit_event = stream.worker_queues[0].get_nowait()["events"][0]
        self.assertEqual(exit_event["type"], "exit")
        self.assertNotIn(10, stream._triggers)
        self.assertNotIn(10, stream._trigger_contacts)

    def test_trigger_zone_is_published_and_removed_for_overlay(self):
        stream, _visual, _identity = self.make_stream()
        stream.render_in_stream = queue.Queue()

        stream._Stream__remember_trigger(
            10,
            "arena",
            1,
            {"name": "arena", "class": "Zone"},
            {"polygon": self.square, "position": [10, 20]},
        )
        added = stream.render_in_stream.get_nowait()
        self.assertEqual(added["command"], "trigger_add")
        self.assertEqual(added["render_id"], 10)
        self.assertEqual(added["name"], "arena")
        self.assertEqual(added["class"], "Zone")
        self.assertEqual(added["points"], (
            (5.0, 15.0), (15.0, 15.0), (15.0, 25.0), (5.0, 25.0)
        ))

        stream.render_in_stream = queue.Queue()
        stream._Stream__forget_trigger(10)
        removed = stream.render_in_stream.get_nowait()
        self.assertEqual(removed, {"command": "trigger_remove", "render_id": 10})

    def test_trigger_overlay_is_skipped_without_render_queue(self):
        stream, _visual, _identity = self.make_stream()
        stream._Stream__remember_trigger(
            10, "arena", 1, {"name": "arena"},
            {"polygon": self.square},
        )
        stream._Stream__forget_trigger(10)
        self.assertNotIn(10, stream._triggers)

    def test_trigger_event_exposes_flat_fields(self):
        event = TriggerEvent({
            "type": "enter",
            "tick": 7,
            "trigger": {
                "render_id": 10,
                "id": "arena",
                "name": "arena",
                "class": "Zone",
                "type": "trigger_object",
            },
            "object": {
                "render_id": 20,
                "id": "runner",
                "name": "runner",
                "class": "Player",
                "type": "dynamic_object",
                "position": [1, 2],
            },
        })
        self.assertEqual(event.type, "enter")
        self.assertEqual(event.trigger_name, "arena")
        self.assertEqual(event.object_render_id, 20)
        self.assertEqual((event.object_position.x, event.object_position.y),
                         (1.0, 2.0))


class ApplyUpdateTests(unittest.TestCase):
    class Sprite:
        def __init__(self):
            self.texture = None
            self.angle = 0.0
            self.scale = 1.0
            self.alpha = 255

    def make_game(self):
        game = render.Game.__new__(render.Game)
        game._world_data_by_render_id = {1: {
            "position": (0.0, 0.0),
            "scale": 1.0,
            "rotation": 0.0,
            "alpha": 1.0,
            "layer": 0.0,
        }}
        game._latest_tick_by_render_id = {}
        game._moving_render_ids = set()
        game._position_history_by_render_id = {}
        game._render_order_dirty = False
        game._dirty_hits = set()
        game._hit_mark_dirty = game._dirty_hits.add
        game._texture_for_path = lambda path: ("texture", path)
        return game

    def test_tick_only_update_does_not_touch_sprite(self):
        game = self.make_game()
        sprite = self.Sprite()

        game._apply_update(1, sprite, {"tick": 12})

        self.assertEqual(game._latest_tick_by_render_id, {1: 12})
        self.assertEqual(sprite.angle, 0.0)
        self.assertEqual(sprite.scale, 1.0)
        self.assertNotIn(1, game._moving_render_ids)
        self.assertEqual(
            game._world_data_by_render_id[1]["position"], (0.0, 0.0)
        )

    def test_single_field_updates_reuse_generic_semantics(self):
        game = self.make_game()
        sprite = self.Sprite()
        world = game._world_data_by_render_id[1]

        game._apply_update(1, sprite, {"rotation": 1.5})
        self.assertEqual(world["rotation"], 1.5)
        self.assertEqual(sprite.angle, 1.5)
        self.assertIn(1, game._dirty_hits)

        game._dirty_hits.clear()
        game._apply_update(1, sprite, {"rotation": 1.5})
        self.assertNotIn(1, game._dirty_hits)

        game._apply_update(1, sprite, {"scale": 2.0})
        self.assertEqual(world["scale"], 2.0)
        self.assertEqual(sprite.scale, 2.0)
        self.assertIn(1, game._dirty_hits)

        game._apply_update(1, sprite, {"alpha": 0.5})
        self.assertEqual(world["alpha"], 0.5)
        self.assertEqual(sprite.alpha, 127)

        game._apply_update(1, sprite, {"layer": 3})
        self.assertEqual(world["layer"], 3.0)
        self.assertEqual(sprite._engine_sort_key, (3.0, -1))
        self.assertTrue(game._render_order_dirty)

        game._dirty_hits.clear()
        game._apply_update(1, sprite, {"sprite": "new.png"})
        self.assertEqual(sprite.texture, ("texture", "new.png"))
        self.assertIn(1, game._dirty_hits)

    def test_sort_render_layers_uses_cached_keys(self):
        class RenderList:
            def __init__(self):
                self.sprites = []

            def sort(self, *, key):
                self.sprites.sort(key=key)

        class SortedSprite:
            def __init__(self, render_id, layer):
                self._engine_render_id = render_id
                self._engine_sort_key = (layer, -render_id)

        game = render.Game.__new__(render.Game)
        game.renders = RenderList()
        game.renders.sprites = [
            SortedSprite(1, 0.0),
            SortedSprite(2, 2.0),
            SortedSprite(3, 2.0),
        ]
        game._render_order_dirty = True

        game._sort_render_layers()

        self.assertEqual(
            [sprite._engine_render_id for sprite in game.renders.sprites],
            [1, 3, 2],
        )
        self.assertFalse(game._render_order_dirty)


class MouseHitTestTests(unittest.TestCase):
    class HitBox:
        def __init__(self, bounds):
            self.bounds = bounds

        def get_adjusted_points(self):
            left, bottom, right, top = self.bounds
            return [
                (left, bottom), (right, bottom),
                (right, top), (left, top),
            ]

    class Sprite:
        def __init__(self, bounds, alpha=255):
            self.bounds = bounds
            self.hit_box = MouseHitTestTests.HitBox(bounds)
            self.alpha = alpha
            self.collide_calls = 0
            self.center_x = (bounds[0] + bounds[2]) * 0.5
            self.center_y = (bounds[1] + bounds[3]) * 0.5

        def place(self, bounds):
            self.bounds = bounds
            self.hit_box = MouseHitTestTests.HitBox(bounds)
            self.center_x = (bounds[0] + bounds[2]) * 0.5
            self.center_y = (bounds[1] + bounds[3]) * 0.5

        def collides_with_point(self, point):
            self.collide_calls += 1
            x, y = point
            left, bottom, right, top = self.bounds
            return left <= x <= right and bottom <= y <= top

        @property
        def position(self):
            return (self.center_x, self.center_y)

        @position.setter
        def position(self, value):
            self.center_x, self.center_y = value

    def make_game(self):
        game = render.Game.__new__(render.Game)
        game._sprites_by_render_id = {}
        game._world_data_by_render_id = {}
        game._hit_cells = {}
        game._hit_geometry_by_render_id = {}
        game._hit_bounds_by_render_id = {}
        game._hit_max_extent = 0.0
        game._hit_max_count = 0
        game._hit_large_ids = set()
        game._hit_dirty_ids = set()
        game._position_history_by_render_id = {}
        game._moving_render_ids = set()
        game._latest_tick_by_render_id = {}
        game._last_tick_update_by_render_id = {}
        return game

    def add(self, game, render_id, bounds, layer=0.0, alpha=255):
        sprite = self.Sprite(bounds, alpha)
        game._sprites_by_render_id[render_id] = sprite
        game._world_data_by_render_id[render_id] = {"layer": layer}
        game._hit_mark_dirty(render_id)
        return sprite

    def test_only_sprites_in_the_pointer_cell_are_checked(self):
        game = self.make_game()
        near = self.add(game, 1, (10, 10, 40, 40))
        for render_id in range(2, 102):
            offset = render_id * 512
            self.add(
                game, render_id,
                (offset, offset, offset + 40, offset + 40),
            )

        self.assertEqual(game._hit_test((20, 20)), 1)
        self.assertEqual(near.collide_calls, 1)
        self.assertEqual(
            sum(sprite.collide_calls
                for sprite in game._sprites_by_render_id.values()),
            1,
        )

    def test_aabb_rejects_candidates_before_polygon_test(self):
        game = self.make_game()
        hit = self.add(game, 1, (0, 0, 10, 10))
        missed = self.add(game, 2, (0, 20, 10, 30))

        self.assertEqual(game._hit_test((5, 5)), 1)
        self.assertEqual(hit.collide_calls, 1)
        self.assertEqual(missed.collide_calls, 0)

    def test_far_stale_sprite_is_reindexed_when_pointer_approaches(self):
        game = self.make_game()
        sprite = self.add(game, 1, (0, 0, 10, 10))
        self.assertEqual(game._hit_test((5, 5)), 1)

        # Спрайт переместился без явной пометки об изменении, как это делает
        # интерполяция.  Дальний запрос не должен тратиться на его переиндексацию,
        # но при приближении к новой позиции он всё равно должен находиться.
        sprite.place((3000, 3000, 3010, 3010))
        game._moving_render_ids.add(1)

        self.assertIsNone(game._hit_test((5, 5)))
        self.assertEqual(game._hit_test((3005, 3005)), 1)

    def test_highest_layer_wins_and_render_id_breaks_ties(self):
        game = self.make_game()
        self.add(game, 5, (0, 0, 100, 100), layer=2)
        self.add(game, 7, (0, 0, 100, 100), layer=3)
        self.assertEqual(game._hit_test((50, 50)), 7)

        self.add(game, 2, (0, 0, 100, 100), layer=4)
        self.add(game, 9, (0, 0, 100, 100), layer=4)
        self.assertEqual(game._hit_test((50, 50)), 2)

    def test_transparent_sprites_are_not_hit(self):
        game = self.make_game()
        self.add(game, 1, (0, 0, 100, 100), alpha=0)
        self.assertIsNone(game._hit_test((50, 50)))

    def test_moved_sprite_is_reindexed_on_next_query(self):
        game = self.make_game()
        sprite = self.add(game, 1, (0, 0, 40, 40))
        self.assertEqual(game._hit_test((10, 10)), 1)

        sprite.place((5000, 5000, 5040, 5040))
        game._hit_mark_dirty(1)
        self.assertIsNone(game._hit_test((10, 10)))
        self.assertEqual(game._hit_test((5010, 5010)), 1)

    def test_movement_inside_the_same_cells_does_not_reindex(self):
        game = self.make_game()
        sprite = self.add(game, 1, (10, 10, 40, 40))
        self.assertEqual(game._hit_test((20, 20)), 1)
        self.assertNotIn(1, game._hit_dirty_ids)
        initial_cells = game._hit_geometry_by_render_id[1][:4]

        sprite.place((20, 20, 50, 50))
        game._hit_mark_position(1, sprite.center_x, sprite.center_y)

        self.assertNotIn(1, game._hit_dirty_ids)
        self.assertEqual(
            game._hit_geometry_by_render_id[1][:4], initial_cells
        )
        self.assertEqual(game._hit_test((25, 25)), 1)
        # Набор кандидатов всё ещё действителен; решает сам hit box.
        self.assertEqual(game._hit_test((45, 45)), 1)
        self.assertIsNone(game._hit_test((15, 15)))

    def test_position_update_inside_same_cells_does_not_reindex(self):
        game = self.make_game()
        sprite = self.add(game, 1, (10, 10, 40, 40))
        game._world_data_by_render_id[1].update({
            "position": (25.0, 25.0),
            "scale": 1.0,
            "rotation": 0.0,
            "alpha": 1.0,
        })
        self.assertEqual(game._hit_test((20, 20)), 1)
        initial_cells = game._hit_geometry_by_render_id[1][:4]

        game._apply_update(1, sprite, {"x": 26.0, "tick": 1})

        self.assertNotIn(1, game._hit_dirty_ids)
        # Ленивое обновление указателя тоже должно увидеть, что спрайт остался
        # в своих кэшированных ячейках, и не трогать индекс.
        game._hit_index_dirty()
        self.assertEqual(
            game._hit_geometry_by_render_id[1][:4], initial_cells
        )
        self.assertNotIn(1, game._hit_dirty_ids)

    def test_position_update_is_indexed_lazily_on_hit_query(self):
        game = self.make_game()
        sprite = self.add(game, 1, (10, 10, 40, 40))
        game._world_data_by_render_id[1].update({
            "position": (25.0, 25.0),
            "scale": 1.0,
            "rotation": 0.0,
            "alpha": 1.0,
        })
        self.assertEqual(game._hit_test((20, 20)), 1)
        old_geometry = game._hit_geometry_by_render_id[1]

        game._apply_update(
            1, sprite, {"x": 3000.0, "y": 3000.0, "tick": 1}
        )
        # Обновление только записывает сэмпл.  Интерполяция рисует спрайт
        # в новой позиции, но ни то, ни другое не трогает сетку попаданий.
        self.assertNotIn(1, game._hit_dirty_ids)
        game._interpolate_sprite_positions(1.0)
        self.assertEqual((sprite.center_x, sprite.center_y), (3000.0, 3000.0))
        self.assertNotIn(1, game._hit_dirty_ids)
        self.assertEqual(game._hit_geometry_by_render_id[1], old_geometry)

        # Запрос указателя переводит перемещённый спрайт в активные и переиндексирует его.
        game._hit_index_dirty()
        new_geometry = game._hit_geometry_by_render_id[1]
        self.assertNotEqual(new_geometry, old_geometry)
        cell_size = render.HIT_TEST_CELL_SIZE
        local_left = new_geometry[0] * cell_size - new_geometry[4]
        self.assertAlmostEqual(local_left, 10.0 - 3000.0)

    def test_stale_snap_refreshes_hit_grid(self):
        game = self.make_game()
        sprite = self.add(game, 1, (10, 10, 40, 40))
        game._world_data_by_render_id[1].update({
            "position": (25.0, 25.0),
            "scale": 1.0,
            "rotation": 0.0,
            "alpha": 1.0,
        })
        self.assertEqual(game._hit_test((20, 20)), 1)

        game._apply_update(
            1, sprite, {"x": 3000.0, "y": 3000.0, "tick": 1}
        )
        game._interpolate_sprite_positions(1.0)
        self.assertNotIn(1, game._hit_dirty_ids)

        game._interpolate_sprite_positions(1000.0)
        self.assertNotIn(1, game._moving_render_ids)
        self.assertIn(1, game._hit_dirty_ids)

    def test_movement_across_cells_reindexes_on_next_query(self):
        game = self.make_game()
        sprite = self.add(game, 1, (10, 10, 40, 40))
        self.assertEqual(game._hit_test((20, 20)), 1)

        sprite.place((300, 300, 340, 340))
        game._hit_mark_position(1, sprite.center_x, sprite.center_y)

        self.assertIn(1, game._hit_dirty_ids)
        self.assertIsNone(game._hit_test((20, 20)))
        self.assertEqual(game._hit_test((310, 310)), 1)

    def test_large_sprite_motion_does_not_need_grid_reindexing(self):
        game = self.make_game()
        sprite = self.add(game, 1, (0, 0, 4000, 4000))
        self.assertEqual(game._hit_test((3210, 1230)), 1)
        self.assertIn(1, game._hit_large_ids)

        sprite.place((1000, 1000, 5000, 5000))
        game._hit_mark_position(1, sprite.center_x, sprite.center_y)

        self.assertNotIn(1, game._hit_dirty_ids)
        self.assertIn(1, game._hit_large_ids)
        self.assertEqual(game._hit_test((4210, 2230)), 1)

    def test_scale_change_forces_reindex_even_inside_the_same_cells(self):
        game = self.make_game()
        sprite = self.add(game, 1, (10, 10, 40, 40))
        game._world_data_by_render_id[1].update({
            "position": (25.0, 25.0),
            "scale": 1.0,
            "rotation": 0.0,
            "alpha": 1.0,
        })
        self.assertEqual(game._hit_test((20, 20)), 1)

        game._apply_update(1, sprite, {"scale": 2.0})

        self.assertIn(1, game._hit_dirty_ids)

    def test_huge_sprite_uses_the_large_sprite_fallback(self):
        game = self.make_game()
        self.add(game, 1, (0, 0, 4000, 4000))
        self.assertEqual(game._hit_test((3210, 1230)), 1)
        self.assertIn(1, game._hit_large_ids)
        self.assertNotIn(1, game._hit_geometry_by_render_id)

        game._hit_remove(1)
        self.assertEqual(game._hit_test((3210, 1230)), None)
        self.assertNotIn(1, game._hit_large_ids)

    def test_removing_largest_sprite_recomputes_max_extent(self):
        game = self.make_game()
        self.add(game, 1, (0, 0, 100, 100))
        self.add(game, 2, (200, 200, 220, 220))
        self.assertEqual(game._hit_test((50, 50)), 1)
        self.assertEqual(game._hit_max_extent, 50.0)

        game._hit_remove(1)
        self.assertEqual(game._hit_max_extent, 10.0)
        self.assertEqual(game._hit_max_count, 1)

    class Camera:
        @staticmethod
        def unproject(point):
            return Vector2(point[0], point[1])

    class Stream:
        def __init__(self):
            self.messages = []

        def put(self, message):
            self.messages.append(message)

    def prepare_send(self, game):
        game.camera = self.Camera()
        game.main_in_stream = self.Stream()
        game.motion_cache = FakeMotionCache()
        game._motion_sequence = 0
        return game.main_in_stream

    def test_send_mouse_event_uses_spatial_index(self):
        game = self.make_game()
        self.add(game, 3, (0, 0, 100, 100))
        stream = self.prepare_send(game)
        game._send_mouse_event("mouse_move", 50, 60, dx=1, dy=2)

        # Движение публикуется напрямую и не трогает очередь Manager.
        self.assertEqual(stream.messages, [])
        self.assertEqual(game.motion_cache.values["hovered"], 3)
        self.assertEqual(game.motion_cache.values["x"], 50.0)
        self.assertEqual(game.motion_cache.values["y"], 60.0)
        self.assertEqual(game.motion_cache.values["seq"], 1)

        game._send_mouse_event("mouse_move", 51, 61, dx=2, dy=3)
        self.assertEqual(game.motion_cache.values["seq"], 2)
        self.assertEqual(game.motion_cache.values["dx"], 2.0)

    def test_click_publishes_snapshot_but_still_queues_the_event(self):
        game = self.make_game()
        self.add(game, 3, (0, 0, 100, 100))
        stream = self.prepare_send(game)

        game._send_mouse_event("mouse_down", 50, 60, button=1)
        self.assertEqual(len(stream.messages), 1)
        message = stream.messages[0]
        self.assertTrue(message["pointer_published"])
        self.assertEqual(message["button"], "left")
        self.assertEqual(game.motion_cache.values["hovered"], 3)
        # Только движение продвигает последовательность указателя.
        self.assertEqual(game.motion_cache.values["seq"], 0)


class InfoOverlayStaticTests(unittest.TestCase):
    def make_game(self):
        game = render.Game.__new__(render.Game)
        game._info_static_cache = {}
        return game

    def test_static_info_comes_from_add_payload(self):
        game = self.make_game()
        game._store_static_info(4, {
            "object_id": "object-1",
            "object_type": "dynamic",
            "identity": {
                "name": "hero", "class": "Player", "type": "dynamic",
            },
            "scripts": [
                "access/scripts/move.py", "access/scripts/shoot.py",
            ],
        })

        self.assertEqual(game._info_static_for(4), {
            "object_id": "object-1",
            "name": "hero",
            "class": "Player",
            "type": "dynamic",
            "scripts": "move.py, shoot.py",
            "predict": False,
        })

    def test_static_info_keeps_prediction_flag(self):
        game = self.make_game()
        game._store_static_info(4, {
            "object_id": "object-1",
            "identity": {"name": "hero", "class": "Player"},
            "predict": True,
        })

        self.assertTrue(game._info_static_for(4)["predict"])

    def test_missing_static_info_returns_none(self):
        game = self.make_game()
        self.assertIsNone(game._info_static_for(4))


class TriggerOverlaySettingsTests(unittest.TestCase):
    def test_trigger_overlay_defaults_off_and_toggles_with_console(self):
        settings = console.OverlaySettings()
        self.assertFalse(settings.get("trigger")["enabled"])
        self.assertEqual(settings.get("trigger")["color"], (255, 165, 0, 255))

        console._overlay_command(["trigger", "on"], settings)
        self.assertTrue(settings.get("trigger")["enabled"])

        console._overlay_command(["trigger", "color", "red"], settings)
        self.assertEqual(settings.get("trigger")["color"], (255, 0, 0, 255))

        console._overlay_command(["trigger", "width", "3"], settings)
        self.assertEqual(settings.get("trigger")["width"], 3.0)

        console._overlay_command(["triggers", "off"], settings)
        self.assertFalse(settings.get("trigger")["enabled"])


class TriggerOverlayQueueTests(unittest.TestCase):
    def make_game(self):
        game = render.Game.__new__(render.Game)
        game._trigger_zones_by_render_id = {}
        game._trigger_labels_by_render_id = {}
        return game

    def test_zone_is_stored_with_bounds_and_name(self):
        game = self.make_game()
        game._apply_trigger_zone({
            "render_id": 3,
            "points": [[0, 0], [2, 0], [2, 2], [0, 2]],
            "name": "arena",
            "class": "Zone",
            "activates": {"class": ["Player"]},
        })

        zone = game._trigger_zones_by_render_id[3]
        self.assertEqual(zone["name"], "arena")
        self.assertEqual(zone["class"], "Zone")
        self.assertEqual(zone["bounds"], (0.0, 2.0, 0.0, 2.0))
        self.assertEqual(zone["activates"], {"class": ["Player"]})

    def test_zone_removal(self):
        game = self.make_game()
        game._apply_trigger_zone({
            "render_id": 3,
            "points": [[0, 0], [2, 0], [2, 2], [0, 2]],
            "name": "arena",
        })
        game._trigger_labels_by_render_id[3] = object()

        game._remove_trigger_zone(3)

        self.assertEqual(game._trigger_zones_by_render_id, {})
        self.assertEqual(game._trigger_labels_by_render_id, {})

    def test_invalid_zone_is_ignored(self):
        game = self.make_game()
        game.print = lambda *args, **kwargs: None

        game._apply_trigger_zone({
            "render_id": 3,
            "points": [[0, 0], [1, 1]],
        })

        self.assertEqual(game._trigger_zones_by_render_id, {})


class RenderQueueTests(unittest.TestCase):
    def test_render_queue_reads_dirty_segments_in_one_batch(self):
        calls = []

        class VisualCache:
            def get_changed_values_many(self, segment_ids):
                calls.append(tuple(segment_ids))
                return {0: {"x": 5.0}}

        class EmptyQueue:
            def get_nowait(self):
                raise queue.Empty

        game = render.Game.__new__(render.Game)
        game.render_in_stream = EmptyQueue()
        game._sprites_by_render_id = {0: object(), 1: object()}
        game.visual_cache = VisualCache()
        game._sort_render_layers = lambda: None
        game.print = lambda *args, **kwargs: None
        applied = []
        game._apply_update = lambda render_id, sprite, entry: applied.append(
            (render_id, entry)
        )

        game._render_queue()

        self.assertEqual(len(calls), 1)
        self.assertEqual(set(calls[0]), {0, 1})
        self.assertEqual(applied, [(0, {"x": 5.0})])

    def test_idle_frame_skips_dirty_batch_when_counters_are_clean(self):
        calls = []

        class VisualCache:
            def has_pending_changes(self):
                return False

            def get_changed_values_many(self, segment_ids):
                calls.append(tuple(segment_ids))
                return {}

        class EmptyQueue:
            def get_nowait(self):
                raise queue.Empty

        game = render.Game.__new__(render.Game)
        game.render_in_stream = EmptyQueue()
        game._sprites_by_render_id = {0: object()}
        game.visual_cache = VisualCache()
        game._sort_render_layers = lambda: None
        game.print = lambda *args, **kwargs: None
        game._apply_update = lambda *args, **kwargs: None

        game._render_queue()

        self.assertEqual(calls, [])

    def test_render_queue_uses_pre_grouped_stripe_buckets(self):
        calls = []

        class VisualCache:
            dirty_counts = [1, 0, 0, 0]

            def get_changed_values_by_stripe(self, groups):
                calls.append([set(group) for group in groups])
                return {0: {"x": 5.0}}

            def get_changed_values_many(self, segment_ids):
                raise AssertionError("должен использоваться путь с предварительной группировкой")

        class EmptyQueue:
            def get_nowait(self):
                raise queue.Empty

        game = render.Game.__new__(render.Game)
        game.render_in_stream = EmptyQueue()
        game._sprites_by_render_id = {0: object()}
        game._render_ids_by_stripe = [{0}, {1}, set(), set()]
        game.visual_cache = VisualCache()
        game._sort_render_layers = lambda: None
        game.print = lambda *args, **kwargs: None
        applied = []
        game._apply_update = lambda render_id, sprite, entry: applied.append(
            (render_id, entry)
        )

        game._render_queue()

        self.assertEqual(calls, [[{0}, {1}, set(), set()]])
        self.assertEqual(applied, [(0, {"x": 5.0})])


class SnapshotInterpolationTests(unittest.TestCase):
    class Probe:
        SIMULATION_TICK = render.Game.SIMULATION_TICK
        POSITION_HISTORY_SIZE = render.Game.POSITION_HISTORY_SIZE
        POSITION_INTERPOLATION_DELAY = render.Game.POSITION_INTERPOLATION_DELAY
        ACTIVE_SNAPSHOT_WINDOW = render.Game.ACTIVE_SNAPSHOT_WINDOW
        INTERPOLATION_IDLE_TICKS = render.Game.INTERPOLATION_IDLE_TICKS

        def __init__(self, clock_origin=None):
            self.clock_origin = (
                clock_origin if clock_origin is not None else time.monotonic()
            )
            self._position_history_by_render_id = {}
            self._latest_tick_by_render_id = {}
            self._last_tick_update_by_render_id = {}
            self._scripted_render_ids = set()
            self._sprites_by_render_id = {}
            self._world_data_by_render_id = {}
            self._moving_render_ids = set()

        _record_position = render.Game._record_position
        _append_position_sample = render.Game._append_position_sample
        _position_from_history = render.Game.__dict__["_position_from_history"]
        _position_at_tick = render.Game._position_at_tick
        _resolve_render_tick = render.Game._resolve_render_tick
        _interpolate_sprite_positions = render.Game._interpolate_sprite_positions
        _apply_update = render.Game._apply_update

        def _hit_mark_dirty(self, render_id):
            pass

        def _hit_mark_position(self, render_id, x, y):
            pass

    class Sprite:
        center_x = 0.0
        center_y = 0.0

        @property
        def position(self):
            return (self.center_x, self.center_y)

        @position.setter
        def position(self, value):
            self.center_x, self.center_y = value

    def test_common_tick_keeps_relative_offset_stable(self):
        probe = self.Probe()

        # Объект и цель камеры движутся с одинаковой скоростью.  Сэмплы цели
        # записываются с другим паттерном поступления, но оба несут одинаковые
        # номера общего tick.
        for tick in range(0, 20):
            probe._record_position(10, (100.0 + tick * 2, 0.0), tick)
        for tick in (0, 3, 6, 9, 12, 15, 18):
            probe._record_position(20, (200.0 + tick * 2, 0.0), tick)

        for query_tick in (10.0, 10.25, 10.5, 10.75, 12.0, 14.5):
            object_position = probe._position_at_tick(10, query_tick)
            target_position = probe._position_at_tick(20, query_tick)
            self.assertIsNotNone(object_position)
            self.assertIsNotNone(target_position)
            self.assertAlmostEqual(
                object_position[0] - target_position[0], -100.0, places=6
            )

    def test_same_tick_replaces_sample_and_old_ticks_are_ignored(self):
        probe = self.Probe()
        probe._record_position(1, (0.0, 0.0), 5)
        probe._record_position(1, (10.0, 0.0), 5)
        probe._record_position(1, (99.0, 0.0), 4)

        self.assertEqual(
            list(probe._position_history_by_render_id[1]),
            [(5, 10.0, 0.0)],
        )

    def test_slow_script_does_not_freeze_shared_render_tick(self):
        origin = time.monotonic() - 1.0
        probe = self.Probe(clock_origin=origin)
        now = time.monotonic()
        probe._scripted_render_ids = {1, 2}
        probe._latest_tick_by_render_id = {1: 100, 2: 90}
        probe._last_tick_update_by_render_id = {1: now, 2: now}

        # Объект 2 отстаёт на 10 тиков, но общие часы должны продолжать идти,
        # чтобы остальные объекты оставались плавными.  Только объект 2 держит сэмпл.
        render_tick = probe._resolve_render_tick()
        self.assertGreater(render_tick, 89.0)
        probe._position_history_by_render_id[2] = deque(
            [(90, 5.0, 7.0)], maxlen=self.Probe.POSITION_HISTORY_SIZE
        )
        self.assertEqual(probe._position_at_tick(2, render_tick), (5.0, 7.0))

    def test_idle_unscripted_visual_does_not_hold_render_tick(self):
        origin = time.monotonic() - 1.0
        probe = self.Probe(clock_origin=origin)
        now = time.monotonic()
        probe._scripted_render_ids = {1}
        probe._latest_tick_by_render_id = {1: 100, 2: 50}
        probe._last_tick_update_by_render_id = {1: now, 2: now}

        # Render id 2 — простаивающая цель камеры без собственного цикла скрипта.
        # Её устаревший tick не должен замораживать весь кадр и вызывать скачок.
        render_tick = probe._resolve_render_tick()
        self.assertGreater(render_tick, 90.0)

    def test_only_moving_sprites_are_interpolated(self):
        probe = self.Probe()
        static_sprite = self.Sprite()
        static_sprite.center_x = 11.0
        static_sprite.center_y = 22.0
        moving_sprite = self.Sprite()
        probe._sprites_by_render_id = {1: static_sprite, 2: moving_sprite}
        probe._world_data_by_render_id = {
            1: {"position": (11.0, 22.0)},
            2: {"position": (10.0, -10.0)},
        }
        probe._position_history_by_render_id[2] = deque(
            [(0, 0.0, 0.0), (10, 10.0, -10.0)],
            maxlen=probe.POSITION_HISTORY_SIZE,
        )
        probe._moving_render_ids = {2}

        probe._interpolate_sprite_positions(5.0)

        self.assertEqual(
            (static_sprite.center_x, static_sprite.center_y), (11.0, 22.0)
        )
        self.assertAlmostEqual(moving_sprite.center_x, 5.0)
        self.assertAlmostEqual(moving_sprite.center_y, -5.0)

        # Долгая тишина убирает спрайт из набора движущихся и перемещает его
        # к последнему полученному сэмплу, а не оставляет интерполированным.
        probe._interpolate_sprite_positions(1000.0)
        self.assertNotIn(2, probe._moving_render_ids)
        self.assertEqual(
            (moving_sprite.center_x, moving_sprite.center_y), (10.0, -10.0)
        )

    def test_authoritative_object_uses_longer_interpolation_window(self):
        probe = self.Probe()
        sprite = self.Sprite()
        probe._sprites_by_render_id = {2: sprite}
        probe._world_data_by_render_id = {2: {"position": (10.0, -10.0)}}
        probe._position_history_by_render_id[2] = deque(
            [(0, 0.0, 0.0), (10, 10.0, -10.0)],
            maxlen=probe.POSITION_HISTORY_SIZE,
        )
        probe._moving_render_ids = {2}
        probe._net_authoritative_ids = {2}
        probe._net_interp_delay_ticks = 10.0
        probe._net_extrapolation_ticks = 5.0

        # Локальный объект уже у новейшего отсчёта, а удалённый отстаёт на
        # задержку интерполяции и плавно идёт между снапшотами.
        probe._interpolate_sprite_positions(15.0)

        self.assertAlmostEqual(sprite.center_x, 5.0)
        self.assertAlmostEqual(sprite.center_y, -5.0)

    def test_authoritative_extrapolation_is_capped(self):
        probe = self.Probe()
        sprite = self.Sprite()
        probe._sprites_by_render_id = {2: sprite}
        probe._world_data_by_render_id = {2: {"position": (10.0, 0.0)}}
        probe._position_history_by_render_id[2] = deque(
            [(0, 0.0, 0.0), (10, 10.0, 0.0)],
            maxlen=probe.POSITION_HISTORY_SIZE,
        )
        probe._moving_render_ids = {2}
        probe._net_authoritative_ids = {2}
        probe._net_interp_delay_ticks = 0.0
        probe._net_extrapolation_ticks = 5.0

        probe._interpolate_sprite_positions(13.0)
        self.assertAlmostEqual(sprite.center_x, 13.0)

        # Потеря пакета не уводит объект бесконечно: экстраполяция ограничена
        # одним интервалом снапшота.  Свежий снапшот вернёт точную позицию.
        probe._interpolate_sprite_positions(20.0)
        self.assertAlmostEqual(sprite.center_x, 15.0)

    def test_confirmed_stop_does_not_extrapolate_forward(self):
        probe = self.Probe()
        sprite = self.Sprite()
        probe._sprites_by_render_id = {2: sprite}
        probe._world_data_by_render_id = {2: {"position": (10.0, 0.0)}}
        # Два последних снапшота подтвердили остановку: их отсчёты совпадают.
        probe._position_history_by_render_id[2] = deque(
            [(0, 0.0, 0.0), (10, 10.0, 0.0), (15, 10.0, 0.0)],
            maxlen=probe.POSITION_HISTORY_SIZE,
        )
        probe._moving_render_ids = {2}
        probe._net_authoritative_ids = {2}
        probe._net_interp_delay_ticks = 0.0
        probe._net_extrapolation_ticks = 5.0
        probe._net_last_motion_tick = {2: 10}

        probe._interpolate_sprite_positions(22.0)

        # Без подтверждённой остановки экстраполяция увела бы спрайт в 15.0,
        # а затем откатила назад по таймауту простоя.
        self.assertAlmostEqual(sprite.center_x, 10.0)

    def test_confirmed_stop_leaves_moving_set_after_idle(self):
        probe = self.Probe()
        sprite = self.Sprite()
        probe._sprites_by_render_id = {2: sprite}
        probe._world_data_by_render_id = {2: {"position": (10.0, 0.0)}}
        # История свежая: «неподвижные» отсчёты продолжают поступать, но
        # последнее реальное движение было на тике 10.
        probe._position_history_by_render_id[2] = deque(
            [(20, 10.0, 0.0), (25, 10.0, 0.0)],
            maxlen=probe.POSITION_HISTORY_SIZE,
        )
        probe._moving_render_ids = {2}
        probe._net_authoritative_ids = {2}
        probe._net_extrapolation_ticks = 5.0
        probe._net_last_motion_tick = {2: 10}

        probe._interpolate_sprite_positions(40.0)

        self.assertNotIn(2, probe._moving_render_ids)
        self.assertAlmostEqual(sprite.center_x, 10.0)

    def test_equal_position_updates_do_not_mark_sprite_moving(self):
        probe = self.Probe()
        sprite = self.Sprite()
        probe._sprites_by_render_id = {3: sprite}
        probe._world_data_by_render_id = {3: {"position": (5.0, 5.0)}}

        probe._apply_update(3, sprite, {"x": 5.0, "y": 5.0, "tick": 7})
        self.assertNotIn(3, probe._moving_render_ids)

        probe._apply_update(3, sprite, {"x": 6.0, "y": 5.0, "tick": 8})
        self.assertIn(3, probe._moving_render_ids)
        self.assertEqual(
            list(probe._position_history_by_render_id[3]),
            [(8, 6.0, 5.0)],
        )


class StreamScriptRoleTests(unittest.TestCase):
    """Клиент и сервер делят скрипты по ``scripting.network``."""

    @staticmethod
    def _stream(net_role, owner_render_id=0):
        probe = Stream.__new__(Stream)
        probe.net_role = net_role
        probe._net_owner_render_id = owner_render_id
        return probe

    @staticmethod
    def _data(network, render_id=5):
        return {
            "scripting": {"scripts": [], "network": dict(network)},
            "render_id": render_id,
        }

    def test_solo_runs_every_script(self):
        probe = self._stream("solo")

        self.assertTrue(
            probe._Stream__should_run_script(self._data({}))
        )
        self.assertTrue(
            probe._Stream__should_run_script(
                self._data({"authority": "server", "replication": "all"})
            )
        )

    def test_server_skips_local_scripts_but_runs_networked(self):
        probe = self._stream("server")

        self.assertFalse(
            probe._Stream__should_run_script(self._data({}))
        )
        for network in (
            {"authority": "server"},
            {"authority": "server", "replication": "all"},
            {
                "authority": "server",
                "replication": "all",
                "prediction": "owner",
                "input": "owner",
            },
        ):
            self.assertTrue(
                probe._Stream__should_run_script(self._data(network)),
                network,
            )

    def test_client_skips_remote_replicated_scripts(self):
        probe = self._stream("client", owner_render_id=5)

        self.assertTrue(
            probe._Stream__should_run_script(self._data({}))
        )
        for network in (
            {"authority": "server"},
            {"authority": "server", "replication": "all"},
        ):
            self.assertFalse(
                probe._Stream__should_run_script(self._data(network)),
                network,
            )

    def test_client_predicts_only_own_owner_object(self):
        probe = self._stream("client", owner_render_id=5)
        owner_network = {
            "authority": "server",
            "replication": "all",
            "prediction": "owner",
            "input": "owner",
        }

        self.assertTrue(
            probe._Stream__should_run_script(
                self._data(owner_network, render_id=5)
            )
        )
        self.assertFalse(
            probe._Stream__should_run_script(
                self._data(owner_network, render_id=6)
            )
        )

    def test_client_predicts_dynamic_spawn_for_ids(self):
        probe = self._stream("client", owner_render_id=5)
        probe._net_predicted_ids = {42}
        owner_network = {
            "authority": "server",
            "replication": "all",
            "prediction": "owner",
            "input": "owner",
        }

        self.assertTrue(
            probe._Stream__should_run_script(
                self._data(owner_network, render_id=42)
            )
        )
        self.assertFalse(
            probe._Stream__should_run_script(
                self._data(owner_network, render_id=43)
            )
        )

    def test_observer_runs_no_owner_prediction(self):
        probe = self._stream("client", owner_render_id=0)

        self.assertFalse(
            probe._Stream__should_run_script(self._data({
                "authority": "server",
                "replication": "all",
                "prediction": "owner",
                "input": "owner",
            }, render_id=5))
        )

    def test_add_script_returns_before_worker_dispatch_for_client_replica(self):
        probe = self._stream("client", owner_render_id=5)

        def unexpected(path):
            raise AssertionError("клиент не должен готовить чужой скрипт")

        probe.get_script_diff = unexpected
        # Ранний выход происходит до чтения файла и постановки в очередь.
        probe._Stream__add_script({
            "path": "access/scripts/test.py",
            "obj_id": 1,
            "id": "runner",
            "script_data": self._data({
                "authority": "server",
                "replication": "all",
            }),
        })


class StreamNetSpawnTests(CacheTestCase):
    """Клиент создаёт предсказанный объект с серверным ``render_id``."""

    def make_stream(self):
        visual, identity = self.make_caches()
        stream = Stream.__new__(Stream)
        stream.visual_cache = visual
        stream.id_cache = identity
        stream.objects_cache = {}
        stream.object_lock = threading.Lock()
        stream.render_in_stream = FakeResponseQueue()
        stream.main_in_stream = FakeResponseQueue()
        stream.main_out_stream = FakeResponseQueue()
        stream.input_cache = {}
        stream.engine_state = FakeEngineState()
        stream.stream_time = FieldView(stream.engine_state, "time")
        stream.tick_cache = ValueCache(0)
        self.addCleanup(stream.tick_cache.close)
        stream.camera_target_cache = ValueCache(-1)
        self.addCleanup(stream.camera_target_cache.close)
        stream._next_object_id = 0
        stream._object_generation = 0
        stream._next_render_id = 0
        stream._free_render_ids = deque()
        stream._render_generations = {}
        stream._net_predicted_ids = set()
        stream._net_owner_render_id = 0
        stream.net_role = "client"
        return stream

    @staticmethod
    def object_data(sprite="img.png"):
        return {
            "object_type": "dynamic_object",
            "id": {"name": "bullet", "class": "Projectile"},
            "visual": {
                "sprite": sprite,
                "position": [1, 2],
                "scale": 1,
                "rotation": 0,
                "alpha": 1,
            },
            "scripting": {
                "scripts": [],
                "network": {
                    "authority": "server",
                    "replication": "all",
                    "prediction": "owner",
                    "input": "owner",
                },
            },
        }

    def test_net_spawn_keeps_server_render_id(self):
        stream = self.make_stream()

        result = stream._Stream__register_net_object({
            "render_id": 5,
            "object_key": "bullet",
            "data": self.object_data(),
        })

        self.assertEqual(result["render_id"], 5)
        self.assertEqual(
            stream.objects_cache[
                (stream.INDEX_PREFIX, "render_id", 5)
            ],
            "bullet",
        )
        self.assertAlmostEqual(stream.visual_cache.get(5, "x"), 1.0)
        self.assertIn(5, stream._net_predicted_ids)
        self.assertTrue(stream._Stream__should_run_script({
            "render_id": 5,
            "scripting": self.object_data()["scripting"],
        }))

    def test_net_spawn_rejects_occupied_render_id(self):
        stream = self.make_stream()
        stream._Stream__register_net_object({
            "render_id": 5,
            "object_key": "bullet",
            "data": self.object_data(),
        })
        other = self.object_data("other.png")
        other["id"]["name"] = "other"

        with self.assertRaises(ValueError):
            stream._Stream__register_net_object({
                "render_id": 5,
                "object_key": "other",
                "data": other,
            })

    def test_failed_net_spawn_reports_to_render(self):
        stream = self.make_stream()
        # Слот 5 уже занят локальным (непредсказываемым) объектом — например,
        # динамическим объектом, созданным локальным скриптом.
        deps = stream._Stream__dependencies()
        blocker = GameObject(self.object_data("local.png"), deps=deps)
        _, cached = stream._Stream__prepare_registration(
            blocker._registration_record()
        )
        stream._Stream__register_one(
            "blocker", cached, forced_render_id=5
        )
        stream._net_predicted_ids.discard(5)

        stream._Stream__net_spawn({
            "objects": [{
                "render_id": 5,
                "object_key": "bullet",
                "data": self.object_data(),
            }],
        })

        failed = [
            message for message in stream.render_in_stream.items
            if message.get("command") == "net_spawn_failed"
        ]
        self.assertEqual(failed, [{"command": "net_spawn_failed", "render_id": 5}])
        self.assertNotIn(5, stream._net_predicted_ids)
        # Занявший слот объект не пострадал.
        self.assertIs(
            stream.objects_cache[(stream.INDEX_PREFIX, "render_id", 5)],
            "blocker",
        )

    def test_net_despawn_removes_local_object(self):
        stream = self.make_stream()
        stream._Stream__register_net_object({
            "render_id": 5,
            "object_key": "bullet",
            "data": self.object_data(),
        })

        stream._Stream__net_despawn({"render_id": 5})

        self.assertNotIn(5, stream._net_predicted_ids)
        self.assertIsNone(
            stream.objects_cache.get((stream.INDEX_PREFIX, "render_id", 5))
        )
        self.assertIsNone(stream.objects_cache.get("bullet"))


class CreateObjectTests(CacheTestCase):
    def test_create_from_json_and_bind_caches(self):
        visual, identity = self.make_caches()
        deps, requests, _ = self.make_deps(visual, identity)

        game_object = create_object(
            '{"object_type": "background_object", "visual": '
            '{"sprite": "img.png", "position": [1, 2], "scale": 1, '
            '"rotation": 0, "alpha": 1}}',
            deps=deps,
        )

        self.assertEqual(game_object._object_id, 0)
        self.assertEqual(game_object._render_id, 0)
        self.assertEqual([m["command"] for m in requests.messages],
                         ["register", "render"])
        visual.set_many(0, {"x": 1.0, "y": 2.0})
        self.assertEqual(game_object.Visual.position.x, 1.0)
        game_object.Visual.position = Vector2(5, 6)
        self.assertEqual(visual.get(0, "x"), 5.0)
        self.assertEqual(visual.get(0, "y"), 6.0)

    def test_visual_position_writes_shared_tick(self):
        visual, identity = self.make_caches()
        deps, _, _ = self.make_deps(visual, identity)
        tick_cache = ValueCache(17)
        self.addCleanup(tick_cache.close)
        deps["tick_cache"] = tick_cache

        game_object = create_object({
            "object_type": "background_object",
            "visual": {
                "sprite": "img.png",
                "position": [1, 2],
                "scale": 1,
                "rotation": 0,
                "alpha": 1,
            },
        }, deps=deps)

        # Обновление позиции не должно перезаписывать sim_time: рендерер
        # использует общий tick, а поле совместимости нужно только при регистрации.
        visual.set(0, "sim_time", 123.0)
        game_object.Visual.position = Vector2(5, 6)
        self.assertEqual(visual.get(0, "tick"), 17)
        self.assertEqual(visual.get(0, "x"), 5.0)
        self.assertEqual(visual.get(0, "sim_time"), 123.0)

    def test_visual_move_updates_position_and_tick(self):
        visual, identity = self.make_caches()
        deps, _, _ = self.make_deps(visual, identity)
        tick_cache = ValueCache(17)
        self.addCleanup(tick_cache.close)
        deps["tick_cache"] = tick_cache

        game_object = create_object({
            "object_type": "background_object",
            "visual": {
                "sprite": "img.png",
                "position": [1, 2],
                "scale": 1,
                "rotation": 0,
                "alpha": 1,
            },
        }, deps=deps)

        visual.set_many(0, {"x": 1.0, "y": 2.0, "tick": 17})
        position = game_object.Visual.move(2.5, -1.5)
        self.assertEqual(visual.get_position(0), (3.5, 0.5, 17))
        self.assertEqual((position.x, position.y), (3.5, 0.5))

        # Вариант с парой и возвращаемое значение без fallback.
        position = game_object.Visual.move((-1.0, 2.0))
        self.assertEqual(visual.get_position(0), (2.5, 2.5, 17))
        self.assertEqual((position.x, position.y), (2.5, 2.5))

    def test_tick_bookkeeping_is_tracked_per_object(self):
        visual, identity = self.make_caches()
        deps, _, responses = self.make_deps(visual, identity)
        tick_cache = ValueCache(23)
        self.addCleanup(tick_cache.close)
        deps["tick_cache"] = tick_cache

        visual_data = {
            "sprite": "img.png",
            "position": [0, 0],
            "scale": 1,
            "rotation": 0,
            "alpha": 1,
        }
        first = create_object({
            "object_type": "background_object",
            "visual": dict(visual_data),
        }, deps=deps)
        second_requests = FakeRequestQueue(responses, render_id=1, object_id=1)
        second = create_object({
            "object_type": "background_object",
            "visual": dict(visual_data),
        }, deps=dict(deps, main_in_stream=second_requests))

        class Owner:
            GlobalTime = 0.23

        owner = Owner()
        owner.__dict__["_simulation_tick"] = 23
        first.Visual.__dict__["_simulation_time_owner"] = owner
        second.Visual.__dict__["_simulation_time_owner"] = owner

        # Скрипт может двигать другой объект через find_object().  Каждая
        # запись позиции должна нести текущий tick того объекта, к которому
        # она относится, а не объекта самого скрипта.
        first.Visual.position = Vector2(1, 2)
        second.Visual.position = Vector2(3, 4)

        self.assertEqual(visual.get(0, "tick"), 23)
        self.assertEqual(visual.get(1, "tick"), 23)
        self.assertEqual(visual.get_position(0), (1.0, 2.0, 23))
        self.assertEqual(visual.get_position(1), (3.0, 4.0, 23))

    def test_transform_is_rebound_after_registration(self):
        visual, identity = self.make_caches()
        deps, _, _ = self.make_deps(visual, identity)

        game_object = create_object({
            "object_type": "background_object",
            "visual": {
                "sprite": "img.png",
                "position": [10, 20],
                "scale": 1,
                "rotation": 0,
                "alpha": 1,
            },
            "transform": {"polygon": [[-1, -1], [1, -1], [1, 1], [-1, 1]]},
        }, deps=deps)

        visual.set_many(0, {"x": 10.0, "y": 20.0, "rotation": 0.0, "scale": 1.0})
        polygon = game_object.Transform._world_polygon()
        self.assertEqual(len(polygon), 4)

    def test_transform_caches_world_geometry_until_pose_changes(self):
        visual, identity = self.make_caches()
        deps, _, responses = self.make_deps(visual, identity)
        data = {
            "object_type": "background_object",
            "visual": {
                "sprite": "img.png",
                "position": [0, 0],
                "scale": 1,
                "rotation": 0,
                "alpha": 1,
            },
            "transform": {"polygon": [[-1, -1], [1, -1], [1, 1], [-1, 1]]},
        }
        first = create_object(dict(data), deps=deps)
        second_requests = FakeRequestQueue(responses, render_id=1, object_id=1)
        second = create_object(
            dict(data), deps=dict(deps, main_in_stream=second_requests)
        )
        visual.set_many(0, {
            "x": 0.0, "y": 0.0, "rotation": 0.0, "scale": 1.0,
        })
        visual.set_many(1, {
            "x": 1.0, "y": 0.0, "rotation": 0.0, "scale": 1.0,
        })

        with patch("pyengine.api.transform_polygon", wraps=transform_polygon) as mocked:
            self.assertTrue(first.Transform.overlaps(second))
            self.assertEqual(mocked.call_count, 2)

            # Оба трансформа сохраняют свой мировой полигон и AABB между проверками.
            self.assertTrue(first.Transform.overlaps(second))
            self.assertEqual(mocked.call_count, 2)

            # Изменение позы сбрасывает кэш только у сдвинувшегося трансформа.
            visual.set_many(0, {"x": 10.0})
            self.assertFalse(first.Transform.overlaps(second))
            self.assertEqual(mocked.call_count, 3)

    def test_create_from_dict_and_alias(self):
        visual, identity = self.make_caches()
        deps, requests, _ = self.make_deps(visual, identity)

        game_object = creat_object({
            "object_type": "static_object",
            "id": {"name": "wall", "class": "Wall"},
        }, deps=deps)

        self.assertIs(creat_object, create_object)
        self.assertEqual(identity.get(0, "name"), "wall")
        self.assertEqual([m["command"] for m in requests.messages], ["register"])

    def test_create_from_prefab_merges_overrides(self):
        visual, identity = self.make_caches()
        deps, requests, _ = self.make_deps(visual, identity)
        handle = tempfile.NamedTemporaryFile(
            mode="w", suffix=".json", delete=False, encoding="utf-8"
        )
        with handle:
            json.dump({
                "object_type": "static_object",
                "visual": {
                    "sprite": "crate.png",
                    "position": [0, 0],
                    "scale": 1,
                    "rotation": 0,
                    "alpha": 1,
                },
            }, handle)
        self.addCleanup(os.unlink, handle.name)

        game_object = create_object({
            "prefab": handle.name,
            "id": {"name": "crate", "class": "Crate"},
            "visual": {"position": [7, 8]},
        }, deps=deps)

        self.assertEqual(identity.get(0, "name"), "crate")
        self.assertEqual(game_object.dict_data["visual"]["position"], [7, 8])
        self.assertEqual(game_object.dict_data["visual"]["sprite"], "crate.png")
        self.assertEqual(
            [m["command"] for m in requests.messages], ["register", "render"]
        )

    def test_top_level_component_is_registered_with_direct_properties(self):
        visual, identity = self.make_caches()
        deps, requests, _ = self.make_deps(visual, identity)

        game_object = create_object({
            "object_type": "static_object",
            "id": {"name": "tilt_trigger", "class": "TiltTrigger"},
            "rotate_on_click": {"degrees": 90},
        }, deps=deps)

        self.assertEqual(game_object.component_specs, [{
            "name": "rotate_on_click",
            "path": "access/components/rotate_on_click.py",
            "properties": {"degrees": 90},
        }])
        add_script = [
            message for message in requests.messages
            if message["command"] == "add_script"
        ]
        self.assertEqual(len(add_script), 1)
        self.assertEqual(
            add_script[0]["path"],
            "access/components/rotate_on_click.py",
        )
        self.assertEqual(
            add_script[0]["script_data"]["_component_config"],
            {"degrees": 90},
        )

    def test_legacy_components_are_still_registered(self):
        visual, identity = self.make_caches()
        deps, requests, _ = self.make_deps(visual, identity)

        create_object({
            "object_type": "static_object",
            "id": {"name": "tilt_trigger", "class": "TiltTrigger"},
            "components": [{
                "path": "access/components/rotate_on_click.py",
                "properties": {"degrees": 45},
            }],
        }, deps=deps)

        add_script = [
            message for message in requests.messages
            if message["command"] == "add_script"
        ]
        self.assertEqual(len(add_script), 1)
        self.assertEqual(
            add_script[0]["script_data"]["_component_config"],
            {"degrees": 45},
        )

    def test_create_list(self):
        visual, identity = self.make_caches()
        deps, requests, responses = self.make_deps(visual, identity)
        second_requests = FakeRequestQueue(responses, render_id=1, object_id=1)
        deps = dict(deps, main_in_stream=second_requests)

        objects = create_object([
            {"object_type": "static_object",
             "id": {"name": "one", "class": "Wall"}},
        ], deps=deps)
        self.assertEqual(len(objects), 1)
        self.assertEqual(objects[0]._object_id, 1)

    def test_create_list_registers_with_one_batch_request(self):
        visual, identity = self.make_caches()
        deps, requests, _ = self.make_deps(visual, identity)

        objects = create_object([
            {"object_type": "static_object",
             "id": {"name": "one", "class": "Wall"}},
            {"object_type": "static_object",
             "id": {"name": "two", "class": "Wall"}},
        ], deps=deps)

        self.assertEqual(
            [message["command"] for message in requests.messages],
            ["register_many"],
        )
        self.assertEqual(len(requests.messages[0]["objects"]), 2)
        self.assertEqual([obj._object_id for obj in objects], [0, 1])
        self.assertEqual(identity.get(0, "name"), "one")
        self.assertEqual(identity.get(1, "name"), "two")

    def test_list_is_validated_before_creation(self):
        visual, identity = self.make_caches()
        deps, requests, _ = self.make_deps(visual, identity)

        with self.assertRaises(ValueError):
            create_object([
                {"object_type": "static_object",
                 "id": {"name": "one", "class": "Wall"}},
                {"object_type": "no_such_type"},
            ], deps=deps)
        self.assertEqual(requests.messages, [])

    def test_registration_error_is_raised(self):
        visual, identity = self.make_caches()
        deps, _, _ = self.make_deps(visual, identity)
        deps["main_in_stream"] = type("RejectingQueue", (), {
            "put": lambda self, message: deps["main_out_stream"].put({
                message["request_id"]: {"error": "rejected"}
            })
        })()

        with self.assertRaises(ValueError):
            create_object({
                "object_type": "static_object",
                "id": {"name": "wall", "class": "Wall"},
            }, deps=deps)

    def test_register_is_idempotent_only_for_live_generation(self):
        visual, identity = self.make_caches()
        deps, requests, _ = self.make_deps(visual, identity)

        game_object = create_object({
            "object_type": "static_object",
            "id": {"name": "wall", "class": "Wall"},
        }, deps=deps)
        self.assertEqual(game_object._generation, 1)
        # Служебные поля не попадают в пользовательский dict_data, иначе
        # повторная регистрация не прошла бы валидацию сцены.
        self.assertNotIn("_generation", game_object.dict_data)
        self.assertNotIn("object_id", game_object.dict_data)
        self.assertNotIn("render_id", game_object.dict_data)

        def register_count():
            return sum(
                message["command"] == "register"
                for message in requests.messages
            )

        deps["id_cache"].set(
            game_object._render_id, "generation", game_object._generation
        )
        game_object.register()
        self.assertEqual(register_count(), 1)

        # После удаления поколение слота сбрасывается, и старые идентификаторы
        # нельзя считать живыми: слот мог достаться другому объекту.
        deps["id_cache"].set(game_object._render_id, "generation", 0)
        requests.generation = 2
        requests.render_id = 5
        game_object.register()

        self.assertEqual(register_count(), 2)
        self.assertEqual(game_object._render_id, 5)
        self.assertEqual(game_object._generation, 2)

    def test_duplicate_and_invalid_stream_registration(self):
        visual, identity = self.make_caches()
        responses = FakeResponseQueue()
        stream_object = Stream.__new__(Stream)
        stream_object.main_out_stream = responses
        stream_object.render_in_stream = FakeRequestQueue(responses)
        stream_object.object_lock = threading.Lock()
        stream_object.objects_cache = {}
        stream_object.visual_cache = visual
        stream_object.id_cache = identity
        stream_object.engine_state = FakeEngineState()
        stream_object.camera_target_cache = ValueCache(-1)
        self.addCleanup(stream_object.camera_target_cache.close)
        stream_object._next_object_id = 0
        stream_object._next_render_id = 0

        data = {
            "object_type": "background_object",
            "visual": {
                "sprite": "img.png",
                "position": [1, 2],
                "scale": 1,
                "rotation": 0,
                "alpha": 1,
            },
        }
        game_object = GameObject(data, deps={
            "visual_cache": visual,
            "id_cache": identity,
            "objects_cache": stream_object.objects_cache,
            "lock": stream_object.object_lock,
        })
        message = {
            "id": game_object._id,
            "request_id": "one",
            "obj": game_object._GameObject__cache_record(),
            "script_data": game_object.dict_data,
        }
        stream_object._Stream__register(message)
        self.assertIn("one", responses.items[-1])

        stream_object._Stream__register(message)
        self.assertIn("error", responses.items[-1]["one"])

        stream_object._Stream__register({
            "id": "bad",
            "request_id": "two",
            "obj": {"dict_data": {"object_type": "unknown"}},
            "script_data": {"object_type": "unknown"},
        })
        self.assertIn("error", responses.items[-1]["two"])

    def test_visual_layer_change_updates_shared_cache(self):
        visual, identity = self.make_caches()
        deps, _, _ = self.make_deps(visual, identity)
        game_object = create_object({
            "object_type": "background_object",
            "visual": {
                "sprite": "img.png",
                "position": [0, 0],
                "scale": 1,
                "rotation": 0,
                "alpha": 1,
                "layer": 2,
            },
        }, deps=deps)

        visual.set_many(0, {"layer": 2.0})
        game_object.Visual.layer = 4.5
        self.assertEqual(visual.get(0, "layer"), 4.5)

        # Повторная установка того же слоя не меняет данные.
        game_object.Visual.layer = 4.5
        self.assertEqual(visual.get(0, "layer"), 4.5)


class RenderSlotLifecycleTests(CacheTestCase):
    """Переиспользование render_id и защита от команд старого поколения."""

    def make_stream(self):
        visual, identity = self.make_caches()
        responses = FakeResponseQueue()
        renders = FakeRequestQueue(responses)
        stream_object = Stream.__new__(Stream)
        stream_object.main_out_stream = responses
        stream_object.render_in_stream = renders
        stream_object.object_lock = threading.Lock()
        stream_object.objects_cache = {}
        stream_object.visual_cache = visual
        stream_object.id_cache = identity
        stream_object.engine_state = FakeEngineState()
        stream_object.camera_target_cache = ValueCache(-1)
        self.addCleanup(stream_object.camera_target_cache.close)
        stream_object._next_object_id = 0
        stream_object._next_render_id = 0
        stream_object._object_generation = 0
        return stream_object, responses, renders

    @staticmethod
    def make_game(name):
        return GameObject({
            "object_type": "static_object",
            "id": {"name": name, "class": "Wall"},
            "visual": {
                "sprite": "img.png",
                "position": [0, 0],
                "scale": 1,
                "rotation": 0,
                "alpha": 1,
            },
        })

    @staticmethod
    def register(stream_object, responses, game_object, request_id):
        stream_object._Stream__register({
            "id": game_object._id,
            "request_id": request_id,
            "obj": game_object._GameObject__cache_record(),
            "script_data": game_object.dict_data,
        })
        return responses.items[-1][request_id]

    def test_removed_render_slot_is_reused_with_new_generation(self):
        stream_object, responses, renders = self.make_stream()
        first = self.make_game("first")
        first_payload = self.register(stream_object, responses, first, "first")
        self.assertEqual(first_payload["render_id"], 0)
        self.assertEqual(first_payload["generation"], 1)

        stream_object._Stream__remove({"id": first._id, "generation": 1})
        self.assertNotIn(first._id, stream_object.objects_cache)
        self.assertEqual(list(stream_object._free_render_ids), [0])
        self.assertEqual(
            renders.messages[-1],
            {"command": "remove", "render_id": 0},
        )

        second = self.make_game("second")
        second_payload = self.register(stream_object, responses, second, "second")
        self.assertEqual(second_payload["render_id"], 0)
        self.assertEqual(second_payload["generation"], 2)
        self.assertEqual(list(stream_object._free_render_ids), [])

    def test_free_list_prevents_slot_exhaustion(self):
        stream_object, responses, _ = self.make_stream()
        capacity = min(
            stream_object.visual_cache.capacity,
            stream_object.id_cache.capacity,
        )
        stream_object._next_render_id = capacity - 1

        # Много циклов create/remove на последнем слоте: без free-list
        # следующая регистрация упёрлась бы в границу capacity.
        for index in range(50):
            game_object = self.make_game(f"unit_{index}")
            payload = self.register(
                stream_object, responses, game_object, f"request_{index}"
            )
            self.assertEqual(payload["render_id"], capacity - 1)
            stream_object._Stream__remove({
                "id": game_object._id,
                "generation": payload["generation"],
            })

        self.assertEqual(list(stream_object._free_render_ids), [capacity - 1])

    def test_stale_remove_and_render_are_ignored(self):
        stream_object, responses, renders = self.make_stream()
        first = self.make_game("first")
        self.register(stream_object, responses, first, "first")
        stream_object._Stream__remove({"id": first._id, "generation": 1})

        second = self.make_game("second")
        second_payload = self.register(stream_object, responses, second, "second")
        generation = second_payload["generation"]
        renders.messages.clear()

        # Команды старого поколения не должны трогать занятый слот.
        stream_object._Stream__remove({
            "id": second._id,
            "generation": generation - 1,
        })
        self.assertIn(second._id, stream_object.objects_cache)

        stream_object._Stream__render({
            "id": second._id,
            "generation": generation - 1,
        })
        self.assertEqual(renders.messages, [])

        stream_object._Stream__render({
            "id": second._id,
            "generation": generation,
        })
        self.assertEqual(len(renders.messages), 1)
        self.assertEqual(renders.messages[0]["command"], "add")
        self.assertEqual(renders.messages[0]["render_id"], 0)

        stream_object._Stream__remove({
            "id": second._id,
            "generation": generation,
        })
        self.assertNotIn(second._id, stream_object.objects_cache)
        self.assertEqual(list(stream_object._free_render_ids), [0])


class StreamQueryCommandTests(CacheTestCase):
    """Команды чтения локального реестра без общего Manager-словаря."""

    def make_stream(self):
        visual, identity = self.make_caches()
        responses = FakeResponseQueue()
        renders = FakeRequestQueue(responses)
        stream_object = Stream.__new__(Stream)
        stream_object.main_out_stream = responses
        stream_object.console_out_stream = FakeResponseQueue()
        stream_object.render_in_stream = renders
        stream_object.object_lock = threading.Lock()
        stream_object.objects_cache = {}
        stream_object.visual_cache = visual
        stream_object.id_cache = identity
        stream_object.engine_state = FakeEngineState()
        stream_object.camera_target_cache = ValueCache(-1)
        self.addCleanup(stream_object.camera_target_cache.close)
        stream_object._next_object_id = 0
        stream_object._next_render_id = 0
        stream_object._object_generation = 0
        return stream_object, visual, identity, responses

    def register(self, stream_object, responses, data, request_id):
        game_object = GameObject(data, deps={
            "visual_cache": stream_object.visual_cache,
            "id_cache": stream_object.id_cache,
            "objects_cache": {},
            "lock": stream_object.object_lock,
        })
        stream_object._Stream__register({
            "id": game_object._id,
            "request_id": request_id,
            "obj": game_object._GameObject__cache_record(),
            "script_data": game_object.dict_data,
        })
        return game_object, responses.items[-1][request_id]

    @staticmethod
    def wall(name, class_name="Wall"):
        return {
            "object_type": "static_object",
            "id": {"name": name, "class": class_name},
            "visual": {
                "sprite": "None", "position": [0, 0], "scale": 1,
                "rotation": 0, "alpha": 1, "layer": 2,
            },
        }

    def test_generation_is_published_and_cleared_with_slot(self):
        stream_object, _, identity, responses = self.make_stream()
        game_object, payload = self.register(
            stream_object, responses, self.wall("hero"), "gen"
        )
        render_id = payload["render_id"]
        self.assertEqual(
            identity.get(render_id, "generation"), payload["generation"]
        )
        self.assertEqual(identity.get(render_id, "id"), game_object._id)

        stream_object._Stream__remove({
            "id": game_object._id,
            "generation": payload["generation"],
        })
        self.assertEqual(identity.get(render_id, "generation"), 0)
        self.assertEqual(identity.get(render_id, "id"), "")

    def test_find_object_returns_source_with_components(self):
        stream_object, _, _, responses = self.make_stream()
        game_object, _ = self.register(stream_object, responses, {
            "object_type": "dynamic_object",
            "id": {
                "name": "runner", "class": "Runner",
                "type": "dynamic_object",
            },
            "visual": {
                "sprite": "None", "position": [5, 6], "scale": 2,
                "rotation": 0, "alpha": 1, "layer": 1,
            },
            "transform": {
                "polygon": [[-1, -1], [1, -1], [1, 1], [-1, 1]],
            },
            "scripting": {"scripts": ["a.py"]},
        }, "find")

        stream_object._Stream__find_object({
            "request_id": "find-request",
            "field": "name",
            "value": "runner",
        })
        payload = responses.items[-1]["find-request"]
        source = payload["source"]
        self.assertEqual(source["_id"], game_object._id)
        self.assertEqual(source["id"]["name"], "runner")
        self.assertEqual(source["object_type"], "dynamic_object")
        self.assertEqual(source["id"]["class"], "Runner")
        self.assertEqual(source["visual"]["position"], [5.0, 6.0])
        self.assertEqual(source["transform"]["polygon"][0], [-1, -1])
        self.assertEqual(source["scripting"]["scripts"], ["a.py"])

        stream_object._Stream__find_object({
            "request_id": "missing",
            "field": "name",
            "value": "nobody",
        })
        self.assertIsNone(responses.items[-1]["missing"]["source"])

    def test_find_object_by_layer_scans_local_registry(self):
        stream_object, visual, _, responses = self.make_stream()
        game_object, payload = self.register(
            stream_object, responses, self.wall("hero"), "layer"
        )
        self.assertEqual(visual.get(payload["render_id"], "layer"), 2.0)

        stream_object._Stream__find_object({
            "request_id": "layer-request",
            "field": "layer",
            "value": 2.0,
        })
        self.assertEqual(
            responses.items[-1]["layer-request"]["source"]["_id"],
            game_object._id,
        )

        stream_object._Stream__find_object({
            "request_id": "layer-missing",
            "field": "layer",
            "value": 9.0,
        })
        self.assertIsNone(
            responses.items[-1]["layer-missing"]["source"]
        )

    def test_camera_targets_lists_typed_cameras(self):
        stream_object, _, _, responses = self.make_stream()
        self.register(stream_object, responses, {
            "object_type": "camera",
            "id": {"name": "alpha", "class": "Camera", "type": "camera"},
            "visual": {
                "sprite": "None", "position": [0, 0], "scale": 1,
                "rotation": 0, "alpha": 1, "layer": 1,
            },
        }, "camera")

        stream_object._Stream__camera_targets({
            "request_id": "targets",
        })
        targets = responses.items[-1]["targets"]["targets"]
        self.assertEqual(len(targets), 1)
        self.assertEqual(targets[0]["name"], "alpha")
        self.assertEqual(targets[0]["generation"], 1)

    def test_clear_removes_matching_objects(self):
        stream_object, _, _, responses = self.make_stream()
        first, _ = self.register(stream_object, responses, self.wall("a"), "a")
        second, _ = self.register(stream_object, responses, self.wall("b"), "b")
        third, _ = self.register(
            stream_object, responses, self.wall("c", "Unit"), "c"
        )

        stream_object._Stream__clear({
            "request_id": "clear",
            "field": "class",
            "value": "Wall",
        })
        self.assertEqual(responses.items[-1]["clear"]["removed"], 2)
        self.assertNotIn(first._id, stream_object.objects_cache)
        self.assertNotIn(second._id, stream_object.objects_cache)
        self.assertIn(third._id, stream_object.objects_cache)

    def test_stats_counts_objects_and_rendered(self):
        stream_object, _, _, responses = self.make_stream()
        first, first_payload = self.register(
            stream_object, responses, self.wall("a"), "a"
        )
        self.register(stream_object, responses, self.wall("b"), "b")
        stream_object._Stream__render({
            "id": first._id,
            "generation": first_payload["generation"],
        })

        stream_object._Stream__stats({"request_id": "stats"})
        payload = responses.items[-1]["stats"]
        self.assertEqual(payload["objects"], 2)
        self.assertEqual(payload["rendered"], 1)

    def test_console_response_uses_separate_queue(self):
        stream_object, _, _, responses = self.make_stream()
        console_responses = stream_object.console_out_stream
        stream_object._Stream__stats({
            "request_id": "console-stats",
            "reply": "console",
        })
        self.assertIn("console-stats", console_responses.items[-1])
        self.assertEqual(responses.items, [])


class SceneSwitchTests(CacheTestCase):
    """Сброс и смена сцены без перезапуска процесса Stream."""

    def make_stream(self):
        visual, identity = self.make_caches()
        responses = FakeResponseQueue()
        renders = FakeRequestQueue(responses)
        engine_state = FakeEngineState()
        stream_object = Stream.__new__(Stream)
        stream_object.main_in_stream = FakeRequestQueue(responses)
        stream_object.main_out_stream = responses
        stream_object.console_out_stream = FakeResponseQueue()
        stream_object.render_in_stream = renders
        stream_object.input_cache = {}
        stream_object.object_lock = threading.Lock()
        stream_object.objects_cache = {}
        stream_object.visual_cache = visual
        stream_object.id_cache = identity
        stream_object.engine_state = engine_state
        stream_object.stream_time = FieldView(engine_state, "time")
        stream_object.tick_cache = FieldView(engine_state, "tick")
        stream_object.camera_target_cache = ValueCache(-1)
        self.addCleanup(stream_object.camera_target_cache.close)
        stream_object.net_role = "solo"
        stream_object.scene_file = "scene1.json"
        stream_object._scene_path = None
        stream_object._scene_epoch = 0
        stream_object._pending_scene = None
        stream_object._scene_acked = set()
        stream_object._scene_total = 0
        stream_object._scene_deadline = None
        stream_object._scene_token = 0
        stream_object._next_object_id = 0
        stream_object._next_render_id = 0
        stream_object._object_generation = 0
        stream_object._free_render_ids = deque()
        stream_object._render_generations = {}
        stream_object._triggers = {}
        stream_object._trigger_contacts = {}
        stream_object._last_trigger_tick = None
        stream_object.worker_queues = []
        stream_object.worker_ready = []
        stream_object._script_complexity_cache = {}
        return stream_object, visual, identity, responses, renders

    def register(self, stream_object, responses, data, request_id):
        game_object = GameObject(data, deps={
            "visual_cache": stream_object.visual_cache,
            "id_cache": stream_object.id_cache,
            "objects_cache": {},
            "lock": stream_object.object_lock,
        })
        stream_object._Stream__register({
            "id": game_object._id,
            "request_id": request_id,
            "obj": game_object._GameObject__cache_record(),
            "script_data": game_object.dict_data,
        })
        return game_object, responses.items[-1][request_id]

    @staticmethod
    def wall(name, class_name="Wall"):
        return {
            "object_type": "static_object",
            "id": {"name": name, "class": class_name},
            "visual": {
                "sprite": "None", "position": [0, 0], "scale": 1,
                "rotation": 0, "alpha": 1, "layer": 2,
            },
        }

    def write_scene(self, objects):
        handle = tempfile.NamedTemporaryFile(
            mode="w", suffix=".json", delete=False, encoding="utf-8"
        )
        with handle:
            json.dump(objects, handle)
        self.addCleanup(os.unlink, handle.name)
        return handle.name

    @staticmethod
    def registered_names(stream_object):
        names = []
        for object_key, record in stream_object.objects_cache.items():
            if not stream_object._Stream__is_object_record(object_key, record):
                continue
            identity = record.get("dict_data", {}).get("_identity") or {}
            names.append(identity.get("name"))
        return names

    def test_clear_all_objects_empties_registry_and_renderer(self):
        stream_object, _, _, responses, renders = self.make_stream()
        self.register(stream_object, responses, self.wall("a"), "a")
        self.register(stream_object, responses, self.wall("b"), "b")
        stream_object._Stream__remember_trigger(
            99, "zone", 1, {"name": "zone"},
            {"polygon": [[-1, -1], [1, -1], [1, 1], [-1, 1]]},
        )
        self.assertTrue(stream_object._triggers)

        removed = stream_object._Stream__clear_all_objects()

        self.assertEqual(removed, 2)
        self.assertEqual(self.registered_names(stream_object), [])
        self.assertEqual(stream_object.objects_cache, {})
        self.assertEqual(stream_object._triggers, {})
        self.assertEqual(stream_object._trigger_contacts, {})
        self.assertEqual(renders.messages[-1], {"command": "clear"})
        self.assertEqual(sorted(stream_object._free_render_ids), [0, 1])

    def test_scene_reset_reloads_original_scene(self):
        stream_object, _, _, responses, renders = self.make_stream()
        old, _ = self.register(stream_object, responses, self.wall("old"), "old")
        path = self.write_scene([self.wall("new")])
        stream_object._scene_path = path
        renders.messages.clear()
        stream_object.main_in_stream.messages.clear()

        stream_object._Stream__scene_command({
            "request_id": "reset",
            "action": "reset",
        })

        payload = responses.items[-1]["reset"]
        self.assertNotIn("error", payload)
        self.assertEqual(payload["action"], "reset")
        self.assertEqual(payload["objects"], 1)
        self.assertEqual(payload["epoch"], 1)
        self.assertNotIn(old._id, stream_object.objects_cache)
        self.assertEqual(self.registered_names(stream_object), ["new"])

        # Команды render из main_in_stream приходят после clear. Прогоняем
        # их вручную, как это сделал бы поток очереди Stream.
        for message in list(stream_object.main_in_stream.messages):
            if message.get("command") == "render":
                stream_object._Stream__render(message)
        commands = [message.get("command") for message in renders.messages]
        self.assertIn("clear", commands)
        self.assertLess(commands.index("clear"), commands.index("add"))

    def test_scene_load_switches_to_another_file(self):
        stream_object, _, _, responses, _renders = self.make_stream()
        self.register(stream_object, responses, self.wall("old"), "old")
        source = self.write_scene([self.wall("first"), self.wall("second")])
        stream_object._scene_path = source
        target = self.write_scene([self.wall("target")])

        stream_object._Stream__scene_command({
            "request_id": "load",
            "action": "load",
            "path": target,
        })

        payload = responses.items[-1]["load"]
        self.assertNotIn("error", payload)
        self.assertEqual(payload["action"], "load")
        self.assertEqual(payload["scene"], target)
        self.assertEqual(self.registered_names(stream_object), ["target"])
        self.assertEqual(stream_object._scene_path, Path(target))

    def test_scene_load_expands_prefabs(self):
        stream_object, _, _, _responses, _renders = self.make_stream()
        prefab = tempfile.NamedTemporaryFile(
            mode="w", suffix=".json", delete=False, encoding="utf-8"
        )
        with prefab:
            json.dump({
                "object_type": "static_object",
                "visual": {
                    "sprite": "crate.png",
                    "position": [0, 0],
                    "scale": 1,
                    "rotation": 0,
                    "alpha": 1,
                },
            }, prefab)
        self.addCleanup(os.unlink, prefab.name)
        path = self.write_scene([{
            "prefab": prefab.name,
            "id": {"name": "crate", "class": "Crate"},
            "visual": {"position": [4, 5]},
        }])

        objects = stream_object._Stream__read_scene_objects(path)

        self.assertEqual(len(objects), 1)
        self.assertEqual(objects[0].dict_data["id"]["name"], "crate")
        self.assertEqual(objects[0].dict_data["visual"]["position"], [4, 5])
        self.assertEqual(objects[0].dict_data["visual"]["sprite"], "crate.png")

    def test_bad_scene_path_keeps_current_scene(self):
        stream_object, _, _, responses, _renders = self.make_stream()
        old, _ = self.register(stream_object, responses, self.wall("old"), "old")

        stream_object._Stream__scene_command({
            "request_id": "bad",
            "action": "load",
            "path": "definitely_missing_scene.json",
        })

        payload = responses.items[-1]["bad"]
        self.assertIn("error", payload)
        self.assertIn(old._id, stream_object.objects_cache)
        self.assertEqual(stream_object._scene_epoch, 0)

    def test_scene_switch_waits_for_worker_shutdown(self):
        stream_object, _, _, responses, _renders = self.make_stream()
        old, _ = self.register(stream_object, responses, self.wall("old"), "old")
        path = self.write_scene([self.wall("new")])
        worker_queue = queue.Queue()
        stream_object.worker_queues = [worker_queue]
        stream_object.worker_ready = [True]

        objects = stream_object._Stream__read_scene_objects(path)
        stream_object._Stream__begin_scene_switch(
            path, objects, {"request_id": "switch", "action": "load"}
        )

        command = worker_queue.get_nowait()
        self.assertEqual(command["command"], "shutdown_all")
        self.assertEqual(command["proc_id"], 0)
        self.assertIsNotNone(stream_object._pending_scene)
        # До подтверждения остановки старая сцена не тронута.
        self.assertIn(old._id, stream_object.objects_cache)

        stream_object._Stream__scene_ready({
            "token": command["token"], "worker_id": 0,
        })

        self.assertIsNone(stream_object._pending_scene)
        payload = responses.items[-1]["switch"]
        self.assertNotIn("error", payload)
        self.assertEqual(self.registered_names(stream_object), ["new"])

    def test_remote_scene_switch_updates_owner_and_notifies_workers(self):
        stream_object, _, _, responses, _renders = self.make_stream()
        stream_object.net_role = "client"
        stream_object._net_owner_render_id = 5
        worker_queue = queue.Queue()
        stream_object.worker_queues = [worker_queue]
        stream_object.worker_ready = [True]
        stream_object._scene_path = Path(self.write_scene([]))

        stream_object._Stream__scene_command({
            "request_id": "owner",
            "action": "reset",
            "remote": True,
            "owner_render_id": 42,
        })

        shutdown = worker_queue.get_nowait()
        self.assertEqual(shutdown["command"], "shutdown_all")
        self.assertEqual(stream_object._net_owner_render_id, 42)

        stream_object._Stream__scene_ready({
            "token": shutdown["token"], "worker_id": 0,
        })

        payload = responses.items[-1]["owner"]
        self.assertNotIn("error", payload)
        self.assertEqual(
            worker_queue.get_nowait(),
            {
                "proc_id": 0,
                "command": "set_net_owner",
                "owner_render_id": 42,
            },
        )

    def test_client_switch_requires_remote_flag(self):
        stream_object, _, _, responses, _renders = self.make_stream()
        stream_object.net_role = "client"
        stream_object._scene_path = Path(self.write_scene([]))

        stream_object._Stream__scene_command({
            "request_id": "net", "action": "reset",
        })
        payload = responses.items[-1]["net"]
        self.assertIn("error", payload)
        self.assertIn("сервер", payload["error"])

        # Рендерер перечитывает сцену по уведомлению сервера — это внутренний
        # путь, а не пользовательская команда.
        stream_object._Stream__scene_command({
            "request_id": "remote", "action": "reset", "remote": True,
        })
        payload = responses.items[-1]["remote"]
        self.assertNotIn("error", payload)
        self.assertEqual(payload["epoch"], 1)

    def test_server_role_scene_switch_allowed(self):
        stream_object, _, _, responses, _renders = self.make_stream()
        stream_object.net_role = "server"
        path = self.write_scene([self.wall("new")])
        stream_object._scene_path = Path(path)

        stream_object._Stream__scene_command({
            "request_id": "server", "action": "reset",
        })

        payload = responses.items[-1]["server"]
        self.assertNotIn("error", payload)
        self.assertEqual(self.registered_names(stream_object), ["new"])

    def test_status_reports_scene_and_object_count(self):
        stream_object, _, _, responses, _renders = self.make_stream()
        self.register(stream_object, responses, self.wall("a"), "a")
        stream_object._scene_path = Path("access/scenes/scene1.json")

        stream_object._Stream__scene_command({
            "request_id": "status", "action": "status",
        })

        payload = responses.items[-1]["status"]
        self.assertEqual(payload["objects"], 1)
        self.assertEqual(payload["epoch"], 0)
        self.assertEqual(payload["mode"], "solo")
        self.assertFalse(payload["pending"])
        self.assertIn("scene1.json", payload["scene"])

    def test_pending_switch_rejects_stale_registrations(self):
        stream_object, _, _, responses, _renders = self.make_stream()
        stream_object._pending_scene = {
            "token": 1,
            "path": Path("scene.json"),
            "objects": [],
            "data": {"request_id": "switch"},
            "action": "load",
        }

        consumed = stream_object._Stream__handle_pending_scene_message({
            "command": "register",
            "request_id": "late",
            "id": "late",
            "obj": {"dict_data": {}},
        })

        self.assertTrue(consumed)
        payload = responses.items[-1]["late"]
        self.assertIn("error", payload)
        self.assertNotIn("late", stream_object.objects_cache)

    def test_scene_ready_ignores_wrong_token_and_duplicates(self):
        stream_object, _, _, responses, _renders = self.make_stream()
        path = self.write_scene([self.wall("new")])
        worker_queue = queue.Queue()
        stream_object.worker_queues = [worker_queue]
        stream_object.worker_ready = [True]
        objects = stream_object._Stream__read_scene_objects(path)
        stream_object._Stream__begin_scene_switch(
            path, objects, {"request_id": "switch", "action": "load"}
        )
        token = stream_object._pending_scene["token"]

        stream_object._Stream__scene_ready({
            "token": token + 999, "worker_id": 0,
        })
        self.assertIsNotNone(stream_object._pending_scene)

        stream_object._Stream__scene_ready({"token": token, "worker_id": 0})
        self.assertIsNone(stream_object._pending_scene)
        stream_object._Stream__scene_ready({"token": token, "worker_id": 0})
        self.assertIsNone(stream_object._pending_scene)

    def test_scene_timeout_finalizes_without_ack(self):
        stream_object, _, _, responses, _renders = self.make_stream()
        self.register(stream_object, responses, self.wall("old"), "old")
        path = self.write_scene([self.wall("new")])
        objects = stream_object._Stream__read_scene_objects(path)
        stream_object._pending_scene = {
            "token": 5,
            "path": Path(path),
            "objects": objects,
            "data": {"request_id": "timeout", "action": "load"},
            "action": "load",
        }
        stream_object._scene_total = 1
        stream_object._scene_acked = set()
        stream_object._scene_deadline = time.monotonic() - 1.0

        stream_object._Stream__poll_scene_timeout()

        self.assertIsNone(stream_object._pending_scene)
        self.assertEqual(self.registered_names(stream_object), ["new"])
        self.assertNotIn("error", responses.items[-1]["timeout"])

    def test_invalid_json_keeps_current_scene(self):
        stream_object, _, _, responses, _renders = self.make_stream()
        old, _ = self.register(stream_object, responses, self.wall("old"), "old")
        handle = tempfile.NamedTemporaryFile(
            mode="w", suffix=".json", delete=False, encoding="utf-8"
        )
        with handle:
            handle.write("{not valid json")
        self.addCleanup(os.unlink, handle.name)

        stream_object._Stream__scene_command({
            "request_id": "broken",
            "action": "load",
            "path": handle.name,
        })

        payload = responses.items[-1]["broken"]
        self.assertIn("error", payload)
        self.assertIn(old._id, stream_object.objects_cache)


class SceneConsoleTests(unittest.TestCase):
    def test_usage_is_printed_without_command(self):
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            console._scene_command([], None, None)
        self.assertIn("scene reset", buffer.getvalue())
        self.assertIn("scene load", buffer.getvalue())

    def test_status_prints_scene_summary(self):
        out = queue.Queue()

        class Responder:
            def put(self, message):
                out.put({message["request_id"]: {
                    "scene": "a.json", "objects": 3, "epoch": 2,
                    "mode": "solo", "pending": False,
                }})

        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            console._scene_command(["status"], Responder(), out)

        text = buffer.getvalue()
        self.assertIn("a.json", text)
        self.assertIn("объектов: 3", text)
        self.assertIn("поколение: 2", text)

    def test_load_without_path_prints_usage(self):
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            console._scene_command(["load"], None, None)
        self.assertIn("scene load", buffer.getvalue())

    def test_net_client_forwards_switch_to_server(self):
        class FakeClient:
            def __init__(self):
                self.sent = []

            def send_command(self, name, payload=None):
                self.sent.append((name, payload))
                return True

        client = FakeClient()
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            console._scene_command(["reset"], None, None, client)
        self.assertEqual(client.sent, [("engine.scene", {"action": "reset"})])
        self.assertIn("серверу", buffer.getvalue())

        with contextlib.redirect_stdout(buffer):
            console._scene_command(
                ["load", "access/scenes/next.json"], None, None, client
            )
        self.assertEqual(client.sent[-1], (
            "engine.scene",
            {"action": "load", "path": "access/scenes/next.json"},
        ))


class ScripterRunnerSceneTests(unittest.TestCase):
    @staticmethod
    def make_runner():
        runner = scripter_runner.scripter_runner.__new__(
            scripter_runner.scripter_runner
        )
        runner.id = 0
        runner._scripts = {}
        runner._script_modules = {}
        runner.main_in_stream = FakeRequestQueue(FakeResponseQueue())
        runner.lock = threading.Lock()
        runner.proccess_status_info = [0]
        runner.core_time = types.SimpleNamespace(get=lambda: 0.0)
        return runner

    def test_trigger_events_reach_trigger_and_target_scripts(self):
        runner = self.make_runner()
        received = []

        class FakeScript:
            def __init__(self, render_id):
                self.GameObject = types.SimpleNamespace(
                    _render_id=render_id
                )

            def dispatch_trigger_event(self, data):
                received.append((self.GameObject._render_id, data["type"]))

        runner._scripts = {
            "trigger": (FakeScript(10), 0, "zone.py"),
            "target": (FakeScript(20), 0, "player.py"),
            "other": (FakeScript(30), 0, "other.py"),
        }
        event = {
            "type": "enter",
            "trigger": {"render_id": 10},
            "object": {"render_id": 20},
        }

        runner._scripter_runner__dispatch_trigger_events([event])

        self.assertEqual(received, [(10, "enter"), (20, "enter")])

    def test_trigger_events_without_render_ids_are_ignored(self):
        runner = self.make_runner()
        received = []

        class FakeScript:
            GameObject = types.SimpleNamespace(_render_id=10)

            def dispatch_trigger_event(self, data):
                received.append(data)

        runner._scripts = {"trigger": (FakeScript(), 0, "zone.py")}

        runner._scripter_runner__dispatch_trigger_events([
            {"type": "enter", "trigger": {}, "object": {}},
        ])

        self.assertEqual(received, [])

    def test_shutdown_all_acks_scene_token(self):
        runner = self.make_runner()
        runner._script_modules["cached"] = object()

        runner._scripter_runner__handle_worker_message({
            "proc_id": 0, "command": "shutdown_all", "token": 7,
        })

        ack = runner.main_in_stream.messages[-1]
        self.assertEqual(ack["command"], "scene_ready")
        self.assertEqual(ack["token"], 7)
        self.assertEqual(ack["worker_id"], 0)
        self.assertEqual(runner._script_modules, {})

    def test_net_scene_reset_recreates_input_sources(self):
        from net.simulation import ServerSimulation

        runner = self.make_runner()
        runner._net_repeat_ticks = 4
        runner.net = ServerSimulation(repeat_ticks=4)
        runner.net.join(1, 10)
        runner.net.join(2, 20)

        runner._scripter_runner__handle_worker_message({
            "proc_id": 0, "command": "net_scene_reset",
        })

        self.assertIsInstance(runner.net, ServerSimulation)
        self.assertEqual(runner.net.repeat_ticks, 4)
        self.assertEqual(runner.net.sources, {})
        self.assertEqual(runner.net.bindings, {})

    def test_shutdown_all_stops_scripts(self):
        runner = self.make_runner()
        stopped = []

        class FakeScript:
            def shutdown(self):
                stopped.append(True)

        runner._scripts = {1: (FakeScript(), 0, "a.py")}

        runner._scripter_runner__handle_worker_message({
            "proc_id": 0, "command": "shutdown_all", "token": 3,
        })

        self.assertEqual(stopped, [True])
        self.assertEqual(runner._scripts, {})


class IdentityIndexTests(CacheTestCase):
    """Локальные индексы идентичности и поиск по реестру Stream."""

    def make_stream(self):
        stream_object = Stream.__new__(Stream)
        stream_object.objects_cache = {}
        return stream_object

    def test_identity_buckets_track_add_and_remove(self):
        stream_object = self.make_stream()
        class_key = (Stream.INDEX_PREFIX, "class", "Unit")
        type_key = (Stream.INDEX_PREFIX, "type", "dynamic_object")
        name_key = (Stream.INDEX_PREFIX, "name", "hero")

        for index in range(3):
            stream_object._Stream__add_index_value(
                class_key, f"unit_{index}"
            )
            stream_object._Stream__add_index_value(
                type_key, f"unit_{index}"
            )
        stream_object._Stream__add_index_value(name_key, "solo")

        self.assertEqual(
            stream_object.objects_cache[class_key],
            ["unit_0", "unit_1", "unit_2"],
        )
        self.assertEqual(
            stream_object.objects_cache[type_key],
            ["unit_0", "unit_1", "unit_2"],
        )
        self.assertEqual(stream_object.objects_cache[name_key], ["solo"])

        # Повторное добавление не дублирует id.
        stream_object._Stream__add_index_value(class_key, "unit_1")
        self.assertEqual(len(stream_object.objects_cache[class_key]), 3)

        stream_object._Stream__remove_index_value(class_key, "unit_0")
        stream_object._Stream__remove_index_value(name_key, "solo")
        self.assertEqual(
            stream_object.objects_cache[class_key], ["unit_1", "unit_2"]
        )
        self.assertNotIn(name_key, stream_object.objects_cache)

        for object_id in ("unit_1", "unit_2"):
            stream_object._Stream__remove_index_value(class_key, object_id)
        self.assertNotIn(class_key, stream_object.objects_cache)

    def test_find_object_uses_identity_bucket(self):
        visual, identity = self.make_caches()
        identity.set_many(0, {
            "name": "hero", "class": "Unit", "type": "dynamic_object",
            "id": "a", "generation": 1,
        })
        visual.set_many(0, {
            "sprite": "None", "x": 0.0, "y": 0.0, "scale": 1.0,
            "rotation": 0.0, "alpha": 1.0, "layer": 0.0,
        })
        objects_cache = {
            (Stream.INDEX_PREFIX, "class", "Unit"): ["a"],
            "a": {
                "_object_id": 0,
                "_render_id": 0,
                "_generation": 1,
                "dict_data": {
                    "object_type": "dynamic_object",
                    "_components": ["id", "visual"],
                    "_identity": {
                        "name": "hero", "class": "Unit",
                        "type": "dynamic_object",
                    },
                },
            },
        }
        probe = script.__new__(script)
        probe.__dict__["_script__objects_cache"] = objects_cache
        probe.__dict__["_script__id_cache"] = identity
        probe.__dict__["_script__visual_cache"] = visual
        probe.__dict__["_script__dependencies"] = {
            "objects_cache": objects_cache,
            "lock": threading.Lock(),
            "visual_cache": visual,
            "id_cache": identity,
        }

        found = script.find_object(probe, "class", "Unit")
        self.assertIsNotNone(found)
        self.assertEqual(found._object_id, 0)

    def test_find_object_layer_scans_registry(self):
        visual, identity = self.make_caches()
        visual.set_many(0, {"layer": 2.0})
        identity.set_many(0, {
            "name": "wall", "class": "Wall",
            "type": "static_object", "id": "wall", "generation": 1,
        })
        objects_cache = {
            "wall": {
                "_object_id": 0,
                "_render_id": 0,
                "_generation": 1,
                "dict_data": {
                    "object_type": "static_object",
                    "_components": ["id", "visual"],
                    "_identity": {"name": "wall", "class": "Wall"},
                },
            },
        }
        probe = script.__new__(script)
        probe.__dict__["_script__objects_cache"] = objects_cache
        probe.__dict__["_script__id_cache"] = identity
        probe.__dict__["_script__visual_cache"] = visual
        probe.__dict__["_script__dependencies"] = {
            "objects_cache": objects_cache,
            "lock": threading.Lock(),
            "visual_cache": visual,
            "id_cache": identity,
        }

        self.assertIsNone(script.find_object(probe, "layer", 5.0))
        found = script.find_object(probe, "layer", 2.0)
        self.assertIsNotNone(found)
        self.assertEqual(found._id, "wall")


class StreamSceneRegistrationTests(CacheTestCase):
    """Сцена регистрируется в локальном реестре Stream без обмена по очереди."""

    class RecordingRequests:
        """Запоминает команды и число уже зарегистрированных объектов."""

        def __init__(self, objects_cache):
            self.objects_cache = objects_cache
            self.messages = []
            self.registered_counts = []

        def put(self, message):
            self.messages.append(message)
            self.registered_counts.append(
                (message.get("command"), self.registered_count())
            )

        def registered_count(self):
            """Число объектов сцены в реестре, без служебных индексных ключей.

            Реестр содержит не только записи объектов, но и tuple-ключи
            ``__engine_index__`` для поиска по идентичности. Считаем только
            записи-словари с ``_render_id``.
            """

            return sum(
                1
                for value in self.objects_cache.values()
                if isinstance(value, dict) and "_render_id" in value
            )

    def make_stream(self):
        visual, identity = self.make_caches()
        requests = self.RecordingRequests({})
        responses = FakeResponseQueue()
        stream_object = Stream.__new__(Stream)
        stream_object.main_in_stream = requests
        stream_object.main_out_stream = responses
        stream_object.render_in_stream = FakeRequestQueue(responses)
        stream_object.console_out_stream = FakeResponseQueue()
        stream_object.object_lock = threading.Lock()
        stream_object.objects_cache = requests.objects_cache
        stream_object.visual_cache = visual
        stream_object.id_cache = identity
        stream_object.engine_state = FakeEngineState()
        stream_object.camera_target_cache = ValueCache(-1)
        self.addCleanup(stream_object.camera_target_cache.close)
        stream_object._next_object_id = 0
        stream_object._next_render_id = 0
        stream_object._free_render_ids = deque()
        stream_object._render_generations = {}
        return stream_object, visual, identity, requests

    def make_object(self, stream_object, name, class_name="Wall"):
        return GameObject({
            "object_type": "static_object",
            "id": {"name": name, "class": class_name},
            "visual": {
                "sprite": "None", "position": [0, 0], "scale": 1,
                "rotation": 0, "alpha": 1, "layer": 0,
            },
        }, deps={
            "main_in_stream": stream_object.main_in_stream,
            "main_out_stream": stream_object.main_out_stream,
            "objects_cache": stream_object.objects_cache,
            "lock": stream_object.object_lock,
            "visual_cache": stream_object.visual_cache,
            "id_cache": stream_object.id_cache,
        })

    def test_scene_objects_register_without_queue_round_trip(self):
        stream_object, _visual, identity, requests = self.make_stream()
        objects = [
            self.make_object(stream_object, "first"),
            self.make_object(stream_object, "second"),
        ]

        stream_object._Stream__register_scene_objects(objects)

        commands = [message["command"] for message in requests.messages]
        self.assertNotIn("register_many", commands)
        self.assertNotIn("register", commands)
        self.assertEqual(commands.count("render"), 2)
        self.assertEqual([obj._object_id for obj in objects], [0, 1])
        self.assertEqual([obj._render_id for obj in objects], [0, 1])
        self.assertEqual(identity.get(0, "name"), "first")
        self.assertEqual(identity.get(1, "name"), "second")
        self.assertIn(objects[0]._id, stream_object.objects_cache)
        self.assertIn(objects[1]._id, stream_object.objects_cache)

        # Скрипты и рендер публикуются только после регистрации всех
        # объектов сцены: камера не должна стартовать раньше остальных.
        published = [
            count for command, count in requests.registered_counts
            if command in {"render", "add_script"}
        ]
        self.assertTrue(published)
        self.assertTrue(all(count == 2 for count in published))

    def test_duplicate_scene_object_is_rejected(self):
        stream_object, _visual, _identity, _requests = self.make_stream()
        objects = [self.make_object(stream_object, "wall")]
        stream_object._Stream__register_scene_objects(objects)

        with self.assertRaises(ValueError):
            stream_object._Stream__register_scene_objects(objects)


class StreamResponseRoutingTests(unittest.TestCase):
    """Чужие ответы Stream возвращаются в общий кэш по request_id."""

    def test_foreign_response_is_stashed_and_returned(self):
        cache = {}
        lock = threading.Lock()

        stash_stream_responses(
            cache, lock, {"other": {"objects": 5}, "mine": {"objects": 1}}
        )
        self.assertIn((REGISTRATION_STASH_PREFIX, "other"), cache)
        self.assertIn((REGISTRATION_STASH_PREFIX, "mine"), cache)

        self.assertEqual(
            take_stashed_stream_response(cache, lock, "other"),
            {"objects": 5},
        )
        self.assertIsNone(
            take_stashed_stream_response(cache, lock, "other")
        )

    def test_non_dict_and_missing_cache_are_ignored(self):
        stash_stream_responses(None, None, {"other": 1})
        cache = {}
        stash_stream_responses(cache, None, "not-a-dict")
        self.assertEqual(cache, {})


class StreamQueryClientTests(CacheTestCase):
    """Клиентские обёртки ходят в Stream командами, а не в общий реестр."""

    def test_find_object_uses_stream_command(self):
        visual, identity = self.make_caches()
        responses = queue.Queue()
        requests = []
        source = {
            "object_type": "dynamic_object",
            "_id": "object-id",
            "object_id": 3,
            "render_id": 0,
            "_generation": 1,
            "id": {"name": "hero", "class": "Unit", "type": "dynamic_object"},
            "visual": {
                "sprite": "None", "position": [10.0, 20.0], "scale": 1,
                "rotation": 0, "alpha": 1, "layer": 0,
            },
        }

        class InStream:
            def put(self, message):
                requests.append(message)
                responses.put({
                    message["request_id"]: {"source": source},
                })

        class Waiter:
            def _wait_stream_response(
                self, request_id, description, legacy_key=None
            ):
                return responses.get(timeout=1.0)[request_id]

        probe = script.__new__(script)
        probe.GameObject = Waiter()
        probe.__dict__.update({
            "_script__find_object_via_stream": True,
            "_script__main_in_stream": InStream(),
            "_script__stream_request_id": 0,
            "_script__dependencies": {
                "objects_cache": {},
                "lock": threading.Lock(),
                "visual_cache": visual,
                "id_cache": identity,
            },
        })

        found = script.find_object(probe, "class", "Unit")

        self.assertIsNotNone(found)
        self.assertEqual(found._id, "object-id")
        self.assertEqual(found._object_id, 3)
        self.assertEqual(found._generation, 1)
        self.assertEqual(requests[0]["command"], "find_object")
        self.assertEqual(requests[0]["field"], "class")
        self.assertEqual(requests[0]["value"], "Unit")

    def test_camera_targets_use_stream_and_generation(self):
        visual, identity = self.make_caches()
        visual.set_many(0, {"x": 10.0, "y": 20.0})
        identity.set(0, "generation", 1)
        target_cache = ValueCache(-1)
        scale_cache = ValueCache(1.0)
        self.addCleanup(target_cache.close)
        self.addCleanup(scale_cache.close)
        commands = []

        def request(command, payload):
            commands.append(command)
            return {
                "targets": [{
                    "name": "alpha", "render_id": 0, "generation": 1,
                }],
            }

        owner = types.SimpleNamespace()
        owner.__dict__["_script__id_cache"] = identity
        owner.__dict__["_script__objects_cache"] = {}
        owner.__dict__["_script__visual_cache"] = visual
        owner.__dict__["_script__rawTick"] = None
        owner.__dict__["_simulation_tick"] = 0

        camera = _Camera(owner, target_cache, scale_cache, request)

        self.assertIn("camera_targets", commands)
        self.assertEqual(camera.targets, {"alpha": 0})
        self.assertEqual(camera.target_id, 0)
        self.assertEqual((camera.position_x, camera.position_y), (10.0, 20.0))

        identity.set(0, "generation", 0)
        self.assertFalse(camera._is_valid_target(0))


class FindObjectComponentTests(CacheTestCase):
    def test_find_object_preserves_top_level_component(self):
        visual, identity = self.make_caches()
        identity.set_many(0, {
            "name": "tilt_trigger",
            "class": "TiltTrigger",
            "type": "static_object",
            "id": "object-id",
        })
        visual.set_many(0, {
            "sprite": "None",
            "x": 10.0,
            "y": 20.0,
            "scale": 1.0,
            "rotation": 0.0,
            "alpha": 1.0,
            "layer": 0.0,
        })
        objects_cache = {
            ("__engine_index__", "name", "tilt_trigger"): ["object-id"],
            "object-id": {
                "_object_id": 7,
                "_render_id": 0,
                "_generation": 3,
                "dict_data": {
                    "object_type": "static_object",
                    "_components": ["id", "visual", "rotate_on_click"],
                    "rotate_on_click": {"degrees": 90},
                },
            },
        }
        deps = {
            "objects_cache": objects_cache,
            "lock": threading.Lock(),
            "visual_cache": visual,
            "id_cache": identity,
        }

        probe = script.__new__(script)
        probe.__dict__["_script__objects_cache"] = objects_cache
        probe.__dict__["_script__id_cache"] = identity
        probe.__dict__["_script__visual_cache"] = visual
        probe.__dict__["_script__dependencies"] = deps

        found = script.find_object(probe, "name", "tilt_trigger")
        self.assertIsNotNone(found)
        self.assertEqual(found._object_id, 7)
        self.assertEqual(found._generation, 3)
        self.assertEqual(found.component_specs, [{
            "name": "rotate_on_click",
            "path": "access/components/rotate_on_click.py",
            "properties": {"degrees": 90},
        }])


class StopLifecycleTests(unittest.TestCase):
    class DetachableCache:
        def __init__(self):
            self.detached = False

        def detach(self):
            self.detached = True

    class Probe(script):
        stopped = 0

        def stop(self):
            type(self).stopped += 1

    def test_shutdown_calls_stop_once_and_detaches(self):
        probe = self.Probe.__new__(self.Probe)
        cache = self.DetachableCache()
        probe.__dict__["_script__rawTime"] = cache
        probe.__dict__["_script__camera_target_cache"] = self.DetachableCache()
        probe.__dict__["_script__camera_scale_cache"] = self.DetachableCache()
        probe.__dict__["_script__visual_cache"] = self.DetachableCache()
        probe.__dict__["_script__id_cache"] = self.DetachableCache()

        getattr(probe, "_script__shutdown")()
        getattr(probe, "_script__shutdown")()

        self.assertEqual(self.Probe.stopped, 1)
        self.assertTrue(cache.detached)


class ScriptStepTests(unittest.TestCase):
    """Пошаговое выполнение скриптов без отдельного потока на каждый скрипт."""

    class Probe(script):
        def update(self):
            self.updates.append(
                (self.GlobalTime, self.__dict__["_simulation_tick"],
                 threading.get_ident())
            )

        def fixed_update(self):
            self.fixed.append(
                (self.GlobalTime, self.__dict__["_simulation_tick"],
                 threading.get_ident())
            )

        def start(self):
            self.started += 1

        def stop(self):
            self.stopped += 1

    class GenerationCache:
        def __init__(self, generation):
            self.values = {0: generation}

        def get(self, render_id, field):
            if field != "generation":
                raise KeyError(field)
            return self.values.get(render_id, 0)

    def make_probe(self, engine_state=None, id_cache=None,
                   object_id="obj", generation=1, last_fixed_tick=None):
        state = engine_state if engine_state is not None else FakeEngineState()
        probe = self.Probe.__new__(self.Probe)
        probe.updates = []
        probe.fixed = []
        probe.started = 0
        probe.stopped = 0
        probe.GlobalTime = 0.0
        probe.GameObject = types.SimpleNamespace(
            _id=object_id, _render_id=0, _generation=generation
        )
        probe.__dict__.update({
            "_script__engine_state": state,
            "_script__objects_cache": {},
            "_script__id_cache": (
                id_cache if id_cache is not None
                else self.GenerationCache(generation)
            ),
            "_script__dependencies": {},
            "_script__last_object_generation": state.values[
                "object_generation"
            ],
            "_script__last_keyboard_sequence": state.values[
                "keyboard_sequence"
            ],
            "_script__last_input_sequence": None,
            "_script__motion_cache": None,
            "_script__script_started": False,
            "_script__wants_keyboard_events": False,
            "_script__wants_mouse_actions": False,
            "_script__wants_mouse_motion": False,
            "_script__last_fixed_tick": (
                last_fixed_tick if last_fixed_tick is not None
                else int(state.values["tick"])
            ),
        })
        probe.GlobalTime = state.values["time"]
        return probe

    def test_step_runs_update_and_catches_up_fixed_ticks(self):
        state = FakeEngineState(time=1.5, tick=2)
        probe = self.make_probe(state, last_fixed_tick=0)

        self.assertTrue(probe.step())
        self.assertEqual([entry[1] for entry in probe.updates], [2])
        self.assertEqual([entry[1] for entry in probe.fixed], [1, 2])
        self.assertEqual(probe.fixed[-1][0], 2 * FIXED_DT)
        self.assertEqual(probe.GlobalTime, 2 * FIXED_DT)

        # Повторный шаг без нового tick не должен повторять фиксированное
        # обновление и не должен заново вызывать update поверх старого времени.
        self.assertTrue(probe.step())
        self.assertEqual(len(probe.fixed), 2)

    def test_strict_tick_runs_exactly_one_fixed_update(self):
        state = FakeEngineState(time=0.2, tick=2)
        probe = self.make_probe(state, last_fixed_tick=0)
        probe.set_strict_tick()

        self.assertTrue(probe.step())
        self.assertEqual([entry[1] for entry in probe.fixed], [2])

        # Тот же тик повторно не моделируется.
        self.assertTrue(probe.step())
        self.assertEqual([entry[1] for entry in probe.fixed], [2])

        # Пропущенные тики не догоняются: один проход — один fixed_update.
        state.values["tick"] = 7
        state.values["time"] = 0.7
        self.assertTrue(probe.step())
        self.assertEqual([entry[1] for entry in probe.fixed], [2, 7])

    def test_bound_input_overrides_keys_and_dispatches_events(self):
        from net.input_source import InputSnapshot

        state = FakeEngineState(time=0.1, tick=1)
        probe = self.make_probe(state, last_fixed_tick=0)
        probe.pressed_events = []
        probe.released_events = []
        probe.on_key_press = lambda event: probe.pressed_events.append(event.key)
        probe.on_key_release = lambda event: probe.released_events.append(event.key)
        probe.__dict__["_script__wants_keyboard_events"] = True
        snapshot = InputSnapshot(
            tick=1,
            pressed=frozenset({"W", "D"}),
            pressed_down=frozenset({"W"}),
            pressed_up=frozenset({"A"}),
        )
        probe.__dict__["_script__input_source"] = types.SimpleNamespace(
            current=snapshot
        )

        self.assertTrue(probe.step())
        self.assertEqual(probe.get_pressed_keys(), frozenset({"W", "D"}))
        self.assertTrue(probe.is_pressed("w"))
        self.assertFalse(probe.is_pressed("A"))
        self.assertEqual(probe.pressed_events, ["W"])
        self.assertEqual(probe.released_events, ["A"])

    def test_bind_input_switches_keyboard_and_mouse(self):
        from net.input_source import InputSnapshot

        class FakeDevice:
            def __init__(self):
                self.bound = None

            def set_input_source(self, source):
                self.bound = source

        probe = self.make_probe()
        probe.Mouse = FakeDevice()
        probe.Keyboard = FakeDevice()
        source = types.SimpleNamespace(
            current=InputSnapshot(pressed=frozenset({"SPACE"}))
        )

        probe.bind_input(source)

        self.assertIs(probe.Mouse.bound, source)
        self.assertIs(probe.Keyboard.bound, source)
        self.assertTrue(probe.is_pressed("space"))
        self.assertEqual(probe.get_pressed_keys(), frozenset({"SPACE"}))

        probe.bind_input(None)
        self.assertIsNone(probe.Mouse.bound)
        self.assertIsNone(probe.Keyboard.bound)

    def test_step_stops_when_object_is_removed_or_slot_is_reused(self):
        state = FakeEngineState(object_generation=0)
        generation_cache = self.GenerationCache(1)
        probe = self.make_probe(state, generation_cache)
        probe.__dict__["_script__last_object_generation"] = None

        self.assertTrue(probe.step())
        self.assertEqual(len(probe.updates), 1)

        # Объект удалён: поколение слота сброшено, следующий шаг должен
        # завершить цикл скрипта.
        generation_cache.values[0] = 0
        state.values["object_generation"] = 1
        self.assertFalse(probe.step())
        self.assertEqual(len(probe.updates), 1)

        # Слот переиспользован объектом нового поколения: старый скрипт
        # не должен продолжать работу с чужими данными.
        generation_cache.values[0] = 2
        state.values["object_generation"] = 2
        stale = self.make_probe(state, generation_cache)
        stale.__dict__["_script__last_object_generation"] = None
        self.assertFalse(stale.step())
        self.assertEqual(stale.updates, [])

    def test_start_and_stop_run_once_per_script(self):
        probe = self.make_probe()

        probe._script__activate()
        probe._script__activate()
        self.assertEqual(probe.started, 1)

        self.assertTrue(probe.step())
        self.assertEqual(probe.started, 1)

        probe.shutdown()
        probe.shutdown()
        self.assertEqual(probe.stopped, 1)
        self.assertFalse(probe.step())
        self.assertEqual(probe.started, 1)


class CooperativeSchedulerTests(unittest.TestCase):
    """Один проход планировщика: шаги скриптов и изоляция ошибок."""

    class FakeTime:
        def get(self):
            return 0.0

    class FakeScript:
        def __init__(self, name, updates, shutdowns, fail=False):
            self.name = name
            self.updates = updates
            self.shutdowns = shutdowns
            self.fail = fail

        def step(self):
            self.updates.append((self.name, threading.get_ident()))
            if self.fail:
                raise RuntimeError(f"сбой скрипта {self.name}")
            return True

        def shutdown(self):
            self.shutdowns.append((self.name, threading.get_ident()))

    def make_runner(self, scripts=None):
        from pyengine.scripter_runner import scripter_runner as Runner

        runner = Runner.__new__(Runner)
        runner.id = 0
        runner.core_time = self.FakeTime()
        runner.worker_queue = queue.Queue()
        runner.proccess_status_info = [0]
        runner.lock = threading.Lock()
        runner._scripts = dict(scripts or {})
        runner._next_script_id = len(runner._scripts)
        runner.net = None
        runner.net_executed_tick = None
        return runner

    def test_error_in_one_script_does_not_stop_others(self):
        updates = []
        shutdowns = []
        first = self.FakeScript("first", updates, shutdowns)
        broken = self.FakeScript("broken", updates, shutdowns, fail=True)
        last = self.FakeScript("last", updates, shutdowns)
        runner = self.make_runner({
            0: (first, 0, "first.py"),
            1: (broken, 0, "broken.py"),
            2: (last, 0, "last.py"),
        })

        with contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            runner._scripter_runner__run_once()

        self.assertEqual(
            [name for name, _ in updates], ["first", "broken", "last"]
        )
        self.assertEqual([name for name, _ in shutdowns], ["broken"])
        self.assertEqual(
            {ident for _, ident in updates}, {threading.get_ident()}
        )
        self.assertNotIn(1, runner._scripts)

        with contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            runner._scripter_runner__run_once()

        self.assertEqual(
            [name for name, _ in updates],
            ["first", "broken", "last", "first", "last"],
        )
        self.assertEqual([name for name, _ in shutdowns], ["broken"])

    def test_drain_commands_accepts_only_own_worker(self):
        received = []
        runner = self.make_runner()
        runner._scripter_runner__start_script = received.append
        runner.worker_queue.put({
            "proc_id": 1, "command": "add_script", "path": "other.py"
        })
        runner.worker_queue.put({
            "proc_id": 0, "command": "add_script", "path": "mine.py"
        })
        runner.worker_queue.put(None)

        runner._scripter_runner__drain_commands()

        self.assertEqual(
            [message["path"] for message in received], ["mine.py"]
        )

    def test_net_mode_binds_owner_script_and_applies_tick(self):
        class FakeNetScript:
            def __init__(self, render_id):
                self.GameObject = types.SimpleNamespace(_render_id=render_id)
                self.bound = None
                self.strict = False
                self.ticks = []
                self.steps = 0

            def set_strict_tick(self, enabled=True):
                self.strict = bool(enabled)

            def bind_input(self, source):
                self.bound = source

            def step(self, state):
                self.steps += 1
                self.ticks.append(int(state["tick"]))
                return True

            def shutdown(self):
                pass

        owner = FakeNetScript(100)
        other = FakeNetScript(200)
        runner = self.make_runner({
            0: (owner, 0, "owner.py"),
            1: (other, 0, "other.py"),
        })
        runner.engine_state = FakeEngineState()
        runner.net_executed_tick = types.SimpleNamespace(value=0)

        runner._scripter_runner__handle_worker_message({"command": "net_start"})
        self.assertTrue(owner.strict)
        self.assertTrue(other.strict)
        self.assertIsNone(owner.bound)

        runner._scripter_runner__handle_worker_message({
            "command": "net_join", "client_id": 1, "render_id": 100,
        })
        self.assertIsNotNone(owner.bound)
        self.assertIsNone(other.bound)
        self.assertEqual(runner.net.owner_of(100), 1)

        from net import protocol
        payload = protocol.encode_input_message(
            protocol.make_input_frame(0, 0, {"D"})
        )
        runner._scripter_runner__step_net(
            {"tick": 1}, [(1, payload)]
        )
        self.assertEqual(owner.ticks, [1])
        self.assertEqual(other.ticks, [1])
        self.assertIn("D", owner.bound.current.pressed)
        self.assertEqual(runner.net_executed_tick.value, 1)
        self.assertEqual(runner.engine_state.values["tick"], 1)

        runner._scripter_runner__handle_worker_message({
            "command": "net_leave", "client_id": 1,
        })
        self.assertIsNone(owner.bound)
        self.assertIsNone(runner.net.owner_of(100))

    def test_network_click_is_dispatched_to_all_scripts_once(self):
        class FakeClickScript:
            def __init__(self, render_id):
                self.GameObject = types.SimpleNamespace(_render_id=render_id)
                self.clicks = []
                self.strict = False

            def set_strict_tick(self, enabled=True):
                self.strict = bool(enabled)

            def bind_input(self, source):
                pass

            def dispatch_network_click(self, snapshot, render_id, button):
                self.clicks.append((int(render_id), int(button)))

            def step(self, state):
                return True

            def shutdown(self):
                pass

        trigger = FakeClickScript(55)
        other = FakeClickScript(66)
        runner = self.make_runner({
            0: (trigger, 0, "trigger.py"),
            1: (other, 0, "other.py"),
        })
        runner.engine_state = FakeEngineState()
        runner.net_executed_tick = types.SimpleNamespace(value=0)

        runner._scripter_runner__handle_worker_message({"command": "net_start"})
        runner._scripter_runner__handle_worker_message({
            "command": "net_join", "client_id": 1, "render_id": 55,
        })

        from net import protocol
        payload = protocol.encode_input_message(
            protocol.make_input_frame(
                0, 0, set(), clicks=((55, 1), (66, 4))
            )
        )
        runner._scripter_runner__step_net({"tick": 1}, [(1, payload)])

        # Клик уходит всем скриптам: фильтрует его сам скрипт по render_id,
        # а не сервер по владельцу ввода.
        self.assertEqual(trigger.clicks, [(55, 1), (66, 4)])
        self.assertEqual(other.clicks, [(55, 1), (66, 4)])

        # Следующий тик не повторяет клик.
        runner._scripter_runner__step_net({"tick": 2}, [])
        self.assertEqual(trigger.clicks, [(55, 1), (66, 4)])
        self.assertEqual(other.clicks, [(55, 1), (66, 4)])


class ClientCommandDispatchTests(unittest.TestCase):
    """Команды клиента доставляются серверным скриптам с контекстом."""

    class Probe(script):
        def on_client_command(self, event):
            self.commands.append(event)

    def make_probe(self, *, wants=True, stopped=False):
        probe = self.Probe.__new__(self.Probe)
        probe.commands = []
        probe.__dict__.update({
            "_script__stopped": stopped,
            "_script__wants_client_commands": wants,
        })
        return probe

    @staticmethod
    def event_data():
        return {
            "command": "client_command",
            "command_name": "buy",
            "payload": {"item": "sword"},
            "seq": 3,
            "client_tick": 40,
            "client_id": 7,
            "player_name": "Алиса",
            "peer": "127.0.0.1:5555",
            "owner_render_id": 10,
            "tick": 39,
            "time": 12.5,
            "timestamp": 1700000000.0,
        }

    def test_event_exposes_sender_payload_and_time(self):
        probe = self.make_probe()

        probe.dispatch_client_command(self.event_data())

        event = probe.commands[0]
        self.assertIsInstance(event, ClientCommandEvent)
        self.assertEqual(event.name, "buy")
        self.assertEqual(event.payload, {"item": "sword"})
        self.assertEqual(event.client_id, 7)
        self.assertEqual(event.player_id, 7)
        self.assertEqual(event.player_name, "Алиса")
        self.assertEqual(event.owner_render_id, 10)
        self.assertEqual(event.seq, 3)
        self.assertEqual(event.tick, 39)
        self.assertEqual(event.client_tick, 40)
        self.assertAlmostEqual(event.time, 12.5)
        self.assertAlmostEqual(event.timestamp, 1700000000.0)
        self.assertEqual(event.sender["name"], "Алиса")

    def test_disabled_or_stopped_script_ignores_command(self):
        probe = self.make_probe(wants=False)
        probe.dispatch_client_command(self.event_data())
        self.assertEqual(probe.commands, [])

        probe = self.make_probe(stopped=True)
        probe.dispatch_client_command(self.event_data())
        self.assertEqual(probe.commands, [])

    def test_send_command_puts_message_for_renderer(self):
        probe = self.Probe.__new__(self.Probe)
        sent = []
        probe.__dict__["_script__render_in_stream"] = types.SimpleNamespace(
            put=sent.append
        )

        self.assertTrue(probe.send_command("ready", {"value": 1}))
        self.assertEqual(
            sent,
            [{
                "command": "client_command",
                "name": "ready",
                "payload": {"value": 1},
            }],
        )

        probe.send_command("value", 5)
        self.assertEqual(sent[-1]["payload"], {"value": 5})


class ClientCommandRunnerTests(unittest.TestCase):
    """Планировщик раздаёт одну команду всем серверным скриптам."""

    class FakeCommandScript:
        def __init__(self, name):
            self.name = name
            self.commands = []

        def dispatch_client_command(self, data):
            self.commands.append((self.name, data.get("command_name")))

    def make_runner(self, scripts):
        from pyengine.scripter_runner import scripter_runner as Runner

        runner = Runner.__new__(Runner)
        runner.id = 0
        runner.worker_queue = queue.Queue()
        runner._scripts = dict(scripts)
        return runner

    def test_command_is_dispatched_to_all_scripts(self):
        first = self.FakeCommandScript("first")
        second = self.FakeCommandScript("second")
        runner = self.make_runner({
            0: (first, 0, "first.py"),
            1: (second, 0, "second.py"),
        })

        runner._scripter_runner__handle_worker_message({
            "command": "client_command",
            "command_name": "buy",
            "client_id": 1,
        })

        self.assertEqual(first.commands, [("first", "buy")])
        self.assertEqual(second.commands, [("second", "buy")])


class NetEventDispatchTests(unittest.TestCase):
    """Прикладное событие вызывает ``on_event(name, payload)``."""

    class Probe(script):
        def on_event(self, name, payload):
            self.events.append((name, payload))

    def make_probe(self, *, wants=True, stopped=False):
        probe = self.Probe.__new__(self.Probe)
        probe.events = []
        probe.__dict__.update({
            "_script__stopped": stopped,
            "_script__wants_net_events": wants,
        })
        return probe

    def test_event_passes_name_and_payload(self):
        probe = self.make_probe()
        probe.dispatch_event("boom", {"x": 1})
        self.assertEqual(probe.events, [("boom", {"x": 1})])

    def test_non_dict_payload_is_wrapped(self):
        probe = self.make_probe()
        probe.dispatch_event("value", 5)
        probe.dispatch_event("none", None)
        self.assertEqual(probe.events, [
            ("value", {"value": 5}),
            ("none", {}),
        ])

    def test_disabled_or_stopped_script_ignores_event(self):
        probe = self.make_probe(wants=False)
        probe.dispatch_event("boom", {})
        self.assertEqual(probe.events, [])

        probe = self.make_probe(stopped=True)
        probe.dispatch_event("boom", {})
        self.assertEqual(probe.events, [])

    def test_invalid_name_is_ignored(self):
        probe = self.make_probe()
        probe.dispatch_event("", {})
        probe.dispatch_event(None, {})
        self.assertEqual(probe.events, [])


class NetEventRunnerTests(unittest.TestCase):
    """Планировщик раздаёт одно событие всем скриптам процесса."""

    class FakeEventScript:
        def __init__(self, fail=False):
            self.fail = fail
            self.events = []

        def dispatch_event(self, name, payload):
            if self.fail:
                raise RuntimeError("handler")
            self.events.append((name, payload))

    def make_runner(self, scripts):
        from pyengine.scripter_runner import scripter_runner as Runner

        runner = Runner.__new__(Runner)
        runner.id = 0
        runner.worker_queue = queue.Queue()
        runner._scripts = dict(scripts)
        return runner

    def test_event_is_dispatched_to_all_scripts(self):
        first = self.FakeEventScript()
        second = self.FakeEventScript()
        runner = self.make_runner({
            0: (first, 0, "first.py"),
            1: (second, 0, "second.py"),
        })

        runner._scripter_runner__handle_worker_message({
            "command": "dispatch_event",
            "name": "boom",
            "payload": {"x": 1},
        })

        self.assertEqual(first.events, [("boom", {"x": 1})])
        self.assertEqual(second.events, [("boom", {"x": 1})])

    def test_broken_handler_does_not_stop_others(self):
        broken = self.FakeEventScript(fail=True)
        alive = self.FakeEventScript()
        runner = self.make_runner({
            0: (broken, 0, "broken.py"),
            1: (alive, 0, "alive.py"),
        })

        with patch("pyengine.scripter_runner.traceback.print_exc"):
            runner._scripter_runner__handle_worker_message({
                "command": "dispatch_event",
                "name": "boom",
                "payload": {},
            })

        self.assertEqual(alive.events, [("boom", {})])

    def test_invalid_event_is_ignored(self):
        probe = self.FakeEventScript()
        runner = self.make_runner({0: (probe, 0, "probe.py")})

        runner._scripter_runner__handle_worker_message({
            "command": "dispatch_event", "name": "", "payload": {},
        })
        runner._scripter_runner__handle_worker_message({
            "command": "dispatch_event", "payload": {},
        })

        self.assertEqual(probe.events, [])


class PlayerEventDispatchTests(unittest.TestCase):
    """Хуки состава игроков вызываются по действию события."""

    class Probe(script):
        def on_player_join(self, event):
            self.events.append(("join", event))

        def on_player_leave(self, event):
            self.events.append(("leave", event))

    def make_probe(self, *, wants=True, stopped=False):
        probe = self.Probe.__new__(self.Probe)
        probe.events = []
        probe.__dict__.update({
            "_script__stopped": stopped,
            "_script__wants_player_events": wants,
        })
        return probe

    @staticmethod
    def event_data(action="join"):
        return {
            "command": "player_event",
            "action": action,
            "client_id": 7,
            "name": "Алиса",
            "render_id": 10,
            "player_count": 3,
            "scene_reset": True,
            "tick": 42,
            "time": 1.5,
        }

    def test_join_and_leave_call_their_hooks(self):
        probe = self.make_probe()

        probe.dispatch_player_event(self.event_data("join"))
        probe.dispatch_player_event(self.event_data("leave"))

        kinds = [kind for kind, _ in probe.events]
        self.assertEqual(kinds, ["join", "leave"])
        event = probe.events[0][1]
        self.assertIsInstance(event, PlayerEvent)
        self.assertTrue(event.joined)
        self.assertFalse(event.left)
        self.assertEqual(event.client_id, 7)
        self.assertEqual(event.player_id, 7)
        self.assertEqual(event.name, "Алиса")
        self.assertEqual(event.player_name, "Алиса")
        self.assertEqual(event.render_id, 10)
        self.assertEqual(event.player_count, 3)
        self.assertTrue(event.scene_reset)
        self.assertEqual(event.tick, 42)
        self.assertAlmostEqual(event.time, 1.5)

    def test_disabled_or_stopped_script_ignores_player_event(self):
        probe = self.make_probe(wants=False)
        probe.dispatch_player_event(self.event_data())
        self.assertEqual(probe.events, [])

        probe = self.make_probe(stopped=True)
        probe.dispatch_player_event(self.event_data())
        self.assertEqual(probe.events, [])

    def test_unknown_action_is_ignored(self):
        probe = self.make_probe()
        probe.dispatch_player_event(self.event_data("reset"))
        self.assertEqual(probe.events, [])


class PlayerEventRunnerTests(unittest.TestCase):
    """Планировщик раздаёт событие игрока всем серверным скриптам."""

    class FakeScript:
        def __init__(self, fail=False):
            self.fail = fail
            self.events = []

        def dispatch_player_event(self, data):
            if self.fail:
                raise RuntimeError("handler")
            self.events.append(data)

    def make_runner(self, scripts):
        from pyengine.scripter_runner import scripter_runner as Runner

        runner = Runner.__new__(Runner)
        runner.id = 0
        runner.worker_queue = queue.Queue()
        runner._scripts = dict(scripts)
        return runner

    def test_player_event_is_dispatched_to_all_scripts(self):
        first = self.FakeScript()
        second = self.FakeScript()
        runner = self.make_runner({
            0: (first, 0, "first.py"),
            1: (second, 0, "second.py"),
        })

        runner._scripter_runner__handle_worker_message({
            "command": "player_event",
            "action": "join",
            "client_id": 1,
        })

        self.assertEqual(len(first.events), 1)
        self.assertEqual(first.events[0]["action"], "join")
        self.assertEqual(len(second.events), 1)

    def test_broken_handler_does_not_stop_others(self):
        broken = self.FakeScript(fail=True)
        alive = self.FakeScript()
        runner = self.make_runner({
            0: (broken, 0, "broken.py"),
            1: (alive, 0, "alive.py"),
        })

        with patch("pyengine.scripter_runner.traceback.print_exc"):
            runner._scripter_runner__handle_worker_message({
                "command": "player_event", "action": "leave",
                "client_id": 1,
            })

        self.assertEqual(len(alive.events), 1)

    def test_invalid_player_event_is_ignored(self):
        probe = self.FakeScript()
        runner = self.make_runner({0: (probe, 0, "probe.py")})

        runner._scripter_runner__handle_worker_message({
            "command": "player_event", "action": "reset", "client_id": 1,
        })
        runner._scripter_runner__handle_worker_message({
            "command": "player_event", "client_id": 1,
        })

        self.assertEqual(probe.events, [])


class StreamEventDispatchTests(unittest.TestCase):
    """Stream передаёт прикладное событие каждому скриптовому процессу."""

    def make_stream(self):
        stream_object = Stream.__new__(Stream)
        stream_object.worker_queues = [queue.Queue(), queue.Queue()]
        return stream_object

    def test_event_copies_proc_id_per_worker(self):
        stream_object = self.make_stream()

        stream_object._Stream__dispatch_event({
            "name": "boom",
            "payload": {"x": 1},
        })

        for worker_id, worker_queue in enumerate(stream_object.worker_queues):
            self.assertEqual(worker_queue.get_nowait(), {
                "proc_id": worker_id,
                "command": "dispatch_event",
                "name": "boom",
                "payload": {"x": 1},
            })

    def test_invalid_event_is_ignored(self):
        stream_object = self.make_stream()

        stream_object._Stream__dispatch_event({"name": "", "payload": {}})

        for worker_queue in stream_object.worker_queues:
            self.assertTrue(worker_queue.empty())


class NetworkClickDispatchTests(unittest.TestCase):
    """Серверный клик доставляется только скрипту своего объекта."""

    class Probe(script):
        def on_mouse_click(self, event):
            self.clicks.append((event.render_id, event.button))

    def make_probe(self, render_id=55, *, wants=True, stopped=False):
        probe = self.Probe.__new__(self.Probe)
        probe.clicks = []
        probe.GameObject = types.SimpleNamespace(_render_id=render_id)
        probe.__dict__.update({
            "_script__stopped": stopped,
            "_script__wants_mouse_actions": wants,
        })
        return probe

    @staticmethod
    def snapshot():
        from net.input_source import InputSnapshot
        return InputSnapshot(tick=5, mouse_x=3.0, mouse_y=4.0)

    def test_click_reaches_matching_object(self):
        probe = self.make_probe(55)

        probe.dispatch_network_click(self.snapshot(), 55, 1)

        self.assertEqual(probe.clicks, [(55, "left")])

    def test_click_for_another_object_is_ignored(self):
        probe = self.make_probe(55)

        probe.dispatch_network_click(self.snapshot(), 66, 1)

        self.assertEqual(probe.clicks, [])

    def test_empty_click_and_disabled_or_stopped_script_are_ignored(self):
        snapshot = self.snapshot()
        cases = (
            (self.make_probe(55), 0),
            (self.make_probe(55, wants=False), 55),
            (self.make_probe(55, stopped=True), 55),
        )
        for probe, render_id in cases:
            with self.subTest(render_id=render_id):
                probe.dispatch_network_click(snapshot, render_id, 1)
                self.assertEqual(probe.clicks, [])


class NetRenderTests(unittest.TestCase):
    """Сетевой путь рендера: отправка ввода, снапшоты, поправки."""

    class _Sprite:
        def __init__(self):
            self.position = (0.0, 0.0)
            self.angle = 0.0
            self.scale = 1.0
            self.alpha = 255
            self.texture = None
            self._engine_sort_key = None

    class _NetClient:
        def __init__(self, snapshot=None, state=None, corrections=()):
            self.last_snapshot = snapshot
            self.state = state
            self._corrections = list(corrections)
            self.frames = []

        def next_tick(self):
            return 105

        def send_input(self, frame):
            self.frames.append(frame)

        def drain_corrections(self):
            items = self._corrections
            self._corrections = []
            return items

    def _world(self, x=0.0, y=0.0, rotation=0.0):
        return {
            "position": (x, y),
            "scale": 1.0,
            "rotation": rotation,
            "alpha": 1.0,
            "layer": 0.0,
        }

    def _game(self):
        game = render.Game.__new__(render.Game)
        game._net_pressed_keys = set()
        game._net_buttons = 0
        game._net_mouse_world = (0.0, 0.0)
        game._net_pending_clicks = []
        game._net_owner_render_id = 7
        game._net_predicted_ids = set()
        # Владелец 7 по умолчанию считается предсказываемым: так его ведёт
        # локальная симуляция, а не снапшот.
        game._info_static_cache = {7: {"predict": True}}
        game._world_data_by_render_id = {}
        game._net_authoritative_ids = set()
        game._net_pending_render_state = {}
        game._net_sprite_paths = {}
        game._net_applied_tick = 0
        game._net_last_sample_tick = 0
        game._sprites_by_render_id = {}
        game._position_history_by_render_id = {}
        game._moving_render_ids = set()
        game._render_order_dirty = False
        game._dirty_hits = set()
        game._hit_mark_dirty = game._dirty_hits.add
        game._record_position = (
            lambda render_id, position, tick: (
                game._position_history_by_render_id
                .setdefault(render_id, [])
                .append((tick, position))
            )
        )
        game._texture_for_path = lambda path: ("texture", path)
        game._current_tick = lambda: 110
        game._removed = []
        game._remove_sprite = lambda data: game._removed.append(
            data["render_id"]
        )
        game.print = lambda *args, **kwargs: None
        return game

    def test_send_input_carries_owner_claim(self):
        from net.keys import unpack_keys
        from net.protocol import state_crc

        game = self._game()
        client = self._NetClient()
        game._net_pressed_keys = {"D"}
        game._net_mouse_world = (5.0, 6.0)
        game._net_buttons = 1
        game._net_pending_clicks = [(3, 1)]
        game._world_data_by_render_id[7] = self._world(1.5, 2.5, 33.0)

        game._send_net_input(client)

        self.assertEqual(len(client.frames), 1)
        frame = client.frames[0]
        self.assertIn("D", unpack_keys(frame.keys, frame.extra_keys))
        self.assertEqual(frame.mouse_x, 5.0)
        self.assertEqual(frame.buttons, 1)
        self.assertEqual(frame.clicks, ((3, 1),))
        self.assertEqual(frame.claims[0][:4], (7, 1.5, 2.5, 33.0))
        self.assertEqual(
            frame.claims[0][4], state_crc(1.5, 2.5, 33.0)
        )
        self.assertEqual(game._net_pending_clicks, [])

    def test_observer_sends_input_without_claim(self):
        game = self._game()
        game._net_owner_render_id = 0
        client = self._NetClient()

        game._send_net_input(client)

        self.assertEqual(client.frames[0].claims, ())

    def test_snapshot_drives_remote_but_not_owner(self):
        from net.state import ObjectState, SnapshotState

        game = self._game()
        state = SnapshotState()
        state.put(7, ObjectState("owner.png", 0, 100.0, 100.0))
        state.put(8, ObjectState("player.png", 1, 12.0, 4.0))
        state.put(9, ObjectState("enemy.png", 2, 50.0, 60.0))
        client = self._NetClient(
            snapshot=types.SimpleNamespace(tick=100), state=state
        )
        game.net_client = client
        owner_sprite = self._Sprite()
        remote_sprite = self._Sprite()
        game._sprites_by_render_id = {7: owner_sprite, 8: remote_sprite}
        game._world_data_by_render_id = {
            7: self._world(0.0, 0.0),
            8: self._world(0.0, 0.0),
        }
        game._net_sprite_paths = {8: "player.png"}

        game._apply_net_snapshots()

        self.assertNotIn(7, game._net_authoritative_ids)
        self.assertIn(8, game._net_authoritative_ids)
        self.assertEqual(remote_sprite.position, (12.0, 4.0))
        self.assertEqual(
            game._world_data_by_render_id[7]["position"], (0.0, 0.0)
        )
        # Спрайта 9 ещё нет — состояние ждёт команды add.
        self.assertIn(9, game._net_pending_render_state)
        self.assertEqual(game._net_applied_tick, 100)

    def test_snapshot_drives_owner_without_prediction(self):
        from net.state import ObjectState, SnapshotState

        game = self._game()
        # input=owner без prediction: клиентский скрипт не исполняется,
        # поэтому позицию обязан обновлять снапшот, иначе платформа замирает.
        game._info_static_cache = {7: {"predict": False}}
        state = SnapshotState()
        state.put(7, ObjectState("owner.png", 0, 100.0, 100.0))
        client = self._NetClient(
            snapshot=types.SimpleNamespace(tick=100), state=state
        )
        game.net_client = client
        owner_sprite = self._Sprite()
        game._sprites_by_render_id = {7: owner_sprite}
        game._world_data_by_render_id = {7: self._world(0.0, 0.0)}

        game._apply_net_snapshots()

        self.assertIn(7, game._net_authoritative_ids)
        self.assertEqual(owner_sprite.position, (100.0, 100.0))
        self.assertEqual(
            game._world_data_by_render_id[7]["position"], (100.0, 100.0)
        )

    def test_first_owner_slot_is_not_treated_as_predicted(self):
        game = self._game()
        game._net_owner_render_id = 0
        game._info_static_cache = {0: {"predict": True}}

        # 0 в протоколе означает «наблюдатель», поэтому первый объект
        # сцены не предсказывается и заявок за него быть не должно.
        self.assertFalse(game._is_predicted_render_id(0))
        self.assertEqual(game._net_claimed_ids(), [])

    def test_stationary_snapshot_extends_remote_history(self):
        from net.state import ObjectState

        game = self._game()
        game._net_last_motion_tick = {}
        sprite = self._Sprite()
        game._sprites_by_render_id[8] = sprite
        game._world_data_by_render_id[8] = self._world(12.0, 4.0)
        game._net_sprite_paths[8] = "player.png"
        state = ObjectState("player.png", 1, 12.0, 4.0)

        game._apply_net_object_state(8, sprite, state, 105)
        game._apply_net_object_state(8, sprite, state, 110)

        # Позиция не менялась, но отсчёты продолжают поступать: история не
        # обрывается на последнем движении и рендер не уходит за её конец.
        self.assertEqual(
            [tick for tick, _position in game._position_history_by_render_id[8]],
            [105, 110],
        )
        self.assertNotIn(8, game._moving_render_ids)
        self.assertEqual(game._net_last_motion_tick, {})

    def test_send_input_claims_owner_and_predicted_objects(self):
        game = self._game()
        game._net_predicted_ids = {42}
        game._world_data_by_render_id[7] = self._world(1.0, 1.0)
        game._world_data_by_render_id[42] = self._world(2.0, 3.0)
        client = self._NetClient()

        game._send_net_input(client)

        self.assertEqual(
            [claim[0] for claim in client.frames[0].claims], [7, 42]
        )

    def test_snapshot_does_not_override_predicted_object(self):
        from net.state import ObjectState, SnapshotState

        game = self._game()
        game._net_predicted_ids = {42}
        sprite = self._Sprite()
        game._sprites_by_render_id[42] = sprite
        game._world_data_by_render_id[42] = self._world(5.0, 6.0)
        state = SnapshotState()
        state.put(42, ObjectState("bullet.png", 1, 99.0, 98.0))
        game.net_client = self._NetClient(
            snapshot=types.SimpleNamespace(tick=100), state=state
        )

        game._apply_net_snapshots()

        self.assertNotIn(42, game._net_authoritative_ids)
        self.assertEqual(
            game._world_data_by_render_id[42]["position"], (5.0, 6.0)
        )

    def test_correction_applies_to_predicted_object(self):
        from net.protocol import Correction
        from net.reconcile import CorrectionBuffer

        game = self._game()
        game._net_predicted_ids = {42}
        game._net_corrections = CorrectionBuffer(decay=60.0)
        game._world_data_by_render_id[42] = self._world(1.0, 1.0, 10.0)
        game.main_in_stream = types.SimpleNamespace(put=lambda message: None)
        game.net_client = self._NetClient(corrections=[
            Correction(render_id=42, x=1.5, y=0.5, rotation=12.0),
        ])

        game._apply_net_corrections()

        # База рендера — серверная; поправка обратного знака держит спрайт на
        # старом месте и плавно ведёт к новой базе (без двойного сдвига).
        self.assertEqual(
            game._world_data_by_render_id[42]["position"], (1.5, 0.5)
        )
        dx, dy, _drot = game._net_corrections.sample(42)
        self.assertAlmostEqual(dx, -0.5, delta=1e-3)
        self.assertAlmostEqual(dy, 0.5, delta=1e-3)

    def test_net_spawn_forwards_object_to_stream(self):
        game = self._game()
        commands = []

        class Stream:
            def put(self, message):
                commands.append(message)

        game.main_in_stream = Stream()

        game._apply_net_spawn({
            "render_id": 42,
            "object": {"object_type": "dynamic_object"},
        })

        self.assertIn(42, game._net_predicted_ids)
        self.assertEqual(commands[0]["command"], "net_spawn")
        self.assertEqual(commands[0]["objects"][0]["render_id"], 42)

    def test_net_spawn_removes_only_authoritative_sprite(self):
        game = self._game()
        game._net_predicted_ids = set()
        game._sprites_by_render_id = {42: object()}
        removed = []
        game._remove_sprite = lambda data: removed.append(data)

        # Локальный объект в слоте: спрайт трогать нельзя, слот уже принадлежит
        # локальной сцене, а Stream ответит net_spawn_failed.
        game._net_authoritative_ids = set()
        game._apply_net_spawn({
            "render_id": 42,
            "object": {"object_type": "dynamic_object"},
        })
        self.assertEqual(removed, [])

        # Авторитетный спрайт из снапшота: его заменяет локальная копия.
        game._net_predicted_ids.clear()
        game._net_authoritative_ids = {42}
        game._apply_net_spawn({
            "render_id": 42,
            "object": {"object_type": "dynamic_object"},
        })
        self.assertEqual(removed, [{"render_id": 42}])

    def test_net_despawn_forwards_only_predicted_object(self):
        game = self._game()
        commands = []

        class Stream:
            def put(self, message):
                commands.append(message)

        game.main_in_stream = Stream()
        game._apply_net_despawn({"render_id": 42})
        self.assertEqual(commands, [])

        game._net_predicted_ids.add(42)
        game._apply_net_despawn({"render_id": 42})
        self.assertNotIn(42, game._net_predicted_ids)
        self.assertEqual(
            commands[0], {"command": "net_despawn", "render_id": 42}
        )

    def test_net_spawn_failed_drops_prediction(self):
        game = self._game()
        game._net_predicted_ids.add(42)
        messages = [{"command": "net_spawn_failed", "render_id": 42}]

        class Queue:
            def get_nowait(self):
                if messages:
                    return messages.pop(0)
                raise queue.Empty

        game.render_in_stream = Queue()
        game._sprites_by_render_id = {}
        game._sort_render_layers = lambda: None
        game.print = lambda *args, **kwargs: None

        game._render_queue()

        self.assertNotIn(42, game._net_predicted_ids)

    def test_correction_becomes_decaying_visual_offset(self):
        from net.protocol import Correction
        from net.reconcile import CorrectionBuffer

        game = self._game()
        game._net_corrections = CorrectionBuffer(decay=60.0)
        game._world_data_by_render_id[7] = self._world(1.0, 1.0, 10.0)
        game.main_in_stream = types.SimpleNamespace(put=lambda message: None)
        game.net_client = self._NetClient(corrections=[
            Correction(render_id=7, x=1.5, y=0.5, rotation=12.0),
            Correction(render_id=99, x=5.0, y=5.0),
        ])

        game._apply_net_corrections()

        # База уже серверная, поправка обратного знака: спрайт не прыгает.
        self.assertEqual(
            game._world_data_by_render_id[7]["position"], (1.5, 0.5)
        )
        dx, dy, drot = game._net_corrections.sample(7)
        self.assertAlmostEqual(dx, -0.5, delta=1e-3)
        self.assertAlmostEqual(dy, 0.5, delta=1e-3)
        self.assertAlmostEqual(drot, -2.0, delta=1e-3)
        self.assertEqual(game._net_corrections.sample(99), (0.0, 0.0, 0.0))

    def test_snapshot_spawns_remote_sprite_for_unknown_id(self):
        from net.state import ObjectState, SnapshotState

        game = self._game()
        game.renders = []
        calls = []

        def fake_add(data):
            calls.append(data)
            sprite = self._Sprite()
            game._sprites_by_render_id[data["render_id"]] = sprite
            game._world_data_by_render_id[data["render_id"]] = {
                "position": (data["x"], data["y"]),
                "scale": data["scale"],
                "rotation": data["rotation"],
                "alpha": data["alpha"],
                "layer": data["layer"],
            }
            game._position_history_by_render_id[data["render_id"]] = []

        game._add_sprite = fake_add
        state = SnapshotState()
        state.put(
            42, ObjectState("runner.png", 3.0, 8.0, 9.0, 45.0, 0.2, 0.7)
        )
        game.net_client = self._NetClient(
            snapshot=types.SimpleNamespace(tick=100), state=state
        )

        game._apply_net_snapshots()

        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0]["__net_spawn__"])
        self.assertEqual(calls[0]["path"], "runner.png")
        self.assertIn(42, game._net_authoritative_ids)
        self.assertNotIn(42, game._net_pending_render_state)
        sprite = game._sprites_by_render_id[42]
        self.assertEqual(sprite.position, (8.0, 9.0))
        self.assertEqual(sprite.angle, 45.0)
        self.assertEqual(sprite.alpha, int(0.7 * 255))

    def test_late_local_add_does_not_overwrite_authoritative_sprite(self):
        game = self._game()
        game.net_client = self._NetClient()
        game._net_authoritative_ids = {8}
        game._sprites_by_render_id = {8: self._Sprite()}

        game._add_sprite({
            "render_id": 8,
            "path": "local.png",
            "x": 0.0,
            "y": 0.0,
            "scale": 1.0,
            "rotation": 0.0,
            "alpha": 1.0,
            "layer": 0.0,
        })

        # Ранний выход до _remove_sprite: серверный спрайт не пересоздан.
        self.assertEqual(game._removed, [])
        self.assertEqual(len(game._sprites_by_render_id), 1)

    def test_local_click_is_suppressed_in_network_mode(self):
        game = self._game()
        self.assertFalse(game._net_suppresses_local_click())

        game.net_client = self._NetClient()
        self.assertTrue(game._net_suppresses_local_click())

    def test_correction_rebases_predicted_object(self):
        from net.protocol import Correction
        from net.reconcile import CorrectionBuffer

        game = self._game()
        game._net_corrections = CorrectionBuffer(decay=60.0)
        game._world_data_by_render_id[7] = self._world(1.0, 1.0, 10.0)
        messages = []
        game.main_in_stream = types.SimpleNamespace(put=messages.append)
        game.net_client = self._NetClient(corrections=[
            Correction(
                render_id=7,
                x=2.5,
                y=1.5,
                rotation=12.0,
                scale=1.5,
                alpha=0.5,
            ),
        ])

        game._apply_net_corrections()

        # Клиентский Stream получает истинное состояние: предсказание
        # продолжит с серверной позиции, а не будет вечно отставать от неё.
        self.assertEqual(len(messages), 1)
        message = messages[0]
        self.assertEqual(message["command"], "net_correction")
        self.assertEqual(message["render_id"], 7)
        self.assertAlmostEqual(message["x"], 2.5)
        self.assertAlmostEqual(message["y"], 1.5)
        self.assertAlmostEqual(message["rotation"], 12.0)
        self.assertAlmostEqual(message["scale"], 1.5)
        self.assertAlmostEqual(message["alpha"], 0.5)

        # Визуальная поправка — старая разница с обратным знаком: база уже
        # новая, поэтому спрайт остаётся на месте и плавно доезжает до неё.
        self.assertEqual(
            game._world_data_by_render_id[7]["position"], (2.5, 1.5)
        )
        dx, dy, _drot = game._net_corrections.sample(7)
        self.assertAlmostEqual(dx, -1.5, delta=1e-3)
        self.assertAlmostEqual(dy, -0.5, delta=1e-3)
        # Инвариант непрерывности: новая база + поправка = прежнее место.
        self.assertAlmostEqual(2.5 + dx, 1.0, delta=1e-3)
        self.assertAlmostEqual(1.5 + dy, 1.0, delta=1e-3)

    def test_correction_rebases_owner_history_sample(self):
        import collections
        from net.protocol import Correction
        from net.reconcile import CorrectionBuffer

        game = self._game()
        game._net_corrections = CorrectionBuffer(decay=60.0)
        game._world_data_by_render_id[7] = self._world(1.0, 1.0, 10.0)
        game._position_history_by_render_id[7] = collections.deque(
            [(100, 1.0, 1.0)]
        )
        game.main_in_stream = types.SimpleNamespace(put=lambda message: None)
        game.net_client = self._NetClient(corrections=[
            Correction(render_id=7, x=2.5, y=1.5, rotation=12.0),
        ])

        game._apply_net_corrections()

        # Последний отсчёт истории заменён серверным на том же тике: кадр
        # между коррекцией и следующим fixed_update не откатится назад.
        self.assertEqual(
            tuple(game._position_history_by_render_id[7][-1]),
            (100, 2.5, 1.5),
        )

    def test_repeated_corrections_are_logged_once(self):
        from net.protocol import Correction
        from net.reconcile import CorrectionBuffer

        game = self._game()
        game._net_corrections = CorrectionBuffer(decay=60.0)
        game._world_data_by_render_id[7] = self._world(1.0, 1.0)
        game.main_in_stream = types.SimpleNamespace(put=lambda message: None)
        printed = []
        game.print = lambda *args, **kwargs: printed.append(args[0])
        game.net_client = self._NetClient(corrections=[
            Correction(render_id=7, x=2.0, y=1.0),
            Correction(render_id=7, x=3.0, y=1.0),
        ])

        game._apply_net_corrections()

        self.assertEqual(len(printed), 1)
        self.assertIn("коррекция 7", printed[0])


class StreamCorrectionTests(unittest.TestCase):
    """Приём серверной коррекции в клиентском Stream."""

    class _Cache:
        capacity = 32

        def __init__(self):
            self.written = {}

        def set_many(self, render_id, values):
            self.written[render_id] = dict(values)

    class _State:
        def get_many(self, segment_id, fields):
            return {"time": 3.5, "tick": 350}

    def _stream(self):
        stream = Stream.__new__(Stream)
        stream.visual_cache = self._Cache()
        stream.engine_state = self._State()
        stream.print = lambda *args, **kwargs: None
        return stream

    def test_correction_writes_authoritative_state(self):
        stream = self._stream()

        stream._Stream__net_correction({
            "render_id": 7,
            "x": 1.5,
            "y": 2.5,
            "rotation": 30.0,
            "scale": 2.0,
            "alpha": 0.5,
        })

        values = stream.visual_cache.written[7]
        self.assertAlmostEqual(values["x"], 1.5)
        self.assertAlmostEqual(values["y"], 2.5)
        self.assertAlmostEqual(values["rotation"], 30.0)
        self.assertAlmostEqual(values["scale"], 2.0)
        self.assertAlmostEqual(values["alpha"], 0.5)
        self.assertEqual(values["tick"], 350)
        self.assertAlmostEqual(values["sim_time"], 3.5)

    def test_invalid_render_id_is_ignored(self):
        stream = self._stream()

        stream._Stream__net_correction({"render_id": 0})
        stream._Stream__net_correction({"render_id": 32})
        stream._Stream__net_correction({"render_id": "нет"})

        self.assertEqual(stream.visual_cache.written, {})


if __name__ == "__main__":
    unittest.main()
