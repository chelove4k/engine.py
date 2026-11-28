"""Звук: менеджер рендерера и скриптовый прокси.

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
"""

from __future__ import annotations

from pathlib import Path


def _resolve(path) -> str:
    """Приводит путь к виду, понятному ``arcade.load_sound``."""

    text = str(path)
    if not text:
        raise ValueError("путь к звуку не может быть пустым")
    # ``:resources:`` и другие resource-маркеры обрабатывает сам Arcade.
    if text.startswith(":"):
        return text
    candidate = Path(text).expanduser()
    if candidate.is_absolute():
        return str(candidate)
    from config import resolve_project_path

    return str(resolve_project_path(candidate))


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
    ):
        """Проигрывает звук и возвращает плеер (или ``None``)."""

        key, sound = self._load(path)
        if sound is None:
            return None
        try:
            player = sound.play(
                volume=_clamp(volume) * self._volume,
                pan=_clamp(pan, -1.0, 1.0),
                loop=bool(loop),
                speed=max(0.01, float(speed)),
            )
        except Exception:
            return None
        players = self._players.setdefault(key, [])
        players.append(player)
        if len(players) > self.MAX_PLAYERS_PER_SOUND:
            oldest = players.pop(0)
            _stop_player(sound, oldest)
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
        return self._volume

    @property
    def volume(self) -> float:
        return self._volume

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
    ) -> bool:
        return self._emit("audio.play", {
            "path": str(path),
            "volume": float(volume),
            "pan": float(pan),
            "loop": bool(loop),
            "speed": float(speed),
        })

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
