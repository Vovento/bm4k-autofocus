"""Safe Bluetooth position control for a PDMOVIE MOTOR SMART.

The lens-travel calibration packet was physically tested on PD-BTMP-SPM.
There is still no confirmed readback for calibration completion or position.
"""

import asyncio

from bleak import BleakClient, BleakScanner


DEVICE_NAME = "REMOTE AIR"
EXPECTED_MANUFACTURER = "PDMOVIE"
SERVICE_UUID = "0000fff0-0000-1000-8000-00805f9b34fb"
MANUFACTURER_UUID = "00002a29-0000-1000-8000-00805f9b34fb"
WRITE_UUID = "0000fff2-0000-1000-8000-00805f9b34fb"
HANDSHAKE_PACKETS = (b"@00070\n", b"@13F04\n", b"@83F0D\n")
CALIBRATE_PACKET = b"@0FF70\n"
HANDSHAKE_REPETITIONS = 3
HANDSHAKE_DELAY_SECONDS = 0.05
MIN_POSITION = 0
MAX_POSITION = 65535


def position_packet(position):
    """Encode a 16-bit position command.

    The older Motor Mini reference uses 0..7200. This PD-BTMP-SPM accepted
    commands through 65535 and positions around 14000 repeatedly focused the
    Samyang 24 mm. These are command values, not mechanical-stop coordinates.
    """
    if isinstance(position, bool) or not isinstance(position, int):
        raise ValueError("PDMOVIE position must be an integer")
    if not MIN_POSITION <= position <= MAX_POSITION:
        raise ValueError(f"PDMOVIE position must be between {MIN_POSITION} and {MAX_POSITION}")
    little_endian_hex = position.to_bytes(2, "little").hex().upper()
    body = f"@100{little_endian_hex}"
    checksum = 0
    for byte in body.encode("ascii"):
        checksum ^= byte
    return f"{body}{checksum:02X}\n".encode("ascii")


class PDMovieMotor:
    """One PDMOVIE MOTOR SMART Bluetooth connection.

    ``position`` is the last requested position. The motor protocol has no
    confirmed readback command, so it must never be presented as hardware
    feedback.
    """

    def __init__(self):
        self.client = None
        self.position = None
        self.approach_preload = 0  # optional lens-specific reverse-direction compensation

    @property
    def connected(self):
        return self.client is not None and self.client.is_connected

    async def connect(self, scan_seconds=12):
        """Find exactly one verified PDMOVIE REMOTE AIR motor and handshake."""
        if self.connected:
            return
        if scan_seconds <= 0:
            raise ValueError("Scan duration must be positive")
        candidates = []
        for _ in range(2):  # the motor's advertising is intermittent on this Mac
            discovered = await BleakScanner.discover(timeout=scan_seconds, return_adv=True)
            candidates = [
                device
                for device, advertisement in discovered.values()
                if (device.name or advertisement.local_name or "") == DEVICE_NAME
            ]
            if candidates:
                break
        if len(candidates) != 1:
            raise ConnectionError(f"Expected exactly one {DEVICE_NAME} motor; found {len(candidates)}")

        client = BleakClient(candidates[0], timeout=10)
        try:
            await client.connect()
            await self._validate_device(client)
            for packet in HANDSHAKE_PACKETS:
                for _ in range(HANDSHAKE_REPETITIONS):
                    await client.write_gatt_char(WRITE_UUID, packet, response=True)
                    await asyncio.sleep(HANDSHAKE_DELAY_SECONDS)
        except BaseException:
            if client.is_connected:
                await client.disconnect()
            raise
        self.client = client

    @staticmethod
    async def _validate_device(client):
        services = {service.uuid.lower() for service in client.services}
        if SERVICE_UUID not in services:
            raise ConnectionError("REMOTE AIR device does not expose the expected PDMOVIE service")
        manufacturer = bytes(await client.read_gatt_char(MANUFACTURER_UUID)).decode("utf-8", "replace")
        if manufacturer != EXPECTED_MANUFACTURER:
            raise ConnectionError(f"Unexpected REMOTE AIR manufacturer: {manufacturer!r}")

    async def set_position(self, position):
        """Set a command position, approaching from below when configured.

        Some lens gear trains land at different optical focus when the same
        command is approached from opposite directions. The preload is local
        to that lens profile; it is not an encoder or physical-stop reading.
        """
        packet = position_packet(position)
        if not self.connected:
            raise ConnectionError("PDMOVIE motor is not connected")
        previous = self.position
        preloaded = False
        if self.approach_preload and (previous is None or position < previous):
            preload_position = max(MIN_POSITION, position - self.approach_preload)
            if preload_position < position:
                await self.client.write_gatt_char(
                    WRITE_UUID, position_packet(preload_position), response=True)
                self.position = preload_position
                preloaded = True
                travel = (abs(preload_position - previous)
                          if previous is not None else self.approach_preload)
                await asyncio.sleep(min(4.0, 0.45 + travel / 1200))
        await self.client.write_gatt_char(WRITE_UUID, packet, response=True)
        self.position = position
        if preloaded:
            # A GATT acknowledgement precedes the geared lens settling.
            await asyncio.sleep(min(4.0, 0.45 + self.approach_preload / 1200))

    async def calibrate_travel(self, wait_seconds=25):
        """Ask the motor to find both physical lens stops, then allow it to finish.

        The packet is confirmed to start a complete end-stop sweep on the user's
        PD-BTMP-SPM and Samyang 24 mm. GATT only acknowledges the packet; it does
        not report when the sweep finishes. Keep focus commands disabled during
        the conservative wait period.
        """
        if not self.connected:
            raise ConnectionError("PDMOVIE motor is not connected")
        if wait_seconds < 0:
            raise ValueError("Calibration wait must not be negative")
        self.position = None
        await self.client.write_gatt_char(WRITE_UUID, CALIBRATE_PACKET, response=True)
        await asyncio.sleep(wait_seconds)

    async def disconnect(self):
        """Disconnect cleanly and discard the last requested, non-feedback position."""
        client, self.client = self.client, None
        self.position = None
        if client is not None and client.is_connected:
            await client.disconnect()
