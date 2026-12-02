import tempfile
import unittest
from pathlib import Path

import arcade

from pyengine.ui_subset import (
    UIDocument,
    UISubsetError,
    compute_styles,
    layout_document,
    load_document,
    parse_css,
    parse_markup,
)
from pyengine.ui_runtime import UIViewport, load_controller, parse_ui_size


def fixed_measure(text, font_size, bold):
    return len(text) * 10.0, 20.0


def make_document(markup, css=""):
    root = parse_markup(markup)
    rules = parse_css(css) if css else []
    compute_styles(root, rules)
    index = {
        element.id: element
        for element in root.walk()
        if element.id is not None
    }
    return UIDocument(
        path=Path("test.ui.html"),
        root=root,
        stylesheet=None,
        controller=root.controller_spec,
        source="<test>",
        index=index,
    )


def rect_of(document, element_id):
    return document.find(element_id).rect


class MarkupParserTests(unittest.TestCase):
    def test_tree_text_and_classes(self):
        root = parse_markup(
            '<ui controller="demo:View">'
            '<div id="root" class="a b">'
            '<span id="s">  Hello   world </span>'
            '<button id="b">OK</button>'
            "</div></ui>"
        )
        self.assertEqual(root.tag, "ui")
        self.assertEqual(root.controller_spec.module, "demo")
        self.assertEqual(root.controller_spec.class_name, "View")
        panel = root.children[0]
        self.assertEqual(panel.id, "root")
        self.assertEqual(panel.classes, ("a", "b"))
        self.assertEqual(panel.children[0].text, "Hello world")
        self.assertEqual(panel.children[1].text, "OK")

    def test_comments_and_void_elements(self):
        root = parse_markup(
            '<ui controller="demo:View"><div><!-- comment -->'
            '<input id="i" value="v" maxlength="4" />'
            '<img id="pic" src="pic.png" />'
            "</div></ui>"
        )
        div = root.children[0]
        self.assertEqual(div.children[0].value, "v")
        self.assertEqual(div.children[0].max_length, 4)
        self.assertEqual(div.children[1].attrs["src"], "pic.png")

    def test_unknown_tag(self):
        with self.assertRaisesRegex(UISubsetError, "неизвестный тег"):
            parse_markup("<ui><foo /></ui>")

    def test_uppercase_tag(self):
        with self.assertRaisesRegex(UISubsetError, "строчными"):
            parse_markup("<ui><Div></Div></ui>")

    def test_nested_ui_rejected(self):
        with self.assertRaisesRegex(UISubsetError, "только как корень"):
            parse_markup("<ui><ui></ui></ui>")

    def test_unknown_attribute(self):
        with self.assertRaisesRegex(UISubsetError, "атрибут href"):
            parse_markup('<ui><div href="x"></div></ui>')

    def test_duplicate_attribute(self):
        with self.assertRaisesRegex(UISubsetError, "повторяется"):
            parse_markup('<ui><div id="a" id="b"></div></ui>')

    def test_text_inside_div_rejected(self):
        with self.assertRaisesRegex(UISubsetError, "текст допустим только"):
            parse_markup("<ui><div>hello</div></ui>")

    def test_child_inside_button_rejected(self):
        with self.assertRaisesRegex(UISubsetError, "не может содержать"):
            parse_markup("<ui><button><span>x</span></button></ui>")

    def test_void_requires_self_closing(self):
        with self.assertRaisesRegex(UISubsetError, "самозакрывающимся"):
            parse_markup("<ui><input></input></ui>")

    def test_non_void_cannot_self_close(self):
        with self.assertRaisesRegex(UISubsetError, "нельзя записывать"):
            parse_markup("<ui><div /></ui>")

    def test_unclosed_tag(self):
        with self.assertRaisesRegex(UISubsetError, "ожидается </div>"):
            parse_markup("<ui><div></ui>")

    def test_duplicate_id(self):
        with self.assertRaisesRegex(UISubsetError, "повторяется"):
            parse_markup('<ui><div id="a"></div><span id="a">x</span></ui>')

    def test_invalid_id_and_class(self):
        with self.assertRaisesRegex(UISubsetError, "недопустимый id"):
            parse_markup('<ui><div id="1bad"></div></ui>')
        with self.assertRaisesRegex(UISubsetError, "недопустимый класс"):
            parse_markup('<ui><div class="bad.class"></div></ui>')
        with self.assertRaisesRegex(UISubsetError, "class не может быть пустым"):
            parse_markup('<ui><div class="   "></div></ui>')

    def test_interactive_document_requires_controller(self):
        with self.assertRaisesRegex(UISubsetError, "обязан задать"):
            parse_markup("<ui><button>OK</button></ui>")

    def test_controller_format(self):
        with self.assertRaisesRegex(UISubsetError, "недопустимый controller"):
            parse_markup('<ui controller="demo.View"></ui>')

    def test_input_type_is_text_only(self):
        with self.assertRaisesRegex(UISubsetError, "только text"):
            parse_markup(
                '<ui controller="demo:View">'
                '<input type="password" />'
                "</ui>"
            )

    def test_input_initial_value_respects_maxlength(self):
        with self.assertRaisesRegex(UISubsetError, "длиннее maxlength"):
            parse_markup(
                '<ui controller="demo:View">'
                '<input value="abcdef" maxlength="3" />'
                "</ui>"
            )

    def test_img_requires_src(self):
        with self.assertRaisesRegex(UISubsetError, "src"):
            parse_markup("<ui><img /></ui>")


class CssTests(unittest.TestCase):
    def test_basic_properties_and_shorthand(self):
        doc = make_document(
            '<ui controller="demo:View"><div id="d" class="a">'
            '<span id="s">x</span></div></ui>',
            "div { padding: 4px 8px 6px; gap: 2px; }"
            ".a { background-color: #fff; }"
            "#s { color: #ff000080; font-size: 20px; font-weight: bold; }",
        )
        div = doc.find("d")
        span = doc.find("s")
        self.assertEqual(
            (div.style.padding_top, div.style.padding_right,
             div.style.padding_bottom, div.style.padding_left),
            (4.0, 8.0, 6.0, 8.0),
        )
        self.assertEqual(div.style.gap, 2.0)
        self.assertEqual(div.style.background_color, (255, 255, 255, 255))
        self.assertEqual(span.style.color, (255, 0, 0, 128))
        self.assertEqual(span.style.font_size, 20.0)
        self.assertTrue(span.style.bold)

    def test_specificity_and_order(self):
        doc = make_document(
            '<ui><div><span id="s" class="x">x</span></div></ui>',
            "span { color: #111111; }"
            ".x { color: #222222; }"
            "#s { color: #333333; }"
            "span { color: #444444; }",
        )
        self.assertEqual(doc.find("s").style.color, (0x33, 0x33, 0x33, 255))

    def test_later_rule_wins_on_equal_specificity(self):
        doc = make_document(
            '<ui><div class="x"></div></ui>',
            ".x { background-color: #111; }"
            ".x { background-color: #222; }",
        )
        style = doc.root.children[0].style
        self.assertEqual(style.background_color, (0x22, 0x22, 0x22, 255))

    def test_selector_errors(self):
        cases = {
            "div:hover { color: #fff; }": "псевдоклассы",
            "div > span { color: #fff; }": "комбинаторы",
            "div span { color: #fff; }": "комбинаторы",
            "* { color: #fff; }": "универсальный",
            "div[data-x] { color: #fff; }": "атрибут",
        }
        for css, message in cases.items():
            with self.subTest(css=css):
                with self.assertRaisesRegex(UISubsetError, message):
                    parse_css(css)

    def test_at_rule_rejected(self):
        with self.assertRaisesRegex(UISubsetError, "at-правила"):
            parse_css("@media screen { div { color: #fff; } }")

    def test_value_parse_errors(self):
        cases = {
            "div { colour: #fff; }": "неизвестное CSS-свойство",
            "div { padding: 10; }": "единица обязательна",
            "div { padding: -1px; }": "отрицательные",
            "div { width: 10em; }": "px",
            "div { background-color: red; }": "цвет",
            "div { opacity: 2; }": "больше",
            "div { flex-grow: -1; }": "отрицательные",
            "span { font-size: 0px; }": "больше нуля",
            "div { width: 10px !important; }": "important",
        }
        for css, message in cases.items():
            with self.subTest(css=css):
                with self.assertRaisesRegex(UISubsetError, message):
                    parse_css(css)

    def test_value_compute_errors(self):
        cases = {
            "#d { border-width: 1px; }": "border-color",
            "#d { border-width: 4px; border-radius: 2px; "
            "border-color: #fff; }": "больше border-radius",
        }
        for css, message in cases.items():
            with self.subTest(css=css):
                root = parse_markup('<ui><div id="d"></div></ui>')
                rules = parse_css(css)
                with self.assertRaisesRegex(UISubsetError, message):
                    compute_styles(root, rules)

    def test_property_target_errors(self):
        cases = [
            (
                '<ui><div id="d"></div></ui>',
                "#d { color: #fff; }",
                "только для текстовых",
            ),
            (
                '<ui><span id="d">x</span></ui>',
                "#d { gap: 1px; }",
                "только для <ui> и <div>",
            ),
            (
                '<ui><div id="d"></div></ui>',
                "#d { text-align: center; }",
                "text-align",
            ),
            (
                '<ui id="d"></ui>',
                "#d { width: 10px; }",
                "корневому <ui>",
            ),
            (
                '<ui><img id="d" src="x.png" /></ui>',
                "#d { border-radius: 2px; }",
                "border-radius",
            ),
        ]
        for markup, css, message in cases:
            with self.subTest(css=css):
                with self.assertRaisesRegex(UISubsetError, message):
                    make_document(markup, css)

    def test_display_none(self):
        doc = make_document(
            '<ui><div id="a" class="gone"></div></ui>',
            ".gone { display: none; }",
        )
        self.assertEqual(doc.find("a").style.display, "none")


class LayoutTests(unittest.TestCase):
    def test_row_padding_and_gap(self):
        doc = make_document(
            '<ui><div id="a" class="box"></div>'
            '<div id="b" class="box"></div></ui>',
            "ui { padding: 10px; gap: 5px; }"
            ".box { width: 20px; height: 30px; }",
        )
        layout_document(doc, 100, 50, fixed_measure)
        a = rect_of(doc, "a")
        b = rect_of(doc, "b")
        self.assertEqual((a.x, a.y, a.width, a.height), (10, 10, 20, 30))
        self.assertEqual((b.x, b.y), (35, 10))

    def test_justify_center(self):
        doc = make_document(
            '<ui><div id="a" class="box"></div>'
            '<div id="b" class="box"></div></ui>',
            "ui { justify-content: center; }"
            ".box { width: 20px; height: 10px; }",
        )
        layout_document(doc, 100, 50, fixed_measure)
        self.assertEqual(rect_of(doc, "a").x, 30)
        self.assertEqual(rect_of(doc, "b").x, 50)

    def test_flex_grow(self):
        doc = make_document(
            '<ui><div id="a" class="a"></div><div id="b" class="b"></div></ui>',
            "ui { align-items: flex-start; }"
            ".a { width: 10px; height: 10px; }"
            ".b { width: 10px; height: 10px; flex-grow: 1; }",
        )
        layout_document(doc, 100, 50, fixed_measure)
        self.assertEqual(rect_of(doc, "a").width, 10)
        self.assertEqual(rect_of(doc, "b").x, 10)
        self.assertEqual(rect_of(doc, "b").width, 90)

    def test_column_and_stretch(self):
        doc = make_document(
            '<ui><div id="a" class="box"></div></ui>',
            "ui { flex-direction: column; }"
            ".box { height: 10px; }",
        )
        layout_document(doc, 200, 50, fixed_measure)
        rect = rect_of(doc, "a")
        self.assertEqual((rect.x, rect.y, rect.width, rect.height),
                         (0, 0, 200, 10))

    def test_margins(self):
        doc = make_document(
            '<ui><div id="a" class="box"></div></ui>',
            "ui { align-items: flex-start; }"
            ".box { width: 20px; height: 10px; margin: 5px; }",
        )
        layout_document(doc, 100, 50, fixed_measure)
        rect = rect_of(doc, "a")
        self.assertEqual((rect.x, rect.y), (5, 5))

    def test_percent_width(self):
        doc = make_document(
            '<ui><div id="a" class="box"></div></ui>',
            "ui { align-items: flex-start; }"
            ".box { width: 50%; height: 10px; }",
        )
        layout_document(doc, 100, 50, fixed_measure)
        self.assertEqual(rect_of(doc, "a").width, 50)

    def test_text_intrinsic_size(self):
        doc = make_document(
            '<ui><span id="s">abc</span></ui>',
            "ui { align-items: flex-start; }"
            "span { font-size: 10px; padding: 2px; }",
        )
        layout_document(doc, 100, 50, fixed_measure)
        rect = rect_of(doc, "s")
        self.assertEqual((rect.x, rect.y, rect.width, rect.height),
                         (0, 0, 34, 24))

    def test_nested_auto_container(self):
        doc = make_document(
            '<ui><div id="p" class="panel">'
            '<span id="a">aa</span><span id="b">bbb</span>'
            "</div></ui>",
            "ui { align-items: flex-start; }"
            ".panel { flex-direction: column; padding: 10px; gap: 5px; }"
            "span { font-size: 10px; }",
        )
        layout_document(doc, 200, 100, fixed_measure)
        panel = rect_of(doc, "p")
        self.assertEqual((panel.x, panel.y), (0, 0))
        self.assertEqual(panel.width, 50)
        self.assertEqual(panel.height, 65)
        self.assertEqual((rect_of(doc, "a").x, rect_of(doc, "a").y), (10, 10))
        self.assertEqual(rect_of(doc, "b").y, 35)

    def test_display_none_skipped(self):
        doc = make_document(
            '<ui><div id="a" class="gone"></div>'
            '<div id="b" class="box"></div></ui>',
            ".gone { display: none; }"
            ".box { width: 20px; height: 10px; }",
        )
        layout_document(doc, 100, 50, fixed_measure)
        self.assertIsNone(rect_of(doc, "a"))
        self.assertEqual(rect_of(doc, "b").x, 0)

    def test_percent_inside_auto_container_is_error(self):
        doc = make_document(
            '<ui><div class="panel"><div class="box"></div></div></ui>',
            ".panel { flex-direction: column; }"
            ".box { width: 50%; height: 10px; }",
        )
        with self.assertRaisesRegex(UISubsetError, "процент"):
            layout_document(doc, 100, 50, fixed_measure)

    def test_input_default_size(self):
        doc = make_document(
            '<ui controller="demo:View"><input id="i" /></ui>',
            "ui { align-items: flex-start; }",
        )
        layout_document(doc, 300, 100, fixed_measure)
        rect = rect_of(doc, "i")
        self.assertEqual((rect.width, rect.height), (180, 32))


class LoadDocumentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.dir = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def write(self, name, text):
        path = self.dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def test_auto_stylesheet(self):
        self.write(
            "panel.ui.html",
            "<ui><div id=\"d\"></div></ui>",
        )
        self.write(
            "panel.ui.css",
            "#d { background-color: #123456; width: 10px; height: 10px; }",
        )
        doc = load_document(self.dir / "panel.ui.html")
        self.assertEqual(doc.stylesheet.name, "panel.ui.css")
        self.assertEqual(doc.find("d").style.background_color,
                         (0x12, 0x34, 0x56, 255))

    def test_explicit_stylesheet(self):
        self.write("theme.css", "#d { background-color: #ffffff; }")
        self.write(
            "panel.ui.html",
            '<ui stylesheet="theme.css"><div id="d"></div></ui>',
        )
        doc = load_document(self.dir / "panel.ui.html")
        self.assertEqual(doc.stylesheet.name, "theme.css")

    def test_stylesheet_escape_rejected(self):
        self.write("panel.ui.html", '<ui stylesheet="../x.css"></ui>')
        with self.assertRaisesRegex(UISubsetError, "выходит за каталог"):
            load_document(self.dir / "panel.ui.html")

    def test_missing_stylesheet(self):
        self.write("panel.ui.html", '<ui stylesheet="missing.css"></ui>')
        with self.assertRaisesRegex(UISubsetError, "не найден"):
            load_document(self.dir / "panel.ui.html")

    def test_extension_required(self):
        self.write("panel.html", "<ui></ui>")
        with self.assertRaisesRegex(UISubsetError, r"\.ui\.html"):
            load_document(self.dir / "panel.html")

    def test_img_requires_existing_file_and_px_size(self):
        self.write(
            "panel.ui.html",
            '<ui><img id="i" src="pic.png" /></ui>',
        )
        with self.assertRaisesRegex(UISubsetError, "width и height"):
            load_document(self.dir / "panel.ui.html")

        self.write(
            "panel.ui.html",
            '<ui><img id="i" class="pic" src="pic.png" /></ui>',
        )
        self.write("panel.ui.css", ".pic { width: 10px; height: 10px; }")
        with self.assertRaisesRegex(UISubsetError, "не найдено"):
            load_document(self.dir / "panel.ui.html")

        (self.dir / "pic.png").write_bytes(b"not a real png")
        doc = load_document(self.dir / "panel.ui.html")
        self.assertEqual(doc.find("i").image_path.name, "pic.png")

    def test_bom_is_accepted(self):
        self.write("panel.ui.html", "\ufeff<ui></ui>")
        self.assertEqual(load_document(self.dir / "panel.ui.html").root.tag, "ui")


class ControllerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.dir = Path(self.temp.name)
        self.write(
            "panel.ui.html",
            '<ui controller="ctl:View">'
            '<div class="panel">'
            '<button id="ok">OK</button>'
            '<input id="name" maxlength="4" />'
            '<span id="out">-</span>'
            "</div></ui>",
        )
        self.write(
            "panel.ui.css",
            "ui { flex-direction: column; align-items: flex-start; }"
            ".panel { flex-direction: column; width: 200px; padding: 10px;"
            " gap: 5px; }"
            "button { width: 50px; height: 20px; }"
            "input { width: 100px; height: 20px; }"
            "span { font-size: 10px; }",
        )
        self.write(
            "ctl.py",
            "from ui_runtime import UIView\n"
            "class View(UIView):\n"
            "    def on_mount(self, view):\n"
            "        self.events = []\n"
            "    def on_click(self, element):\n"
            "        self.events.append(('click', element.id))\n"
            "        self.view.set_text('out', element.id)\n"
            "    def on_change(self, element, value):\n"
            "        self.events.append(('change', value))\n"
            "    def on_submit(self, element, value):\n"
            "        self.events.append(('submit', value))\n"
            "    def on_focus(self, element):\n"
            "        self.events.append(('focus', element.id))\n"
            "    def on_blur(self, element):\n"
            "        self.events.append(('blur', element.id))\n",
        )
        self.document = load_document(self.dir / "panel.ui.html")

    def tearDown(self):
        self.temp.cleanup()

    def write(self, name, text):
        path = self.dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def viewport(self):
        return UIViewport(
            self.document,
            width=200,
            height=200,
            measure_text=fixed_measure,
        )

    def click(self, viewport, element_id):
        rect = self.document.find(element_id).rect
        x = rect.x + rect.width / 2
        y = 200 - (rect.y + rect.height / 2)
        return viewport.handle_mouse_press(x, y, "left"), viewport.handle_mouse_release(
            x, y, "left"
        )

    def test_controller_is_loaded_and_events_work(self):
        viewport = self.viewport()
        controller = viewport.controller
        self.assertEqual(controller.events, [])
        self.assertTrue(self.click(viewport, "ok")[1])
        self.assertIn(("click", "ok"), controller.events)
        self.assertEqual(self.document.find("out").text, "ok")

    def test_input_focus_typing_and_submit(self):
        viewport = self.viewport()
        self.click(viewport, "name")
        self.assertIs(viewport.focused, self.document.find("name"))
        self.assertIn(("focus", "name"), viewport.controller.events)

        self.assertTrue(viewport.handle_text("abc"))
        self.assertEqual(self.document.find("name").value, "abc")
        self.assertIn(("change", "abc"), viewport.controller.events)

        # maxlength=4: вставка "de" целиком отклоняется.
        viewport.handle_text("de")
        self.assertEqual(self.document.find("name").value, "abc")

        viewport.handle_key_press(arcade.key.BACKSPACE)
        self.assertEqual(self.document.find("name").value, "ab")

        viewport.handle_key_press(arcade.key.ENTER)
        self.assertIn(("submit", "ab"), viewport.controller.events)

        viewport.handle_key_press(arcade.key.ESCAPE)
        self.assertIsNone(viewport.focused)
        self.assertIn(("blur", "name"), viewport.controller.events)

    def test_programmatic_setters_do_not_emit_change(self):
        viewport = self.viewport()
        viewport.set_value("name", "xy")
        self.assertEqual(self.document.find("name").value, "xy")
        self.assertNotIn(("change", "xy"), viewport.controller.events)

    def test_set_text_and_hidden(self):
        viewport = self.viewport()
        viewport.set_text("out", "hello")
        self.assertEqual(self.document.find("out").text, "hello")
        viewport.set_hidden("ok", True)
        self.assertTrue(self.document.find("ok").hidden)
        self.assertIsNone(viewport.find("missing"))
        with self.assertRaisesRegex(UISubsetError, "не найден"):
            viewport.element("missing")

    def test_bad_controller_class(self):
        self.write(
            "bad.py",
            "class View:\n"
            "    pass\n",
        )
        bad_html = self.write(
            "bad.ui.html",
            '<ui controller="bad:View"></ui>',
        )
        document = load_document(bad_html)
        with self.assertRaisesRegex(UISubsetError, "наследоваться от UIView"):
            load_controller(document)

    def test_missing_controller_class(self):
        self.write("nocls.py", "class Other:\n    pass\n")
        html = self.write(
            "nocls.ui.html",
            '<ui controller="nocls:View"></ui>',
        )
        document = load_document(html)
        with self.assertRaisesRegex(UISubsetError, "нет класса View"):
            load_controller(document)

    def test_ui_size_parser(self):
        self.assertEqual(parse_ui_size("800x600"), (800, 600))
        with self.assertRaisesRegex(UISubsetError, "960x640"):
            parse_ui_size("800")
        with self.assertRaisesRegex(UISubsetError, "минимальный"):
            parse_ui_size("10x10")


if __name__ == "__main__":
    unittest.main()
