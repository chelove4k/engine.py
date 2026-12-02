"""Модель данных редактора сцен и префабов.

Модуль не импортирует Arcade: загрузка, правки, отмена и сохранение живут
отдельно от окна.  Благодаря этому редактор можно проверять обычными
юнит-тестами, а логику правок — переиспользовать в скриптах.

Сцена — JSON-массив объектов.  Префаб — JSON-объект.  Оба формата
редактируются одинаково: запись ``{"prefab": "..."}`` раскрывается для
показа, а правки пишутся в неё как overrides, поэтому ссылка на префаб не
теряется.
"""

from __future__ import annotations

import ast
import copy
import json
import math
import os
import re
import shutil
import time
import unicodedata
from pathlib import Path

from ..collision import (
    polygon_bounds,
    transform_polygon,
    validate_convex_polygon,
)
from ..config import PROJECT_DIR, resolve_project_path
from ..prefabs import PREFAB_FIELD, load_prefab, resolve_prefab
from ..scene import (
    ENGINE_FIELDS,
    OBJECT_TYPE_RULES,
    RESERVED_COMPONENT_PROPERTIES,
    custom_component_names,
    resolve_component_path,
    validate_object_data,
    validate_scene_hierarchy,
)
from ..triggers import TRIGGER_FILTER_FIELDS, convex_polygon_contains_point

MAX_UNDO = 200
DEFAULT_HALF_SIZE = 16.0
IMAGE_EXTENSIONS = frozenset({
    ".png", ".jpg", ".jpeg", ".bmp", ".gif", ".webp",
})
# Файлы, которые редактор показывает как текст.  Список намеренно явный:
# так бинарные ассеты не пытаются открыться в текстовом редакторе.
TEXT_EXTENSIONS = frozenset({
    ".py", ".json", ".md", ".txt", ".cfg", ".ini", ".toml", ".yaml",
    ".yml", ".csv", ".xml", ".html", ".css", ".js", ".ts", ".glsl",
    ".frag", ".vert", ".shader",
})
MAX_TEXT_FILE_BYTES = 2 * 1024 * 1024


class EditorTextBuffer:
    """Текстовый буфер инспектора с курсором, выделением и undo.

    Класс не зависит от Arcade: его можно проверять юнит-тестами.  Индекс
    курсора — смещение в ``text``; ``anchor`` — второй конец выделения.
    Переводы строк нормализуются к ``\\n``, поэтому геометрия и сохранение
    не зависят от платформы.
    """

    def __init__(self, text=""):
        self.text = _normalize_newlines(str(text))
        self.cursor = len(self.text)
        self.anchor = self.cursor
        self._undo: list[tuple[str, int, int]] = []
        self._redo: list[tuple[str, int, int]] = []

    # -- выделение и позиция ---------------------------------------------

    @property
    def has_selection(self) -> bool:
        return self.cursor != self.anchor

    def selection_bounds(self) -> tuple[int, int]:
        if self.cursor <= self.anchor:
            return self.cursor, self.anchor
        return self.anchor, self.cursor

    def selected_text(self) -> str:
        start, end = self.selection_bounds()
        return self.text[start:end]

    def line_starts(self) -> list[int]:
        starts = [0]
        for index, char in enumerate(self.text):
            if char == "\n":
                starts.append(index + 1)
        return starts

    def line_col(self, index=None) -> tuple[int, int]:
        if index is None:
            index = self.cursor
        index = max(0, min(len(self.text), int(index)))
        line = self.text.count("\n", 0, index)
        last_newline = self.text.rfind("\n", 0, index)
        return line, index - (last_newline + 1)

    def index_at(self, line, column) -> int:
        starts = self.line_starts()
        line = max(0, min(len(starts) - 1, int(line)))
        start = starts[line]
        if line + 1 < len(starts):
            end = starts[line + 1] - 1  # без символа перевода строки
        else:
            end = len(self.text)
        column = max(0, int(column))
        return start + min(column, end - start)

    def set_cursor(self, index, *, extend=False):
        index = max(0, min(len(self.text), int(index)))
        self.cursor = index
        if not extend:
            self.anchor = index

    def select_all(self):
        self.anchor = 0
        self.cursor = len(self.text)

    # -- правки -----------------------------------------------------------

    def _snapshot(self):
        state = (self.text, self.cursor, self.anchor)
        if self._undo and self._undo[-1] == state:
            return
        self._undo.append(state)
        if len(self._undo) > MAX_UNDO:
            self._undo.pop(0)
        self._redo.clear()

    def _replace_selection(self, value):
        start, end = self.selection_bounds()
        self.text = self.text[:start] + value + self.text[end:]
        self.cursor = start + len(value)
        self.anchor = self.cursor

    def insert(self, value):
        value = _normalize_newlines(str(value))
        if not value:
            return
        self._snapshot()
        self._replace_selection(value)

    def backspace(self) -> bool:
        start, end = self.selection_bounds()
        if start != end:
            self._snapshot()
            self.text = self.text[:start] + self.text[end:]
            self.cursor = self.anchor = start
            return True
        if self.cursor <= 0:
            return False
        self._snapshot()
        self.text = self.text[: self.cursor - 1] + self.text[self.cursor :]
        self.cursor = self.anchor = self.cursor - 1
        return True

    def delete(self) -> bool:
        start, end = self.selection_bounds()
        if start != end:
            self._snapshot()
            self.text = self.text[:start] + self.text[end:]
            self.cursor = self.anchor = start
            return True
        if self.cursor >= len(self.text):
            return False
        self._snapshot()
        self.text = self.text[: self.cursor] + self.text[self.cursor + 1 :]
        self.anchor = self.cursor
        return True

    # -- навигация --------------------------------------------------------

    def move(self, delta, *, extend=False):
        self.set_cursor(self.cursor + int(delta), extend=extend)

    def move_line(self, direction, *, extend=False):
        line, column = self.line_col()
        starts = self.line_starts()
        target_line = max(0, min(len(starts) - 1, line + int(direction)))
        self.set_cursor(self.index_at(target_line, column), extend=extend)

    def move_home(self, *, extend=False):
        line, _column = self.line_col()
        start = self.line_starts()[line]
        self.set_cursor(start, extend=extend)

    def move_end(self, *, extend=False):
        line, _column = self.line_col()
        starts = self.line_starts()
        end = (
            starts[line + 1] - 1
            if line + 1 < len(starts)
            else len(self.text)
        )
        self.set_cursor(end, extend=extend)

    def move_document_start(self, *, extend=False):
        self.set_cursor(0, extend=extend)

    def move_document_end(self, *, extend=False):
        self.set_cursor(len(self.text), extend=extend)

    def undo(self) -> bool:
        if not self._undo:
            return False
        self._redo.append((self.text, self.cursor, self.anchor))
        self.text, self.cursor, self.anchor = self._undo.pop()
        return True

    def redo(self) -> bool:
        if not self._redo:
            return False
        self._undo.append((self.text, self.cursor, self.anchor))
        self.text, self.cursor, self.anchor = self._redo.pop()
        return True


def _normalize_newlines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")

# Порядок, в котором типы объектов предлагаются в редакторе.
OBJECT_TYPES = (
    "static_object",
    "dynamic_object",
    "background_object",
    "camera",
    "manager",
    "trigger_object",
)

# Поля формы конструктора для каждого типа.  Один и тот же набор используется
# и при отрисовке формы, и при сборке объекта, поэтому скрытые для типа поля
# (например, слой у менеджера) не могут помешать созданию.
OBJECT_FORM_FIELDS = {
    "static_object": ("name", "class", "x", "y", "layer", "sprite", "scripts"),
    "dynamic_object": ("name", "class", "x", "y", "layer", "sprite", "scripts"),
    "background_object": ("x", "y", "layer", "sprite"),
    "camera": ("name", "class", "x", "y", "layer", "sprite"),
    "manager": ("name", "class", "scripts"),
    "trigger_object": ("name", "class", "x", "y", "scripts"),
}

_DEFAULT_POLYGON = [
    [-DEFAULT_HALF_SIZE, -DEFAULT_HALF_SIZE],
    [DEFAULT_HALF_SIZE, -DEFAULT_HALF_SIZE],
    [DEFAULT_HALF_SIZE, DEFAULT_HALF_SIZE],
    [-DEFAULT_HALF_SIZE, DEFAULT_HALF_SIZE],
]


def project_relative(path) -> str:
    """Путь в виде, пригодном для JSON сцены: относительно каталога проекта."""

    resolved = Path(path).expanduser()
    if not resolved.is_absolute():
        resolved = PROJECT_DIR / resolved
    resolved = resolved.resolve()
    try:
        return resolved.relative_to(PROJECT_DIR).as_posix()
    except ValueError:
        return str(resolved)


def scan_access_assets(root=None) -> dict:
    """Перечисляет доступные скрипты, компоненты и картинки внутри ``access``.

    Пути возвращаются в том же виде, в каком их ждёт сцена: относительно
    каталога проекта.  Сканирование рекурсивное, поэтому скрипты можно
    раскладывать по подкаталогам.  Компонентами считаются только файлы
    непосредственно из ``access/components`` — движок ищет их там.
    """

    base = Path(root) if root is not None else PROJECT_DIR / "access"
    if not base.is_absolute():
        base = PROJECT_DIR / base
    base = base.resolve()
    components_dir = (base / "components").resolve()

    scripts = set()
    components = set()
    images = set()
    if base.is_dir():
        for path in base.rglob("*"):
            if not path.is_file():
                continue
            suffix = path.suffix.casefold()
            if suffix == ".py":
                relative = project_relative(path)
                scripts.add(relative)
                if path.resolve().parent == components_dir:
                    components.add(relative)
            elif suffix in IMAGE_EXTENSIONS:
                images.add(project_relative(path))

    def sorted_paths(values):
        return sorted(values, key=lambda value: (value.casefold(), value))

    return {
        "scripts": sorted_paths(scripts),
        "components": sorted_paths(components),
        "images": sorted_paths(images),
    }


# -- библиотека ассетов ---------------------------------------------------

LIBRARY_KIND_LABELS = {
    "folder": "папка",
    "script": "скрипт",
    "component": "компонент",
    "scene": "сцена",
    "prefab": "префаб",
    "image": "изображение",
    "json": "JSON",
    "file": "файл",
}

LIBRARY_DEFAULT_NAMES = {
    "script": "new_script.py",
    "component": "new_component.py",
    "scene": "new_scene.json",
    "prefab": "new_prefab.json",
    "folder": "new_folder",
}

LARGE_LIBRARY_LIMIT = 5000


def resolve_library_path(path) -> Path:
    """Абсолютный путь библиотеки, который не выходит за каталог проекта."""

    candidate = Path(path).expanduser()
    if not candidate.is_absolute():
        candidate = PROJECT_DIR / candidate
    candidate = candidate.resolve()
    try:
        candidate.relative_to(PROJECT_DIR)
    except ValueError as error:
        raise ValueError(
            f"Путь вне каталога проекта: {candidate}"
        ) from error
    return candidate


def library_kind(path) -> str:
    """Тип записи библиотеки по её пути."""

    path = Path(path)
    if path.is_dir():
        return "folder"
    suffix = path.suffix.casefold()
    if suffix == ".py":
        return "component" if path.parent.name.casefold() == "components" else "script"
    if suffix == ".json":
        parts = {part.casefold() for part in path.parts}
        if "prefabs" in parts:
            return "prefab"
        if "scenes" in parts:
            return "scene"
        return "json"
    if suffix in IMAGE_EXTENSIONS:
        return "image"
    return "file"


def list_library_directory(directory) -> list[dict]:
    """Содержимое каталога библиотеки: сначала папки, затем файлы."""

    directory = Path(directory)
    entries: list[dict] = []
    try:
        children = list(directory.iterdir())
    except OSError:
        return entries

    for child in children:
        if child.name.startswith(".") or child.name.casefold() == "__pycache__":
            continue
        try:
            child = child.resolve()
            is_dir = child.is_dir()
            size = 0 if is_dir else child.stat().st_size
        except OSError:
            continue
        if not is_dir and child.suffix.casefold() in {".pyc", ".pyo"}:
            continue
        entries.append({
            "name": child.name,
            "path": child,
            "is_dir": is_dir,
            "kind": "folder" if is_dir else library_kind(child),
            "size": size,
        })

    entries.sort(
        key=lambda item: (
            not item["is_dir"], item["name"].casefold(), item["name"]
        )
    )
    return entries[:LARGE_LIBRARY_LIMIT]


def sanitize_library_name(name, default="new") -> str:
    """Имя файла или папки без разделителей и запрещённых символов."""

    invalid = frozenset('<>:"/\\|?*')
    cleaned = "".join(
        "_" if character in invalid or ord(character) < 32 else character
        for character in str(name)
    ).strip().strip(".")
    return cleaned or default


def python_class_name(stem, default="new_object") -> str:
    """Имя класса, совпадающее по смыслу с именем файла."""

    cleaned = "".join(
        character if character.isalnum() or character == "_"
        else "_"
        for character in str(stem)
    )
    if not cleaned or not any(character.isalnum() for character in cleaned):
        return default
    if cleaned[0].isdigit():
        cleaned = "_" + cleaned
    return cleaned


def script_template(name) -> str:
    class_name = python_class_name(Path(str(name)).stem)
    return (
        "from pyengine import script\n"
        "\n"
        "\n"
        f"class {class_name}(script):\n"
        '    """Скрипт объекта."""\n'
        "\n"
        "    def start(self):\n"
        "        pass\n"
        "\n"
        "    def update(self):\n"
        "        pass\n"
    )


def component_template(name) -> str:
    class_name = python_class_name(Path(str(name)).stem)
    return (
        "from pyengine import Component\n"
        "\n"
        "\n"
        f"class {class_name}(Component):\n"
        '    """Поведение объекта. Параметры — атрибуты класса."""\n'
        "\n"
        "    speed = 1.0\n"
        "\n"
        "    def update(self):\n"
        "        pass\n"
    )


def unique_path(directory, name, *, keep_suffix=True) -> Path:
    """Свободный путь в каталоге: ``name``, затем ``name 2`` и далее."""

    directory = Path(directory)
    name = sanitize_library_name(name)
    target = directory / name
    if not target.exists():
        return target

    if keep_suffix and target.suffix:
        stem = target.stem
        suffix = target.suffix
    else:
        stem = name
        suffix = ""
    for index in range(2, 10000):
        candidate = directory / f"{stem} {index}{suffix}"
        if not candidate.exists():
            return candidate
    raise ValueError(f"Не удалось подобрать свободное имя для {name}")


def default_library_name(directory, kind) -> str:
    """Свободное имя по умолчанию для нового элемента библиотеки."""

    base = LIBRARY_DEFAULT_NAMES.get(kind, "new_file")
    return unique_path(
        directory, base, keep_suffix=kind != "folder"
    ).name


def _with_extension(name, extension) -> str:
    path = Path(name)
    if path.suffix.casefold() == extension:
        return name
    if path.suffix:
        name = path.stem
    return f"{name}{extension}"


def create_library_entry(directory, kind, name) -> Path:
    """Создаёт стандартный файл движка и возвращает его путь.

    ``kind`` — ``script``, ``component``, ``scene``, ``prefab`` или
    ``folder``.  Имя класса в шаблоне совпадает с именем файла.
    """

    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)

    if kind == "folder":
        target = unique_path(directory, name, keep_suffix=False)
        target.mkdir(parents=True, exist_ok=False)
        return target

    if kind == "script":
        target = unique_path(directory, _with_extension(name, ".py"))
        content = script_template(target.name)
    elif kind == "component":
        target = unique_path(directory, _with_extension(name, ".py"))
        content = component_template(target.name)
    elif kind == "scene":
        target = unique_path(directory, _with_extension(name, ".json"))
        content = json.dumps([], ensure_ascii=False, indent=2) + "\n"
    elif kind == "prefab":
        target = unique_path(directory, _with_extension(name, ".json"))
        data = make_object("dynamic_object", python_class_name(target.stem))
        content = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    else:
        raise ValueError(f"Неизвестный тип файла: {kind!r}")

    target.write_text(content, encoding="utf-8", newline="\n")
    return target


def _mutable_library_path(path) -> Path:
    """Путь элемента библиотеки, который можно менять.

    Корень проекта и каталог ``access`` защищены: их переименование или
    удаление сломало бы все пути сцены.
    """

    source = resolve_library_path(path)
    protected = {
        PROJECT_DIR.resolve(),
        (PROJECT_DIR / "access").resolve(),
    }
    if source in protected:
        raise ValueError(f"Нельзя изменить корневой каталог: {source.name}")
    return source


def rename_library_entry(path, name) -> Path:
    """Переименовывает файл или папку библиотеки.

    Если у файла не указано расширение, сохраняется прежнее.  Существующий
    элемент не перезаписывается.
    """

    source = _mutable_library_path(path)
    if not source.exists():
        raise FileNotFoundError(f"Элемент не найден: {source}")

    cleaned = sanitize_library_name(name)
    if not cleaned:
        raise ValueError("Пустое имя")

    target_name = cleaned
    if source.is_file() and not Path(cleaned).suffix and source.suffix:
        target_name = f"{cleaned}{source.suffix}"
    target = source.parent / target_name
    if target == source:
        return source
    if target.exists():
        raise ValueError(f"Имя уже занято: {target.name}")
    source.rename(target)
    return target


def duplicate_library_entry(path) -> Path:
    """Создаёт копию файла или папки рядом с оригиналом."""

    source = _mutable_library_path(path)
    if not source.exists():
        raise FileNotFoundError(f"Элемент не найден: {source}")
    if source.is_dir():
        target = unique_path(source.parent, source.name, keep_suffix=False)
        shutil.copytree(source, target)
    else:
        target = unique_path(source.parent, source.name)
        shutil.copy2(source, target)
    return target


def delete_library_entry(path) -> None:
    """Удаляет файл или папку библиотеки."""

    source = _mutable_library_path(path)
    if not source.exists():
        raise FileNotFoundError(f"Элемент не найден: {source}")
    if source.is_dir():
        shutil.rmtree(source)
    else:
        source.unlink()


def copy_library_entries(directory, sources) -> list[Path]:
    """Копирует перетащенные файлы и папки в каталог библиотеки."""

    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    copied: list[Path] = []
    for source in sources:
        source = Path(source).expanduser()
        if source.is_dir():
            try:
                directory.resolve().relative_to(source.resolve())
            except ValueError:
                pass
            else:
                raise ValueError(
                    f"Нельзя скопировать папку внутрь себя: {source}"
                )
            target = unique_path(directory, source.name, keep_suffix=False)
            shutil.copytree(source, target)
        elif source.is_file():
            target = unique_path(directory, source.name)
            shutil.copy2(source, target)
        else:
            continue
        copied.append(target)
    return copied


# Значения по умолчанию читаются из тела класса компонента, а не исполнением
# пользовательского кода.  Кэш привязан к mtime и размеру файла, поэтому
# правка компонента подхватывается без перезапуска редактора.
_COMPONENT_DEFAULTS_CACHE: dict[tuple, dict] = {}
_NO_DEFAULT = object()


def _is_component_literal(value) -> bool:
    """Проверяет, что значение можно записать в JSON без потерь."""

    if value is None or isinstance(value, (bool, int, float, str)):
        return True
    if isinstance(value, list):
        return all(_is_component_literal(item) for item in value)
    if isinstance(value, dict):
        return all(
            isinstance(key, str) and _is_component_literal(item)
            for key, item in value.items()
        )
    return False


def _component_class_node(tree, name):
    classes = [node for node in tree.body if isinstance(node, ast.ClassDef)]
    for node in classes:
        if node.name == name:
            return node
    for node in classes:
        for base in node.bases:
            base_name = (
                base.id if isinstance(base, ast.Name)
                else base.attr if isinstance(base, ast.Attribute)
                else ""
            )
            if base_name == "Component":
                return node
    return classes[0] if classes else None


def component_defaults_from_path(path) -> dict:
    """Возвращает простые литеральные атрибуты класса компонента.

    Поддерживаются только присваивания вида ``degrees = 45`` в теле класса.
    Вызовы, свойства, методы и имена с подчёркиванием пропускаются: редактор
    не должен исполнять пользовательский файл, чтобы узнать параметры.
    """

    path = Path(path)
    try:
        stat = path.stat()
        key = (str(path.resolve()), stat.st_mtime_ns, stat.st_size)
    except OSError:
        return {}
    cached = _COMPONENT_DEFAULTS_CACHE.get(key)
    if cached is not None:
        return copy.deepcopy(cached)

    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (OSError, SyntaxError, UnicodeDecodeError):
        return {}

    node = _component_class_node(tree, path.stem)
    defaults: dict = {}
    if node is not None:
        for statement in node.body:
            if isinstance(statement, ast.Assign):
                targets = statement.targets
                value_node = statement.value
            elif (
                isinstance(statement, ast.AnnAssign)
                and statement.value is not None
            ):
                targets = [statement.target]
                value_node = statement.value
            else:
                continue
            for target in targets:
                if not isinstance(target, ast.Name):
                    continue
                property_name = target.id
                if (
                    property_name.startswith("_")
                    or property_name in RESERVED_COMPONENT_PROPERTIES
                ):
                    continue
                try:
                    value = ast.literal_eval(value_node)
                except (ValueError, SyntaxError, TypeError):
                    continue
                if _is_component_literal(value):
                    defaults[property_name] = value

    _COMPONENT_DEFAULTS_CACHE[key] = defaults
    return copy.deepcopy(defaults)


def component_defaults(name: str) -> dict:
    """Значения параметров компонента из его файла в ``access/components``."""

    path = resolve_component_path(name)
    if path is None:
        return {}
    return component_defaults_from_path(path)


def format_component_value(value) -> str:
    """Текст значения параметра для поля ввода."""

    if value is None:
        return "None"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False)


def _parse_json_literal(text: str):
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        try:
            value = ast.literal_eval(text)
        except (ValueError, SyntaxError) as error:
            raise ValueError(f"Ожидается JSON-значение: {text!r}") from error
    if not _is_component_literal(value):
        raise ValueError(f"Недопустимое значение параметра: {text!r}")
    return value


def _parse_bool(text: str) -> bool:
    lowered = text.casefold()
    if lowered in ("true", "1", "да", "yes", "on", "вкл"):
        return True
    if lowered in ("false", "0", "нет", "no", "off", "выкл"):
        return False
    raise ValueError(f"Ожидается true или false: {text!r}")


def _parse_loose_value(text: str):
    lowered = text.casefold()
    if lowered in ("", "none", "null", "ничего"):
        return None
    if lowered in ("true", "да", "yes", "on", "вкл"):
        return True
    if lowered in ("false", "нет", "no", "off", "выкл"):
        return False
    try:
        return int(text, 10)
    except ValueError:
        pass
    try:
        return float(text.replace(",", "."))
    except ValueError:
        pass
    if text[:1] in ("[", "{", '"', "'"):
        return _parse_json_literal(text)
    return text


def parse_component_value(text, default=_NO_DEFAULT):
    """Преобразует текст поля в значение того же типа, что и по умолчанию."""

    text = str(text).strip()
    if isinstance(default, bool):
        return _parse_bool(text)
    if isinstance(default, int):
        try:
            return int(text, 10)
        except ValueError:
            pass
        try:
            number = float(text.replace(",", "."))
        except ValueError:
            pass
        else:
            if number.is_integer():
                return int(number)
        raise ValueError(f"Ожидается целое число: {text!r}")
    if isinstance(default, float):
        try:
            return float(text.replace(",", "."))
        except ValueError as error:
            raise ValueError(f"Ожидается число: {text!r}") from error
    if isinstance(default, str):
        return text
    if isinstance(default, (list, dict)):
        value = _parse_json_literal(text)
        if not isinstance(value, type(default)):
            raise ValueError(
                f"Ожидается {'список' if isinstance(default, list) else 'объект'}: "
                f"{text!r}"
            )
        return value
    return _parse_loose_value(text)


def filter_assets(paths, query) -> list:
    """Фильтрует пути по всем словам поискового запроса."""

    query = str(query or "").strip().casefold()
    if not query:
        return list(paths)
    terms = query.split()
    return [
        path for path in paths
        if all(term in str(path).casefold() for term in terms)
    ]


def default_visual(
    x=0.0, y=0.0, layer=0.0, sprite="None"
) -> dict:
    return {
        "sprite": sprite,
        "position": [float(x), float(y)],
        "scale": 1,
        "rotation": 0,
        "alpha": 1,
        "layer": float(layer),
    }


def _script_paths(scripts) -> list[str]:
    """Приводит значение поля «Скрипты» к списку непустых путей."""

    if scripts is None:
        return []
    if isinstance(scripts, str):
        scripts = scripts.split(",")
    result = []
    for script in scripts:
        text = str(script).strip()
        if text:
            result.append(text)
    return result


def make_object(
    object_type: str,
    name: str,
    class_name: str | None = None,
    x: float = 0.0,
    y: float = 0.0,
    *,
    layer: float = 0.0,
    sprite: str = "None",
    scripts=None,
) -> dict:
    """Собирает валидный объект выбранного типа для добавления в сцену.

    ``layer`` и ``sprite`` применяются только к типам с ``visual``; для
    менеджера и триггера они игнорируются.  Статическим и динамическим
    объектам сразу добавляется коллайдер ``transform`` — иначе создать его
    из редактора было бы нельзя, а без него объект не участвует в проверках
    столкновений (в триггер-зонах от него остаётся только точка).
    ``scripts`` задаёт скрипты объекта: у триггера они получают события
    входа и выхода объекта из зоны.
    """

    if object_type not in OBJECT_TYPES:
        raise ValueError(f"Неизвестный тип объекта: {object_type!r}")

    class_name = class_name or name
    identity = {"name": name, "class": class_name, "type": object_type}
    scripts = _script_paths(scripts)

    if object_type == "trigger_object":
        return {
            "object_type": object_type,
            "id": identity,
            "trigger": {
                "polygon": [[-32.0, -32.0], [32.0, -32.0], [32.0, 32.0], [-32.0, 32.0]],
                "position": [float(x), float(y)],
                "rotation": 0,
                "scale": 1,
                "activates": {},
            },
            "scripting": {"scripts": scripts},
        }

    if object_type == "manager":
        return {
            "object_type": object_type,
            "id": identity,
            "scripting": {"scripts": scripts},
        }

    if object_type == "background_object":
        return {
            "object_type": object_type,
            "visual": default_visual(x, y, layer, sprite),
        }

    data = {
        "object_type": object_type,
        "id": identity,
        "visual": default_visual(x, y, layer, sprite),
    }
    if object_type in ("static_object", "dynamic_object"):
        data["transform"] = {"polygon": copy.deepcopy(_DEFAULT_POLYGON)}
    if scripts and "scripting" in OBJECT_TYPE_RULES[object_type]["allowed"]:
        data["scripting"] = {"scripts": scripts}
    return data


def parse_number(value, label: str | None = None) -> float:
    """Разбирает число из поля ввода, принимая раскладку разных устройств.

    Экранные клавиатуры и удалённый рабочий стол могут прислать десятичную
    запятую, неразрывный пробел между разрядами или типографский минус.
    Перед ``float`` текст нормализуется, чтобы такие значения не падали с
    сырым ``could not convert string to float``.
    """

    text = unicodedata.normalize("NFKC", str(value)).strip()
    text = text.replace("\u2212", "-").replace(",", ".")
    # Пробелы между цифрами — это разделители разрядов, а не часть числа.
    text = re.sub(r"(?<=\d)\s+(?=\d)", "", text)
    try:
        number = float(text)
    except (TypeError, ValueError) as error:
        prefix = f"{label}: " if label else ""
        raise ValueError(f"{prefix}нужно число") from error
    if not math.isfinite(number):
        prefix = f"{label}: " if label else ""
        raise ValueError(f"{prefix}нужно конечное число")
    return number


def _form_number(value, label: str) -> float:
    return parse_number(value, label)


def make_object_from_form(object_type: str, values: dict) -> dict:
    """Собирает объект из значений формы конструктора.

    Читаются только поля, относящиеся к выбранному типу.  Значения, которые
    остались от другого типа и скрыты в форме, игнорируются — иначе мусор в
    невидимом поле блокировал бы создание объекта.
    """

    if object_type not in OBJECT_FORM_FIELDS:
        raise ValueError(f"Неизвестный тип объекта: {object_type!r}")
    fields = OBJECT_FORM_FIELDS[object_type]

    name = str(values.get("name", "")).strip() if "name" in fields else ""
    class_name = (
        str(values.get("class", "")).strip() if "class" in fields else ""
    ) or name or "Object"
    x = _form_number(values.get("x", "0"), "X") if "x" in fields else 0.0
    y = _form_number(values.get("y", "0"), "Y") if "y" in fields else 0.0
    layer = (
        _form_number(values.get("layer", "0"), "Слой")
        if "layer" in fields else 0.0
    )
    sprite = "None"
    if "sprite" in fields:
        sprite = str(values.get("sprite", "")).strip() or "None"
    scripts = (
        _script_paths(values.get("scripts", "")) if "scripts" in fields else []
    )

    return make_object(
        object_type,
        name or "background",
        class_name,
        x,
        y,
        layer=layer,
        sprite=sprite,
        scripts=scripts,
    )


def _normalize_path(path) -> tuple:
    if isinstance(path, str):
        return tuple(part for part in path.split(".") if part)
    return tuple(path)


def _get_path(data, path):
    node = data
    for key in path:
        if isinstance(node, dict):
            if key not in node:
                return None
            node = node[key]
        elif isinstance(node, (list, tuple)):
            try:
                node = node[int(key)]
            except (IndexError, TypeError, ValueError):
                return None
        else:
            return None
    return node


def _set_path(data, path, value) -> None:
    node = data
    for key in path[:-1]:
        if isinstance(key, int):
            node = node[key]
            continue
        child = node.get(key)
        if not isinstance(child, dict):
            child = {}
            node[key] = child
        node = child
    node[path[-1]] = value


def _delete_path(data, path) -> bool:
    if not path:
        return False
    node = data
    for key in path[:-1]:
        if not isinstance(node, dict) or key not in node:
            return False
        node = node[key]
    if not isinstance(node, dict) or path[-1] not in node:
        return False
    del node[path[-1]]
    return True


class EditorDocument:
    """Один открытый файл: сцена (список) или префаб (объект)."""

    def __init__(self, path=None, data=None, kind=None):
        if data is None:
            data = [] if kind != "prefab" else {"object_type": "dynamic_object"}
        if kind is None:
            kind = "scene" if isinstance(data, list) else "prefab"
        if kind == "scene" and not isinstance(data, list):
            raise TypeError("Сцена должна быть JSON-массивом объектов")
        if kind == "prefab" and not isinstance(data, dict):
            raise TypeError("Префаб должен быть JSON-объектом")

        self.kind = kind
        self.path = Path(path).resolve() if path else None
        self.data = data
        self._saved = copy.deepcopy(data)
        self.undo_stack: list = []
        self.redo_stack: list = []
        self.selection: list[int] = []
        self.revision = 1
        # Структурные правки (добавление, удаление, отмена) требуют полной
        # пересборки представления.  Изменение поля трогает только свой объект.
        self.structural_revision = 1
        self.dirty = False
        self._view_cache: dict[int, dict] = {}

    # -- загрузка ---------------------------------------------------------

    @classmethod
    def load(cls, path) -> "EditorDocument":
        resolved = resolve_project_path(path)
        if not resolved.is_file():
            raise ValueError(f"Файл не найден: {resolved}")
        try:
            raw = json.loads(resolved.read_text(encoding="utf-8"))
        except json.JSONDecodeError as error:
            raise ValueError(f"Некорректный JSON в {resolved}: {error}") from error
        return cls(resolved, raw)

    @classmethod
    def new(cls, path=None) -> "EditorDocument":
        return cls(path, [])

    @classmethod
    def new_prefab(cls, path=None) -> "EditorDocument":
        return cls(path, make_object("dynamic_object", "object_1"), kind="prefab")

    # -- состояние --------------------------------------------------------

    @property
    def is_scene(self) -> bool:
        return self.kind == "scene"

    @property
    def is_prefab(self) -> bool:
        return self.kind == "prefab"

    @property
    def title(self) -> str:
        name = self.path.name if self.path is not None else "без имени"
        return f"{name}{' *' if self.dirty else ''}"

    def object_count(self) -> int:
        return len(self.data) if self.is_scene else 1

    def entries(self) -> list[dict]:
        return self.data if self.is_scene else [self.data]

    def entry(self, index: int) -> dict:
        if self.is_scene:
            return self.data[index]
        if index != 0:
            raise IndexError(f"В префабе один объект, индекс {index} недопустим")
        return self.data

    def view(self, index: int) -> dict:
        """Раскрытое описание объекта: префаб плюс overrides экземпляра."""

        cached = self._view_cache.get(index)
        if cached is None:
            cached = resolve_prefab(self.entry(index))
            self._view_cache[index] = cached
        return copy.deepcopy(cached)

    # -- история правок ---------------------------------------------------

    def begin_edit(self) -> None:
        """Фиксирует точку отмены. Вызывается перед одной операцией."""

        self.undo_stack.append(copy.deepcopy(self.data))
        if len(self.undo_stack) > MAX_UNDO:
            del self.undo_stack[0]
        self.redo_stack.clear()

    def _touch(self, *, structural=False, index=None) -> None:
        self.dirty = True
        self.revision += 1
        if structural:
            self.structural_revision += 1
        if index is None:
            self._view_cache.clear()
        else:
            self._view_cache.pop(index, None)

    def _restore(self, data) -> None:
        self.data = data
        self.dirty = self.data != self._saved
        self.revision += 1
        self.structural_revision += 1
        self._view_cache.clear()
        limit = self.object_count()
        self.selection = [index for index in self.selection if index < limit]

    def undo(self) -> bool:
        if not self.undo_stack:
            return False
        self.redo_stack.append(copy.deepcopy(self.data))
        self._restore(self.undo_stack.pop())
        return True

    def redo(self) -> bool:
        if not self.redo_stack:
            return False
        self.undo_stack.append(copy.deepcopy(self.data))
        self._restore(self.redo_stack.pop())
        return True

    # -- правка полей -----------------------------------------------------

    def set_field(self, index: int, path, value, *, snapshot=True) -> bool:
        path = _normalize_path(path)
        if not path:
            return False
        if snapshot:
            self.begin_edit()
        _set_path(self.entry(index), path, copy.deepcopy(value))
        self._touch(index=index)
        return True

    def clear_field(self, index: int, path, *, snapshot=True) -> bool:
        """Убирает override экземпляра префаба, возвращая значение префаба."""

        entry = self.entry(index)
        if PREFAB_FIELD not in entry:
            return False
        path = _normalize_path(path)
        if path and path[0] == PREFAB_FIELD:
            return False
        if snapshot:
            self.begin_edit()
        if not _delete_path(entry, path):
            return False
        self._prune(entry, path)
        self._touch(index=index)
        return True

    def _prune(self, entry: dict, path: tuple) -> None:
        for length in range(len(path) - 1, 0, -1):
            parent_path = path[:length]
            parent = _get_path(entry, parent_path)
            if isinstance(parent, dict) and not parent:
                _delete_path(entry, parent_path)
            else:
                break

    def trigger_filters(self, index: int) -> dict:
        """Возвращает копию фильтра ``activates`` триггер-зоны."""

        trigger = self.view(index).get("trigger")
        if not isinstance(trigger, dict):
            return {}
        activates = trigger.get("activates")
        if not isinstance(activates, dict):
            return {}
        return copy.deepcopy(activates)

    def set_trigger_filter(self, index: int, field_name: str, values) -> bool:
        """Пишет один фильтр ``activates`` или удаляет его пустым значением.

        ``validate_trigger`` не принимает пустые списки, поэтому очистка
        фильтра убирает ключ целиком, а не записывает ``[]``.
        """

        if field_name not in TRIGGER_FILTER_FIELDS:
            raise ValueError(
                f"Неизвестное поле фильтра триггера: {field_name!r}"
            )
        if values is None:
            values = ()
        if isinstance(values, str):
            values = values.split(",")

        normalized = []
        for value in values:
            if field_name == "layer":
                normalized.append(_form_number(value, "Слой"))
                continue
            text = str(value).strip()
            if text:
                normalized.append(text)

        path = ("trigger", "activates", field_name)
        if normalized:
            return self.set_field(index, path, normalized)

        entry = self.entry(index)
        if _get_path(entry, path) is None:
            return False
        self.begin_edit()
        _delete_path(entry, path)
        self._prune(entry, path)
        self._touch(index=index)
        return True

    def set_components(self, index: int, names) -> bool:
        """Заменяет набор пользовательских компонентов объекта.

        Компонент хранится верхнеуровневым ключом ``имя: {свойства}``.
        Существующие свойства сохранённых компонентов не трогаются; новый
        компонент добавляется с пустым словарём свойств.  Компонент,
        унаследованный от префаба, убрать нельзя — для него остаётся
        значение префаба.
        """

        if isinstance(names, str):
            names = names.split(",")
        wanted = []
        for name in names:
            text = str(name).strip()
            if not text:
                continue
            if (
                not text.isidentifier()
                or text.startswith("_")
                or text in ENGINE_FIELDS
            ):
                raise ValueError(f"Недопустимое имя компонента: {text!r}")
            if text not in wanted:
                wanted.append(text)

        current = [
            name for name in custom_component_names(self.view(index))
            if name != PREFAB_FIELD
        ]
        added = [name for name in wanted if name not in current]
        removed = [name for name in current if name not in wanted]
        if not added and not removed:
            return False

        self.begin_edit()
        entry = self.entry(index)
        for name in removed:
            if _get_path(entry, (name,)) is None:
                # Компонент пришёл из префаба: удалять нечего.
                continue
            if _delete_path(entry, (name,)):
                self._prune(entry, (name,))
        for name in added:
            _set_path(entry, (name,), {})
        self._touch(index=index)
        return True

    def component_names(self, index: int) -> list[str]:
        return [
            name for name in custom_component_names(self.view(index))
            if name != PREFAB_FIELD
        ]

    def component_base_values(self, index: int, name: str) -> dict:
        """Значения компонента до overrides экземпляра: класс и префаб."""

        values = component_defaults(name)
        entry = self.entry(index)
        if PREFAB_FIELD in entry:
            try:
                base_view = resolve_prefab({
                    PREFAB_FIELD: copy.deepcopy(entry[PREFAB_FIELD]),
                })
            except Exception:
                base_view = {}
            stored = base_view.get(name)
            if isinstance(stored, dict):
                for property_name, value in stored.items():
                    values[property_name] = copy.deepcopy(value)
        return values

    def component_values(self, index: int, name: str) -> dict:
        """Действующие значения параметров: по умолчанию плюс записанные."""

        values = component_defaults(name)
        stored = self.view(index).get(name)
        if isinstance(stored, dict):
            for property_name, value in stored.items():
                values[property_name] = copy.deepcopy(value)
        return values

    def has_component_property(
        self, index: int, name: str, property_name: str
    ) -> bool:
        """Есть ли параметр явно в записи объекта, а не только в префабе."""

        stored = self.entry(index).get(name)
        return isinstance(stored, dict) and property_name in stored

    def set_component_properties(
        self, index: int, name: str, values, defaults=None
    ) -> bool:
        """Пишет параметры компонента, не сохраняя значения по умолчанию.

        ``defaults`` — значения, которые уже приходят из класса или префаба.
        Совпавшее с ними значение удаляется из явных свойств: компонент снова
        берёт значение по умолчанию, а JSON не разрастается лишними ключами.
        """

        defaults = defaults or {}
        entry = self.entry(index)
        current = entry.get(name)
        explicit = dict(current) if isinstance(current, dict) else {}
        updated = dict(explicit)
        for property_name, value in values.items():
            if property_name in defaults and value == defaults[property_name]:
                updated.pop(property_name, None)
            else:
                updated[property_name] = copy.deepcopy(value)
        if updated == explicit and (name in entry or not updated):
            return False
        self.begin_edit()
        entry[name] = updated
        self._touch(index=index)
        return True

    def clear_component_property(
        self, index: int, name: str, property_name: str
    ) -> bool:
        """Убирает явно записанный параметр, не трогая сам компонент."""

        entry = self.entry(index)
        current = entry.get(name)
        if not isinstance(current, dict) or property_name not in current:
            return False
        self.begin_edit()
        del current[property_name]
        self._touch(index=index)
        return True

    def has_override(self, index: int, path) -> bool:
        entry = self.entry(index)
        if PREFAB_FIELD not in entry:
            return False
        return _get_path(entry, _normalize_path(path)) is not None

    # -- позиция и геометрия ---------------------------------------------

    def position(self, index: int):
        view = self.view(index)
        visual = view.get("visual")
        if isinstance(visual, dict):
            position = visual.get("position")
            if isinstance(position, (list, tuple)) and len(position) == 2:
                try:
                    return (float(position[0]), float(position[1]))
                except (TypeError, ValueError):
                    pass
        trigger = view.get("trigger")
        if isinstance(trigger, dict):
            position = trigger.get("position", [0, 0])
            if isinstance(position, (list, tuple)) and len(position) == 2:
                try:
                    return (float(position[0]), float(position[1]))
                except (TypeError, ValueError):
                    pass
        return None

    def set_position(self, index: int, x, y, *, snapshot=True) -> bool:
        view = self.view(index)
        target = None
        if isinstance(view.get("visual"), dict):
            target = ("visual", "position")
        elif isinstance(view.get("trigger"), dict):
            target = ("trigger", "position")
        if target is None:
            return False
        return self.set_field(
            index, target, [float(x), float(y)], snapshot=snapshot
        )

    def polygon_path(self, index: int):
        """Путь к локальному контуру: transform или trigger, если он есть."""

        view = self.view(index)
        if isinstance(view.get("trigger"), dict):
            return ("trigger", "polygon")
        if isinstance(view.get("visual"), dict):
            return ("transform", "polygon")
        return None

    def polygon(self, index: int):
        """Локальные вершины контура или ``None`` для объекта без геометрии.

        Для визуального объекта без ``transform`` возвращается контур по
        умолчанию: редактор показывает его как заготовку, а первая правка
        создаёт настоящий коллайдер.
        """

        view = self.view(index)
        trigger = view.get("trigger")
        if isinstance(trigger, dict):
            return self._polygon_points(trigger.get("polygon"))
        visual = view.get("visual")
        if not isinstance(visual, dict):
            return None
        transform = view.get("transform")
        if isinstance(transform, dict) and "polygon" in transform:
            return self._polygon_points(transform.get("polygon"))
        return tuple((float(x), float(y)) for x, y in _DEFAULT_POLYGON)

    @staticmethod
    def _polygon_points(points):
        if not isinstance(points, (list, tuple)) or len(points) < 3:
            return None
        try:
            return tuple((float(point[0]), float(point[1])) for point in points)
        except (TypeError, ValueError, IndexError):
            return None

    @staticmethod
    def _editable_polygon_points(points):
        """Проверяет структуру вершин, не требуя выпуклости."""

        if not isinstance(points, (list, tuple)) or len(points) < 3:
            raise ValueError("В контуре должно быть не меньше трёх вершин")
        vertices = []
        for position, point in enumerate(points):
            if not isinstance(point, (list, tuple)) or len(point) != 2:
                raise ValueError(
                    f"Вершина {position + 1} должна быть парой [x, y]"
                )
            try:
                x, y = float(point[0]), float(point[1])
            except (TypeError, ValueError) as error:
                raise ValueError(
                    f"Вершина {position + 1} должна содержать числа"
                ) from error
            if not math.isfinite(x) or not math.isfinite(y):
                raise ValueError(
                    f"Вершина {position + 1} должна содержать конечные числа"
                )
            vertices.append((x, y))
        return tuple(vertices)

    def polygon_problem(self, index: int):
        """Возвращает текст ошибки контура или ``None``, если он корректен."""

        polygon = self.polygon(index)
        if polygon is None:
            return None
        try:
            validate_convex_polygon(polygon)
        except (TypeError, ValueError) as error:
            return str(error)
        return None

    def set_polygon(self, index: int, points, *, snapshot=True) -> bool:
        """Заменяет контур, не мешая промежуточным невыпуклым формам.

        Структура вершин проверяется, а выпуклость — нет: редактор разрешает
        свободно двигать точки, а `polygon_problem()` показывает ошибку в
        строке состояния.  Проверка сцены перед сохранением остаётся строгой.
        """

        path = self.polygon_path(index)
        if path is None:
            return False
        vertices = self._editable_polygon_points(points)
        if snapshot:
            self.begin_edit()
        _set_path(
            self.entry(index),
            path,
            [[x, y] for x, y in vertices],
        )
        self._touch(index=index)
        return True

    def set_polygon_vertex(
        self, index: int, vertex: int, x, y, *, snapshot=True
    ) -> bool:
        polygon = self.polygon(index)
        if polygon is None:
            return False
        if not 0 <= int(vertex) < len(polygon):
            raise IndexError("Вершина контура вне диапазона")
        points = [list(point) for point in polygon]
        points[int(vertex)] = [float(x), float(y)]
        return self.set_polygon(index, points, snapshot=snapshot)

    def insert_polygon_vertex(
        self, index: int, after: int, x, y, *, snapshot=True
    ) -> bool:
        polygon = self.polygon(index)
        if polygon is None:
            return False
        count = len(polygon)
        if not 0 <= int(after) < count:
            raise IndexError("Ребро контура вне диапазона")
        points = [list(point) for point in polygon]
        points.insert(int(after) + 1, [float(x), float(y)])
        return self.set_polygon(index, points, snapshot=snapshot)

    def delete_polygon_vertex(
        self, index: int, vertex: int, *, snapshot=True
    ) -> bool:
        polygon = self.polygon(index)
        if polygon is None:
            return False
        if len(polygon) <= 3:
            raise ValueError("У контура должно остаться не меньше трёх вершин")
        if not 0 <= int(vertex) < len(polygon):
            raise IndexError("Вершина контура вне диапазона")
        points = [list(point) for point in polygon]
        points.pop(int(vertex))
        return self.set_polygon(index, points, snapshot=snapshot)

    def world_to_local(self, index: int, x, y):
        """Переводит мировую точку в локальные координаты контура."""

        view = self.view(index)
        trigger = view.get("trigger")
        if isinstance(trigger, dict):
            position = trigger.get("position", [0, 0])
            rotation = trigger.get("rotation", 0)
            scale = trigger.get("scale", 1)
        else:
            visual = view.get("visual")
            if not isinstance(visual, dict):
                return None
            position = visual.get("position") or [0, 0]
            rotation = visual.get("rotation", 0) or 0
            scale = visual.get("scale", 1) or 1
        try:
            origin_x, origin_y = float(position[0]), float(position[1])
            angle = math.radians(float(rotation))
            factor = float(scale)
            world_x, world_y = float(x), float(y)
        except (TypeError, ValueError, IndexError):
            return None
        if abs(factor) <= 1e-9:
            return None
        delta_x, delta_y = world_x - origin_x, world_y - origin_y
        cosine, sine = math.cos(angle), math.sin(angle)
        return (
            (delta_x * cosine + delta_y * sine) / factor,
            (-delta_x * sine + delta_y * cosine) / factor,
        )

    def geometry(self, index: int):
        """Мировые вершины объекта для отрисовки и выбора мышью."""

        view = self.view(index)
        visual = view.get("visual")
        if isinstance(visual, dict):
            position = visual.get("position") or [0, 0]
            rotation = visual.get("rotation", 0) or 0
            scale = visual.get("scale", 1) or 1
            transform = view.get("transform")
            polygon = transform.get("polygon") if isinstance(transform, dict) else None
            try:
                if polygon:
                    return transform_polygon(polygon, position, rotation, scale)
                return transform_polygon(
                    _DEFAULT_POLYGON, position, rotation, scale
                )
            except (TypeError, ValueError):
                return None

        trigger = view.get("trigger")
        if isinstance(trigger, dict) and trigger.get("polygon"):
            try:
                return transform_polygon(
                    trigger["polygon"],
                    trigger.get("position", [0, 0]),
                    trigger.get("rotation", 0),
                    trigger.get("scale", 1),
                )
            except (TypeError, ValueError):
                return None
        return None

    def bounds(self, index: int):
        polygon = self.geometry(index)
        if not polygon:
            return None
        left, right, bottom, top = polygon_bounds(polygon)
        return (left, bottom, right, top)

    def scene_bounds(self):
        boxes = [
            box
            for box in (self.bounds(index) for index in range(self.object_count()))
            if box is not None
        ]
        if not boxes:
            return None
        return (
            min(box[0] for box in boxes),
            min(box[1] for box in boxes),
            max(box[2] for box in boxes),
            max(box[3] for box in boxes),
        )

    def _layer(self, index: int) -> float:
        view = self.view(index)
        visual = view.get("visual")
        if isinstance(visual, dict):
            try:
                return float(visual.get("layer", 0) or 0)
            except (TypeError, ValueError):
                return 0.0
        return 0.0

    def layer(self, index: int) -> float:
        """Слой объекта: по нему выбирается верхний объект под точкой."""

        return self._layer(index)

    def hit_test(self, x: float, y: float):
        """Индекс верхнего объекта под точкой или None."""

        best_index = None
        best_key = None
        for index in range(self.object_count()):
            polygon = self.geometry(index)
            if not polygon:
                continue
            if not convex_polygon_contains_point((x, y), polygon):
                continue
            key = (self._layer(index), index)
            if best_key is None or key > best_key:
                best_index, best_key = index, key
        return best_index

    def hit_test_box(self, left, bottom, right, top) -> list[int]:
        """Индексы объектов, чьи габариты пересекают прямоугольник."""

        found = []
        for index in range(self.object_count()):
            box = self.bounds(index)
            if box is None:
                continue
            if (box[0] <= right and box[2] >= left
                    and box[1] <= top and box[3] >= bottom):
                found.append(index)
        return found

    # -- подписи ----------------------------------------------------------

    def identity(self, index: int) -> dict:
        view = self.view(index)
        identity = view.get("id")
        return identity if isinstance(identity, dict) else {}

    def object_type(self, index: int) -> str:
        return str(self.view(index).get("object_type", "?"))

    def label(self, index: int) -> str:
        identity = self.identity(index)
        name = identity.get("name")
        if name:
            return str(name)
        if self.is_prefab and self.path is not None:
            return self.path.stem
        return f"{self.object_type(index)} #{index + 1}"

    def subtitle(self, index: int) -> str:
        identity = self.identity(index)
        class_name = identity.get("class")
        if class_name:
            return str(class_name)
        return self.object_type(index)

    def prefab_path(self, index: int):
        if not self.is_scene:
            return None
        prefab = self.entry(index).get(PREFAB_FIELD)
        return prefab if isinstance(prefab, str) else None

    def existing_names(self) -> set[str]:
        names = set()
        for index in range(self.object_count()):
            name = self.identity(index).get("name")
            if name:
                names.add(str(name))
        return names

    def unique_name(self, base: str) -> str:
        names = self.existing_names()
        if base not in names:
            return base
        counter = 2
        while f"{base}_{counter}" in names:
            counter += 1
        return f"{base}_{counter}"

    # -- иерархия объектов ------------------------------------------------

    def _name_to_index(self) -> dict:
        names = {}
        for index in range(self.object_count()):
            name = self.identity(index).get("name")
            if name:
                names.setdefault(str(name), index)
        return names

    def parent_name(self, index: int):
        """Имя родителя объекта или None."""

        parent = self.view(index).get("parent")
        if isinstance(parent, str) and parent:
            return parent
        return None

    def parent_index(self, index: int):
        name = self.parent_name(index)
        if name is None:
            return None
        return self._name_to_index().get(name)

    def children(self, index: int) -> list[int]:
        return [
            other for other in range(self.object_count())
            if self.parent_index(other) == index
        ]

    def descendants(self, index: int) -> list[int]:
        """Все вложенные объекты, без самого ``index``."""

        children = {}
        for other in range(self.object_count()):
            parent = self.parent_index(other)
            if parent is not None:
                children.setdefault(parent, []).append(other)

        result = []
        stack = list(reversed(children.get(index, [])))
        seen = {index}
        while stack:
            current = stack.pop()
            if current in seen:
                continue
            seen.add(current)
            result.append(current)
            stack.extend(reversed(children.get(current, [])))
        return result

    def subtree_indices(self, index: int) -> list[int]:
        """``index`` и все его потомки в порядке обхода сверху вниз."""

        return [index, *self.descendants(index)]

    def hierarchy_rows(self) -> list[tuple[int, int]]:
        """Пары ``(индекс объекта, уровень вложенности)`` для панели."""

        children = {}
        roots = []
        for index in range(self.object_count()):
            parent = self.parent_index(index)
            if parent is None:
                roots.append(index)
            else:
                children.setdefault(parent, []).append(index)

        rows = []
        seen = set()

        def visit(index, depth):
            if index in seen:
                return
            seen.add(index)
            rows.append((index, depth))
            for child in children.get(index, []):
                visit(child, depth + 1)

        for root in roots:
            visit(root, 0)
        for index in range(self.object_count()):
            if index not in seen:
                rows.append((index, 0))
        return rows

    def set_parent(self, index: int, parent_index: int | None) -> bool:
        """Делает объект дочерним; ``None`` возвращает его в корень."""

        if not self.is_scene:
            raise ValueError("Иерархия доступна только в сцене")
        if parent_index is None:
            return self.clear_parent(index)
        if not (0 <= parent_index < self.object_count()):
            raise ValueError("Объект-родитель не найден")
        if parent_index == index:
            raise ValueError("Объект не может быть родителем самому себе")
        if parent_index in self.descendants(index):
            raise ValueError("Нельзя сделать дочерним собственного потомка")
        parent_name = self.identity(parent_index).get("name")
        if not parent_name:
            raise ValueError("У объекта-родителя нет имени")
        if self.parent_name(index) == parent_name:
            return False
        return self.set_field(index, ("parent",), str(parent_name))

    def set_parent_name(self, index: int, name: str) -> bool:
        name = str(name or "").strip()
        if not name:
            return self.clear_parent(index)
        parent_index = self._name_to_index().get(name)
        if parent_index is None:
            raise ValueError(f"Объект-родитель не найден: {name}")
        return self.set_parent(index, parent_index)

    def clear_parent(self, index: int) -> bool:
        entry = self.entry(index)
        if _get_path(entry, ("parent",)) is None:
            return False
        self.begin_edit()
        if not _delete_path(entry, ("parent",)):
            return False
        self._touch(index=index)
        return True

    def drag_indices(self, indices=None) -> list[int]:
        """Выделенные объекты вместе со всеми потомками, без повторов."""

        if indices is None:
            indices = self.selection
        result = set()
        for index in indices:
            if 0 <= index < self.object_count():
                result.add(index)
                result.update(self.descendants(index))
        return sorted(result)

    # -- операции со списком ---------------------------------------------

    def select(self, index: int, *, add=False) -> None:
        if index is None or not (0 <= index < self.object_count()):
            if not add:
                self.selection = []
            return
        if add:
            if index in self.selection:
                self.selection.remove(index)
            else:
                self.selection.append(index)
        else:
            self.selection = [index]

    def select_all(self) -> None:
        self.selection = list(range(self.object_count()))

    def add_object(self, data: dict, index: int | None = None) -> int:
        if not self.is_scene:
            raise ValueError("В префаб нельзя добавить второй объект")
        validate_object_data(resolve_prefab(copy.deepcopy(data)))
        self.begin_edit()
        if index is None:
            index = len(self.data)
        self.data.insert(index, data)
        self._touch(structural=True)
        return index

    def add_new_object(self, object_type: str, x=0.0, y=0.0) -> int:
        name = self.unique_name("object")
        return self.add_object(
            make_object(object_type, name, name, x, y)
        )

    def add_prefab_instance(
        self, path, x=0.0, y=0.0, *, name=None
    ) -> int:
        """Добавляет экземпляр префаба в точку ``x``, ``y``.

        В сцене сохраняется только ссылка ``prefab`` и overrides имени и
        позиции — как у экземпляров, созданных через «В префаб».
        """

        if not self.is_scene:
            raise ValueError("В префаб нельзя добавить второй объект")
        template = load_prefab(str(path))
        object_type = template.get("object_type")
        if not isinstance(object_type, str) or not object_type:
            raise ValueError(f"В префабе нет object_type: {path}")

        base_name = python_class_name(Path(path).stem, "prefab")
        identity = template.get("id")
        if not isinstance(identity, dict):
            identity = {}
        class_name = identity.get("class") or base_name
        default_name = identity.get("name") or base_name
        chosen = str(name).strip() if name else str(default_name)
        chosen = self.unique_name(chosen or base_name)
        instance = {PREFAB_FIELD: project_relative(path)}
        instance["id"] = {
            "name": chosen,
            "class": class_name,
            "type": object_type,
        }
        if isinstance(template.get("visual"), dict):
            instance["visual"] = {
                "position": [float(x), float(y)]
            }
        return self.add_object(instance)

    def delete(self, indices=None) -> int:
        if not self.is_scene:
            raise ValueError("Корневой объект префаба удалить нельзя")
        if indices is None:
            indices = self.selection
        indices = sorted({int(index) for index in indices})
        if not indices:
            return 0
        expanded = set(indices)
        for index in indices:
            expanded.update(self.descendants(index))
        self.begin_edit()
        removed = 0
        for index in sorted(expanded, reverse=True):
            if 0 <= index < len(self.data):
                del self.data[index]
                removed += 1
        if removed:
            self._touch(structural=True)
        self.selection = []
        return removed

    def duplicate(self, indices=None) -> list[int]:
        if not self.is_scene:
            raise ValueError("Префаб дублируется копированием файла")
        if indices is None:
            indices = self.selection
        selection = sorted({int(index) for index in indices})
        if not selection:
            return []

        selected = set(selection)

        def has_selected_ancestor(index):
            parent = self.parent_index(index)
            while parent is not None:
                if parent in selected:
                    return True
                parent = self.parent_index(parent)
            return False

        # Если выбран и родитель, и его потомок, копируем поддерево один раз.
        roots = [index for index in selection if not has_selected_ancestor(index)]
        name_to_index = self._name_to_index()
        names = set(self.existing_names())
        plans = []
        for root in roots:
            block = self.subtree_indices(root)
            new_names = {}
            copies = []
            for old_index in block:
                source = copy.deepcopy(self.entry(old_index))
                original = self.identity(old_index).get("name")
                if original:
                    base = f"{original}_copy"
                    name = base
                    counter = 2
                    while name in names:
                        name = f"{base}_{counter}"
                        counter += 1
                    names.add(name)
                    new_names[old_index] = name
                    self._set_name(source, name)
                else:
                    new_names[old_index] = None
                copies.append((old_index, source))

            for old_index, source in copies:
                parent = self.parent_name(old_index)
                if not parent:
                    continue
                parent_old = name_to_index.get(parent)
                if parent_old in new_names and new_names[parent_old]:
                    source["parent"] = new_names[parent_old]
                else:
                    source["parent"] = parent
            plans.append((max(block) + 1, [source for _, source in copies]))

        self.begin_edit()
        created = []
        offset = 0
        for insert_at, copies in sorted(plans):
            position = insert_at + offset
            self.data[position:position] = copies
            created.extend(range(position, position + len(copies)))
            offset += len(copies)

        self._touch(structural=True)
        self.selection = sorted(created)
        return self.selection

    @staticmethod
    def _set_name(entry: dict, name: str) -> None:
        identity = entry.get("id")
        if isinstance(identity, dict):
            identity["name"] = name
        else:
            entry["id"] = {"name": name}

    def create_prefab(self, index: int, path, *, overwrite=False) -> str:
        """Выносит объект в отдельный JSON-файл и заменяет его ссылкой."""

        if not self.is_scene:
            raise ValueError("Префаб уже является отдельным файлом")
        target = resolve_project_path(path)
        if target == self.path:
            raise ValueError("Нельзя перезаписать редактируемый файл префабом")
        if target.exists() and not overwrite:
            raise ValueError(f"Файл уже существует: {target}")

        expanded = self.view(index)
        validate_object_data(expanded)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps(expanded, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

        relative = project_relative(target)
        instance = {PREFAB_FIELD: relative}
        identity = expanded.get("id")
        if isinstance(identity, dict):
            instance["id"] = copy.deepcopy(identity)
        position = self.position(index)
        if position is not None and isinstance(expanded.get("visual"), dict):
            instance["visual"] = {"position": [position[0], position[1]]}
        parent = self.parent_name(index)
        if parent:
            instance["parent"] = parent

        self.begin_edit()
        self.data[index] = instance
        self._touch(structural=True)
        return relative

    def set_object_path(self, path) -> None:
        self.path = resolve_project_path(path)

    # -- проверка и сохранение -------------------------------------------

    def _validation_data(self, index: int) -> dict:
        """Раскрытое описание для проверки.

        У корневого объекта префаба может не быть ``id``: это шаблон, а имя и
        класс задаёт экземпляр в сцене.  Для проверки подставляем служебный
        identity, чтобы обязательные компоненты остальных типов проверялись
        как обычно.
        """

        data = resolve_prefab(copy.deepcopy(self.entry(index)))
        if not self.is_prefab:
            return data
        rules = OBJECT_TYPE_RULES.get(data.get("object_type"))
        if rules is not None and "id" in rules["required"] and "id" not in data:
            data = copy.deepcopy(data)
            data["id"] = {
                "name": "prefab",
                "class": "Prefab",
                "type": data["object_type"],
            }
        return data

    def validate(self) -> list[str]:
        errors = []
        for index in range(self.object_count()):
            try:
                data = self._validation_data(index)
            except (TypeError, ValueError, OSError) as error:
                errors.append(f"#{index + 1}: {error}")
                continue
            try:
                validate_object_data(data)
            except (TypeError, ValueError) as error:
                errors.append(f"#{index + 1} {self.label(index)}: {error}")
        if self.is_scene:
            try:
                validate_scene_hierarchy(self.data)
            except (TypeError, ValueError) as error:
                errors.append(str(error))
        return errors

    def save(self, path=None, *, force=False) -> Path:
        target = resolve_project_path(path) if path else self.path
        if target is None:
            raise ValueError("Не задан путь файла")
        errors = self.validate()
        if errors and not force:
            raise ValueError(
                "Сцена не проходит проверку:\n" + "\n".join(errors[:5])
            )
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps(self.data, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        self.path = target
        self._saved = copy.deepcopy(self.data)
        self.dirty = False
        self.revision += 1
        return target


# -- восстановление несохранённой сессии ----------------------------------
#
# Если пользователь закрыл редактор без сохранения, правки не должны
# потеряться и при этом не должны попасть в сцену/префаб.  Поэтому снимок
# пишется в отдельный файл в пользовательском кэше, а при следующем запуске
# восстанавливается как «черновик»: документ снова помечен изменённым, и
# Ctrl+S сохранит его уже в настоящий файл.

RECOVERY_VERSION = 1
RECOVERY_DIR_ENV = "PYENGINE_RECOVERY_DIR"


def recovery_directory() -> Path:
    """Каталог для снимков несохранённой сессии."""

    override = os.environ.get(RECOVERY_DIR_ENV)
    if override:
        return Path(override).expanduser().resolve()
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("XDG_CACHE_HOME")
    if base:
        return (Path(base) / "pyengine" / "editor-recovery").resolve()
    return (Path.home() / ".cache" / "pyengine" / "editor-recovery").resolve()


def recovery_path() -> Path:
    return recovery_directory() / "session.json"


def build_recovery(document, *, files=(), active_file=None, camera=None) -> dict:
    """Собирает JSON-снимок документа и несохранённых текстовых буферов."""

    file_rows = []
    for state in files:
        buffer = state.get("buffer")
        if buffer is None:
            continue
        text = buffer.text
        if text == state.get("saved"):
            continue
        file_rows.append({
            "path": project_relative(state["path"]),
            "text": text,
            "saved": state.get("saved", ""),
            "newline": state.get("newline", "\n"),
            "cursor": int(buffer.cursor),
            "scroll_x": int(state.get("scroll_x", 0)),
            "scroll_y": int(state.get("scroll_y", 0)),
        })

    return {
        "version": RECOVERY_VERSION,
        "saved_at": time.time(),
        "scene": {
            "path": (
                project_relative(document.path)
                if document.path is not None else None
            ),
            "kind": document.kind,
            "data": copy.deepcopy(document.data),
            "selection": list(document.selection),
            "dirty": bool(document.dirty),
        },
        "files": file_rows,
        "active_file": (
            project_relative(active_file) if active_file is not None else None
        ),
        "camera": dict(camera) if camera else None,
    }


def write_recovery(payload, path=None) -> Path:
    """Атомарно записывает снимок, чтобы падение не оставило половину JSON."""

    target = Path(path) if path is not None else recovery_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(target.name + ".tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )
    temporary.replace(target)
    return target


def read_recovery(path=None):
    """Читает снимок; повреждённый или чужой формат считается отсутствующим."""

    target = Path(path) if path is not None else recovery_path()
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(raw, dict):
        return None
    if raw.get("version") != RECOVERY_VERSION:
        return None
    if not isinstance(raw.get("scene"), dict):
        return None
    return raw


def clear_recovery(path=None) -> None:
    target = Path(path) if path is not None else recovery_path()
    try:
        target.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        pass


def recovery_scene_matches(payload, scene_path) -> bool:
    """Относится ли снимок к открываемой сейчас сцене."""

    stored = (payload.get("scene") or {}).get("path")
    if stored in (None, ""):
        return scene_path is None
    if scene_path is None:
        return False
    try:
        return resolve_project_path(stored) == resolve_project_path(scene_path)
    except (OSError, ValueError):
        return False


def recovery_document(payload) -> EditorDocument:
    """Возвращает документ из снимка, помеченный как несохранённый."""

    scene = payload["scene"]
    stored_path = scene.get("path")
    path = resolve_project_path(stored_path) if stored_path else None
    document = EditorDocument(
        path, copy.deepcopy(scene.get("data")), kind=scene.get("kind")
    )
    try:
        document.selection = [
            int(index) for index in scene.get("selection", [])
        ]
    except (TypeError, ValueError):
        document.selection = []
    document.dirty = bool(scene.get("dirty", True))
    document.revision += 1
    document.structural_revision += 1
    return document


def recovery_file_states(payload) -> dict:
    """Восстанавливает кэш текстовых файлов; ключ — абсолютный ``Path``."""

    states = {}
    for row in payload.get("files", []) or []:
        if not isinstance(row, dict) or "path" not in row:
            continue
        try:
            path = resolve_project_path(row["path"])
            text = str(row.get("text", ""))
            buffer = EditorTextBuffer(text)
            buffer.set_cursor(int(row.get("cursor", len(text))))
            states[path] = {
                "path": path,
                "buffer": buffer,
                "saved": str(row.get("saved", "")),
                "newline": "\r\n" if row.get("newline") == "\r\n" else "\n",
                "scroll_y": int(row.get("scroll_y", 0)),
                "scroll_x": int(row.get("scroll_x", 0)),
            }
        except (OSError, TypeError, ValueError):
            continue
    return states


# -- раскладка панелей ----------------------------------------------------

PANEL_LEFT = "left"
PANEL_RIGHT = "right"

PANEL_HIERARCHY = "hierarchy"
PANEL_INSPECTOR = "inspector"

PANEL_SIDES = {
    PANEL_HIERARCHY: PANEL_LEFT,
    PANEL_INSPECTOR: PANEL_RIGHT,
}
PANEL_WIDTHS = {
    PANEL_HIERARCHY: 250,
    PANEL_INSPECTOR: 340,
}
PANEL_TITLES = {
    PANEL_HIERARCHY: "Объекты",
    PANEL_INSPECTOR: "Инспектор",
}

PANEL_TITLE_HEIGHT = 34
FLOAT_PANEL_HEIGHT = 520.0
FLOAT_PANEL_MARGIN = 48.0
PANEL_MIN_VISIBLE = 64.0
PANEL_MIN_WIDTH = 150.0
MIN_VIEWPORT_WIDTH = 240.0
DOCK_SNAP = 28.0
PANEL_RESIZE_TOLERANCE = 4.0


class PanelLayout:
    """Где стоят панели редактора и как они влияют на область мира.

    Модель не импортирует Arcade и оперирует экранными пикселями с началом
    в левом нижнем углу.  Панель либо пристыкована к своему краю, либо
    плавает отдельным прямоугольником.  Плавающая панель расширяет
    видимую область мира: её док-край больше не занимает место.
    """

    def __init__(self, width, height, *, margin_top=0, margin_bottom=0):
        self.width = max(1, int(width))
        self.height = max(1, int(height))
        self.margin_top = max(0, int(margin_top))
        self.margin_bottom = max(0, int(margin_bottom))
        self._panels = {}
        self._top_z = 0
        for name, side in PANEL_SIDES.items():
            self._top_z += 1
            self._panels[name] = {
                "side": side,
                "docked": True,
                "rect": None,
                "width": float(PANEL_WIDTHS[name]),
                "z": self._top_z,
            }

    # -- состояние --------------------------------------------------------

    def names(self):
        return tuple(PANEL_SIDES)

    def is_docked(self, name) -> bool:
        return bool(self._panels[name]["docked"])

    def is_floating(self, name) -> bool:
        return not self._panels[name]["docked"]

    def side(self, name) -> str:
        return self._panels[name]["side"]

    def rect(self, name):
        """Прямоугольник панели ``(left, bottom, right, top)``."""

        state = self._panels[name]
        if not state["docked"]:
            return tuple(state["rect"])
        width = state["width"]
        bottom = self.margin_bottom
        top = self.height - self.margin_top
        if state["side"] == PANEL_LEFT:
            return (0.0, float(bottom), float(width), float(top))
        return (
            float(self.width - width), float(bottom),
            float(self.width), float(top),
        )

    def width_of(self, name) -> float:
        """Ширина панели в доке; у плавающей — последняя ширина до отрыва."""

        return float(self._panels[name]["width"])

    def set_docked_width(self, name, width) -> bool:
        """Изменить ширину пристыкованной панели в пределах окна."""

        state = self._panels[name]
        if not state["docked"]:
            return False
        clamped = self._clamp_width(name, width)
        if clamped == state["width"]:
            return False
        state["width"] = clamped
        return True

    def edge_x(self, name):
        """Экранная координата внутреннего края панели или None."""

        if not self.is_docked(name):
            return None
        left, _bottom, right, _top = self.rect(name)
        return right if self.side(name) == PANEL_LEFT else left

    def resize_edge_at(self, x, y):
        """Имя пристыкованной панели, если точка попала в полосу захвата."""

        for panel in self.docked_panels():
            left, bottom, right, top = self.rect(panel)
            edge = right if self.side(panel) == PANEL_LEFT else left
            if (
                bottom <= y <= top
                and abs(x - edge) <= PANEL_RESIZE_TOLERANCE
            ):
                return panel
        return None

    def resize_to(self, name, x) -> bool:
        """Потянуть внутренний край панели в экранную координату ``x``."""

        if not self.is_docked(name):
            return False
        if self.side(name) == PANEL_LEFT:
            width = x
        else:
            width = self.width - x
        return self.set_docked_width(name, width)

    def float_rect(self, name):
        state = self._panels[name]
        if state["docked"]:
            return None
        return tuple(state["rect"])

    def resize(self, width, height) -> None:
        self.width = max(1, int(width))
        self.height = max(1, int(height))
        for name, state in self._panels.items():
            if state["docked"]:
                state["width"] = self._clamp_width(name, state["width"])
            else:
                self._clamp_float(name)

    # -- перестыковка -----------------------------------------------------

    def dock(self, name, side=None) -> None:
        state = self._panels[name]
        if side in (PANEL_LEFT, PANEL_RIGHT):
            state["side"] = side
        state["docked"] = True
        state["rect"] = None

    def detach(self, name) -> None:
        state = self._panels[name]
        if not state["docked"]:
            return
        current = self.rect(name)
        width = current[2] - current[0]
        height = min(current[3] - current[1], FLOAT_PANEL_HEIGHT)
        height = max(height, PANEL_TITLE_HEIGHT + 160.0)
        if state["side"] == PANEL_LEFT:
            left = FLOAT_PANEL_MARGIN
        else:
            left = self.width - width - FLOAT_PANEL_MARGIN
        top = self.height - self.margin_top - FLOAT_PANEL_MARGIN
        bottom = max(self.margin_bottom + FLOAT_PANEL_MARGIN, top - height)
        state["docked"] = False
        state["rect"] = [left, bottom, left + width, bottom + height]
        self._clamp_float(name)
        self.raise_panel(name)

    def toggle_dock(self, name) -> bool:
        """Переключить панель.  Возвращает ``True``, если она пристыкована."""

        if self.is_docked(name):
            self.detach(name)
            return False
        self.dock(name)
        return True

    def raise_panel(self, name) -> None:
        state = self._panels[name]
        if state["docked"]:
            return
        self._top_z += 1
        state["z"] = self._top_z

    def set_float_rect(self, name, left, bottom, width, height) -> None:
        width = max(120.0, float(width))
        height = max(PANEL_TITLE_HEIGHT + 80.0, float(height))
        state = self._panels[name]
        state["docked"] = False
        state["rect"] = [
            float(left), float(bottom),
            float(left) + width, float(bottom) + height,
        ]
        self._clamp_float(name)

    def move_float(self, name, left, bottom) -> None:
        state = self._panels[name]
        if state["docked"]:
            return
        current = state["rect"]
        width = current[2] - current[0]
        height = current[3] - current[1]
        state["rect"] = [
            float(left), float(bottom),
            float(left) + width, float(bottom) + height,
        ]
        self._clamp_float(name)

    def should_dock(self, name) -> bool:
        """Панель подтащили к своему краю — пора вернуть её в док."""

        state = self._panels[name]
        if state["docked"]:
            return False
        left, _bottom, right, _top = state["rect"]
        if state["side"] == PANEL_LEFT:
            return left <= DOCK_SNAP
        return right >= self.width - DOCK_SNAP

    # -- области ----------------------------------------------------------

    def viewport_rect(self):
        """Область мира: док-панели отнимают место только пока пристыкованы."""

        left = 0.0
        right = float(self.width)
        for name, state in self._panels.items():
            if not state["docked"]:
                continue
            panel = self.rect(name)
            if state["side"] == PANEL_LEFT:
                left = max(left, panel[2])
            else:
                right = min(right, panel[0])
        return (
            left, float(self.margin_bottom),
            right, float(self.height - self.margin_top),
        )

    def panel_at(self, x, y):
        """Верхняя панель под точкой: плавающие важнее пристыкованных."""

        floating = sorted(
            (
                (state["z"], name)
                for name, state in self._panels.items()
                if not state["docked"]
            ),
            reverse=True,
        )
        for _z, name in floating:
            if _contains(self.rect(name), x, y):
                return name
        for name, state in self._panels.items():
            if state["docked"] and _contains(self.rect(name), x, y):
                return name
        return None

    def floating_panels(self):
        return [
            name
            for name, state in sorted(
                self._panels.items(), key=lambda item: item[1]["z"]
            )
            if not state["docked"]
        ]

    def docked_panels(self):
        return [name for name in self._panels if self._panels[name]["docked"]]

    # -- внутреннее -------------------------------------------------------

    def _clamp_width(self, name, width) -> float:
        other = 0.0
        for other_name, state in self._panels.items():
            if other_name != name and state["docked"]:
                other += state["width"]
        maximum = self.width - other - MIN_VIEWPORT_WIDTH
        maximum = max(PANEL_MIN_WIDTH, maximum)
        return min(max(float(width), PANEL_MIN_WIDTH), maximum)

    def _clamp_float(self, name) -> None:
        state = self._panels[name]
        left, bottom, right, top = state["rect"]
        width = right - left
        height = top - bottom
        minimum = PANEL_MIN_VISIBLE
        left = min(
            max(left, minimum - width),
            max(minimum - width, self.width - minimum),
        )
        maximum_bottom = self.height - self.margin_top - height
        if maximum_bottom < self.margin_bottom:
            maximum_bottom = self.margin_bottom
        bottom = min(max(bottom, self.margin_bottom), maximum_bottom)
        state["rect"] = [left, bottom, left + width, bottom + height]


def _contains(rect, x, y) -> bool:
    left, bottom, right, top = rect
    return left <= x <= right and bottom <= y <= top
