"""Схема объектов сцены и валидация.

Правила вынесены в отдельный модуль, чтобы и ``stream``, и ``pyengine`` могли
использовать их, не импортируя стек рендеринга и не создавая циклических импортов.
"""

from __future__ import annotations

import copy
import math

from .collision import validate_convex_polygon
from .config import COMPONENTS_DIR, MAX_CACHE_STRING_BYTES, PROJECT_DIR
from net.directives import parse_network_directives
from .triggers import validate_trigger


OBJECT_TYPE_RULES = {
    "static_object": {
        "allowed": frozenset({
            "id", "visual", "scripting", "transform", "components", "parent",
        }),
        "required": frozenset({"id"}),
    },
    "dynamic_object": {
        "allowed": frozenset({
            "id", "visual", "scripting", "transform", "components", "parent",
        }),
        "required": frozenset(),
    },
    "background_object": {
        "allowed": frozenset({"visual", "transform", "components", "parent"}),
        "required": frozenset({"visual"}),
    },
    "camera": {
        "allowed": frozenset({"id", "visual", "transform", "components", "parent"}),
        "required": frozenset({"id", "visual"}),
    },
    "manager": {
        "allowed": frozenset({"id", "scripting", "components", "parent"}),
        "required": frozenset({"id", "scripting"}),
    },
    "trigger_object": {
        "allowed": frozenset({
            "id", "scripting", "trigger", "components", "parent",
        }),
        "required": frozenset({"id", "trigger"}),
    },
}

ENGINE_COMPONENT_NAMES = frozenset(
    {"id", "visual", "scripting", "transform", "trigger", "components"}
)
ENGINE_FIELDS = frozenset(
    {
        "object_type", *ENGINE_COMPONENT_NAMES, "parent",
        "_id", "object_id", "render_id",
    }
)

# Эти имена принадлежат движку или жизненному циклу скрипта и не могут быть
# перезаписаны свойствами пользовательских компонентов.
RESERVED_COMPONENT_PROPERTIES = frozenset({
    "GameObject", "Camera", "Mouse", "Keyboard", "ComponentConfig", "GlobalTime",
    "Net", "Audio",
    "start", "update", "fixed_update", "stop", "is_pressed",
    "get_mouse_clicks", "find_object", "create_object", "creat_object",
    "load_prefab",
    "on_trigger_enter", "on_trigger_exit", "dispatch_trigger_event",
    "on_client_command", "dispatch_client_command", "send_command",
    "on_event", "dispatch_event",
    "on_player_join", "on_player_leave", "dispatch_player_event",
})


def custom_component_names(data: dict) -> list[str]:
    """Возвращает ключи верхнего уровня, описывающие пользовательские компоненты."""

    if not isinstance(data, dict):
        return []
    return [
        name
        for name in data
        if isinstance(name, str)
        and not name.startswith("_")
        and name not in ENGINE_FIELDS
    ]


def resolve_component_path(name: str):
    """Сопоставляет имя компонента с access/components/<name>.py."""

    if not isinstance(name, str) or not name.isidentifier():
        return None
    if not COMPONENTS_DIR.is_dir():
        return None

    exact = COMPONENTS_DIR / f"{name}.py"
    if exact.is_file():
        return exact.resolve()

    # Снисходительно относимся к регистру имени файла в регистрозависимых
    # файловых системах, но передаём загрузчику скриптов настоящее имя файла
    # (имя класса должно совпадать с именем файла без расширения).
    matches = sorted(
        path
        for path in COMPONENTS_DIR.glob("*.py")
        if path.stem.casefold() == name.casefold()
    )
    if len(matches) == 1:
        return matches[0].resolve()
    return None


def _component_path_for_spec(path) -> str:
    try:
        return path.relative_to(PROJECT_DIR).as_posix()
    except ValueError:
        return str(path)


def validate_component_properties(component_name: str, properties) -> None:
    """Проверяет свойства, записанные напрямую внутри записи компонента."""

    if not isinstance(properties, dict):
        raise ValueError(
            f"Компонент {component_name!r} должен быть объектом со свойствами"
        )
    for property_name in properties:
        if property_name in {"path", "properties"}:
            raise ValueError(
                f"Свойства компонента {component_name!r} задаются напрямую, "
                f"без поля {property_name!r}"
            )
        if (not isinstance(property_name, str)
                or not property_name.isidentifier()
                or property_name.startswith("_")
                or property_name in RESERVED_COMPONENT_PROPERTIES):
            raise ValueError(
                f"Недопустимое свойство {property_name!r} "
                f"у компонента {component_name!r}"
            )


def component_specs_from_data(data: dict) -> list[dict]:
    """Собирает устаревшие записи ``components`` и компоненты верхнего уровня."""

    specs = []
    legacy_specs = data.get("components", []) or []
    if not isinstance(legacy_specs, list):
        raise ValueError("components должно быть списком определений компонентов")
    for index, spec in enumerate(legacy_specs):
        if not isinstance(spec, dict) or not isinstance(spec.get("path"), str):
            raise ValueError(f"components[{index}] должен содержать path")
        specs.append({
            "path": spec["path"],
            "properties": copy.deepcopy(spec.get("properties", {})),
        })

    for name in custom_component_names(data):
        resolved = resolve_component_path(name)
        if resolved is None:
            raise ValueError(
                f"Неизвестный компонент {name!r}: "
                f"нет файла access/components/{name}.py"
            )
        properties = data[name]
        validate_component_properties(name, properties)
        specs.append({
            "name": name,
            "path": _component_path_for_spec(resolved),
            "properties": copy.deepcopy(properties),
        })
    return specs


def validate_cache_string(value: str, field_name: str, *, allow_empty: bool = False) -> None:
    """Проверяет строку, которая будет сохранена в 64-байтовом слоте shared memory."""

    if not isinstance(value, str):
        raise ValueError(f"{field_name} должно быть строкой")
    if not allow_empty and not value:
        raise ValueError(f"{field_name} не должно быть пустым")
    encoded = value.encode("utf-8")
    if len(encoded) > MAX_CACHE_STRING_BYTES:
        raise ValueError(
            f"{field_name} слишком длинное: {len(encoded)} байт "
            f"(максимум {MAX_CACHE_STRING_BYTES} байт в UTF-8)"
        )


def _finite_float(value, field_name: str) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError) as error:
        raise ValueError(f"{field_name} должно быть числом") from error
    if not math.isfinite(result):
        raise ValueError(f"{field_name} должно быть конечным числом")
    return result


def validate_object_data(data: dict) -> None:
    if not isinstance(data, dict):
        raise TypeError("Описание объекта должно быть JSON-объектом")

    # Идентификаторы слотов принадлежат движку.  Пользовательская сцена не
    # должна задавать их напрямую: иначе можно обойти регистрацию, занять
    # чужой слот или подделать поколение объекта.
    for field_name in (
        "_id", "object_id", "render_id", "_object_id", "_render_id",
        "_generation",
    ):
        if field_name in data:
            raise ValueError(
                f"Поле {field_name!r} назначается движком и не может быть "
                f"задано в сцене"
            )

    identity = data.get("id")
    object_type = data.get("object_type")
    if not isinstance(object_type, str) or not object_type:
        raise ValueError("У объекта должно быть непустое текстовое поле 'object_type'")
    if identity is not None and not isinstance(identity, dict):
        raise ValueError("Компонент 'id' должен быть объектом")
    if identity is not None and identity.get("type", object_type) != object_type:
        raise ValueError("Поле 'id.type' должно совпадать с 'object_type'")
    rules = OBJECT_TYPE_RULES.get(object_type)
    if rules is None:
        raise ValueError(
            f"Неизвестный тип объекта {object_type!r}. "
            f"Допустимые типы: {', '.join(OBJECT_TYPE_RULES)}"
        )

    components = set(data) & ENGINE_COMPONENT_NAMES

    forbidden = components - rules["allowed"]
    missing = rules["required"] - components
    if forbidden or missing:
        details = []
        if forbidden:
            details.append(f"запрещены компоненты: {', '.join(sorted(forbidden))}")
        if missing:
            details.append(f"обязательны компоненты: {', '.join(sorted(missing))}")
        raise ValueError(f"Тип {object_type!r}: {'; '.join(details)}")

    # Любой другой ключ верхнего уровня — пользовательский компонент.  Его имя
    # должно совпадать с Python-файлом в access/components, а значение содержит
    # свойства напрямую (без обёртки "path"/"properties").
    for name in data:
        if name in ENGINE_FIELDS:
            continue
        if (not isinstance(name, str)
                or not name.isidentifier()
                or name.startswith("_")):
            raise ValueError(
                f"Недопустимое имя компонента {name!r}: используйте имя "
                f"класса и файла из access/components"
            )
        if resolve_component_path(name) is None:
            raise ValueError(
                f"Неизвестный компонент {name!r}: "
                f"нет файла access/components/{name}.py"
            )
        validate_component_properties(name, data[name])

    if identity is not None:
        required_identity = {"name", "class"}
        missing_identity = required_identity - set(identity)
        if missing_identity:
            raise ValueError(
                f"В компоненте 'id' отсутствуют поля: {', '.join(sorted(missing_identity))}"
            )
        if "layer" in identity:
            raise ValueError("id.layer перенесён в visual.layer")
        validate_cache_string(identity["name"], "id.name")
        validate_cache_string(identity["class"], "id.class")
        if "type" in identity:
            validate_cache_string(identity["type"], "id.type")

    parent_name = data.get("parent")
    if parent_name is not None:
        if not isinstance(parent_name, str) or not parent_name.strip():
            raise ValueError("Поле 'parent' должно быть непустым именем объекта")
        if identity is not None and parent_name == identity.get("name"):
            raise ValueError("Объект не может быть родителем самому себе")

    if "visual" in data:
        visual = data["visual"]
        if not isinstance(visual, dict):
            raise ValueError("Компонент 'visual' должен быть объектом")
        required = {"sprite", "position", "scale", "rotation", "alpha"}
        missing_visual = required - set(visual)
        if missing_visual:
            raise ValueError(
                f"В компоненте 'visual' отсутствуют поля: {', '.join(sorted(missing_visual))}"
            )
        validate_cache_string(visual["sprite"], "visual.sprite")

        position = visual["position"]
        if not isinstance(position, (list, tuple)) or len(position) != 2:
            raise ValueError("Поле 'visual.position' должно содержать два числа")
        _finite_float(position[0], "visual.position[0]")
        _finite_float(position[1], "visual.position[1]")
        _finite_float(visual["scale"], "visual.scale")
        _finite_float(visual["rotation"], "visual.rotation")
        _finite_float(visual["alpha"], "visual.alpha")
        _finite_float(visual.get("layer", 0), "visual.layer")

    if "transform" in data:
        transform = data["transform"]
        if not isinstance(transform, dict) or set(transform) != {"polygon"}:
            raise ValueError("transform должен содержать только поле polygon")
        if "visual" not in data:
            raise ValueError("коллайдер transform требует visual для position, rotation и scale")
        validate_convex_polygon(transform["polygon"])

    if "trigger" in data:
        validate_trigger(data["trigger"])

    if "components" in data:
        specs = data["components"]
        if not isinstance(specs, list):
            raise ValueError("components должен быть списком определений компонентов")
        for index, spec in enumerate(specs):
            if not isinstance(spec, dict):
                raise ValueError(f"components[{index}] должен быть объектом")
            if not isinstance(spec.get("path"), str) or not spec["path"].endswith(".py"):
                raise ValueError(f"components[{index}].path должен быть путём к Python-файлу")
            if not isinstance(spec.get("properties", {}), dict):
                raise ValueError(f"components[{index}].properties должен быть объектом")

    if "scripting" in data:
        scripting = data["scripting"]
        scripts = scripting.get("scripts", []) if isinstance(scripting, dict) else None
        network = scripting.get("network") if isinstance(scripting, dict) else None
        if (not isinstance(scripting, dict)
                or not isinstance(scripts, list)
                or any(not isinstance(path, str) or not path for path in scripts)):
            raise ValueError("Компонент 'scripting.scripts' должен быть списком путей")
        if network is not None:
            try:
                parse_network_directives(network)
            except (TypeError, ValueError) as error:
                raise ValueError(f"Компонент 'scripting.network': {error}") from error


def validate_scene_hierarchy(objects) -> None:
    """Проверяет ссылки ``parent`` во всём списке объектов сцены.

    Поле ``parent`` хранит имя объекта-родителя.  Проверка нужна отдельно от
    ``validate_object_data``: она видит только один объект и не может понять,
    существует ли родитель и нет ли цикла.
    """

    if not isinstance(objects, (list, tuple)):
        raise TypeError("Сцена должна быть списком объектов")

    index_by_name = {}
    for index, data in enumerate(objects):
        if not isinstance(data, dict):
            continue
        identity = data.get("id")
        if not isinstance(identity, dict):
            continue
        name = identity.get("name")
        if isinstance(name, str) and name:
            index_by_name.setdefault(name, index)

    for index, data in enumerate(objects):
        if not isinstance(data, dict):
            continue
        parent = data.get("parent")
        if parent is None:
            continue
        if not isinstance(parent, str) or not parent.strip():
            raise ValueError(
                f"Объект #{index + 1}: поле 'parent' должно быть непустым "
                f"именем объекта"
            )
        if parent not in index_by_name:
            raise ValueError(
                f"Объект #{index + 1}: родитель {parent!r} не найден в сцене"
            )

        seen = {index}
        current = index_by_name[parent]
        while current is not None:
            if current in seen:
                raise ValueError(
                    f"Объект #{index + 1}: циклическая иерархия родителей "
                    f"вокруг {parent!r}"
                )
            seen.add(current)
            parent_data = objects[current]
            next_name = (
                parent_data.get("parent")
                if isinstance(parent_data, dict) else None
            )
            if not isinstance(next_name, str) or not next_name:
                break
            current = index_by_name.get(next_name)

