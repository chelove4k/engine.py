# Как устроен код pyengine

> **Внутренний документ для разработчиков.** Автору игры достаточно
> [README.MD](../README.MD) и [SCRIPTING_API.md](../SCRIPTING_API.md).

Практическая карта исходников: кто за что отвечает, как модули связаны и в
каком порядке всё выполняется. Документ дополняет
[NETWORK_ARCHITECTURE.md](../NETWORK_ARCHITECTURE.md) (детали протокола).

## Содержание

- [Четыре слоя проекта](#четыре-слоя-проекта)
- [Потоки выполнения](#потоки-выполнения)
- [Модули движка](#модули-движка)
- [Пакет `net`](#пакет-net)
- [Контент `access`](#контент-access)
- [Тесты](#тесты)
- [Быстрые ориентиры](#быстрые-ориентиры)
- [Карта зависимостей](#карта-зависимостей)

---

## Четыре слоя проекта

| Слой | Файлы | Роль |
| --- | --- | --- |
| Публичный API | `pyengine/api.py` | То, с чем работает автор скрипта: `GameObject`, `script`, `Component`, ввод, камера |
| Точки входа | `render.py`, `editor.py`, `client_main.py`, `server_main.py` | Тонкие лаунчеры; сохраняют привычные команды `python render.py` и т. п. |
| Ядро/процессы | `pyengine/render.py`, `pyengine/stream.py`, `pyengine/scripter_runner.py`, `pyengine/server.py`, `net/` | Окно, реестр объектов, исполнение скриптов, запуск сервера и клиента |
| Инфраструктура | `pyengine/memory_lib.py`, `pyengine/config.py`, `pyengine/scene.py`, `pyengine/prefabs.py`, `pyengine/collision.py`, `pyengine/caches.py`, `pyengine/console.py`, `pyengine/audio.py` | Разделяемая память, валидация сцен, префабы, коллизии, консоль, звук |
| Инструменты | `pyengine/editor/app.py`, `pyengine/editor/model.py`, `pyengine/debug_tools.py`, `tools/` | Визуальный редактор сцен, модель его документа, мини-консоль отладки, служебные скрипты |
| Сеть | `net/*` | Протокол, транспорт, сервер, клиент, предсказание и снапшоты |

Главная мысль: **одна и та же симуляция** исполняется в процессе
`scripter_runner`, а `render`, `Stream`, `GameServer` и `NetClient` только
готовят данные и читают результат.

---

## Потоки выполнения

### Одиночная игра (`solo`)

```text
Arcade Window (render.py)
  ├─ ввод → main_in_stream / input_cache
  ├─ tact_counter → engine_state.tick
  └─ отрисовка ← VisualCache

Stream (отдельный процесс)
  ├─ реестр объектов и scene1.json
  └─ команды → worker_queues

scripter_runner (процесс)
  └─ шагает скрипты на каждом тике → VisualCache
```

`render` публикует тик и ввод, `scripter_runner` считает мир, `Stream`
хранит реестр и регистрирует объекты. Рендер никогда не исполняет игровые
скрипты.

### Выделенный сервер

```text
GameServer (главный процесс)
  ├─ accept-loop, рукопожатие, INPUT
  └─ EngineWorld.step(tick)
         │ net_tick + ввод игроков
         ▼
scripter_runner (процесс)
  ├─ ServerSimulation: ввод по игрокам
  ├─ скрипты ровно один раз за тик
  ├─ VisualCache
  └─ executed_tick = tick
         │
         ▼
GameServer проверяет заявки и рассылает дельты снапшотов
```

### Клиент мультиплеера

```text
Arcade Window + Stream (после WELCOME)
  ├─ локальные скрипты и предсказание своего owner-слота и spawn_for-объектов
  ├─ NetClient.pump() → SnapshotState / corrections / events
  ├─ NetClient.send_input() → INPUT с заявкой
  └─ рендер: интерполяция удалённых + поправки CORRECTION
```

Клиентский `Stream` стартует только после рукопожатия: роль процесса и
`owner_render_id` должны быть известны до запуска скриптов.

---

## Модули движка

### `pyengine/api.py` — публичный API и объектная модель

**Зачем:** всё, что импортирует автор скрипта: `from pyengine import *`.

**Что внутри:**

- `Vector2` — простая пара координат с `+`, `-`, `*`.
- `Keyboard` и `Mouse` — чтение ввода из разделяемой памяти. Умеют
  переключаться на `InputSource`, поэтому один и тот же скрипт работает и в
  одиночной игре, и на сервере с сетевым вводом.
- `_Camera` — выбор цели камеры, `move_camera` / `moveto_camera` /
  `switch` / `scale_camera`; пишет позицию прямо в `VisualCache`.
- `GameObject` — объект сцены. Собирает `Visual`, `Transform`, `Identity`,
  `Trigger`, `Scripting`, умеет `register()`, `register_many()`, `remove()`,
  `render()`. Регистрация — это команда в `Stream` с ожиданием ответа: сервер
  выдаёт `object_id`, `render_id` и поколение слота.
- `create_object()` — создаёт объект из JSON-строки, `dict` или списка.
- `TriggerEvent` — событие `enter`/`exit` триггер-зоны с плоскими полями
  `trigger_*` и `object_*`.
- `ClientCommandEvent` — перехваченная сервером команда клиента: имя,
  payload, отправитель и время.
- `PlayerEvent` — вход/выход игрока на сервере: действие, имя, owner-слот,
  число игроков и признак `scene_reset`.
- `script` — базовый класс поведения: `start`, `update`, `fixed_update`,
  `stop`, обработчики мыши/клавиатуры, `on_trigger_enter`/`on_trigger_exit`,
  `on_client_command`/`dispatch_client_command`, `send_command`,
  `on_player_join`/`on_player_leave`/`dispatch_player_event`,
  `on_event`/`dispatch_event`, `find_object`,
  `create_object`, `get_pressed_keys`, `bind_input`,
  `dispatch_network_click`, `step`.
- `Component` — подкласс `script` для переиспользуемого поведения из
  `access/components`.
- `push_dependencies` / `pop_dependencies` / `current_dependencies` —
  контекст с кэшами и очередями, который наследуют создаваемые объекты.

**Важно:** `script.step()` вызывает не рендер, а `scripter_runner`. Один
экземпляр скрипта живёт в процессе симуляции и видит общие кэши.

### `pyengine/render.py` — окно Arcade и клиентская сторона сети

**Зачем:** показать мир и связать ввод, камеру, спрайты и сетевой клиент.

**Что внутри:**

- `Game(arcade.Window)` — главное окно:
  - `_render_queue()` разбирает команды `Stream` (добавить/удалить/обновить),
    `client_command` от клиентских скриптов и локальные `engine_event`;
  - `_apply_engine_event()` обрабатывает `audio.*`/`engine.*`, а остальные
    события отправляет в `Stream` командой `dispatch_event` — так они
    доходят до `on_event` скриптов;
  - `_read_camera_state()`, `_track_camera_target()` — камера;
  - `_interpolate_sprite_positions()` и `_position_from_history()` — плавное
    движение по истории тиков; экстраполяция включается только когда снапшот
    действительно пропущен;
  - `_hit_test()` и hit-grid — попадание мыши по спрайтам;
  - `_net_update()` — `pump()`, снапшоты, коррекции, отправка ввода;
    `_apply_net_corrections()` гасит поправку на экране и отправляет истинное
    состояние в `Stream` командой `net_correction`, чтобы предсказание
    продолжило с серверной позиции, а не копило сдвиг;
  - `on_draw()` — отрисовка спрайтов, оверлеев и коллизий;
  - отладочный режим (`--debug`): `_debug_toggle_free_camera()`,
    `_update_debug_camera()` и `_debug_toggle_console()` перехватывают ввод,
    `_debug_execute()` разбирает команды, а `_poll_debug_console()` читает
    ответы `Stream` из `console_out_stream`; `_draw_debug_overlay()` рисует
    журнал и строку ввода. Колесо над панелью консоли листает журнал, над
    сценой — меняет масштаб и при необходимости включает свободную камеру.
- `ManagedQueue` и наследники (`RenderInQueue`, `MainInQueue`,
  `ProccesInQueue` и т.д.) — тонкие обёртки над `multiprocessing.Queue`.
- `tact_counter()` — часы одиночной игры: публикует `tick` и `time`.
- `_connect_net_client()` — подключение с повторами и проверкой хэшей.
- `_start_host_server()` — запуск `server_main.py` подпроцессом для `--mode host`.
- `main()` — разбор аргументов и сборка процессов для `solo` / `join` / `host`;
  `--debug` включает встроенную консоль и свободную камеру, `--no-console`
  отключает внешний консольный поток, а `--ui`/`--ui-size` запускают отдельное
  окно UI-subset и завершают работу до создания `Manager`, сцены и сети.

**Ключевая деталь:** клиентский `Stream` создаётся **после** `WELCOME`, чтобы
не запустить чужие `replicate`-скрипты и знать свой `owner_render_id`.

### `pyengine/ui_subset.py` — строгая схема и layout UI-subset

**Зачем:** разобрать авторский HTML/CSS-подобный документ и получить дерево
элементов с вычисленными стилями и координатами, не завися от Arcade.

**Что внутри:**

- `UI_SUBSET_VERSION = 1` — версия контракта; `TAGS`, `CONTAINER_TAGS`,
  `TEXT_TAGS`, `VOID_TAGS`, `TAG_ATTRS` — полная схема тегов и атрибутов.
- `UISubsetError` — единая ошибка с файлом, строкой и колонкой.
- Парсер разметки: один корневой `<ui>`, обязательные закрывающие теги,
  самозакрывающиеся `input`/`img`, комментарии, проверка вложенности и текста.
- Парсер CSS: только простые селекторы (тег, `.class`, `#id`, составные,
  списки), специфичность как в CSS, без комбинаторов, псевдоклассов и
  at-правил.
- `PROPERTY_PARSERS`, `TAG_DEFAULTS`, `ComputedStyle` — допустимые свойства,
  значения, единицы и умолчания по тегам.
- `_Layout` — однострочный flex (`row`/`column`), `gap`, `flex-grow`,
  `justify-content`, `align-items`/`align-self`, padding/margin,
  `box-sizing: border-box`; без wrap, shrink, scroll и absolute.
- `load_document()` — чтение `.ui.html`, автоматического `.ui.css` и проверка
  `img`/`controller`; `layout_document()` пересчитывает геометрию.

**Важно:** модуль не импортирует Arcade. Измерение текста передаётся снаружи,
поэтому парсер, CSS и layout проверяются обычными unit-тестами.

### `pyengine/ui_runtime.py` — нативная отрисовка и Python-контроллеры

**Зачем:** показать `UIDocument` примитивами Arcade и связать его с Python
вместо JavaScript.

**Что внутри:**

- `UIViewport` — раскладка, отрисовка, hit-test, фокус и ввод. Методы
  `handle_mouse_press`/`handle_mouse_release`/`handle_mouse_motion`/
  `handle_mouse_scroll`/`handle_text`/`handle_key_press`/`handle_key_release`
  возвращают `bool`: `True` — событие потреблено UI.
- `UIView` — базовый класс контроллера: `on_mount`, `on_update`, `on_click`,
  `on_change`, `on_submit`, `on_focus`, `on_blur`; API `view` — `find`,
  `element`, `set_text`, `set_value`, `set_hidden`, `focus`, `blur`,
  `request_close`.
- Загрузка контроллера по явному `<ui controller="module:Class">`; файл
  `<module>.py` обязан лежать рядом с разметкой, класс — наследоваться от
  `UIView`.
- Нативная отрисовка: скруглённые прямоугольники и рамки, текст, поле ввода
  с кареткой и placeholder, изображения; `opacity` умножается вниз по дереву.
- `UIDemoWindow` и `run_ui()` — отдельное окно для `python render.py --ui ...`,
  включая `--smoke` и `--screenshot`; `Esc` без фокуса закрывает окно.
- `fallback_measure_text()` — детерминированное измерение без активного окна,
  чтобы `UIViewport` можно было тестировать headless.

**Ключевая деталь:** runtime получает события первым и возвращает `bool`;
автоматического монтирования UI в `Game` в v1 нет — это отдельное окно.

### `pyengine/stream.py` — реестр объектов и диспетчер команд

**Зачем:** единственный владелец реестра объектов и `render_id`.

**Что внутри:**

- Очередь команд: регистрация, удаление, `find_object`, `clear`, `scene`,
  `stats`, `camera_targets`, `net_objects`, `net_spawn`, `net_despawn`,
  `net_correction`, `trigger_tick`, `dispatch_event`.
- `net_correction`: серверная коррекция owner-объекта записывается прямо в
  `VisualCache`, поэтому следующий `fixed_update` скрипта читает уже
  исправленную позицию.
- Выдача `render_id` из free-list с поколениями (`generation`) — защита от
  команд старого объекта после переиспользования слота.
- Индексы идентичности (`class`/`name`/`type`) для быстрого поиска.
- Загрузка сцены (`__init_scene_objects`) и регистрация пачкой.
- Смена сцены на лету (`__scene_command`, `__begin_scene_switch`,
  `__clear_all_objects`, `__finalize_scene`): новый файл читается заранее,
  старые скрипты останавливаются и подтверждают остановку, затем удаляется
  реестр, триггеры и состояние рендерера. В `solo` и `server` команда
  выполняется напрямую; в `client` — только с флагом `remote` по `SCENE` от
  сервера. Вместе с `SCENE` приходит новый `owner_render_id`; после
  финализации `__broadcast_net_owner` отправляет его воркерам командой
  `set_net_owner`, потому что скриптовые процессы переживают смену сцены.
- `__add_script` и `__should_run_script` — фильтрация скриптов по роли
  процесса: `solo`, `server`, `client` (см. `net_role`).
- Реестр триггер-зон (`_triggers`, `_trigger_contacts`): после `trigger_tick`
  `__evaluate_triggers()` сравнивает зоны с визуальными объектами и рассылает
  `enter`/`exit` воркерам командой `trigger_events`.
- Публикация ввода: нажатые клавиши и события мыши кладутся в общую память.
- Уведомление `net_object_events` о новых сетевых объектах, чтобы сервер
  добавил их в снапшоты без опроса всего реестра.
- Запуск процессов `scripter_runner` (`__start_scripter_runners`).

### `pyengine/scripter_runner.py` — кооперативный исполнитель скриптов

**Зачем:** один процесс и один поток на всю симуляцию.

**Что внутри:**

- `_scripts`: `token -> (instance, complexity, path)`.
- `__loop()` — главный цикл; в сети крутится `__run_net_until_stopped`.
- `__run_once()` — один проход: разобрать команды, один раз прочитать
  `engine_state`, шагнуть все скрипты.
- `__step_scripts()` — у каждого скрипта вызвать `step(state)`; ошибка одного
  скрипта не роняет остальные.
- `__step_net()` — применить ввод игроков, выставить `time`/`tick`, сделать
  ровно один тик, раздать клики и записать `executed_tick`.
- `__request_trigger_evaluation()` — после прохода просит `Stream`
  пересчитать триггеры командой `trigger_tick`.
- `__dispatch_trigger_events()` — раздаёт `enter`/`exit` скриптам
  триггер-зоны и объекта, чьи `render_id` указаны в событии.
- `shutdown_all` — останавливает все скрипты и отвечает `scene_ready`, чтобы
  `Stream` безопасно удалил старую сцену.
- `__dispatch_network_clicks()` — клик доставляется всем подходящим объектам,
  а не только владельцу ввода.
- `__dispatch_client_command()` — команда клиента раздаётся всем серверным
  скриптам.
- `__handle_worker_message()` — `add_script`, `remove`, `shutdown`,
  `net_join`, `net_leave`, `set_net_owner`, `dispatch_event`,
  `player_event`, `client_command`; загрузка модуля и активация `start()`.
- `__dispatch_player_event()` — раздаёт `PlayerEvent` всем скриптам через
  `on_player_join`/`on_player_leave`.
- `__spawn_for()` / `__claim_owner()` — `self.Net.spawn_for`: создают объект,
  пишут владельца в `net_object_events`, обновляют
  `ServerSimulation.bindings`, чтобы новый скрипт получил ввод игрока, и
  запоминают объект в `_spawned_objects[client_id]`. Для
  `prediction=owner` в событие кладётся определение объекта (`spawn`), чтобы
  `EngineWorld` переслал его владельцу как `engine.net_spawn`.
- `__remove_spawned()` вызывается по `net_leave` и удаляет объекты игрока;
  `net_scene_reset` очищает трекинг без `remove()`, так как сцена уже пуста.

### `pyengine/server.py` — headless-сервер

**Зачем:** поднять авторитетный мир без окна Arcade.

**Что внутри:**

- `Runtime` — создаёт разделяемую память (`engine_state`, `VisualCache`,
  `IdCache`, кольца ввода), очереди, `executed_tick`, `net_object_events`;
  запускает `Stream` с `net_role="server"` и `scripter_runner`.
- `GameServer` + `EngineWorld` — сетевой цикл и мост к симуляции.
- `ServerConsole` — команды `players`, `netstat`, `kick`, `anticheat`,
  `scene status|reset|load`, добавление/остановка отладочных скриптов.
- `SceneController` — вне серверного цикла переключает сцену через `Stream`,
  пересчитывает сетевые роли и отдаёт результат в `GameServer.apply_scene`.
- `_wait_scene()` — ждёт, пока сцена зарегистрируется, и возвращает объекты
  с сетевыми ролями. Реестр `Stream` заполняется по объекту, а очередь уже
  отвечает на `stats`/`net_objects`, поэтому нужное число сетевых объектов
  сверяется с файлом сцены: иначе `owner_slots` остался бы пустым и игроки
  не получили бы слоты.
- `main()` — аргументы `scene`, `--host`, `--port`, `--max-players`,
  `--token`, `--anticheat`, `--no-console`.

### `client_main.py` — точка входа клиента

20 строк: вызывает `render.main(["--mode", "join", *sys.argv[1:]])`.
Вся логика клиента — в `pyengine/render.py` и `net/client.py`.

### `pyengine/config.py` — общие константы и раскладки памяти

**Зачем:** одно место для чисел, от которых зависят все процессы.

**Что внутри:**

- `SIMULATION_HZ = 100`, `FIXED_DT`, `SCRIPT_UPDATE_PERIOD`,
  `POSITION_INTERPOLATION_DELAY = 0.04`, `POSITION_HISTORY_SIZE`,
  `SNAPSHOT_ACTIVE_WINDOW`, `OBJECT_LIVENESS_PERIOD`.
- `resolve_project_path()` — пути сцен/скриптов/ресурсов относительно проекта.
- Описания структур: `MOUSE_MOTION_STRUCT`, `KEYBOARD_EVENT_STRUCT`,
  `ENGINE_STATE_STRUCT`; размеры сегментов и ёмкости колец.
- `pack_pressed_keys` / `unpack_pressed_keys` / `unpack_input_state` — ввод
  в фиксированных слотах shared memory.

### `pyengine/scene.py` — схема и валидация сцен

**Зачем:** не пускать в движок некорректный JSON.

**Что внутри:**

- `OBJECT_TYPE_RULES` — допустимые и обязательные компоненты для
  `static_object`, `dynamic_object`, `background_object`, `camera`, `manager`,
  `trigger_object`; устаревший массив `components` разрешён каждому типу.
- `custom_component_names()` — верхнеуровневые ключи, которые являются
  компонентами.
- `resolve_component_path()` — `access/components/<name>.py`.
- `validate_component_properties()` и `validate_object_data()` — проверки
  полей, чисел, строк и лишних компонентов.
- `validate_cache_string()` — ограничение длины строки под слот shared memory.

### `pyengine/prefabs.py` — JSON-шаблоны объектов

**Зачем:** не дублировать одинаковые объекты в каждой сцене.

**Что внутри:** `resolve_prefab()` раскрывает поле `prefab` и рекурсивно
сливает overrides экземпляра; `load_prefab()` читает шаблон без регистрации;
`collect_prefab_paths()` собирает все файлы префабов для хэша сцены.
Циклические ссылки отклоняются, относительные пути разрешаются от каталога
проекта.

### `pyengine/editor/model.py` — документ редактора

**Зачем:** держать загрузку, правки и сохранение сцены отдельно от окна.

**Что внутри:** `EditorDocument` — один открытый файл (сцена-массив или
префаб-объект). Он помнит исходное состояние, историю undo/redo, выделение и
кэш раскрытых префабов. `set_field()`/`clear_field()` пишут override или
убирают его, `set_position()` двигает объект, `add_object()`, `delete()`,
`duplicate()`, `create_prefab()` меняют список, `add_prefab_instance()`
добавляет в сцену экземпляр префаба с override позиции и имени, `validate()`
и `save()` проверяют и пишут JSON. `hit_test()`/`hit_test_box()` выбирают
объекты, `geometry()`/`bounds()` дают мировые вершины и габариты.
`polygon()` отдаёт локальный контур `transform` или `trigger` (для визуального
объекта без коллайдера — заготовку 32×32), `set_polygon()` заменяет его,
`set_polygon_vertex()`/`insert_polygon_vertex()`/`delete_polygon_vertex()`
меняют отдельные вершины. `set_polygon()` проверяет только структуру вершин и
не мешает промежуточным невыпуклым формам: редактор должен давать двигать
точки свободно. `polygon_problem()` возвращает текст ошибки для строки
состояния, а строгая проверка выпуклости остаётся в `validate()` перед
сохранением; `world_to_local()` переводит точку сцены в систему контура с
учётом позиции, поворота и масштаба.
`set_parent()`/`clear_parent()` задают и убирают родителя по имени,
`children()`/`descendants()` и `hierarchy_rows()` отдают дерево для панели
объектов, а `drag_indices()` — выделение вместе с потомками для совместного
перемещения.

Модуль не импортирует Arcade. Две ревизии разделены намеренно:
`revision` меняется при любой правке, `structural_revision` — только когда
объектов стало больше/меньше или изменился их порядок. Окно по первой
обновляет один объект, по второй пересобирает представление целиком.

`make_object()` собирает валидный объект любого встроенного типа,
`project_relative()` приводит путь к виду, пригодному для JSON сцены.
`scan_access_assets()` рекурсивно перечисляет скрипты и картинки в `access`,
а компонентами считает только файлы непосредственно из `access/components`;
`filter_assets()` фильтрует пути по всем словам запроса. `OBJECT_FORM_FIELDS`
задаёт набор полей конструктора для каждого типа, а
`make_object_from_form()` читает только их: значения, скрытые для выбранного
типа, не влияют на создание. `static_object` и `dynamic_object` при создании
получают `transform` 32×32 — иначе коллайдер нельзя было бы добавить из
редактора. Для префаба без `id` проверка подставляет
служебный identity — имя и класс такого шаблона задаёт экземпляр в сцене.
`component_defaults()`/`component_defaults_from_path()` разбирают тело класса
компонента через `ast` и возвращают простые литеральные атрибуты, не исполняя
пользовательский код. `format_component_value()`/`parse_component_value()`
переводят значение в текст поля и обратно, сохраняя тип (включая `да/нет` для
`bool`).
Библиотека ассетов описана отдельным набором функций:
`resolve_library_path()` не выпускает путь за каталог проекта,
`list_library_directory()` сортирует папки перед файлами и скрывает
`__pycache__`, а `library_kind()` определяет тип по расположению
(`components/*.py`, `scenes/*.json`, `prefabs/*.json`). `unique_path()` и
`default_library_name()` не дают перезаписать файл, `script_template()` и
`component_template()` создают шаблон с классом по имени файла,
`create_library_entry()` пишет стандартный файл, а `copy_library_entries()`
копирует перетащенные файлы и папки с уникальными именами.
`rename_library_entry()`, `duplicate_library_entry()` и
`delete_library_entry()` выполняют действия из меню плитки; корень проекта
и каталог `access` защищены от переименования и удаления.
`PanelLayout` хранит состояние боковых панелей: пристыкована ли панель,
к какому краю и в каком прямоугольнике она плавает. `viewport_rect()`
отдаёт область мира, `detach()`/`dock()`/`toggle_dock()` переключают режим,
`move_float()` двигает плавающую панель с прижатием к краям, а
`should_dock()` решает, пора ли вернуть её в док. Ширина док-панели живёт
в `width_of()`/`set_docked_width()`: `resize_edge_at()` находит край под
курсором, `edge_x()` отдаёт его координату, а `resize_to()` тянет край с
ограничением минимальной ширины и остатка области мира. `resize()` окна
заново ограничивает ширины, чтобы панели не выдавили сцену. Модель не знает
про Arcade, поэтому раскладка проверяется обычными тестами.

`set_components()` заменяет набор пользовательских компонентов верхнего
уровня, сохраняя свойства уже подключённых и не удаляя унаследованные из
префаба.
`component_names()`/`component_values()` отдают компоненты объекта и их
действующие параметры; `component_base_values()` — значения до overrides
экземпляра (класс плюс префаб). `has_component_property()` проверяет явную
запись параметра, `set_component_properties()` пишет только отличия от базы
одним шагом undo, а `clear_component_property()` убирает одно свойство.
`trigger_filters()`/`set_trigger_filter()` читают и пишут фильтр `activates`;
пустое значение удаляет ключ, потому что `validate_trigger` не принимает
пустые списки.

### `pyengine/debug_tools.py` — мини-консоль и запуск теста

**Зачем:** отделить буфер ввода и сборку команды запуска от Arcade, чтобы
проверять их обычными юнит-тестами.

**Что внутри:** `DebugConsole` хранит строку ввода, журнал `(вид, текст)`,
историю команд и прокрутку; `split_command()`/`parse_command()` разбирают
команды с кавычками, не ломая обратные слэши Windows; `build_debug_command()`
собирает `render.py --mode solo --scene … --debug --no-console`;
`format_response()` переводит ответы `Stream` (`scene`, `clear`, `stats`) в
строки журнала; `console_panel_rect()`/`point_in_rect()` дают общую геометрию
панели для отрисовки и попадания колеса мыши.

### `pyengine/editor/app.py` — визуальный редактор сцен и префабов

**Зачем:** редактировать JSON-сцены, не запуская игру.

**Что внутри:** `SceneEditor(arcade.Window)` рисует три области — список
объектов, мир и инспектор — и обрабатывает ввод. Спрайты пересобираются по
`structural_revision`, а при обычной правке двигается только нужный спрайт
(`_move_sprite`, `_refresh_index`). Выбор мышью сначала проверяет bbox
спрайта, затем геометрию модели (`_hit_test`), поэтому крупные текстуры
выбираются по видимой картинке. Выделение рисуется рамкой bbox и контуром
коллайдера. У единственного выделенного объекта поверх контура видны
оранжевые маркеры вершин (`_draw_contour_handles`); `_contour_vertex_at()` и
`_contour_edge_at()` ищут вершину и ребро под курсором. Перетаскивание вершины
(`_begin_vertex_drag`, `_drag_contour_vertex`) меняет локальный контур через
`world_to_local()`, `Ctrl+клик` по ребру вставляет вершину, `Alt+клик` по
вершине удаляет её. Невыпуклая форма при правке разрешена; `_status_message()`
показывает ошибку контура красным внизу, пока вершины не вернутся в выпуклый
порядок, а сохранение проверяет сцену по-прежнему строго.

Окно умеет: панораму/зум (СКМ или ПКМ — захват камеры, колесо — масштаб
вокруг курсора, но не во время захвата), рамку выделения, перетаскивание,
правку полей инспектора с буфером ввода, сброс override средним кликом,
создание и удаление объектов, дублирование, «Вынести в префаб», проверку
сцены, сохранение и открытие через файловый пикер, справку по `F1`.
Дочерние объекты задаются полем «Родитель» в инспекторе или перетаскиванием
строки списка на другую; панель рисует дерево с отступами, а перемещение,
удаление и дублирование учитывают всё поддерево.

**Панели** (`PanelLayout`, `_draw_panel`, `_panel_press`) можно таскать за
заголовок: при первом движении панель открепляется в плавающее окно внутри
редактора, а у своего края снова пристыковывается. Кнопка в заголовке
переключает док/плавание. Плавающая панель поднимается над остальными по
клику и расширяет `viewport_rect()` — сцена занимает освободившееся место.
Отдельные OS-окна не создаются: Arcade/pyglet рассчитаны на одно окно.

**Библиотека ассетов** (`_draw_asset_library`, `_library_press`,
`_open_library_context`, `_open_library_file_context`, `on_file_drop`)
занимает нижнюю полосу окна и резервирует место через
`PanelLayout.margin_bottom = STATUS_H + высота`.
Высота тянется за верхний край (`_library_resize`), плитки прокручиваются
колесом, хлебные крошки переходят по каталогам, двойной клик открывает папку
или загружает JSON-сцену/префаб через `EditorDocument.load()`.
ПКМ по плитке строит меню файла: открыть, переименовать, дублировать,
скопировать путь, показать в проводнике и удалить. ПКМ по пустому месту
строит меню стандартных файлов: скрипт, компонент, сцена, префаб и папка.
Создание идёт через `_prompt` и `create_library_entry()`, а
`on_file_drop()` принимает пути из проводника Windows и копирует их в
текущую папку библиотеки. Плитки префабов и сцен можно перетащить в
рабочую область (`_library_drag`): префаб добавляется в сцену через
`EditorDocument.add_prefab_instance()`, сцена открывается как документ.
Призрак плитки и подсказка рисуются в `_draw_library_drag_ghost()`.

**Выбор ассетов** (`_open_scripts_picker`, `_open_components_picker`,
`_open_sprite_gallery`, `_draw_asset_picker`, `_draw_gallery`) сканирует
`access` и показывает модальные окна поверх инспектора или конструктора.
Список скриптов и компонентов поддерживает поиск, прокрутку и мультивыбор;
галерея рисует предпросмотр текстур и подписывает относительный путь.
Выбор применяется через callback, поэтому одни и те же окна обслуживают и
инспектор, и конструктор. Пути остаются в формате сцены.

**Конструктор объекта** (`action_add_object`, `_draw_constructor`,
`_constructor_submit`) добавляет объект без префаба: выбор типа, имя, класс,
X/Y, слой, спрайт и скрипты. Набор полей зависит от типа
(`_constructor_fields`), `Tab` переключает поля, `Enter` создаёт объект в
конце сцены, проверяются уникальность имени и конечность чисел. Клик по полю
«Спрайт» открывает галерею, по «Скрипты» — поисковый список. Созданный
объект выделяется и открывается в инспекторе.

**Параметры компонентов** (`_open_component_form`, `_draw_component_form`,
`_component_form_submit`) — модальная форма поверх инспектора. Строки
`имя_компонента.параметр` строятся из `component_defaults()` и действующих
значений объекта; клик открывает форму, `Tab`/`↑`/`↓` переключают поля,
`Enter` сохраняет, `Esc` отменяет, `СКМ` по полю возвращает умолчание.
После добавления компонента через список форма открывается автоматически,
если у класса есть параметры. Сохранение идёт через
`set_component_properties()`, поэтому умолчания не попадают в JSON.

В инспекторе триггер-зоны есть строки «Активируется: класс/имя/тип/слой».
Значения вводятся через запятую, а пустая строка удаляет фильтр из
`trigger.activates`. Строки «Скрипты», «Спрайт» и «Компоненты» тоже
открывают окна выбора ассетов.

**Тест сцены** (`action_test`, `_save_and_test`, `_launch_test`) вызывается
кнопкой «Тест» или `F5`. Документ проверяется и сохраняется, затем
`build_debug_command()` запускает настоящий `render.py` подпроцессом. Для
новой сцены сначала запрашивается путь; префаб запустить нельзя. Редактор
опрашивает `Popen.poll()` в `on_update()` и показывает код завершения.

Служебные режимы: `--smoke` (один кадр), `--screenshot PATH` (кадр в PNG
внутри `arcade.run()`) и `--self-test` (синтетические клики и клавиши:
выбор, перетаскивание, undo, стрелки, вершины контура, правка имени, поиск и
применение скрипта и спрайта из `access`).

### `pyengine/triggers.py` — схема и геометрия триггер-зон

**Зачем:** отделить проверку `trigger` от сцены и сетевого слоя.

**Что внутри:** `validate_trigger()` (полигон, позиция, поворот, масштаб,
фильтр `activates`), `trigger_world_polygon()`, `filter_matches()` (AND между
полями, OR внутри списков), `convex_polygon_contains_point()` и
`TriggerTarget` — снимок объекта, попавшего под фильтр.

### `pyengine/collision.py` — геометрия коллизий

**Зачем:** проверять пересечения `Transform`-полигонов.

**Что внутри:** `validate_convex_polygon()`, `polygon_bounds()`,
`transform_polygon()` (локальные координаты → мировые с учётом позиции,
поворота и масштаба), `convex_polygons_overlap()` — SAT для выпуклых
многоугольников.

### `pyengine/caches.py` — общие подклассы кэшей

`VisualCache` и `IdCache` — наследники `ObjectCache` с фиксированными
раскладками полей. Вынесены сюда, чтобы `pyengine`, `render`, `stream` и
`scripter_runner` не дублировали определения.

### `pyengine/memory_lib.py` — разделяемая память

**Зачем:** быстрый обмен состоянием между процессами без `Manager` в горячем
пути.

**Что внутри:**

- `ValueCache` — одно значение в именованном сегменте `shared_memory`
  (число или строка), с блокировкой и кэшем формата.
- `ObjectCache` — массив записей фиксированной ёмкости:
  - раскладка полей через `struct`, сегменты и stripe-блокировки;
  - `get` / `set` / `get_many` / `set_many`;
  - быстрый путь `get_position` / `set_position` / `move_position`;
  - dirty-маска, очередь и кольцо изменений для инкрементального рендера;
  - `clear_changes`, `close`, `detach`.
- `FieldView` и `PositionView` — лёгкие представления одного поля/блока
  `x, y, tick`, чтобы не собирать словарь на каждый кадр.

### `pyengine/console.py` — консольные команды движка

**Зачем:** отладка без перезапуска.

**Что внутри:** `OverlaySettings` (какие оверлеи включены: `collision`,
`trigger`, `info`), парсер команд
`show`, `pshow`, `vshow`, `ishow`, `overlay`, `clear`, `scene`; `_stream_request()`
для запросов к `Stream`; `_clear_command()` — удаление объектов по
`class`/`name`/`layer`/`type`; `_scene_command()` — `scene status|reset|load`;
`console()` — цикл чтения команд. `_overlay_command()` принимает
необязательный `output`, поэтому та же логика работает и во внешнем цикле,
и в мини-консоли окна.

---

## Пакет `net`

### `net/__init__.py`

Маркер пакета. Намеренно не импортирует тяжёлые модули: тесты протокола не
должны тянуть Arcade.

### `net/config.py`

Сетевые константы: `PROTOCOL_VERSION`, порт/хост по умолчанию,
`TICK_RATE`, `SNAPSHOT_HZ = 20`, задержки ввода, `INTERP_DELAY_TICKS = 10`,
`MAX_COMMANDS_PER_SEC = 50`, допуски сверки заявок, таймауты,
`AnticheatPolicy` (`log` / `kick`).

### `net/protocol.py`

Бинарный протокол. Заголовок `!BBII` (тип, флаги, seq, tick), тело через
`struct`; JSON только в `EVENT` и `COMMAND`.

- `MessageType`: `HELLO`, `WELCOME`, `REJECT`, `INPUT`, `SNAPSHOT`,
  `CORRECTION`, `EVENT`, `COMMAND`, `RESYNC`, `PING`, `PONG`, `ACK`, `BYE`.
- `FrameFlags`, `RejectCode`, `CorrectionReason`, `ProtocolError`.
- `Hello` / `Welcome` / `Reject` — рукопожатие.
- `InputFrame` + `state_crc()` — ввод, клики и заявки на сверку.
- `SpawnRecord` / `StateRecord` / `Snapshot` — дельта-снапшоты.
- `CommandMessage` — C→S команда клиента (имя, payload, tick, seq).
- `Correction`, `EVENT`, `COMMAND`, `RESYNC`, `ACK`, `PING/PONG`.
- Пары `encode_*` / `decode_*` для каждого сообщения.

### `net/transport.py`

TCP с префиксом длины, неблокирующие сокеты.

- `TcpConnection` — буферы ввода/вывода, `send_payload`, `receive`, `flush`,
  лимиты `MAX_FRAME_BYTES` и `MAX_PENDING_BYTES`.
- `TcpListener` — слушающий сокет; `port=0` выбирает свободный порт.
- `ConnectionSet` — регистрация соединений в `selectors` с автоматическим
  `EVENT_WRITE`, когда есть что отправлять (или идёт TLS-рукопожатие).
- Исключения `TransportError`, `ConnectionClosed`, `FrameTooLarge`.

### `net/tls.py`

Опциональный TLS только на стандартном `ssl`; выключен, пока не передан
контекст.

- `create_server_context(cert, key)` — контекст сервера из PEM-файлов.
- `create_client_context(cafile, insecure=False)` — проверка цепочки и имени
  хоста; `insecure` отключает её для локальной отладки.
- `TlsError` — ошибка рукопожатия на клиенте.
- `generate_self_signed(...)` и `python -m net.tls --out cert.pem --key key.pem`
  — утилита для локального сертификата (только при запуске, runtime её не
  вызывает); для неё нужен пакет `cryptography`.
- `TcpListener(ssl_context=...)` оборачивает принятые сокеты, а рукопожатие
  продвигается неблокирующе в `TcpConnection.flush/receive`, поэтому сервер
  не зависает на медленном клиенте.

### `net/loopback.py`

Транспорт в памяти для тестов: задержка, джиттер, потери, лимиты. Позволяет
проверять предсказание и коррекции без сокетов.

### `net/clock.py`

- `ServerClock` — монотонный тик сервера из `perf_counter`; умеет переводить
  тик в секунды и обратно.
- `ClientClockSync` — оценка смещения часов по `PING/PONG` (t0…t3), сглаживание
  выборки и оценка серверного тика.

### `net/hashes.py`

CRC32 сцены и скриптов. При входе клиент и сервер сравнивают хэши, чтобы не
запустить разные миры.

### `net/keys.py`

`normalize_key()` (верхний регистр, без подчёркиваний), `pack_keys()` в
256-битную маску + список редких имён, `unpack_keys()` обратно. Горячий путь
ввода не передаёт строки на каждый тик.

### `net/directives.py`

Разбор `scripting.network` как объекта осей: `NetworkRole` (`authority`,
`replication`, `prediction`, `input`) с производными свойствами
`networked`, `replicated`, `owner`, `predict`, `takes_input`, `server_only`;
`parse_network_directives()`, `role_from_object()`. Один и тот же разбор на
клиенте и сервере; списки старого формата и `room` не поддерживаются.

### `net/input_queue.py`

Очередь кадров одного игрока. Кадры упорядочены по `seq`; опоздавшие и
повторные отбрасываются, при пропуске повторяется последний кадр (не дольше
`repeat_ticks`), клики не повторяются, переполнение вытесняет старое.

### `net/input_source.py`

`InputSnapshot` — состояние ввода на тике; `FrameInputSource` — источник для
одного игрока на сервере (`push`/`advance`); `snapshot_from_frame()` —
сборка снимка из кадра. Это точка подмены локального ввода сетевым.

### `net/simulation.py`

`ServerSimulation` живёт рядом со скриптами: хранит `FrameInputSource` по
`client_id`, связывает `client_id ↔ render_id`, применяет пачку ввода на
тике (`begin_tick`) и отдаёт клики (`take_clicks`).

### `net/state.py`

`ObjectState` — поля одного объекта; `SnapshotState` — плоский словарь
`render_id -> ObjectState`. `apply()` накладывает дельту, `build()` строит
дельту относительно базы; отсюда одинаковое состояние у сервера и клиента.

### `net/reconcile.py`

- `PredictionHistory` — кольцо предсказанных состояний владельца.
- `check_claim()` — сверка заявки клиента с серверной истиной с допусками по
  позиции и повороту.
- `CorrectionBuffer` — визуальные поправки: рендер плавно гасит смещение,
  симуляция его не видит.

### `net/script_api.py`

`ScriptNet` — то, что скрипт видит как `self.Net`:

- роль (`solo` / `client` / `server`), `player_id`, `owner_render_id`,
  `player_count`, `max_players`;
- `is_owner(obj)` — сравнение с owner-слотом клиента;
- `send_event(name, payload)` — широковещательный канал наружу.  На сервере
  событие уходит в `net_script_events`, на клиенте и в одиночной игре — в
  `render_in_stream` командой `engine_event`.
- `send_event_to(player_id, name, payload)` — адресное событие; на сервере
  добавляет в очередь поле `target`.
- `spawn_for(player_id, data)` — только сервер: создаёт объект на игрока,
  закрепляет его `render_id` через `net_object_events` и удаляет объект при
  выходе игрока (`net_leave`) или смене сцены. При `prediction=owner`
  владелец получает определение объекта и создаёт локальную копию с тем же
  `render_id` (`engine.net_spawn` / `engine.net_despawn`).
- `set_owner_render_id(...)` — обновление слота на месте после `SCENE`;
  объект общий для всех скриптов процесса, поэтому перезапуск не нужен.

### `pyengine/audio.py`

- `AudioManager` — рендерер: лениво импортирует Arcade, кэширует звуки,
  хранит активные плееры, музыку и мастер-громкость; ведёт слушателя
  (камеру) и пересчитывает громкость позиционных голосов при его движении,
  умеет включать/выключать затухание (`set_spatial`);
- `SoundSource` — позиционный источник: координаты, `min_distance`,
  `max_distance`, `rolloff`; считает `gain_to`/`pan_to` для слушателя и
  сериализуется в payload события;
- `ScriptAudio` — скриптовый `self.Audio`: переводит вызовы в события
  `audio.play` / `audio.music` / `audio.stop*` / `audio.spatial` и отправляет
  их через `ScriptNet`;
- `_resolve` понимает абсолютные пути, пути от корня проекта и логические
  имена (`"shot"`) с поиском в `access/resources/sounds` по расширениям
  `AUDIO_EXTENSIONS`;
- Демо-эффекты лежат в `access/resources/sounds/` и генерируются утилитой
  `python tools/gen_sounds.py` (только стандартная библиотека); их можно
  заменить любыми WAV/OGG/MP3/FLAC с теми же именами.

### `net/engine_world.py`

Мост `GameServer` → процесс симуляции:

- `on_join` / `on_leave` — выдача и освобождение owner-слота, команды
  `net_join`/`net_leave` и `player_event` для скриптов;
- `set_player_name` — имя игрока для `PlayerEvent`;
- `on_client_command` — пересылка команды клиента и метаданных в
  `worker_queue`;
- `apply_input` — отправка кадра в `worker_queue`;
- `step(tick)` — команда `net_tick` и ожидание `executed_tick`;
- `snapshot_state` / `object_state` — чтение авторитетного `VisualCache`;
- `poll_network_events` — динамически созданные объекты и владельцы из
  `spawn_for` (`owner_client_id`); для `prediction=owner` пересылает владельцу
  `engine.net_spawn`/`engine.net_despawn`, а `owned_by()` отдаёт все id клиента
  для сверки заявок;
- `poll_script_events` — события `self.Net.send_event` из процесса скриптов,
  которые `GameServer.broadcast_event` рассылает клиентам; событие с полем
  `target` уходит в `targeted_event_sink` (`send_event_to`);
- `set_replicated` — обновление набора реплицируемых `render_id`.

### `net/server.py`

Сам сервер.

- `ClientSession` — состояние подключения, очередь ввода, заявки, RTT,
  счётчики расхождений.
- `GameServer` — `start`, `poll`, `run_forever`, `_accept`, `_on_hello`,
  `_on_input`, `_on_command`, `_advance`, `_validate_claims`,
  `_send_correction`, `_broadcast_snapshot`, таймауты, `kick`,
  `broadcast_event`, `send_event_to`, `stats`. События скриптов проходят
  через общий лимит `MAX_SCRIPT_EVENTS_PER_SEC`; отброшенные считает
  `script_events_dropped`.
- `NullWorld` — заглушка мира для тестов и пустого сервера.

Сервер принимает только ввод, сам считает тик, сверяет заявки и рассылает
дельты снапшотов относительно подтверждённого клиентом тика.

### `net/client.py`

`NetClient` — транспортный слой без Arcade:

- `connect()` — TCP + `HELLO`, ожидание `WELCOME` или `REJECT`;
- `pump()` — неблокирующее чтение и разбор сообщений;
- `send_input()`, `send_command()`, `send_ack()`, `send_resync()`, `ping()`;
- `state` (`SnapshotState`), `corrections`, `events`, `clock_sync`;
- `drain_corrections()` / `drain_events()` для рендера;
- `close()`.

---

## Контент `access`

### `access/components/rotate_on_click.py`

Компонент: по `on_mouse_click` увеличивает `Visual.rotation` на `degrees`.
В демо-сцене висит на `tilt_trigger` и создаёт реплицируемых участников.

### `access/components/stress_mover.py`

Компонент стресс-сцены: двигает один спрайт по круговой орбите. Нужен для
режима «скрипт на каждый объект».

### `access/components/stress_scene.py`

Контроллер визуального бенчмарка: создаёт сетку спрайтов и либо двигает их
одним `fixed_update` (режим режиссёра), либо вешает `stress_mover` на каждый
объект (`per_object_scripts`).

### `access/scripts/camera.py`

Демо-управление камерой: WASD двигает цель, Q/E меняет масштаб, 1/2
переключает `alpha`/`beta`. Использует `get_pressed_keys()` — один снимок
ввода на тик.

### `access/scripts/net_player.py`

Детерминированный игрок для сетевого демо: одинаковый код на сервере и
клиенте, поэтому предсказание совпадает с авторитетной симуляцией.

### `access/scripts/net_prediction_*.py`

Демо предсказания `spawn_for` для сцены
`access/scenes/net_prediction_demo.json`:

* `net_prediction_player.py` — движение владельца и команда `shoot`
  (в одиночной игре создаёт снаряд локально);
* `net_prediction_manager.py` — серверный менеджер: по команде клиента
  вызывает `self.Net.spawn_for` с `prediction=owner` и держит кулдаун;
* `net_prediction_projectile.py` — детерминированный полёт снаряда,
  `LEFT`/`RIGHT` подкручивают его в полёте, время жизни ограничено;
* `net_prediction_bullet.py` — общий builder описания снаряда: сервер и
  клиент должны создать одинаковый объект с серверным `render_id`.

### `access/scripts/test.py`

Демо-«бегунок»: меняет `y` при старте, ходит влево-вправо, меняет `alpha` по
синусу и реагирует на `tilt_trigger`. В `scene1.json` помечен как
`replicate`.

### `access/ui/`

Демо UI-subset:

- `demo.ui.html` — разметка панели счётчика: `div`, `span`, `button`,
  `input`, `img`;
- `demo.ui.css` — стили демо, автоматически подхватываются рядом с разметкой;
- `demo.py` — контроллер `CounterView`: кнопки, поле ввода, `on_mount`,
  `on_click`, `on_change`, `on_submit`.

Запуск: `python render.py --ui access/ui/demo.ui.html`. Полный контракт —
[docs/UI_SUBSET.md](UI_SUBSET.md).

---

## Тесты

### `tests/test_engine.py`

Большой unit-набор ядра: кэши, `Vector2`, пути, ввод, камера, коллизии,
валидация сцен и триггеров, регистрация и жизненный цикл `render_id`,
команды `Stream`, интерполяция, роли скриптов, `enter`/`exit`, сетевой путь
рендера.

### `tests/test_script_net.py`

`ScriptNet`, `ScriptAudio`, `AudioManager`, `poll_script_events` и разбор
событий рендерером: роли, владение, маршрутизация событий, ошибки
транспорта и звуковые команды. Здесь же `PredictionDemoScriptTests`:
сцена-демо `spawn_for`, builder снаряда, движение/удаление и кулдаун
серверного менеджера.

### `tests/test_net.py`

Тесты сети: клавиши, протокол, `SnapshotState`, TCP-транспорт, loopback,
часы, очередь ввода, reconcile, оси `scripting.network`, `FrameInputSource`,
`ServerSimulation`, `EngineWorld`, интеграция с `GameServer`, лимит игроков.

### `tests/test_debug_tools.py`

18 тестов мини-консоли и запуска: разбор команд с кавычками, буфер с
ограничением строк, история и её навигация, прокрутка, очистка, сборка
`build_debug_command()` с `--debug`/`--no-console`, форматирование ответов
`scene`/`clear`/`stats`.

### `tests/test_editor.py`

76 тестов модели редактора: загрузка сцен и префабов, подписи объектов,
перемещение, override и его сброс, undo/redo, удаление и дублирование,
создание объектов всех типов, точный набор компонентов `make_object`,
поля формы конструктора и игнорирование скрытых значений, выбор по точке и
рамкой, геометрия триггеров, свободная правка контура коллизии (создание
`transform`, предупреждение о невыпуклой форме, добавление и удаление
вершин, пересчёт мировых координат), запись и очистка фильтра `activates`,
сканирование и фильтрация ассетов `access`, библиотека ассетов (типы
файлов, сортировка, уникальные имена, шаблоны, копирование и защита от
выхода за каталог проекта), добавление и удаление компонентов объекта,
вынос объекта в префаб, проверка префаба без `id`, сохранение и
round-trip JSON.

### `tests/test_ui_subset.py`

53 теста и 21 subtest UI-subset: разметка и ошибки вложенности, `id`/`class`,
`controller`, CSS-селекторы и специфичность, свойства/единицы/цвета,
умолчания тегов, flex-layout и проценты, `display: none`, изображения,
`maxlength`, загрузка документа и контроллера, события `UIViewport`
(`click`, `change`, `submit`, `focus`/`blur`, Tab), API `set_text`/
`set_value`/`set_hidden`. Тесты не создают окно Arcade.

### `tests/stress_test.py`

Отдельный раннер (не `unittest`): сценарии `cache`, `contention`,
`collision`, `render`, `registration`, `batch`, `scripts`, `motion`.
Пишет JSON-отчёт и проверяет пороги.

### `tests/fixtures/`

- `motion_component.py` — объект для живого сценария движения;
- `stress_component.py` — нагрузка на CPU и кэш;
- `stress_scene.py`-подобные сцены лежат в `access/scenes`.

---

## Быстрые ориентиры

| Задача | Куда смотреть |
| --- | --- |
| Добавить метод в API скрипта | `pyengine/api.py`, класс `script` |
| Изменить движение демо-объекта | `access/scripts/test.py`, `net_player.py` |
| Добавить компонент | `access/components/`, затем ключ в JSON-сцене |
| Поменять тик/задержки | `pyengine/config.py`, `net/config.py` |
| Разобраться с регистрацией и `render_id` | `pyengine/stream.py` + `GameObject.register()` |
| Изменить формат сцены | `pyengine/scene.py` (`OBJECT_TYPE_RULES`) |
| Отредактировать сцену визуально | `pyengine/editor/app.py`, логика — `pyengine/editor/model.py` |
| Запустить сцену из редактора на тест | `pyengine/editor/app.py` (`action_test`), `pyengine/debug_tools.py` (`build_debug_command`) |
| Дополнить мини-консоль движка | `pyengine/render.py` (`_debug_execute`), `pyengine/debug_tools.py` |
| Ускорить обмен между процессами | `pyengine/memory_lib.py` |
| Изменить сетевой протокол | `net/protocol.py`, затем `net/server.py` / `net/client.py` |
| Починить «дёргание» удалённых объектов | `pyengine/render.py` (`_position_from_history`, `_interpolate_sprite_positions`), `net/config.py` |
| Понять предсказание и коррекции | `net/reconcile.py`, `pyengine/render.py` (`_apply_net_corrections`) |
| Добавить серверную команду | `pyengine/server.py` (`ServerConsole`) |
| Изменить тег, атрибут или CSS-свойство UI | `pyengine/ui_subset.py`, `pyengine/ui_runtime.py`, `docs/UI_SUBSET.md` |
| Поменять окно/запуск UI | `pyengine/render.py` (`--ui`), `pyengine/ui_runtime.py` (`run_ui`, `UIDemoWindow`) |
| Понять раскладку UI | `pyengine/ui_subset.py` (`_Layout`), `pyengine/ui_runtime.py` (`UIViewport.layout`) |

---

## Карта зависимостей

```text
render.py ───────► pyengine/render.py ───────► pyengine/api.py ───────► pyengine/memory_lib.py
    │                  │                          │
    │                  └──► pyengine/scene.py     │
    ├──► pyengine/stream.py ─────────► pyengine/caches.py ──────┘
    │       │
    │       └──► pyengine/scripter_runner.py ───► net/simulation.py
    │                                      │
    └──► net/client.py ───► net/state.py   │
             │             net/reconcile.py│
             └──► net/protocol.py ◄────────┘
                        ▲
server_main.py ───► pyengine/server.py ───► net/server.py ───► net/engine_world.py
       │                  │                  │
       │                  └──► pyengine/stream.py
       │                                     └──► net/transport.py
       └──► pyengine/render.py (host-режим)

render.py ───► pyengine/render.py ───► pyengine/ui_runtime.py ───► pyengine/ui_subset.py
    (--ui)          │
                    └──► pyengine-контроллер пользователя (UIView)

pyengine/config.py и pyengine/scene.py — общие листья: их импортируют почти все модули.
```

Стрелки означают «использует». Циклов между слоями нет: сеть не импортирует
Arcade, а `pyengine/api.py` не знает про `GameServer`.
