"""Experimental face focus for a manual lens driven by a PDMOVIE motor.

The camera provides face location and image sharpness, but no lens distance.
This controller learns focus positions from image sharpness during this session.
It never invokes the camera's built-in AF or the motor's calibration command.
"""

import asyncio
import collections
import math
import statistics
import time

import cv2
import numpy as np

from autofocus import measure


MIN_POSITION = 0
MAX_POSITION = 60000  # tested command span for this Samyang; not a physical stop
COARSE_STEP = 3000
LOCAL_RADIUS = 5000
LOCAL_STEP = 500
FINE_STEP = 100
FINE_RADIUS = 200
LIMIT_MARGIN = 500
MOTION_VELOCITY = 0.06  # change in log face size per second
MOTION_LOOKAHEAD = 0.35  # measured geared-lens response lag
MOTION_LEAD_LIMIT = 0.08  # do not predict more than 8% size ahead
REFINE_COOLDOWN = 90  # avoid repeated focus checks during a consultation
REFINE_BLUR_RATIO = 0.60  # only investigate sustained, substantial softness
REFINE_IMPROVEMENT = 1.18  # image evidence required before replacing an anchor
DISTANCE_CHANGE = 0.05  # ignore Vision box jitter and lens focus breathing
DISTANCE_HOLD = 0.8  # require sustained change before searching again
BOOTSTRAP_POSITIONS = (3000, 6000, 9000, 12000, 15000, 18000, 21000, 24000)


class FocusAtMotorLimit(RuntimeError):
    """Image sharpness never peaked inside the tested optical search window."""


def face_focus_patch(frame, box):
    """Small aligned face crop for checking whether a focus command changed the image."""
    height, width = frame.shape[:2]
    x, y, w, h = box
    x0 = max(0, round((x + 0.25 * w) * width))
    x1 = min(width, round((x + 0.75 * w) * width))
    y0 = max(0, round((y + 0.30 * h) * height))
    y1 = min(height, round((y + 0.75 * h) * height))
    if x1 - x0 < 12 or y1 - y0 < 12:
        return None
    gray = cv2.cvtColor(frame[y0:y1, x0:x1], cv2.COLOR_BGR2GRAY)
    patch = cv2.resize(gray, (48, 48), interpolation=cv2.INTER_AREA).astype(np.float32)
    return patch - patch.mean()


def visual_change(left, right):
    """Return image change and a conservative noise threshold, or None."""
    if left is None or right is None:
        return None
    a, noise_a = left
    b, noise_b = right
    change = float(np.mean(np.abs(a - b)))
    return change, max(2.5, 3.0 * noise_a, 3.0 * noise_b)


def target_from_anchors(size, anchors):
    """Predict a motor position from learned (face-size, position) pairs."""
    if not anchors:
        return None
    pts = sorted(anchors, key=lambda row: row[0])
    if len(pts) == 1:
        return pts[0][1]
    log_size = math.log(size)
    logs = [(math.log(s), p) for s, p, _ in pts]
    lo, hi = logs[0], logs[-1]
    for left, right in zip(logs, logs[1:]):
        if left[0] <= log_size <= right[0]:
            lo, hi = left, right
            break
    else:
        if log_size < logs[0][0]:
            lo, hi = logs[:2]
        elif log_size > logs[-1][0]:
            lo, hi = logs[-2:]
    span = hi[0] - lo[0]
    if span < 0.03:
        return round((lo[1] + hi[1]) / 2)
    t = (log_size - lo[0]) / span
    # Extrapolation is intentionally limited until another focus point is learned.
    t = max(-0.5, min(1.5, t))
    return max(MIN_POSITION, min(MAX_POSITION, round(lo[1] + t * (hi[1] - lo[1]))))


def expected_sharpness_from_anchors(size, anchors):
    """Estimate the verified sharpness at a face size within learned coverage."""
    if len(anchors) < 2:
        return None
    pts = sorted(anchors, key=lambda row: row[0])
    low, high = math.log(pts[0][0]), math.log(pts[-1][0])
    x = math.log(size)
    # A few centimeters outside a measured endpoint still use the model.
    # Beyond that, request an optical check instead of trusting extrapolation.
    if x < low - 0.06 or x > high + 0.06:
        return None
    if x <= low:
        return pts[0][2]
    if x >= high:
        return pts[-1][2]
    for (s0, _, q0), (s1, _, q1) in zip(pts, pts[1:]):
        a, b = math.log(s0), math.log(s1)
        if a <= x <= b:
            t = (x - a) / (b - a) if b > a else 0.0
            return math.exp(math.log(q0) * (1 - t) + math.log(q1) * t)
    return None


def predicted_face_size(size, velocity):
    """Aim ahead only while the face is moving, with a bounded lead."""
    if abs(velocity) < MOTION_VELOCITY:
        return size
    lead = max(-MOTION_LEAD_LIMIT,
               min(MOTION_LEAD_LIMIT, velocity * MOTION_LOOKAHEAD))
    return size * math.exp(lead)


class MotorFaceAF:
    def __init__(self, motor, grab, touch=lambda: None, on_anchor=lambda *_: None):
        self.motor, self.grab, self.touch = motor, grab, touch
        self.on_anchor = on_anchor
        self.enabled = False
        self.task = None
        self._stamp = 0.0
        self._sizes = collections.deque(maxlen=5)
        self._size_history = collections.deque(maxlen=32)
        self._size_velocity = 0.0
        self._last_face_patch = None
        self._last_score_visual = None
        self._last_sample_size = None
        self.anchors = []  # (face size, motor position, verified sharpness)
        self.status = {"state": "off", "box": None, "sharp": None, "position": None,
                       "learned_points": 0, "searches": 0}

    def _publish(self, **changes):
        self.status.update(changes)
        self.touch()

    def set_enabled(self, enabled):
        if enabled == self.enabled:
            return
        self.enabled = enabled
        if enabled:
            if not self.motor.connected:
                self.enabled = False
                raise ConnectionError("Connect the PDMOVIE motor first")
            self.task = asyncio.create_task(self._run())
        else:
            if self.task:
                self.task.cancel()
                self.task = None
            self._publish(state="off", box=None)

    async def stop(self):
        """Wait for a cancelled scan to restore its starting position."""
        task = self.task
        self.set_enabled(False)
        if task:
            try:
                await task
            except asyncio.CancelledError:
                pass

    def reset_learning(self):
        self.anchors.clear()
        self._publish(learned_points=0, state="learning reset")

    def prime_anchor(self, size, position, sharp):
        """Restore a previously verified focus point for the mounted manual lens."""
        if not (0 < size < 1 and MIN_POSITION <= position <= MAX_POSITION and sharp > 0):
            raise ValueError("Invalid motor focus anchor")
        self.anchors.append((float(size), int(position), float(sharp)))
        self.anchors = self.anchors[-12:]
        self._publish(learned_points=len(self.anchors))

    async def learn_current_focus(self):
        """Trust a focus position selected by the user without scanning away.

        The current image must contain a steady face. The user chooses whether
        this position looks sharp; image scores alone cannot certify that.
        """
        position = self.motor.position
        if position is None or not self.motor.connected:
            raise ValueError("Motor is not ready to learn the current focus")
        samples = []
        for _ in range(3):
            sample = await self._sample(timeout=0.8)
            if sample is not None:
                samples.append(sample)
        if len(samples) < 2:
            raise ValueError("A visible face is required to use the current focus")
        sizes = [row[1] for row in samples]
        if max(sizes) / min(sizes) > 1.05:
            raise ValueError("Keep the face still while saving the current focus")
        self.anchors.clear()
        self.prime_anchor(statistics.median(sizes), position,
                          statistics.median(row[0] for row in samples))
        self.on_anchor(self.anchors)
        self._publish(position=position, state="current focus learned")

    async def _sample(self, timeout=1.5):
        deadline = time.monotonic() + timeout
        loop = asyncio.get_running_loop()
        while time.monotonic() < deadline:
            if not self.grab.available:
                await asyncio.sleep(0.1)
                continue
            frame, stamp = self.grab.latest()
            if frame is not None and stamp != self._stamp:
                self._stamp = stamp
                m = await loop.run_in_executor(None, measure, frame)
                if m is not None:
                    self._sizes.append(m[1])
                    size = statistics.median(self._sizes)
                    self._last_sample_size = size
                    now = time.monotonic()
                    self._size_history.append((now, math.log(size)))
                    while self._size_history and now - self._size_history[0][0] > 0.55:
                        self._size_history.popleft()
                    if len(self._size_history) >= 2:
                        first_at, first_log_size = self._size_history[0]
                        span = now - first_at
                        self._size_velocity = ((math.log(size) - first_log_size) / span
                                               if span >= 0.25 else 0.0)
                    # The eye-only score changes sharply with blinks and gaze.
                    # In a live stationary 25-frame sample its variation was
                    # about 19%, versus 7-10% for the face and central face.
                    # Use those steadier regions to compare motor positions.
                    sharp = (m[4] + m[6]) / 2 if m[6] is not None else m[4]
                    self._last_face_patch = face_focus_patch(frame, m[2])
                    self._publish(box=m[2], sharp=round(sharp, 1))
                    return sharp, size, m[2]
                self._publish(box=None)
                self._sizes.clear()
                self._size_history.clear()
                self._size_velocity = 0.0
                self._last_face_patch = None
            await asyncio.sleep(0.02)
        return None

    async def _score(self, position, reference_size):
        self._last_score_visual = None
        previous = self.motor.position
        await self.motor.set_position(position)
        self._publish(position=position, state=f"checking focus {position}")
        # A command acknowledgement arrives before the geared lens has stopped.
        # A measured 1,000-unit step took about one second to settle on the
        # user's geared Samyang. In-motion frames can score much sharper than
        # the final position, so wait for travel before comparing positions.
        travel = abs(position - previous) if previous is not None else 3000
        await asyncio.sleep(min(4.0, 0.45 + travel / 1200))
        readings = []
        patches = []
        for _ in range(3):
            result = await self._sample(timeout=0.4)
            if result is None:
                continue
            sharp, size, _ = result
            # Focus breathing changes the face box even when the person is
            # stationary. Reject only a large displacement during a scan.
            if abs(math.log(size / reference_size)) > 0.08:
                return None  # face moved too much; this comparison is invalid
            readings.append(sharp)
            if self._last_face_patch is not None:
                patches.append(self._last_face_patch.copy())
        if len(patches) >= 2:
            visual = np.median(np.stack(patches), axis=0)
            noise = statistics.median(float(np.mean(np.abs(p - visual))) for p in patches)
            self._last_score_visual = (visual, noise)
        return statistics.median(readings) if len(readings) >= 2 else None

    async def _wait_still_face(self, seconds=0.9, timeout=8):
        deadline = time.monotonic() + timeout
        stable_since = None
        reference = None
        while self.enabled and time.monotonic() < deadline:
            sample = await self._sample(timeout=1)
            if sample is None:
                stable_since = reference = None
                continue
            _, size, box = sample
            center = (box[0] + box[2] / 2, box[1] + box[3] / 2)
            if reference is None or abs(math.log(size / reference[0])) > 0.03 or (
                    abs(center[0] - reference[1][0]) > 0.02 or
                    abs(center[1] - reference[1][1]) > 0.02):
                reference = (size, center)
                stable_since = time.monotonic()
            elif time.monotonic() - stable_since >= seconds:
                return sample
        self._publish(state="waiting for face to settle")
        return None

    async def _bootstrap_face(self):
        """Find a visible face when the lens starts too blurred for Vision.

        This is a bounded image search, not a physical end-stop calibration.
        It runs once per AF start and only while Blackmagic video is available.
        """
        starting_position = self.motor.position
        visible = []
        positioned = False
        try:
            for position in BOOTSTRAP_POSITIONS:
                if not self.enabled or not self.motor.connected:
                    return False
                if position != self.motor.position:
                    previous = self.motor.position
                    await self.motor.set_position(position)
                    self._publish(position=position, state="finding visible face")
                    travel = abs(position - previous) if previous is not None else 3000
                    await asyncio.sleep(min(4.0, 0.45 + travel / 1200))
                readings = []
                for _ in range(2):
                    sample = await self._sample(timeout=0.8)
                    if sample is not None:
                        readings.append(sample[0])
                if readings:
                    visible.append((statistics.median(readings), position))
                    if len(visible) >= 5:
                        break
            if not visible:
                self._publish(state="no face found in focus range; move in front of camera")
                return False
            best = max(visible)[1]
            if self.motor.position != best:
                previous = self.motor.position
                await self.motor.set_position(best)
                self._publish(position=best, state="face visible; refining focus")
                await asyncio.sleep(min(4.0, 0.45 + abs(best - previous) / 1200))
            self._sizes.clear()
            self._size_history.clear()
            self._size_velocity = 0.0
            positioned = True
            return True
        finally:
            if (not positioned and self.motor.connected and starting_position is not None
                    and self.motor.position != starting_position):
                await self.motor.set_position(starting_position)
                self._publish(position=starting_position)

    async def _scan(self, size, center=None):
        starting_position = self.motor.position
        if center is None:
            positions = list(range(MIN_POSITION, MAX_POSITION + 1, COARSE_STEP))
            if positions[-1] != MAX_POSITION:
                positions.append(MAX_POSITION)
            self._publish(state="finding face focus (first scan)")
        else:
            center = max(MIN_POSITION, min(MAX_POSITION, round(center)))
            positions = [center]
            self._publish(state="refining face focus")
        scores = {}
        previous_visual = None
        visual_motion_seen = False
        visual_motion_steps = 0
        still_visual_steps = 0
        succeeded = False
        try:
            for position in positions:
                score = await self._score(position, size)
                if score is None:
                    self._publish(state="face moved during focus scan; retrying")
                    return None
                scores[position] = score
                if center is None:
                    change = visual_change(previous_visual, self._last_score_visual)
                    if change is not None:
                        difference, noise_limit = change
                        if difference > 1.8 * noise_limit:
                            visual_motion_steps += 1
                            visual_motion_seen = visual_motion_steps >= 2
                            still_visual_steps = 0
                        elif difference <= noise_limit and visual_motion_seen:
                            still_visual_steps += 1
                        else:
                            still_visual_steps = 0
                    previous_visual = self._last_score_visual
                    if still_visual_steps >= 3:
                        # The motor exposes no verified encoder or stop signal.
                        # Repeated unchanged camera images after earlier focus
                        # movement suggest that the lens has stopped responding.
                        self._publish(state="lens image stopped changing; refining focus")
                        break
            # A coarse 3,000-unit sweep can land beside the actual peak.
            # Refine its best point with 500-unit steps before the final
            # 100-unit check, just as for a seeded local search.
            local_center = center if center is not None else max(scores, key=scores.get)
            if local_center is not None:
                for neighbor in (local_center - LOCAL_STEP, local_center + LOCAL_STEP):
                    if MIN_POSITION <= neighbor <= MAX_POSITION:
                        score = await self._score(neighbor, size)
                        if score is None:
                            self._publish(state="face moved during focus scan; retrying")
                            return None
                        scores[neighbor] = score
                best_neighbor = max(scores, key=scores.get)
                if best_neighbor != local_center:
                    direction = 1 if best_neighbor > local_center else -1
                    cursor = best_neighbor
                    declines = 0
                    while abs(cursor - local_center) < LOCAL_RADIUS:
                        cursor += direction * LOCAL_STEP
                        if not MIN_POSITION <= cursor <= MAX_POSITION:
                            break
                        score = await self._score(cursor, size)
                        if score is None:
                            self._publish(state="face moved during focus scan; retrying")
                            return None
                        scores[cursor] = score
                        peak = max(scores.values())
                        declines = declines + 1 if score < peak * 0.7 else 0
                        if declines >= 2:
                            break
            coarse_best = max(scores, key=scores.get)
            # A center may look much sharper than positions 500 units away and
            # still be visibly soft. Always inspect its immediate neighbors.
            fine_positions = range(max(MIN_POSITION, coarse_best - FINE_RADIUS),
                                   min(MAX_POSITION, coarse_best + FINE_RADIUS) + 1, FINE_STEP)
            for position in fine_positions:
                if position not in scores:
                    score = await self._score(position, size)
                    if score is None:
                        self._publish(state="face moved during focus scan; retrying")
                        return None
                    scores[position] = score
            best = max(scores, key=scores.get)
            verified = await self._score(best, size)
            if verified is None or verified < 0.7 * scores[best]:
                self._publish(state="focus changed during verification; retrying")
                return None
            if center is None and (best <= MIN_POSITION + LIMIT_MARGIN or
                                   best >= MAX_POSITION - LIMIT_MARGIN):
                succeeded = True  # leave the lens at the best observed point
                self._publish(position=best, sharp=round(verified, 1),
                              state="focus peak at search limit; adjust the search range")
                raise FocusAtMotorLimit(
                    "Focus is still improving at the optical search limit. This is not a physical motor stop."
                )
            # Focus breathing can change framing. Learn the face size only
            # after the lens has settled at its verified focus position.
            anchor_size = self._last_sample_size or size
            self.anchors.append((anchor_size, best, verified))
            self.anchors = self.anchors[-12:]
            self.on_anchor(self.anchors)
            self._publish(position=best, state="tracking face", learned_points=len(self.anchors),
                          searches=self.status["searches"] + 1, sharp=round(verified, 1))
            succeeded = True
            return best, verified
        finally:
            # A failed scan must not leave the lens at an arbitrary test point.
            if not succeeded and self.motor.connected and starting_position is not None:
                await self.motor.set_position(starting_position)
                self._publish(position=starting_position)

    async def _refine_soft_focus(self, size):
        """Check a small neighborhood only after persistent softness at a still face.

        All candidates are scored in the same short interval. A lighting or
        expression change alone must not overwrite an established focus point.
        """
        center = self.motor.position
        if center is None:
            return None
        positions = [center] + [p for delta in (-200, 200, -400, 400)
                                if MIN_POSITION <= (p := center + delta) <= MAX_POSITION]
        scores = {}
        accepted = False
        try:
            for position in positions:
                score = await self._score(position, size)
                if score is None:
                    return None
                scores[position] = score
            best = max(scores, key=scores.get)
            if best == center or scores[best] < scores[center] * REFINE_IMPROVEMENT:
                return None
            verified = await self._score(best, size)
            if verified is None or verified < scores[center] * REFINE_IMPROVEMENT:
                return None
            # Replace the nearest observation only when it covers essentially
            # the same face size; retain distinct distances for interpolation.
            nearest = min(range(len(self.anchors)),
                          key=lambda i: abs(math.log(size / self.anchors[i][0])))
            if abs(math.log(size / self.anchors[nearest][0])) < 0.025:
                self.anchors.pop(nearest)
            self.anchors.append((size, best, verified))
            self.anchors = self.anchors[-12:]
            self.on_anchor(self.anchors)
            self._publish(position=best, state="focus improved and learned",
                          learned_points=len(self.anchors), sharp=round(verified, 1))
            accepted = True
            return best, verified
        finally:
            # Do not leave the user at a test position if evidence was weak.
            if not accepted and self.motor.connected and self.motor.position != center:
                await self.motor.set_position(center)
                self._publish(position=center)

    async def _run(self):
        anchor = next((row for row in reversed(self.anchors)
                       if self.motor.position == row[1]), None)
        primed = anchor is not None
        baseline = (anchor[1], anchor[2]) if primed else None
        baseline_size = anchor[0] if primed else None
        last_scan_at = time.monotonic() if primed else 0.0
        startup_grace_until = time.monotonic() + 8 if primed else 0.0
        last_prediction_at = -math.inf
        failed_initial_scans = 0
        soft_since = None
        last_refine_at = time.monotonic()
        last_motor_move_at = time.monotonic()
        distance_changed_since = None
        bootstrap_attempted = False
        try:
            if primed:
                self._publish(position=anchor[1], state="tracking face (restored focus)")
            while self.enabled:
                if not self.motor.connected:
                    self._publish(state="motor disconnected", box=None)
                    return
                result = await self._sample()
                if result is None:
                    if (baseline is None and not bootstrap_attempted and
                            self.grab.available):
                        bootstrap_attempted = True
                        if await self._bootstrap_face():
                            continue
                        return
                    self._publish(state="waiting for Blackmagic video or face", box=None)
                    continue
                sharp, size, _ = result
                if baseline is None:
                    stable = await self._wait_still_face()
                    if stable is None:
                        continue
                    if self.anchors:
                        nearest = min(self.anchors,
                                      key=lambda row: abs(math.log(stable[1] / row[0])))
                        if abs(math.log(stable[1] / nearest[0])) < 0.05:
                            if self.motor.position != nearest[1]:
                                await self.motor.set_position(nearest[1])
                                await asyncio.sleep(1.2)
                                last_motor_move_at = time.monotonic()
                            baseline = (nearest[1], nearest[2])
                            baseline_size = nearest[0]
                            last_scan_at = time.monotonic()
                            self._publish(position=nearest[1], state="tracking face (learned point)")
                            continue
                    baseline = await self._scan(stable[1], center=self.motor.position)
                    last_scan_at = time.monotonic()
                    last_motor_move_at = last_scan_at
                    if baseline is None:
                        failed_initial_scans += 1
                        if failed_initial_scans >= 2:
                            self._publish(state="focus not verified; holding previous position")
                            return
                    else:
                        baseline_size = self.anchors[-1][0]
                        failed_initial_scans = 0
                        distance_changed_since = None
                    continue
                moving_fast = abs(self._size_velocity) >= MOTION_VELOCITY
                now = time.monotonic()
                if abs(math.log(size / baseline_size)) > DISTANCE_CHANGE:
                    distance_changed_since = distance_changed_since or now
                else:
                    distance_changed_since = None
                moved = (distance_changed_since is not None and
                         now - distance_changed_since >= DISTANCE_HOLD)
                expected = expected_sharpness_from_anchors(size, self.anchors)
                if (expected is not None and abs(self._size_velocity) < 0.03 and
                        time.monotonic() - last_motor_move_at >= 2 and
                        sharp < expected * REFINE_BLUR_RATIO):
                    soft_since = soft_since or time.monotonic()
                else:
                    soft_since = None
                if (soft_since is not None and time.monotonic() - soft_since >= 5 and
                        time.monotonic() - last_refine_at >= REFINE_COOLDOWN):
                    settled = await self._wait_still_face(seconds=0.7, timeout=2)
                    if settled is not None:
                        improved = await self._refine_soft_focus(settled[1])
                        if improved is not None:
                            baseline = improved
                            baseline_size = self.anchors[-1][0]
                            distance_changed_since = None
                    last_refine_at = time.monotonic()
                    last_motor_move_at = last_refine_at
                    soft_since = None
                    continue
                nearest = min(self.anchors, key=lambda row: abs(math.log(size / row[0])))
                known_return = (moved and not moving_fast and
                                abs(math.log(size / nearest[0])) < 0.015)
                if (moved and not known_return and len(self.anchors) >= 2 and
                        time.monotonic() - last_prediction_at >=
                        (0.15 if moving_fast else 0.35)):
                    prediction = target_from_anchors(
                        predicted_face_size(size, self._size_velocity), self.anchors)
                    if abs(prediction - self.motor.position) >= (45 if moving_fast else 80):
                        await self.motor.set_position(prediction)
                        last_motor_move_at = time.monotonic()
                        self._publish(position=prediction, state="following face (predicted)")
                    last_prediction_at = time.monotonic()
                # During normal movement inside verified coverage, never
                # interrupt tracking with an optical search. The sharpness
                # metric falls while the motor is moving and caused disruptive
                # false searches in the live test.
                needs_search = moved and expected is None and not moving_fast
                if known_return or (needs_search and
                                    time.monotonic() - last_scan_at >= 4 and
                                    time.monotonic() >= startup_grace_until):
                    # A known distance needs only a brief stable reading before
                    # restoring its verified motor position; no optical sweep.
                    settled = await self._wait_still_face(seconds=0.35, timeout=3)
                    if settled is None:
                        continue
                    size = settled[1]
                    nearest = min(self.anchors, key=lambda row: abs(math.log(size / row[0])))
                    if abs(math.log(size / nearest[0])) < 0.015 and (
                            moved or self.motor.position != nearest[1]):
                        if self.motor.position != nearest[1]:
                            await self.motor.set_position(nearest[1])
                            await asyncio.sleep(1.2)
                            last_motor_move_at = time.monotonic()
                        baseline = (nearest[1], nearest[2])
                        baseline_size = nearest[0]
                        last_scan_at = time.monotonic()
                        distance_changed_since = None
                        self._publish(position=nearest[1], state="tracking face (learned point)")
                        continue
                    prediction = target_from_anchors(size, self.anchors)
                    new_baseline = await self._scan(size, center=prediction)
                    last_motor_move_at = time.monotonic()
                    if new_baseline is not None:
                        baseline = new_baseline
                        baseline_size = self.anchors[-1][0]
                        distance_changed_since = None
                    else:
                        self._publish(state="holding last verified focus")
                    last_scan_at = time.monotonic()
                else:
                    self._publish(state="tracking face")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._publish(state=f"motor focus error: {exc}")
        finally:
            self.enabled = False
            self.touch()
