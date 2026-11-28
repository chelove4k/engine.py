"""Скриптовый фасад сетевой роли — ``self.Net``.

Скрипты не знают, в каком процессе они выполняются (``Stream`` на сервере,
клиенте или в одиночной игре).  Этот класс даёт им единый набор свойств и
единственный канал наружу — :meth:`send_event`.

На сервере событие попадает в очередь, которую читает ``EngineWorld``:
``GameServer`` рассылает его клиентам сообщением ``EVENT``.  На клиенте и в
одиночной игре событие сразу уходит в ``render_in_stream`` командой
``engine_event`` и обрабатывается локальным рендерером.  Благодаря этому
звук и UI-события работают одинаково во всех трёх режимах.  Прикладные
события (кроме служебных ``audio.*``/``engine.*``) рендерер передаёт
локальным скриптам в ``on_event(name, payload)``.
"""

from __future__ import annotations


class ScriptNet:
    """Сетевая роль, видимая скрипту.

    ``send`` — вызываемый объект ``(name, payload)``, который знает, куда
    доставить событие в текущем процессе.  Если он не задан (например, в
    юнит-тестах), события просто отбрасываются.
    """

    def __init__(
        self,
        *,
        role: str = "solo",
        player_id: int | None = None,
        owner_render_id: int = 0,
        player_count: int | None = None,
        max_players: int | None = None,
        player_count_provider=None,
        send=None,
        send_to=None,
        spawn=None,
    ):
        self._role = str(role or "solo").lower()
        self._player_id = None if player_id is None else int(player_id)
        self._owner_render_id = int(owner_render_id or 0)
        self._player_count = (
            None if player_count is None else max(0, int(player_count))
        )
        self._max_players = (
            None if max_players is None else max(0, int(max_players))
        )
        self._player_count_provider = player_count_provider
        self._send = send
        self._send_to = send_to
        self._spawn = spawn

    # -- роль -------------------------------------------------------------

    @property
    def role(self) -> str:
        """``solo``, ``server`` или ``client``."""

        return self._role

    @property
    def is_server(self) -> bool:
        return self._role == "server"

    @property
    def is_client(self) -> bool:
        return self._role == "client"

    @property
    def is_solo(self) -> bool:
        return self._role == "solo"

    @property
    def is_online(self) -> bool:
        return self._role in ("server", "client")

    @property
    def player_id(self) -> int | None:
        """Идентификатор игрока на клиенте; на сервере — ``None``."""

        return self._player_id

    @property
    def owner_render_id(self) -> int:
        """``render_id`` объекта, которым управляет этот клиент."""

        return self._owner_render_id

    def set_owner_render_id(self, render_id) -> int:
        """Обновляет владельца после серверной смены сцены.

        Сервер выдаёт новые ``render_id`` и новый owner-слот уже подключённому
        игроку.  Скриптовые процессы при этом не перезапускаются, поэтому
        значение живёт в одном объекте ``ScriptNet`` и обновляется на месте:
        так его видят и уже работающие скрипты, и те, что будут созданы после
        регистрации новой сцены.
        """

        try:
            self._owner_render_id = int(render_id or 0)
        except (TypeError, ValueError):
            self._owner_render_id = 0
        return self._owner_render_id

    @property
    def player_count(self) -> int:
        """Число игроков.

        На сервере это количество подключённых игроков, в одиночной игре —
        1.  Клиент не получает точный список игроков, поэтому для него
        возвращается лимит сессии (``max_players``).
        """

        provider = self._player_count_provider
        if provider is not None:
            try:
                return max(0, int(provider()))
            except Exception:
                pass
        if self._player_count is not None:
            return self._player_count
        if self._role == "server":
            return 0
        if self._max_players:
            return self._max_players
        return 1

    @property
    def max_players(self) -> int:
        return self._max_players or self.player_count

    # -- владение ---------------------------------------------------------

    def is_owner(self, target) -> bool:
        """Управляет ли этот клиент указанным объектом.

        ``target`` — ``GameObject``, ``render_id`` или объект с атрибутом
        ``_render_id`` / ``render_id``.  На сервере понятие «этот клиент»
        отсутствует, поэтому всегда возвращается ``False``.
        """

        if self._owner_render_id <= 0:
            return False
        render_id = _render_id_of(target)
        return render_id is not None and render_id == self._owner_render_id

    # -- события ----------------------------------------------------------

    def send_event(self, name: str, payload: dict | None = None) -> bool:
        """Отправить именованное событие.

        На сервере событие уходит всем подключённым клиентам.  На клиенте и
        в одиночной игре оно обрабатывается локально.  Возвращает ``True``,
        если событие принято транспортом.

        На клиенте и в одиночной игре прикладное событие (кроме служебных
        ``audio.*``/``engine.*``) получают все скрипты процесса в
        ``on_event(name, payload)``, включая отправителя.
        """

        if not isinstance(name, str) or not name:
            raise ValueError("имя события должно быть непустой строкой")
        if payload is None:
            payload = {}
        elif not isinstance(payload, dict):
            payload = {"value": payload}
        sender = self._send
        if sender is None:
            return False
        sender(name, payload)
        return True

    def send_event_to(
        self, player_id: int, name: str, payload: dict | None = None
    ) -> bool:
        """Отправить событие только одному игроку.

        На сервере событие получает клиент ``player_id`` (``client_id`` из
        ``HELLO``), остальные клиенты его не видят.  На клиенте и в одиночной
        игре адресата в другом процессе нет, поэтому событие доставляется
        локально — так же, как :meth:`send_event`.

        Возвращает ``True``, если событие принято транспортом.  На сервере
        неизвестный ``player_id`` тоже даёт ``False``: событие отбрасывается.
        """

        if not isinstance(name, str) or not name:
            raise ValueError("имя события должно быть непустой строкой")
        try:
            target = int(player_id)
        except (TypeError, ValueError):
            raise ValueError("player_id должен быть целым числом") from None
        if target <= 0:
            raise ValueError("player_id должен быть положительным")
        if payload is None:
            payload = {}
        elif not isinstance(payload, dict):
            payload = {"value": payload}

        if not self.is_server:
            # В процессе клиента/одиночной игры адресат один — все его
            # скрипты.  Отдельный путь нужен только серверу с несколькими
            # сессиями.
            sender = self._send
            if sender is None:
                return False
            sender(name, payload)
            return True

        sender = self._send_to
        if sender is None:
            return False
        return bool(sender(target, name, payload))

    def spawn_for(self, player_id: int, data) -> object:
        """Создать объект и закрепить его за игроком ``player_id``.

        Доступно только серверному скрипту: объект создаётся в процессе
        симуляции, поэтому его сразу видит авторитетная логика.  ``data`` —
        то же, что принимает :func:`pyengine.create_object`: JSON-строка,
        ``dict`` или список объектов.

        Сервер выдаёт объекту ``render_id``, добавляет его в снапшоты (если в
        ``scripting.network`` включена репликация) и привязывает ввод игрока.
        При ``prediction=owner`` владелец получает определение объекта и
        создаёт локальную копию с тем же ``render_id``: такой объект
        предсказывается локально, а не приходит только снапшотом.
        """

        if not self.is_server:
            raise RuntimeError("spawn_for доступен только серверному скрипту")
        try:
            target = int(player_id)
        except (TypeError, ValueError):
            raise ValueError("player_id должен быть целым числом") from None
        if target <= 0:
            raise ValueError("player_id должен быть положительным")
        spawn = self._spawn
        if spawn is None:
            raise RuntimeError("spawn_for недоступен: нет процесса симуляции")
        return spawn(target, data)

    def __repr__(self) -> str:
        return (
            f"ScriptNet(role={self._role!r}, player_id={self._player_id!r}, "
            f"owner_render_id={self._owner_render_id})"
        )


def _render_id_of(target) -> int | None:
    if isinstance(target, int):
        return target
    if isinstance(target, str):
        try:
            return int(target)
        except ValueError:
            return None
    if isinstance(target, dict):
        value = target.get("render_id")
    else:
        value = getattr(target, "_render_id", None)
        if value is None:
            value = getattr(target, "render_id", None)
    try:
        render_id = int(value)
    except (TypeError, ValueError):
        return None
    return render_id or None
