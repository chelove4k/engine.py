import sys
import unittest
from pathlib import Path

from pyengine.debug_tools import (
    DebugConsole,
    build_debug_command,
    build_network_command,
    console_panel_rect,
    format_response,
    parse_command,
    point_in_rect,
    split_command,
)


class SplitCommandTests(unittest.TestCase):
    def test_empty_text(self):
        self.assertEqual(split_command(""), [])
        self.assertEqual(parse_command("   "), ("", []))

    def test_quotes_keep_spaces_and_backslashes(self):
        self.assertEqual(
            split_command(r'scene load "C:\Мои сцены\scene 1.json"'),
            ["scene", "load", r"C:\Мои сцены\scene 1.json"],
        )
        self.assertEqual(
            split_command("overlay 'collision' color #00ff00"),
            ["overlay", "collision", "color", "#00ff00"],
        )

    def test_unterminated_quote_takes_the_rest(self):
        self.assertEqual(
            parse_command('scene load "my scene.json'),
            ("scene", ["load", "my scene.json"]),
        )


class DebugConsoleTests(unittest.TestCase):
    def test_write_splits_multiline_and_keeps_kind(self):
        console = DebugConsole()
        console.write("первая\nвторая", "error")
        self.assertEqual(
            list(console.lines),
            [("error", "первая"), ("error", "вторая")],
        )

    def test_buffer_drops_oldest_lines(self):
        console = DebugConsole(max_lines=3)
        for index in range(5):
            console.write(str(index))
        self.assertEqual([line for _kind, line in console.lines], ["2", "3", "4"])

    def test_submit_clears_input_and_records_history(self):
        console = DebugConsole()
        console.insert("help")
        self.assertEqual(console.submit(), "help")
        self.assertEqual(console.input, "")
        self.assertEqual(console.history, ["help"])
        self.assertEqual(console.lines[-1], ("command", "> help"))

    def test_blank_submit_is_ignored(self):
        console = DebugConsole()
        console.insert("   ")
        self.assertIsNone(console.submit())
        self.assertEqual(console.history, [])
        self.assertEqual(len(console.lines), 0)

    def test_duplicate_commands_are_not_repeated_in_history(self):
        console = DebugConsole()
        for text in ("stats", "stats", "help", "stats"):
            console.insert(text)
            console.submit()
        self.assertEqual(console.history, ["stats", "help", "stats"])

    def test_history_navigation_restores_and_clears_input(self):
        console = DebugConsole()
        for text in ("one", "two"):
            console.insert(text)
            console.submit()
        console.history_previous()
        self.assertEqual(console.input, "two")
        console.history_previous()
        self.assertEqual(console.input, "one")
        console.history_next()
        self.assertEqual(console.input, "two")
        console.history_next()
        self.assertEqual(console.input, "")

    def test_history_is_limited(self):
        console = DebugConsole(max_history=2)
        for text in ("one", "two", "three"):
            console.insert(text)
            console.submit()
        self.assertEqual(console.history, ["two", "three"])

    def test_tail_and_scroll(self):
        console = DebugConsole()
        for index in range(10):
            console.write(str(index))
        self.assertEqual(
            [line for _kind, line in console.tail(3)],
            ["7", "8", "9"],
        )
        console.scroll_by(2)
        self.assertEqual(
            [line for _kind, line in console.tail(3)],
            ["5", "6", "7"],
        )
        console.scroll_by(100)
        # Наверху остаётся полная страница, а не одна последняя строка.
        self.assertEqual(
            [line for _kind, line in console.tail(2)], ["0", "1"]
        )
        self.assertEqual(console.scroll, 8)
        console.scroll_by(-100)
        self.assertEqual(console.scroll, 0)
        self.assertEqual([line for _kind, line in console.tail(2)], ["8", "9"])

    def test_tail_keeps_full_page_at_the_top(self):
        console = DebugConsole()
        for index in range(10):
            console.write(str(index))
        console.scroll_by(100)
        self.assertEqual(
            [line for _kind, line in console.tail(4)],
            ["0", "1", "2", "3"],
        )
        self.assertEqual(console.scroll, 6)

    def test_scroll_top_and_bottom_use_visible_page(self):
        console = DebugConsole()
        for index in range(10):
            console.write(str(index))
        console.visible = 3
        console.scroll_top()
        self.assertEqual(
            [line for _kind, line in console.tail(3)], ["0", "1", "2"]
        )
        console.scroll_bottom()
        self.assertEqual(console.scroll, 0)
        self.assertEqual(
            [line for _kind, line in console.tail(3)], ["7", "8", "9"]
        )

    def test_clear_and_toggle(self):
        console = DebugConsole()
        console.write("line")
        console.scroll_by(5)
        self.assertTrue(console.toggle())
        self.assertFalse(console.toggle())
        self.assertEqual(console.scroll, 0)
        console.clear()
        self.assertEqual(len(console.lines), 0)


class ConsolePanelGeometryTests(unittest.TestCase):
    def test_panel_fits_window_with_margins(self):
        left, bottom, width, height = console_panel_rect(1280, 720)
        self.assertEqual((left, bottom), (10.0, 10.0))
        self.assertEqual(width, 1260.0)
        self.assertEqual(height, 320.0)

    def test_panel_height_has_limits(self):
        self.assertEqual(console_panel_rect(800, 200)[3], 180.0)
        self.assertEqual(console_panel_rect(800, 4000)[3], 320.0)

    def test_panel_width_has_minimum(self):
        self.assertEqual(console_panel_rect(80, 600)[2], 100.0)

    def test_point_in_rect(self):
        rect = console_panel_rect(1280, 720)
        self.assertTrue(point_in_rect(640, 100, rect))
        self.assertFalse(point_in_rect(640, 600, rect))
        self.assertTrue(point_in_rect(10, 10, rect))


class BuildDebugCommandTests(unittest.TestCase):
    def test_command_contains_scene_and_debug_flags(self):
        command = build_debug_command("access/scenes/scene1.json", "python.exe")
        self.assertEqual(command[0], "python.exe")
        self.assertTrue(command[1].endswith("render.py"))
        self.assertIn("--debug", command)
        self.assertIn("--no-console", command)
        self.assertEqual(command[command.index("--mode") + 1], "solo")
        scene = command[command.index("--scene") + 1]
        self.assertTrue(Path(scene).is_absolute())
        self.assertTrue(scene.endswith("scene1.json"))

    def test_default_python_is_current_interpreter(self):
        command = build_debug_command("access/scenes/scene1.json")
        self.assertEqual(command[0], sys.executable)


class BuildNetworkCommandTests(unittest.TestCase):
    def test_host_command_contains_network_fields(self):
        command = build_network_command(
            "access/scenes/scene1.json",
            "host",
            host="0.0.0.0",
            port=9000,
            player_name="алёша",
            max_players=4,
            python_executable="python.exe",
        )
        self.assertEqual(command[0], "python.exe")
        self.assertTrue(command[1].endswith("render.py"))
        self.assertEqual(command[command.index("--mode") + 1], "host")
        self.assertEqual(command[command.index("--host") + 1], "0.0.0.0")
        self.assertEqual(command[command.index("--port") + 1], "9000")
        self.assertEqual(command[command.index("--name") + 1], "алёша")
        self.assertEqual(
            command[command.index("--max-players") + 1], "4"
        )
        scene = command[command.index("--scene") + 1]
        self.assertTrue(Path(scene).is_absolute())
        self.assertIn("--debug", command)
        self.assertIn("--no-console", command)

    def test_join_mode_and_defaults(self):
        command = build_network_command("access/scenes/scene1.json", "JOIN")
        self.assertEqual(command[command.index("--mode") + 1], "join")
        self.assertEqual(command[command.index("--host") + 1], "127.0.0.1")
        self.assertEqual(command[command.index("--port") + 1], "7777")
        self.assertEqual(command[command.index("--name") + 1], "player")
        self.assertEqual(command[command.index("--max-players") + 1], "8")

    def test_rejects_invalid_mode_port_and_players(self):
        for mode in ("solo", "", "server"):
            with self.assertRaises(ValueError):
                build_network_command("scene.json", mode)
        for port in (0, 65536, "abc"):
            with self.assertRaises(ValueError):
                build_network_command("scene.json", "host", port=port)
        for players in (0, 65, "many"):
            with self.assertRaises(ValueError):
                build_network_command(
                    "scene.json", "host", max_players=players
                )


class FormatResponseTests(unittest.TestCase):
    def test_scene_status(self):
        text = format_response("scene", {
            "scene": "a.json", "objects": 3, "epoch": 2,
            "mode": "solo", "pending": False,
        }, {"action": "status"})
        self.assertIn("a.json", text)
        self.assertIn("объектов: 3", text)
        self.assertIn("поколение: 2", text)

    def test_scene_load(self):
        text = format_response("scene", {
            "scene": "a.json", "objects": 4, "epoch": 3,
        }, {"action": "load"})
        self.assertIn("Сцена загружена", text)
        self.assertIn("объектов: 4", text)

    def test_error_prefix(self):
        self.assertEqual(
            format_response("scene", {"error": "нет файла"}),
            "Ошибка scene: нет файла",
        )

    def test_stats_and_clear(self):
        self.assertEqual(
            format_response("stats", {"objects": 5, "rendered": 4}),
            "Объектов: 5, отрисовано: 4",
        )
        self.assertEqual(
            format_response(
                "clear", {"removed": 2},
                {"field": "class", "value": "Enemy"},
            ),
            "clear class Enemy: удалено объектов — 2",
        )


if __name__ == "__main__":
    unittest.main()
