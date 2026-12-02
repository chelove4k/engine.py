"""Нативный runtime для строгого UI-subset pyengine.

Слой получает готовый ``UIDocument`` из ``ui_subset``, рисует его примитивами
Arcade, обрабатывает мышь/клавиатуру и вызывает Python-контроллер.  Никакого
WebView, HTML-движка или JavaScript здесь нет.

Контроллер — класс, производный от ``UIView``.  Он задаётся в разметке:

    <ui controller="demo:CounterView">

Файл ``demo.py`` обязан лежать рядом с разметкой.  Runtime передаёт контроллеру
события ``on_click``, ``on_change``, ``on_submit``, ``on_focus``, ``on_blur``,
а также ``on_mount`` и ``on_update``.
"""

from __future__ import annotations

import importlib.util
import re
import sys
import time
import traceback
from pathlib import Path

import arcade

from .ui_subset import (
    CONTAINER_TAGS,
    TEXT_TAGS,
    UIDocument,
    UISubsetError,
    load_document,
    layout_document,
)


UI_SIZE_RE = re.compile(r"^(?P<w>\d{2,5})[xX](?P<h>\d{2,5})$")

_BUTTON_NAMES = {
    arcade.MOUSE_BUTTON_LEFT: "left",
    arcade.MOUSE_BUTTON_RIGHT: "right",
    arcade.MOUSE_BUTTON_MIDDLE: "middle",
}
_NAMED_BUTTONS = {"left", "right", "middle"}


# ---------------------------------------------------------------------------
# Контроллер
# ---------------------------------------------------------------------------


class UIView:
    """Базовый класс Python-контроллера UI-документа."""

    view = None

    def on_mount(self, view):
        """Вызывается после создания viewport и первой раскладки."""

    def on_update(self, delta_time):
        """Вызывается каждый кадр; состояние можно менять вручную."""

    def on_click(self, element):
        """ЛКМ нажата и отпущена над ``<button>``."""

    def on_change(self, element, value):
        """Пользователь изменил значение ``<input>``."""

    def on_submit(self, element, value):
        """В ``<input>`` нажат Enter."""

    def on_focus(self, element):
        """``<input>`` получил фокус."""

    def on_blur(self, element):
        """``<input>`` потерял фокус."""


def _controller_module_path(document):
    spec = document.controller
    if spec is None:
        return None
    path = document.path.parent / f"{spec.module}.py"
    if not path.is_file():
        raise UISubsetError(
            f"файл контроллера не найден: {path}",
            source=document.source,
            line=document.root.line,
            column=document.root.column,
        )
    return path


def load_controller(document, *, module_name=None):
    """Импортировать ``module:Class`` из файла рядом с UI-документом."""

    path = _controller_module_path(document)
    if path is None:
        return None

    project_dir = str(Path(__file__).resolve().parent.parent)
    if project_dir not in sys.path:
        sys.path.insert(0, project_dir)

    name = module_name or f"_pyengine_ui_{abs(hash(str(path)))}"
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise UISubsetError(
            f"не удалось загрузить контроллер: {path}",
            source=document.source,
            line=document.root.line,
            column=document.root.column,
        )
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except Exception as exc:
        raise UISubsetError(
            f"ошибка импорта контроллера {path.name}: {exc}",
            source=document.source,
            line=document.root.line,
            column=document.root.column,
        ) from exc

    class_name = document.controller.class_name
    cls = getattr(module, class_name, None)
    if cls is None:
        raise UISubsetError(
            f"в {path.name} нет класса {class_name}",
            source=document.source,
            line=document.root.line,
            column=document.root.column,
        )
    if not isinstance(cls, type) or not issubclass(cls, UIView):
        raise UISubsetError(
            f"{path.name}:{class_name} должен наследоваться от UIView",
            source=document.source,
            line=document.root.line,
            column=document.root.column,
        )
    try:
        return cls()
    except Exception as exc:
        raise UISubsetError(
            f"не удалось создать контроллер {class_name}: {exc}",
            source=document.source,
            line=document.root.line,
            column=document.root.column,
        ) from exc


# ---------------------------------------------------------------------------
# Примитивы отрисовки
# ---------------------------------------------------------------------------


def _scale_color(color, alpha):
    return (
        int(color[0]),
        int(color[1]),
        int(color[2]),
        max(0, min(255, int(round(color[3] * alpha)))),
    )


def _clamp_radius(left, right, bottom, top, radius):
    return max(
        0.0,
        min(radius, (right - left) / 2.0, (top - bottom) / 2.0),
    )


def _draw_rounded_fill(left, right, bottom, top, radius, color):
    radius = _clamp_radius(left, right, bottom, top, radius)
    if radius <= 0:
        arcade.draw_lrbt_rectangle_filled(left, right, bottom, top, color)
        return
    arcade.draw_lrbt_rectangle_filled(
        left, right, bottom + radius, top - radius, color
    )
    arcade.draw_lrbt_rectangle_filled(
        left + radius, right - radius, top - radius, top, color
    )
    arcade.draw_lrbt_rectangle_filled(
        left + radius, right - radius, bottom, bottom + radius, color
    )
    diameter = radius * 2.0
    arcade.draw_arc_filled(
        left + radius, bottom + radius, diameter, diameter,
        color, 180, 270,
    )
    arcade.draw_arc_filled(
        right - radius, bottom + radius, diameter, diameter,
        color, 270, 360,
    )
    arcade.draw_arc_filled(
        right - radius, top - radius, diameter, diameter,
        color, 0, 90,
    )
    arcade.draw_arc_filled(
        left + radius, top - radius, diameter, diameter,
        color, 90, 180,
    )


def _draw_rounded_border(left, right, bottom, top, radius, width, color):
    radius = _clamp_radius(left, right, bottom, top, radius)
    if width <= 0:
        return
    if radius <= 0:
        arcade.draw_lrbt_rectangle_outline(
            left, right, bottom, top, color, width
        )
        return
    width = min(width, radius)
    arcade.draw_lrbt_rectangle_filled(
        left + radius, right - radius, top - width, top, color
    )
    arcade.draw_lrbt_rectangle_filled(
        left + radius, right - radius, bottom, bottom + width, color
    )
    arcade.draw_lrbt_rectangle_filled(
        left, left + width, bottom + radius, top - radius, color
    )
    arcade.draw_lrbt_rectangle_filled(
        right - width, right, bottom + radius, top - radius, color
    )
    arc_diameter = max(0.0, (radius - width / 2.0) * 2.0)
    if arc_diameter <= 0:
        return
    arcade.draw_arc_outline(
        left + radius, bottom + radius, arc_diameter, arc_diameter,
        color, 180, 270, width,
    )
    arcade.draw_arc_outline(
        right - radius, bottom + radius, arc_diameter, arc_diameter,
        color, 270, 360, width,
    )
    arcade.draw_arc_outline(
        right - radius, top - radius, arc_diameter, arc_diameter,
        color, 0, 90, width,
    )
    arcade.draw_arc_outline(
        left + radius, top - radius, arc_diameter, arc_diameter,
        color, 90, 180, width,
    )


# ---------------------------------------------------------------------------
# Viewport
# ---------------------------------------------------------------------------


class UIViewport:
    """Состояние и поведение одного UI-документа в окне."""

    def __init__(
        self,
        document: UIDocument,
        controller: UIView | None = None,
        *,
        width: float = 0,
        height: float = 0,
        measure_text=None,
        auto_load=True,
    ):
        self.document = document
        self.width = float(width)
        self.height = float(height)
        self._measure_override = measure_text
        self._measure_cache = {}
        self._textures = {}
        self._time = 0.0
        self._focused = None
        self._caret = 0
        self._pressed = None
        self._close_requested = False

        if controller is None and auto_load:
            controller = load_controller(document)
        self.controller = controller
        if controller is not None:
            controller.view = self

        if self.width > 0 and self.height > 0:
            self.layout()
        if controller is not None:
            self._dispatch("on_mount", self)

    # -- публичное состояние ------------------------------------------------

    @property
    def focused(self):
        return self._focused

    @property
    def close_requested(self):
        return self._close_requested

    def request_close(self):
        self._close_requested = True

    def find(self, element_id):
        return self.document.find(element_id)

    def element(self, element_id):
        element = self.document.find(element_id)
        if element is None:
            raise UISubsetError(f"элемент #{element_id} не найден в UI-документе")
        return element

    def set_text(self, element_id, text):
        element = self.element(element_id)
        if element.tag not in TEXT_TAGS:
            raise UISubsetError(
                f"set_text применим только к span/label/button, а не к "
                f"<{element.tag}>"
            )
        if not isinstance(text, str):
            raise UISubsetError("set_text принимает только str")
        element.text = text or None

    def set_value(self, element_id, value):
        element = self.element(element_id)
        if element.tag != "input":
            raise UISubsetError(
                f"set_value применим только к <input>, а не к <{element.tag}>"
            )
        if not isinstance(value, str):
            raise UISubsetError("set_value принимает только str")
        self._set_value(element, value, notify=False)

    def set_hidden(self, element_id, hidden):
        element = self.element(element_id)
        if element.tag == "ui":
            raise UISubsetError("корневой <ui> нельзя скрыть")
        if not isinstance(hidden, bool):
            raise UISubsetError("set_hidden принимает только bool")
        element.hidden = hidden
        if self._focused is element and hidden:
            self.blur()

    def focus(self, element_id):
        element = self.element(element_id)
        if element.tag != "input":
            raise UISubsetError(
                f"focus применим только к <input>, а не к <{element.tag}>"
            )
        if element.hidden or element.style.display == "none":
            raise UISubsetError(
                f"нельзя сфокусировать скрытый input #{element_id}"
            )
        self._focus_element(element)

    def blur(self):
        element = self._focused
        if element is None:
            return
        self._focused = None
        self._caret = 0
        self._dispatch("on_blur", element)

    def layout(self):
        if self.width <= 0 or self.height <= 0:
            return self.document.root
        measure = self._measure_override or self._measure
        return layout_document(
            self.document,
            self.width,
            self.height,
            measure_text=measure,
        )

    def resize(self, width, height):
        self.width = float(width)
        self.height = float(height)
        return self.layout()

    # -- отрисовка ----------------------------------------------------------

    def _measure(self, text, font_size, bold):
        key = (text, float(font_size), bool(bold))
        cached = self._measure_cache.get(key)
        if cached is not None:
            return cached
        try:
            arcade.get_window()
        except Exception:
            from .ui_subset import fallback_measure_text

            result = fallback_measure_text(text, font_size, bold)
        else:
            label = arcade.Text(
                text, 0, 0, font_size=font_size, bold=bold
            )
            result = (label.content_width, label.content_height)
        self._measure_cache[key] = result
        return result

    def _screen(self, rect):
        bottom = self.height - (rect.y + rect.height)
        top = self.height - rect.y
        return rect.x, rect.x + rect.width, bottom, top

    def draw(self):
        if self.width <= 0 or self.height <= 0:
            return
        self.layout()
        self._draw_element(self.document.root, 1.0)

    def _draw_element(self, element, parent_alpha):
        if element.hidden or element.style.display == "none":
            return
        rect = element.rect
        if rect is None:
            return
        style = element.style
        alpha = max(0.0, min(1.0, parent_alpha * style.opacity))
        if alpha <= 0:
            return
        if rect.width > 0 and rect.height > 0:
            left, right, bottom, top = self._screen(rect)
            if style.background_color[3] > 0:
                _draw_rounded_fill(
                    left, right, bottom, top, style.border_radius,
                    _scale_color(style.background_color, alpha),
                )
            if style.border_width > 0 and style.border_color[3] > 0:
                _draw_rounded_border(
                    left, right, bottom, top, style.border_radius,
                    style.border_width,
                    _scale_color(style.border_color, alpha),
                )

            content = rect.inset(
                style.padding_left,
                style.padding_top,
                style.padding_right,
                style.padding_bottom,
            )
            if element.tag in TEXT_TAGS:
                self._draw_text(element, content, alpha)
            elif element.tag == "input":
                self._draw_input(element, content, alpha)
            elif element.tag == "img":
                self._draw_image(element, content, alpha)

        if element.tag in CONTAINER_TAGS:
            for child in element.children:
                self._draw_element(child, alpha)

    def _draw_text(self, element, content, alpha):
        text = element.text or ""
        if not text:
            return
        style = element.style
        left, right, bottom, top = self._screen(content)
        center_y = (bottom + top) / 2.0
        if style.text_align == "center":
            x, anchor = (left + right) / 2.0, "center"
        elif style.text_align == "right":
            x, anchor = right, "right"
        else:
            x, anchor = left, "left"
        arcade.draw_text(
            text,
            x,
            center_y,
            _scale_color(style.color, alpha),
            font_size=style.font_size,
            bold=style.bold,
            anchor_x=anchor,
            anchor_y="center",
        )

    def _draw_input(self, element, content, alpha):
        style = element.style
        value = element.value
        placeholder = element.placeholder if not value else ""
        text = value or placeholder
        if not text:
            self._draw_caret(element, content, alpha)
            return
        left, right, bottom, top = self._screen(content)
        center_y = (bottom + top) / 2.0
        color = style.color
        if placeholder:
            color = (color[0], color[1], color[2], color[3] // 2)
        arcade.draw_text(
            text,
            left,
            center_y,
            _scale_color(color, alpha),
            font_size=style.font_size,
            bold=style.bold,
            anchor_x="left",
            anchor_y="center",
        )
        self._draw_caret(element, content, alpha)

    def _draw_caret(self, element, content, alpha):
        if self._focused is not element:
            return
        if int(self._time * 2.0) % 2:
            return
        left, right, bottom, top = self._screen(content)
        prefix = element.value[: self._caret]
        width = self._measure(
            prefix, element.style.font_size, element.style.bold
        )[0]
        x = min(max(left, left + width), right)
        margin = min(4.0, content.height / 4.0)
        arcade.draw_line(
            x,
            bottom + margin,
            x,
            top - margin,
            _scale_color(element.style.color, alpha),
            1.0,
        )

    def _draw_image(self, element, content, alpha):
        if element.image_path is None:
            return
        texture = self._textures.get(element.image_path)
        if texture is None:
            try:
                texture = arcade.load_texture(element.image_path)
            except Exception as exc:
                raise UISubsetError(
                    f"не удалось загрузить изображение "
                    f"{element.image_path}: {exc}"
                ) from exc
            self._textures[element.image_path] = texture
        left, right, bottom, top = self._screen(content)
        arcade.draw_texture_rect(
            texture,
            arcade.LBWH(left, bottom, right - left, top - bottom),
            alpha=max(0, min(255, int(round(255 * alpha)))),
        )

    # -- ввод --------------------------------------------------------------

    def _hit(self, element, x, y):
        if element.hidden or element.style.display == "none":
            return None
        for child in reversed(element.children):
            hit = self._hit(child, x, y)
            if hit is not None:
                return hit
        if element.rect is not None and element.rect.contains(x, y):
            return element
        return None

    def _input_target(self, x, y):
        if self.width <= 0 or self.height <= 0:
            return None
        self.layout()
        return self._hit(self.document.root, x, self.height - y)

    @staticmethod
    def _button_name(button):
        if isinstance(button, int):
            return _BUTTON_NAMES.get(button, str(button))
        return button if button in _NAMED_BUTTONS else str(button)

    def handle_mouse_press(self, x, y, button):
        if self._button_name(button) != "left":
            return False
        target = self._input_target(x, y)
        if target is not None and target.tag == "input":
            self._focus_element(target)
            self._caret = len(target.value)
            return True
        if target is not None and target.tag == "button":
            self._pressed = target
            self.blur()
            return True
        self._pressed = None
        self.blur()
        return False

    def handle_mouse_release(self, x, y, button):
        if self._button_name(button) != "left":
            return False
        pressed = self._pressed
        self._pressed = None
        if pressed is None:
            return False
        target = self._input_target(x, y)
        if target is pressed and pressed.tag == "button":
            self._dispatch("on_click", pressed)
        return True

    def handle_mouse_motion(self, x, y, dx=0, dy=0):
        return False

    def handle_mouse_scroll(self, x, y, scroll_x, scroll_y):
        return False

    def handle_text(self, text):
        element = self._focused
        if element is None or element.hidden or element.style.display == "none":
            return False
        text = "".join(ch for ch in text if ch >= " ")
        if not text:
            return True
        limit = element.max_length
        if limit is not None and len(element.value) + len(text) > limit:
            return True
        value = element.value[: self._caret] + text + element.value[self._caret:]
        self._caret += len(text)
        self._set_value(element, value, notify=True)
        return True

    def _focusable_inputs(self):
        result = []
        for element in self.document.inputs:
            if (not element.hidden
                    and element.style.display != "none"
                    and element.rect is not None):
                result.append(element)
        return result

    def _focus_element(self, element):
        if self._focused is element:
            return
        self.blur()
        self._focused = element
        self._caret = len(element.value)
        self._dispatch("on_focus", element)

    def _cycle_focus(self, backwards):
        inputs = self._focusable_inputs()
        if not inputs:
            return False
        if self._focused in inputs:
            index = inputs.index(self._focused)
            index = (index + (-1 if backwards else 1)) % len(inputs)
        else:
            index = len(inputs) - 1 if backwards else 0
        self._focus_element(inputs[index])
        return True

    def _set_value(self, element, value, *, notify):
        limit = element.max_length
        if limit is not None and len(value) > limit:
            raise UISubsetError(
                f"значение #{element.id or element.tag} длиннее "
                f"maxlength={limit}"
            )
        if value == element.value:
            return
        element.value = value
        self._caret = min(self._caret, len(value))
        if notify:
            self._dispatch("on_change", element, value)

    def handle_key_press(self, key, modifiers=0):
        shift = bool(modifiers & arcade.key.MOD_SHIFT)
        element = self._focused
        if element is None:
            if key == arcade.key.TAB:
                return self._cycle_focus(backwards=shift)
            return False
        if element.hidden or element.style.display == "none":
            self.blur()
            return False
        if key == arcade.key.TAB:
            return self._cycle_focus(backwards=shift)
        if key == arcade.key.ESCAPE:
            self.blur()
            return True
        if key == arcade.key.ENTER:
            self._dispatch("on_submit", element, element.value)
            return True
        if key == arcade.key.BACKSPACE:
            if self._caret > 0:
                value = (
                    element.value[: self._caret - 1]
                    + element.value[self._caret:]
                )
                self._caret -= 1
                self._set_value(element, value, notify=True)
            return True
        if key == arcade.key.DELETE:
            if self._caret < len(element.value):
                value = (
                    element.value[: self._caret]
                    + element.value[self._caret + 1:]
                )
                self._set_value(element, value, notify=True)
            return True
        if key == arcade.key.LEFT:
            self._caret = max(0, self._caret - 1)
            return True
        if key == arcade.key.RIGHT:
            self._caret = min(len(element.value), self._caret + 1)
            return True
        if key == arcade.key.HOME:
            self._caret = 0
            return True
        if key == arcade.key.END:
            self._caret = len(element.value)
            return True
        # Пока input в фокусе, ввод модален: клавиши не уходят в игру.
        return True

    def handle_key_release(self, key, modifiers=0):
        return self._focused is not None

    # -- контроллер --------------------------------------------------------

    def update(self, delta_time):
        if delta_time > 0:
            self._time += delta_time
        if self.width > 0 and self.height > 0:
            self.layout()
            self._dispatch("on_update", delta_time)

    def _dispatch(self, name, *args):
        controller = self.controller
        if controller is None:
            return
        method = getattr(controller, name, None)
        if method is None:
            return
        try:
            method(*args)
        except Exception:
            print(
                f"ui: ошибка контроллера в {name} "
                f"({self.document.path.name})",
                file=sys.stderr,
            )
            traceback.print_exc()


# ---------------------------------------------------------------------------
# Отдельное окно просмотра
# ---------------------------------------------------------------------------


class UIDemoWindow(arcade.Window):
    """Окно для запуска UI-документа без сцены и симуляции."""

    def __init__(
        self,
        document,
        width,
        height,
        *,
        screenshot_path=None,
        smoke=False,
    ):
        super().__init__(
            int(width),
            int(height),
            f"pyengine UI — {document.path.stem}",
            vsync=False,
            update_rate=1.0 / 60.0,
            draw_rate=1.0 / 60.0,
        )
        self.document = document
        self.ui_viewport = UIViewport(document, width=width, height=height)
        self._screenshot_path = (
            Path(screenshot_path) if screenshot_path else None
        )
        self._smoke = bool(smoke or screenshot_path)
        self._smoke_deadline = time.monotonic() + 1.0
        self._smoke_ready = False
        self._smoke_done = False

    def on_update(self, delta_time):
        self.ui_viewport.update(delta_time)
        if (self._smoke
                and not self._smoke_ready
                and time.monotonic() >= self._smoke_deadline):
            self._smoke_ready = True
        if self.ui_viewport.close_requested:
            arcade.exit()

    def on_draw(self):
        self.clear((12, 13, 18, 255))
        self.ui_viewport.draw()
        if self._smoke_ready and not self._smoke_done:
            self._smoke_done = True
            if self._screenshot_path is not None:
                target = self._screenshot_path
                target.parent.mkdir(parents=True, exist_ok=True)
                arcade.get_image().save(target)
                print(f"ui: скриншот сохранён в {target}", flush=True)
            print("ui: smoke ok", flush=True)
            arcade.exit()

    def on_resize(self, width, height):
        viewport = getattr(self, "ui_viewport", None)
        if viewport is not None:
            viewport.resize(width, height)

    def on_mouse_press(self, x, y, button, modifiers):
        self.ui_viewport.handle_mouse_press(x, y, button)

    def on_mouse_release(self, x, y, button, modifiers):
        self.ui_viewport.handle_mouse_release(x, y, button)

    def on_mouse_motion(self, x, y, dx, dy):
        self.ui_viewport.handle_mouse_motion(x, y, dx, dy)

    def on_mouse_drag(self, x, y, dx, dy, buttons, modifiers):
        self.ui_viewport.handle_mouse_motion(x, y, dx, dy)

    def on_mouse_scroll(self, x, y, scroll_x, scroll_y):
        self.ui_viewport.handle_mouse_scroll(x, y, scroll_x, scroll_y)

    def on_text(self, text):
        self.ui_viewport.handle_text(text)

    def on_key_press(self, symbol, modifiers):
        if symbol == arcade.key.ESCAPE and self.ui_viewport.focused is None:
            self.close()
            return
        self.ui_viewport.handle_key_press(symbol, modifiers)

    def on_key_release(self, symbol, modifiers):
        self.ui_viewport.handle_key_release(symbol, modifiers)


def parse_ui_size(value):
    if not isinstance(value, str):
        raise UISubsetError("--ui-size ожидает строку вида 960x640")
    match = UI_SIZE_RE.match(value.strip())
    if not match:
        raise UISubsetError("--ui-size ожидает строку вида 960x640")
    width = int(match.group("w"))
    height = int(match.group("h"))
    if width < 64 or height < 64:
        raise UISubsetError("--ui-size: минимальный размер окна 64x64")
    return width, height


def run_ui(path, size="960x640", *, screenshot=None, smoke=False):
    """Запустить UI-документ в отдельном окне.  Возвращает код выхода."""

    try:
        width, height = parse_ui_size(size)
        document = load_document(path)
    except UISubsetError as exc:
        print(f"ui: ошибка: {exc}", file=sys.stderr, flush=True)
        return 2

    window = UIDemoWindow(
        document,
        width,
        height,
        screenshot_path=screenshot,
        smoke=smoke,
    )
    window  # окно остаётся живым до arcade.run()
    arcade.run()
    return 0


__all__ = [
    "UIDemoWindow",
    "UIView",
    "UIViewport",
    "load_controller",
    "parse_ui_size",
    "run_ui",
]
