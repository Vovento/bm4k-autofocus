"""Manual PDMOVIE lens-profile isolation and legacy migration checks."""

import asyncio
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from dashboard import (App, create_manual_lens_profile, manual_lens_choices,
                       normalize_manual_motor_settings)


SAMYANG_ANCHORS = [[0.1266, 14800, 145.3], [0.2156, 13300, 85.1]]


def test_legacy_learning_migrates_only_to_samyang():
    settings = normalize_manual_motor_settings({
        "motor_seed": 13300,
        "motor_anchors": SAMYANG_ANCHORS,
        "manual_lens": "veydra-mini-prime-25",
    })
    assert settings["manual_lens"] == "veydra-mini-prime-25"
    assert settings["motor_profiles"]["samyang-24-t15"] == {
        "seed": 13300, "anchors": SAMYANG_ANCHORS,
    }
    assert "veydra-mini-prime-25" not in settings["motor_profiles"]
    assert "motor_seed" not in settings and "motor_anchors" not in settings


def test_existing_profiles_never_fall_back_to_legacy_samyang_data():
    settings = normalize_manual_motor_settings({
        "manual_lens": "veydra-mini-prime-50",
        "motor_profiles": {
            "veydra-mini-prime-50": {"seed": 21000, "anchors": [[0.2, 21000, 80]]},
        },
        "motor_seed": 13300,
        "motor_anchors": SAMYANG_ANCHORS,
    })
    assert settings["motor_profiles"] == {
        "veydra-mini-prime-50": {"seed": 21000, "anchors": [[0.2, 21000, 80.0]]},
    }


def test_direction_preload_stays_with_one_lens_profile():
    settings = normalize_manual_motor_settings({
        "manual_lens": "samyang-24-t15",
        "motor_profiles": {
            "samyang-24-t15": {"seed": 14000, "anchors": [], "approach_preload": 1500},
            "veydra-mini-prime-25": {"seed": 13000, "anchors": []},
        },
    })
    assert settings["motor_profiles"]["samyang-24-t15"]["approach_preload"] == 1500
    assert "approach_preload" not in settings["motor_profiles"]["veydra-mini-prime-25"]


def test_invalid_lens_or_anchor_cannot_create_a_reusable_profile():
    settings = normalize_manual_motor_settings({
        "manual_lens": "not-a-lens",
        "motor_profiles": {
            "samyang-24-t15": {"seed": -10, "anchors": [[2, 13000, 50], [0.2, 13000, -1]]},
            "untrusted": {"seed": 3000, "anchors": [[0.2, 3000, 50]]},
        },
    })
    assert settings["manual_lens"] == "samyang-24-t15"
    assert settings["motor_profiles"] == {"samyang-24-t15": {"seed": None, "anchors": []}}


def test_choices_report_learning_per_manual_lens():
    choices = {row["id"]: row["status"] for row in manual_lens_choices({
        "motor_profiles": {"samyang-24-t15": {"anchors": SAMYANG_ANCHORS}},
    })}
    assert choices["samyang-24-t15"] == "2 learned points"
    assert choices["veydra-mini-prime-25"] == "automatic first-run learning"


def test_named_custom_lenses_have_independent_persistent_profiles():
    settings = normalize_manual_motor_settings({})
    laowa_id = create_manual_lens_profile(settings, "Laowa 17 mm T1.9")
    settings["motor_profiles"][laowa_id]["anchors"] = [[0.2, 22000, 95]]
    veydra_id = create_manual_lens_profile(settings, "My Veydra 25 on cage A")
    assert laowa_id != veydra_id
    assert settings["motor_profiles"][veydra_id]["anchors"] == []

    restored = normalize_manual_motor_settings(settings)
    choices = {row["id"]: row for row in manual_lens_choices(restored)}
    assert choices[laowa_id]["label"] == "Laowa 17 mm T1.9"
    assert choices[laowa_id]["status"] == "1 learned points"
    assert choices[veydra_id]["label"] == "My Veydra 25 on cage A"


def test_custom_lens_name_rejects_collisions_and_invalid_values():
    settings = normalize_manual_motor_settings({})
    create_manual_lens_profile(settings, "Laowa 17 mm")
    try:
        create_manual_lens_profile(settings, "  laowa   17 MM ")
    except ValueError as error:
        assert "already exists" in str(error)
    else:
        raise AssertionError("same custom lens name must not share a profile")
    for invalid in ("", "x" * 65, "bad\x00name", 42):
        try:
            create_manual_lens_profile(settings, invalid)
        except ValueError:
            pass
        else:
            raise AssertionError(f"invalid custom lens name accepted: {invalid!r}")


def test_calibrate_button_connects_learns_and_saves_selected_lens():
    class Motor:
        connected = False
        def __init__(self):
            self.calls = []
        async def connect(self):
            self.calls.append("connect")
            self.connected = True
        async def calibrate_travel(self):
            self.calls.append("stops")
        async def set_position(self, position):
            self.calls.append(("position", position))
        async def disconnect(self):
            self.calls.append("disconnect")
            self.connected = False

    class Focus:
        def __init__(self):
            self.calls = []
        async def stop(self):
            self.calls.append("stop")
        def reset_learning(self):
            self.calls.append("reset")
        def set_enabled(self, value):
            self.calls.append(("follow", value))

    class Link:
        def __init__(self):
            self.logs = []
        def add_log(self, value):
            self.logs.append(value)
        def touch(self):
            pass

    app = object.__new__(App)
    app.settings = normalize_manual_motor_settings({
        "manual_lens": "veydra-mini-prime-25",
        "motor_profiles": {"veydra-mini-prime-25": {"seed": 20000,
            "anchors": [[0.2, 20000, 80]]}},
    })
    app.motor = Motor()
    app.motor_af = Focus()
    app.link = Link()
    app.motor_connecting = True
    app.motor_calibrating = True
    app.motor_error = ""
    app.save = lambda **changes: app.settings.update(changes)
    asyncio.run(app.calibrate_motor_lens())
    assert app.motor.calls == ["connect", "stops", ("position", 20000)]
    assert app.motor_af.calls == ["stop", "reset", ("follow", True)]
    assert app.settings["motor_profiles"]["veydra-mini-prime-25"] == {"seed": 20000, "anchors": []}
    assert not app.motor_connecting and not app.motor_calibrating
    assert app.motor_error == ""


def test_connect_only_does_not_move_or_calibrate_lens():
    class Motor:
        connected = False
        def __init__(self):
            self.calls = []
        async def connect(self):
            self.calls.append("connect")
            self.connected = True
        async def calibrate_travel(self):
            self.calls.append("stops")
        async def set_position(self, value):
            self.calls.append(("position", value))
        async def disconnect(self):
            self.connected = False

    class Link:
        def add_log(self, _message):
            pass
        def touch(self):
            pass

    app = object.__new__(App)
    app.motor = Motor()
    app.link = Link()
    app.motor_connecting = True
    app.motor_calibrating = False
    app.motor_error = ""
    asyncio.run(app.connect_motor())
    assert app.motor.calls == ["connect"]
    assert app.motor.connected and not app.motor_connecting and not app.motor_calibrating


if __name__ == "__main__":
    test_legacy_learning_migrates_only_to_samyang()
    test_existing_profiles_never_fall_back_to_legacy_samyang_data()
    test_direction_preload_stays_with_one_lens_profile()
    test_invalid_lens_or_anchor_cannot_create_a_reusable_profile()
    test_choices_report_learning_per_manual_lens()
    test_named_custom_lenses_have_independent_persistent_profiles()
    test_custom_lens_name_rejects_collisions_and_invalid_values()
    test_calibrate_button_connects_learns_and_saves_selected_lens()
    test_connect_only_does_not_move_or_calibrate_lens()
    print("ok: manual lens profiles")
