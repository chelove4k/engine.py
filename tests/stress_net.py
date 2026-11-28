"""Нагрузочный тест сетевого сервера (этап M4).

Раннер, как и ``tests/stress_test.py``, намеренно не называется ``test_*.py``,
поэтому обычный ``unittest discover`` его не запускает.

Запуск из корня проекта (или из любого каталога):

    python tests/stress_net.py
    python tests/stress_net.py --players 8 --duration 30
    python tests/stress_net.py --players 8 --duration 300      # soak из docs
    python tests/stress_net.py --players 4 --duration 10 --profile
    python tests/stress_net.py --players 4 --duration 20 --claims
    python tests/stress_net.py --players 8 --aoi-radius 0      # без AOI

Боты подключаются к настоящему ``GameServer`` в фоновом потоке, шлют ввод
~100 Гц и принимают снапшоты.  Статические объекты разнесены по оси X, чтобы
зона интереса (``--aoi-radius``) реально отсекала часть мира.  В конце
печатается отчёт: достигнутый тик/с, ``dropped_ticks``, CPU, RTT, трафик,
снапшоты, коррекции, видимые объекты и разбивка времени тика по фазам.
С ``--profile`` серверный цикл дополнительно снимается ``cProfile`` (он
замедляет прогон — это отдельный режим диагностики).

Код возврата ``0``, если все проверки прошли; иначе ``1``.  Успешный прогон
заканчивается строкой ``ALL_STRESS_OK`` (как и ядерный раннер).
"""

from __future__ import annotations

import argparse
import math
import os
import sys
import threading
import time
import traceback
from pathlib import Path


PROJECT_DIR = Path(__file__).resolve().parents[1]
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

from net.client import NetClient  # noqa: E402
from net.config import SNAPSHOT_HZ, TICK_RATE  # noqa: E402
from net.keys import unpack_keys  # noqa: E402
from net.protocol import make_input_frame, state_crc  # noqa: E402
from net.server import GameServer  # noqa: E402
from net.state import ObjectState, SnapshotState  # noqa: E402

# Общие датаклассы отчёта берём у ядерного раннера, чтобы формат совпадал.
try:  # запуск как модуль: python -m tests.stress_net
    from tests.stress_test import (  # noqa: E402
        Check,
        Metric,
        ScenarioResult,
        _percentile,
        print_report,
        write_report,
    )
except ImportError:  # запуск файлом: python tests/stress_net.py
    from stress_test import (  # noqa: E402
        Check,
        Metric,
        ScenarioResult,
        _percentile,
        print_report,
        write_report,
    )


# Наборы клавиш для ботов: цикл из восьми направлений.  Так движение
# непрерывное и разное у ботов, но без тригонометрии на каждый кадр.
_KEY_PATTERN = (
    frozenset(),
    frozenset({"D"}),
    frozenset({"D", "W"}),
    frozenset({"W"}),
    frozenset({"W", "A"}),
    frozenset({"A"}),
    frozenset({"A", "S"}),
    frozenset({"S"}),
    frozenset({"S", "D"}),
)

# Одна единица мира за тик — как в интеграционных тестах: заявки и сервер
# двигают объект по одному правилу.
PLAYER_STEP = 1.0
EXTRA_ID_BASE = 1_000_000
# Шаг между статическими объектами по X.  При радиусе AOI 512 из 100 объектов
# в зону интереса попадает лишь небольшая часть — так видно выигрыш фильтра.
EXTRA_SPACING = 64.0


class _StressWorld:
    """Мир для нагрузочного теста: один объект на игрока плюс статика.

    ``extra_objects`` — реплицируемые объекты без владельца, разнесённые по
    оси X.  Они медленно колеблются, поэтому попадают в каждый
    дельта-снапшот.  С радиусом AOI больше нуля клиент получает только
    ближайшие из них.
    """

    def __init__(self, extra_objects: int = 0):
        self.objects: dict[int, ObjectState] = {}
        self.owners: dict[int, int] = {}
        self.names: dict[int, str] = {}
        self._extra: list[tuple[int, float, float, float]] = []
        for index in range(max(0, int(extra_objects))):
            render_id = EXTRA_ID_BASE + index
            base_x = float(index) * EXTRA_SPACING
            base_y = 0.0
            self.objects[render_id] = ObjectState(
                "None", 1.0, base_x, base_y, 0.0
            )
            # render_id, base_x, base_y, фаза колебания
            self._extra.append((render_id, base_x, base_y, index * 0.37))

    # -- жизненный цикл ----------------------------------------------------

    def set_player_name(self, client_id: int, name: str) -> None:
        self.names[int(client_id)] = name

    def on_join(self, client_id: int) -> None:
        client_id = int(client_id)
        self.owners[client_id] = client_id
        self.objects[client_id] = ObjectState("player.png", 2.0, 0.0, 0.0, 0.0)

    def on_leave(self, client_id: int) -> None:
        client_id = int(client_id)
        self.owners.pop(client_id, None)
        self.objects.pop(client_id, None)

    def on_client_command(self, event) -> None:
        pass

    def render_id_for(self, client_id: int) -> int:
        return int(client_id)

    # -- симуляция ---------------------------------------------------------

    @staticmethod
    def movement(keys) -> tuple[float, float]:
        """Правило движения, общее для сервера и предсказания бота."""

        dx = PLAYER_STEP if "D" in keys else (-PLAYER_STEP if "A" in keys else 0.0)
        dy = PLAYER_STEP if "W" in keys else (-PLAYER_STEP if "S" in keys else 0.0)
        return dx, dy

    def apply_input(self, client_id: int, frame, tick: int) -> None:
        state = self.objects.get(int(client_id))
        if state is None:
            return
        dx, dy = self.movement(unpack_keys(frame.keys, frame.extra_keys))
        state.x += dx
        state.y += dy

    def step(self, tick: int) -> None:
        for render_id, base_x, base_y, phase in self._extra:
            state = self.objects.get(render_id)
            if state is not None:
                state.x = base_x + math.sin(tick * 0.05 + phase) * 4.0

    # -- снапшоты ----------------------------------------------------------

    def snapshot_state(self) -> SnapshotState:
        snapshot = SnapshotState()
        for render_id, item in self.objects.items():
            snapshot.put(
                render_id,
                ObjectState(
                    item.sprite,
                    item.layer,
                    item.x,
                    item.y,
                    item.rotation,
                    item.scale,
                    item.alpha,
                ),
            )
        return snapshot

    def object_state(self, render_id: int) -> ObjectState | None:
        return self.objects.get(int(render_id))

    def owner_of(self, render_id: int):
        return self.owners.get(int(render_id))


class _PhaseProfiler:
    """Суммарное время и число вызовов одной фазы тика."""

    __slots__ = ("total", "count", "samples")

    def __init__(self):
        self.total = 0.0
        self.count = 0
        self.samples: list[float] = []

    def add(self, seconds: float, keep_sample: bool = False) -> None:
        self.total += seconds
        self.count += 1
        if keep_sample:
            self.samples.append(seconds)

    @property
    def average_ms(self) -> float:
        return (self.total / self.count * 1000.0) if self.count else 0.0


def _instrument(server: GameServer, world) -> dict[str, _PhaseProfiler]:
    """Оборачивает фазы тика, не меняя логику сервера."""

    phases = {
        "apply_inputs": _PhaseProfiler(),
        "world_step": _PhaseProfiler(),
        "validate_claims": _PhaseProfiler(),
        "broadcast_snapshot": _PhaseProfiler(),
    }

    def wrap(target, attribute: str, key: str, keep_sample: bool = False) -> None:
        original = getattr(target, attribute)

        def timed(*args, **kwargs):
            started = time.perf_counter()
            try:
                return original(*args, **kwargs)
            finally:
                phases[key].add(
                    time.perf_counter() - started, keep_sample
                )

        setattr(target, attribute, timed)

    wrap(server, "_apply_inputs", "apply_inputs")
    wrap(world, "step", "world_step")
    wrap(server, "_validate_claims", "validate_claims")
    wrap(server, "_broadcast_snapshot", "broadcast_snapshot", True)
    return phases


class _ServerThread:
    """Держит ``GameServer`` в фоновом потоке; ошибки поднимает наружу."""

    def __init__(self, server: GameServer, poll_interval: float, profile: bool):
        self.server = server
        self.poll_interval = poll_interval
        self.profile = profile
        self.error: BaseException | None = None
        self.profiler = None
        self.thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        try:
            if not self.profile:
                self.server.run_forever(self.poll_interval)
                return
            import cProfile

            profiler = cProfile.Profile()
            profiler.enable()
            try:
                self.server.run_forever(self.poll_interval)
            finally:
                profiler.disable()
            self.profiler = profiler
        except BaseException as error:  # тест должен увидеть сбой
            self.error = error

    def start(self) -> "_ServerThread":
        self.thread.start()
        return self

    def stop(self) -> None:
        try:
            self.server.submit(self.server.stop)
        except Exception:
            self.server.stop()
        self.thread.join(timeout=5.0)
        if self.thread.is_alive():
            self.server.stop()
            self.thread.join(timeout=3.0)
        if self.error is not None:
            raise self.error


class _Bot:
    """Клиент-бот: шлёт ввод и, при желании, предсказывает свою позицию."""

    def __init__(self, client: NetClient, index: int, claims: bool):
        self.client = client
        self.index = index
        self.claims = claims
        self.render_id = int(client.owner_render_id or 0)
        # Локальное предсказание стартует с точки спавна мира — (0, 0).
        self.px = 0.0
        self.py = 0.0
        self.accumulator = 0.0
        self.last_time = time.perf_counter()
        self.frames_sent = 0
        self.snapshots = 0
        self.last_snapshot_tick = 0
        self.corrections = 0
        self.rtt_samples: list[float] = []
        self.last_ping = 0.0

    def keys(self) -> frozenset:
        return _KEY_PATTERN[(self.frames_sent // 12 + self.index) % len(_KEY_PATTERN)]

    def send_frames(self, now: float) -> None:
        self.accumulator += max(0.0, now - self.last_time)
        self.last_time = now
        frames = int(self.accumulator * TICK_RATE)
        if frames <= 0:
            return
        self.accumulator -= frames / TICK_RATE
        # Не копим очередь на сервере, если драйвер отстал.
        for _ in range(min(frames, 3)):
            keys = self.keys()
            claims = ()
            if self.claims and self.render_id:
                claims = ((
                    self.render_id,
                    self.px,
                    self.py,
                    0.0,
                    state_crc(self.px, self.py, 0.0),
                ),)
            self.client.send_input(
                make_input_frame(0, 0, keys, claims=claims)
            )
            if claims:
                dx, dy = _StressWorld.movement(keys)
                self.px += dx
                self.py += dy
            self.frames_sent += 1

    def pump(self, now: float) -> None:
        self.client.pump(0.0)
        if self.client.last_snapshot_tick > self.last_snapshot_tick:
            self.last_snapshot_tick = self.client.last_snapshot_tick
            self.snapshots += 1
        self.corrections += len(self.client.drain_corrections())
        if now - self.last_ping >= 0.5:
            self.last_ping = now
            self.client.ping()
            self.rtt_samples.append(float(self.client.rtt_us))


def _drive(bots: list[_Bot], duration: float) -> None:
    """Крутит всех ботов ~1000 раз в секунду, пока не истечёт время."""

    deadline = time.perf_counter() + duration
    period = 0.001
    next_wake = time.perf_counter()
    while True:
        now = time.perf_counter()
        if now >= deadline:
            break
        for bot in bots:
            bot.send_frames(now)
            bot.pump(now)
        next_wake += period
        remaining = next_wake - time.perf_counter()
        if remaining > 0:
            time.sleep(remaining)
        else:
            # Драйвер отстал: не устраиваем лавину догоняющих кадров.
            next_wake = time.perf_counter()


def _take_stats(server: GameServer, timeout: float = 3.0) -> dict:
    """Снимает ``stats()`` в серверном потоке, чтобы не читать словари гонкой."""

    holder: dict = {}
    done = threading.Event()

    def collect() -> None:
        try:
            holder["stats"] = server.stats()
        finally:
            done.set()

    server.submit(collect)
    if not done.wait(timeout):
        return {}
    return holder.get("stats", {})


def run_network(args) -> ScenarioResult:
    """Один прогон: сервер + ``--players`` ботов заданное время."""

    result = ScenarioResult("network")
    players = max(1, int(args.players))
    duration = max(1.0, float(args.duration))
    extra_objects = max(0, int(args.objects))

    world = _StressWorld(extra_objects)
    server = GameServer(
        "127.0.0.1",
        0,
        max_players=players,
        world=world,
        verbose=False,
        aoi_radius=max(0.0, float(args.aoi_radius)),
    )
    phases = _instrument(server, world)
    runner = _ServerThread(server, max(0.0005, args.poll_ms / 1000.0), args.profile)
    runner.start()

    bots: list[_Bot] = []
    try:
        for index in range(players):
            client = NetClient(
                "127.0.0.1", server.port, name=f"bot{index + 1}"
            )
            client.connect()
            bots.append(_Bot(client, index, args.claims))

        # Первый снапшот и регистрация owner-объекта.
        warmup_deadline = time.perf_counter() + 5.0
        while time.perf_counter() < warmup_deadline:
            ready = True
            for bot in bots:
                bot.client.pump(0.0)
                if not bot.client.state.objects:
                    ready = False
            if ready:
                break
            time.sleep(0.005)

        result.check(
            "clients_connected",
            all(bot.client.connected for bot in bots),
            f"{len(bots)} ботов",
        )

        tick_start = server.tick
        cpu_start = time.process_time()
        wall_start = time.perf_counter()
        _drive(bots, duration)
        wall_elapsed = time.perf_counter() - wall_start
        cpu_elapsed = time.process_time() - cpu_start
        tick_end = server.tick

        stats = _take_stats(server)
        connected_end = all(bot.client.connected for bot in bots)
        result.check(
            "clients_stay_connected",
            connected_end,
            "все боты живы в конце прогона",
        )
    finally:
        for bot in bots:
            try:
                bot.client.close()
            except Exception:
                pass
        runner.stop()

    # -- метрики -----------------------------------------------------------

    achieved = (tick_end - tick_start) / wall_elapsed if wall_elapsed > 0 else 0.0
    deficit = max(0.0, (TICK_RATE - achieved) / TICK_RATE * 100.0)
    cpu_pct = cpu_elapsed / wall_elapsed * 100.0 if wall_elapsed > 0 else 0.0

    result.metric("players", players, "шт")
    result.metric("extra_objects", extra_objects, "шт")
    result.metric("duration", wall_elapsed, "s")
    result.metric("tick.target", TICK_RATE, "Гц")
    result.metric("tick.achieved", achieved, "Гц")
    result.metric("tick.deficit", deficit, "%")
    result.metric("dropped_ticks", float(stats.get("dropped_ticks", 0)), "шт")
    result.metric("server.cpu", cpu_pct, "% ядра")

    for key, phase in phases.items():
        unit = "ms/снапшот" if key == "broadcast_snapshot" else "ms/тик"
        result.metric(f"phase.{key}", phase.average_ms, unit)
    snapshot_samples = phases["broadcast_snapshot"].samples
    result.metric(
        "phase.broadcast_snapshot_p95",
        _percentile(snapshot_samples, 95) * 1000.0,
        "ms",
    )

    frames_sent = sum(bot.frames_sent for bot in bots)
    snapshots_received = sum(bot.snapshots for bot in bots)
    corrections = sum(bot.corrections for bot in bots)
    result.metric(
        "input.rate_per_bot",
        frames_sent / wall_elapsed / players if wall_elapsed > 0 else 0.0,
        "Гц",
    )
    result.metric(
        "snapshots.received_per_bot",
        snapshots_received / wall_elapsed / players if wall_elapsed > 0 else 0.0,
        "Гц",
    )
    result.metric("corrections", float(corrections), "шт")

    server_players = stats.get("players", [])
    bytes_in = sum(item.get("bytes_in", 0) for item in server_players)
    bytes_out = sum(item.get("bytes_out", 0) for item in server_players)
    result.metric(
        "traffic.in", bytes_in / 1024.0 / wall_elapsed if wall_elapsed else 0.0,
        "КиБ/с",
    )
    result.metric(
        "traffic.out", bytes_out / 1024.0 / wall_elapsed if wall_elapsed else 0.0,
        "КиБ/с",
    )
    result.metric(
        "traffic.out_per_bot",
        bytes_out / 1024.0 / wall_elapsed / players if wall_elapsed else 0.0,
        "КиБ/с",
    )
    result.metric(
        "desyncs", float(sum(item.get("desyncs", 0) for item in server_players)),
        "шт",
    )
    result.metric("aoi.radius", float(server.aoi_radius), "ед. мира")
    visible_total = sum(
        item.get("visible_objects", 0) for item in server_players
    )
    result.metric(
        "aoi.visible_per_bot",
        visible_total / len(server_players) if server_players else 0.0,
        "шт",
    )

    rtt_samples = [ms for bot in bots for ms in bot.rtt_samples if ms > 0]
    result.metric("rtt.p50", _percentile(rtt_samples, 50) / 1000.0, "ms")
    result.metric("rtt.p95", _percentile(rtt_samples, 95) / 1000.0, "ms")

    # -- проверки ----------------------------------------------------------

    result.check(
        "tick_rate_ok",
        achieved >= TICK_RATE * 0.95,
        f"{achieved:.1f} из {TICK_RATE} Гц",
    )
    result.check(
        "no_dropped_ticks",
        int(stats.get("dropped_ticks", 1)) == 0,
        f"dropped_ticks={stats.get('dropped_ticks')}",
    )
    expected_snapshots = SNAPSHOT_HZ * wall_elapsed * 0.5
    min_snapshots = min((bot.snapshots for bot in bots), default=0)
    result.check(
        "snapshots_delivered",
        min_snapshots >= expected_snapshots,
        f"минимум {min_snapshots} при ожидании >= {expected_snapshots:.0f}",
    )
    result.check(
        "cpu_ok",
        cpu_pct <= args.cpu_limit,
        f"{cpu_pct:.1f}% ядра при лимите {args.cpu_limit:.1f}%",
    )

    if runner.profiler is not None:
        print("\n=== cProfile серверного цикла (top-25 по tottime) ===")
        import pstats

        pstats.Stats(runner.profiler).sort_stats("tottime").print_stats(25)

    return result


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Нагрузочный тест сетевого сервера: боты, ввод, снапшоты.",
    )
    parser.add_argument(
        "--players", type=int, default=8,
        help="число ботов-клиентов (по умолчанию: 8)",
    )
    parser.add_argument(
        "--duration", type=float, default=30.0,
        help="длительность прогона, с (по умолчанию: 30; для soak — 300)",
    )
    parser.add_argument(
        "--objects", type=int, default=100,
        help="реплицируемых объектов без владельца (по умолчанию: 100)",
    )
    parser.add_argument(
        "--aoi-radius", type=float, default=512.0,
        help="радиус зоны интереса в единицах мира; 0 — без фильтра "
             "(по умолчанию: 512)",
    )
    parser.add_argument(
        "--claims", action="store_true",
        help="боты шлют предсказанные заявки (проверяет античит-путь)",
    )
    parser.add_argument(
        "--poll-ms", type=float, default=1.0,
        help="таймаут select серверного цикла, мс (по умолчанию: 1.0)",
    )
    parser.add_argument(
        "--cpu-limit", type=float, default=50.0,
        help="порог CPU сервера, %% одного ядра (по умолчанию: 50)",
    )
    parser.add_argument(
        "--profile", action="store_true",
        help="снять cProfile серверного цикла (замедляет прогон)",
    )
    parser.add_argument(
        "--json", type=Path, default=None,
        help="записать JSON-отчёт по этому пути",
    )
    return parser


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    print(
        f"[net-stress] {args.players} ботов, {args.objects} объектов, "
        f"{args.duration:.0f} с ...",
        flush=True,
    )
    started = time.perf_counter()
    try:
        result = run_network(args)
    except Exception:
        result = ScenarioResult("network", error=traceback.format_exc())
    result.duration = time.perf_counter() - started

    print_report([result])

    if args.json is not None:
        write_report(args.json, [result], args)
    return 0 if result.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
