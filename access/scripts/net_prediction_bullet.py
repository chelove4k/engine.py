"""Общее описание предсказываемого снаряда для демо мультиплеера.

Модуль импортируют и серверный менеджер (``spawn_for``), и клиентский скрипт
игрока (локальный выстрел в одиночной игре).  Описание должно быть
одинаковым на сервере и клиенте: клиент создаёт по нему локальную копию с
серверным ``render_id``.
"""

import math

SPRITE = "access/resources/img.png"
SCRIPT = "access/scripts/net_prediction_projectile.py"

# Звуковые события демо.  Пути общие для сервера и клиента: сервер рассылает
# их всем, поэтому владелец снаряда не проигрывает выстрел второй раз сам.
SHOT_SOUND = "access/resources/sounds/shot.wav"
HIT_SOUND = "access/resources/sounds/hit.wav"

# Насколько ствол вынесен вперёд от центра игрока.
MUZZLE_OFFSET = 30.0


def projectile_data(owner_id, serial, x, y, rotation):
    """Собирает JSON-описание снаряда, летящего в сторону ``rotation``."""

    angle = math.radians(float(rotation))
    muzzle_x = float(x) + math.cos(angle) * MUZZLE_OFFSET
    muzzle_y = float(y) + math.sin(angle) * MUZZLE_OFFSET
    return {
        "object_type": "dynamic_object",
        "id": {
            "name": f"shot_{int(owner_id)}_{int(serial)}",
            "class": "net_prediction_projectile",
            "type": "dynamic_object",
        },
        "visual": {
            "sprite": SPRITE,
            "layer": 2,
            "position": [muzzle_x, muzzle_y],
            "scale": 0.07,
            "rotation": float(rotation),
            "alpha": 1,
        },
        "scripting": {
            "scripts": [SCRIPT],
            "network": {
                "authority": "server",
                "replication": "all",
                "prediction": "owner",
                "input": "owner",
            },
        },
    }
