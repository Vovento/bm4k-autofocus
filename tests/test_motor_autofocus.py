"""Checks for learned manual-lens focus prediction."""

import os
import sys
import asyncio
from unittest.mock import patch
import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from motor_autofocus import (FocusAtMotorLimit, MAX_POSITION, MIN_POSITION,
                             MotorFaceAF, expected_sharpness_from_anchors,
                             predicted_face_size, target_from_anchors)


def test_prediction():
    assert target_from_anchors(0.2, []) is None
    assert target_from_anchors(0.2, [(0.2, 3600, 100.0)]) == 3600
    anchors = [(0.1, 5000, 100.0), (0.2, 3000, 120.0)]
    assert 3900 <= target_from_anchors(0.14, anchors) <= 4100
    assert MIN_POSITION <= target_from_anchors(0.01, anchors) <= MAX_POSITION
    assert MIN_POSITION <= target_from_anchors(0.9, anchors) <= MAX_POSITION


def test_three_verified_distances_cover_intermediate_motion():
    anchors = [(0.1266, 14800, 145.3), (0.2156, 13300, 85.1),
               (0.2969, 12000, 61.6)]
    assert 13300 < target_from_anchors(0.17, anchors) < 14800
    assert 12000 < target_from_anchors(0.25, anchors) < 13300
    assert expected_sharpness_from_anchors(0.17, anchors) is not None
    assert expected_sharpness_from_anchors(0.31, anchors) is not None
    assert expected_sharpness_from_anchors(0.4, anchors) is None


def test_motion_lead_is_directional_and_bounded():
    assert predicted_face_size(0.2, 0.02) == 0.2
    assert 0.2 < predicted_face_size(0.2, 0.2) < 0.22
    assert 0.18 < predicted_face_size(0.2, -0.2) < 0.2
    assert predicted_face_size(0.2, 10) < 0.22


def test_tracked_intermediate_distance_uses_prediction_without_scan():
    class Motor:
        connected = True
        position = 13300

        async def set_position(self, position):
            self.position = position

    motor = Motor()
    af = MotorFaceAF(motor, None)
    af.prime_anchor(0.1266, 14800, 145.3)
    af.prime_anchor(0.2156, 13300, 85.1)
    af.enabled = True
    samples = 0

    async def sample(*_args, **_kwargs):
        nonlocal samples
        samples += 1
        await asyncio.sleep(0.2)
        if samples >= 7:
            af.enabled = False
        # A low score while the geared motor is moving must not start a sweep.
        return 20.0, 0.17, (0.4, 0.3, 0.2, 0.3)

    async def unexpected_scan(*_args, **_kwargs):
        raise AssertionError("calibrated intermediate distance should not scan")

    af._sample = sample
    af._scan = unexpected_scan
    asyncio.run(af._run())
    assert 13300 < motor.position < 14800


def test_sustained_face_motion_updates_target():
    class Motor:
        connected = True
        position = 13300

        async def set_position(self, position):
            self.position = position

    motor = Motor()
    af = MotorFaceAF(motor, None)
    for anchor in ((0.1266, 14800, 145.3), (0.2156, 13300, 85.1),
                   (0.2969, 12000, 61.6)):
        af.prime_anchor(*anchor)
    af.enabled = True
    samples = 0

    async def sample(*_args, **_kwargs):
        nonlocal samples
        samples += 1
        await asyncio.sleep(0.2)
        if samples >= 7:
            af.enabled = False
        return 80.0, 0.235, (0.4, 0.3, 0.235, 0.3)

    af._sample = sample
    asyncio.run(af._run())
    assert 12900 <= motor.position <= 13000


def test_stationary_face_jitter_does_not_restart_focus_search():
    class Motor:
        connected = True
        position = 12800

        async def set_position(self, _position):
            raise AssertionError("stationary face must not move motor")

    af = MotorFaceAF(Motor(), None)
    af.prime_anchor(0.28, 12800, 100.0)
    af.enabled = True
    samples = 0

    async def sample(*_args, **_kwargs):
        nonlocal samples
        samples += 1
        await asyncio.sleep(0.1)
        if samples >= 12:
            af.enabled = False
        # Three percent Vision variation was seen while the user sat still.
        return 90.0, 0.28 * (1.03 if samples % 2 else 0.97), (0.4, 0.3, 0.28, 0.3)

    async def unexpected_scan(*_args, **_kwargs):
        raise AssertionError("stationary face must not start another scan")

    af._sample = sample
    af._scan = unexpected_scan
    asyncio.run(af._run())
    assert af.status["searches"] == 0


def test_blurred_start_finds_face_before_local_focus_scan():
    class Motor:
        connected = True
        position = 0

        async def set_position(self, position):
            self.position = position

    motor = Motor()
    af = MotorFaceAF(motor, None)
    af.enabled = True

    async def sample(*_args, **_kwargs):
        if motor.position < 9000:
            return None
        sharp = max(1.0, 100.0 - abs(motor.position - 12000) / 100)
        return sharp, 0.2, (0.4, 0.3, 0.2, 0.3)

    async def no_wait(*_args, **_kwargs):
        return None

    af._sample = sample
    with patch("motor_autofocus.asyncio.sleep", no_wait):
        assert asyncio.run(af._bootstrap_face()) is True
    assert motor.position == 12000


def test_blurred_start_without_face_restores_start_position():
    class Motor:
        connected = True
        position = 0

        async def set_position(self, position):
            self.position = position

    motor = Motor()
    af = MotorFaceAF(motor, None)
    af.enabled = True

    async def no_face(*_args, **_kwargs):
        return None

    async def no_wait(*_args, **_kwargs):
        return None

    af._sample = no_face
    with patch("motor_autofocus.asyncio.sleep", no_wait):
        assert asyncio.run(af._bootstrap_face()) is False
    assert motor.position == 0


def test_manual_focus_is_learned_without_moving_motor():
    class Motor:
        connected = True
        position = 13900

        async def set_position(self, _position):
            raise AssertionError("learning current focus must not move the lens")

    saved = []
    af = MotorFaceAF(Motor(), None, on_anchor=lambda anchors: saved.append(list(anchors)))

    async def sample(*_args, **_kwargs):
        return 65.0, 0.22, (0.3, 0.3, 0.22, 0.4)

    af._sample = sample
    asyncio.run(af.learn_current_focus())
    assert af.anchors == [(0.22, 13900, 65.0)]
    assert saved[-1] == af.anchors


def test_first_scan_checks_both_limits_and_rejects_edge_peak():
    class Motor:
        connected = True
        position = 3600

        async def set_position(self, position):
            self.position = position

    motor = Motor()
    af = MotorFaceAF(motor, None)
    af.enabled = True
    checked = []

    async def score(position, _size):
        motor.position = position
        checked.append(position)
        return float(position)

    af._score = score
    try:
        asyncio.run(af._scan(0.2))
    except FocusAtMotorLimit:
        pass
    else:
        raise AssertionError("edge peak must not be reported as achieved focus")
    assert MIN_POSITION in checked and MAX_POSITION in checked
    assert af.anchors == []
    assert motor.position == MAX_POSITION


def test_first_scan_stops_when_image_stops_responding_to_motor():
    class Motor:
        connected = True
        position = None

        async def set_position(self, position):
            self.position = position

    motor = Motor()
    af = MotorFaceAF(motor, None)
    af.enabled = True
    checked = []

    async def score(position, _size):
        motor.position = position
        checked.append(position)
        # Simulate visible optical movement until a short-throw lens reaches
        # its stop. Sharpness peaks earlier, but the stopping criterion is the
        # lack of further image change, not the location of that peak.
        af._last_score_visual = (np.full((4, 4), min(position, 18000) / 3000 * 8), 0.1)
        return max(1.0, 200.0 - abs(position - 12000) / 100)

    af._score = score
    result = asyncio.run(af._scan(0.2))
    assert result is not None and result[0] == 12000
    assert max(checked) <= 27000
    assert MAX_POSITION not in checked


def test_first_scan_refines_peak_between_coarse_steps():
    class Motor:
        connected = True
        position = None

        async def set_position(self, position):
            self.position = position

    motor = Motor()
    af = MotorFaceAF(motor, None)
    af.enabled = True

    async def score(position, _size):
        motor.position = position
        return max(1.0, 200.0 - abs(position - 12800) / 15)

    af._score = score
    result = asyncio.run(af._scan(0.28))
    assert result is not None and result[0] == 12800
    assert motor.position == 12800


def test_unchanged_image_from_start_is_not_called_a_stop():
    class Motor:
        connected = True
        position = None

        async def set_position(self, position):
            self.position = position

    motor = Motor()
    af = MotorFaceAF(motor, None)
    af.enabled = True
    checked = []

    async def score(position, _size):
        motor.position = position
        checked.append(position)
        af._last_score_visual = (np.zeros((4, 4)), 0.1)
        return max(1.0, 100.0 - abs(position - 12000) / 100)

    af._score = score
    asyncio.run(af._scan(0.2))
    assert MAX_POSITION in checked


def test_seeded_scan_returns_to_sharp_peak_without_sweeping_full_range():
    class Motor:
        connected = True
        position = 14000

        async def set_position(self, position):
            self.position = position

    motor = Motor()
    af = MotorFaceAF(motor, None)
    af.enabled = True
    checked = []

    async def score(position, _size):
        motor.position = position
        checked.append(position)
        return max(1.0, 100.0 - abs(position - 14200) / 30)

    af._score = score
    result = asyncio.run(af._scan(0.2, center=motor.position))
    assert result is not None and result[0] == 14200
    assert max(checked) < 16000 and min(checked) > 12000
    assert motor.position == 14200


def test_restored_anchor_starts_tracking_without_a_new_scan():
    class Motor:
        connected = True
        position = 14300

    af = MotorFaceAF(Motor(), None)
    af.prime_anchor(0.18, 14300, 180.0)
    af.enabled = True

    async def sample(*_args, **_kwargs):
        af.enabled = False
        return 175.0, 0.18, (0.4, 0.3, 0.2, 0.3)

    async def unexpected_scan(*_args, **_kwargs):
        raise AssertionError("restored focus should not start a scan")

    af._sample = sample
    af._scan = unexpected_scan
    asyncio.run(af._run())
    assert af.status["learned_points"] == 1
    assert af.status["searches"] == 0


def test_unverified_initial_focus_stops_after_two_scans():
    class Motor:
        connected = True
        position = 14300

    af = MotorFaceAF(Motor(), None)
    af.enabled = True
    scans = []

    async def sample(*_args, **_kwargs):
        return 80.0, 0.18, (0.4, 0.3, 0.2, 0.3)

    async def scan(*_args, **_kwargs):
        scans.append(True)
        return None

    af._sample = sample
    af._wait_still_face = sample
    af._scan = scan
    asyncio.run(af._run())
    assert len(scans) == 2
    assert af.status["state"] == "focus not verified; holding previous position"


def test_stable_soft_focus_refinement_requires_measured_improvement():
    class Motor:
        connected = True
        position = 13300

        async def set_position(self, position):
            self.position = position

    motor = Motor()
    saved = []
    af = MotorFaceAF(motor, None, on_anchor=lambda anchors: saved.append(list(anchors)))
    af.prime_anchor(0.2, 13300, 100)

    async def score(position, _size):
        motor.position = position
        return 100.0 + max(0, 400 - abs(position - 13500)) / 5

    af._score = score
    result = asyncio.run(af._refine_soft_focus(0.2))
    assert result is not None and result[0] == 13500
    assert motor.position == 13500
    assert len(af.anchors) == 1 and af.anchors[0][1] == 13500
    assert saved and saved[-1][0][1] == 13500

    motor.position = 13500

    async def nearly_flat(position, _size):
        motor.position = position
        return 100.0 + (1 if position != 13500 else 0)

    af._score = nearly_flat
    assert asyncio.run(af._refine_soft_focus(0.2)) is None
    assert motor.position == 13500
    assert len(saved) == 1


if __name__ == "__main__":
    test_prediction()
    test_three_verified_distances_cover_intermediate_motion()
    test_motion_lead_is_directional_and_bounded()
    test_tracked_intermediate_distance_uses_prediction_without_scan()
    test_sustained_face_motion_updates_target()
    test_stationary_face_jitter_does_not_restart_focus_search()
    test_blurred_start_finds_face_before_local_focus_scan()
    test_blurred_start_without_face_restores_start_position()
    test_manual_focus_is_learned_without_moving_motor()
    test_first_scan_checks_both_limits_and_rejects_edge_peak()
    test_first_scan_stops_when_image_stops_responding_to_motor()
    test_first_scan_refines_peak_between_coarse_steps()
    test_unchanged_image_from_start_is_not_called_a_stop()
    test_seeded_scan_returns_to_sharp_peak_without_sweeping_full_range()
    test_restored_anchor_starts_tracking_without_a_new_scan()
    test_unverified_initial_focus_stops_after_two_scans()
    test_stable_soft_focus_refinement_requires_measured_improvement()
    print("ok: test_prediction")
    print("ok: test_three_verified_distances_cover_intermediate_motion")
    print("ok: test_motion_lead_is_directional_and_bounded")
    print("ok: test_tracked_intermediate_distance_uses_prediction_without_scan")
    print("ok: test_sustained_face_motion_updates_target")
    print("ok: test_stationary_face_jitter_does_not_restart_focus_search")
    print("ok: test_blurred_start_finds_face_before_local_focus_scan")
    print("ok: test_blurred_start_without_face_restores_start_position")
    print("ok: test_manual_focus_is_learned_without_moving_motor")
    print("ok: test_first_scan_checks_both_limits_and_rejects_edge_peak")
    print("ok: test_first_scan_stops_when_image_stops_responding_to_motor")
    print("ok: test_first_scan_refines_peak_between_coarse_steps")
    print("ok: test_unchanged_image_from_start_is_not_called_a_stop")
    print("ok: test_seeded_scan_returns_to_sharp_peak_without_sweeping_full_range")
    print("ok: test_restored_anchor_starts_tracking_without_a_new_scan")
    print("ok: test_unverified_initial_focus_stops_after_two_scans")
    print("ok: test_stable_soft_focus_refinement_requires_measured_improvement")
