import importlib.util
import queue
import sys
import time
import traceback

from .caches import IdCache, VisualCache
from .config import (
    ENGINE_STATE_LOOP_FIELDS,
    FIXED_DT,
    PROJECT_DIR,
    SCRIPT_UPDATE_PERIOD,
    resolve_project_path,
)
from .memory_lib import FieldView, ObjectCache
from net.script_api import ScriptNet
from net.simulation import ServerSimulation
from .api import create_object


class scripter_runner:
    """Один процесс, который кооперативно выполняет все скрипты.

    Раньше каждый скрипт получал собственный поток внутри воркера.  Теперь
    экземпляры скриптов живут в общем списке, а цикл по очереди вызывает
    ``step()`` у каждого.  Это убирает thread-per-script и оставляет ровно
    один поток симуляции на процесс.
    """

    def print(self, *args, **kwargs):
        try:
            now = self.core_time.get()
        except Exception:
            now = 0.0
        prefix = f"[CORE {self.id:02d} : {now:.4f}]"
        kwargs.setdefault("flush", True)
        print(prefix, *args, **kwargs)

    def _release_status(self, complexity):
        if complexity <= 0:
            return
        try:
            with self.lock:
                current = self.proccess_status_info[self.id]
                self.proccess_status_info[self.id] = max(0, current - complexity)
        except (EOFError, BrokenPipeError, OSError):
            return

    def __init__(
        self,
        engine_state,
        motion_cache,
        keyboard_ring,
        id,
        render_in_stream,
        change_in_stream,
        main_in_stream,
        main_out_stream,
        objects_cache,
        worker_queue,
        worker_ready,
        lock,
        proccess_status_info,
        visual_cache,
        id_cache,
        object_lock,
        camera_state,
        find_object_via_stream=False,
        net_executed_tick=None,
        net_script_events=None,
        net_role="solo",
        net_player_id=None,
        net_owner_render_id=0,
        net_max_players=0,
        net_object_events=None,
    ):
        self.engine_state = ObjectCache(*engine_state)
        self.core_time = FieldView(self.engine_state, "time")
        self.motion_cache = (
            ObjectCache(*motion_cache) if motion_cache is not None else None
        )
        self.keyboard_ring = (
            ObjectCache(*keyboard_ring) if keyboard_ring is not None else None
        )
        self.id = id
        self._script_modules = {}
        self._scripts = {}
        self._next_script_id = 0
        if str(PROJECT_DIR) not in sys.path:
            sys.path.insert(0, str(PROJECT_DIR))
        self.render_in_stream = render_in_stream
        self.change_in_stream = change_in_stream
        self.main_in_stream = main_in_stream
        self.main_out_stream = main_out_stream
        self.objects_cache = objects_cache
        self.worker_queue = worker_queue
        self.worker_ready = worker_ready
        self.proccess_status_info = proccess_status_info
        self.lock = lock
        self.visual_cache = visual_cache
        self.id_cache = id_cache
        self.object_lock = object_lock
        self.camera_state = camera_state
        self.find_object_via_stream = bool(find_object_via_stream)
        # Сетевой режим включается командой net_start: тиком управляет сервер,
        # а ввод приходит кадрами из GameServer.
        self.net: ServerSimulation | None = None
        self.net_executed_tick = net_executed_tick
        # Очередь серверных событий скриптов.  В производственном режиме её
        # читает EngineWorld и рассылает клиентам через GameServer; в тестах
        # она может отсутствовать.
        self.net_script_events = net_script_events
        # Очередь сетевых объектов: Stream сообщает о регистрации, а
        # ``spawn_for`` — о владельце динамического объекта.  Обе стороны
        # пишут в одну очередь, читает её ``EngineWorld`` на сервере.
        self.net_object_events = net_object_events
        self.net_role = str(net_role or "solo").lower()
        self.net_player_id = (
            None if net_player_id is None else int(net_player_id)
        )
        self.net_owner_render_id = int(net_owner_render_id or 0)
        self.net_max_players = int(net_max_players or 0)
        self.script_net = self.__build_script_net()

        self.worker_ready[id] = True
        try:
            self.__loop()
        finally:
            self.__shutdown_all()
            try:
                self.worker_ready[id] = False
            except (EOFError, BrokenPipeError, OSError):
                pass
            self.engine_state.detach()
            if self.motion_cache is not None:
                self.motion_cache.detach()
            if self.keyboard_ring is not None:
                self.keyboard_ring.detach()
            for attribute in (
                "_spawn_visual_cache_ref",
                "_spawn_id_cache_ref",
            ):
                cache = self.__dict__.pop(attribute, None)
                detach = getattr(cache, "detach", None)
                if detach is None:
                    continue
                try:
                    detach()
                except Exception:
                    pass

    def __build_script_net(self):
        """Собирает ``self.Net`` под роль текущего процесса."""

        role = getattr(self, "net_role", "solo")

        if role == "server":
            def send(name, payload):
                target = getattr(self, "net_script_events", None)
                if target is None:
                    return
                try:
                    target.put({"name": name, "payload": dict(payload)})
                except (EOFError, BrokenPipeError, OSError, ValueError):
                    pass

            def send_to(player_id, name, payload):
                target = getattr(self, "net_script_events", None)
                if target is None:
                    return False
                try:
                    client_id = int(player_id)
                except (TypeError, ValueError):
                    return False
                simulation = getattr(self, "net", None)
                if simulation is not None and client_id not in simulation.sources:
                    return False
                try:
                    target.put({
                        "name": name,
                        "payload": dict(payload),
                        "target": client_id,
                    })
                except (EOFError, BrokenPipeError, OSError, ValueError):
                    return False
                return True

            def connected_players():
                simulation = getattr(self, "net", None)
                if simulation is None:
                    return 0
                return len(simulation.sources)

            return ScriptNet(
                role="server",
                player_count_provider=connected_players,
                max_players=getattr(self, "net_max_players", 0) or None,
                send=send,
                send_to=send_to,
                spawn=self.__spawn_for,
            )

        def send_local(name, payload):
            target = getattr(self, "render_in_stream", None)
            if target is None:
                return
            try:
                target.put({
                    "command": "engine_event",
                    "name": name,
                    "payload": dict(payload),
                })
            except (EOFError, BrokenPipeError, OSError, ValueError):
                pass

        return ScriptNet(
            role=role,
            player_id=getattr(self, "net_player_id", None),
            owner_render_id=getattr(self, "net_owner_render_id", 0),
            max_players=getattr(self, "net_max_players", 0) or None,
            send=send_local,
        )

    # -- динамический спавн ----------------------------------------------

    def __spawn_dependencies(self):
        """Зависимости ``create_object`` для объекта, созданного из скрипта.

        Скриптовый процесс уже держит общие кэши, поэтому дополнительные
        вложения не нужны.  Кэши берутся из тех же полей, что получает
        ``script`` в ``__start_script``.
        """

        tick_cache = None
        try:
            tick_cache = FieldView(self.engine_state, "tick")
        except Exception:
            tick_cache = None
        return {
            "render_in_stream": self.render_in_stream,
            "main_in_stream": self.main_in_stream,
            "main_out_stream": self.main_out_stream,
            "objects_cache": self.objects_cache,
            "lock": self.object_lock,
            "visual_cache": self.__spawn_visual_cache(),
            "id_cache": self.__spawn_id_cache(),
            "tick_cache": tick_cache,
        }

    def __spawn_visual_cache(self):
        cache = getattr(self, "_spawn_visual_cache_ref", None)
        if cache is None:
            cache = VisualCache(*self.visual_cache)
            self._spawn_visual_cache_ref = cache
        return cache

    def __spawn_id_cache(self):
        cache = getattr(self, "_spawn_id_cache_ref", None)
        if cache is None:
            cache = IdCache(*self.id_cache)
            self._spawn_id_cache_ref = cache
        return cache

    def __spawn_for(self, player_id, data):
        """Создаёт объект и закрепляет его за игроком (только сервер)."""

        client_id = int(player_id)
        if client_id <= 0:
            raise ValueError("player_id должен быть положительным")
        created = create_object(data, deps=self.__spawn_dependencies())
        objects = created if isinstance(created, list) else [created]
        for item in objects:
            render_id = getattr(item, "_render_id", None)
            if render_id:
                self.__claim_owner(
                    int(render_id),
                    client_id,
                    spawn=self.__prediction_payload(item),
                )
        self.__track_spawned(client_id, objects)
        return created

    @staticmethod
    def __prediction_payload(item):
        """Определение объекта для локального предсказания владельцем.

        Клиент создаёт ту же сцену и знает серверные скрипты, поэтому для
        ``prediction=owner`` ему достаточно передать описание объекта и
        выданный сервером ``render_id``.  Для остальных объектов возвращается
        ``None``: их состояние клиент получает снапшотами.
        """

        dict_data = getattr(item, "dict_data", None)
        if not isinstance(dict_data, dict):
            return None
        scripting = dict_data.get("scripting")
        network = (
            scripting.get("network")
            if isinstance(scripting, dict) else None
        )
        if not isinstance(network, dict):
            return None
        from net.directives import parse_network_directives

        try:
            role = parse_network_directives(network)
        except (TypeError, ValueError):
            return None
        if not role.predict:
            return None
        # ``_id`` нельзя класть в описание объекта: это поле движка, и
        # ``validate_object_data`` отвергнет его.  Передаём ключ отдельно —
        # клиент присвоит его объекту до регистрации.
        return {
            "data": dict(dict_data),
            "object_key": getattr(item, "_id", None),
        }

    def __track_spawned(self, client_id, objects):
        """Запоминает объекты игрока, чтобы удалить их при выходе.

        Для настоящего ``GameObject`` хранится только команда удаления
        ``(очередь, сообщение)``: трекинг не должен держать объект живым,
        если скрипт уже убрал его из сцены сам.
        """

        tracked = getattr(self, "_spawned_objects", None)
        if tracked is None:
            tracked = {}
            self._spawned_objects = tracked
        refs = []
        for item in objects:
            stream = getattr(item, "_main_in_stream", None)
            object_id = getattr(item, "_id", None)
            if stream is not None and object_id is not None:
                refs.append((stream, {
                    "command": "remove",
                    "id": object_id,
                    "generation": getattr(item, "_generation", None),
                }))
            else:
                # Тестовые/внешние объекты умеют удаляться сами.
                refs.append(item)
        tracked.setdefault(int(client_id), []).extend(refs)

    def __remove_spawned(self, client_id):
        """Удаляет объекты, созданные через ``spawn_for`` для игрока."""

        tracked = getattr(self, "_spawned_objects", None)
        if not tracked:
            return
        for item in tracked.pop(int(client_id), ()):
            try:
                if isinstance(item, tuple):
                    stream, message = item
                    stream.put(dict(message))
                    continue
                remove = getattr(item, "remove", None)
                if remove is not None:
                    remove()
            except Exception:
                traceback.print_exc()

    def __bind_owner(self, render_id, client_id):
        """Записывает владельца в симуляцию и переносит ввод на скрипты."""

        render_id = int(render_id)
        client_id = int(client_id)
        simulation = getattr(self, "net", None)
        if simulation is None:
            return
        simulation.bindings[render_id] = client_id
        source = simulation.sources.get(client_id)
        if source is None:
            return
        for instance, _complexity, _path in list(
            getattr(self, "_scripts", {}).values()
        ):
            game_object = getattr(instance, "GameObject", None)
            if getattr(game_object, "_render_id", 0) == render_id:
                instance.bind_input(source)

    def __claim_owner(self, render_id, client_id, spawn=None):
        """Привязывает динамический объект к игроку.

        Локально обновляется ``ServerSimulation``: новый скрипт при старте
        получит ``InputSource`` игрока.  Серверу через ``net_object_events``
        сообщается владелец, чтобы заявки на позицию этого ``render_id``
        проходили проверку прав.  Для ``prediction=owner`` вместе с заявкой
        едет определение объекта: ``EngineWorld`` перешлёт его владельцу, и
        клиент создаст локальную копию с тем же ``render_id``.
        """

        render_id = int(render_id)
        client_id = int(client_id)
        simulation = getattr(self, "net", None)
        if simulation is not None:
            self.__bind_owner(render_id, client_id)
        else:
            # Скрипт мог создать объект ещё до ``net_start``.  Запоминаем
            # владельца и применим привязку, когда симуляция появится.
            pending = getattr(self, "_pending_owner_claims", None)
            if pending is None:
                pending = {}
                self._pending_owner_claims = pending
            pending[render_id] = client_id
        events = getattr(self, "net_object_events", None)
        if events is not None:
            event = {
                "render_id": render_id,
                "owner_client_id": client_id,
                "has_visual": False,
            }
            if spawn is not None:
                event["spawn"] = dict(spawn)
            try:
                events.put(event)
            except (EOFError, BrokenPipeError, OSError, ValueError):
                pass

    def __loop(self):
        while True:
            if self.net is None:
                if not self.__run_timed_until_net():
                    return
            if not self.__run_net_until_stopped():
                return

    def __run_timed_until_net(self) -> bool:
        """100 Гц по дедлайну, пока не включат серверный режим."""

        # Планировщик держит 100 Гц по дедлайну, а не «работа + sleep».
        # Иначе время прохода прибавлялось к периоду, и при 500 скриптах
        # сцена автоматически замедлялась вдвое даже без нехватки CPU.
        period = SCRIPT_UPDATE_PERIOD
        next_deadline = time.perf_counter()
        while self.net is None:
            next_deadline += period
            try:
                self.__run_once()
            except (EOFError, BrokenPipeError, OSError):
                # Manager или общая очередь уже закрыты: штатное завершение.
                return False
            now = time.perf_counter()
            delay = next_deadline - now
            if delay > 0:
                time.sleep(delay)
            elif delay < -period:
                # Проход дольше периода: не копим задолженность, иначе
                # планировщик будет постоянно догонять сам себя.
                next_deadline = now
        return True

    def __run_net_until_stopped(self) -> bool:
        """Серверный режим: проход только по команде ``net_tick``.

        Очередь блокирующая: тик обрабатывается сразу после прихода, без
        опроса и без лишней задержки.  Если сервер прислал несколько тиков
        подряд, выполняются только последний (пропущенные тики не
        моделируются дважды), но ввод из всех кадров сохраняется.
        """

        while self.net is not None:
            latest = None
            inputs: list[tuple[int, bytes]] = []
            while True:
                try:
                    data = self.worker_queue.get_nowait()
                except queue.Empty:
                    break
                except (EOFError, BrokenPipeError, OSError):
                    return False
                if data is None or not isinstance(data, dict):
                    continue
                if data.get("proc_id") != self.id:
                    continue
                if data.get("command") == "net_tick":
                    latest = data
                    inputs.extend(data.get("inputs") or ())
                else:
                    self.__handle_worker_message(data)

            if latest is not None:
                self.__step_net(latest, inputs)
                continue

            try:
                data = self.worker_queue.get(timeout=0.5)
            except queue.Empty:
                continue
            except (EOFError, BrokenPipeError, OSError):
                return False
            if data is None or not isinstance(data, dict):
                continue
            if data.get("proc_id") != self.id:
                continue
            if data.get("command") == "net_tick":
                self.__step_net(data, list(data.get("inputs") or ()))
            else:
                self.__handle_worker_message(data)
        return True

    def __run_once(self):
        """Один проход: принять команды и шагнуть каждый живой скрипт.

        Часы, tick и счётчики ввода читаются один раз на весь проход. Все
        скрипты видят одинаковый снимок состояния и один и тот же tick, а не
        шесть полей shared memory на каждый скрипт.

        Ошибка одного скрипта отправляет в ``shutdown()`` только его: общий
        поток симуляции и остальные скрипты продолжают работу.
        """

        self.__drain_commands()
        engine_state = getattr(self, "engine_state", None)
        state = (
            engine_state.get_many_lockless(0, ENGINE_STATE_LOOP_FIELDS)
            if engine_state is not None else None
        )
        self.__step_scripts(state)
        self.__request_trigger_evaluation(
            state.get("tick") if isinstance(state, dict) else None
        )

    def __step_scripts(self, state):
        for token, entry in list(self._scripts.items()):
            instance = entry[0]
            try:
                # Тестовые раннеры могут собирать объект без engine_state
                # и использовать скрипты со старым step() без аргументов.
                alive = (
                    instance.step(state) if state is not None
                    else instance.step()
                )
            except (EOFError, BrokenPipeError, OSError):
                raise
            except Exception:
                traceback.print_exc()
                alive = False
            if not alive:
                self.__stop_script(token)

    def __step_net(self, data, inputs):
        """Применяет ввод и делает ровно один серверный тик."""

        tick = int(data.get("tick", 0))
        if tick <= self.net.tick:
            return
        for client_id, payload in inputs:
            self.net.push(int(client_id), payload)
        self.engine_state.set_many(0, {
            "time": tick * FIXED_DT,
            "tick": tick,
        })
        self.net.begin_tick(tick)
        state = self.engine_state.get_many_lockless(
            0, ENGINE_STATE_LOOP_FIELDS
        )
        self.__step_scripts(state)
        # Клик доставляем после step(): к этому моменту скрипты уже
        # активированы (start выполнен), а объект, созданный обработчиком,
        # успевает зарегистрироваться до подтверждения тика.
        self.__dispatch_network_clicks()
        self.__request_trigger_evaluation(tick)
        if self.net_executed_tick is not None:
            self.net_executed_tick.value = tick

    def __dispatch_network_clicks(self):
        """Раздаёт клики всем объектам, а не только владельцу ввода.

        Компонент может быть прикреплён к реплицируемому объекту без
        ``owner``; такой объект не получает канал ввода игрока, но клик по
        нему обязан сработать на сервере один раз для любого клиента.
        """

        if self.net is None:
            return
        clicks = self.net.take_clicks()
        if not clicks:
            return
        for instance, _complexity, _path in list(self._scripts.values()):
            dispatch = getattr(instance, "dispatch_network_click", None)
            if dispatch is None:
                continue
            for _client_id, snapshot, render_id, button in clicks:
                dispatch(snapshot, render_id, button)

    def __request_trigger_evaluation(self, tick):
        """Просит Stream пересчитать триггеры после тика.

        События вернутся командой ``trigger_events`` и будут разосланы
        скриптам триггер-зоны и скриптам объекта, который пересёк зону.
        """

        stream = getattr(self, "main_in_stream", None)
        if stream is None:
            return
        try:
            stream.put({
                "command": "trigger_tick",
                "tick": None if tick is None else int(tick),
            })
        except (EOFError, BrokenPipeError, OSError, ValueError):
            pass

    def __dispatch_client_command(self, data):
        """Раздаёт команду клиента всем серверным скриптам.

        Фильтр по ``render_id`` здесь не нужен: команда адресована серверу, а
        не объекту.  Скрипт сам решает, интересна ли ему команда, по её имени
        и данным.
        """

        if not isinstance(data, dict):
            return
        for instance, _complexity, _path in list(
            getattr(self, "_scripts", {}).values()
        ):
            dispatch = getattr(instance, "dispatch_client_command", None)
            if dispatch is None:
                continue
            try:
                dispatch(data)
            except Exception:
                traceback.print_exc()

    def __dispatch_event(self, data):
        """Раздаёт прикладное событие всем скриптам процесса.

        Событие адресовано не объекту, а сцене: имя и payload разбирает сам
        скрипт.  Ошибка одного обработчика не должна мешать остальным, поэтому
        каждый вызов изолирован так же, как шаг скрипта.
        """

        if not isinstance(data, dict):
            return
        name = data.get("name")
        if not isinstance(name, str) or not name:
            return
        payload = data.get("payload")
        if not isinstance(payload, dict):
            payload = {} if payload is None else {"value": payload}
        for instance, _complexity, _path in list(
            getattr(self, "_scripts", {}).values()
        ):
            dispatch = getattr(instance, "dispatch_event", None)
            if dispatch is None:
                continue
            try:
                dispatch(name, payload)
            except Exception:
                traceback.print_exc()

    def __dispatch_player_event(self, data):
        """Раздаёт событие входа/выхода игрока всем серверным скриптам."""

        if not isinstance(data, dict):
            return
        action = data.get("action")
        if action not in ("join", "leave"):
            return
        for instance, _complexity, _path in list(
            getattr(self, "_scripts", {}).values()
        ):
            dispatch = getattr(instance, "dispatch_player_event", None)
            if dispatch is None:
                continue
            try:
                dispatch(data)
            except Exception:
                traceback.print_exc()

    def __dispatch_trigger_events(self, events):
        if not events:
            return
        scripts = list(getattr(self, "_scripts", {}).values())
        if not scripts:
            return
        for data in events:
            if not isinstance(data, dict):
                continue
            render_ids = set()
            for part in (data.get("trigger"), data.get("object")):
                if not isinstance(part, dict):
                    continue
                try:
                    render_id = int(part.get("render_id") or 0)
                except (TypeError, ValueError):
                    continue
                if render_id:
                    render_ids.add(render_id)
            if not render_ids:
                continue
            for instance, _complexity, _path in scripts:
                game_object = getattr(instance, "GameObject", None)
                if getattr(game_object, "_render_id", 0) not in render_ids:
                    continue
                dispatch = getattr(instance, "dispatch_trigger_event", None)
                if dispatch is None:
                    continue
                try:
                    dispatch(data)
                except Exception:
                    traceback.print_exc()

    def __drain_commands(self):
        while True:
            try:
                data = self.worker_queue.get_nowait()
            except queue.Empty:
                return
            except (EOFError, BrokenPipeError, OSError):
                return
            if data is None or not isinstance(data, dict):
                continue
            if data.get("proc_id") != self.id:
                continue
            self.__handle_worker_message(data)

    def __handle_worker_message(self, data):
        command = data.get("command")
        if command == "add_script":
            self.__start_script(data)
        elif command == "net_start":
            self.__start_net(data)
        elif command == "net_scene_reset":
            # Новая сцена переиспользует client_id, но не render_id и не
            # привязки ввода.  Источники ввода пересоздаются, а Stream заново
            # пришлёт net_join для каждого подключённого игрока.
            # Старые объекты уже удалены Stream, поэтому трекинг spawn_for
            # очищается без вызова remove(): иначе он попал бы в новую сцену.
            self._spawned_objects = {}
            self.net = None
            self.__start_net({
                "repeat_ticks": getattr(self, "_net_repeat_ticks", 0),
            })
        elif command == "net_join":
            render_id = int(data.get("render_id", 0) or 0)
            has_owner = data.get("has_owner")
            if has_owner is None:
                # Старые сообщения не знали про слот 0: считаем его пустым.
                has_owner = bool(render_id)
            self.__join_net(
                int(data.get("client_id", 0)),
                render_id,
                bool(has_owner),
            )
        elif command == "set_net_owner":
            self.__set_net_owner(data.get("owner_render_id", 0))
        elif command == "net_leave":
            self.__leave_net(int(data.get("client_id", 0)))
        elif command == "trigger_events":
            self.__dispatch_trigger_events(data.get("events") or ())
        elif command == "client_command":
            self.__dispatch_client_command(data)
        elif command == "player_event":
            self.__dispatch_player_event(data)
        elif command == "dispatch_event":
            self.__dispatch_event(data)
        elif command == "net_input":
            if self.net is not None:
                self.net.push(
                    int(data.get("client_id", 0)),
                    data.get("payload", b""),
                )
        elif command == "net_stop":
            self.net = None
        elif command == "shutdown_all":
            self.__shutdown_all()
            # Сброс кеша модулей делает reset сцены полным: заново
            # выполняются даже глобальные инициализации на уровне модуля.
            modules = getattr(self, "_script_modules", None)
            if modules is not None:
                modules.clear()
            token = data.get("token")
            if token is not None:
                # Подтверждение нужно Stream, чтобы безопасно удалить старую
                # сцену: после него этот процесс не выполнит ни одного шага.
                try:
                    self.main_in_stream.put({
                        "command": "scene_ready",
                        "token": token,
                        "worker_id": self.id,
                    })
                except (EOFError, BrokenPipeError, OSError):
                    pass
        elif command == "net_stats":
            payload = (
                self.net.stats() if self.net is not None
                else {"enabled": False}
            )
            payload["enabled"] = self.net is not None
            request_id = data.get("request_id")
            if request_id is not None:
                self.main_out_stream.put({request_id: payload})

    def __set_net_owner(self, owner_render_id):
        """Обновляет owner-слот клиента без перезапуска скриптов.

        Серверная смена сцены переиспользует client_id, но выдаёт новые
        ``render_id``.  Процесс воркера переживает смену, поэтому ``ScriptNet``
        обновляется на месте — его видят и уже запущенные скрипты, и новые.
        """

        try:
            owner = int(owner_render_id or 0)
        except (TypeError, ValueError):
            owner = 0
        self.net_owner_render_id = owner
        script_net = getattr(self, "script_net", None)
        if script_net is None:
            self.script_net = self.__build_script_net()
            return
        setter = getattr(script_net, "set_owner_render_id", None)
        if setter is not None:
            setter(owner)

    def __start_net(self, data):
        self._net_repeat_ticks = int(data.get("repeat_ticks", 0) or 0)
        if self.net is None:
            self.net = ServerSimulation(
                repeat_ticks=self._net_repeat_ticks
            )
            pending = getattr(self, "_pending_owner_claims", None)
            if pending:
                for render_id, client_id in list(pending.items()):
                    self.__bind_owner(render_id, client_id)
                pending.clear()
        for instance, _complexity, _path in self._scripts.values():
            instance.set_strict_tick(True)
            source = self.net.source_for_render(
                getattr(instance.GameObject, "_render_id", 0)
            )
            if source is not None:
                instance.bind_input(source)

    def __join_net(self, client_id, render_id, has_owner=True):
        if self.net is None:
            return
        source = self.net.join(
            client_id, render_id if has_owner else None
        )
        if not has_owner:
            return
        for instance, _complexity, _path in self._scripts.values():
            if getattr(instance.GameObject, "_render_id", 0) == render_id:
                instance.bind_input(source)

    def __leave_net(self, client_id):
        self.__remove_spawned(client_id)
        if self.net is None:
            return
        self.net.leave(client_id)
        for instance, _complexity, _path in self._scripts.values():
            if getattr(instance.GameObject, "_render_id", 0) in self.net.bindings:
                continue
            instance.bind_input(None)

    def __stop_script(self, token):
        entry = self._scripts.pop(token, None)
        if entry is None:
            return
        instance, complexity, path = entry
        try:
            instance.shutdown()
        except Exception:
            traceback.print_exc()
        self._release_status(complexity)
        self.print(f"Остановлен {path}")

    def __shutdown_all(self):
        for token in list(self._scripts):
            self.__stop_script(token)
        # Сцена/процесс закрываются: удалять объекты уже некуда.
        self._spawned_objects = {}

    def __load_script_module(self, path):
        """Загружает скрипт по пути к файлу независимо от текущего каталога."""

        resolved_path = resolve_project_path(path)
        cache_key = str(resolved_path)
        module = self._script_modules.get(cache_key)
        if module is not None:
            return module

        module_name = f"_arcade_script_{abs(hash(cache_key)):x}"
        spec = importlib.util.spec_from_file_location(module_name, cache_key)
        if spec is None or spec.loader is None:
            raise ImportError(f"Не удалось загрузить скрипт {cache_key!r}")

        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        try:
            spec.loader.exec_module(module)
        except Exception:
            sys.modules.pop(module_name, None)
            raise

        self._script_modules[cache_key] = module
        return module

    def __start_script(self, data):
        visual_attachment = None
        id_attachment = None
        complexity = int(data.get("complexity", 0) or 0)
        path = data.get("path", "?")

        try:
            resolved_path = resolve_project_path(path)
            name = resolved_path.stem
            obj_data = data["script_data"]

            module_obj = self.__load_script_module(resolved_path)
            script_class = getattr(module_obj, name)

            visual_attachment = VisualCache(*self.visual_cache)
            id_attachment = IdCache(*self.id_cache)

            instance = script_class(
                self.render_in_stream,
                self.change_in_stream,
                self.main_in_stream,
                self.main_out_stream,
                obj_data,
                self.objects_cache,
                self.lock,
                self.engine_state,
                self.motion_cache,
                self.keyboard_ring,
                visual_attachment,
                self.visual_cache,
                id_attachment,
                self.id_cache,
                self.object_lock,
                self.camera_state,
                find_object_via_stream=self.find_object_via_stream,
                net_api=getattr(self, "script_net", None),
            )
        except Exception as error:
            if visual_attachment is not None:
                visual_attachment.detach()
            if id_attachment is not None:
                id_attachment.detach()
            self._release_status(complexity)
            self.print(f"Ошибка создания скрипта {path}: {error}")
            traceback.print_exc()
            return

        token = self._next_script_id
        self._next_script_id += 1
        self._scripts[token] = (instance, complexity, str(resolved_path))
        if self.net is not None:
            instance.set_strict_tick(True)
            source = self.net.source_for_render(
                getattr(instance.GameObject, "_render_id", 0)
            )
            if source is not None:
                instance.bind_input(source)
        self.print(f"Запущен {path}")
