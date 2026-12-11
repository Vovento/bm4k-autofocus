"""Communication with the camera via BLE: connection with auto-reconnection, current state of parameters, sending commands.

CameraLink is a real camera; SimLink is a simulator for testing interfaces without hardware.
"""
import asyncio
import time

from bleak import BleakClient, BleakScanner

from camera_models import matches_model
from protocol import ASSIGN, OFFSET, decode, key

BM_SERVICE = "291d567a-6d75-11e6-8b77-86f30ca893d3"
OUTGOING = "5dd3465f-1aee-4299-8493-d2eca2f8e1bb"
INCOMING = "b864e140-76a0-416a-bf30-5876504537d9"


class LinkError(Exception):
    pass


class CameraLink:
    MAX_PAUSE = 20.0

    def __init__(self, preferred_model="auto", wanted=None):
        self.preferred_model = preferred_model
        # USB presence predicate. Without the Pocket's USB video link there is
        # no useful work for BLE to do, and opening a CoreBluetooth session for
        # every retry can overload bluetoothd.
        self.wanted = wanted
        self.state = {} # "category.parameter" → list of values ​​as sent by the camera
        self.status = "search"   # search | connecting | connected | error
        self.detail = ""
        self.name = ""
        self.client = None
        self.changed = asyncio.Event() # Raises on any state/state change
        self.log = [] # latest events for the debug panel
        self._lock = asyncio.Lock()

    # ---- state ----
    def touch(self):
        self.changed.set()

    def add_log(self, text):
        line = f"{time.strftime('%H:%M:%S')}  {text}"
        self.log.append(line)
        del self.log[:-40]
        print(line, flush=True) # and to the permanent service log (~/Library/Logs/BM4K Autofocus.log): visible after restart
        self.touch()

    def set_status(self, status, detail=""):
        if (status, detail) != (self.status, self.detail):
            self.status, self.detail = status, detail
            self.add_log(f"link: {status} {detail}".strip())

    @property
    def connected(self):
        return self.status == "connected"

    # ---- connection ----
    def _on_incoming(self, _, data):
        for cat, par, _dtype, op, values in decode(data):
            self.state[key(cat, par)] = values
        self.touch()

    async def run(self):
        """Search, connect, wait for a disconnect, then retry.

        Every scan creates a CoreBluetooth session. Keep the scanner dormant
        while the camera is absent from USB, then back off from 3 to 20 seconds
        after unsuccessful BLE searches or errors.
        """
        pause = 3.0
        while True:
            try:
                if self.wanted is not None and not await asyncio.get_running_loop().run_in_executor(None, self.wanted):
                    self.set_status("search", "camera is not connected by USB")
                    # ioreg is cheap; no Bleak scanner/client is created here.
                    await asyncio.sleep(2.0)
                    continue
                if self.status != "error": # error (for example, no access to Bluetooth) is shown until it passes
                    self.set_status("search")
                dev = await BleakScanner.find_device_by_filter(
                    lambda d, adv: BM_SERVICE in [u.lower() for u in adv.service_uuids]
                    and matches_model(d.name or adv.local_name, self.preferred_model), timeout=10.0)
                if dev is None:
                    self.set_status("search", "camera not found: turn on Bluetooth on camera, turn off phone")
                    await asyncio.sleep(pause)
                    pause = min(pause * 2, self.MAX_PAUSE)
                    continue
                pause = 3.0
                self.set_status("connecting", dev.name or "")
                dropped = asyncio.Event()
                async with BleakClient(dev, disconnected_callback=lambda _c: dropped.set()) as client:
                    self.client, self.name = client, dev.name or "camera"
                    await client.start_notify(INCOMING, self._on_incoming)
                    self.set_status("connected")
                    await dropped.wait()
                self.add_log("connection lost")
            except Exception as e: # noqa: BLE001 - any BLE error: show and reconnect
                self.set_status("error", f"{type(e).__name__}: {e}")
                pause = min(pause * 2, self.MAX_PAUSE)
            finally:
                self.client = None
                self.name = ""
                self.state.clear()
                if self.status in ("connecting", "connected"):
                    self.set_status("search")
                self.touch()
            await asyncio.sleep(pause)

    async def send(self, data):
        if not self.connected or self.client is None:
            raise LinkError("camera not connected")
        async with self._lock:
            await self.client.write_gatt_char(OUTGOING, data, response=True)


class SimLink(CameraLink):
    """Pretends to be a camera: stores parameters, responds to commands."""

    def __init__(self):
        super().__init__()
        self.name = "BMPCC Simulator 4K"
        self.state = {
            "0.2": [1.0], "0.3": [0.5], "0.4": [3], "0.7": [18],
            "1.0": [24, 0, 9, 0, 0], "1.2": [5600, 0], "1.7": [1], "1.8": [0], "1.10": [0],
            "1.11": [18000], "1.12": [48], "1.14": [400], "1.15": [2, 1], "4.7": [1],
            "1.9": [24, 0, 4096, 2160, 0],
            "2.0": [0.7], "2.1": [0.6], "2.2": [0.5], "2.3": [0.5], "2.4": [0], "2.6": [False], "10.0": [3, 5], "10.1": [0, 0, 0, 0, 0],
        }

    async def run(self):
        self.set_status("connected", "simulator")
        await asyncio.Event().wait()

    async def send(self, data):
        for cat, par, _dtype, op, values in decode(data):
            k = key(cat, par)
            self.add_log(f"sim ← {k} {'+' if op == OFFSET else '='} {values}")
            if op == OFFSET and k in self.state:
                self.state[k] = [a + b for a, b in zip(self.state[k], values)]
            elif op == ASSIGN and values:
                self.state[k] = values
            elif k == "1.3":  # auto WB
                self.state["1.2"] = [5200, 4]
        self.touch()
