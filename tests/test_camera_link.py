"""CameraLink must not churn CoreBluetooth sessions while USB is absent."""
import asyncio
import os
import sys
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from camera import CameraLink  # noqa: E402


class StopRun(BaseException):
    """Stop the intentionally endless CameraLink loop from a fake sleep."""


def run_until_sleep(make_link, *, expected_sleeps):
    sleeps = []

    async def controlled_sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) == expected_sleeps:
            raise StopRun()

    async def exercise():
        # CameraLink owns an asyncio.Event, so create it with a running loop.
        link = make_link()
        try:
            await link.run()
        except StopRun:
            return link

    with patch("camera.asyncio.sleep", controlled_sleep):
        link = asyncio.run(exercise())
    return link, sleeps


def test_usb_absent_does_not_create_ble_scanner():
    class Scanner:
        @staticmethod
        async def find_device_by_filter(*_args, **_kwargs):
            raise AssertionError("BLE scanner must remain dormant without USB")

    with patch("camera.BleakScanner", Scanner):
        link, sleeps = run_until_sleep(lambda: CameraLink(wanted=lambda: False), expected_sleeps=1)

    assert sleeps == [2.0]
    assert link.status == "search"
    assert link.detail == "camera is not connected by USB"


def test_present_usb_searches_with_capped_exponential_backoff():
    scans = []

    class Scanner:
        @staticmethod
        async def find_device_by_filter(*_args, **_kwargs):
            scans.append(True)
            return None

    with patch("camera.BleakScanner", Scanner):
        link, sleeps = run_until_sleep(lambda: CameraLink(wanted=lambda: True), expected_sleeps=4)

    assert len(scans) == 4
    assert sleeps == [3.0, 6.0, 12.0, 20.0]
    assert link.status == "search"


if __name__ == "__main__":
    for name, function in list(globals().items()):
        if name.startswith("test_"):
            function()
            print("ok:", name)
