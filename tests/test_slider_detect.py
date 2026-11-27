"""
Unit test for :func:`glm2api.slider_solver.detect_gap_offset`.

Runs the pure-CV gap detector against real chat.z.ai login puzzle images (Aliyun
PUZZLE scene 36qgs6xb, fetched live and frozen under tests/fixtures/slider/). Each
fixture's expected offset was verified by overlaying the detected box on the gap and
visually confirming alignment, so these double as regression anchors.

Run::

    PYTHONPATH=. .venv/bin/python -m pytest tests/test_slider_detect.py -q
    # or, without pytest:
    PYTHONPATH=. .venv/bin/python tests/test_slider_detect.py
"""

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from glm2api.slider_solver import detect_gap_offset

FIX = os.path.join(os.path.dirname(__file__), "fixtures", "slider")

# (fixture index, expected natural-px offset). Tolerance ±4px: the detector is
# pixel-accurate on clear scenes; a few px of drift is acceptable because the live
# in-browser solver closes the loop on piece.left and retries on failure.
CASES = [(0, 165), (5, 170), (10, 235)]
TOL = 4


def _load(n):
    bg = open(os.path.join(FIX, f"back{n}.png"), "rb").read()
    piece = open(os.path.join(FIX, f"shadow{n}.png"), "rb").read()
    return bg, piece


def test_detect_gap_offset_matches_expected():
    for n, expected in CASES:
        bg, piece = _load(n)
        got = detect_gap_offset(bg, piece)
        assert abs(got - expected) <= TOL, f"pair{n}: got {got}, expected ~{expected}"


def test_detect_gap_offset_edge_only_fallback_runs():
    # Without the piece image the detector falls back to edge-only; it should still
    # return a plausible (positive, in-range) offset without raising.
    bg, _ = _load(0)
    got = detect_gap_offset(bg, None)
    assert 0 <= got <= 296


if __name__ == "__main__":
    for n, expected in CASES:
        bg, piece = _load(n)
        got = detect_gap_offset(bg, piece)
        status = "OK" if abs(got - expected) <= TOL else "FAIL"
        print(f"pair{n}: detected={got} expected~{expected} [{status}]")
    print("edge-only fallback:", detect_gap_offset(_load(0)[0], None))
