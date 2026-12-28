"""Створює модулі INMP441 і MAX98357A для схеми Wokwi: python3 chips/make_chips.py

Модулі мають справжні піни, але всередині порожні: звук вони не обробляють.
Тестовий сигнал замість мікрофона дає include/sim_audio.h.
Wasm зібрано вручну, щоб не ставити окремий компілятор заради порожньої функції.
"""
import json
from pathlib import Path

HERE = Path(__file__).parent
CHIPS = {
    # перша половина пінів — лівий бік модуля, друга — правий
    "inmp441": ("INMP441", ["VDD", "GND", "LR", "WS", "SD", "SCK"]),
    "max98357a": ("MAX98357A", ["VIN", "GND", "OUTP", "OUTN", "", "SD", "GAIN", "DIN", "BCLK", "LRC"]),
}


def name(s):
    return bytes([len(s)]) + s.encode()


def section(sid, *items):
    body = bytes([len(items)]) + b"".join(items)
    assert len(body) < 128          # довжина в один байт LEB128
    return bytes([sid, len(body)]) + body


# Той самий інтерфейс, що дає C-компілятор для Wokwi: пам'ять імпортується, chipInit експортується
WASM = b"\0asm\x01\0\0\0" + b"".join([
    section(1, b"\x60\0\0", b"\x60\0\x01\x7f"),                       # типи: ()→(), ()→i32
    section(2, name("env") + name("memory") + b"\x02\0\x02"),         # імпорт пам'яті, від 2 сторінок
    section(3, b"\x01", b"\0"),                                       # функція 0: ()→i32, функція 1: ()→()
    section(4, b"\x70\0\x01"),                                        # таблиця функцій
    section(7, name("__wokwi_api_version_1") + b"\0\0",
            name("chipInit") + b"\0\x01",
            name("__indirect_function_table") + b"\x01\0"),
    section(10, b"\x04\0\x41\x01\x0b", b"\x02\0\x0b"),                # return 1;  і порожня chipInit
])

for file, (title, pins) in CHIPS.items():
    (HERE / f"{file}.chip.wasm").write_bytes(WASM)
    (HERE / f"{file}.chip.json").write_text(
        json.dumps({"name": title, "author": "ESP32 AI assistant", "pins": pins}, indent=2) + "\n")
