"""Генератор коротких WAV-эффектов для демо (только стандартная библиотека).

Запуск из корня проекта::

    python tools/gen_sounds.py            # создать недостающие файлы
    python tools/gen_sounds.py --force    # перезаписать

Звуки синтетические и служат заглушкой: их можно заменить любыми WAV/OGG с
теми же именами, код менять не нужно.
"""

from __future__ import annotations

import argparse
import array
import math
import os
import random
import sys
import wave

RATE = 44100
OUTPUT_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "access",
    "resources",
    "sounds",
)


def _envelope(t: float, attack: float, decay: float) -> float:
    if t < attack:
        return t / attack
    return math.exp(-(t - attack) * decay)


def _render_shot(duration: float = 0.16) -> array.array:
    """Короткий нисходящий «пиу»: синус + третья гармоника."""

    samples = array.array("h")
    phase = 0.0
    for index in range(int(RATE * duration)):
        t = index / RATE
        # Частота плавно падает с 1200 до 180 Гц.
        frequency = 1200.0 * math.exp(-t * 14.0) + 180.0
        phase += 2.0 * math.pi * frequency / RATE
        wave_value = 0.72 * math.sin(phase) + 0.28 * math.sin(phase * 3.0)
        value = wave_value * _envelope(t, 0.004, 16.0) * 0.75
        samples.append(max(-32767, min(32767, int(value * 32767))))
    return samples


def _render_hit(duration: float = 0.22) -> array.array:
    """Низкий удар: фильтрованный шум плюс затухающий тон 90 Гц."""

    samples = array.array("h")
    rng = random.Random(2026)
    filtered = 0.0
    for index in range(int(RATE * duration)):
        t = index / RATE
        noise = rng.uniform(-1.0, 1.0)
        # Простой однополюсный фильтр нижних частот.
        filtered += 0.18 * (noise - filtered)
        thump = math.sin(2.0 * math.pi * 90.0 * t)
        value = (filtered * 0.75 + thump * 0.45) * _envelope(t, 0.005, 13.0)
        samples.append(max(-32767, min(32767, int(value * 32767 * 0.8))))
    return samples


def _write(path: str, samples: array.array) -> None:
    with wave.open(path, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(RATE)
        handle.writeframes(samples.tobytes())


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Синтетические WAV для демо")
    parser.add_argument("--force", action="store_true", help="перезаписать файлы")
    args = parser.parse_args(argv)

    os.makedirs(OUTPUT_DIR, exist_ok=True)
    sounds = {
        "shot.wav": _render_shot(),
        "hit.wav": _render_hit(),
    }
    for name, samples in sounds.items():
        path = os.path.join(OUTPUT_DIR, name)
        if os.path.exists(path) and not args.force:
            print(f"пропуск (уже есть): {path}")
            continue
        _write(path, samples)
        print(f"создан: {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
