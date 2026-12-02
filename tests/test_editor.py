import json
import shutil
import tempfile
import unittest
from pathlib import Path

from pyengine.editor.model import (
    OBJECT_FORM_FIELDS,
    OBJECT_TYPES,
    RECOVERY_VERSION,
    build_recovery,
    clear_recovery,
    read_recovery,
    recovery_document,
    recovery_file_states,
    recovery_scene_matches,
    write_recovery,
    MIN_VIEWPORT_WIDTH,
    PANEL_HIERARCHY,
    PANEL_INSPECTOR,
    PANEL_LEFT,
    PANEL_MIN_WIDTH,
    PANEL_RIGHT,
    PanelLayout,
    EditorDocument,
    EditorTextBuffer,
    component_defaults,
    component_defaults_from_path,
    component_template,
    copy_library_entries,
    create_library_entry,
    default_library_name,
    delete_library_entry,
    duplicate_library_entry,
    filter_assets,
    format_component_value,
    library_kind,
    list_library_directory,
    make_object,
    make_object_from_form,
    parse_component_value,
    parse_number,
    project_relative,
    rename_library_entry,
    resolve_library_path,
    scan_access_assets,
    script_template,
    unique_path,
)
from pyengine.config import PROJECT_DIR
from pyengine.prefabs import resolve_prefab
from pyengine.scene import validate_object_data, validate_scene_hierarchy


class EditorTestCase(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.directory, True)

    def write_json(self, name, data):
        path = Path(self.directory) / name
        path.write_text(json.dumps(data), encoding="utf-8")
        return str(path)

    def prefab(self, name="crate.json", position=(0, 0)):
        return self.write_json(name, {
            "object_type": "static_object",
            "visual": {
                "sprite": "crate.png",
                "position": list(position),
                "scale": 1,
                "rotation": 0,
                "alpha": 1,
            },
            "transform": {
                "polygon": [[-10, -10], [10, -10], [10, 10], [-10, 10]]
            },
        })

    def load_scene(self, objects):
        return EditorDocument.load(self.write_json("scene.json", objects))


class EditorDocumentTests(EditorTestCase):
    def test_load_scene_and_labels(self):
        document = self.load_scene([
            {
                "object_type": "static_object",
                "id": {"name": "wall", "class": "Wall", "type": "static_object"},
                "visual": {
                    "sprite": "None", "position": [0, 0], "scale": 1,
                    "rotation": 0, "alpha": 1,
                },
            },
            {"object_type": "background_object", "visual": {
                "sprite": "None", "position": [4, 5], "scale": 1,
                "rotation": 0, "alpha": 1,
            }},
        ])

        self.assertTrue(document.is_scene)
        self.assertEqual(document.object_count(), 2)
        self.assertEqual(document.label(0), "wall")
        self.assertEqual(document.subtitle(0), "Wall")
        self.assertEqual(document.label(1), "background_object #2")
        self.assertEqual(document.position(1), (4.0, 5.0))

    def test_move_writes_visual_position(self):
        document = self.load_scene([
            {
                "object_type": "static_object",
                "id": {"name": "wall", "class": "Wall", "type": "static_object"},
                "visual": {
                    "sprite": "None", "position": [1, 2], "scale": 1,
                    "rotation": 0, "alpha": 1,
                },
            },
        ])

        self.assertTrue(document.set_position(0, 10, 20))

        self.assertEqual(document.position(0), (10.0, 20.0))
        self.assertEqual(document.entry(0)["visual"]["position"], [10, 20])
        self.assertTrue(document.dirty)

    def test_prefab_instance_override_and_clear(self):
        prefab_path = self.prefab()
        document = self.load_scene([
            {
                "prefab": prefab_path,
                "id": {"name": "crate_01", "class": "Crate", "type": "static_object"},
            },
        ])

        self.assertEqual(document.position(0), (0.0, 0.0))
        self.assertFalse(document.has_override(0, "visual.position"))

        document.set_position(0, 7, 8)

        self.assertEqual(document.entry(0)["visual"]["position"], [7, 8])
        self.assertEqual(document.position(0), (7.0, 8.0))
        self.assertTrue(document.has_override(0, "visual.position"))

        # Убираем override — возвращается позиция из префаба.
        self.assertTrue(document.clear_field(0, ("visual", "position")))
        self.assertNotIn("visual", document.entry(0))
        self.assertEqual(document.position(0), (0.0, 0.0))
        self.assertEqual(document.entry(0)["prefab"], prefab_path)

    def test_undo_redo(self):
        document = self.load_scene([
            {
                "object_type": "static_object",
                "id": {"name": "wall", "class": "Wall", "type": "static_object"},
                "visual": {
                    "sprite": "None", "position": [0, 0], "scale": 1,
                    "rotation": 0, "alpha": 1,
                },
            },
        ])

        document.set_position(0, 5, 5)
        document.set_position(0, 9, 9)
        self.assertEqual(document.position(0), (9.0, 9.0))

        self.assertTrue(document.undo())
        self.assertEqual(document.position(0), (5.0, 5.0))
        self.assertTrue(document.undo())
        self.assertEqual(document.position(0), (0.0, 0.0))
        self.assertFalse(document.undo())

        self.assertTrue(document.redo())
        self.assertEqual(document.position(0), (5.0, 5.0))

    def test_delete_and_duplicate(self):
        document = self.load_scene([
            {
                "object_type": "static_object",
                "id": {"name": "a", "class": "A", "type": "static_object"},
                "visual": {
                    "sprite": "None", "position": [0, 0], "scale": 1,
                    "rotation": 0, "alpha": 1,
                },
            },
            {
                "object_type": "static_object",
                "id": {"name": "b", "class": "B", "type": "static_object"},
                "visual": {
                    "sprite": "None", "position": [10, 0], "scale": 1,
                    "rotation": 0, "alpha": 1,
                },
            },
        ])

        document.selection = [0]
        created = document.duplicate()

        self.assertEqual(created, [1])
        self.assertEqual(document.object_count(), 3)
        self.assertEqual(document.label(1), "a_copy")
        self.assertEqual(document.selection, [1])

        removed = document.delete([0, 2])

        self.assertEqual(removed, 2)
        self.assertEqual(document.object_count(), 1)
        self.assertEqual(document.label(0), "a_copy")

    def test_duplicate_prefab_instance_overrides_name(self):
        prefab_path = self.prefab()
        document = self.load_scene([
            {
                "prefab": prefab_path,
                "id": {"name": "crate", "class": "Crate", "type": "static_object"},
            },
        ])

        document.duplicate([0])

        self.assertEqual(document.label(1), "crate_copy")
        self.assertEqual(document.entry(1)["id"]["name"], "crate_copy")
        self.assertEqual(document.entry(1)["prefab"], prefab_path)

    def test_add_new_object_is_valid_for_every_type(self):
        document = EditorDocument.new()

        for object_type in OBJECT_TYPES:
            index = document.add_new_object(object_type, x=index_offset(object_type), y=0)
            data = document.view(index)
            validate_object_data(data)
            self.assertEqual(data["object_type"], object_type)

        self.assertEqual(document.object_count(), len(OBJECT_TYPES))

    def test_add_prefab_instance_places_override(self):
        prefab_path = self.prefab()
        document = EditorDocument.new()

        index = document.add_prefab_instance(prefab_path, 12, -4)

        entry = document.entry(index)
        self.assertEqual(Path(entry["prefab"]), Path(prefab_path).resolve())
        self.assertEqual(entry["id"]["name"], "crate")
        self.assertEqual(entry["id"]["class"], "crate")
        self.assertEqual(entry["id"]["type"], "static_object")
        self.assertEqual(entry["visual"]["position"], [12.0, -4.0])
        validate_object_data(document.view(index))

        second = document.add_prefab_instance(Path(prefab_path), 0, 0)
        self.assertEqual(document.label(second), "crate_2")

    def test_make_object_validates(self):
        for object_type in OBJECT_TYPES:
            validate_object_data(make_object(object_type, "probe", "Probe", 1, 2))

    def test_make_object_component_set_per_type(self):
        expected = {
            "static_object": {"id", "visual", "transform"},
            "dynamic_object": {"id", "visual", "transform"},
            "background_object": {"visual"},
            "camera": {"id", "visual"},
            "manager": {"id", "scripting"},
            "trigger_object": {"id", "scripting", "trigger"},
        }

        for object_type in OBJECT_TYPES:
            data = make_object(object_type, "probe", "Probe", 1, 2)
            self.assertEqual(
                set(data) - {"object_type"},
                expected[object_type],
                object_type,
            )

    def test_make_object_applies_layer_and_sprite(self):
        for object_type in (
            "static_object",
            "dynamic_object",
            "background_object",
            "camera",
        ):
            data = make_object(
                object_type,
                "probe",
                "Probe",
                3,
                4,
                layer=7,
                sprite="access/resources/img.png",
            )
            validate_object_data(data)
            self.assertEqual(data["visual"]["layer"], 7.0)
            self.assertEqual(
                data["visual"]["sprite"], "access/resources/img.png"
            )
            self.assertEqual(data["visual"]["position"], [3.0, 4.0])

    def test_make_object_with_scripts_adds_scripting(self):
        for object_type in ("static_object", "dynamic_object", "manager"):
            data = make_object(
                object_type,
                "probe",
                "Probe",
                scripts=["access/scripts/probe.py"],
            )
            validate_object_data(data)
            self.assertEqual(
                data["scripting"]["scripts"],
                ["access/scripts/probe.py"],
                object_type,
            )

        # Без скриптов у визуальных объектов нет пустого блока scripting.
        for object_type in ("static_object", "dynamic_object"):
            data = make_object(object_type, "probe", "Probe")
            self.assertNotIn("scripting", data, object_type)

    def test_make_object_from_form_reads_scripts(self):
        static = make_object_from_form("static_object", {
            "name": "probe",
            "class": "Probe",
            "x": "1",
            "y": "2",
            "scripts": "access/scripts/a.py, access/scripts/b.py",
        })
        validate_object_data(static)
        self.assertEqual(
            static["scripting"]["scripts"],
            ["access/scripts/a.py", "access/scripts/b.py"],
        )

        manager = make_object_from_form("manager", {
            "name": "director",
            "class": "Director",
            "scripts": "access/scripts/director.py",
        })
        validate_object_data(manager)
        self.assertEqual(
            manager["scripting"]["scripts"],
            ["access/scripts/director.py"],
        )

    def test_set_components_adds_and_removes_without_losing_properties(self):
        document = self.load_scene([
            {
                "object_type": "static_object",
                "id": {"name": "wall", "class": "Wall", "type": "static_object"},
                "visual": {
                    "sprite": "None", "position": [0, 0], "scale": 1,
                    "rotation": 0, "alpha": 1,
                },
                "rotate_on_click": {"degrees": 90},
            },
        ])

        self.assertFalse(document.set_components(0, ["rotate_on_click"]))
        self.assertTrue(
            document.set_components(0, ["rotate_on_click", "stress_mover"])
        )
        entry = document.entry(0)
        self.assertEqual(entry["rotate_on_click"], {"degrees": 90})
        self.assertEqual(entry["stress_mover"], {})

        self.assertTrue(document.set_components(0, []))
        self.assertNotIn("rotate_on_click", document.entry(0))
        self.assertNotIn("stress_mover", document.entry(0))

        with self.assertRaises(ValueError):
            document.set_components(0, ["bad-name"])
        with self.assertRaises(ValueError):
            document.set_components(0, ["visual"])

    def test_component_defaults_read_literal_class_attributes(self):
        path = Path(self.directory) / "probe.py"
        path.write_text(
            "\n".join([
                "from pyengine import Component",
                "",
                "class probe(Component):",
                "    degrees = 45",
                "    title = 'probe'",
                "    enabled = True",
                "    ratio = 0.5",
                "    items = [1, 2]",
                "    settings = {'a': 1}",
                "    nothing = None",
                "    _private = 3",
                "    GameObject = 4",
                "    computed = len(items)",
                "",
                "    def method(self):",
                "        return 1",
            ]),
            encoding="utf-8",
        )
        self.assertEqual(
            component_defaults_from_path(path),
            {
                "degrees": 45,
                "title": "probe",
                "enabled": True,
                "ratio": 0.5,
                "items": [1, 2],
                "settings": {"a": 1},
                "nothing": None,
            },
        )
        self.assertEqual(
            component_defaults("rotate_on_click"), {"degrees": 45}
        )

    def test_component_properties_write_only_non_default_values(self):
        document = self.load_scene([
            {
                "object_type": "static_object",
                "id": {"name": "wall", "class": "Wall", "type": "static_object"},
                "visual": {
                    "sprite": "None", "position": [0, 0], "scale": 1,
                    "rotation": 0, "alpha": 1,
                },
                "rotate_on_click": {"degrees": 90},
            },
        ])
        defaults = component_defaults("rotate_on_click")
        self.assertEqual(
            document.component_values(0, "rotate_on_click"),
            {"degrees": 90},
        )
        self.assertTrue(
            document.has_component_property(0, "rotate_on_click", "degrees")
        )

        self.assertTrue(document.set_component_properties(
            0, "rotate_on_click", {"degrees": 45}, defaults
        ))
        self.assertFalse(
            document.has_component_property(0, "rotate_on_click", "degrees")
        )
        self.assertEqual(document.entry(0)["rotate_on_click"], {})
        self.assertEqual(
            document.component_values(0, "rotate_on_click"),
            {"degrees": 45},
        )

        self.assertTrue(document.undo())
        self.assertEqual(document.entry(0)["rotate_on_click"], {"degrees": 90})

        self.assertFalse(document.set_component_properties(
            0, "rotate_on_click", {"degrees": 90}, defaults
        ))
        self.assertTrue(document.set_component_properties(
            0, "rotate_on_click", {"degrees": 180}, defaults
        ))
        self.assertEqual(
            document.entry(0)["rotate_on_click"], {"degrees": 180}
        )
        self.assertTrue(
            document.clear_component_property(0, "rotate_on_click", "degrees")
        )
        self.assertEqual(document.entry(0)["rotate_on_click"], {})

    def test_component_values_respect_prefab_defaults(self):
        prefab_path = self.write_json("spinner.json", {
            "object_type": "static_object",
            "visual": {
                "sprite": "None", "position": [0, 0], "scale": 1,
                "rotation": 0, "alpha": 1,
            },
            "rotate_on_click": {"degrees": 90},
        })
        document = self.load_scene([
            {"prefab": prefab_path},
        ])
        defaults = component_defaults("rotate_on_click")
        base = document.component_base_values(0, "rotate_on_click")
        self.assertEqual(base["degrees"], 90)
        self.assertEqual(
            document.component_values(0, "rotate_on_click")["degrees"], 90
        )

        # Значение по умолчанию класса отличается от значения префаба,
        # поэтому оно должно быть записано явно.
        self.assertTrue(document.set_component_properties(
            0, "rotate_on_click", {"degrees": 45}, base
        ))
        self.assertEqual(
            document.entry(0)["rotate_on_click"], {"degrees": 45}
        )
        # Совпадение с префабом убирает override экземпляра.
        self.assertTrue(document.set_component_properties(
            0, "rotate_on_click", {"degrees": 90}, base
        ))
        self.assertEqual(document.entry(0)["rotate_on_click"], {})

    def test_component_value_format_and_parse(self):
        cases = [
            (True, "true"),
            (False, "false"),
            (45, "45"),
            (1.5, "1.5"),
            ("text", "text"),
            (None, "None"),
            ([1, 2], "[1, 2]"),
            ({"a": 1}, '{"a": 1}'),
        ]
        for value, text in cases:
            self.assertEqual(format_component_value(value), text)
            self.assertEqual(parse_component_value(text, value), value)

        self.assertTrue(parse_component_value("да", False))
        self.assertFalse(parse_component_value("нет", True))
        self.assertTrue(parse_component_value("1", False))
        self.assertEqual(parse_component_value("2,5", 0.0), 2.5)
        with self.assertRaises(ValueError):
            parse_component_value("maybe", True)
        with self.assertRaises(ValueError):
            parse_component_value("abc", 0)

    def test_parse_number_accepts_device_specific_input(self):
        self.assertEqual(parse_number("1,5"), 1.5)
        self.assertEqual(parse_number(" 2.25 "), 2.25)
        self.assertEqual(parse_number("\u22123,5"), -3.5)
        self.assertEqual(parse_number("1 000,5"), 1000.5)
        self.assertEqual(parse_number("1  000,5"), 1000.5)
        self.assertEqual(parse_number("1\u00a0000,5"), 1000.5)

        for text in ("", "abc", "1,2,3", "nan", "inf"):
            with self.assertRaises(ValueError):
                parse_number(text)
        with self.assertRaisesRegex(ValueError, "X: нужно число"):
            parse_number("abc", "X")

    def test_object_form_fields_cover_every_type(self):
        self.assertEqual(set(OBJECT_FORM_FIELDS), set(OBJECT_TYPES))

        common = ("name", "class", "x", "y", "layer", "sprite")
        with_scripts = common + ("scripts",)
        for object_type in ("static_object", "dynamic_object"):
            self.assertEqual(OBJECT_FORM_FIELDS[object_type], with_scripts)
        self.assertEqual(OBJECT_FORM_FIELDS["camera"], common)
        self.assertEqual(
            OBJECT_FORM_FIELDS["background_object"],
            ("x", "y", "layer", "sprite"),
        )
        self.assertEqual(
            OBJECT_FORM_FIELDS["manager"],
            ("name", "class", "scripts"),
        )
        self.assertEqual(
            OBJECT_FORM_FIELDS["trigger_object"],
            ("name", "class", "x", "y", "scripts"),
        )

    def test_make_object_from_form_ignores_hidden_fields(self):
        # У менеджера видны только имя и класс.
        manager = make_object_from_form("manager", {
            "name": "probe",
            "class": "Probe",
            "x": "not-a-number",
            "y": "not-a-number",
            "layer": "not-a-number",
            "sprite": "sprites/probe.png",
        })
        validate_object_data(manager)
        self.assertEqual(set(manager), {"object_type", "id", "scripting"})

        # У фона нет identity: имя и класс не читаются.
        background = make_object_from_form("background_object", {
            "name": "stale name",
            "class": "Stale",
            "x": "1",
            "y": "2",
            "layer": "3",
            "sprite": "",
        })
        validate_object_data(background)
        self.assertEqual(set(background), {"object_type", "visual"})
        self.assertEqual(background["visual"]["position"], [1.0, 2.0])
        self.assertEqual(background["visual"]["layer"], 3.0)
        self.assertEqual(background["visual"]["sprite"], "None")

        # У триггера видны X/Y и скрипты, но слой и спрайт скрыты.
        trigger = make_object_from_form("trigger_object", {
            "name": "zone",
            "class": "Zone",
            "x": "12",
            "y": "34",
            "layer": "not-a-number",
            "sprite": "sprites/zone.png",
            "scripts": "access/scripts/zone.py, access/scripts/score.py",
        })
        validate_object_data(trigger)
        self.assertEqual(
            set(trigger), {"object_type", "id", "scripting", "trigger"}
        )
        self.assertEqual(trigger["trigger"]["position"], [12.0, 34.0])
        self.assertEqual(
            trigger["scripting"]["scripts"],
            ["access/scripts/zone.py", "access/scripts/score.py"],
        )

    def test_make_object_from_form_applies_visible_fields(self):
        data = make_object_from_form("static_object", {
            "name": "wall",
            "class": "Wall",
            "x": "1,5",
            "y": "2",
            "layer": "3",
            "sprite": "access/resources/img.png",
        })

        validate_object_data(data)
        self.assertEqual(data["id"], {
            "name": "wall", "class": "Wall", "type": "static_object",
        })
        self.assertEqual(data["visual"]["position"], [1.5, 2.0])
        self.assertEqual(data["visual"]["layer"], 3.0)
        self.assertEqual(
            data["visual"]["sprite"], "access/resources/img.png"
        )

    def test_prefab_template_without_id_validates(self):
        for object_type in ("static_object", "camera", "manager"):
            data = make_object(object_type, "template", "Template")
            data.pop("id")
            path = self.write_json(f"{object_type}.json", data)
            document = EditorDocument.load(path)

            self.assertTrue(document.is_prefab)
            self.assertEqual(document.validate(), [])
            document.save()

    def test_hit_test_prefers_upper_layer(self):
        def wall(name, layer):
            return {
                "object_type": "static_object",
                "id": {"name": name, "class": "Wall", "type": "static_object"},
                "visual": {
                    "sprite": "None", "position": [0, 0], "scale": 1,
                    "rotation": 0, "alpha": 1, "layer": layer,
                },
                "transform": {
                    "polygon": [[-20, -20], [20, -20], [20, 20], [-20, 20]]
                },
            }

        document = self.load_scene([wall("low", 0), wall("high", 5)])

        self.assertEqual(document.hit_test(1, 1), 1)
        self.assertEqual(document.hit_test(500, 500), None)

    def test_hit_test_box_uses_bounds(self):
        document = self.load_scene([
            {
                "object_type": "static_object",
                "id": {"name": "left", "class": "A", "type": "static_object"},
                "visual": {
                    "sprite": "None", "position": [-100, 0], "scale": 1,
                    "rotation": 0, "alpha": 1,
                },
            },
            {
                "object_type": "static_object",
                "id": {"name": "right", "class": "A", "type": "static_object"},
                "visual": {
                    "sprite": "None", "position": [100, 0], "scale": 1,
                    "rotation": 0, "alpha": 1,
                },
            },
        ])

        self.assertEqual(document.hit_test_box(-120, -20, -80, 20), [0])
        self.assertEqual(document.hit_test_box(-1000, -1000, 1000, 1000), [0, 1])

    def test_trigger_position_and_geometry(self):
        document = self.load_scene([
            {
                "object_type": "trigger_object",
                "id": {"name": "zone", "class": "Zone", "type": "trigger_object"},
                "trigger": {
                    "polygon": [[-10, -10], [10, -10], [10, 10], [-10, 10]],
                    "position": [5, 6],
                    "activates": {},
                },
            },
        ])

        self.assertEqual(document.position(0), (5.0, 6.0))
        self.assertEqual(document.bounds(0), (-5.0, -4.0, 15.0, 16.0))

        document.set_position(0, 100, 200)

        self.assertEqual(document.entry(0)["trigger"]["position"], [100, 200])

    def test_default_contour_turns_into_transform_on_first_edit(self):
        document = self.load_scene([
            {
                "object_type": "static_object",
                "id": {"name": "wall", "class": "Wall", "type": "static_object"},
                "visual": {
                    "sprite": "None", "position": [0, 0], "scale": 1,
                    "rotation": 0, "alpha": 1,
                },
            },
        ])

        polygon = document.polygon(0)
        self.assertEqual(len(polygon), 4)
        self.assertIsNone(document.polygon_problem(0))
        self.assertNotIn("transform", document.entry(0))

        self.assertTrue(document.set_polygon_vertex(0, 0, -20, -20))

        self.assertIn("transform", document.entry(0))
        self.assertEqual(len(document.polygon(0)), 4)
        self.assertIsNone(document.polygon_problem(0))
        validate_object_data(document.view(0))

        document.undo()
        self.assertNotIn("transform", document.entry(0))

    def test_nonconvex_contour_edit_is_allowed_with_problem(self):
        document = self.load_scene([
            {
                "object_type": "static_object",
                "id": {"name": "wall", "class": "Wall", "type": "static_object"},
                "visual": {
                    "sprite": "None", "position": [0, 0], "scale": 1,
                    "rotation": 0, "alpha": 1,
                },
                "transform": {
                    "polygon": [[-10, -10], [10, -10], [10, 10], [-10, 10]]
                },
            },
        ])
        before = document.polygon(0)
        self.assertIsNone(document.polygon_problem(0))

        self.assertTrue(document.set_polygon_vertex(0, 0, 100, 0))

        self.assertNotEqual(document.polygon(0), before)
        self.assertIn("выпукл", document.polygon_problem(0))
        self.assertTrue(document.validate())

        document.undo()
        self.assertEqual(document.polygon(0), before)
        self.assertIsNone(document.polygon_problem(0))

    def test_polygon_editing_still_rejects_broken_structure(self):
        document = self.load_scene([
            {
                "object_type": "static_object",
                "id": {"name": "wall", "class": "Wall", "type": "static_object"},
                "visual": {
                    "sprite": "None", "position": [0, 0], "scale": 1,
                    "rotation": 0, "alpha": 1,
                },
                "transform": {
                    "polygon": [[-10, -10], [10, -10], [10, 10], [-10, 10]]
                },
            },
        ])

        with self.assertRaisesRegex(ValueError, "трёх вершин"):
            document.set_polygon(0, [[-10, -10], [10, -10]])
        with self.assertRaisesRegex(ValueError, "парой"):
            document.set_polygon(0, [[-10, -10], [10, -10], [10, 10, 20]])

    def test_insert_and_delete_contour_vertices(self):
        document = self.load_scene([
            {
                "object_type": "trigger_object",
                "id": {"name": "zone", "class": "Zone", "type": "trigger_object"},
                "trigger": {
                    "polygon": [[-10, -10], [10, -10], [10, 10], [-10, 10]],
                    "position": [5, 6],
                    "activates": {},
                },
            },
        ])

        self.assertTrue(document.insert_polygon_vertex(0, 0, 0, -10))

        self.assertEqual(len(document.polygon(0)), 5)
        self.assertEqual(document.polygon(0)[1], (0.0, -10.0))
        self.assertEqual(len(document.entry(0)["trigger"]["polygon"]), 5)
        validate_object_data(document.view(0))

        self.assertTrue(document.delete_polygon_vertex(0, 1))
        self.assertEqual(len(document.polygon(0)), 4)

        document.delete_polygon_vertex(0, 0)
        self.assertEqual(len(document.polygon(0)), 3)
        with self.assertRaisesRegex(ValueError, "трёх"):
            document.delete_polygon_vertex(0, 0)
        self.assertEqual(len(document.polygon(0)), 3)

    def test_world_to_local_respects_rotation_and_scale(self):
        document = self.load_scene([
            {
                "object_type": "static_object",
                "id": {"name": "wall", "class": "Wall", "type": "static_object"},
                "visual": {
                    "sprite": "None", "position": [10, 20], "scale": 2,
                    "rotation": 90, "alpha": 1,
                },
                "transform": {
                    "polygon": [[-10, -10], [10, -10], [10, 10], [-10, 10]]
                },
            },
        ])

        local = document.world_to_local(0, 2, 26)

        self.assertAlmostEqual(local[0], 3.0)
        self.assertAlmostEqual(local[1], 4.0)

        outward = document.world_to_local(0, 38, -8)
        self.assertAlmostEqual(outward[0], -14.0)
        self.assertAlmostEqual(outward[1], -14.0)

        self.assertTrue(
            document.set_polygon_vertex(0, 0, *outward)
        )
        self.assertEqual(document.polygon(0)[0], (-14.0, -14.0))

    def test_trigger_filter_set_and_clear(self):
        document = self.load_scene([
            {
                "object_type": "trigger_object",
                "id": {"name": "zone", "class": "Zone", "type": "trigger_object"},
                "trigger": {
                    "polygon": [[-10, -10], [10, -10], [10, 10], [-10, 10]],
                    "activates": {"class": ["Player"]},
                },
                "scripting": {"scripts": ["access/scripts/zone.py"]},
            },
        ])

        self.assertEqual(document.trigger_filters(0), {"class": ["Player"]})

        document.set_trigger_filter(0, "name", ["runner", "hero"])
        document.set_trigger_filter(0, "layer", ["1", "2"])

        filters = document.trigger_filters(0)
        self.assertEqual(filters["class"], ["Player"])
        self.assertEqual(filters["name"], ["runner", "hero"])
        self.assertEqual(filters["layer"], [1.0, 2.0])
        validate_object_data(document.view(0))

        self.assertTrue(document.set_trigger_filter(0, "class", []))
        self.assertNotIn("class", document.trigger_filters(0))
        self.assertNotIn(
            "class", document.entry(0)["trigger"]["activates"]
        )

        with self.assertRaisesRegex(ValueError, "фильтра"):
            document.set_trigger_filter(0, "team", ["red"])

    def test_trigger_filter_clears_last_key(self):
        document = self.load_scene([
            {
                "object_type": "trigger_object",
                "id": {"name": "zone", "class": "Zone", "type": "trigger_object"},
                "trigger": {
                    "polygon": [[-10, -10], [10, -10], [10, 10], [-10, 10]],
                    "activates": {"class": ["Player"]},
                },
            },
        ])

        self.assertTrue(document.set_trigger_filter(0, "class", ""))

        self.assertEqual(document.trigger_filters(0), {})
        self.assertNotIn("activates", document.entry(0)["trigger"])
        validate_object_data(document.view(0))

    def test_create_prefab_extracts_object(self):
        document = self.load_scene([
            {
                "object_type": "static_object",
                "id": {"name": "crate", "class": "Crate", "type": "static_object"},
                "visual": {
                    "sprite": "crate.png", "position": [10, 20], "scale": 1,
                    "rotation": 0, "alpha": 1,
                },
                "transform": {
                    "polygon": [[-8, -8], [8, -8], [8, 8], [-8, 8]]
                },
            },
        ])
        target = Path(self.directory) / "prefabs" / "crate.json"

        relative = document.create_prefab(0, str(target))

        stored = json.loads(target.read_text(encoding="utf-8"))
        self.assertEqual(stored["visual"]["sprite"], "crate.png")
        self.assertEqual(document.entry(0)["prefab"], relative)
        self.assertEqual(document.entry(0)["visual"]["position"], [10, 20])
        self.assertEqual(
            document.view(0)["visual"]["position"], [10, 20]
        )

    def test_create_prefab_rejects_existing_file(self):
        document = self.load_scene([
            {
                "object_type": "static_object",
                "id": {"name": "crate", "class": "Crate", "type": "static_object"},
                "visual": {
                    "sprite": "None", "position": [0, 0], "scale": 1,
                    "rotation": 0, "alpha": 1,
                },
            },
        ])
        target = self.write_json("busy.json", {})

        with self.assertRaisesRegex(ValueError, "уже существует"):
            document.create_prefab(0, target)

    def test_unique_name(self):
        document = self.load_scene([
            {
                "object_type": "static_object",
                "id": {"name": "object", "class": "A", "type": "static_object"},
                "visual": {
                    "sprite": "None", "position": [0, 0], "scale": 1,
                    "rotation": 0, "alpha": 1,
                },
            },
            {
                "object_type": "static_object",
                "id": {"name": "object_2", "class": "A", "type": "static_object"},
                "visual": {
                    "sprite": "None", "position": [0, 0], "scale": 1,
                    "rotation": 0, "alpha": 1,
                },
            },
        ])

        self.assertEqual(document.unique_name("object"), "object_3")
        self.assertEqual(document.unique_name("other"), "other")

    def test_parent_hierarchy_rows_and_group_drag(self):
        document = self.load_scene([
            make_object("static_object", "root", "Root", 0, 0),
            make_object("static_object", "child", "Child", 10, 0),
            make_object("static_object", "other", "Other", 20, 0),
        ])

        self.assertTrue(document.set_parent(1, 0))
        self.assertEqual(document.parent_name(1), "root")
        self.assertEqual(document.parent_index(1), 0)
        self.assertEqual(document.children(0), [1])
        self.assertEqual(document.descendants(0), [1])
        self.assertEqual(document.hierarchy_rows(), [(0, 0), (1, 1), (2, 0)])
        self.assertEqual(document.drag_indices([0]), [0, 1])
        self.assertEqual(document.validate(), [])

    def test_parent_rejects_cycle_and_missing_name(self):
        document = self.load_scene([
            make_object("static_object", "root", "Root"),
            make_object("static_object", "child", "Child"),
        ])
        document.set_parent(1, 0)

        with self.assertRaises(ValueError):
            document.set_parent(0, 1)
        with self.assertRaises(ValueError):
            document.set_parent(0, 0)
        with self.assertRaises(ValueError):
            document.set_parent_name(0, "missing")

        self.assertEqual(document.parent_name(0), None)

    def test_delete_removes_descendants(self):
        document = self.load_scene([
            make_object("static_object", "root", "Root"),
            make_object("static_object", "child", "Child"),
            make_object("static_object", "other", "Other"),
        ])
        document.set_parent(1, 0)

        self.assertEqual(document.delete([0]), 2)
        self.assertEqual(document.object_count(), 1)
        self.assertEqual(document.label(0), "other")

    def test_duplicate_subtree_remaps_parent(self):
        document = self.load_scene([
            make_object("static_object", "root", "Root"),
            make_object("static_object", "child", "Child"),
            make_object("static_object", "other", "Other"),
        ])
        document.set_parent(1, 0)

        created = document.duplicate([0])

        self.assertEqual(created, [2, 3])
        self.assertEqual(document.label(2), "root_copy")
        self.assertEqual(document.label(3), "child_copy")
        self.assertEqual(document.parent_name(3), "root_copy")
        self.assertEqual(document.parent_name(2), None)
        self.assertEqual(document.object_count(), 5)

    def test_validate_reports_broken_parent_link(self):
        broken = make_object("static_object", "child", "Child")
        broken["parent"] = "missing"
        document = EditorDocument(None, [
            make_object("static_object", "root", "Root"),
            broken,
        ])

        errors = document.validate()

        self.assertTrue(any("не найден" in error for error in errors), errors)

    def test_scene_hierarchy_rejects_cycle(self):
        first = make_object("static_object", "first", "First")
        second = make_object("static_object", "second", "Second")
        first["parent"] = "second"
        second["parent"] = "first"

        with self.assertRaises(ValueError):
            validate_scene_hierarchy([first, second])

    def test_save_roundtrip_and_dirty(self):
        scene_path = self.write_json("scene.json", [])
        document = EditorDocument.load(scene_path)
        document.add_new_object("static_object", 1, 2)

        self.assertTrue(document.dirty)
        saved = document.save()

        self.assertEqual(saved, Path(scene_path).resolve())
        self.assertFalse(document.dirty)
        reopened = EditorDocument.load(scene_path)
        self.assertEqual(reopened.object_count(), 1)
        self.assertEqual(reopened.position(0), (1.0, 2.0))

    def test_save_rejects_invalid_scene_without_force(self):
        scene_path = self.write_json("scene.json", [
            {"object_type": "nonsense", "id": {"name": "x", "class": "X"}},
        ])
        document = EditorDocument.load(scene_path)

        with self.assertRaisesRegex(ValueError, "не проходит проверку"):
            document.save()

        document.save(force=True)
        self.assertFalse(document.dirty)

    def test_validate_reports_missing_prefab(self):
        document = EditorDocument.load(self.write_json("scene.json", [
            {"prefab": str(Path(self.directory) / "missing.json")},
        ]))

        errors = document.validate()

        self.assertEqual(len(errors), 1)
        self.assertIn("не найден", errors[0])

    def test_prefab_document_rejects_scene_operations(self):
        document = EditorDocument(
            None,
            make_object("dynamic_object", "probe"),
            kind="prefab",
        )

        self.assertTrue(document.is_prefab)
        self.assertEqual(document.object_count(), 1)
        self.assertEqual(document.label(0), "probe")
        with self.assertRaises(ValueError):
            document.delete()
        with self.assertRaises(ValueError):
            document.duplicate()
        with self.assertRaises(ValueError):
            document.add_new_object("static_object")

    def test_selection_toggle(self):
        document = self.load_scene([
            make_object("static_object", "a"),
            make_object("static_object", "b"),
        ])

        document.select(0)
        document.select(1, add=True)
        self.assertEqual(document.selection, [0, 1])

        document.select(0, add=True)
        self.assertEqual(document.selection, [1])

        document.select_all()
        self.assertEqual(document.selection, [0, 1])

        document.select(99)
        self.assertEqual(document.selection, [])

    def test_resolve_prefab_view_matches_engine(self):
        prefab_path = self.prefab()
        instance = {
            "prefab": prefab_path,
            "id": {"name": "crate", "class": "Crate", "type": "static_object"},
            "visual": {"position": [3, 4]},
        }
        document = EditorDocument.load(self.write_json("scene.json", [instance]))

        self.assertEqual(document.view(0), resolve_prefab(instance))


class AssetScanTests(EditorTestCase):
    def test_scan_finds_scripts_components_and_images(self):
        root = Path(self.directory) / "access"
        (root / "scripts" / "nested").mkdir(parents=True)
        (root / "components" / "nested").mkdir(parents=True)
        (root / "resources").mkdir(parents=True)
        (root / "scripts" / "main.py").write_text("", encoding="utf-8")
        (root / "scripts" / "nested" / "npc.py").write_text("", encoding="utf-8")
        (root / "components" / "spin.py").write_text("", encoding="utf-8")
        (root / "components" / "nested" / "inner.py").write_text(
            "", encoding="utf-8"
        )
        (root / "resources" / "sprite.PNG").write_text("", encoding="utf-8")
        (root / "notes.txt").write_text("", encoding="utf-8")

        assets = scan_access_assets(root)

        self.assertEqual(
            {Path(path).name for path in assets["scripts"]},
            {"main.py", "npc.py", "spin.py", "inner.py"},
        )
        self.assertEqual(
            [Path(path).name for path in assets["components"]],
            ["spin.py"],
        )
        self.assertEqual(
            [Path(path).name for path in assets["images"]],
            ["sprite.PNG"],
        )

    def test_filter_assets_matches_every_word(self):
        paths = [
            "access/scripts/npc.py",
            "access/resources/spin.png",
            "access/components/spin.py",
        ]

        self.assertEqual(filter_assets(paths, ""), paths)
        self.assertEqual(
            filter_assets(paths, "spin"),
            ["access/resources/spin.png", "access/components/spin.py"],
        )
        self.assertEqual(filter_assets(paths, "npc py"), ["access/scripts/npc.py"])
        self.assertEqual(filter_assets(paths, "missing"), [])


class AssetLibraryTests(EditorTestCase):
    def project_temp_dir(self):
        access = PROJECT_DIR / "access"
        access.mkdir(parents=True, exist_ok=True)
        directory = Path(
            tempfile.mkdtemp(prefix="editor_library_", dir=access)
        )
        self.addCleanup(shutil.rmtree, directory, True)
        return directory

    def test_library_kind_detects_engine_files(self):
        base = Path(self.directory) / "access"
        (base / "scripts" / "nested").mkdir(parents=True)
        (base / "components").mkdir(parents=True)
        (base / "scenes").mkdir(parents=True)
        (base / "prefabs").mkdir(parents=True)
        (base / "resources").mkdir(parents=True)

        self.assertEqual(library_kind(base / "scripts"), "folder")
        self.assertEqual(library_kind(base / "scripts" / "hero.py"), "script")
        self.assertEqual(
            library_kind(base / "components" / "spin.py"), "component"
        )
        self.assertEqual(library_kind(base / "scenes" / "level.json"), "scene")
        self.assertEqual(
            library_kind(base / "prefabs" / "crate.json"), "prefab"
        )
        self.assertEqual(
            library_kind(base / "resources" / "img.PNG"), "image"
        )
        self.assertEqual(library_kind(base / "notes.txt"), "file")

    def test_list_directory_sorts_folders_first(self):
        root = Path(self.directory)
        for name in ("b.py", "a.py", "z.txt"):
            (root / name).write_text("", encoding="utf-8")
        for name in ("Zeta", "alpha"):
            (root / name).mkdir()
        (root / "__pycache__").mkdir()
        (root / "stale.pyc").write_text("", encoding="utf-8")

        entries = list_library_directory(root)

        self.assertEqual(
            [entry["name"] for entry in entries],
            ["alpha", "Zeta", "a.py", "b.py", "z.txt"],
        )
        self.assertTrue(entries[0]["is_dir"])
        self.assertEqual(entries[-1]["kind"], "file")

    def test_create_standard_entries(self):
        root = Path(self.directory) / "access"
        scripts = root / "scripts"
        components = root / "components"
        scenes = root / "scenes"
        prefabs = root / "prefabs"

        script = create_library_entry(scripts, "script", "hero")
        component = create_library_entry(components, "component", "spin")
        scene = create_library_entry(scenes, "scene", "level")
        prefab = create_library_entry(prefabs, "prefab", "crate")
        folder = create_library_entry(root, "folder", "assets")

        self.assertEqual(script.name, "hero.py")
        self.assertEqual(component.name, "spin.py")
        self.assertEqual(scene.name, "level.json")
        self.assertEqual(prefab.name, "crate.json")
        self.assertTrue(folder.is_dir())
        self.assertIn("class hero(script)", script.read_text(encoding="utf-8"))
        self.assertIn(
            "class spin(Component)", component.read_text(encoding="utf-8")
        )
        self.assertEqual(
            json.loads(scene.read_text(encoding="utf-8")), []
        )
        prefab_data = json.loads(prefab.read_text(encoding="utf-8"))
        self.assertEqual(prefab_data["object_type"], "dynamic_object")

    def test_create_entry_keeps_names_unique(self):
        root = Path(self.directory)
        first = create_library_entry(root, "script", "hero.py")
        second = create_library_entry(root, "script", "hero.py")
        third = create_library_entry(root, "script", "hero")

        self.assertEqual(first.name, "hero.py")
        self.assertEqual(second.name, "hero 2.py")
        self.assertEqual(third.name, "hero 3.py")
        self.assertEqual(len({first, second, third}), 3)

    def test_templates_use_file_stem_as_class_name(self):
        script = script_template("my-script.py")
        component = component_template("rotate_on_click.py")

        self.assertIn("class my_script(script)", script)
        self.assertIn("class rotate_on_click(Component)", component)
        self.assertIn("class _private(script)", script_template("_private.py"))
        self.assertIn("def update(self):", script)

    def test_default_name_avoids_existing_files(self):
        root = Path(self.directory)
        self.assertEqual(default_library_name(root, "script"), "new_script.py")
        create_library_entry(root, "script", "new_script.py")
        self.assertEqual(
            default_library_name(root, "script"), "new_script 2.py"
        )

    def test_unique_path_handles_folders(self):
        root = Path(self.directory)
        (root / "assets").mkdir()

        self.assertEqual(unique_path(root, "assets", keep_suffix=False).name,
                         "assets 2")

    def test_copy_entries_keeps_source_intact(self):
        source_root = Path(self.directory) / "source"
        target_root = Path(self.directory) / "target"
        source_root.mkdir()
        (source_root / "note.txt").write_text("hello", encoding="utf-8")
        (source_root / "sub").mkdir()
        (source_root / "sub" / "inner.txt").write_text(
            "inner", encoding="utf-8"
        )

        copied = copy_library_entries(
            target_root, [source_root / "note.txt", source_root / "sub"]
        )

        self.assertEqual(
            [path.name for path in copied], ["note.txt", "sub"]
        )
        self.assertEqual(
            (target_root / "note.txt").read_text(encoding="utf-8"), "hello"
        )
        self.assertTrue((target_root / "sub" / "inner.txt").is_file())
        self.assertTrue((source_root / "note.txt").is_file())

        again = copy_library_entries(target_root, [source_root / "note.txt"])
        self.assertEqual(again[0].name, "note 2.txt")

        with self.assertRaises(ValueError):
            copy_library_entries(source_root, [source_root])

    def test_rename_entry_keeps_extension_and_rejects_collision(self):
        root = self.project_temp_dir()
        source = root / "hero.py"
        source.write_text("class hero: pass", encoding="utf-8")

        target = rename_library_entry(source, "villain")

        self.assertEqual(target.name, "villain.py")
        self.assertFalse(source.exists())
        self.assertEqual(
            target.read_text(encoding="utf-8"), "class hero: pass"
        )
        self.assertEqual(rename_library_entry(target, "villain.py"), target)

        other = root / "other.py"
        other.write_text("", encoding="utf-8")
        with self.assertRaises(ValueError):
            rename_library_entry(target, "other")

        folder = root / "assets"
        folder.mkdir()
        renamed_folder = rename_library_entry(folder, "arts")
        self.assertEqual(renamed_folder.name, "arts")
        self.assertTrue(renamed_folder.is_dir())

        with self.assertRaises(ValueError):
            rename_library_entry(PROJECT_DIR / "access", "assets")

    def test_duplicate_entry_makes_unique_copy(self):
        root = self.project_temp_dir()
        source = root / "note.txt"
        source.write_text("hello", encoding="utf-8")

        first = duplicate_library_entry(source)
        second = duplicate_library_entry(source)

        self.assertEqual(first.name, "note 2.txt")
        self.assertEqual(second.name, "note 3.txt")
        self.assertEqual(first.read_text(encoding="utf-8"), "hello")

        folder = root / "assets"
        folder.mkdir()
        (folder / "inner.txt").write_text("inner", encoding="utf-8")
        copied = duplicate_library_entry(folder)
        self.assertEqual(copied.name, "assets 2")
        self.assertEqual(
            (copied / "inner.txt").read_text(encoding="utf-8"), "inner"
        )

    def test_delete_entry_removes_files_and_folders(self):
        root = self.project_temp_dir()
        file = root / "stale.txt"
        file.write_text("", encoding="utf-8")
        folder = root / "old"
        folder.mkdir()
        (folder / "inner.txt").write_text("", encoding="utf-8")

        delete_library_entry(file)
        delete_library_entry(folder)

        self.assertFalse(file.exists())
        self.assertFalse(folder.exists())
        with self.assertRaises(ValueError):
            delete_library_entry(PROJECT_DIR / "access")

    def test_resolve_library_path_rejects_outside_project(self):
        with self.assertRaises(ValueError):
            resolve_library_path(self.directory)
        self.assertEqual(
            resolve_library_path("access"),
            (PROJECT_DIR / "access").resolve(),
        )

def index_offset(object_type):
    return float(OBJECT_TYPES.index(object_type) * 10)


class PanelLayoutTests(unittest.TestCase):
    def setUp(self):
        self.layout = PanelLayout(1500, 900, margin_top=46, margin_bottom=26)

    def test_default_panels_are_docked_to_their_edges(self):
        self.assertEqual(
            self.layout.rect(PANEL_HIERARCHY),
            (0.0, 26.0, 250.0, 854.0),
        )
        self.assertEqual(
            self.layout.rect(PANEL_INSPECTOR),
            (1160.0, 26.0, 1500.0, 854.0),
        )
        self.assertEqual(
            self.layout.viewport_rect(),
            (250.0, 26.0, 1160.0, 854.0),
        )
        self.assertEqual(self.layout.side(PANEL_HIERARCHY), PANEL_LEFT)
        self.assertEqual(self.layout.side(PANEL_INSPECTOR), PANEL_RIGHT)

    def test_detach_hierarchy_expands_left_edge(self):
        self.layout.detach(PANEL_HIERARCHY)

        self.assertTrue(self.layout.is_floating(PANEL_HIERARCHY))
        left, bottom, right, top = self.layout.viewport_rect()
        self.assertEqual((left, right), (0.0, 1160.0))
        floating = self.layout.float_rect(PANEL_HIERARCHY)
        self.assertIsNotNone(floating)
        float_left, float_bottom, float_right, float_top = floating
        self.assertGreater(float_left, 0)
        self.assertGreaterEqual(float_bottom, 26.0)
        self.assertLessEqual(float_top, 854.0)
        self.assertGreater(float_right, float_left)

    def test_detach_inspector_expands_right_edge(self):
        self.layout.detach(PANEL_INSPECTOR)

        _left, _bottom, right, _top = self.layout.viewport_rect()
        self.assertEqual(right, 1500.0)

    def test_move_float_keeps_panel_visible(self):
        self.layout.detach(PANEL_HIERARCHY)
        self.layout.move_float(PANEL_HIERARCHY, -10000, -10000)

        left, bottom, right, top = self.layout.float_rect(PANEL_HIERARCHY)
        self.assertGreaterEqual(right, 64.0)
        self.assertGreaterEqual(bottom, 26.0)
        self.assertLessEqual(top, 854.0)
        self.assertEqual(right - left, 250.0)

    def test_should_dock_only_near_own_edge(self):
        self.layout.detach(PANEL_HIERARCHY)
        self.assertFalse(self.layout.should_dock(PANEL_HIERARCHY))

        self.layout.move_float(PANEL_HIERARCHY, 4, 200)
        self.assertTrue(self.layout.should_dock(PANEL_HIERARCHY))
        self.layout.dock(PANEL_HIERARCHY)
        self.assertTrue(self.layout.is_docked(PANEL_HIERARCHY))

    def test_inspector_docks_near_right_edge(self):
        self.layout.detach(PANEL_INSPECTOR)
        self.assertFalse(self.layout.should_dock(PANEL_INSPECTOR))

        rect = self.layout.float_rect(PANEL_INSPECTOR)
        width = rect[2] - rect[0]
        self.layout.move_float(PANEL_INSPECTOR, 1500 - width - 4, 200)
        self.assertTrue(self.layout.should_dock(PANEL_INSPECTOR))

    def test_toggle_dock_round_trip(self):
        self.assertFalse(self.layout.toggle_dock(PANEL_HIERARCHY))
        self.assertTrue(self.layout.is_floating(PANEL_HIERARCHY))
        self.assertTrue(self.layout.toggle_dock(PANEL_HIERARCHY))
        self.assertTrue(self.layout.is_docked(PANEL_HIERARCHY))
        self.assertEqual(
            self.layout.viewport_rect(),
            (250.0, 26.0, 1160.0, 854.0),
        )

    def test_floating_panel_wins_hit_test_and_raises(self):
        self.layout.detach(PANEL_INSPECTOR)
        self.layout.set_float_rect(PANEL_INSPECTOR, 0, 100, 340, 500)
        self.assertEqual(self.layout.panel_at(100, 200), PANEL_INSPECTOR)

        self.layout.detach(PANEL_HIERARCHY)
        self.layout.set_float_rect(PANEL_HIERARCHY, 0, 100, 250, 500)
        self.assertEqual(self.layout.panel_at(100, 200), PANEL_HIERARCHY)

        self.layout.raise_panel(PANEL_INSPECTOR)
        self.assertEqual(self.layout.panel_at(100, 200), PANEL_INSPECTOR)

    def test_docked_panel_is_hit_in_its_rect(self):
        self.assertEqual(self.layout.panel_at(100, 400), PANEL_HIERARCHY)
        self.assertEqual(self.layout.panel_at(1300, 400), PANEL_INSPECTOR)
        self.assertIsNone(self.layout.panel_at(700, 400))

    def test_resize_docked_panels_keeps_viewport_in_sync(self):
        edge = self.layout.edge_x(PANEL_HIERARCHY)
        self.assertEqual(edge, 250.0)
        self.assertEqual(
            self.layout.resize_edge_at(edge, 400), PANEL_HIERARCHY
        )
        self.assertIsNone(self.layout.resize_edge_at(700, 400))

        self.assertTrue(self.layout.resize_to(PANEL_HIERARCHY, 320))
        self.assertEqual(self.layout.width_of(PANEL_HIERARCHY), 320.0)
        self.assertEqual(self.layout.rect(PANEL_HIERARCHY)[2], 320.0)
        self.assertEqual(self.layout.viewport_rect()[0], 320.0)
        self.assertFalse(self.layout.resize_to(PANEL_HIERARCHY, 320))

        edge = self.layout.edge_x(PANEL_INSPECTOR)
        self.assertEqual(edge, 1160.0)
        self.assertEqual(
            self.layout.resize_edge_at(edge, 400), PANEL_INSPECTOR
        )
        self.assertTrue(self.layout.resize_to(PANEL_INSPECTOR, 1240))
        self.assertEqual(self.layout.width_of(PANEL_INSPECTOR), 260.0)
        self.assertEqual(self.layout.rect(PANEL_INSPECTOR)[0], 1240.0)
        self.assertEqual(self.layout.viewport_rect()[2], 1240.0)

    def test_resize_clamps_to_minimum_and_keeps_viewport(self):
        self.layout.resize_to(PANEL_HIERARCHY, -500)
        self.assertEqual(self.layout.width_of(PANEL_HIERARCHY), PANEL_MIN_WIDTH)

        self.layout.resize_to(PANEL_HIERARCHY, 5000)
        left, _bottom, right, _top = self.layout.viewport_rect()
        self.assertGreaterEqual(right - left, MIN_VIEWPORT_WIDTH)

    def test_floating_panel_has_no_resize_edge(self):
        self.layout.detach(PANEL_INSPECTOR)
        self.assertIsNone(self.layout.edge_x(PANEL_INSPECTOR))
        self.assertIsNone(self.layout.resize_edge_at(1160, 400))
        self.assertFalse(self.layout.resize_to(PANEL_INSPECTOR, 1100))
        self.assertEqual(self.layout.width_of(PANEL_INSPECTOR), 340.0)

    def test_window_resize_clamps_docked_widths(self):
        self.layout.resize_to(PANEL_HIERARCHY, 600)
        self.layout.resize(900, 600)

        left, _bottom, right, _top = self.layout.viewport_rect()
        self.assertGreaterEqual(right - left, MIN_VIEWPORT_WIDTH)
        self.assertLessEqual(
            self.layout.rect(PANEL_INSPECTOR)[0], 900.0
        )

    def test_resize_clamps_floating_panel(self):
        self.layout.detach(PANEL_INSPECTOR)
        self.layout.resize(900, 600)

        _left, _bottom, right, top = self.layout.float_rect(PANEL_INSPECTOR)
        self.assertLessEqual(top, 600 - 46)
        self.assertGreaterEqual(right, 64.0)


class EditorTextBufferTests(unittest.TestCase):
    def test_newlines_are_normalized(self):
        buffer = EditorTextBuffer("one\r\ntwo\rthree")
        self.assertEqual(buffer.text, "one\ntwo\nthree")

    def test_cursor_position_and_index_round_trip(self):
        buffer = EditorTextBuffer("abc\ndef\n")
        buffer.set_cursor(buffer.index_at(1, 2))
        self.assertEqual(buffer.line_col(), (1, 2))
        self.assertEqual(buffer.index_at(0, 99), 3)

    def test_insert_replaces_selection_and_returns_cursor(self):
        buffer = EditorTextBuffer("hello world")
        buffer.set_cursor(0)
        buffer.set_cursor(5, extend=True)
        buffer.insert("bye")
        self.assertEqual(buffer.text, "bye world")
        self.assertEqual(buffer.cursor, 3)
        self.assertFalse(buffer.has_selection)

    def test_backspace_and_delete(self):
        buffer = EditorTextBuffer("abc")
        buffer.set_cursor(1)
        self.assertTrue(buffer.backspace())
        self.assertEqual(buffer.text, "bc")
        self.assertTrue(buffer.delete())
        self.assertEqual(buffer.text, "c")

    def test_undo_and_redo_restore_text_and_cursor(self):
        buffer = EditorTextBuffer("ab")
        buffer.insert("X")
        self.assertEqual(buffer.text, "abX")
        self.assertTrue(buffer.undo())
        self.assertEqual(buffer.text, "ab")
        self.assertEqual(buffer.cursor, 2)
        self.assertTrue(buffer.redo())
        self.assertEqual(buffer.text, "abX")

    def test_select_all_and_typing_replaces_everything(self):
        buffer = EditorTextBuffer("old")
        buffer.select_all()
        buffer.insert("new")
        self.assertEqual(buffer.text, "new")

    def test_line_navigation_keeps_column(self):
        buffer = EditorTextBuffer("abcd\nef\n")
        buffer.set_cursor(2)
        buffer.move_line(1)
        self.assertEqual(buffer.line_col(), (1, 2))
        buffer.move_end()
        self.assertEqual(buffer.line_col(), (1, 2))
        buffer.move_home()
        self.assertEqual(buffer.line_col(), (1, 0))

    def test_document_start_and_end(self):
        buffer = EditorTextBuffer("abc")
        buffer.move_document_start()
        self.assertEqual(buffer.cursor, 0)
        buffer.move_document_end(extend=True)
        self.assertEqual(buffer.cursor, 3)
        self.assertTrue(buffer.has_selection)


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="recovery_test_"))
        self.addCleanup(shutil.rmtree, self.temp_dir, True)
        self.target = self.temp_dir / "session.json"

    def _document(self, path, data):
        document = EditorDocument(path, data)
        document.dirty = True
        document.selection = [0]
        return document

    def test_round_trip_keeps_scene_changes_without_touching_file(self):
        source = self.temp_dir / "scene.json"
        original = [{"id": {"name": "old"}}]
        changed = [{"id": {"name": "new"}}]
        source.write_text(json.dumps(original), encoding="utf-8")
        document = self._document(source, changed)

        payload = build_recovery(document)
        write_recovery(payload, self.target)
        loaded = read_recovery(self.target)

        self.assertEqual(loaded["version"], RECOVERY_VERSION)
        self.assertTrue(recovery_scene_matches(loaded, source))
        self.assertEqual(
            json.loads(source.read_text(encoding="utf-8")), original
        )

        restored = recovery_document(loaded)
        self.assertEqual(restored.data, changed)
        self.assertTrue(restored.dirty)
        self.assertEqual(restored.selection, [0])

    def test_recovery_does_not_match_another_scene(self):
        first = self.temp_dir / "first.json"
        second = self.temp_dir / "second.json"
        first.write_text("[]", encoding="utf-8")
        second.write_text("[]", encoding="utf-8")
        payload = build_recovery(self._document(first, [{"id": {"name": "a"}}]))

        self.assertTrue(recovery_scene_matches(payload, first))
        self.assertFalse(recovery_scene_matches(payload, second))

    def test_dirty_text_buffers_are_restored(self):
        source = self.temp_dir / "script.py"
        source.write_text("value = 1\n", encoding="utf-8")
        buffer = EditorTextBuffer("value = 2\n")
        buffer.set_cursor(5)
        state = {
            "path": source,
            "buffer": buffer,
            "saved": "value = 1\n",
            "newline": "\r\n",
            "scroll_x": 3,
            "scroll_y": 7,
        }
        payload = build_recovery(
            self._document(None, []), files=[state], active_file=source
        )

        self.assertEqual(len(payload["files"]), 1)
        restored = recovery_file_states(payload)
        self.assertIn(source, restored)
        restored_state = restored[source]
        self.assertEqual(restored_state["buffer"].text, "value = 2\n")
        self.assertEqual(restored_state["buffer"].cursor, 5)
        self.assertEqual(restored_state["saved"], "value = 1\n")
        self.assertEqual(restored_state["newline"], "\r\n")
        self.assertEqual(restored_state["scroll_y"], 7)
        self.assertEqual(payload["active_file"], str(source.resolve()))

    def test_saved_text_buffer_is_not_stored(self):
        source = self.temp_dir / "script.py"
        source.write_text("value = 1\n", encoding="utf-8")
        state = {
            "path": source,
            "buffer": EditorTextBuffer("value = 1\n"),
            "saved": "value = 1\n",
            "newline": "\n",
            "scroll_x": 0,
            "scroll_y": 0,
        }
        payload = build_recovery(self._document(None, []), files=[state])
        self.assertEqual(payload["files"], [])

    def test_clear_and_missing_recovery_are_safe(self):
        write_recovery(build_recovery(self._document(None, [])), self.target)
        self.assertIsNotNone(read_recovery(self.target))
        clear_recovery(self.target)
        self.assertIsNone(read_recovery(self.target))
        clear_recovery(self.target)
