"""Dashboard camera-setting packets must stay within reported BMPCC 4K capabilities."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from camera_settings import codec_options, codec_packet, control_packet, setting_packet
from protocol import decode


def values(data):
    category, parameter, dtype, operation, result = decode(data)[0]
    assert operation == 0
    return category, parameter, dtype, result


def rejects(call):
    try:
        call()
    except ValueError:
        return
    raise AssertionError("expected ValueError")


def state(codec=(3, 5), recording=(24, 0, 3840, 2160, 16)):
    return {"10.0": list(codec), "1.9": list(recording), "1.7": [1], "1.8": [0],
            "1.10": [0], "1.15": [2, 1], "4.7": [1], "2.1": [0.5],
            "2.2": [0.5], "2.3": [0.5], "2.6": [False]}


def test_codec_options_follow_current_mode():
    choices = codec_options(state())
    assert "braw:12:1" in [item["id"] for item in choices]
    assert "prores:hq" in [item["id"] for item in choices]
    braw_only = state(recording=(24, 0, 4096, 1720, 16))
    assert all(item["id"].startswith("braw:") for item in codec_options(braw_only))


def test_codec_packet_rejects_unsupported_combo():
    assert values(codec_packet(state(), "prores:lt")) == (10, 0, 1, [2, 2])
    assert values(control_packet(state(), "recording_codec", "braw:q1")) == (10, 0, 1, [3, 7])
    rejects(lambda: codec_packet(state(recording=(24, 0, 4096, 1720, 16)), "prores:hq"))
    rejects(lambda: codec_packet({"1.9": [24, 0, 3840, 2160, 16]}, "braw:q0"))


def test_enum_lut_and_audio_packets_preserve_state():
    current = state()
    assert values(setting_packet(current, "dynamic_range", 2)) == (1, 7, 1, [2])
    assert values(setting_packet(current, "sharpening", 3)) == (1, 8, 1, [3])
    assert values(setting_packet(current, "auto_exposure", 4)) == (1, 10, 1, [4])
    assert values(setting_packet(current, "timecode_source", 0)) == (4, 7, 1, [0])
    assert values(setting_packet(current, "display_lut", 3)) == (1, 15, 1, [3, 1])
    assert values(setting_packet(current, "display_lut_enabled", False)) == (1, 15, 1, [2, 0])
    assert values(setting_packet(current, "headphone_level", 0.75)) == (2, 1, 128, [0.75])
    assert values(setting_packet(current, "phantom_power", True)) == (2, 6, 0, [True])


def test_unreported_and_invalid_settings_are_rejected():
    rejects(lambda: setting_packet({}, "dynamic_range", 1))
    rejects(lambda: setting_packet(state(), "sharpening", 4))
    rejects(lambda: setting_packet(state(), "headphone_mix", 1.2))
    rejects(lambda: setting_packet(state(), "phantom_power", 1))
    rejects(lambda: setting_packet(state(), "storage", 1))


if __name__ == "__main__":
    for name, function in list(globals().items()):
        if name.startswith("test_"):
            function()
            print("ok:", name)
