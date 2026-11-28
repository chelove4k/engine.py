"""Игрок демо предсказания: движение и выстрел предсказываемым снарядом.

Скрипт одинаково работает на сервере и на клиенте-владельце.  Клиент шлёт
серверу команду ``shoot``; сервер вызывает ``self.Net.spawn_for`` с
``prediction=owner``, и владелец сразу создаёт локальную копию снаряда.  В
одиночной игре снаряд создаётся локально, чтобы сцену можно было проверить
без сети.
"""

import math

from pyengine import *

from access.scripts.net_prediction_bullet import SHOT_SOUND, projectile_data


class net_prediction_player(script):

    SPEED = 150.0
    SHOT_COOLDOWN = 0.16

    def start(self):
        self._cooldown = 0.0
        self._serial = 0
        if self.Net.is_client:
            print(
                "[prediction-demo] WASD — движение, ЛКМ/SPACE — выстрел. "
                "Стрелки LEFT/RIGHT во время полёта подкручивают снаряд."
            )

    def fixed_update(self):
        visual = self.GameObject.Visual
        if visual is None:
            return

        pressed = self.get_pressed_keys()
        dx = (1 if "D" in pressed else 0) - (1 if "A" in pressed else 0)
        dy = (1 if "W" in pressed else 0) - (1 if "S" in pressed else 0)
        if dx or dy:
            length = math.hypot(dx, dy)
            position = visual.position
            visual.position = Vector2(
                position.x + dx / length * self.SPEED * FIXED_DT,
                position.y + dy / length * self.SPEED * FIXED_DT,
            )

        if self._cooldown > 0.0:
            self._cooldown -= FIXED_DT

        firing = "SPACE" in pressed or self.Mouse.is_pressed("left")
        if not firing or self._cooldown > 0.0:
            return

        position = visual.position
        self._cooldown = self.SHOT_COOLDOWN
        self._serial += 1

        if self.Net.is_client:
            # Направление считает клиент, чтобы сервер создал снаряд ровно с
            # тем же стартовым состоянием, что и локальная предсказанная копия.
            mouse = self.Mouse.position
            rotation = math.degrees(
                math.atan2(mouse.y - position.y, mouse.x - position.x)
            )
            self.send_command("shoot", {
                "x": float(position.x),
                "y": float(position.y),
                "rotation": float(rotation),
            })
            return

        if self.Net.is_solo:
            self._spawn_local(position)

    def _spawn_local(self, position):
        """Одиночная игра: предсказание не нужно, создаём снаряд сами."""

        mouse = self.Mouse.position
        rotation = math.degrees(
            math.atan2(mouse.y - position.y, mouse.x - position.x)
        )
        data = projectile_data(
            self.Net.player_id or 0,
            self._serial,
            position.x,
            position.y,
            rotation,
        )
        try:
            create_object(data)
        except Exception as error:
            print(f"[prediction-demo] не создать снаряд: {error}")
            return
        # В одиночной игре сервера нет: звук играет локальный рендерер,
        # источник — дуло снаряда, слушатель — камера игрока.
        muzzle_x, muzzle_y = data["visual"]["position"]
        self.Audio.play(
            SHOT_SOUND,
            volume=0.8,
            source={"x": muzzle_x, "y": muzzle_y},
            min_distance=48.0,
            max_distance=520.0,
        )
