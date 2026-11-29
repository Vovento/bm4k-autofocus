"""Pure packet and input checks for the PDMOVIE MOTOR SMART driver.

Run: .venv/bin/python tests/test_pdmovie_motor.py
"""
import os
import sys
import asyncio
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from pdmovie_motor import (CALIBRATE_PACKET, MAX_POSITION, MIN_POSITION,
                           PDMovieMotor, WRITE_UUID, position_packet)  # noqa: E402


def test_position_packet_examples():
    assert position_packet(0) == b"@100000071\n"
    assert position_packet(3600) == b"@100100E05\n"
    assert position_packet(7200) == b"@100201C01\n"
    assert position_packet(MAX_POSITION) == b"@100FFFF71\n"


def test_position_packet_rejects_invalid_values():
    for value in (MIN_POSITION - 1, MAX_POSITION + 1, 1.5, True, None):
        try:
            position_packet(value)
        except ValueError:
            continue
        raise AssertionError(f"Expected ValueError for {value!r}")


def test_calibration_uses_confirmed_packet_and_clears_stale_position():
    class Client:
        is_connected = True

        def __init__(self):
            self.writes = []

        async def write_gatt_char(self, uuid, packet, response):
            self.writes.append((uuid, packet, response))

    client = Client()
    motor = PDMovieMotor()
    motor.client = client
    motor.position = 14000
    asyncio.run(motor.calibrate_travel(wait_seconds=0))
    assert client.writes == [(WRITE_UUID, CALIBRATE_PACKET, True)]
    assert motor.position is None


def test_optional_preload_approaches_same_target_from_below():
    class Client:
        is_connected = True

        def __init__(self):
            self.writes = []

        async def write_gatt_char(self, _uuid, packet, response):
            assert response is True
            self.writes.append(packet)

    async def no_wait(*_args):
        return None

    client = Client()
    motor = PDMovieMotor()
    motor.client = client
    motor.approach_preload = 1500
    motor.position = 16000
    with patch("pdmovie_motor.asyncio.sleep", no_wait):
        asyncio.run(motor.set_position(14000))
    assert client.writes == [position_packet(12500), position_packet(14000)]
    assert motor.position == 14000

    client.writes.clear()
    asyncio.run(motor.set_position(15000))
    assert client.writes == [position_packet(15000)]

    motor.approach_preload = 0
    client.writes.clear()
    asyncio.run(motor.set_position(14000))
    assert client.writes == [position_packet(14000)]


if __name__ == "__main__":
    for name, function in list(globals().items()):
        if name.startswith("test_"):
            function()
            print("ok:", name)
