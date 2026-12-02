"""Звук: менеджер рендерера, источники и скриптовый прокси.

Модуль намеренно не импортирует ``arcade`` на уровне модуля.  Скрипты живут
в процессе симуляции, где окно и аудиоустройство не нужны; импорт ``arcade``
там был бы лишней зависимостью и мог бы инициализировать медиа-подсистему.
``AudioManager`` подтягивает ``arcade`` лениво при первом реальном
воспроизведении.

Скрипты работают с :class:`ScriptAudio`.  Он не проигрывает звук сам, а
превращает вызов в событие ``audio.play`` / ``audio.music`` и отправляет его
через ``self.Net``.  На сервере событие уходит клиентам, на клиенте и в
одиночной игре — локальному рендереру.  Поэтому один и тот же скрипт
одинаково звучит во всех режимах.

Позиционный звук устроен так же: скрипт передаёт :class:`SoundSource` (или
позицию), источник целиком уезжает в payload события.  Каждый клиент считает
затухание и панораму относительно *своего* слушателя — камеры.  Поэтому один
и тот же broadcast корректно звучит для всех игроков.
"""

from __future__ import annotations

import math
from pathlib import Path

# Расширения, которые ищутся для логических имён и нормальных ассетов.
# Порядок важен: при равном имени выигрывает более «лёгкий» формат.
AUDIO_EXTENSIONS = (".ogg", ".opus", ".mp3", ".flac", ".wav", ".m4a")

# Куда смотрит поиск логического имени вроде ``"shot"``.
SOUND_DIRS = ("access/resources/sounds", "access/resources")

DEFAULT_MIN_DISTANCE = 0.0
DEFAULT_MAX_DISTANCE = 512.0
DEFAULT_ROLLOFF = 1.0


def _resolve(path) -> str:
    """Приводит путь к виду, понятному ``arcade.load_sound``.

    Поддерживаются три формы: абсолютный путь, путь от каталога проекта и
    логическое имя (``"shot"`` или ``"shot.wav"``), которое ищется в
    :data:`SOUND_DIRS` по :data:`AUDIO_EXTENSIONS`.  Благодаря этому игру
    можно наполнять обычными OGG/MP3/FLAC, не переписывая скрипты.
    """

    text = str(path)
    if not text:
        raise ValueError("путь к звуку не может быть пустым")
    # ``:resources:`` и другие resource-маркеры обрабатывает сам Arcade.
    if text.startswith(":"):
        return text
    candidate = Path(text).expanduser()
    from .config import resolve_project_path

    resolved = (
        candidate if candidate.is_absolute() else resolve_project_path(candidate)
    )
    if resolved.is_file():
        return str(resolved)

    suffix = candidate.suffix.lower()
    logical = candidate.stem if suffix in AUDIO_EXTENSIONS else candidate.name
    if logical:
        for directory in SOUND_DIRS:
            base = resolve_project_path(directory)
            if not base.is_dir():
                continue
            for extension in AUDIO_EXTENSIONS:
                probe = base / f"{logical}{extension}"
                if probe.is_file():
                    return str(probe)
    # Не нашли — возвращаем исходный путь: загрузчик закэширует ошибку.
    return str(resolved)


def _xy_from(value):
    """Достаёт ``(x, y)`` из пары, вектора, объекта или словаря."""

    if value is None:
        return None
    if isinstance(value, (tuple, list)):
        if len(value) < 2:
            return None
        try:
            return float(value[0]), float(value[1])
        except (TypeError, ValueError):
            return None
    if isinstance(value, dict):
        if "x" in value and "y" in value:
            try:
                return float(value["x"]), float(value["y"])
            except (TypeError, ValueError):
                return None
        for key in ("position", "pos"):
            if key in value:
                return _xy_from(value[key])
        return None
    # GameObject: позиция живёт в визуальной части.
    visual = getattr(value, "Visual", None)
    if visual is not None:
        found = _xy_from(visual)
        if found is not None:
            return found
    position = getattr(value, "position", None)
    if position is not None and position is not value:
        found = _xy_from(position)
        if found is not None:
            return found
    x = getattr(value, "x", None)
    y = getattr(value, "y", None)
    if x is None or y is None:
        return None
    try:
        return float(x), float(y)
    except (TypeError, ValueError):
        return None


class SoundSource:
    """Позиционный источник звука в мировых координатах.

    Громкость считается по расстоянию до слушателя (камеры): внутри
    ``min_distance`` — полная, дальше линейно падает до нуля на
    ``max_distance``.  ``rolloff`` — степень кривой: ``1.0`` линейно,
    больше — быстрее затухает, ``0.0`` — без затухания.  Панорама — по
    направлению на источник.
    """

    __slots__ = ("x", "y", "min_distance", "max_distance", "rolloff")

    def __init__(
        self,
        x: float = 0.0,
        y: float = 0.0,
        min_distance=None,
        max_distance=None,
        rolloff=None,
    ):
        self.x = float(x)
        self.y = float(y)
        self.min_distance = (
            DEFAULT_MIN_DISTANCE
            if min_distance is None
            else max(0.0, float(min_distance))
        )
        maximum = (
            DEFAULT_MAX_DISTANCE
            if max_distance is None
            else max(0.0, float(max_distance))
        )
        self.max_distance = max(self.min_distance, maximum)
        self.rolloff = (
            DEFAULT_ROLLOFF if rolloff is None else max(0.0, float(rolloff))
        )

    def distance_to(self, listener):
        point = _xy_from(listener)
        if point is None:
            return None
        return math.hypot(self.x - point[0], self.y - point[1])

    def gain_to(self, listener) -> float:
        """Множитель громкости ``0.0..1.0`` для слушателя."""

        distance = self.distance_to(listener)
        if distance is None:
            return 1.0
        if distance <= self.min_distance:
            return 1.0
        span = self.max_distance - self.min_distance
        if span <= 0.0 or distance >= self.max_distance:
            return 0.0
        ratio = (self.max_distance - distance) / span
        ratio = max(0.0, min(1.0, ratio))
        if self.rolloff == 0.0:
            return 1.0
        return ratio ** self.rolloff

    def pan_to(self, listener) -> float:
        """Панорама ``-1.0..1.0`` по направлению от слушателя."""

        point = _xy_from(listener)
        if point is None:
            return 0.0
        dx = self.x - point[0]
        dy = self.y - point[1]
        distance = math.hypot(dx, dy)
        if distance <= 1e-9:
            return 0.0
        return max(-1.0, min(1.0, dx / distance))

    def to_payload(self) -> dict:
        return {
            "x": self.x,
            "y": self.y,
            "min_distance": self.min_distance,
            "max_distance": self.max_distance,
            "rolloff": self.rolloff,
        }

    @classmethod
    def from_value(
        cls,
        value,
        *,
        min_distance=None,
        max_distance=None,
        rolloff=None,
    ):
        """Строит источник из пары, вектора, объекта или payload-словаря."""

        if value is None:
            return None
        if isinstance(value, cls):
            if min_distance is None and max_distance is None and rolloff is None:
                return value
            return cls(
                value.x,
                value.y,
                value.min_distance if min_distance is None else min_distance,
                value.max_distance if max_distance is None else max_distance,
                value.rolloff if rolloff is None else rolloff,
            )
        point = _xy_from(value)
        if point is None:
            return None
        defaults = value if isinstance(value, dict) else {}
        if min_distance is None:
            min_distance = defaults.get("min_distance")
        if max_distance is None:
            max_distance = defaults.get("max_distance")
        if rolloff is None:
            rolloff = defaults.get("rolloff")
        return cls(
            point[0],
            point[1],
            min_distance=min_distance,
            max_distance=max_distance,
            rolloff=rolloff,
        )

    # Удобный псевдоним для кода рендерера.
    coerce = from_value


class AudioManager:
    """Кэш звуков и активных проигрывателей на стороне рендерера."""

    MAX_PLAYERS_PER_SOUND = 32

    def __init__(self):
        self._sounds: dict[str, object] = {}
        self._players: dict[str, list] = {}
        self._failed: set[str] = set()
        self._music = None
        self._music_path: str | None = None
        self._volume = 1.0
        # Слушатель — камера текущего клиента.  Позиционные голоса
        # пересчитываются при его движении, поэтому у каждого клиента
        # громкость своя, хотя событие пришло одно на всех.
        self._listener = (0.0, 0.0)
        self._spatial = True
        self._voices: list[dict] = []

    # -- загрузка ---------------------------------------------------------

    def _load(self, path):
        try:
            key = _resolve(path)
        except (TypeError, ValueError):
            return None, None
        sound = self._sounds.get(key)
        if sound is not None:
            return key, sound
        if key in self._failed:
            return key, None
        try:
            import arcade

            sound = arcade.load_sound(key, streaming=False)
        except Exception:
            self._failed.add(key)
            return key, None
        self._sounds[key] = sound
        return key, sound

    # -- эффекты ----------------------------------------------------------

    def play(
        self,
        path,
        volume: float = 1.0,
        pan: float = 0.0,
        loop: bool = False,
        speed: float = 1.0,
        source=None,
        spatial: bool = False,
    ):
        """Проигрывает звук и возвращает плеер (или ``None``).

        ``source`` принимает :class:`SoundSource`, позицию, ``Vector2`` или
        объект с ``Visual.position``.  ``spatial=True`` включает затухание и
        панораму относительно текущего слушателя; без источника флаг
        игнорируется.
        """

        key, sound = self._load(path)
        if sound is None:
            return None
        base_volume = _clamp(volume)
        base_pan = _clamp(pan, -1.0, 1.0)
        position = SoundSource.from_value(source)
        positional = bool(spatial) and position is not None and self._spatial
        gain = 1.0
        voice_pan = base_pan
        if positional:
            gain = position.gain_to(self._listener)
            # Полностью неслышимый источник не тратит голос.
            if gain <= 0.0:
                return None
            voice_pan = _clamp(
                base_pan + position.pan_to(self._listener), -1.0, 1.0
            )
        try:
            player = sound.play(
                volume=_clamp(base_volume * gain) * self._volume,
                pan=voice_pan,
                loop=bool(loop),
                speed=max(0.01, float(speed)),
            )
        except Exception:
            return None
        players = self._players.setdefault(key, [])
        players.append(player)
        if positional:
            self._voices.append({
                "key": key,
                "sound": sound,
                "player": player,
                "source": position,
                "volume": base_volume,
            })
        if len(players) > self.MAX_PLAYERS_PER_SOUND:
            oldest = players.pop(0)
            _stop_player(sound, oldest)
            self._voices = [
                voice
                for voice in self._voices
                if voice["player"] is not oldest
            ]
        return player

    def stop(self, path=None) -> int:
        """Останавливает все экземпляры звука или вообще все звуки."""

        if path is None:
            return self.stop_all()
        try:
            key = _resolve(path)
        except (TypeError, ValueError):
            return 0
        sound = self._sounds.get(key)
        players = self._players.pop(key, [])
        self._voices = [
            voice for voice in self._voices if voice["key"] != key
        ]
        if sound is None:
            return 0
        for player in players:
            _stop_player(sound, player)
        return len(players)

    def stop_all(self) -> int:
        stopped = 0
        for key, players in list(self._players.items()):
            sound = self._sounds.get(key)
            if sound is None:
                continue
            for player in players:
                _stop_player(sound, player)
            stopped += len(players)
        self._players.clear()
        self._voices.clear()
        if self._music is not None:
            stopped += 1
        self.stop_music()
        return stopped

    # -- музыка -----------------------------------------------------------

    def play_music(
        self,
        path,
        volume: float = 1.0,
        loop: bool = True,
    ):
        self.stop_music()
        key, sound = self._load(path)
        if sound is None:
            return None
        try:
            player = sound.play(
                volume=_clamp(volume) * self._volume,
                loop=bool(loop),
            )
        except Exception:
            return None
        self._music = player
        self._music_path = key
        return player

    def stop_music(self) -> None:
        if self._music is None:
            return
        sound = self._sounds.get(self._music_path or "")
        if sound is not None:
            _stop_player(sound, self._music)
        self._music = None
        self._music_path = None

    # -- громкость --------------------------------------------------------

    def set_volume(self, volume: float) -> float:
        """Мастер-громкость для новых проигрываний, ``0.0..1.0``."""

        self._volume = _clamp(volume)
        if self._music is not None:
            sound = self._sounds.get(self._music_path or "")
            if sound is not None:
                try:
                    sound.set_volume(self._volume, self._music)
                except Exception:
                    pass
        self._refresh_voices()
        return self._volume

    @property
    def volume(self) -> float:
        return self._volume

    # -- слушатель и позиционный режим ------------------------------------

    def set_listener(self, position=None, y=None):
        """Задаёт позицию слушателя (камеры) и обновляет позиционные голоса.

        Принимает пару ``(x, y)``, ``Vector2``, объект с ``position`` или
        два числа ``set_listener(x, y)``.  Возвращает актуальную позицию.
        """

        if position is None:
            return self._listener
        if y is not None:
            try:
                point = (float(position), float(y))
            except (TypeError, ValueError):
                return self._listener
        else:
            point = _xy_from(position)
        if point is None:
            return self._listener
        point = (float(point[0]), float(point[1]))
        if point == self._listener:
            return self._listener
        self._listener = point
        self._refresh_voices()
        return self._listener

    @property
    def listener(self) -> tuple[float, float]:
        return self._listener

    def set_spatial(self, enabled: bool = True) -> bool:
        """Глобальный выключатель затухания/панорамы для текущего клиента."""

        self._spatial = bool(enabled)
        self._refresh_voices()
        return self._spatial

    @property
    def spatial_enabled(self) -> bool:
        return self._spatial

    def _refresh_voices(self) -> None:
        for voice in list(self._voices):
            source = voice["source"]
            gain = source.gain_to(self._listener) if self._spatial else 1.0
            volume = _clamp(voice["volume"] * gain) * self._volume
            try:
                voice["sound"].set_volume(volume, voice["player"])
            except Exception:
                pass

    @property
    def loaded(self) -> int:
        return len(self._sounds)

    @property
    def is_music_playing(self) -> bool:
        return self._music is not None


class ScriptAudio:
    """Скриптовый фасад ``self.Audio``.

    Все методы переводятся в события и уходят через :class:`ScriptNet`.
    Если сети нет (юнит-тесты, отключённый ``Net``), вызовы становятся
    безвредными no-op.
    """

    def __init__(self, net=None):
        self._net = net

    def _emit(self, name: str, payload: dict) -> bool:
        net = self._net
        if net is None:
            return False
        try:
            return net.send_event(name, payload)
        except Exception:
            return False

    def play(
        self,
        path,
        volume: float = 1.0,
        pan: float = 0.0,
        loop: bool = False,
        speed: float = 1.0,
        source=None,
        position=None,
        spatial=None,
        min_distance=None,
        max_distance=None,
        rolloff=None,
    ) -> bool:
        """Проигрывает звук; ``source``/``position`` делают его позиционным.

        ``source`` — :class:`SoundSource`, объект с ``Visual.position``,
        ``Vector2`` или пара ``(x, y)``.  ``position`` — более короткий
        синоним для координат.  ``spatial=None`` включает затухание
        автоматически, если источник задан; ``False`` выключает его явно.
        """

        payload = {
            "path": str(path),
            "volume": float(volume),
            "pan": float(pan),
            "loop": bool(loop),
            "speed": float(speed),
        }
        target = source if source is not None else position
        resolved = SoundSource.from_value(
            target,
            min_distance=min_distance,
            max_distance=max_distance,
            rolloff=rolloff,
        )
        if resolved is not None and spatial is not False:
            payload["spatial"] = True
            payload["source"] = resolved.to_payload()
        return self._emit("audio.play", payload)

    def play_music(
        self,
        path,
        volume: float = 1.0,
        loop: bool = True,
    ) -> bool:
        return self._emit("audio.music", {
            "path": str(path),
            "volume": float(volume),
            "loop": bool(loop),
        })

    # Короткий псевдоним для скриптов.
    music = play_music

    def stop(self, path=None) -> bool:
        payload = {} if path is None else {"path": str(path)}
        return self._emit("audio.stop", payload)

    def stop_music(self) -> bool:
        return self._emit("audio.stop_music", {})

    def stop_all(self) -> bool:
        return self._emit("audio.stop_all", {})

    def set_volume(self, volume: float) -> bool:
        return self._emit("audio.volume", {"volume": float(volume)})

    def set_spatial(self, enabled: bool = True) -> bool:
        """Включает или выключает затухание звука на этом клиенте."""

        return self._emit("audio.spatial", {"enabled": bool(enabled)})


def _clamp(value, low: float = 0.0, high: float = 1.0) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return low
    return max(low, min(high, number))


def _stop_player(sound, player) -> None:
    try:
        sound.stop(player)
    except Exception:
        pass
