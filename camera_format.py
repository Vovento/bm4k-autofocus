"""BMPCC 4K recording-format controls used by the dashboard."""

from protocol import packet


# Project rates and off-speed sensor rates are separate camera settings.
FPS = (("23.976", 24, True), ("24", 24, False), ("25", 25, False),
       ("30", 30, False), ("50", 50, False), ("60", 60, False))
SENSOR_FPS = (60, 75, 80, 120)

# key, label, width, height, codecs (2 = ProRes, 3 = BRAW), windowed scan, max sensor fps.
MODES = (
    ("4k_dci", "4K DCI · 4096×2160", 4096, 2160, (2, 3), False, 60),
    ("4k_24", "4K 2.4:1 · 4096×1720", 4096, 1720, (3,), True, 75),
    ("uhd", "UHD · 3840×2160", 3840, 2160, (2, 3), True, 60),
    ("28k_anamorphic", "2.8K anamorphic · 2880×2160", 2880, 2160, (3,), True, 80),
    ("26k", "2.6K 16:9 · 2688×1512", 2688, 1512, (3,), True, 120),
    ("hd_full", "HD full sensor · 1920×1080", 1920, 1080, (2,), False, 60),
    ("hd_windowed", "HD windowed · 1920×1080", 1920, 1080, (2, 3), True, 120),
)


def options(codec):
    """Only offer resolution/codec combinations documented for the BMPCC 4K."""
    return [{"id": key, "label": label, "width": width, "height": height,
             "windowed": windowed, "max_sensor_fps": maximum,
             "fps": [rate[0] for rate in FPS],
             "sensor_fps": [rate for rate in SENSOR_FPS if rate <= maximum]}
            for key, label, width, height, codecs, windowed, maximum in MODES if codec in codecs]


def current_fps(recording_format):
    if not recording_format or len(recording_format) < 5:
        return None
    rate, _, _, _, flags = recording_format[:5]
    if flags & 1:
        return f"{rate * 1000 / 1001:.3f}".rstrip("0").rstrip(".")
    return str(rate)


def current_sensor_fps(recording_format):
    if not recording_format or len(recording_format) < 5 or not (recording_format[4] & 0b100):
        return None
    rate = recording_format[1]
    if recording_format[4] & 0b10:
        return f"{rate * 1000 / 1001:.3f}".rstrip("0").rstrip(".")
    return str(rate)


def _current_mode(values, codec):
    return next((mode for mode in MODES if values[2:4] == [mode[2], mode[3]]
                 and bool(values[4] & 0b10000) == mode[5] and codec in mode[4]), None)


def format_packet(recording_format, codec, *, fps=None, resolution=None, sensor_fps=None):
    """Change one setting while retaining the camera's other format fields.

    The command is rejected if the camera has not reported a complete format yet.
    """
    if not recording_format or len(recording_format) < 5:
        raise ValueError("The camera has not reported its recording format yet")
    if sum(v is not None for v in (fps, resolution, sensor_fps)) != 1:
        raise ValueError("Select a project rate, resolution, or sensor rate")
    values = [int(v) for v in recording_format[:5]]
    flags = values[4]
    if fps is not None:
        rate = next(((value, m_rate) for label, value, m_rate in FPS if label == str(fps)), None)
        if rate is None:
            raise ValueError("Unsupported frame rate")
        if _current_mode(values, codec) is None:
            raise ValueError("Current recording format is not verified for BMPCC 4K")
        values[0] = rate[0]
        flags = (flags | 1) if rate[1] else (flags & ~1)
    elif resolution is not None:
        mode = next((mode for mode in MODES if mode[0] == resolution and codec in mode[4]), None)
        if mode is None:
            raise ValueError("Resolution is not supported by the current codec")
        values[2:4] = [mode[2], mode[3]]
        flags = (flags | 0b10000) if mode[5] else (flags & ~0b10000)
        if (flags & 0b100) and values[1] > mode[6]:
            flags &= ~0b110
            values[1] = 0
    else:
        mode = _current_mode(values, codec)
        if mode is None:
            raise ValueError("Current recording format is not verified for BMPCC 4K")
        if str(sensor_fps) == "off":
            flags &= ~0b110
            values[1] = 0
        else:
            rate = int(sensor_fps)
            if rate not in SENSOR_FPS or rate > mode[6]:
                raise ValueError("Sensor frame rate is not supported by this resolution")
            values[1] = rate
            flags = (flags | 0b100) & ~0b10
    values[4] = flags
    return packet(1, 9, 2, values)
