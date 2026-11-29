"""Recording-format packets must preserve unrelated camera settings."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from camera_format import current_fps, current_sensor_fps, format_packet, options
from protocol import decode


def values(data):
    category, parameter, dtype, operation, result = decode(data)[0]
    assert (category, parameter, dtype, operation) == (1, 9, 2, 0)
    return result


def rejects(call):
    try:
        call()
    except ValueError:
        return
    raise AssertionError("expected ValueError")


def test_m_rate_and_other_fields():
    current = [25, 48, 3840, 2160, 0b11101]
    result = values(format_packet(current, 3, fps="23.976"))
    assert result == [24, 48, 3840, 2160, 0b11101]
    assert current_fps(result) == "23.976"
    assert current_fps([60, 0, 3840, 2160, 1]) == "59.94"
    assert values(format_packet(result, 3, fps="24")) == [24, 48, 3840, 2160, 0b11100]


def test_resolution_preserves_fps_and_codec_limits():
    current = [24, 0, 4096, 2160, 1]
    assert values(format_packet(current, 3, resolution="4k_24")) == [24, 0, 4096, 1720, 0b10001]
    assert values(format_packet(current, 2, resolution="hd_full")) == [24, 0, 1920, 1080, 1]
    assert values(format_packet(current, 2, resolution="hd_windowed")) == [24, 0, 1920, 1080, 0b10001]
    assert "4k_24" not in [m["id"] for m in options(2)]
    rejects(lambda: format_packet(current, 2, resolution="4k_24"))


def test_120_sensor_rate_only_in_supported_modes():
    hd = [60, 60, 1920, 1080, 0b10000]
    result = values(format_packet(hd, 3, sensor_fps="120"))
    assert result == [60, 120, 1920, 1080, 0b10100]
    assert current_fps(result) == "60" and current_sensor_fps(result) == "120"
    assert values(format_packet(result, 3, sensor_fps="off")) == [60, 0, 1920, 1080, 0b10000]
    assert values(format_packet(result, 3, resolution="uhd")) == [60, 0, 3840, 2160, 0b10000]
    rejects(lambda: format_packet([60, 0, 1920, 1080, 0], 2, sensor_fps="120"))
    rejects(lambda: format_packet([60, 0, 3840, 2160, 16], 3, sensor_fps="120"))
    assert 120 in next(m["sensor_fps"] for m in options(3) if m["id"] == "hd_windowed")


def test_missing_or_unknown_camera_format_is_rejected():
    rejects(lambda: format_packet(None, 3, fps="25"))
    rejects(lambda: format_packet([24, 0, 6144, 3456, 0], 3, fps="25"))
    rejects(lambda: format_packet([24, 0, 4096, 2160, 0], 3, fps="120"))


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok:", name)
