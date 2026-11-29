"""Pocket camera models selectable for the USB-video/Bluetooth workflow."""

MODELS = {
    "4k": "Pocket Cinema Camera 4K",
    "6k": "Pocket Cinema Camera 6K",
    "6k_pro": "Pocket Cinema Camera 6K Pro",
    "6k_g2": "Pocket Cinema Camera 6K G2",
}


def model_from_name(name):
    """Resolve a macOS or BLE device name without confusing 6K with 6K Pro."""
    value = (name or "").casefold()
    if "pocket cinema camera" not in value:
        return None
    if "6k pro" in value:
        return "6k_pro"
    if "6k g2" in value:
        return "6k_g2"
    if "6k" in value:
        return "6k"
    if "4k" in value:
        return "4k"
    return None


def matches_model(name, preferred):
    return preferred == "auto" or model_from_name(name) == preferred
