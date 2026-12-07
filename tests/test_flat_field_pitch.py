#!/usr/bin/env python3

# This file is part of Optical2Digital.
#
# Copyright (C) 2026 Kyle Mikolajczyk
#
# Optical2Digital is free software; you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation; either version 2 of the License, or
# (at your option) any later version.
#
# Optical2Digital is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with Optical2Digital; if not, write to the Free Software
# Foundation, Inc., 51 Franklin St, Fifth Floor, Boston, MA  02110-1301  USA

"""Checks for remove_fixed_pattern() and measure_frame_pitch().

Run directly with python3 (this project has no pytest setup):
    python3 tests/test_flat_field_pitch.py

Both target a frame-join pop seen on registered scans (e.g. a 720p
telecine .mov): uneven illumination puts the same brightness ramp on every
frame, which steps at each join, and a crop shorter than the true frame
pitch drops samples at each join that no overlap setting can restore.
These tests build a synthetic registered scan -- a long variable-area
soundtrack "film strip", windowed at a known pitch and multiplied by a
known illumination ramp -- and check both are detected/corrected.
"""
import os
import sys

import numpy as np

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT_DIR)
import KylesOpticalDecoder as kod


FRAME_H = 200
FRAME_W = 80
PITCH = 150


def _film_strip(rng, length):
    """A bilateral variable-area track: a bright band centered in the
    strip whose half-width follows a random audio waveform, row by row."""
    audio = np.convolve(rng.standard_normal(length + 20), np.ones(5) / 5, mode="same")[:length]
    half = (12 + 10 * audio / np.max(np.abs(audio))).round().astype(int)
    strip = np.full((length, FRAME_W), 20.0)
    center = FRAME_W // 2
    for y, h in enumerate(half):
        strip[y, center - h:center + h] = 220.0
    return strip


class _FakeSource:
    """Registered scan: frame i shows film rows [i*PITCH, i*PITCH+FRAME_H),
    times a fixed top-to-bottom illumination ramp."""

    def __init__(self, num_frames, seed=0, ramp=(0.75, 1.0)):
        rng = np.random.default_rng(seed)
        self.num_frames = num_frames
        self._film = _film_strip(rng, num_frames * PITCH + FRAME_H)
        self._ramp = np.linspace(ramp[0], ramp[1], FRAME_H)[:, None]

    def load_frame(self, index):
        if index < 0 or index >= self.num_frames:
            return None
        window = self._film[index * PITCH:index * PITCH + FRAME_H]
        return np.clip(window * self._ramp, 0, 255).astype(np.uint8)


def test_remove_fixed_pattern_removes_shared_ramp():
    rng = np.random.default_rng(1)
    ramp = np.linspace(-0.2, 0.2, 100)
    frames = [rng.standard_normal(100) * 0.05 + ramp + 0.5 for _ in range(200)]
    level_before = np.mean(frames)
    assert kod.remove_fixed_pattern(frames)
    mean_profile = np.mean(frames, axis=0)
    # Ramp gone; overall level preserved.
    assert np.ptp(mean_profile) < 0.02, np.ptp(mean_profile)
    assert abs(mean_profile.mean() - level_before) < 1e-9


def test_remove_fixed_pattern_skips_short_ranges_and_excluded_frames():
    frames = [np.linspace(0, 1, 50) for _ in range(kod.FLAT_FIELD_MIN_FRAMES - 1)]
    before = [f.copy() for f in frames]
    assert not kod.remove_fixed_pattern(frames)
    assert all(np.array_equal(a, b) for a, b in zip(frames, before))

    frames = [np.linspace(0, 1, 50) for _ in range(40)] + [None]
    silence = np.zeros(50)
    frames[3] = silence
    assert kod.remove_fixed_pattern(frames, exclude=[3, 40])
    assert frames[3] is silence and frames[40] is None
    assert np.ptp(frames[0]) < 1e-9


def test_measure_frame_pitch_detects_short_crop():
    src = _FakeSource(30)
    # Crop only 140 rows tall -- 10 short of the 150-row pitch.
    report = kod.measure_frame_pitch(src, 30, 170, 0, FRAME_W)
    assert report["pitch"] is not None
    assert abs(report["pitch"] - PITCH) < 1.0, report
    assert report["missing_rows"] > 9
    assert report["overlap_rows"] == 0
    # Film advances by +PITCH rows per frame, so content moves *up* the
    # frame: frame i's bottom continues into frame i+1's top -- forward order.
    assert report["direction"] == -1
    assert report["reverse_for_continuity"] is False
    assert any("WARNING: track height" in line for line in kod.describe_pitch_report(report, False))


def test_measure_frame_pitch_reports_overlap_and_rotation():
    src = _FakeSource(30)
    report = kod.measure_frame_pitch(src, 5, 185, 0, FRAME_W)
    assert abs(report["overlap_rows"] - 30) < 1.0, report
    assert report["missing_rows"] == 0
    assert report["suggested_overlap_fraction"] >= 30 / 180

    flipped = kod.measure_frame_pitch(src, 5, 185, 0, FRAME_W, rotate=180)
    assert flipped["reverse_for_continuity"] is True
    lines = kod.describe_pitch_report(flipped, False)
    assert any("Reverse ON" in line and "WARNING" in line for line in lines)


def test_flat_field_reduces_join_steps_in_extraction():
    """End to end through extract_audio()'s raw path: a correctly sized crop
    (exactly one pitch) on the ramped scan has big steps at the joins
    without flat-field, and joins as smooth as the rest of the signal with it."""
    src = _FakeSource(60)
    frames = [kod.extract_scanline_audio(kod.crop_and_correct(src.load_frame(i), 0, PITCH, 0, FRAME_W, integrate=True))
              for i in range(src.num_frames)]

    def join_ratio(fr):
        within = np.median(np.abs(np.diff(np.concatenate(fr))))
        joins = np.mean([abs(fr[i][0] - fr[i - 1][-1]) for i in range(1, len(fr))])
        return joins / max(within, 1e-9)

    raw_ratio = join_ratio(frames)
    corrected = [f.copy() for f in frames]
    assert kod.remove_fixed_pattern(corrected)
    assert raw_ratio > 2.5 and join_ratio(corrected) < 1.5, (raw_ratio, join_ratio(corrected))


if __name__ == "__main__":
    test_remove_fixed_pattern_removes_shared_ramp()
    print("OK: remove_fixed_pattern_removes_shared_ramp")
    test_remove_fixed_pattern_skips_short_ranges_and_excluded_frames()
    print("OK: remove_fixed_pattern_skips_short_ranges_and_excluded_frames")
    test_measure_frame_pitch_detects_short_crop()
    print("OK: measure_frame_pitch_detects_short_crop")
    test_measure_frame_pitch_reports_overlap_and_rotation()
    print("OK: measure_frame_pitch_reports_overlap_and_rotation")
    test_flat_field_reduces_join_steps_in_extraction()
    print("OK: flat_field_reduces_join_steps_in_extraction")
    print("All flat-field/pitch tests passed.")
