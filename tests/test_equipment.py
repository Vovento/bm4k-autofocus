"""Safety checks for camera and lens selection. Run directly with the project venv."""
import asyncio
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import autofocus  # noqa: E402
from focusmodel import load_profile  # noqa: E402


class FakeLink:
    def __init__(self, lens=""):
        self.connected = True
        self.state = {"12.9": lens} if lens else {}

    def touch(self):
        pass


async def check_waits_for_matching_lens():
    link = FakeLink("Different lens")
    af = autofocus.FaceAF(link, None)
    af.set_lens_selection("test-lens")
    original_load = autofocus.load_profile
    original_curve = autofocus.set_curve
    async def no_sweep(*_args):
        raise AssertionError("A different lens must not be calibrated")
    af.calibrate_lens = no_sweep
    autofocus.load_profile = lambda _slug: {"curve": [[0, 100], [1, 1000]]}
    autofocus.set_curve = lambda _curve: None
    try:
        task = asyncio.create_task(af._prepare_lens())
        await asyncio.sleep(0.05)
        assert not task.done()
        link.state["12.9"] = "Test lens"
        slug, _profile = await asyncio.wait_for(task, 1.0)
        assert slug == "test-lens"
    finally:
        autofocus.load_profile = original_load
        autofocus.set_curve = original_curve


async def check_missing_lens_does_not_start_unknown_sweep():
    link = FakeLink()
    af = autofocus.FaceAF(link, None)
    async def no_sweep(*_args):
        raise AssertionError("Missing lens metadata must not start a sweep")
    af.calibrate_lens = no_sweep
    task = asyncio.create_task(af._prepare_lens())
    await asyncio.sleep(0.05)
    assert not task.done()
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


def check_canon_curve_is_separate_and_monotonic():
    profile = load_profile("64x-ef24-105-4l-is-usm")
    curve = profile["curve"]
    assert len(curve) >= 20 and not profile.get("no_distance")
    assert all(b[0] > a[0] and b[1] >= a[1] for a, b in zip(curve, curve[1:]))
    assert load_profile("64x-sigma-dc-18-35-1-7-hsm")["lens"] != profile["lens"]


if __name__ == "__main__":
    asyncio.run(check_waits_for_matching_lens())
    asyncio.run(check_missing_lens_does_not_start_unknown_sweep())
    check_canon_curve_is_separate_and_monotonic()
    print("ok: lens identity, missing metadata, and measured curve safeguards")
