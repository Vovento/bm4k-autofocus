"""Camera AF recovery must not relearn distance from a failed refinement."""

import asyncio
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from autofocus import FaceAF


def test_recovery_uses_camera_distance_without_relearning():
    class Link:
        state = {"12.12": "212mm"}

    class Model:
        shift = 0.0

        def __init__(self):
            self.learned = 0
            self.verified = 0

        def add(self, *_args):
            self.learned += 1
            return True

        def q_verified(self, *_args):
            self.verified += 1

    af = FaceAF.__new__(FaceAF)
    af.link = Link()

    async def camera_af(_reason):
        return (100.0, 0.2)

    af._run_af = camera_af
    model = Model()
    result = asyncio.run(af._seed(model, 16.0, learn=False))
    assert result == (100.0, 0.2)
    assert model.learned == 0
    assert model.verified == 1
    assert 0.8 < af._camera_focus_x(model) < 0.83


if __name__ == "__main__":
    test_recovery_uses_camera_distance_without_relearning()
    print("ok: recovery uses camera distance without relearning")
