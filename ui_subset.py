"""Строгий HTML/CSS-подобный subset для нативного UI pyengine.

Модуль намеренно не импортирует Arcade и не требует окна: разметка, стили,
схема, ошибки и раскладка полностью проверяются обычными unit-тестами.
Нативная отрисовка, ввод и Python-контроллеры живут в ``ui_runtime.py``.

Любая конструкция вне зафиксированной схемы считается ошибкой
``UISubsetError``.  Молчаливого игнорирования нет: неизвестные теги,
атрибуты, селекторы, свойства, единицы и значения отклоняются до запуска.
"""

from __future__ import annotations

import bisect
import math
import re
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Callable


# ---------------------------------------------------------------------------
# Схема: теги, атрибуты, структура
# ---------------------------------------------------------------------------

UI_SUBSET_VERSION = 1

CONTAINER_TAGS = frozenset({"ui", "div"})
TEXT_TAGS = frozenset({"span", "label", "button"})
VOID_TAGS = frozenset({"input", "img"})
TAGS = CONTAINER_TAGS | TEXT_TAGS | VOID_TAGS

GLOBAL_ATTRS = frozenset({"id", "class"})
TAG_ATTRS = {
    "ui": frozenset({"controller", "stylesheet"}),
    "div": frozenset(),
    "span": frozenset(),
    "label": frozenset(),
    "button": frozenset(),
    "input": frozenset({"type", "value", "placeholder", "maxlength"}),
    "img": frozenset({"src"}),
}

IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*$")
CONTROLLER_RE = re.compile(
    r"^(?P<module>[A-Za-z_][A-Za-z0-9_]*):(?P<class>[A-Za-z_][A-Za-z0-9_]*)$"
)
HEX_COLOR_RE = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$")
LENGTH_RE = re.compile(r"^(?P<num>\d+(?:\.\d+)?|\.\d+)(?P<unit>px|%)?$")

DEFAULT_TEXT_COLOR = (232, 234, 242, 255)
TRANSPARENT = (0, 0, 0, 0)

# Значения по умолчанию для конкретных тегов.  Это часть схемы: они
# перечислены в docs/UI_SUBSET.md и не должны меняться без обновления памятки.
TAG_DEFAULTS = {
    "ui": {},
    "div": {},
    "span": {"text_align": "left"},
    "label": {"text_align": "left"},
    "button": {
        "padding_top": 8.0,
        "padding_right": 12.0,
        "padding_bottom": 8.0,
        "padding_left": 12.0,
        "background_color": (58, 63, 85, 255),
        "border_width": 1.0,
        "border_color": (90, 98, 122, 255),
        "border_radius": 4.0,
        "text_align": "center",
    },
    "input": {
        "padding_top": 6.0,
        "padding_right": 8.0,
        "padding_bottom": 6.0,
        "padding_left": 8.0,
        "background_color": (24, 27, 36, 255),
        "border_width": 1.0,
        "border_color": (90, 98, 122, 255),
        "border_radius": 4.0,
        "text_align": "left",
    },
    "img": {},
}

# Размеры input по умолчанию задаются в layout, а не в CSS-схеме, чтобы
# ``width: auto`` оставался единым значением.
INPUT_DEFAULT_WIDTH = 180.0
INPUT_DEFAULT_HEIGHT = 32.0

CONTAINER_ONLY_PROPERTIES = frozenset(
    {"flex-direction", "justify-content", "align-items", "gap"}
)
TEXT_STYLE_TAGS = frozenset({"span", "label", "button", "input"})
TEXT_ALIGN_TAGS = frozenset({"span", "label", "button"})
ROOT_FORBIDDEN_PROPERTIES = frozenset(
    {"width", "height", "margin", "align-self", "flex-grow", "display"}
)


# ---------------------------------------------------------------------------
# Ошибки и позиции в исходнике
# ---------------------------------------------------------------------------


class UISubsetError(Exception):
    """Нарушение зафиксированного UI-subset."""

    def __init__(self, message, *, source=None, line=None, column=None):
        self.message = message
        self.source = source
        self.line = line
        self.column = column
        super().__init__(self._format())

    def _format(self):
        if self.source and self.line is not None:
            return (
                f"{self.source}:{self.line}:{self.column or 1}: {self.message}"
            )
        return self.message


class _SourceText:
    """Текст с быстрым переводом индекса в строку/колонку."""

    def __init__(self, text, source):
        self.text = text
        self.source = source
        self._starts = [0]
        for index, char in enumerate(text):
            if char == "\n":
                self._starts.append(index + 1)

    def location(self, index):
        index = max(0, min(index, len(self.text)))
        row = bisect.bisect_right(self._starts, index) - 1
        return row + 1, index - self._starts[row] + 1

    def error(self, message, index=None):
        line, column = self.location(len(self.text) if index is None else index)
        return UISubsetError(
            message, source=self.source, line=line, column=column
        )


# ---------------------------------------------------------------------------
# Стили и геометрия
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Length:
    """Длина: px, процент от родительского content box или auto."""

    value: float = 0.0
    unit: str = "px"
    auto: bool = False

    def resolve(self, parent_size):
        if self.auto:
            return None
        if self.unit == "%":
            return parent_size * self.value / 100.0
        return self.value

    def __str__(self):
        if self.auto:
            return "auto"
        unit = "%" if self.unit == "%" else "px"
        return f"{self.value:g}{unit}"


AUTO = Length(auto=True)


@dataclass
class Rect:
    x: float
    y: float
    width: float
    height: float

    @property
    def right(self):
        return self.x + self.width

    @property
    def bottom(self):
        return self.y + self.height

    def contains(self, x, y):
        return (
            self.x <= x < self.right
            and self.y <= y < self.bottom
        )

    def inset(self, left, top, right, bottom):
        width = max(0.0, self.width - left - right)
        height = max(0.0, self.height - top - bottom)
        return Rect(self.x + left, self.y + top, width, height)


@dataclass
class ComputedStyle:
    display: str = "flex"
    flex_direction: str = "row"
    justify_content: str = "flex-start"
    align_items: str = "stretch"
    align_self: str = "auto"
    flex_grow: float = 0.0
    gap: float = 0.0
    width: Length = AUTO
    height: Length = AUTO
    padding_top: float = 0.0
    padding_right: float = 0.0
    padding_bottom: float = 0.0
    padding_left: float = 0.0
    margin_top: float = 0.0
    margin_right: float = 0.0
    margin_bottom: float = 0.0
    margin_left: float = 0.0
    background_color: tuple = TRANSPARENT
    color: tuple = DEFAULT_TEXT_COLOR
    font_size: float = 16.0
    bold: bool = False
    text_align: str = "left"
    border_width: float = 0.0
    border_color: tuple = TRANSPARENT
    border_radius: float = 0.0
    opacity: float = 1.0


def _style_defaults(tag):
    values = {item.name: getattr(ComputedStyle(), item.name) for item in fields(ComputedStyle)}
    values.update(TAG_DEFAULTS.get(tag, {}))
    return values


@dataclass(frozen=True)
class ControllerSpec:
    module: str
    class_name: str

    def __str__(self):
        return f"{self.module}:{self.class_name}"


# ---------------------------------------------------------------------------
# Модель документа
# ---------------------------------------------------------------------------


@dataclass
class UIElement:
    tag: str
    attrs: dict = field(default_factory=dict)
    children: list = field(default_factory=list)
    text: str | None = None
    id: str | None = None
    classes: tuple = ()
    line: int = 0
    column: int = 0
    style: ComputedStyle = field(default_factory=ComputedStyle)
    rect: Rect | None = None
    value: str = ""
    hidden: bool = False
    image_path: Path | None = None
    controller_spec: ControllerSpec | None = None

    @property
    def placeholder(self):
        return self.attrs.get("placeholder", "")

    @property
    def max_length(self):
        raw = self.attrs.get("maxlength")
        return None if raw is None else int(raw)

    def walk(self):
        stack = [self]
        while stack:
            element = stack.pop()
            yield element
            stack.extend(reversed(element.children))

    def find(self, element_id):
        for element in self.walk():
            if element.id == element_id:
                return element
        return None


@dataclass
class UIDocument:
    path: Path
    root: UIElement
    stylesheet: Path | None
    controller: ControllerSpec | None
    source: str
    index: dict = field(default_factory=dict)

    @property
    def inputs(self):
        return [
            element
            for element in self.root.walk()
            if element.tag == "input"
        ]

    def find(self, element_id):
        return self.index.get(element_id)


# ---------------------------------------------------------------------------
# Парсер разметки
# ---------------------------------------------------------------------------


class _MarkupParser:
    def __init__(self, text, source):
        self.src = _SourceText(text, source)
        self.text = text
        self.i = 0
        self.n = len(text)

    def error(self, message, index=None):
        return self.src.error(message, self.i if index is None else index)

    def _skip_space(self):
        while self.i < self.n and self.text[self.i].isspace():
            self.i += 1

    def _skip_comment(self):
        end = self.text.find("-->", self.i + 4)
        if end < 0:
            raise self.error("незакрытый комментарий <!-- ... -->")
        self.i = end + 3

    def _skip_space_and_comments(self):
        while True:
            self._skip_space()
            if self.text.startswith("<!--", self.i):
                self._skip_comment()
                continue
            return

    def _read_name(self, pattern, what):
        match = pattern.match(self.text, self.i)
        if not match:
            raise self.error(f"ожидается {what}")
        self.i = match.end()
        return match.group(0)

    def parse(self):
        self._skip_space_and_comments()
        if not self.text.startswith("<", self.i):
            raise self.error("документ должен начинаться с корневого <ui>")
        root = self._parse_element(is_root=True)
        self._skip_space_and_comments()
        if self.i != self.n:
            raise self.error("после </ui> есть лишние данные")
        return root

    def _parse_element(self, is_root=False):
        start = self.i
        if not self.text.startswith("<", self.i):
            raise self.error("ожидается открывающий тег")
        self.i += 1
        if self.i < self.n and self.text[self.i] == "/":
            raise self.error("неожиданный закрывающий тег", start)
        tag_start = self.i
        tag = self._read_name(re.compile(r"[A-Za-z][A-Za-z0-9-]*"), "имя тега")
        if tag != tag.lower():
            raise self.error("имена тегов пишутся строчными буквами", tag_start)
        if tag not in TAGS:
            raise self.error(f"неизвестный тег <{tag}>", tag_start)
        if is_root and tag != "ui":
            raise self.error("корневым элементом должен быть <ui>", tag_start)
        if not is_root and tag == "ui":
            raise self.error("<ui> разрешён только как корень документа", tag_start)

        attrs = {}
        self_closing = False
        while True:
            self._skip_space()
            if self.i >= self.n:
                raise self.error("тег не закрыт символом '>'", start)
            if self.text[self.i] == ">":
                self.i += 1
                break
            if self.text[self.i] == "/":
                if not self.text.startswith("/>", self.i):
                    raise self.error("ожидается '/>'")
                self.i += 2
                self_closing = True
                break
            attr_start = self.i
            name = self._read_name(
                re.compile(r"[A-Za-z][A-Za-z0-9-]*"), "имя атрибута"
            )
            if name != name.lower():
                raise self.error("имена атрибутов пишутся строчными", attr_start)
            if name in attrs:
                raise self.error(f"атрибут {name} повторяется", attr_start)
            self._skip_space()
            if self.i >= self.n or self.text[self.i] != "=":
                raise self.error(f"у атрибута {name} ожидается '=\"...\"'")
            self.i += 1
            self._skip_space()
            if self.i >= self.n or self.text[self.i] not in "\"'":
                raise self.error(f"значение атрибута {name} должно быть в кавычках")
            quote = self.text[self.i]
            self.i += 1
            value_start = self.i
            value_end = self.text.find(quote, self.i)
            if value_end < 0:
                raise self.error(f"незакрытая кавычка у атрибута {name}", attr_start)
            attrs[name] = self.text[value_start:value_end]
            self.i = value_end + 1

        line, column = self.src.location(start)
        element = UIElement(
            tag=tag, attrs=attrs, line=line, column=column
        )
        self._apply_attrs(element, start)

        if self_closing:
            if tag not in VOID_TAGS:
                raise self.error(
                    f"<{tag}> нельзя записывать как самозакрывающийся", start
                )
            return element
        if tag in VOID_TAGS:
            raise self.error(
                f"<{tag}> обязан быть самозакрывающимся: <{tag} ... />", start
            )

        text_parts = []
        while True:
            if self.i >= self.n:
                raise self.error(f"тег <{tag}> не закрыт", start)
            if self.text.startswith("<!--", self.i):
                self._skip_comment()
                continue
            if self.text.startswith("</", self.i):
                close_start = self.i
                self.i += 2
                self._skip_space()
                close_name = self._read_name(
                    re.compile(r"[A-Za-z][A-Za-z0-9-]*"), "имя тега"
                )
                self._skip_space()
                if self.i >= self.n or self.text[self.i] != ">":
                    raise self.error("ожидается '>' в закрывающем теге")
                self.i += 1
                if close_name != tag:
                    raise self.error(
                        f"ожидается </{tag}>, найдено </{close_name}>",
                        close_start,
                    )
                break
            if self.text[self.i] == "<":
                if tag not in CONTAINER_TAGS:
                    raise self.error(
                        f"<{tag}> не может содержать дочерние элементы"
                    )
                element.children.append(self._parse_element())
                continue
            text_start = self.i
            next_tag = self.text.find("<", self.i)
            if next_tag < 0:
                next_tag = self.n
            raw = self.text[text_start:next_tag]
            self.i = next_tag
            if raw.strip():
                if tag in TEXT_TAGS:
                    text_parts.append(raw)
                else:
                    raise self.error(
                        f"текст допустим только внутри <span>, <label> и "
                        f"<button>, а не внутри <{tag}>",
                        text_start,
                    )

        if tag in TEXT_TAGS:
            text = " ".join("".join(text_parts).split())
            element.text = text or None
        return element

    def _apply_attrs(self, element, tag_start):
        tag = element.tag
        allowed = GLOBAL_ATTRS | TAG_ATTRS.get(tag, frozenset())
        for name, value in element.attrs.items():
            if name not in allowed:
                raise self.error(
                    f"атрибут {name} не поддерживается у <{tag}>",
                    self._index_of_attr(tag_start, name),
                )

        element.id = element.attrs.get("id")
        if element.id is not None:
            if not IDENT_RE.match(element.id):
                raise self.error(
                    f"недопустимый id {element.id!r}: ожидается "
                    "[A-Za-z_][A-Za-z0-9_-]*",
                    self._index_of_attr(tag_start, "id"),
                )
            if element.id == "":
                raise self.error("id не может быть пустым")
        class_value = element.attrs.get("class")
        classes = []
        if class_value is not None:
            for token in class_value.split():
                if not IDENT_RE.match(token):
                    raise self.error(
                        f"недопустимый класс {token!r}: ожидается "
                        "[A-Za-z_][A-Za-z0-9_-]*",
                        self._index_of_attr(tag_start, "class"),
                    )
                if token not in classes:
                    classes.append(token)
            if not classes:
                raise self.error(
                    "class не может быть пустым",
                    self._index_of_attr(tag_start, "class"),
                )
        element.classes = tuple(classes)

        if tag == "ui":
            controller = element.attrs.get("controller")
            if controller is not None:
                element.controller_spec = parse_controller(
                    controller,
                    source=self.src.source,
                    line=element.line,
                    column=element.column,
                )

        if tag == "img":
            src = element.attrs.get("src", "")
            if not src:
                raise self.error("у <img> обязателен непустой src")

        if tag == "input":
            input_type = element.attrs.get("type", "text")
            if input_type != "text":
                raise self.error(
                    f"тип input {input_type!r} не поддерживается; "
                    "разрешён только text",
                    self._index_of_attr(tag_start, "type"),
                )
            element.value = element.attrs.get("value", "")
            maxlength = element.attrs.get("maxlength")
            if maxlength is not None:
                if not maxlength.isdigit():
                    raise self.error(
                        "maxlength должен быть целым неотрицательным числом",
                        self._index_of_attr(tag_start, "maxlength"),
                    )
                if len(element.value) > int(maxlength):
                    raise self.error(
                        "начальное value длиннее maxlength",
                        self._index_of_attr(tag_start, "value"),
                    )

    def _index_of_attr(self, tag_start, name):
        found = self.text.find(name, tag_start)
        return found if found >= 0 else tag_start


def parse_controller(value, *, source=None, line=None, column=None):
    if not isinstance(value, str):
        raise UISubsetError(
            "controller должен быть строкой вида module:Class",
            source=source,
            line=line,
            column=column,
        )
    match = CONTROLLER_RE.match(value)
    if not match:
        raise UISubsetError(
            f"недопустимый controller {value!r}: ожидается "
            "'module:Class', где module — имя файла рядом с разметкой",
            source=source,
            line=line,
            column=column,
        )
    return ControllerSpec(match.group("module"), match.group("class"))


def _validate_tree(root, source):
    seen = {}
    interactive = []
    for element in root.walk():
        if element.id is not None:
            if element.id in seen:
                raise UISubsetError(
                    f"id {element.id!r} повторяется",
                    source=source,
                    line=element.line,
                    column=element.column,
                )
            seen[element.id] = element
        if element.tag in ("button", "input"):
            interactive.append(element)

    if interactive and root.controller_spec is None:
        element = interactive[0]
        raise UISubsetError(
            "документ с <button> или <input> обязан задать "
            "controller=\"module:Class\" у корневого <ui>",
            source=source,
            line=element.line,
            column=element.column,
        )
    return seen


def parse_markup(text, source="<ui>"):
    """Разобрать разметку без CSS.  Возвращает корневой ``UIElement``."""

    if text.startswith("\ufeff"):
        text = text[1:]
    root = _MarkupParser(text, source).parse()
    _validate_tree(root, source)
    return root


# ---------------------------------------------------------------------------
# Парсер CSS
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Selector:
    tag: str | None
    element_id: str | None
    classes: tuple
    specificity: tuple

    def matches(self, element):
        if self.tag is not None and element.tag != self.tag:
            return False
        if self.element_id is not None and element.id != self.element_id:
            return False
        if any(token not in element.classes for token in self.classes):
            return False
        return True


@dataclass
class Declaration:
    css_name: str
    fields: tuple
    line: int
    column: int


@dataclass
class Rule:
    selector: Selector
    declarations: list
    order: int
    line: int
    column: int


def _strip_css_comments(src):
    text = src.text
    out = list(text)
    index = 0
    while True:
        start = text.find("/*", index)
        if start < 0:
            break
        end = text.find("*/", start + 2)
        if end < 0:
            raise src.error("незакрытый комментарий /* ... */", start)
        for offset in range(start, end + 2):
            if out[offset] not in "\r\n":
                out[offset] = " "
        index = end + 2
    return "".join(out)


def _parse_selector_part(raw, src, index):
    part = raw.strip()
    if not part:
        raise src.error("пустой селектор", index)
    if any(ch in part for ch in " \t\r\n"):
        raise src.error(
            "комбинаторы (' ', '>', '+', '~') не поддерживаются", index
        )
    if any(ch in part for ch in ">+~"):
        raise src.error(
            "комбинаторы (' ', '>', '+', '~') не поддерживаются", index
        )
    if "*" in part:
        raise src.error("универсальный селектор '*' не поддерживается", index)
    if "[" in part or "]" in part:
        raise src.error("селекторы атрибутов не поддерживаются", index)
    if ":" in part:
        raise src.error("псевдоклассы и псевдоэлементы не поддерживаются", index)

    tag = None
    element_id = None
    classes = []
    position = 0
    if part[0] not in ".#":
        match = re.match(r"[A-Za-z][A-Za-z0-9-]*", part)
        if not match:
            raise src.error(f"недопустимый селектор {part!r}", index)
        tag = match.group(0)
        if tag != tag.lower():
            raise src.error("имена тегов в CSS пишутся строчными", index)
        if tag not in TAGS:
            raise src.error(f"неизвестный тег в селекторе: {tag}", index)
        position = match.end()

    while position < len(part):
        marker = part[position]
        if marker not in ".#":
            raise src.error(f"недопустимый символ {marker!r} в селекторе", index)
        match = re.match(r"[A-Za-z_][A-Za-z0-9_-]*", part[position + 1:])
        if not match:
            raise src.error(f"пустое имя после {marker!r} в селекторе", index)
        name = match.group(0)
        if marker == ".":
            if name not in classes:
                classes.append(name)
        else:
            if element_id is not None:
                raise src.error("в селекторе допускается только один #id", index)
            element_id = name
        position += 1 + match.end()

    specificity = (1 if element_id else 0, len(classes), 1 if tag else 0)
    return Selector(tag, element_id, tuple(classes), specificity)


def _split_selector_list(raw, src, index):
    selectors = []
    for part in raw.split(","):
        selectors.append(_parse_selector_part(part, src, index))
    return selectors


def _parse_length(raw, *, allow_auto=False, allow_percent=False, name="length"):
    value = raw.strip()
    if allow_auto and value == "auto":
        return AUTO
    if re.match(r"^-\s*\d", value):
        raise ValueError(f"{name}: отрицательные значения не поддерживаются")
    match = LENGTH_RE.match(value)
    if not match:
        raise ValueError(f"{name}: ожидается число с px или %")
    unit = match.group("unit")
    number = float(match.group("num"))
    if unit is None:
        if number != 0:
            raise ValueError(
                f"{name}: единица обязательна (px, а где разрешено — %); "
                "без единицы допускается только 0"
            )
        unit = "px"
    if not math.isfinite(number):
        raise ValueError(f"{name}: значение должно быть конечным")
    if unit == "%" and not allow_percent:
        raise ValueError(f"{name}: проценты здесь не поддерживаются")
    if number < 0:
        raise ValueError(f"{name}: отрицательные значения не поддерживаются")
    return Length(number, unit)


def _parse_color(raw):
    value = raw.strip()
    if value == "transparent":
        return TRANSPARENT
    if not HEX_COLOR_RE.match(value):
        raise ValueError(
            "цвет задаётся как transparent, #rgb, #rrggbb или #rrggbbaa"
        )
    digits = value[1:]
    if len(digits) == 3:
        r, g, b = (int(ch * 2, 16) for ch in digits)
        return (r, g, b, 255)
    if len(digits) == 6:
        return (
            int(digits[0:2], 16),
            int(digits[2:4], 16),
            int(digits[4:6], 16),
            255,
        )
    return (
        int(digits[0:2], 16),
        int(digits[2:4], 16),
        int(digits[4:6], 16),
        int(digits[6:8], 16),
    )


def _parse_number(raw, *, name="number", maximum=None):
    value = raw.strip()
    try:
        number = float(value)
    except ValueError:
        raise ValueError(f"{name}: ожидается число") from None
    if not math.isfinite(number):
        raise ValueError(f"{name}: значение должно быть конечным")
    if number < 0:
        raise ValueError(f"{name}: отрицательные значения не поддерживаются")
    if maximum is not None and number > maximum:
        raise ValueError(f"{name}: значение не может быть больше {maximum:g}")
    return number


def _parse_padding(raw):
    parts = raw.split()
    if not 1 <= len(parts) <= 4:
        raise ValueError("padding: ожидается 1–4 значения в px")
    top, right, bottom, left = _expand_four(parts, _parse_px)
    return {
        "padding_top": top,
        "padding_right": right,
        "padding_bottom": bottom,
        "padding_left": left,
    }


def _parse_margin(raw):
    parts = raw.split()
    if not 1 <= len(parts) <= 4:
        raise ValueError("margin: ожидается 1–4 значения в px")
    top, right, bottom, left = _expand_four(parts, _parse_px)
    return {
        "margin_top": top,
        "margin_right": right,
        "margin_bottom": bottom,
        "margin_left": left,
    }


def _parse_px(raw):
    return _parse_length(raw, name="px").value


def _positive_length(raw, name):
    value = _parse_length(raw, name=name).value
    if value <= 0:
        raise ValueError(f"{name}: значение должно быть больше нуля")
    return value


def _expand_four(parts, parser):
    values = [parser(part) for part in parts]
    if len(values) == 1:
        return values[0], values[0], values[0], values[0]
    if len(values) == 2:
        return values[0], values[1], values[0], values[1]
    if len(values) == 3:
        return values[0], values[1], values[2], values[1]
    return values[0], values[1], values[2], values[3]


def _enum(*allowed):
    allowed = set(allowed)

    def parser(raw):
        value = raw.strip()
        if value not in allowed:
            raise ValueError(
                "допустимые значения: " + ", ".join(sorted(allowed))
            )
        return value

    return parser


PROPERTY_PARSERS = {
    "display": lambda raw: {"display": _enum("flex", "none")(raw)},
    "flex-direction": lambda raw: {
        "flex_direction": _enum("row", "column")(raw)
    },
    "justify-content": lambda raw: {
        "justify_content": _enum(
            "flex-start", "center", "flex-end", "space-between", "space-around"
        )(raw)
    },
    "align-items": lambda raw: {
        "align_items": _enum(
            "flex-start", "center", "flex-end", "stretch"
        )(raw)
    },
    "align-self": lambda raw: {
        "align_self": _enum(
            "auto", "flex-start", "center", "flex-end", "stretch"
        )(raw)
    },
    "flex-grow": lambda raw: {
        "flex_grow": _parse_number(raw, name="flex-grow")
    },
    "gap": lambda raw: {"gap": _parse_px(raw)},
    "width": lambda raw: {
        "width": _parse_length(
            raw, allow_auto=True, allow_percent=True, name="width"
        )
    },
    "height": lambda raw: {
        "height": _parse_length(
            raw, allow_auto=True, allow_percent=True, name="height"
        )
    },
    "padding": _parse_padding,
    "margin": _parse_margin,
    "background-color": lambda raw: {"background_color": _parse_color(raw)},
    "color": lambda raw: {"color": _parse_color(raw)},
    "font-size": lambda raw: {
        "font_size": _positive_length(raw, "font-size")
    },
    "font-weight": lambda raw: {
        "bold": _enum("normal", "bold")(raw) == "bold"
    },
    "text-align": lambda raw: {
        "text_align": _enum("left", "center", "right")(raw)
    },
    "border-width": lambda raw: {
        "border_width": _parse_length(raw, name="border-width").value
    },
    "border-color": lambda raw: {"border_color": _parse_color(raw)},
    "border-radius": lambda raw: {
        "border_radius": _parse_length(raw, name="border-radius").value
    },
    "opacity": lambda raw: {
        "opacity": _parse_number(raw, name="opacity", maximum=1.0)
    },
}


def _validate_property_for_tag(declaration, element, source):
    name = declaration.css_name
    tag = element.tag
    message = None

    if name in CONTAINER_ONLY_PROPERTIES and tag not in CONTAINER_TAGS:
        message = f"свойство {name} допустимо только для <ui> и <div>"
    elif name in ("color", "font-size", "font-weight") and tag not in TEXT_STYLE_TAGS:
        message = (
            f"свойство {name} допустимо только для текстовых элементов "
            "(span, label, button, input)"
        )
    elif name == "text-align" and tag not in TEXT_ALIGN_TAGS:
        message = (
            "свойство text-align допустимо только для span, label и button"
        )
    elif name in ROOT_FORBIDDEN_PROPERTIES and tag == "ui":
        message = f"свойство {name} нельзя задавать корневому <ui>"
    elif name == "border-radius" and tag == "img":
        message = "border-radius не поддерживается для <img>"

    if message is not None:
        raise UISubsetError(
            message,
            source=source,
            line=element.line,
            column=element.column,
        )


def parse_css(text, source="<css>"):
    if text.startswith("\ufeff"):
        text = text[1:]
    src = _SourceText(text, source)
    body = _strip_css_comments(src)
    rules = []
    index = 0
    order = 0
    while True:
        while index < len(body) and body[index].isspace():
            index += 1
        if index >= len(body):
            break
        if body[index] == "@":
            raise src.error("at-правила (@media, @import и т.п.) не поддерживаются", index)
        selector_start = index
        brace = body.find("{", index)
        if brace < 0:
            raise src.error("ожидается блок правила '{ ... }'", index)
        selector_raw = body[selector_start:brace]
        if "}" in selector_raw:
            raise src.error("лишняя '}' в селекторе", selector_start)
        if ";" in selector_raw:
            raise src.error("ожидается '{' после селектора", selector_start)
        selectors = _split_selector_list(selector_raw, src, selector_start)
        close = body.find("}", brace + 1)
        if close < 0:
            raise src.error("блок правила не закрыт '}'", brace)
        declarations = _parse_declarations(
            body, brace + 1, close, src
        )
        line, column = src.location(selector_start)
        for selector in selectors:
            rules.append(
                Rule(selector, declarations, order, line, column)
            )
            order += 1
        index = close + 1
    return rules


def _parse_declarations(body, start, end, src):
    declarations = []
    index = start
    while index < end:
        while index < end and (body[index].isspace() or body[index] == ";"):
            index += 1
        if index >= end:
            break
        declaration_start = index
        colon = body.find(":", index, end)
        if colon < 0:
            raise src.error("ожидается 'property: value'", index)
        semicolon = body.find(";", colon + 1, end)
        if semicolon < 0:
            semicolon = end
        prop = body[index:colon].strip()
        value = body[colon + 1:semicolon].strip()
        if not prop:
            raise src.error("пустое имя CSS-свойства", index)
        if not re.match(r"^[a-z][a-z0-9-]*$", prop):
            raise src.error(
                f"имя CSS-свойства пишется строчными: {prop!r}",
                declaration_start,
            )
        if prop not in PROPERTY_PARSERS:
            raise src.error(f"неизвестное CSS-свойство {prop!r}", declaration_start)
        if not value:
            raise src.error(f"у свойства {prop} пустое значение", declaration_start)
        if "!" in value:
            raise src.error("'!important' не поддерживается", declaration_start)
        if "(" in value or ")" in value:
            raise src.error("функции в CSS-значениях не поддерживаются", declaration_start)
        try:
            parsed = PROPERTY_PARSERS[prop](value)
        except ValueError as exc:
            raise src.error(str(exc), declaration_start) from None
        line, column = src.location(declaration_start)
        declarations.append(
            Declaration(prop, tuple(parsed.items()), line, column)
        )
        index = semicolon + 1
    return declarations


# ---------------------------------------------------------------------------
# Вычисление стилей
# ---------------------------------------------------------------------------


def compute_styles(root, rules, source="<ui>"):
    """Применить CSS к дереву и заполнить ``element.style``."""

    def visit(element):
        values = _style_defaults(element.tag)
        matched = [rule for rule in rules if rule.selector.matches(element)]
        matched.sort(key=lambda rule: (rule.selector.specificity, rule.order))
        for rule in matched:
            for declaration in rule.declarations:
                _validate_property_for_tag(declaration, element, source)
                for name, value in declaration.fields:
                    values[name] = value
        style = ComputedStyle(**values)
        if style.border_width > 0 and style.border_color[3] == 0:
            raise UISubsetError(
                "при border-width > 0 обязателен непрозрачный border-color",
                source=source,
                line=element.line,
                column=element.column,
            )
        if (style.border_radius > 0
                and style.border_width > style.border_radius):
            raise UISubsetError(
                "border-width не может быть больше border-radius",
                source=source,
                line=element.line,
                column=element.column,
            )
        element.style = style
        for child in element.children:
            visit(child)

    visit(root)


# ---------------------------------------------------------------------------
# Загрузка документа
# ---------------------------------------------------------------------------


def _relative_path(base_dir, value, *, source, line, column, what):
    raw = Path(value)
    if raw.is_absolute():
        raise UISubsetError(
            f"{what}: путь должен быть относительным: {value}",
            source=source,
            line=line,
            column=column,
        )
    resolved_base = base_dir.resolve()
    resolved = (resolved_base / raw).resolve()
    if resolved != resolved_base and resolved_base not in resolved.parents:
        raise UISubsetError(
            f"{what}: путь выходит за каталог документа: {value}",
            source=source,
            line=line,
            column=column,
        )
    return resolved


def _load_stylesheet(path, root, source):
    base_dir = path.parent
    declared = root.attrs.get("stylesheet")
    if declared is not None:
        if not declared:
            raise UISubsetError(
                "stylesheet не может быть пустым",
                source=source,
                line=root.line,
                column=root.column,
            )
        stylesheet = _relative_path(
            base_dir,
            declared,
            source=source,
            line=root.line,
            column=root.column,
            what="stylesheet",
        )
        if not stylesheet.is_file():
            raise UISubsetError(
                f"stylesheet не найден: {stylesheet}",
                source=source,
                line=root.line,
                column=root.column,
            )
        return stylesheet

    candidate = path.with_name(path.name[:-5] + ".css")
    return candidate if candidate.is_file() else None


def load_document(path):
    """Загрузить ``*.ui.html`` вместе со стилями и проверить схему."""

    path = Path(path).expanduser().resolve()
    if not path.is_file():
        raise UISubsetError(f"UI-документ не найден: {path}")
    if not path.name.endswith(".ui.html"):
        raise UISubsetError(
            f"UI-документ должен иметь расширение .ui.html: {path.name}"
        )
    source = str(path)
    try:
        text = path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError as exc:
        raise UISubsetError(
            f"UI-документ должен быть в UTF-8: {exc}", source=source
        ) from None
    root = parse_markup(text, source=source)

    stylesheet = _load_stylesheet(path, root, source)
    rules = []
    if stylesheet is not None:
        try:
            css_text = stylesheet.read_text(encoding="utf-8-sig")
        except UnicodeDecodeError as exc:
            raise UISubsetError(
                f"CSS должен быть в UTF-8: {exc}", source=str(stylesheet)
            ) from None
        rules = parse_css(css_text, source=str(stylesheet))
    compute_styles(root, rules, source=source)

    for element in root.walk():
        if element.tag != "img":
            continue
        if element.style.width.auto or element.style.height.auto:
            raise UISubsetError(
                "для <img> обязательны width и height в px в CSS",
                source=source,
                line=element.line,
                column=element.column,
            )
        if element.style.width.unit == "%" or element.style.height.unit == "%":
            raise UISubsetError(
                "width и height у <img> должны быть в px, не в %",
                source=source,
                line=element.line,
                column=element.column,
            )
        element.image_path = _relative_path(
            path.parent,
            element.attrs["src"],
            source=source,
            line=element.line,
            column=element.column,
            what="src",
        )
        if not element.image_path.is_file():
            raise UISubsetError(
                f"изображение не найдено: {element.image_path}",
                source=source,
                line=element.line,
                column=element.column,
            )

    index = _validate_tree(root, source)
    return UIDocument(
        path=path,
        root=root,
        stylesheet=stylesheet,
        controller=root.controller_spec,
        source=source,
        index=index,
    )


# ---------------------------------------------------------------------------
# Раскладка
# ---------------------------------------------------------------------------

MeasureText = Callable[[str, float, bool], tuple]


def fallback_measure_text(text, font_size, bold):
    """Предсказуемая оценка текста для тестов и чистого layout."""

    width = len(text) * font_size * 0.55
    if bold:
        width *= 1.06
    return width, font_size * 1.25


def _content_rect(rect, style):
    return rect.inset(
        style.padding_left,
        style.padding_top,
        style.padding_right,
        style.padding_bottom,
    )


def _visible(element):
    return not element.hidden and element.style.display != "none"


class _Layout:
    def __init__(self, document, width, height, measure_text):
        self.document = document
        self.source = document.source
        self.measure = measure_text
        self.width = width
        self.height = height
        self._intrinsic_cache = {}

    def error(self, element, message):
        return UISubsetError(
            message,
            source=self.source,
            line=element.line,
            column=element.column,
        )

    def intrinsic(self, element):
        key = id(element)
        cached = self._intrinsic_cache.get(key)
        if cached is not None:
            return cached
        width, height = self._intrinsic_uncached(element)
        self._intrinsic_cache[key] = (width, height)
        return width, height

    def _intrinsic_length(self, length, element, name):
        if length.auto:
            return None
        if length.unit == "%":
            raise self.error(
                element,
                f"{name}: процент нельзя вычислить внутри контейнера "
                "с auto-размером; задайте размер родителя в px",
            )
        return length.value

    def _intrinsic_uncached(self, element):
        style = element.style
        if not _visible(element):
            return 0.0, 0.0
        explicit_w = self._intrinsic_length(style.width, element, "width")
        explicit_h = self._intrinsic_length(style.height, element, "height")
        if explicit_w is not None and explicit_h is not None:
            return max(0.0, explicit_w), max(0.0, explicit_h)

        if element.tag in CONTAINER_TAGS:
            children = [child for child in element.children if _visible(child)]
            gap = style.gap * max(0, len(children) - 1) if children else 0.0
            main_values = []
            cross_values = []
            for child in children:
                child_w, child_h = self.intrinsic(child)
                child_style = child.style
                outer_w = child_w + child_style.margin_left + child_style.margin_right
                outer_h = child_h + child_style.margin_top + child_style.margin_bottom
                if style.flex_direction == "row":
                    main_values.append(outer_w)
                    cross_values.append(outer_h)
                else:
                    main_values.append(outer_h)
                    cross_values.append(outer_w)
            content_main = sum(main_values) + gap
            content_cross = max(cross_values, default=0.0)
            if style.flex_direction == "row":
                auto_w = content_main + style.padding_left + style.padding_right
                auto_h = content_cross + style.padding_top + style.padding_bottom
            else:
                auto_h = content_main + style.padding_top + style.padding_bottom
                auto_w = content_cross + style.padding_left + style.padding_right
            width = explicit_w if explicit_w is not None else auto_w
            height = explicit_h if explicit_h is not None else auto_h
            return max(0.0, width), max(0.0, height)

        if element.tag in TEXT_TAGS:
            text_w, text_h = self.measure(element.text or "", style.font_size, style.bold)
            auto_w = text_w + style.padding_left + style.padding_right
            auto_h = text_h + style.padding_top + style.padding_bottom
            width = explicit_w if explicit_w is not None else auto_w
            height = explicit_h if explicit_h is not None else auto_h
            return max(0.0, width), max(0.0, height)

        if element.tag == "input":
            width = explicit_w if explicit_w is not None else INPUT_DEFAULT_WIDTH
            height = explicit_h if explicit_h is not None else INPUT_DEFAULT_HEIGHT
            return max(0.0, width), max(0.0, height)

        if element.tag == "img":
            # load_document гарантирует явные px-размеры, но layout остаётся
            # пригодным и для документов, собранных вручную.
            width = explicit_w if explicit_w is not None else 0.0
            height = explicit_h if explicit_h is not None else 0.0
            return max(0.0, width), max(0.0, height)

        raise self.error(element, f"раскладка не знает тег <{element.tag}>")

    def _resolve(self, length, parent_size, element, name):
        value = length.resolve(parent_size)
        if value is None:
            return None
        if not math.isfinite(value):
            raise self.error(element, f"{name}: размер должен быть конечным")
        return max(0.0, value)

    def place(self, element, rect):
        element.rect = rect
        if element.tag not in CONTAINER_TAGS:
            return
        if not _visible(element):
            return
        content = _content_rect(rect, element.style)
        self._place_children(element, content)

    def _place_children(self, parent, content):
        style = parent.style
        children = [child for child in parent.children if _visible(child)]
        if not children:
            return
        row = style.flex_direction == "row"
        main_size = content.width if row else content.height
        cross_size = content.height if row else content.width

        bases = []
        for child in children:
            child_style = child.style
            main_length = child_style.width if row else child_style.height
            cross_length = child_style.height if row else child_style.width
            explicit_main = self._resolve(
                main_length, main_size, child, "width" if row else "height"
            )
            if explicit_main is None:
                intrinsic_main = self.intrinsic(child)[0 if row else 1]
            else:
                intrinsic_main = explicit_main
            margin_start = (
                child_style.margin_left if row else child_style.margin_top
            )
            margin_end = (
                child_style.margin_right if row else child_style.margin_bottom
            )
            bases.append(
                {
                    "child": child,
                    "main": intrinsic_main,
                    "explicit_cross": self._resolve(
                        cross_length,
                        cross_size,
                        child,
                        "height" if row else "width",
                    ),
                    "margin_start": margin_start,
                    "margin_end": margin_end,
                }
            )

        gap_total = style.gap * max(0, len(children) - 1)
        used = sum(
            item["main"] + item["margin_start"] + item["margin_end"]
            for item in bases
        ) + gap_total
        free = main_size - used
        grow_total = sum(
            item["child"].style.flex_grow for item in bases
        )
        if free > 0 and grow_total > 0:
            for item in bases:
                grow = item["child"].style.flex_grow
                if grow > 0:
                    item["main"] += free * grow / grow_total
            used = main_size
        remaining = main_size - used
        if remaining < 0:
            remaining = 0.0

        offset = 0.0
        extra_gap = 0.0
        count = len(bases)
        if style.justify_content == "center":
            offset = remaining / 2.0
        elif style.justify_content == "flex-end":
            offset = remaining
        elif style.justify_content == "space-between" and count > 1:
            extra_gap = remaining / (count - 1)
        elif style.justify_content == "space-around" and count:
            slot = remaining / count
            offset = slot / 2.0
            extra_gap = slot

        cursor = (content.x if row else content.y) + offset
        for item in bases:
            child = item["child"]
            child_style = child.style
            align = (
                child_style.align_self
                if child_style.align_self != "auto"
                else style.align_items
            )
            if item["explicit_cross"] is not None:
                cross = item["explicit_cross"]
            elif align == "stretch":
                cross = max(
                    0.0,
                    cross_size
                    - (
                        child_style.margin_top + child_style.margin_bottom
                        if row
                        else child_style.margin_left + child_style.margin_right
                    ),
                )
            else:
                cross = self.intrinsic(child)[1 if row else 0]

            margin_cross_start = (
                child_style.margin_top if row else child_style.margin_left
            )
            margin_cross_end = (
                child_style.margin_bottom if row else child_style.margin_right
            )
            outer_cross = cross + margin_cross_start + margin_cross_end
            if align == "center":
                cross_start = (
                    (content.y if row else content.x)
                    + (cross_size - outer_cross) / 2.0
                    + margin_cross_start
                )
            elif align == "flex-end":
                cross_start = (
                    (content.bottom if row else content.right)
                    - margin_cross_end
                    - cross
                )
            else:
                cross_start = (
                    (content.y if row else content.x) + margin_cross_start
                )

            main_start = cursor + item["margin_start"]
            if row:
                child_rect = Rect(main_start, cross_start, item["main"], cross)
            else:
                child_rect = Rect(cross_start, main_start, cross, item["main"])
            self.place(child, child_rect)
            cursor += (
                item["margin_start"]
                + item["main"]
                + item["margin_end"]
                + style.gap
                + extra_gap
            )


def layout_document(document, width, height, measure_text=None):
    """Пересчитать ``rect`` всех элементов под размер viewport."""

    if not math.isfinite(width) or not math.isfinite(height):
        raise UISubsetError("размер viewport должен быть конечным")
    if width < 0 or height < 0:
        raise UISubsetError("размер viewport не может быть отрицательным")
    measure = measure_text or fallback_measure_text
    engine = _Layout(document, float(width), float(height), measure)
    root = document.root
    root.rect = Rect(0.0, 0.0, float(width), float(height))
    if root.tag != "ui":
        raise UISubsetError("корневой элемент должен быть <ui>", source=document.source)
    if not _visible(root):
        for element in root.walk():
            element.rect = None
        return root
    content = _content_rect(root.rect, root.style)
    engine._place_children(root, content)
    return root


__all__ = [
    "AUTO",
    "CONTAINER_TAGS",
    "ComputedStyle",
    "ControllerSpec",
    "DEFAULT_TEXT_COLOR",
    "GLOBAL_ATTRS",
    "Length",
    "MeasureText",
    "Rect",
    "TAG_ATTRS",
    "TAG_DEFAULTS",
    "TAGS",
    "TEXT_TAGS",
    "TRANSPARENT",
    "UI_SUBSET_VERSION",
    "UIDocument",
    "UIElement",
    "UISubsetError",
    "VOID_TAGS",
    "compute_styles",
    "fallback_measure_text",
    "layout_document",
    "load_document",
    "parse_controller",
    "parse_css",
    "parse_markup",
]
