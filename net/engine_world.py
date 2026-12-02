"""Мост из ``GameServer`` в процесс симуляции движка.

Серверный цикл не считает мир сам: он публикует тик и входные кадры в
``worker_queue``, а авторитетное состояние читает из ``VisualCache`` после
того, как процесс скриптов подтвердил выполнение тика.  Заявки клиентов
проверяются по тому же состоянию, поэтому CORRECTION всегда содержит
настоящую серверную позицию.
"""

from __future__ import annotations

import queue
import time

from .directives import parse_network_directives
from .protocol import encode_input_message
from .state import ObjectState, SnapshotState

VISUAL_FIELDS = (
    "sprite",
    "layer",
    "x",
    "y",
    "rotation",
    "scale",
    "alpha",
)


class EngineWorld:
    """``World`` для ``GameServer`` поверх общих кэшей движка."""

    def __init__(
        self,
        *,
        worker_queue,
        worker_id: int = 0,
        visual_cache,
        owner_slots=(),
        replicated_ids=(),
        executed_tick=None,
        network_events=None,
        script_events=None,
        event_sink=None,
        targeted_event_sink=None,
        tick_timeout: float = 0.25,
    ):
        self.worker_queue = worker_queue
        self.worker_id = int(worker_id)
        self.visual_cache = visual_cache
        self.owner_slots = [int(item) for item in owner_slots]
        self.replicated_ids = {int(item) for item in replicated_ids}
        self.executed_tick = executed_tick
        # Процесс Stream сообщает о каждом новом объекте с ``scripting.network``.
        # Так динамически созданные сервером объекты попадают в снапшоты без
        # периодического опроса всего реестра.
        self.network_events = network_events
        # События серверных скриптов (``self.Net.send_event``).  Очередь
        # заполняет процесс симуляции, а ``GameServer`` рассылает их
        # клиентам сообщением EVENT.
        self.script_events = script_events
        self.event_sink = event_sink
        # Адресные события: ``targeted_event_sink(client_id, name, payload)``.
        # Такой сток задаёт ``GameServer.send_event_to``.
        self.targeted_event_sink = targeted_event_sink
        self.tick_timeout = max(0.01, float(tick_timeout))
        self.owner_by_client: dict[int, int] = {}
        self.client_by_owner: dict[int, int] = {}
        # Имена подключённых игроков и сам состав сессии.  При смене сцены
        # они не очищаются, потому что игроки остаются в игре.
        self.player_names: dict[int, str] = {}
        self.players: set[int] = set()
        self._free_slots = list(self.owner_slots)
        self._last_seq: dict[int, int] = {}
        self._pending: list[tuple[int, bytes]] = []
        self.missed_ticks = 0
        self.last_tick = 0

    # -- игроки -----------------------------------------------------------

    def set_player_name(self, client_id: int, name: str) -> None:
        """Запоминает имя игрока для ``PlayerEvent``."""

        self.player_names[int(client_id)] = str(name or "")

    def on_join(self, client_id: int, *, scene_reset: bool = False) -> int | None:
        client_id = int(client_id)
        self.players.add(client_id)
        self.player_names.setdefault(client_id, f"player{client_id}")
        render_id = self._free_slots.pop(0) if self._free_slots else None
        if render_id is not None:
            self.owner_by_client[client_id] = render_id
            self.client_by_owner[render_id] = client_id
        self._send({
            "command": "net_join",
            "client_id": client_id,
            "render_id": render_id or 0,
            # ``render_id == 0`` — валидный первый owner-слот, а не только
            # «наблюдатель».  Флаг отделяет его от игрока без слота.
            "has_owner": render_id is not None,
        })
        self._send({
            "command": "player_event",
            "action": "join",
            "client_id": client_id,
            "name": self.player_names.get(client_id, ""),
            "render_id": render_id or 0,
            "player_count": len(self.players),
            "scene_reset": bool(scene_reset),
        })
        return render_id

    def on_leave(self, client_id: int) -> None:
        client_id = int(client_id)
        self.players.discard(client_id)
        render_id = self.owner_by_client.pop(client_id, None)
        name = self.player_names.pop(client_id, f"player{client_id}")
        if render_id is not None:
            self.client_by_owner.pop(render_id, None)
            if render_id not in self._free_slots:
                self._free_slots.append(render_id)
        # Динамические объекты, закреплённые за игроком через ``spawn_for``,
        # больше не должны принимать его заявки.  Сами объекты удаляет
        # процесс симуляции по команде ``net_leave``.
        for owned_id, owner in tuple(self.client_by_owner.items()):
            if owner == client_id:
                self.client_by_owner.pop(owned_id, None)
        self._last_seq.pop(client_id, None)
        self._send({"command": "net_leave", "client_id": client_id})
        self._send({
            "command": "player_event",
            "action": "leave",
            "client_id": client_id,
            "name": name,
            "render_id": render_id or 0,
            "player_count": len(self.players),
            "scene_reset": False,
        })

    def on_client_command(self, event) -> None:
        """Передаёт команду клиента серверным скриптам с метаданными."""

        if not isinstance(event, dict):
            return
        message = dict(event)
        message["command"] = "client_command"
        self._send(message)

    def owner_of(self, render_id: int):
        return self.client_by_owner.get(int(render_id))

    def owned_by(self, client_id: int) -> tuple[int, ...]:
        """Все ``render_id``, за которые отвечает клиент.

        Кроме слота игрока сюда входят динамические объекты ``spawn_for``:
        сервер должен сверять заявки и по ним.
        """

        client_id = int(client_id)
        return tuple(
            render_id
            for render_id, owner in self.client_by_owner.items()
            if owner == client_id
        )

    def render_id_for(self, client_id: int):
        return self.owner_by_client.get(int(client_id))

    def _send_targeted(self, client_id, name, payload) -> bool:
        sink = self.targeted_event_sink
        if sink is None:
            return False
        try:
            delivered = sink(int(client_id), name, dict(payload))
        except Exception:
            return False
        return delivered is None or bool(delivered)

    # -- тик --------------------------------------------------------------

    def apply_input(self, client_id: int, frame, tick: int) -> None:
        client_id = int(client_id)
        # Повтор последнего кадра нужен только симуляции: она сама повторит
        # состояние, если новый кадр не пришёл. В сеть его не гоняем.
        if frame.seq <= self._last_seq.get(client_id, -1):
            return
        self._last_seq[client_id] = frame.seq
        self._pending.append((client_id, encode_input_message(frame)))

    def step(self, tick: int) -> None:
        tick = int(tick)
        self._send({
            "command": "net_tick",
            "tick": tick,
            "inputs": self._pending,
        })
        self._pending = []
        self.last_tick = tick
        self._wait_tick(tick)

    def _send(self, payload) -> None:
        message = dict(payload)
        message["proc_id"] = self.worker_id
        self.worker_queue.put(message)

    def _wait_tick(self, tick: int) -> None:
        if self.executed_tick is None:
            return
        deadline = time.perf_counter() + self.tick_timeout
        while True:
            if int(self.executed_tick.value) >= tick:
                return
            if time.perf_counter() >= deadline:
                self.missed_ticks += 1
                return
            time.sleep(0.0005)

    # -- состояние --------------------------------------------------------

    def snapshot_state(self) -> SnapshotState:
        snapshot = SnapshotState()
        for render_id in self.replicated_ids:
            state = self.object_state(render_id)
            if state is not None:
                snapshot.put(render_id, state)
        return snapshot

    def object_state(self, render_id: int) -> ObjectState | None:
        try:
            values = self.visual_cache.get_many(
                int(render_id), VISUAL_FIELDS
            )
        except (KeyError, IndexError, ValueError):
            return None
        if not values.get("sprite"):
            return None
        return ObjectState(
            values["sprite"],
            float(values["layer"]),
            float(values["x"]),
            float(values["y"]),
            float(values["rotation"]),
            float(values["scale"]),
            float(values["alpha"]),
        )

    def poll_network_events(self) -> int:
        """Подхватывает сетевые объекты, созданные скриптами во время игры.

        Возвращает число новых реплицируемых ``render_id``.  События приходят
        из процесса Stream, поэтому серверу не нужно опрашивать весь реестр
        объектов каждый тик.
        """

        if self.network_events is None:
            return 0
        updated = 0
        while True:
            try:
                event = self.network_events.get_nowait()
            except queue.Empty:
                break
            except (EOFError, OSError, ValueError):
                break
            if not isinstance(event, dict):
                continue
            try:
                render_id = int(event.get("render_id") or 0)
            except (TypeError, ValueError):
                continue
            if not render_id:
                continue
            owner = event.get("owner_client_id")
            owner_id = 0
            if owner is not None:
                # ``spawn_for`` закрепил динамический объект за игроком.
                # Заявки на его позицию теперь проходят проверку прав.
                try:
                    owner_id = int(owner)
                except (TypeError, ValueError):
                    owner_id = 0
                if owner_id > 0:
                    self.client_by_owner[render_id] = owner_id
            if event.get("removed"):
                # Объект уничтожен на сервере: исключаем слот из снапшотов,
                # иначе клиенты видели бы его вечно, а новый объект в том же
                # слоте мог бы не иметь сетевой роли.  Владелец должен убрать
                # и локальную предсказанную копию.
                removed_owner = self.client_by_owner.pop(render_id, None)
                if removed_owner:
                    self._send_targeted(
                        removed_owner,
                        "engine.net_despawn",
                        {"render_id": render_id},
                    )
                if render_id in self.replicated_ids:
                    self.replicated_ids.discard(render_id)
                    updated += 1
                continue
            spawn = event.get("spawn")
            if spawn is not None and owner_id > 0 and isinstance(spawn, dict):
                # Определение динамического объекта едет только владельцу:
                # остальные клиенты получат его состояние снапшотом.
                object_data = spawn.get("data", spawn)
                payload = {
                    "render_id": render_id,
                    "object": dict(object_data),
                }
                object_key = spawn.get("object_key")
                if object_key:
                    payload["object_key"] = str(object_key)
                self._send_targeted(owner_id, "engine.net_spawn", payload)
            if not event.get("has_visual", True):
                continue
            try:
                role = parse_network_directives(event.get("network"))
            except (TypeError, ValueError):
                continue
            if role.replicated and render_id not in self.replicated_ids:
                self.replicated_ids.add(render_id)
                updated += 1
        return updated

    def poll_script_events(self) -> int:
        """Рассылает события, отправленные серверными скриптами.

        Возвращает число доставленных событий.  Ошибка сериализации одного
        события не должна останавливать остальные и тем более серверный цикл.
        """

        if self.script_events is None:
            return 0
        sent = 0
        while True:
            try:
                event = self.script_events.get_nowait()
            except queue.Empty:
                break
            except (EOFError, OSError, ValueError):
                break
            if not isinstance(event, dict):
                continue
            name = event.get("name")
            if not isinstance(name, str) or not name:
                continue
            payload = event.get("payload")
            if payload is None:
                payload = {}
            elif not isinstance(payload, dict):
                payload = {"value": payload}

            target = event.get("target")
            if target is None:
                sink = self.event_sink
                if sink is None:
                    continue
                try:
                    delivered = sink(name, payload)
                except Exception:
                    continue
                if delivered is None or delivered:
                    sent += 1
                continue

            # ``send_event_to``: событие получает только один клиент.
            sink = self.targeted_event_sink
            if sink is None:
                continue
            try:
                target_id = int(target)
            except (TypeError, ValueError):
                continue
            if target_id <= 0:
                continue
            try:
                delivered = sink(target_id, name, payload)
            except Exception:
                continue
            if delivered is None or delivered:
                sent += 1
        return sent

    def set_replicated(self, render_ids) -> None:
        self.replicated_ids = {int(item) for item in render_ids}

    # -- смена сцены ------------------------------------------------------

    def apply_scene(
        self,
        *,
        owner_slots=(),
        replicated_ids=(),
        client_ids=(),
    ) -> None:
        """Полностью пересобрать сетевые роли под новую сцену.

        Старые слоты владельцев и ``render_id`` больше не существуют: сцена
        очищена серверным ``Stream``.  Игроки остаются подключёнными, поэтому
        им заново выдаются owner-слоты, а скрипты получают повторный
        ``net_join`` — иначе новые серверные скрипты не узнали бы о них.
        """

        self._drain_network_events()
        self._drain_script_events()
        self._send({"command": "net_scene_reset"})
        self.owner_slots = [int(item) for item in owner_slots]
        self.replicated_ids = {int(item) for item in replicated_ids}
        self.owner_by_client.clear()
        self.client_by_owner.clear()
        self._free_slots = list(self.owner_slots)
        self._last_seq.clear()
        self._pending.clear()
        for client_id in client_ids:
            self.on_join(int(client_id), scene_reset=True)

    def _drain_script_events(self) -> None:
        """Выбрасывает события скриптов старой сцены."""

        if self.script_events is None:
            return
        while True:
            try:
                self.script_events.get_nowait()
            except queue.Empty:
                return
            except (EOFError, OSError, ValueError):
                return

    def _drain_network_events(self) -> None:
        """Выбрасывает события старой сцены, ещё лежащие в очереди."""

        if self.network_events is None:
            return
        while True:
            try:
                self.network_events.get_nowait()
            except queue.Empty:
                return
            except (EOFError, OSError, ValueError):
                return
