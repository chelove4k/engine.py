"""Префабы — переиспользуемые JSON-описания объектов сцены.

Префаб лежит в отдельном ``.json``-файле и содержит обычный объект сцены:
``object_type``, ``visual``, ``scripting``, ``transform`` и кастомные
компоненты.  В сцене вместо полного описания достаточно указать путь:

    {"prefab": "access/prefabs/crate.json", "id": {...}}

Поля рядом с ``prefab`` считаются переопределениями (overrides).  Словари
сливаются рекурсивно, списки и скаляры заменяются целиком.  Это позволяет
наследовать спрайт, коллайдер и скрипты, меняя только имя и позицию
конкретного экземпляра.

Относительные пути разрешаются от каталога проекта — так же, как пути к
спрайтам и скриптам.  Префабы могут ссылаться на другие префабы; циклические
ссылки отклоняются с понятной ошибкой.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

from .config import resolve_project_path

PREFAB_FIELD = "prefab"


def _prefab_path(raw_path) -> Path:
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise ValueError("Поле 'prefab' должно быть непустым путём к JSON-файлу")
    return resolve_project_path(raw_path)


def _read_prefab_file(path: Path) -> dict:
    if not path.is_file():
        raise ValueError(f"Файл префаба не найден: {path}")
    try:
        with path.open(encoding="utf-8") as prefab_file:
            data = json.load(prefab_file)
    except json.JSONDecodeError as error:
        raise ValueError(f"Некорректный JSON в префабе {path}: {error}") from error
    except UnicodeDecodeError as error:
        raise ValueError(f"Префаб {path} должен быть в UTF-8: {error}") from error
    if not isinstance(data, dict):
        raise TypeError(f"Файл префаба должен содержать JSON-объект: {path}")
    return data


def _merge(base, override):
    """Рекурсивно накладывает overrides на префаб, не меняя исходные данные."""

    if isinstance(base, dict) and isinstance(override, dict):
        result = copy.deepcopy(base)
        for key, value in override.items():
            if key in result:
                result[key] = _merge(result[key], value)
            else:
                result[key] = copy.deepcopy(value)
        return result
    return copy.deepcopy(override)


def _resolve(data, stack: list[str]) -> dict:
    if not isinstance(data, dict):
        raise TypeError("Описание объекта должно быть JSON-объектом")
    if PREFAB_FIELD not in data:
        return copy.deepcopy(data)

    path = _prefab_path(data[PREFAB_FIELD])
    key = str(path)
    if key in stack:
        chain = " -> ".join([*stack, key])
        raise ValueError(f"Циклическая ссылка на префаб: {chain}")

    prefab = _read_prefab_file(path)
    prefab = _resolve(prefab, [*stack, key])
    overrides = {
        name: copy.deepcopy(value)
        for name, value in data.items()
        if name != PREFAB_FIELD
    }
    return _merge(prefab, overrides)


def resolve_prefab(data: dict) -> dict:
    """Раскрывает ``prefab`` и применяет overrides экземпляра."""

    return _resolve(data, [])


def load_prefab(path) -> dict:
    """Читает префаб и возвращает готовый шаблон объекта.

    Вложенные префабы раскрываются, но объект не регистрируется.  Шаблон
    можно передать в ``create_object`` или дополнить вручную.
    """

    resolved = _prefab_path(path)
    data = _read_prefab_file(resolved)
    return _resolve(data, [str(resolved)])


def collect_prefab_paths(data) -> list[Path]:
    """Возвращает все файлы префабов, на которые ссылается сцена.

    Используется для хэша сцены: изменение префаба должно менять версию мира
    так же, как изменение самого файла сцены.
    """

    paths: list[Path] = []
    seen: set[str] = set()

    def visit(item) -> None:
        if not isinstance(item, dict) or PREFAB_FIELD not in item:
            return
        path = _prefab_path(item[PREFAB_FIELD])
        key = str(path)
        if key in seen:
            return
        seen.add(key)
        paths.append(path)
        visit(_read_prefab_file(path))

    if isinstance(data, list):
        for item in data:
            visit(item)
    else:
        visit(data)
    return paths
