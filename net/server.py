"""Авторитетный сетевой сервер.

Сервер не доверяет клиенту состояние: принимает только ввод, сам крутит
симуляцию и сверяет присланные клиентом «заявки» со своим результатом.
Снапшоты уходят дельтой от последнего подтверждённого клиентом тика.
"""

from __future__ import annotations

import math
import queue
import selectors
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field

from .clock import ServerClock
from .config import (
    AOI_RADIUS,
    DEFAULT_HOST,
    DEFAULT_MAX_PLAYERS,
    DEFAULT_PORT,
    HANDSHAKE_TIMEOUT,
    IDLE_TIMEOUT,
    INPUT_DELAY_TICKS,
    MAX_CATCH_UP_TICKS,
    MAX_CLAIM_DRIFT,
    MAX_COMMANDS_PER_SEC,
    MAX_INPUT_PER_SEC,
    MAX_SCRIPT_EVENTS_PER_SEC,
    MAX_NAME_BYTES,
    CLAIM_DELTA_ROTATION_TOLERANCE,
    CLAIM_DELTA_TOLERANCE,
    CORRECTION_GRACE_TICKS,
    MAX_SINGLE_ERROR,
    POSITION_TOLERANCE,
    PROTOCOL_VERSION,
    ROTATION_TOLERANCE,
    SNAPSHOT_HISTORY,
    SNAPSHOT_HZ,
    SNAPSHOT_INTERVAL_TICKS,
    TICK_RATE,
    AnticheatPolicy,
)
from .input_queue import InputQueue
from .protocol import (
    Correction,
    CorrectionReason,
    MessageType,
    ProtocolError,
    RejectCode,
    SceneAction,
    SceneChange,
    Welcome,
    decode_ack_message,
    decode_command_message,
    decode_hello,
    decode_input_message,
    decode_message,
    decode_resync_message,
    decode_time_message,
    encode_correction_message,
    encode_event_message,
    encode_pong,
    encode_reject,
    encode_scene_message,
    encode_snapshot_message,
    encode_welcome,
)
from .state import SnapshotState
from .transport import (
    ConnectionClosed,
    ConnectionSet,
    FrameTooLarge,
    TcpConnection,
    TcpListener,
    TransportError,
)


def _now_us() -> int:
    return time.monotonic_ns() // 1000


def _angle(degrees: float) -> float:
    """Нормализует угол в диапазон (-180, 180]."""

    return (float(degrees) + 180.0) % 360.0 - 180.0


@dataclass(slots=True)
class ClientSession:
    connection: TcpConnection
    client_id: int = 0
    name: str = ""
    ready: bool = False
    joined_at: float = 0.0
    last_seen: float = 0.0
    last_ack_tick: int = 0
    last_ack_seq: int = 0
    last_input_seq: int = 0
    last_executed_seq: int = 0
    owner_render_id: int = 0
    # Сверка идёт по приращению: клиентское «было → стало» против серверного.
    # ``last_world`` — состояние ПЕРЕД предыдущим новым кадром, поэтому
    # разность даёт движение сервера за интервал между кадрами (с поправкой
    # на джиттер/повторы в _validate_claims).
    last_claim: dict[int, tuple[float, float, float]] | None = None
    last_world: dict[int, tuple[float, float, float]] = field(
        default_factory=dict
    )
    # До какого тика не сверять заявки: коррекция уже отправлена, но
    # клиентские кадры, отправленные до её получения, ещё в пути.
    correction_grace_tick: int = 0
    rtt_us: int = 0
    desyncs: int = 0
    violations: int = 0
    claims_checked: int = 0
    last_error: float = 0.0
    force_full: bool = True
    input_window_start: float = 0.0
    input_window_count: int = 0
    command_window_start: float = 0.0
    command_window_count: int = 0
    commands_received: int = 0
    sent_snapshots: int = 0
    # Какие объекты клиент реально получил на каждом тике, для которого ему
    # уходил снапшот: ``tick -> frozenset(render_id)``, ``None`` — «все».
    # Нужно потому, что база дельты должна содержать ровно то, что есть у
    # клиента: иначе объект, вошедший в зону интереса, не получит spawn.
    view_ticks: dict[int, frozenset[int] | None] = field(default_factory=dict)
    visible_objects: int = 0
    input_queue: InputQueue = field(default_factory=InputQueue)


class NullWorld:
    """Пустой мир: сервер работает, но реплицировать нечего."""

    def apply_input(self, client_id: int, frame, tick: int) -> None:
        pass

    def step(self, tick: int) -> None:
        pass

    def snapshot_state(self) -> SnapshotState:
        return SnapshotState()

    def object_state(self, render_id: int):
        return None

    def owner_of(self, render_id: int):
        return None


class GameServer:
    def __init__(
        self,
        host: str = DEFAULT_HOST,
        port: int = DEFAULT_PORT,
        *,
        max_players: int = DEFAULT_MAX_PLAYERS,
        tick_rate: int = TICK_RATE,
        snapshot_hz: int = SNAPSHOT_HZ,
        input_delay: int = INPUT_DELAY_TICKS,
        world=None,
        anticheat: AnticheatPolicy | None = None,
        scene_hash: int = 0,
        scripts_hash: int = 0,
        token: str = "",
        world_seed: int = 0,
        verbose: bool = True,
        clock: ServerClock | None = None,
        scene_controller=None,
        aoi_radius: float = AOI_RADIUS,
        ssl_context=None,
    ):
        self.max_players = max(1, int(max_players))
        self.tick_rate = max(1, int(tick_rate))
        self.snapshot_hz = max(1, int(snapshot_hz))
        self.snapshot_interval = max(
            1, min(SNAPSHOT_INTERVAL_TICKS, self.tick_rate // self.snapshot_hz)
        )
        self.input_delay = max(0, int(input_delay))
        self.scene_hash = scene_hash & 0xFFFFFFFF
        self.scripts_hash = scripts_hash & 0xFFFFFFFF
        self.token = token
        self.world_seed = world_seed & 0xFFFFFFFF
        self.world = world if world is not None else NullWorld()
        self.policy = anticheat or AnticheatPolicy("log")
        # Радиус зоны интереса; 0 и меньше — фильтра нет (всё всем).
        self.aoi_radius = max(0.0, float(aoi_radius))
        self.verbose = verbose
        # Смену сцены выполняет внешний контроллер (server_main): он владеет
        # процессом Stream и общими кэшами. Серверный цикл только приостанавли-
        # вается, затем применяет готовый результат.
        self.scene_controller = scene_controller
        self.admin_client_id = 0
        self.scene_epoch = 0
        self._scene_pending = False

        self.listener = TcpListener(host, port, ssl_context=ssl_context)
        # ``None`` — обычный TCP; иначе все соединения проходят TLS.
        self.ssl_context = ssl_context
        self.connections = ConnectionSet()
        self.sessions: dict[TcpConnection, ClientSession] = {}
        self.by_id: dict[int, ClientSession] = {}
        self.clock = (
            clock
            if clock is not None
            else ServerClock(self.tick_rate, start_tick=1 + self.input_delay)
        )
        self._commands: queue.SimpleQueue = queue.SimpleQueue()
        self._next_client_id = 1
        self._last_sim_tick = 0
        self._running = False
        self._history: OrderedDict[int, SnapshotState] = OrderedDict()
        # Отложенное закрытие после BYE: (соединение, дедлайн).
        self._closing: list[tuple[TcpConnection, float]] = []
        self.dropped_ticks = 0
        # Глобальный лимит прикладных событий скриптов.  Окно скользящее по
        # факту: счётчик сбрасывается, когда с последнего сброса прошла
        # секунда.  Лишние события не кодируются и не отправляются.
        self._script_event_window_start = time.monotonic()
        self._script_events_in_window = 0
        self.script_events_sent = 0
        self.script_events_dropped = 0

    # -- жизненный цикл ---------------------------------------------------

    @property
    def port(self) -> int:
        return self.listener.port

    @property
    def tick(self) -> int:
        return self._last_sim_tick

    def start(self) -> None:
        self._running = True

    def submit(self, callback) -> None:
        """Ставит действие в очередь серверного цикла (консоль, другие потоки).

        Серверный цикл — единственный владелец сокетов и сессий, поэтому
        команды извне выполняются в ``poll``, а не напрямую.
        """

        self._commands.put(callback)

    def _drain_commands(self) -> None:
        while True:
            try:
                callback = self._commands.get_nowait()
            except queue.Empty:
                return
            try:
                callback()
            except Exception as error:  # команда не должна ронять сервер
                if self.verbose:
                    print(f"[NET] Команда сервера упала: {error}", flush=True)

    def run_forever(self, poll_interval: float = 0.004) -> None:
        self.start()
        try:
            while self._running:
                self.poll(poll_interval)
        except KeyboardInterrupt:
            pass
        finally:
            self.stop()

    def stop(self) -> None:
        if not self._running and not self.sessions:
            self._close_listener()
            return
        self._running = False
        for session in tuple(self.sessions.values()):
            if session.ready:
                self._send(
                    session,
                    encode_reject(
                        RejectCode.TIMEOUT,
                        "Сервер остановлен",
                        kind=MessageType.BYE,
                    ),
                )
                try:
                    session.connection.flush()
                except TransportError:
                    pass
            self._remove(session, "stop")
        for connection, _ in self._closing:
            connection.close()
        self._closing.clear()
        self.connections.close()
        self._close_listener()

    def _close_listener(self) -> None:
        try:
            self.listener.close()
        except OSError:
            pass

    # -- основной цикл ----------------------------------------------------

    def poll(self, timeout: float = 0.0) -> None:
        self._drain_commands()
        if not self._running:
            return
        now = time.monotonic()
        self._accept(now)
        self._close_finished(now)
        self._poll_world_events()
        try:
            events = self.connections.poll(timeout)
        except (OSError, ValueError):
            return
        for connection, mask in events:
            session = self.sessions.get(connection)
            if session is None:
                continue
            if mask & selectors.EVENT_READ:
                try:
                    payloads = connection.receive()
                except (ConnectionClosed, FrameTooLarge, TransportError):
                    self._remove(session, "transport")
                    continue
                for payload in payloads:
                    self._handle_message(session, payload)
                    if connection.closed:
                        break
            if connection.closed:
                continue
            if mask & selectors.EVENT_WRITE:
                try:
                    connection.flush()
                except TransportError:
                    self._remove(session, "flush")
                    continue
            self.connections.update(connection)

        self._drain_decrypted()
        self._check_timeouts(time.monotonic())
        self._advance()
        self._flush_all()

    def _drain_decrypted(self) -> None:
        """Дочитывает кадры из TLS-буфера без нового события сокета.

        OpenSSL может прочитать из сокета больше одной записи и оставить
        расшифрованные данные у себя.  ``select`` о них уже не сообщит, поэтому
        разбираем такие хвосты сами.
        """

        for session in tuple(self.sessions.values()):
            connection = session.connection
            if connection.closed or not connection.decrypted_pending:
                continue
            try:
                payloads = connection.receive()
            except (ConnectionClosed, FrameTooLarge, TransportError):
                self._remove(session, "transport")
                continue
            for payload in payloads:
                self._handle_message(session, payload)
                if connection.closed:
                    break
            if not connection.closed:
                self.connections.update(connection)

    def _accept(self, now: float) -> None:
        limit = self.max_players + 32
        while len(self.sessions) < limit:
            connection = self.listener.accept()
            if connection is None:
                return
            session = ClientSession(
                connection=connection,
                joined_at=now,
                last_seen=now,
            )
            self.sessions[connection] = session
            self.connections.register(connection)

    def _flush_all(self) -> None:
        for session in tuple(self.sessions.values()):
            connection = session.connection
            if connection.closed:
                self._remove(session, "closed")
                continue
            try:
                connection.flush()
            except (ConnectionClosed, TransportError):
                self._remove(session, "flush")
                continue
            self.connections.update(connection)

    # -- сообщения --------------------------------------------------------

    def _handle_message(self, session: ClientSession, payload) -> None:
        session.last_seen = time.monotonic()
        try:
            message = decode_message(payload)
        except ProtocolError:
            self._reject(session, RejectCode.PROTOCOL, "Некорректный кадр")
            return

        kind = message.type
        if kind is MessageType.HELLO:
            self._on_hello(session, message)
            return
        if not session.ready:
            self._reject(session, RejectCode.PROTOCOL, "Сначала HELLO")
            return

        if kind is MessageType.INPUT:
            self._on_input(session, payload)
        elif kind is MessageType.COMMAND:
            self._on_command(session, payload)
        elif kind is MessageType.PING:
            t0, _, _, _ = decode_time_message(message.body)
            self._send(
                session,
                encode_pong(t0, _now_us(), _now_us(), 0),
            )
        elif kind is MessageType.ACK:
            session.last_ack_tick = decode_ack_message(message.body)
            session.last_ack_seq = message.tick
        elif kind is MessageType.RESYNC:
            session.force_full = True
        elif kind is MessageType.BYE:
            self._remove(session, "bye")

    def _on_hello(self, session: ClientSession, message) -> None:
        if session.ready:
            self._reject(session, RejectCode.PROTOCOL, "Повторный HELLO")
            return
        try:
            hello = decode_hello(message.body)
        except ProtocolError:
            self._reject(session, RejectCode.PROTOCOL, "Некорректный HELLO")
            return
        if hello.version != PROTOCOL_VERSION:
            self._reject(
                session,
                RejectCode.VERSION,
                f"Версия протокола {hello.version} != {PROTOCOL_VERSION}",
            )
            return
        if hello.scene_hash != self.scene_hash:
            self._reject(session, RejectCode.SCENE, "Другая сцена")
            return
        if hello.scripts_hash != self.scripts_hash:
            self._reject(session, RejectCode.SCENE, "Другие скрипты")
            return
        if self.token and hello.token != self.token:
            self._reject(session, RejectCode.AUTH, "Неверный токен")
            return
        if len(self.by_id) >= self.max_players:
            self._reject(session, RejectCode.FULL, "Сервер заполнен")
            return

        session.client_id = self._next_client_id
        self._next_client_id += 1
        session.name = (hello.name or f"player{session.client_id}")[
            :MAX_NAME_BYTES
        ]
        session.ready = True
        session.joined_at = time.monotonic()
        session.last_seen = session.joined_at
        self.by_id[session.client_id] = session
        if self.admin_client_id == 0:
            # Первый вошедший игрок — оператор локального сервера (в режиме
            # host это сам хост). Только он может просить смену сцены.
            self.admin_client_id = session.client_id

        setter = getattr(self.world, "set_player_name", None)
        if setter is not None:
            try:
                setter(session.client_id, session.name)
            except Exception:
                pass

        hook = getattr(self.world, "on_join", None)
        if hook is not None:
            try:
                hook(session.client_id)
            except Exception:
                if self.verbose:
                    print(f"[NET] on_join({session.client_id}) упал", flush=True)

        owner_render_id = 0
        lookup = getattr(self.world, "render_id_for", None)
        if lookup is not None:
            try:
                owner_render_id = int(lookup(session.client_id) or 0)
            except Exception:
                owner_render_id = 0
        session.owner_render_id = owner_render_id
        # Первая заявка сверяется абсолютно с состоянием на момент входа,
        # дальше — по приращению относительно предыдущей заявки.
        session.last_world = self._capture_claim_state(session)
        session.last_claim = None

        self._send(
            session,
            encode_welcome(
                Welcome(
                    client_id=session.client_id,
                    tick_rate=self.tick_rate,
                    snapshot_hz=self.snapshot_hz,
                    input_delay=self.input_delay,
                    max_players=self.max_players,
                    world_seed=self.world_seed,
                    owner_render_id=owner_render_id,
                ),
                server_tick=max(1, self._last_sim_tick),
            ),
        )
        self._send_initial_snapshot(session)
        if self.verbose:
            print(
                f"[NET] + {session.name} (id={session.client_id}) "
                f"из {session.connection.peer}",
                flush=True,
            )

    def _on_input(self, session: ClientSession, payload) -> None:
        now = time.monotonic()
        if now - session.input_window_start >= 1.0:
            session.input_window_start = now
            session.input_window_count = 0
        session.input_window_count += 1
        if session.input_window_count > MAX_INPUT_PER_SEC:
            session.violations += 1
            return
        try:
            frame = decode_input_message(payload)
        except ProtocolError:
            session.violations += 1
            return
        if frame.seq > session.last_input_seq:
            session.last_input_seq = frame.seq
        session.input_queue.push(frame)

    def _on_command(self, session: ClientSession, payload) -> None:
        """Перехватывает прикладную команду клиента и отдаёт её миру.

        Команда не меняет авторитетное состояние сама по себе: сервер лишь
        добавляет к ней метаданные отправителя и передаёт серверным скриптам.
        """

        now = time.monotonic()
        if now - session.command_window_start >= 1.0:
            session.command_window_start = now
            session.command_window_count = 0
        session.command_window_count += 1
        if session.command_window_count > MAX_COMMANDS_PER_SEC:
            session.violations += 1
            return
        try:
            command = decode_command_message(payload)
        except ProtocolError:
            session.violations += 1
            return

        session.commands_received += 1
        if command.name == "engine.scene":
            self._on_scene_command(session, command)
            return
        hook = getattr(self.world, "on_client_command", None)
        if hook is None:
            return
        event = {
            "command_name": command.name,
            "payload": command.payload,
            "seq": int(command.seq),
            "client_tick": int(command.tick),
            "client_id": int(session.client_id),
            "player_name": session.name,
            "peer": getattr(session.connection, "peer", ""),
            "owner_render_id": int(session.owner_render_id or 0),
            "tick": int(self._last_sim_tick),
            "time": now,
            "timestamp": time.time(),
        }
        try:
            hook(event)
        except Exception as error:  # мир не должен ронять сервер
            if self.verbose:
                print(
                    f"[NET] on_client_command({command.name!r}) упал: {error}",
                    flush=True,
                )

    def _on_scene_command(self, session: ClientSession, command) -> None:
        """Встроенная серверная команда смены сцены (``engine.scene``).

        Команда не доходит до скриптов: сценой управляет только сервер.
        В режиме host первый клиент является оператором, поэтому именно ему
        разрешено просить reset/load.  Сама смена выполняется вне серверного
        цикла, в отдельном потоке: контроллер общается с процессом Stream.
        """

        payload = command.payload if isinstance(command.payload, dict) else {}
        action = str(payload.get("action") or "reset").lower()
        if action == "switch":
            action = "load"
        path = payload.get("path")
        if path is not None and not isinstance(path, str):
            path = None

        if action not in {"reset", "load"}:
            self._scene_error(session, "scene: неизвестное действие")
            return
        if session.client_id != self.admin_client_id:
            self._scene_error(session, "scene: нет прав на смену сцены")
            return
        controller = self.scene_controller
        if controller is None:
            self._scene_error(session, "scene: сервер не поддерживает смену сцены")
            return
        if self._scene_pending:
            self._scene_error(session, "scene: смена уже выполняется")
            return

        self.begin_scene_switch()

        def run():
            try:
                result = controller(action, path)
            except Exception as error:  # контроллер не должен ронять поток
                result = (False, str(error))
            if isinstance(result, tuple) and len(result) == 2:
                ok, message = bool(result[0]), str(result[1] or "")
            else:
                ok, message = True, ""
            if not ok:
                self.cancel_scene_switch()
                self.submit(lambda: self._scene_error(session, message))

        threading.Thread(
            target=run, name="scene-controller", daemon=True
        ).start()

    def _scene_error(self, session: ClientSession, text: str) -> None:
        if self.verbose:
            print(f"[NET] scene: {text}", flush=True)
        self._send(
            session,
            encode_event_message("engine.scene", {
                "ok": False,
                "error": text,
            }),
        )

    # -- смена сцены ------------------------------------------------------

    def begin_scene_switch(self) -> None:
        """Приостановить тик, пока внешний контроллер меняет сцену."""

        self._scene_pending = True

    def cancel_scene_switch(self) -> None:
        self._scene_pending = False

    def apply_scene(
        self,
        *,
        scene_hash: int,
        scripts_hash: int,
        epoch: int,
        scene: str = "",
        action: str = "load",
        owner_slots=(),
        replicated_ids=(),
    ) -> None:
        """Применить уже загруженную процессом Stream сцену.

        Вызывается в серверном цикле.  История снапшотов и клиентские базы
        дельт относятся к старому миру и должны исчезнуть: иначе дельта
        попыталась бы обновить удалённые объекты или воскресила бы их.
        """

        try:
            self.scene_hash = int(scene_hash) & 0xFFFFFFFF
            self.scripts_hash = int(scripts_hash) & 0xFFFFFFFF
            self.scene_epoch = int(epoch or 0)
            self._history.clear()

            apply = getattr(self.world, "apply_scene", None)
            if apply is not None:
                apply(
                    owner_slots=owner_slots,
                    replicated_ids=replicated_ids,
                    client_ids=sorted(self.by_id),
                )

            change_action = (
                SceneAction.LOAD if str(action).lower() == "load"
                else SceneAction.RESET
            )
            for session in tuple(self.by_id.values()):
                session.force_full = True
                session.last_ack_tick = 0
                session.last_ack_seq = 0
                session.last_claim = None
                session.last_world = {}
                session.view_ticks.clear()
                session.visible_objects = 0
                session.last_input_seq = 0
                session.last_executed_seq = 0
                session.input_queue = InputQueue()
                lookup = getattr(self.world, "render_id_for", None)
                owner_render_id = 0
                if lookup is not None:
                    try:
                        owner_render_id = int(lookup(session.client_id) or 0)
                    except Exception:
                        owner_render_id = 0
                session.owner_render_id = owner_render_id
                session.last_world = self._capture_claim_state(session)
                self._send(
                    session,
                    encode_scene_message(SceneChange(
                        epoch=self.scene_epoch,
                        action=change_action,
                        scene_hash=self.scene_hash,
                        scripts_hash=self.scripts_hash,
                        owner_render_id=owner_render_id,
                        scene=scene,
                        tick=max(1, self._last_sim_tick),
                    )),
                )
        finally:
            self._scene_pending = False

        # Полный снапшот сразу после SCENE: клиенты не должны ждать
        # следующего штатного интервала и оставаться с пустым миром.
        self._broadcast_snapshot(max(1, self._last_sim_tick))

    # -- симуляция --------------------------------------------------------

    def _advance(self) -> None:
        if self._scene_pending:
            # Контроллер меняет сцену: старый мир уже не должен получать
            # ввод, заявки и снапшоты. После apply_scene догоняющие тики
            # ограничены MAX_CATCH_UP_TICKS, как при обычном отставании.
            return
        target = self.clock.tick() - self.input_delay
        if target < 1:
            return
        if self._last_sim_tick == 0:
            self._last_sim_tick = target - 1
        steps = target - self._last_sim_tick
        if steps <= 0:
            return
        if steps > MAX_CATCH_UP_TICKS:
            self.dropped_ticks += steps - MAX_CATCH_UP_TICKS
            self._last_sim_tick = target - MAX_CATCH_UP_TICKS
            steps = MAX_CATCH_UP_TICKS
        for _ in range(steps):
            self._last_sim_tick += 1
            tick = self._last_sim_tick
            executed = self._apply_inputs(tick)
            self.world.step(tick)
            # Заявки сверяются с состоянием ДО текущего кадра; это же
            # состояние становится базой для следующего.
            self._validate_claims(tick, executed)
            if tick % self.snapshot_interval == 0:
                self._broadcast_snapshot(tick)

    def _claim_render_ids(self, session: ClientSession):
        """render_id объектов, за которые отвечает клиент."""

        render_id = int(session.owner_render_id or 0)
        if render_id:
            return (render_id,)
        lookup = getattr(self.world, "render_id_for", None)
        if lookup is not None:
            try:
                render_id = int(lookup(session.client_id) or 0)
            except Exception:
                render_id = 0
            if render_id:
                session.owner_render_id = render_id
                return (render_id,)
        # Простые миры (и тесты) используют client_id как render_id.
        return (int(session.client_id),) if session.client_id else ()

    def _capture_claim_state(self, session: ClientSession) -> dict:
        """Снимок позиций владельца для сверки заявок (значения — копии)."""

        state_of = getattr(self.world, "object_state", None)
        if state_of is None:
            return {}
        render_ids = set(self._claim_render_ids(session))
        owned = getattr(self.world, "owned_by", None)
        if owned is not None:
            try:
                render_ids.update(owned(session.client_id))
            except Exception:
                pass
        states = {}
        for render_id in render_ids:
            state = state_of(render_id)
            if state is not None:
                states[render_id] = (
                    float(state.x),
                    float(state.y),
                    float(state.rotation),
                )
        return states

    def _apply_inputs(self, tick: int):
        executed = []
        for session in tuple(self.sessions.values()):
            if not session.ready:
                continue
            frame = session.input_queue.take(tick)
            # Повтор последнего кадра не двигает заявки: клиент его уже
            # применил, и сверять по нему нечего.
            is_new = frame.seq > session.last_executed_seq
            before = None
            if is_new:
                session.last_executed_seq = frame.seq
                # Состояние ДО применения кадра: с ним сравнивается заявка.
                before = self._capture_claim_state(session)
            self.world.apply_input(session.client_id, frame, tick)
            executed.append((session, frame, is_new, before))
        return executed

    def _validate_claims(self, tick: int, executed) -> None:
        for session, frame, is_new, before in executed:
            if not is_new:
                continue
            if before is None:
                before = {}
            if tick <= getattr(session, "correction_grace_tick", 0):
                # Коррекция отправлена, но кадры, ушедшие до её получения,
                # ещё описывают прежнее состояние.  Не считаем их новым
                # расхождением и не шлём коррекцию на каждый такой кадр.
                self._remember_claims(session, frame, before)
                continue
            if not frame.claims:
                # Кадр без заявок не с чем сверять: следующий будет опорным.
                self._remember_claims(session, frame, before)
                continue
            previous_claim = session.last_claim
            previous_world = session.last_world
            for claim in frame.claims:
                render_id = claim[0]
                if self.world.owner_of(render_id) != session.client_id:
                    session.violations += 1
                    continue
                truth = before.get(render_id)
                if truth is None:
                    # Объект ещё не появился в кэше: не выдумываем расхождение.
                    continue
                session.claims_checked += 1
                drift = math.hypot(
                    claim[1] - truth[0], claim[2] - truth[1]
                )
                if (
                    previous_claim is not None
                    and render_id in previous_claim
                    and render_id in previous_world
                ):
                    previous = previous_claim[render_id]
                    previous_truth = previous_world[render_id]
                    server_dx = truth[0] - previous_truth[0]
                    server_dy = truth[1] - previous_truth[1]
                    error = math.hypot(
                        (claim[1] - previous[0]) - server_dx,
                        (claim[2] - previous[1]) - server_dy,
                    )
                    server_rotation = _angle(truth[2] - previous_truth[2])
                    rotation_error = abs(
                        _angle(claim[3] - previous[2]) - server_rotation
                    )
                    # Джиттер мог задержать кадр, и сервер повторил ввод на
                    # несколько тиков. Тогда его приращение законно больше
                    # клиентского ровно на эти повторы, поэтому допуск растёт
                    # вместе с движением сервера. Подделка «на месте» или
                    # скачок всё равно выходит за него, а накопленный сдвиг
                    # отдельно ловит MAX_CLAIM_DRIFT.
                    allowed_position = max(
                        CLAIM_DELTA_TOLERANCE,
                        math.hypot(server_dx, server_dy) + POSITION_TOLERANCE,
                    )
                    allowed_rotation = max(
                        CLAIM_DELTA_ROTATION_TOLERANCE,
                        abs(server_rotation) + ROTATION_TOLERANCE,
                    )
                else:
                    error = drift
                    rotation_error = abs(_angle(claim[3] - truth[2]))
                    allowed_position = CLAIM_DELTA_TOLERANCE
                    allowed_rotation = CLAIM_DELTA_ROTATION_TOLERANCE
                delta_ok = (
                    error <= allowed_position
                    and rotation_error <= allowed_rotation
                )
                # Приращение может сойтись, но абсолютный сдвиг остаться
                # (телепорт с постоянным офсетом). Большой дрейф ловим
                # отдельно; небольшой — это нормальная сетевая задержка.
                if delta_ok and drift <= MAX_CLAIM_DRIFT:
                    continue
                if drift > MAX_CLAIM_DRIFT:
                    error = max(error, drift)
                session.desyncs += 1
                session.last_error = error
                current = self.world.object_state(render_id)
                if current is not None:
                    self._send_correction(
                        session, tick, render_id, current, frame.seq
                    )
                if error > MAX_SINGLE_ERROR:
                    session.violations += 1
                if self.policy.should_kick(session.desyncs):
                    self.kick(session.client_id, "desync")
                    return
            # Клиентское состояние запоминаем даже при ошибке: следующий кадр
            # снова проверяется по приращению, а не по накопленному сдвигу.
            self._remember_claims(session, frame, before)

    @staticmethod
    def _remember_claims(session, frame, before) -> None:
        """Запоминает заявки кадра и серверное состояние до его применения."""

        if before:
            session.last_world = before
        if not frame.claims:
            session.last_claim = None
            return
        session.last_claim = {
            int(claim[0]): (
                float(claim[1]),
                float(claim[2]),
                float(claim[3]),
            )
            for claim in frame.claims
        }

    def _send_correction(self, session, tick, render_id, truth, seq) -> None:
        # Пока клиент не получит коррекцию и не применит её, его кадры,
        # отправленные раньше, описывают прежнее состояние.
        try:
            session.correction_grace_tick = int(tick) + CORRECTION_GRACE_TICKS
        except (AttributeError, TypeError, ValueError):
            pass
        self._send(
            session,
            encode_correction_message(
                Correction(
                    render_id=render_id,
                    tick=tick,
                    x=truth.x,
                    y=truth.y,
                    rotation=truth.rotation,
                    scale=truth.scale,
                    alpha=truth.alpha,
                    last_ack_seq=seq,
                    reason=int(CorrectionReason.DESYNC),
                )
            ),
        )

    def _poll_world_events(self) -> None:
        """Рассылает клиентам события, созданные серверными скриптами."""

        poll = getattr(self.world, "poll_script_events", None)
        if poll is None:
            return
        try:
            poll()
        except Exception as error:  # события не должны ронять сервер
            if self.verbose:
                print(f"[NET] poll_script_events упал: {error}", flush=True)

    def _poll_world_network(self) -> None:
        """Даёт миру подхватить объекты, созданные скриптами между тиками."""

        poll = getattr(self.world, "poll_network_events", None)
        if poll is None:
            return
        try:
            poll()
        except Exception as error:  # сеть не должна падать из-за мира
            if self.verbose:
                print(f"[NET] poll_network_events упал: {error}", flush=True)

    # -- зона интереса ----------------------------------------------------

    def _always_visible_ids(self, session: ClientSession) -> set[int]:
        """Объекты, которые клиент видит независимо от расстояния.

        Это его собственный слот, слоты остальных игроков и динамические
        объекты ``spawn_for``: клиент должен видеть свою предсказанную копию
        и не терять владельца при уходе из зоны.
        """

        visible: set[int] = set()
        owner_id = int(session.owner_render_id or 0)
        if owner_id:
            visible.add(owner_id)
        world = self.world
        owner_map = getattr(world, "owner_by_client", None)
        if isinstance(owner_map, dict):
            visible.update(
                int(value) for value in owner_map.values() if value
            )
        else:
            # Миры без ``EngineWorld`` (тесты, простые серверы).
            owners = getattr(world, "owners", None)
            if isinstance(owners, dict):
                visible.update(
                    int(value) for value in owners.values() if value
                )
        owned_by = getattr(world, "owned_by", None)
        if callable(owned_by):
            try:
                visible.update(
                    int(value) for value in owned_by(session.client_id)
                )
            except Exception:  # мир не обязан поддерживать владение
                pass
        return visible

    def _visible_ids(
        self, session: ClientSession, state: SnapshotState
    ) -> set[int] | None:
        """``render_id``, видимые клиентом в этом состоянии.

        ``None`` означает «фильтра нет»: AOI выключена или у клиента ещё нет
        owner-объекта, от которого считать радиус.
        """

        if self.aoi_radius <= 0.0:
            return None
        center = None
        owner_id = int(session.owner_render_id or 0)
        if owner_id:
            own = state.objects.get(owner_id)
            if own is not None:
                center = (own.x, own.y)
        if center is None:
            return None

        radius2 = self.aoi_radius * self.aoi_radius
        cx, cy = center
        visible = self._always_visible_ids(session) & state.objects.keys()
        for render_id, item in state.objects.items():
            if render_id in visible:
                continue
            dx = item.x - cx
            dy = item.y - cy
            if dx * dx + dy * dy <= radius2:
                visible.add(render_id)
        return visible

    @staticmethod
    def _filter_view(
        state: SnapshotState, ids: frozenset[int] | set[int] | None
    ) -> SnapshotState:
        """Снимок только с указанными ``render_id`` (``None`` — без фильтра)."""

        if ids is None:
            return state
        view = SnapshotState()
        view.tick = state.tick
        view.objects = {
            render_id: item
            for render_id, item in state.objects.items()
            if render_id in ids
        }
        return view

    @staticmethod
    def _prune_views(session: ClientSession, tick: int) -> None:
        """Держит ``view_ticks`` в пределах окна истории снапшотов."""

        views = session.view_ticks
        cutoff = tick - SNAPSHOT_HISTORY
        while views:
            first = next(iter(views))
            if first > cutoff:
                return
            views.pop(first, None)

    def _send_initial_snapshot(self, session: ClientSession) -> None:
        self._poll_world_network()
        tick = max(1, self._last_sim_tick)
        state = self.world.snapshot_state().copy()
        state.tick = tick
        self._history[tick] = state
        visible = self._visible_ids(session, state)
        view = self._filter_view(state, visible)
        session.view_ticks[tick] = (
            None if visible is None else frozenset(visible)
        )
        session.visible_objects = len(view.objects)
        self._prune_views(session, tick)
        snapshot = view.build(tick, None, ack_seq=0)
        self._send(session, encode_snapshot_message(snapshot))

    def _broadcast_snapshot(self, tick: int) -> None:
        self._poll_world_network()
        current = self.world.snapshot_state().copy()
        current.tick = tick
        self._history[tick] = current
        while len(self._history) > SNAPSHOT_HISTORY:
            self._history.popitem(last=False)

        for session in tuple(self.sessions.values()):
            if not session.ready or session.connection.closed:
                continue
            base_state = None
            base_view = None
            if not session.force_full:
                base_state = self._history.get(session.last_ack_tick)
                if (
                    base_state is not None
                    and base_state.tick < tick
                    and session.last_ack_tick in session.view_ticks
                ):
                    base_view = session.view_ticks[session.last_ack_tick]
                else:
                    # База не совпадает с тем, что есть у клиента.
                    base_state = None
            visible = self._visible_ids(session, current)
            view = self._filter_view(current, visible)
            base = (
                None
                if base_state is None
                else self._filter_view(base_state, base_view)
            )
            snapshot = view.build(tick, base, ack_seq=session.last_input_seq)
            session.view_ticks[tick] = (
                None if visible is None else frozenset(visible)
            )
            session.visible_objects = len(view.objects)
            self._prune_views(session, tick)
            if base is None:
                session.force_full = False
            if self._send(
                session, encode_snapshot_message(snapshot), droppable=True
            ):
                session.sent_snapshots += 1

    # -- служебное --------------------------------------------------------

    def _send(self, session: ClientSession, payload, *, droppable=False) -> bool:
        if session.connection.closed:
            return False
        try:
            return session.connection.send_payload(payload, droppable=droppable)
        except (ConnectionClosed, TransportError):
            return False

    def _reject(self, session: ClientSession, code, text: str) -> None:
        self._send(session, encode_reject(code, text))
        try:
            session.connection.flush()
        except TransportError:
            pass
        self._remove(session, text)

    def _remove(
        self, session: ClientSession, reason: str = "", *, close: bool = True
    ) -> None:
        connection = session.connection
        if self.sessions.pop(connection, None) is None:
            connection.close()
            return
        self.connections.unregister(connection)
        if session.ready:
            self.by_id.pop(session.client_id, None)
            if session.client_id == self.admin_client_id:
                self.admin_client_id = min(self.by_id) if self.by_id else 0
            hook = getattr(self.world, "on_leave", None)
            if hook is not None:
                try:
                    hook(session.client_id)
                except Exception:
                    pass
            if self.verbose:
                print(
                    f"[NET] - {session.name} (id={session.client_id})"
                    + (f": {reason}" if reason else ""),
                    flush=True,
                )
        if close:
            connection.close()

    def _check_timeouts(self, now: float) -> None:
        for session in tuple(self.sessions.values()):
            limit = IDLE_TIMEOUT if session.ready else HANDSHAKE_TIMEOUT
            if now - session.last_seen > limit:
                self._remove(session, "timeout")

    def kick(self, client_id: int, reason: str = "kicked") -> bool:
        session = self.by_id.get(int(client_id))
        if session is None:
            return False
        connection = session.connection
        self._send(
            session,
            encode_reject(RejectCode.AUTH, reason, kind=MessageType.BYE),
        )
        try:
            connection.flush()
        except (ConnectionClosed, TransportError):
            pass
        # Не закрываем сокет сразу: RST может выбросить уже отправленный BYE
        # вместе с непрочитанным вводом клиента.  Отдаём клиенту конец потока
        # (SHUT_WR), чтобы он успел прочитать причину и закрыться сам.
        connection.shutdown_write()
        self._remove(session, reason, close=False)
        if not connection.closed:
            self._closing.append((connection, time.monotonic() + 1.0))
        return True

    def _close_finished(self, now: float) -> None:
        """Закрывает соединения, которым уже отправлен ``BYE``."""

        if not self._closing:
            return
        pending: list[tuple[TcpConnection, float]] = []
        for connection, deadline in self._closing:
            if now >= deadline or connection.closed:
                connection.close()
            else:
                pending.append((connection, deadline))
        self._closing = pending

    def set_anticheat(self, mode: str) -> str:
        return self.policy.set_mode(mode)

    def _allow_script_event(self, now: float | None = None) -> bool:
        """Проверяет глобальный лимит событий скриптов.

        Лимит общий на сервер, а не на игрока или скрипт: событие — это
        широковещательная или адресная рассылка, и её стоимость зависит от
        числа клиентов.  При превышении событие отбрасывается, а счётчик
        ``script_events_dropped`` помогает заметить флуд в ``stats()``.
        """

        now = time.monotonic() if now is None else float(now)
        if now - self._script_event_window_start >= 1.0:
            self._script_event_window_start = now
            self._script_events_in_window = 0
        if self._script_events_in_window >= MAX_SCRIPT_EVENTS_PER_SEC:
            self.script_events_dropped += 1
            return False
        self._script_events_in_window += 1
        return True

    def broadcast_event(self, name: str, payload: dict | None = None) -> int:
        if not self._allow_script_event():
            return 0
        message = encode_event_message(name, payload)
        sent = 0
        for session in tuple(self.sessions.values()):
            if session.ready and self._send(session, message):
                sent += 1
        self.script_events_sent += 1
        return sent

    def send_event_to(
        self, client_id: int, name: str, payload: dict | None = None
    ) -> int:
        """Отправляет событие одному клиенту.

        Возвращает 1, если событие ушло, и 0, если адресат неизвестен, ещё не
        готов или лимит событий исчерпан.
        """

        try:
            client_id = int(client_id)
        except (TypeError, ValueError):
            return 0
        if not self._allow_script_event():
            return 0
        session = self.by_id.get(client_id)
        if session is None or not session.ready:
            return 0
        message = encode_event_message(name, payload)
        if not self._send(session, message):
            return 0
        self.script_events_sent += 1
        return 1

    def stats(self) -> dict:
        players = []
        for session in self.by_id.values():
            players.append(
                {
                    "client_id": session.client_id,
                    "name": session.name,
                    "peer": session.connection.peer,
                    "rtt_us": session.rtt_us,
                    "desyncs": session.desyncs,
                    "violations": session.violations,
                    "claims": session.claims_checked,
                    "last_error": session.last_error,
                    "pending_input": session.input_queue.pending,
                    "last_ack_tick": session.last_ack_tick,
                    "last_executed_seq": session.last_executed_seq,
                    "commands": session.commands_received,
                    "snapshots": session.sent_snapshots,
                    "visible_objects": getattr(
                        session, "visible_objects", 0
                    ),
                    "bytes_in": session.connection.bytes_in,
                    "bytes_out": session.connection.bytes_out,
                    "dropped_frames": session.connection.dropped,
                }
            )
        return {
            "tick": self._last_sim_tick,
            "players": players,
            "clients": len(players),
            "max_players": self.max_players,
            "anticheat": self.policy.mode,
            "aoi_radius": self.aoi_radius,
            "dropped_ticks": self.dropped_ticks,
            "history": len(self._history),
            "script_events_sent": self.script_events_sent,
            "script_events_dropped": self.script_events_dropped,
            "script_events_limit": MAX_SCRIPT_EVENTS_PER_SEC,
        }
