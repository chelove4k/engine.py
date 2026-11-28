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
        data = projectile_data(
            client_id, self._serial, x, y, rotation
        )
        try:
            self.Net.spawn_for(client_id, data)
        except Exception as error:
            print(f"[prediction-demo] spawn_for упал: {error}")
            return
        # Источник — дуло снаряда: серверный звук уходит всем клиентам одним
        # EVENT-сообщением, а затухание каждый считает от своей камеры.
        muzzle_x, muzzle_y = data["visual"]["position"]
        self.Audio.play(
            SHOT_SOUND,
            volume=0.8,
            source={"x": muzzle_x, "y": muzzle_y},
            min_distance=48.0,
            max_distance=520.0,
        )
