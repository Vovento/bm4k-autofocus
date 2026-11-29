"""Validated BMPCC 4K Camera Control packets for dashboard settings."""

from camera_format import MODES
from protocol import packet


# Only the codecs and variants documented for, and relevant to, the BMPCC 4K.
CODECS = {
    "prores": (2, (("hq", 0, "ProRes 422 HQ"), ("422", 1, "ProRes 422"),
                    ("lt", 2, "ProRes 422 LT"), ("proxy", 3, "ProRes 422 Proxy"))),
    "braw": (3, (("q0", 0, "Blackmagic RAW Q0"), ("q1", 7, "Blackmagic RAW Q1"),
                 ("q3", 8, "Blackmagic RAW Q3"), ("q5", 1, "Blackmagic RAW Q5"),
                 ("3:1", 2, "Blackmagic RAW 3:1"), ("5:1", 3, "Blackmagic RAW 5:1"),
                 ("8:1", 4, "Blackmagic RAW 8:1"), ("12:1", 5, "Blackmagic RAW 12:1"))),
}


def _reported(state, key, count=1):
    value = state.get(key)
    if not isinstance(value, (list, tuple)) or len(value) < count:
        raise ValueError(f"The camera has not reported {key}")
    return list(value)


def _current_mode(state):
    recording = _reported(state, "1.9", 5)
    width, height, flags = recording[2:5]
    return next((mode for mode in MODES if mode[2:4] == (width, height)
                 and mode[5] == bool(flags & 0b10000)), None)


def codec_options(state):
    """Options compatible with the camera's reported resolution and sensor scan."""
    _reported(state, "10.0", 2)
    mode = _current_mode(state)
    if mode is None:
        return []
    return [{"id": f"{name}:{variant}", "label": label, "codec": code, "variant": value}
            for name, (code, variants) in CODECS.items() if code in mode[4]
            for variant, value, label in variants]


def codec_packet(state, selection):
    """Build Media 10.0 from a safe `codec:variant` dashboard identifier."""
    _reported(state, "10.0", 2)
    option = next((item for item in codec_options(state) if item["id"] == str(selection)), None)
    if option is None:
        raise ValueError("Codec is not supported by the current recording format")
    return packet(10, 0, 1, [option["codec"], option["variant"]])


_ENUMS = {
    "dynamic_range": ("1.7", 1, 7, 1, {0, 1, 2}),
    "sharpening": ("1.8", 1, 8, 1, {0, 1, 2, 3}),
    "auto_exposure": ("1.10", 1, 10, 1, {0, 1, 2, 3, 4}),
    "timecode_source": ("4.7", 4, 7, 1, {0, 1}),
}
_AUDIO = {
    "headphone_level": ("2.1", 2, 1),
    "headphone_mix": ("2.2", 2, 2),
    "speaker_level": ("2.3", 2, 3),
}


def setting_packet(state, action, value):
    """Build a packet only for a setting reported by this particular camera."""
    if action in _ENUMS:
        key, category, parameter, dtype, allowed = _ENUMS[action]
        _reported(state, key)
        try:
            selected = int(value)
        except (TypeError, ValueError) as exc:
            raise ValueError("Invalid setting value") from exc
        if selected not in allowed:
            raise ValueError("Unsupported setting value")
        return packet(category, parameter, dtype, [selected])
    if action in _AUDIO:
        key, category, parameter = _AUDIO[action]
        _reported(state, key)
        try:
            selected = float(value)
        except (TypeError, ValueError) as exc:
            raise ValueError("Invalid audio level") from exc
        if not 0.0 <= selected <= 1.0:
            raise ValueError("Audio level must be between 0 and 1")
        return packet(category, parameter, 128, [selected])
    if action == "phantom_power":
        _reported(state, "2.6")
        if not isinstance(value, bool):
            raise ValueError("Phantom power must be true or false")
        return packet(2, 6, 0, [value])
    if action in ("display_lut", "display_lut_enabled"):
        current = _reported(state, "1.15", 2)
        if action == "display_lut":
            try:
                selected = int(value)
            except (TypeError, ValueError) as exc:
                raise ValueError("Invalid display LUT") from exc
            if selected not in {0, 1, 2, 3}:
                raise ValueError("Unsupported display LUT")
            current[0] = selected
        else:
            if not isinstance(value, bool):
                raise ValueError("Display LUT switch must be true or false")
            current[1] = int(value)
        return packet(1, 15, 1, current[:2])
    raise ValueError("Unsupported or unreported camera setting")


def control_packet(state, action, value):
    """Single dashboard entry point for the exposed, capability-checked controls."""
    if action == "recording_codec":
        return codec_packet(state, value)
    return setting_packet(state, action, value)
