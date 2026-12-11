"""BMPCC 4K control dashboard: Bluetooth camera control, autofocus tracking and browser preview.

Run from Terminal.app: python dashboard.py [--cam 0] [--port 8765]
  --sim simulator instead of camera (interface check without hardware)
  --no-browser do not open the page (background service mode)
The page opens to http://127.0.0.1:8765 (only accessible from this Mac).
"""
import argparse
import asyncio
import hashlib
import json
import math
import os
import statistics
import signal
import subprocess
import sys
import webbrowser

import cv2
from aiohttp import WSMsgType, web

import autostart
from autofocus import PROFILES, FaceAF
from camera import CameraLink, LinkError, SimLink
from camera_format import current_fps, current_sensor_fps, format_packet, options as format_options
from camera_models import MODELS, model_from_name
from camera_settings import codec_options, control_packet
from focusmodel import lens_slug, load_profile, save_profile
from motor_autofocus import MotorFaceAF
from pdmovie_motor import PDMovieMotor
from protocol import packet
from video import VideoHub, usb_present

HERE = os.path.dirname(os.path.abspath(__file__))
AUTO_IRIS_TARGET = 118 # target average face brightness (0-255) in the camera picture
AUTO_IRIS_GAMMA = 2.2 # image brightness ~ light^(1/gamma)
SETTINGS = os.path.join(HERE, "settings.json")
DEFAULTS = {"af_enabled": True, "af_profile": "normal", "af_mode": "precise",
            "camera_model": "auto", "lens_selection": "auto",
            "manual_lens": "samyang-24-t15", "motor_profiles": {}}

# Motor positions belong to the whole manual-focus setup: lens, speed booster,
# gear mesh, motor and its end-stop calibration. They are separate from the
# camera-reported electronic-lens profiles.
MANUAL_LENS_CHOICES = (
    ("samyang-24-t15", "Samyang 24 mm T1.5 + Metabones Speed Booster"),
    ("veydra-mini-prime-25", "Veydra Mini Prime 25 mm"),
    ("veydra-mini-prime-50", "Veydra Mini Prime 50 mm"),
)
MANUAL_LENS_IDS = {item[0] for item in MANUAL_LENS_CHOICES}
CUSTOM_LENS_PREFIX = "custom-"


def _valid_seed(value):
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= 65535


def _is_custom_lens_id(value):
    suffix = value[len(CUSTOM_LENS_PREFIX):] if isinstance(value, str) else ""
    return len(suffix) == 16 and all(char in "0123456789abcdef" for char in suffix)


def _is_manual_lens_id(value):
    return value in MANUAL_LENS_IDS or _is_custom_lens_id(value)


def _clean_custom_lens_label(value):
    if not isinstance(value, str):
        raise ValueError("Manual lens name must be text")
    label = " ".join(value.split())
    if not 1 <= len(label) <= 64 or not all(char.isprintable() for char in label):
        raise ValueError("Manual lens name must be 1–64 printable characters")
    return label


def _valid_anchors(value):
    if not isinstance(value, list):
        return []
    result = []
    for row in value[-12:]:
        if not isinstance(row, (list, tuple)) or len(row) != 3:
            continue
        size, position, sharpness = row
        if (isinstance(size, (int, float)) and not isinstance(size, bool) and 0 < size < 1 and
                _valid_seed(position) and isinstance(sharpness, (int, float)) and
                not isinstance(sharpness, bool) and sharpness > 0):
            result.append([float(size), position, float(sharpness)])
    return result


def normalize_manual_motor_settings(settings):
    """Migrate legacy global PDMOVIE learning into the tested Samyang profile."""
    raw_profiles = settings.get("motor_profiles")
    profiles = {}
    if isinstance(raw_profiles, dict) and (raw_profiles or (
            "motor_seed" not in settings and "motor_anchors" not in settings)):
        for lens_id, raw in raw_profiles.items():
            if not _is_manual_lens_id(lens_id) or not isinstance(raw, dict):
                continue
            seed = raw.get("seed")
            profiles[lens_id] = {
                "seed": seed if _valid_seed(seed) else None,
                "anchors": _valid_anchors(raw.get("anchors")),
            }
            preload = raw.get("approach_preload")
            if (isinstance(preload, int) and not isinstance(preload, bool) and
                    0 < preload <= 5000):
                profiles[lens_id]["approach_preload"] = preload
            if _is_custom_lens_id(lens_id):
                try:
                    profiles[lens_id]["label"] = _clean_custom_lens_label(raw.get("label"))
                except ValueError:
                    profiles.pop(lens_id)
    else:
        profiles["samyang-24-t15"] = {
            "seed": settings.get("motor_seed") if _valid_seed(settings.get("motor_seed")) else None,
            "anchors": _valid_anchors(settings.get("motor_anchors")),
        }
    selected = settings.get("manual_lens")
    if not _is_manual_lens_id(selected) or (_is_custom_lens_id(selected) and selected not in profiles):
        selected = "samyang-24-t15"
    settings["manual_lens"] = selected
    settings["motor_profiles"] = profiles
    settings.pop("motor_seed", None)
    settings.pop("motor_anchors", None)
    return settings


def manual_lens_choices(settings):
    """Return built-in and user-defined manual lens profiles for the motor card."""
    profiles = settings.get("motor_profiles") or {}
    result = []
    for lens_id, label in MANUAL_LENS_CHOICES:
        learned = len((profiles.get(lens_id) or {}).get("anchors") or [])
        result.append({"id": lens_id, "label": label,
                       "status": f"{learned} learned points" if learned else "automatic first-run learning"})
    for lens_id, profile in sorted(profiles.items(), key=lambda item: item[1].get("label", "").casefold()):
        if not _is_custom_lens_id(lens_id):
            continue
        learned = len(profile.get("anchors") or [])
        result.append({"id": lens_id, "label": profile["label"],
                       "status": f"{learned} learned points" if learned else "automatic first-run learning"})
    return result


def create_manual_lens_profile(settings, label):
    """Create an independent profile for a named manual-lens installation."""
    label = _clean_custom_lens_label(label)
    existing = {item["label"].casefold() for item in manual_lens_choices(settings)}
    if label.casefold() in existing:
        raise ValueError("A manual lens profile with this name already exists")
    lens_id = CUSTOM_LENS_PREFIX + hashlib.blake2s(
        label.casefold().encode("utf-8"), digest_size=8).hexdigest()
    profiles = settings["motor_profiles"]
    if lens_id in profiles:
        raise ValueError("Manual lens profile name collision; choose a different name")
    profiles[lens_id] = {"label": label, "seed": None, "anchors": []}
    return lens_id


def load_settings():
    try:
        with open(SETTINGS) as f:
            settings = {**DEFAULTS, **json.load(f)}
    except (OSError, ValueError):
        settings = dict(DEFAULTS)
    return normalize_manual_motor_settings(settings)


def lens_choices(detected_name):
    """Existing lens profiles plus the lens currently reported by the camera."""
    folder = os.path.join(HERE, "profiles")
    result = []
    try:
        files = sorted(os.listdir(folder))
    except OSError:
        files = []
    for file in files:
        if not file.endswith(".json") or file == "unknown.json":
            continue
        slug = file[:-5]
        try:
            with open(os.path.join(folder, file), encoding="utf-8") as handle:
                profile = json.load(handle)
        except (OSError, ValueError):
            continue
        result.append({"id": slug, "label": profile.get("lens") or slug,
                       "status": "calibrated" if profile.get("curve") else "camera AF only"})
    if detected_name:
        slug = lens_slug(detected_name)
        if not any(item["id"] == slug for item in result):
            result.append({"id": slug, "label": detected_name, "status": "new — calibration needed"})
    return result


def build(action, v):
    """Interface command → Camera Control package (or None, if the action is special)."""
    table = {
        "iso": lambda: packet(1, 14, 3, [int(v)]),
        "shutter_angle": lambda: packet(1, 11, 3, [round(float(v) * 100)]),
        "wb": lambda: packet(1, 2, 2, [int(v["kelvin"]), int(v["tint"])]),
        "auto_wb": lambda: packet(1, 3, 0),
        "aperture_av": lambda: packet(0, 2, 128, [float(v)]),
        "focus_assign": lambda: packet(0, 0, 128, [float(v)]), # utility: absolute focus 0..1
        "mic_level": lambda: packet(2, 0, 128, [float(v)]),
        "mic_input": lambda: packet(2, 4, 1, [int(v)]),
    }
    return table[action]() if action in table else None


def stop_process():
    """End the dashboard. As a service (parent is our bash script): kill the entire group so that the script does not restart it."""
    parent = subprocess.run(["ps", "-o", "command=", "-p", str(os.getppid())], capture_output=True, text=True).stdout
    if "BM4K Autofocus Service" in parent:
        os.killpg(os.getpgid(0), signal.SIGTERM)
    else:
        os.kill(os.getpid(), signal.SIGTERM)


class App:
    def __init__(self, link, grab):
        self.link, self.grab = link, grab
        self.settings = load_settings()
        if self.settings["camera_model"] not in ("auto", *MODELS):
            self.settings["camera_model"] = "auto"
        self.link.preferred_model = self.grab.preferred_model = self.settings["camera_model"]
        self.af = FaceAF(link, grab)
        self.af.set_lens_selection(self.settings["lens_selection"])
        self.af.set_profile(self.settings["af_profile"])
        self.af.set_mode(self.settings["af_mode"])
        self.motor = PDMovieMotor()
        self.motor_af = MotorFaceAF(
            self.motor, grab, link.touch,
            on_anchor=self._save_motor_anchors,
        )
        self._restore_motor_profile()
        self.motor_error = ""
        self.motor_connecting = False
        self.motor_calibrating = False
        self.motor_travel_ready = False
        self.motor_manual_focus_ready = False
        self.clients = set()
        self.ai_state = ""
        self._ai_busy = False
        self._lens_calibrating = False

    def start(self):
        """Apply saved settings (call already inside the running event loop)."""
        if self.settings["af_enabled"]:
            self.af.set_enabled(True)

    def save(self, **changes):
        self.settings.update(changes)
        try:
            with open(SETTINGS, "w") as f:
                json.dump(self.settings, f, indent=1)
        except OSError as e:
            self.link.add_log(f"settings not saved: {e}")

    def _active_motor_profile(self):
        profiles = self.settings["motor_profiles"]
        lens_id = self.settings["manual_lens"]
        return profiles.setdefault(lens_id, {"seed": None, "anchors": []})

    def _restore_motor_profile(self):
        """Load learning data for only the selected manual lens."""
        self.motor.approach_preload = self._active_motor_profile().get("approach_preload", 0)
        self.motor_af.reset_learning()
        for anchor in self._active_motor_profile().get("anchors") or []:
            try:
                self.motor_af.prime_anchor(*anchor)
            except (TypeError, ValueError):
                continue

    def _save_motor_anchors(self, anchors):
        profile = self._active_motor_profile()
        profile["anchors"] = [list(row) for row in anchors]
        profile["seed"] = anchors[-1][1] if anchors else None
        self.save(motor_profiles=self.settings["motor_profiles"])

    def snapshot(self):
        s = self.link.state

        def first(k):
            v = s.get(k)
            return v[0] if v else None

        av = first("0.2")
        angle = first("1.11")
        wb = s.get("1.2") or []
        transport = s.get("10.1")
        d = {
            "iso": first("1.14"),
            "shutter_angle": angle / 100 if angle is not None else None,
            "shutter_speed": first("1.12"),
            "kelvin": wb[0] if wb else None,
            "tint": wb[1] if len(wb) > 1 else None,
            "av": av,
            "f": round(math.sqrt(2 ** av), 1) if av is not None else None,
            "f_text": s.get("12.10") if isinstance(s.get("12.10"), str) else None,
            "lens": s.get("12.9") if isinstance(s.get("12.9"), str) else None,
            "zoom_text": s.get("12.11") if isinstance(s.get("12.11"), str) else None,
            "rec_format": s.get("1.9"),
            "recording_fps": current_fps(s.get("1.9")),
            "sensor_fps": current_sensor_fps(s.get("1.9")),
            "format_options": format_options((s.get("10.0") or [None])[0]) if "4k" in self.link.name.casefold() else [],
            "codec_options": codec_options(s) if "4k" in self.link.name.casefold() and s.get("10.0") and s.get("1.9") else [],
            "rec": bool(transport and transport[0] == 2),
            "mic": first("2.0"),
            "mic_input": first("2.4"),
            "video_mode": s.get("1.0"),
            "codec": s.get("10.0"),
        }
        af = dict(self.af.status, enabled=self.af.enabled, profile=self.af.profile)
        detected_lens = d["lens"]
        return {"link": {"status": self.link.status, "detail": self.link.detail, "name": self.link.name},
                "d": d, "raw": s, "af": af, "log": self.link.log[-14:],
                "motor": {"connected": bool(self.motor.client and self.motor.client.is_connected),
                          "connecting": self.motor_connecting,
                          "calibrating": self.motor_calibrating,
                          "travel_ready": self.motor_travel_ready,
                          "position": self.motor.position, "error": self.motor_error,
                          "af_enabled": self.motor_af.enabled, "af": self.motor_af.status},
                "video": self.grab.available, "video_error": self.grab.error,
                "camera_model": self.settings["camera_model"], "camera_detected": model_from_name(self.link.name),
                "camera_choices": MODELS, "lens_selection": self.settings["lens_selection"],
                "lens_choices": lens_choices(detected_lens), "lens_calibrating": self._lens_calibrating,
                "manual_lens": self.settings["manual_lens"],
                "manual_lens_choices": manual_lens_choices(self.settings),
                "autostart": autostart.enabled(), "auto_iris": self.ai_state}

    async def handle(self, data):
        action, v = data.get("a"), data.get("v")
        if action == "af_enable":
            if v and self.motor.client and self.motor.client.is_connected:
                raise ValueError("Disconnect the PDMOVIE motor before enabling camera autofocus")
            self.af.set_enabled(bool(v))
            self.save(af_enabled=bool(v))
        elif action == "af_profile":
            self.af.set_profile(v)
            self.save(af_profile=v)
        elif action == "af_mode":
            self.af.set_mode(v)
            self.save(af_mode=v)
        elif action == "camera_model":
            if v not in ("auto", *MODELS):
                raise ValueError("unknown camera model")
            if v != self.settings["camera_model"]:
                if self._lens_calibrating:
                    raise ValueError("Wait for lens calibration to finish")
                if self.snapshot()["d"]["rec"]:
                    raise ValueError("camera switching is unavailable while recording")
                self.af.set_enabled(False)
                self.save(camera_model=v, af_enabled=False)
                if not self.grab.sim:
                    asyncio.get_running_loop().call_later(0.35, os.execv, sys.executable,
                                                          [sys.executable] + sys.argv)
                self.link.touch()
        elif action == "lens_selection":
            if self._lens_calibrating:
                raise ValueError("Wait for lens calibration to finish")
            allowed = {"auto", *(item["id"] for item in lens_choices(self.link.state.get("12.9")))}
            if v not in allowed:
                raise ValueError("lens profile not found")
            self.af.set_lens_selection(v)
            self.save(lens_selection=v)
        elif action == "lens_recalibrate":
            name = self.link.state.get("12.9")
            if not self.link.connected or not isinstance(name, str) or not name:
                raise ValueError("camera has not reported a lens")
            if self.settings["lens_selection"] not in ("auto", lens_slug(name)):
                raise ValueError("another lens is selected")
            if self.snapshot()["d"]["rec"]:
                raise ValueError("calibration is unavailable while recording")
            if not self._lens_calibrating:
                self._lens_calibrating = True
                asyncio.create_task(self.recalibrate_lens(name))
        elif action == "af_now":
            if self.motor.connected:
                raise ValueError("Camera autofocus is unavailable while the PDMOVIE motor is connected")
            await self.af.af_now()
        elif action == "manual_lens":
            if not _is_manual_lens_id(v) or (_is_custom_lens_id(v) and v not in self.settings["motor_profiles"]):
                raise ValueError("Manual-lens profile not found")
            if v != self.settings["manual_lens"]:
                if self.motor_connecting or self.motor_calibrating:
                    raise ValueError("Wait for motor calibration to finish")
                await self.motor_af.stop()
                await self.motor.disconnect()
                self.motor_travel_ready = False
                self.motor_manual_focus_ready = False
                self.settings["manual_lens"] = v
                self._restore_motor_profile()
                self.save(manual_lens=v, motor_profiles=self.settings["motor_profiles"])
                self.link.add_log(f"manual motor lens profile selected: {v}; calibrate lens before following")
        elif action == "manual_lens_create":
            if self.motor_connecting or self.motor_calibrating:
                raise ValueError("Wait for motor calibration to finish")
            lens_id = create_manual_lens_profile(self.settings, v)
            await self.motor_af.stop()
            await self.motor.disconnect()
            self.motor_travel_ready = False
            self.motor_manual_focus_ready = False
            self.settings["manual_lens"] = lens_id
            self._restore_motor_profile()
            self.save(manual_lens=lens_id, motor_profiles=self.settings["motor_profiles"])
            self.link.add_log(f"manual motor lens profile created: {lens_id}; calibrate lens before following")
        elif action == "motor_calibrate_lens":
            if self.motor_connecting or self.motor_calibrating:
                raise ValueError("Motor calibration is already running")
            if not self.grab.available:
                raise ValueError("Blackmagic video is required for image-based focus calibration")
            self.af.set_enabled(False)
            self.save(af_enabled=False)
            self.motor_connecting = not self.motor.connected
            self.motor_calibrating = True
            self.motor_manual_focus_ready = False
            self.link.touch()
            asyncio.create_task(self.calibrate_motor_lens())
        elif action == "motor_connect":
            if self.motor_connecting or self.motor.connected:
                return
            self.af.set_enabled(False)
            self.save(af_enabled=False)
            self.motor_connecting = True
            self.link.touch()
            asyncio.create_task(self.connect_motor())
        elif action == "motor_disconnect":
            if self.motor_calibrating:
                raise ValueError("Wait for the motor's lens-travel calibration to finish")
            await self.motor_af.stop()
            await self.motor.disconnect()
            self.motor_travel_ready = False
            self.motor_manual_focus_ready = False
            self.motor_error = ""
        elif action == "motor_position":
            if self.motor_connecting or self.motor_calibrating:
                raise ValueError("Wait for the motor's lens-travel calibration to finish")
            if not self.motor_travel_ready:
                raise ValueError("Calibrate the selected lens before moving the motor")
            await self.motor_af.stop()
            if self.af.enabled:
                raise ValueError("Stop camera autofocus before driving the PDMOVIE motor")
            try:
                position = int(v)
            except (TypeError, ValueError) as exc:
                raise ValueError("Motor position must be an integer") from exc
            await self.motor.set_position(position)
            self.motor_af.reset_learning()
            profile = self._active_motor_profile()
            profile["seed"] = position
            profile["anchors"] = []
            self.save(motor_profiles=self.settings["motor_profiles"])
            self.motor_manual_focus_ready = True
        elif action == "motor_follow":
            if self.motor_connecting or self.motor_calibrating:
                raise ValueError("Wait for the motor's lens-travel calibration to finish")
            if v:
                if not self.motor_travel_ready:
                    raise ValueError("Calibrate the selected lens before following the face")
                self.af.set_enabled(False)
                self.save(af_enabled=False)
                if self.motor_manual_focus_ready:
                    await self.motor_af.learn_current_focus()
                    self.motor_manual_focus_ready = False
            self.motor_af.set_enabled(bool(v))
        elif action == "motor_reset_learning":
            await self.motor_af.stop()
            self.motor_af.reset_learning()
            self.motor_manual_focus_ready = False
            profile = self._active_motor_profile()
            profile["seed"] = None
            profile["anchors"] = []
            self.save(motor_profiles=self.settings["motor_profiles"])
        elif action == "aperture_step":
            # shift by 1/3 stop via absolute value (like a slider): the camera does not accept "shift"
            av = (self.link.state.get("0.2") or [None])[0]
            if av is None:
                raise ValueError("the camera has not sent the aperture yet")
            await self.link.send(packet(0, 2, 128, [max(0.0, min(16.0, av + float(v)))]))
        elif action == "auto_iris":
            if not self._ai_busy:
                asyncio.ensure_future(self.auto_iris())
        elif action == "sweep":
            asyncio.ensure_future(self.run_sweep(v or {}))
        elif action == "backlash":
            asyncio.ensure_future(self.run_backlash(v or {}))
        elif action == "save_trace": # record frame by frame for the last minutes for parsing: trace.json next to the program
            rows = list(self.af.trace)
            with open(os.path.join(HERE, "trace.json"), "w") as f:
                json.dump({"rows": rows, "fields": ["t", "size", "sharp", "x", "state", "cmds"]}, f)
            self.link.add_log(f"frame record saved: {len(rows)} frames")
        elif action == "autostart":
            await asyncio.get_running_loop().run_in_executor(None, autostart.set_enabled, bool(v))
            self.link.touch()
        elif action == "quit":
            self.link.add_log("stop the service by button")
            asyncio.get_running_loop().call_later(0.4, stop_process)
        elif action == "record":
            current = list(self.link.state.get("10.1") or [0, 0])
            current[0] = 2 if v else 0
            await self.link.send(packet(10, 1, 1, current))
        elif action in ("recording_fps", "recording_resolution", "sensor_fps"):
            if self.link.name and "4k" not in self.link.name.casefold():
                raise ValueError("These recording modes have only been verified for BMPCC 4K")
            codec = (self.link.state.get("10.0") or [None])[0]
            selected = ({"fps": v} if action == "recording_fps" else
                        {"resolution": v} if action == "recording_resolution" else {"sensor_fps": v})
            await self.link.send(format_packet(self.link.state.get("1.9"), codec, **selected))
        elif action in ("recording_codec", "dynamic_range", "sharpening", "auto_exposure",
                        "display_lut", "display_lut_enabled", "timecode_source",
                        "headphone_level", "headphone_mix", "speaker_level", "phantom_power"):
            if "4k" not in self.link.name.casefold():
                raise ValueError("These settings have only been validated for BMPCC 4K")
            await self.link.send(control_packet(self.link.state, action, v))
        else:
            pkt = build(action, v)
            if pkt is None:
                raise ValueError(f"unknown action {action}")
            await self.link.send(pkt)
        self.link.add_log(f"→ {action} {v if v is not None else ''}")

    async def connect_motor(self):
        try:
            await self.motor.connect()
            self.motor_error = ""
            self.link.add_log("PDMOVIE motor connected; select the mounted lens and press Calibrate this lens")
        except Exception as exc:  # noqa: BLE001 - preserve dashboard availability
            self.motor_error = str(exc)
            self.link.add_log(f"PDMOVIE connection failed: {exc}")
            await self.motor.disconnect()
        finally:
            self.motor_connecting = False
            self.motor_calibrating = False
            self.link.touch()

    async def calibrate_motor_lens(self):
        """Run physical travel calibration, then start image-based focus learning."""
        try:
            await self.motor_af.stop()
            if not self.motor.connected:
                await self.motor.connect()
            await self.motor.calibrate_travel()
            self.motor_travel_ready = True
            profile = self._active_motor_profile()
            seed = profile.get("seed")
            self.motor_af.reset_learning()
            profile["anchors"] = []
            if isinstance(seed, int) and 0 <= seed <= 60000:
                await self.motor.set_position(seed)
                self.link.add_log(f"Returning near previous focus position {seed}")
            else:
                profile["seed"] = None
            self.save(motor_profiles=self.settings["motor_profiles"])
            self.motor_error = ""
            self.motor_af.set_enabled(True)
            self.link.add_log("Motor travel calibrated; automatic image focus search started")
        except Exception as exc:  # noqa: BLE001 - report a hardware failure to the dashboard
            self.motor_travel_ready = False
            self.motor_error = str(exc)
            self.link.add_log(f"Motor lens calibration failed: {exc}")
            await self.motor.disconnect()
        finally:
            self.motor_connecting = False
            self.motor_calibrating = False
            self.link.touch()

    async def run_backlash(self, p):
        was = self.af.enabled
        self.af.set_enabled(False)
        try:
            await self.af.backlash_test(float(p.get("x", 0.8)))
        except LinkError as e:
            self.link.add_log(f"backlash check failed: {e}")
        finally:
            if was:
                self.af.set_enabled(True)
            self.link.touch()

    async def recalibrate_lens(self, name):
        """Retry a lens sweep, preserving an existing good curve if the retry fails."""
        self._lens_calibrating = True
        slug = lens_slug(name)
        previous = load_profile(slug)
        was_enabled = self.af.enabled
        self.af.set_enabled(False)
        try:
            result = await self.af.calibrate_lens(slug, name)
            if result.get("no_distance") and previous and previous.get("curve"):
                save_profile(slug, previous)
                self.link.add_log("retry did not yield a curve; previous profile kept")
            else:
                self.link.add_log("lens recalibration finished")
        except Exception as e:  # noqa: BLE001 — service must remain available
            self.link.add_log(f"calibration failed: {type(e).__name__}: {e}")
            if previous:
                save_profile(slug, previous)
        finally:
            self._lens_calibrating = False
            if was_enabled:
                self.af.set_enabled(True)
            self.link.touch()

    async def run_sweep(self, p):
        was = self.af.enabled
        self.af.set_enabled(False)
        try:
            await self.af.sweep(float(p.get("lo", 0.7)), float(p.get("hi", 0.95)), float(p.get("step", 0.01)))
        except LinkError as e:
            self.link.add_log(f"search failed: {e}")
        finally:
            if was:
                self.af.set_enabled(True)
            self.link.touch()

    # ---- software auto iris ----
    def region_luma(self):
        """Average brightness of the face (or center of the frame, if there is no face) in the camera image, 0–255."""
        frame, _ = self.grab.latest()
        if frame is None:
            return None
        h, w = frame.shape[:2]
        box = (self.motor_af.status.get("box") if self.motor_af.enabled
               else self.af.status.get("box") if self.af.enabled else None)
        if box:
            x, y, bw, bh = box
            x0, y0, x1, y1 = x + bw * 0.15, y + bh * 0.15, x + bw * 0.85, y + bh * 0.85
        else:
            x0, y0, x1, y1 = 0.3, 0.25, 0.7, 0.75
        crop = frame[int(y0 * h):int(y1 * h), int(x0 * w):int(x1 * w)]
        return float(cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY).mean()) if crop.size else None

    def _set_ai(self, text):
        self.ai_state = text
        self.link.add_log(f"auto iris: {text}")

    async def auto_iris(self):
        """Select the aperture so that the face has the target brightness. Several steps with checking the picture."""
        self._ai_busy = True
        self._set_ai("I'm selecting...")
        try:
            last_asked = None
            for _ in range(8):
                samples = []
                for _ in range(3):
                    luma = self.region_luma()
                    if luma is not None:
                        samples.append(luma)
                    await asyncio.sleep(0.08)
                av = (self.link.state.get("0.2") or [None])[0]
                if not samples or av is None:
                    self._set_ai("no picture or aperture data")
                    return
                if last_asked is not None and abs(last_asked - av) > 0.15:
                    self._set_ai("the aperture has reached the lens limit")
                    return
                # lack of light in the feet; 0.8 - margin so as not to sway
                ev = 0.8 * AUTO_IRIS_GAMMA * math.log2(AUTO_IRIS_TARGET / max(statistics.median(samples), 1.0))
                if abs(ev) < 0.2:
                    self._set_ai(f"done, f/{math.sqrt(2 ** av):.1f}")
                    return
                last_asked = max(0.0, min(16.0, av - ev)) # light +1 stop = AV −1
                await self.link.send(packet(0, 2, 128, [last_asked]))
                await asyncio.sleep(1.0)
            self._set_ai("ready")
        except LinkError as e:
            self._set_ai(f"not sent: {e}")
        finally:
            self._ai_busy = False
            self.link.touch()

    # ---- HTTP ----
    async def index(self, request):
        return web.FileResponse(os.path.join(HERE, "web", "index.html"))

    async def ws(self, request):
        ws = web.WebSocketResponse(heartbeat=20)
        await ws.prepare(request)
        self.clients.add(ws)
        await ws.send_str(json.dumps(self.snapshot()))
        try:
            async for msg in ws:
                if msg.type == WSMsgType.TEXT:
                    try:
                        await self.handle(json.loads(msg.data))
                    except LinkError as e:
                        self.link.add_log(f"not sent: {e}")
                    except Exception as e:  # noqa: BLE001
                        self.link.add_log(f"command error: {type(e).__name__}: {e}")
        finally:
            self.clients.discard(ws)
        return ws

    async def autosave_trace(self):
        """Once every 20 seconds, it saves a frame-by-frame record in trace.json so that restarting the service does not erase it."""
        loop = asyncio.get_running_loop()

        def dump():
            rows = list(self.af.trace)
            if rows:
                with open(os.path.join(HERE, "trace.json"), "w") as f:
                    json.dump({"rows": rows, "fields": ["t", "size", "sharp", "x", "state", "cmds"]}, f)

        while True:
            await asyncio.sleep(20)
            try:
                await loop.run_in_executor(None, dump)
            except OSError:
                pass

    async def broadcaster(self):
        while True:
            await self.link.changed.wait()
            self.link.changed.clear()
            payload = json.dumps(self.snapshot())
            for c in list(self.clients):
                try:
                    await c.send_str(payload)
                except Exception:  # noqa: BLE001
                    self.clients.discard(c)
            await asyncio.sleep(0.1)

    def _encode_preview(self, frame):
        h, w = frame.shape[:2]
        small = cv2.resize(frame, (640, int(h * 640 / w)))
        box = (self.motor_af.status.get("box") if self.motor_af.enabled
               else self.af.status.get("box") if self.af.enabled else None)
        if box:
            x, y, bw, bh = box
            H, W = small.shape[:2]
            cv2.rectangle(small, (int(x * W), int(y * H)), (int((x + bw) * W), int((y + bh) * H)), (80, 220, 120), 2)
        return cv2.imencode(".jpg", small, [cv2.IMWRITE_JPEG_QUALITY, 70])[1].tobytes()

    async def preview(self, request):
        resp = web.StreamResponse(headers={"Content-Type": "multipart/x-mixed-replace; boundary=frame",
                                           "Cache-Control": "no-cache"})
        await resp.prepare(request)
        loop = asyncio.get_running_loop()
        last = 0.0
        try:
            while True:
                frame, st = self.grab.latest()
                if frame is None or st == last:
                    await asyncio.sleep(0.03)
                    continue
                last = st
                jpg = await loop.run_in_executor(None, self._encode_preview, frame)
                await resp.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n" % len(jpg)
                                 + jpg + b"\r\n")
                await asyncio.sleep(0.07)
        except Exception: # noqa: BLE001 - the client closed the page
            pass
        return resp

    async def full_frame(self, request):
        frame, _ = self.grab.latest()
        if frame is None:
            raise web.HTTPServiceUnavailable(text="Blackmagic video is unavailable")
        loop = asyncio.get_running_loop()

        def encode():
            return cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 92])[1].tobytes()

        jpg = await loop.run_in_executor(None, encode)
        return web.Response(body=jpg, content_type="image/jpeg",
                            headers={"Cache-Control": "no-store"})


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--cam", type=int, default=None,
                    help="Blackmagic number in OpenCV; other brands are rejected")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--sim", action="store_true", help="camera and pictures simulator")
    ap.add_argument("--no-browser", action="store_true")
    args = ap.parse_args()
    sys.stdout.reconfigure(line_buffering=True) # service log without delay

    link = SimLink() if args.sim else CameraLink(wanted=usb_present)
    hub = VideoHub(sim=args.sim, index=args.cam, on_change=link.touch)
    prev = os.path.join(HERE, "trace.json")
    if os.path.exists(prev): # we don’t lose the record of the last launch: restarting the service would otherwise erase what needs to be parsed
        try:
            os.replace(prev, os.path.join(HERE, "trace_prev.json"))
        except OSError:
            pass
    app_state = App(link, hub)
    app = web.Application()
    app.add_routes([web.get("/", app_state.index), web.get("/ws", app_state.ws),
                    web.get("/preview.mjpg", app_state.preview),
                    web.get("/frame.jpg", app_state.full_frame)])
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", args.port).start()
    url = f"http://127.0.0.1:{args.port}"
    print(f"Dashboard: {url} (Ctrl+C - stop)")
    if not args.no_browser:
        webbrowser.open(url)
    app_state.start()
    try:
        await asyncio.gather(link.run(), hub.watch(), app_state.broadcaster(), app_state.autosave_trace())
    finally:
        app_state.motor_af.set_enabled(False)
        await app_state.motor.disconnect()
        await runner.cleanup()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\nStopped.")
