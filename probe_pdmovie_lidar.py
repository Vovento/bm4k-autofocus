"""Read-only BLE probe for PDMOVIE LIVE AIR 4 SMART LiDAR data.

Run with no arguments to inspect advertisements without touching the motor.
Use --observe only when BM4K Autofocus is disconnected from the motor. This
probe never sends focus, calibration, or mode-switch commands.
"""

import argparse
import asyncio
import datetime as dt

from bleak import BleakClient, BleakScanner

from pdmovie_motor import DEVICE_NAME, EXPECTED_MANUFACTURER, MANUFACTURER_UUID, SERVICE_UUID


ADVERTISED_SERVICE_UUID = "00006958-0000-1000-8000-00805f9b34fb"
ADVERTISED_SERVICE_DATA_UUID = "000052d9-0000-1000-8000-00805f9b34fb"


def stamp():
    return dt.datetime.now().astimezone().isoformat(timespec="milliseconds")


async def scan(seconds):
    found = await BleakScanner.discover(timeout=seconds, return_adv=True)
    matches = []
    for device, advertisement in found.values():
        name = device.name or advertisement.local_name or ""
        known_signature = (
            ADVERTISED_SERVICE_UUID in [u.lower() for u in advertisement.service_uuids]
            and ADVERTISED_SERVICE_DATA_UUID in [u.lower() for u in advertisement.service_data]
            and advertisement.manufacturer_data.get(0x0201) == b"\x03\x05"
        )
        if name != DEVICE_NAME and not known_signature:
            continue
        matches.append(device)
        print(f"{stamp()} advertisement name={name!r} rssi={advertisement.rssi}")
        print(f"  service_uuids={advertisement.service_uuids}")
        for company, payload in advertisement.manufacturer_data.items():
            print(f"  manufacturer_data[{company:#06x}]={payload.hex()}")
        for uuid, payload in advertisement.service_data.items():
            print(f"  service_data[{uuid}]={payload.hex()}")
    if not matches:
        print(f"{stamp()} No verified PDMOVIE advertisement seen in {seconds:g} seconds")
    return matches


async def watch_advertisements(seconds):
    """Observe broadcasts without connecting to or controlling the motor."""
    last_payload = None

    def on_advertisement(device, advertisement):
        nonlocal last_payload
        name = device.name or advertisement.local_name or ""
        known_signature = (
            ADVERTISED_SERVICE_UUID in [u.lower() for u in advertisement.service_uuids]
            and ADVERTISED_SERVICE_DATA_UUID in [u.lower() for u in advertisement.service_data]
            and advertisement.manufacturer_data.get(0x0201) == b"\x03\x05"
        )
        if name != DEVICE_NAME and not known_signature:
            return
        payload = (
            tuple(sorted((k, v.hex()) for k, v in advertisement.manufacturer_data.items())),
            tuple(sorted((k, v.hex()) for k, v in advertisement.service_data.items())),
        )
        if payload != last_payload:
            print(f"{stamp()} advertisement_changed manufacturer={payload[0]} service={payload[1]}",
                  flush=True)
            last_payload = payload

    async with BleakScanner(detection_callback=on_advertisement):
        print(f"{stamp()} Watching advertisements for {seconds:g} seconds", flush=True)
        await asyncio.sleep(seconds)
    if last_payload is None:
        print(f"{stamp()} No verified PDMOVIE advertisement observed", flush=True)


async def observe(device, seconds):
    async with BleakClient(device, timeout=10) as client:
        manufacturer = bytes(await client.read_gatt_char(MANUFACTURER_UUID)).decode("utf-8", "replace")
        if manufacturer != EXPECTED_MANUFACTURER:
            raise ConnectionError(f"Unexpected manufacturer: {manufacturer!r}")
        services = list(client.services)
        if not any(s.uuid.lower() == SERVICE_UUID for s in services):
            raise ConnectionError("PDMOVIE FFF0 service was not found")
        readable = []
        last_values = {}
        for service in services:
            print(f"{stamp()} service {service.uuid}")
            # Device information and battery services can contain personal
            # identifiers. Only inspect vendor-specific services.
            vendor_service = not service.uuid.lower().startswith(
                ("00001800-", "00001801-", "0000180a-", "0000180f-"))
            for char in service.characteristics:
                properties = set(char.properties)
                print(f"  characteristic {char.uuid} properties={sorted(properties)}")
                if not vendor_service:
                    continue
                if "read" in properties:
                    try:
                        data = bytes(await client.read_gatt_char(char))
                        print(f"    initial_read={data.hex()}")
                        readable.append(char)
                        last_values[char.uuid] = data
                    except Exception as exc:
                        print(f"    read_error={type(exc).__name__}: {exc}")
                if "notify" in properties or "indicate" in properties:
                    def on_notification(sender, data):
                        print(f"{stamp()} notification {sender.uuid} {bytes(data).hex()}", flush=True)

                    try:
                        await client.start_notify(char, on_notification)
                    except Exception as exc:
                        print(f"    notify_error={type(exc).__name__}: {exc}")
        print(f"{stamp()} Observing for {seconds:g} seconds. Move in front of the LiDAR if it is active.")
        deadline = asyncio.get_running_loop().time() + seconds
        while asyncio.get_running_loop().time() < deadline:
            for char in readable:
                try:
                    data = bytes(await client.read_gatt_char(char))
                    if data != last_values[char.uuid]:
                        print(f"{stamp()} changed_read {char.uuid} {data.hex()}", flush=True)
                        last_values[char.uuid] = data
                except Exception as exc:
                    print(f"{stamp()} read_error {char.uuid} {type(exc).__name__}: {exc}", flush=True)
            await asyncio.sleep(1)


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scan-seconds", type=float, default=12)
    parser.add_argument("--observe", type=float, metavar="SECONDS",
                        help="also connect and listen; first disconnect the dashboard")
    parser.add_argument("--watch-adverts", type=float, metavar="SECONDS",
                        help="passively watch broadcasts; can run while the handwheel is connected")
    args = parser.parse_args()
    if (args.scan_seconds <= 0 or (args.observe is not None and args.observe <= 0) or
            (args.watch_adverts is not None and args.watch_adverts <= 0)):
        parser.error("durations must be positive")
    if args.watch_adverts is not None:
        await watch_advertisements(args.watch_adverts)
        return
    devices = await scan(args.scan_seconds)
    if args.observe is not None:
        if len(devices) != 1:
            print(f"{stamp()} Cannot observe: expected one PDMOVIE motor, found {len(devices)}")
            return
        await observe(devices[0], args.observe)


if __name__ == "__main__":
    asyncio.run(main())
