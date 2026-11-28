"""Предсказываемый снаряд демо.

Сервер и клиент-владелец исполняют этот же скрипт.  Полёт детерминирован:
стартовое положение и угол приходят в описании объекта (``spawn_for``), а
``LEFT``/``RIGHT`` подкручивают снаряд в полёте.  Владелец предсказывает
движение локально, остальные клиенты видят интерполяцию снапшотов, а
``CORRECTION`` плавно гасит расхождение предсказания.
"""

import math

from pyengine import *

from access.scripts.net_prediction_bullet import HIT_SOUND


class net_prediction_projectile(script):

    SPEED = 320.0
    TURN_RATE = 240.0
    LIFETIME = 1.4

    def start(self):
        visual = self.GameObject.Visual
        self._heading = float(visual.rotation) if visual is not None else 0.0
        self._age = 0.0
        self._done = False

    def fixed_update(self):
        if self._done:
            return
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
            # Сервер рассылает звук всем; клиент-владелец не дублирует его
            # локально.  В одиночной игре сервера нет, поэтому играем сами.
            if self.Net.is_server or self.Net.is_solo:
                self.Audio.play(
                    HIT_SOUND,
                    volume=0.6,
                    source=self.GameObject,
                    min_distance=32.0,
                    max_distance=420.0,
                )
            self._done = True
            self.GameObject.remove()
