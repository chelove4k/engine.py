"""Предсказываемый снаряд демо.

Сервер и клиент-владелец исполняют этот же скрипт.  Полёт детерминирован:
стартовое положение и угол приходят в описании объекта (``spawn_for``), а
``LEFT``/``RIGHT`` подкручивают снаряд в полёте.  Владелец предсказывает
движение локально, остальные клиенты видят интерполяцию снапшотов, а
``CORRECTION`` плавно гасит расхождение предсказания.
"""

import math

from pyengine import *


class net_prediction_projectile(script):

    SPEED = 320.0
    TURN_RATE = 240.0
    LIFETIME = 1.4

    def start(self):
        visual = self.GameObject.Visual
        self._heading = float(visual.rotation) if visual is not None else 0.0
        self._age = 0.0

    def fixed_update(self):
        visual = self.GameObject.Visual
        if visual is None:
            return

        pressed = self.get_pressed_keys()
        turn = (
            (1 if "RIGHT" in pressed else 0)
            - (1 if "LEFT" in pressed else 0)
        )
        self._heading = (
            self._heading + turn * self.TURN_RATE * FIXED_DT
        ) % 360.0

        radians = math.radians(self._heading)
        position = visual.position
        visual.position = Vector2(
            position.x + math.cos(radians) * self.SPEED * FIXED_DT,
            position.y + math.sin(radians) * self.SPEED * FIXED_DT,
        )
        visual.rotation = self._heading

        self._age += FIXED_DT
        if self._age >= self.LIFETIME:
            self.GameObject.remove()
