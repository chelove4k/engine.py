"""Серверный менеджер демо: создаёт снаряды на игрока через ``spawn_for``.

Объект-менеджер не имеет визуальной части и существует только на сервере
(``authority=server``, без репликации).  Он слушает команду ``shoot`` от
клиентов и ограничивает частоту выстрелов.
"""

from pyengine import *

from access.scripts.net_prediction_bullet import SHOT_SOUND, projectile_data


class net_prediction_manager(script):

    COOLDOWN = 0.1

    def start(self):
        self._serial = 0
        self._last_shot = {}

    def on_client_command(self, event):
        if not self.Net.is_server:
            return
        if event.name != "shoot":
            return

        client_id = int(event.client_id)
        now = float(getattr(event, "time", 0.0) or 0.0)
        if now - self._last_shot.get(client_id, 0.0) < self.COOLDOWN:
            return

        payload = event.payload or {}
        try:
            x = float(payload.get("x", 0.0))
            y = float(payload.get("y", 0.0))
            rotation = float(payload.get("rotation", 0.0))
        except (TypeError, ValueError):
            return

        self._last_shot[client_id] = now
        self._serial += 1
        try:
            self.Net.spawn_for(
                client_id,
                projectile_data(client_id, self._serial, x, y, rotation),
            )
        except Exception as error:
            print(f"[prediction-demo] spawn_for упал: {error}")
            return
        # Серверный звук уходит всем клиентам одним EVENT-сообщением.
        self.Audio.play(SHOT_SOUND, volume=0.7)
