# PDMOVIE LIVE AIR 4 SMART BLE observations

Tested locally on 2026-11-29 with a PD-BTMP-SPM motor, Samyang 24 mm manual
lens, and the user's PDMOVIE wireless focus wheel. These are observations of
this device and firmware, not a complete protocol specification.

- The motor advertises as `REMOTE AIR`. Its advertisement includes a `6958`
  service UUID, but this is not exposed as a connectable GATT service.
- The connectable GATT services are standard Device Information (`180A`) and
  vendor service `FFF0`. The latter contains `FFF1` (notify), `FFF2`
  (read/write), and `FFF3` (read/write/notify).
- A `FFF2` read after a dashboard position command returned the last command
  bytes. This is an echo of a command, not verified encoder feedback.
- With the motor's own LiDAR autofocus running, connecting the Mac's read-only
  probe stopped the motor from following the subject. Following resumed when
  the probe disconnected.
- `FFF2` and `FFF3` reads remained byte-for-byte unchanged after the LiDAR had
  refocused at two substantially different subject distances. No `FFF1` or
  `FFF3` notifications arrived during the observation window.
- While the focus wheel was connected and moved the lens, the motor did not
  expose an advertisement to the Mac scanner. A simultaneous Mac connection
  attempt timed out. Standard macOS BLE scanning therefore did not reveal the
  wheel-to-motor command traffic.
- The user's focus wheel has a USB-C connector. With the wheel connected
  directly to a Mac USB-C port using an Apple iPhone data cable, macOS did not
  enumerate a USB device or create a serial port for it. This only describes
  the wheel's normal operating mode; a special firmware-update mode was not
  tested.

These results do not prove that LiDAR data cannot be accessed. An undocumented
command might enable a stream, or a different firmware might expose the vendor
RS485 interface. The tested read-only BLE interface did not expose live range
or encoder samples. Do not interpret raw `FFF2`/`FFF3` bytes as distance or
position without a controlled correlation test.

`probe_pdmovie_lidar.py` repeats the read-only advertisement and GATT tests.
It never sends motor commands. Avoid publishing its raw output without checking
for device-specific identifiers.

## Official updater package, inspected without flashing

On 2026-11-29 the official Mac App Store build of **PDMOVIE Upgrade** was
installed at `/Applications/PDMOVIEOTA.app`. Its App Store description says
it updates the PD-BTMP-SPM Bluetooth firmware for SMART FUSION compatibility;
it does not claim to enable RS485 or expose LiDAR measurements.

The app bundles `nfirmware.zip` with a Nordic Secure DFU-style manifest,
`app_new.dat`, and a 49,628-byte `app_new.bin`. The init packet identifies
application firmware version `2`, hardware version `52`, and an ECDSA-P256
signature. The binary is high entropy (7.996 bits/byte), has no plausible ARM
vector table at offset zero, and its SHA-256 does not equal the hash in the
init packet in either byte order. This could reflect encoding or encryption,
but the cause is unconfirmed. It cannot presently be treated as a readable
LiDAR firmware image or a protocol specification.

No firmware update was started. Updating this Bluetooth firmware solely to
investigate LiDAR access would add a compatibility variable to the working
motor-control path without evidence that it unlocks telemetry. The motor's
USB-C/RS485 interface remains a separate avenue: the vendor says a dedicated
firmware build is needed, and macOS currently sees no USB device or serial
port from the PDMOVIE focus wheel in its tested normal mode. The motor's
USB-C/RS485 pins and firmware support have not been measured.
