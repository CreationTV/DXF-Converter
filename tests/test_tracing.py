"""Synthetic-image tests for the raw tracing module.

The tests exercise only tracing.py: extraction, topology, connectivity and
cleanup.  Smoothing, curve fitting and DXF export belong to later stages.
"""

from __future__ import annotations

import json
import math
import re
import sys
import time
from collections import Counter
from pathlib import Path

import cv2
import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import tracing


# ---------------------------------------------------------------------------
# Helpers


def white_rgb(height: int, width: int) -> np.ndarray:
    return np.full((height, width, 3), 255, dtype=np.uint8)


def assert_contract(paths, warnings, width=None, height=None):
    assert isinstance(paths, list)
    assert isinstance(warnings, list)
    assert all(isinstance(message, str) for message in warnings)
    for path in paths:
        assert set(path.keys()) == {"points", "closed", "layer", "color"}
        points = path["points"]
        assert isinstance(points, list)
        assert len(points) >= (3 if path["closed"] else 2)
        assert isinstance(path["closed"], bool)
        assert re.fullmatch(r"[A-Z0-9_]+", path["layer"])
        assert re.fullmatch(r"#[0-9a-f]{6}", path["color"])
        for point in points:
            assert isinstance(point, list) and len(point) == 2
            for value in point:
                assert isinstance(value, (int, float)) and not isinstance(value, bool)
                assert math.isfinite(value)
                assert value >= 0.0
            if width is not None:
                assert 0.0 <= point[0] <= width + 0.5
            if height is not None:
                assert 0.0 <= point[1] <= height + 0.5
        if path["closed"]:
            assert points[0] != points[-1], "闭合路径末点不得重复首点"
    json.dumps(paths)


def endpoint_set(paths):
    points = []
    for path in paths:
        if not path["closed"]:
            points.append(tuple(path["points"][0]))
            points.append(tuple(path["points"][-1]))
    return Counter(points)


def path_bbox(path):
    arr = np.asarray(path["points"], dtype=float)
    return np.array([arr[:, 0].min(), arr[:, 1].min(), arr[:, 0].max(), arr[:, 1].max()])


def unit_edges(paths):
    """Expand integer-grid polylines into canonical unit grid edges."""
    result = []
    for path in paths:
        pts = path["points"]
        count = len(pts)
        for index in range(count if path["closed"] else count - 1):
            a = pts[index]
            b = pts[(index + 1) % count]
            assert float(a[0]).is_integer() and float(a[1]).is_integer()
            assert float(b[0]).is_integer() and float(b[1]).is_integer()
            ax, ay = int(a[0]), int(a[1])
            bx, by = int(b[0]), int(b[1])
            dx, dy = bx - ax, by - ay
            assert (dx == 0) != (dy == 0), (a, b)
            steps = abs(dx) + abs(dy)
            sx = 0 if dx == 0 else (1 if dx > 0 else -1)
            sy = 0 if dy == 0 else (1 if dy > 0 else -1)
            for step in range(steps):
                u = (ax + sx * step, ay + sy * step)
                v = (u[0] + sx, u[1] + sy)
                if v < u:
                    u, v = v, u
                result.append((u, v))
    return result


def expected_region_edges(labels):
    """Every unit edge between different labels, plus outside-frame edges.

    The outside of the image is background (label 0), so a foreground label
    touching the frame is closed along the frame edge.
    """
    height, width = labels.shape
    edges = []

    def add(u, v):
        if v < u:
            u, v = v, u
        edges.append((u, v))

    for y in range(height):
        for x in range(width):
            label = int(labels[y, x])
            right = int(labels[y, x + 1]) if x + 1 < width else 0
            if label != right:
                add((x + 1, y), (x + 1, y + 1))
            below = int(labels[y + 1, x]) if y + 1 < height else 0
            if label != below:
                add((x, y + 1), (x + 1, y + 1))
    return edges


def three_color_blocks():
    image = white_rgb(160, 240)
    image[30:130, 20:100] = (220, 40, 40)
    image[30:130, 100:170] = (40, 70, 220)
    image[70:130, 170:220] = (230, 190, 30)
    return image


def three_block_labels():
    labels = np.zeros((160, 240), dtype=np.int32)
    labels[30:130, 20:100] = 1
    labels[30:130, 100:170] = 2
    labels[70:130, 170:220] = 3
    return labels


# ---------------------------------------------------------------------------
# Public API, defaults and input validation


def test_public_api_json_serializable_and_deterministic():
    image = white_rgb(120, 220)
    cv2.line(image, (20, 60), (200, 60), (0, 0, 0), thickness=9)
    first_paths, first_warnings = tracing.trace(image)
    second_paths, second_warnings = tracing.trace(image, {})
    assert_contract(first_paths, first_warnings, 220, 120)
    assert first_paths == second_paths
    assert first_warnings == second_warnings == []
    assert len(first_paths) == 1
    path = first_paths[0]
    assert path["layer"] == "CUT" and path["color"] == "#1766ee"
    assert path["closed"] is False
    assert path["points"][0][1] == pytest.approx(60.0, abs=0.75)
    assert path["points"][-1][1] == pytest.approx(60.0, abs=0.75)


def test_defaults_and_parameter_clamping():
    defaults = tracing._normalise_params(None)
    assert defaults == {
        "mode": "centerline",
        "threshold": 0,
        "invert": False,
        "denoise": 12,
        "gap": 5.0,
        "prune": 6.0,
        "colors": 5,
    }
    low = tracing._normalise_params(
        {"threshold": -3, "denoise": -1, "gap": -4, "prune": -2, "colors": 1}
    )
    assert low["threshold"] == 0 and low["denoise"] == 0
    assert low["gap"] == 0.0 and low["prune"] == 0.0 and low["colors"] == 2
    high = tracing._normalise_params(
        {"threshold": 999, "denoise": 99999, "gap": 999, "prune": 999, "colors": 99}
    )
    assert high["threshold"] == 254 and high["denoise"] == 5000
    assert high["gap"] == 50.0 and high["prune"] == 100.0 and high["colors"] == 16
    assert tracing._normalise_params({"mode": "OUTLINE"})["mode"] == "outline"
    assert tracing._normalise_params("not a dict")["mode"] == "centerline"
    with pytest.raises(ValueError):
        tracing._normalise_params({"mode": "unknown"})


def test_huge_numeric_parameters_clamp_instead_of_raising_overflow():
    huge = 10**400
    clamped = tracing._normalise_params(
        {
            "threshold": huge,
            "denoise": huge,
            "gap": huge,
            "prune": huge,
            "colors": huge,
        }
    )
    assert clamped["threshold"] == 254 and clamped["denoise"] == 5000
    assert clamped["gap"] == 50.0 and clamped["prune"] == 100.0
    assert clamped["colors"] == 16
    negative = tracing._normalise_params(
        {"gap": -huge, "prune": -huge, "threshold": -huge}
    )
    assert negative["gap"] == 0.0 and negative["prune"] == 0.0
    assert negative["threshold"] == 0
    # Public entry point also clamps text overflow and never leaks OverflowError.
    paths, warnings = tracing.trace(
        white_rgb(40, 60), {"gap": huge, "prune": "1e400"}
    )
    assert paths == [] and len(warnings) == 1


def test_postprocessing_parameters_are_not_applied_here():
    image = white_rgb(140, 200)
    cv2.circle(image, (80, 70), 35, (0, 0, 0), thickness=7, lineType=cv2.LINE_AA)
    base = tracing.trace(image)
    varied = tracing.trace(
        image, {"smooth": 0, "tolerance": 0.1, "arcs": False}
    )
    assert base == varied
    assert len(base[0]) == 1 and base[0][0]["closed"] is True


@pytest.mark.parametrize(
    "bad",
    [
        None,
        [],
        "image",
        np.zeros((10, 10), dtype=np.uint8),
        np.zeros((10, 10, 4), dtype=np.uint8),
        np.zeros((0, 10, 3), dtype=np.uint8),
        np.zeros((10, 0, 3), dtype=np.uint8),
        np.zeros((10, 10, 3), dtype=np.float32),
        np.zeros((10, 10, 3), dtype=np.int32),
    ],
)
def test_invalid_inputs_raise_value_error(bad):
    with pytest.raises(ValueError):
        tracing.trace(bad)


def test_oversized_direct_input_is_rejected_before_processing():
    too_large = np.zeros((4001, 3001, 3), dtype=np.uint8)  # 12,007,001 pixels
    with pytest.raises(ValueError, match="过大"):
        tracing.trace(too_large)
    with pytest.raises(ValueError):
        tracing.trace(white_rgb(10, 10), {"mode": "bogus"})


def test_blank_images_return_empty_with_warnings():
    for image in (white_rgb(80, 80), np.zeros((80, 80, 3), dtype=np.uint8)):
        for mode in ("centerline", "outline", "color"):
            paths, warnings = tracing.trace(image, {"mode": mode})
            assert paths == []
            assert len(warnings) == 1 and isinstance(warnings[0], str)


def test_thin_foreground_below_denoise_is_removed():
    image = white_rgb(80, 80)
    image[40, 30:36] = 0
    paths, warnings = tracing.trace(
        image, {"denoise": 12, "gap": 0, "prune": 0}
    )
    assert paths == [] and len(warnings) == 1


# ---------------------------------------------------------------------------
# Centerline: thick strokes, diagonals, loops, junctions


def test_thick_straight_stroke_is_single_centerline():
    image = white_rgb(120, 220)
    cv2.line(image, (20, 60), (200, 60), (0, 0, 0), thickness=9)
    paths, warnings = tracing.trace(image)
    assert_contract(paths, warnings, 220, 120)
    assert warnings == [] and len(paths) == 1
    path = paths[0]
    assert path["closed"] is False and len(path["points"]) >= 2
    pts = np.asarray(path["points"])
    assert pts[:, 1].min() == pytest.approx(60.0, abs=0.75)
    assert pts[:, 1].max() == pytest.approx(60.0, abs=0.75)
    assert abs(pts[0, 0] - 20) <= 3 and abs(pts[-1, 0] - 200) <= 3
    assert len(pts) <= 4, "直骨架不应带回大量像素阶梯点"


@pytest.mark.parametrize("angle", [25, 30, 37, 60])
def test_diagonal_thick_strokes_do_not_fork(angle):
    image = white_rgb(160, 180)
    dx = 60.0 * math.cos(math.radians(angle))
    dy = 60.0 * math.sin(math.radians(angle))
    start = (int(round(90 - dx)), int(round(80 - dy)))
    end = (int(round(90 + dx)), int(round(80 + dy)))
    cv2.line(image, start, end, (0, 0, 0), thickness=7, lineType=cv2.LINE_AA)
    # Disable pruning to prove that staircase false branches are absent from
    # the skeleton cleanup itself, not merely hidden by spur removal.
    paths, warnings = tracing.trace(image, {"prune": 0})
    assert_contract(paths, warnings, 180, 160)
    assert warnings == [] and len(paths) == 1
    path = paths[0]
    assert path["closed"] is False
    pts = np.asarray(path["points"], dtype=float)
    assert len(pts) >= 2
    for point in (pts[0], pts[-1]):
        assert min(math.hypot(point[0] - start[0], point[1] - start[1]),
                   math.hypot(point[0] - end[0], point[1] - end[1])) <= 5.0
    unit = np.array([math.cos(math.radians(angle)), math.sin(math.radians(angle))])
    normal = np.array([-unit[1], unit[0]])
    perpendicular = np.abs((pts - np.array([90.0, 80.0])) @ normal)
    assert perpendicular.max() <= 1.3
    # A straight stroke is monotone along its axis, with no detour branches.
    # Endpoint order is arbitrary: a path may run from either end.
    projection = (pts - pts[0]) @ unit
    delta = np.diff(projection)
    assert np.all(delta >= -0.1) or np.all(delta <= 0.1)
    assert abs(abs(projection[-1]) - math.hypot(2 * dx, 2 * dy)) <= 6.0


def test_long_45_degree_diagonal_is_one_continuous_line_with_default_prune():
    image = white_rgb(500, 1200)
    # Keep both butt caps inside the canvas so the assertion measures the
    # stroke's own endpoints, not endpoints clipped by the image boundary.
    start, end = (423, 73), (777, 427)
    cv2.line(image, start, end, (0, 0, 0), thickness=7, lineType=cv2.LINE_AA)
    # The anti-aliased butt caps produce tiny skeleton forks at the two ends;
    # the default prune budget removes those cap artefacts, leaving one line.
    paths, warnings = tracing.trace(image, {"denoise": 0, "gap": 0})
    assert_contract(paths, warnings, 1200, 500)
    assert warnings == [] and len(paths) == 1
    path = paths[0]
    assert path["closed"] is False
    pts = np.asarray(path["points"], dtype=float)
    assert len(pts) <= 20
    for point in (pts[0], pts[-1]):
        assert min(math.hypot(point[0] - start[0], point[1] - start[1]),
                   math.hypot(point[0] - end[0], point[1] - end[1])) <= 8.0
    unit = np.array([1.0, 1.0]) / math.sqrt(2.0)
    normal = np.array([-unit[1], unit[0]])
    perpendicular = np.abs((pts - np.array([600.0, 250.0])) @ normal)
    assert perpendicular.max() <= 1.3
    projection = (pts - pts[0]) @ unit
    delta = np.diff(projection)
    assert np.all(delta >= -0.1) or np.all(delta <= 0.1)


def test_circle_thick_stroke_is_one_closed_loop():
    image = white_rgb(160, 160)
    cv2.circle(image, (80, 80), 40, (0, 0, 0), thickness=8, lineType=cv2.LINE_AA)
    paths, warnings = tracing.trace(image)
    assert_contract(paths, warnings, 160, 160)
    assert warnings == [] and len(paths) == 1
    path = paths[0]
    assert path["closed"] is True and len(path["points"]) >= 24
    pts = np.asarray(path["points"], dtype=float)
    radii = np.hypot(pts[:, 0] - 80.0, pts[:, 1] - 80.0)
    assert radii.min() >= 38.2 and radii.max() <= 41.8
    np.testing.assert_allclose(path_bbox(path), [40, 40, 120, 120], atol=2.0)


def test_crossing_keeps_four_arms_at_one_junction():
    image = white_rgb(160, 160)
    cv2.line(image, (20, 80), (140, 80), (0, 0, 0), thickness=7)
    cv2.line(image, (80, 20), (80, 140), (0, 0, 0), thickness=7)
    paths, warnings = tracing.trace(image, {"gap": 0, "prune": 0})
    assert_contract(paths, warnings, 160, 160)
    assert warnings == [] and len(paths) == 4
    assert all(not path["closed"] and len(path["points"]) == 2 for path in paths)
    counts = endpoint_set(paths)
    junction = (80.0, 80.0)
    assert counts[junction] == 4, "四条臂必须共用同一个交点坐标"
    tips = {
        (float(x), float(y))
        for x, y in [tuple(path["points"][1]) for path in paths]
    }
    assert len(tips) == 4
    assert any(x < 30 and abs(y - 80) < 1 for x, y in tips)
    assert any(x > 130 and abs(y - 80) < 1 for x, y in tips)
    assert any(y < 30 and abs(x - 80) < 1 for x, y in tips)
    assert any(y > 130 and abs(x - 80) < 1 for x, y in tips)


def test_t_junction_has_three_arms_and_shared_vertex():
    image = white_rgb(150, 150)
    image[74:81, 20:130] = 0
    image[20:75, 73:80] = 0
    paths, warnings = tracing.trace(image, {"gap": 0, "prune": 0})
    assert_contract(paths, warnings, 150, 150)
    assert warnings == [] and len(paths) == 3
    assert all(not path["closed"] for path in paths)
    counts = endpoint_set(paths)
    shared = [point for point, count in counts.items() if count == 3]
    assert len(shared) == 1
    junction = shared[0]
    assert abs(junction[0] - 76.0) <= 1.5 and abs(junction[1] - 77.0) <= 1.5
    outer = {point for point, count in counts.items() if count == 1}
    assert len(outer) == 3
    assert any(x < 30 and abs(y - junction[1]) < 1 for x, y in outer)
    assert any(x > 120 and abs(y - junction[1]) < 1 for x, y in outer)
    assert any(y < 30 and abs(x - junction[0]) < 1 for x, y in outer)


def test_loop_with_tail_keeps_loop_closed_and_tail_open():
    image = white_rgb(180, 200)
    cv2.circle(image, (75, 90), 35, (0, 0, 0), thickness=7, lineType=cv2.LINE_AA)
    cv2.line(image, (110, 90), (180, 90), (0, 0, 0), thickness=7)
    paths, warnings = tracing.trace(image)
    assert_contract(paths, warnings, 200, 180)
    assert warnings == []
    loops = [path for path in paths if path["closed"]]
    tails = [path for path in paths if not path["closed"]]
    assert len(loops) == 1 and len(tails) == 1
    loop_pts = np.asarray(loops[0]["points"], dtype=float)
    radii = np.hypot(loop_pts[:, 0] - 75.0, loop_pts[:, 1] - 90.0)
    assert radii.min() >= 33.2 and radii.max() <= 36.8
    tail_pts = np.asarray(tails[0]["points"], dtype=float)
    assert tail_pts[0, 0] == pytest.approx(110, abs=4)
    assert tail_pts[-1, 0] == pytest.approx(180, abs=4)
    # The tail starts at the ring junction and never continues through it as
    # an open chord through the circle interior.
    assert tail_pts[:, 0].min() >= 108.0
    assert loop_pts[:, 0].max() == pytest.approx(tail_pts[0, 0], abs=1.5)


def test_one_pixel_strokes_and_short_line_prune_semantics():
    image = white_rgb(80, 160)
    image[40, 20:140] = 0
    params = {"denoise": 0, "gap": 0, "prune": 0}
    paths, warnings = tracing.trace(image, params)
    assert_contract(paths, warnings, 160, 80)
    assert len(paths) == 1 and warnings == []
    assert paths[0]["points"][0][0] == pytest.approx(20)
    assert paths[0]["points"][-1][0] == pytest.approx(139)

    vertical = white_rgb(100, 100)
    vertical[20:80, 50] = 0
    paths, warnings = tracing.trace(vertical, params)
    assert len(paths) == 1 and not paths[0]["closed"]
    assert paths[0]["points"][0][1] == pytest.approx(20)
    assert paths[0]["points"][-1][1] == pytest.approx(79)

    square = white_rgb(100, 120)
    cv2.rectangle(square, (40, 30), (59, 59), 0, thickness=1)
    paths, warnings = tracing.trace(square, params)
    assert len(paths) == 1 and paths[0]["closed"] is True

    short = white_rgb(30, 80)
    short[15, 20:26] = 0
    keep, warnings = tracing.trace(short, params)  # 5 px long, pruned off
    assert len(keep) == 1 and warnings == []
    # With default prune=6 this same 5 px component is shorter than the
    # spur threshold and is intentionally removed as a short branch.
    removed, warnings = tracing.trace(short, {"denoise": 0, "gap": 0})
    assert removed == [] and len(warnings) == 1


def test_invert_extracts_light_lines_on_dark_background():
    image = np.zeros((100, 200, 3), dtype=np.uint8)
    cv2.line(image, (20, 50), (180, 50), (255, 255, 255), thickness=7)
    paths, warnings = tracing.trace(image, {"invert": True})
    assert_contract(paths, warnings, 200, 100)
    assert warnings == [] and len(paths) == 1
    path = paths[0]
    assert not path["closed"] and len(path["points"]) == 2
    assert path["points"][0][0] == pytest.approx(20, abs=2)
    assert path["points"][-1][0] == pytest.approx(180, abs=2)
    assert path["points"][0][1] == pytest.approx(50, abs=0.75)


# ---------------------------------------------------------------------------
# Outline: closed contours including holes


def test_outline_ring_contains_outer_and_inner_loops_once():
    image = white_rgb(160, 160)
    cv2.circle(image, (80, 80), 40, (0, 0, 0), thickness=8, lineType=cv2.LINE_AA)
    paths, warnings = tracing.trace(image, {"mode": "outline"})
    assert_contract(paths, warnings, 160, 160)
    assert warnings == [] and len(paths) == 2
    assert all(path["closed"] and path["layer"] == "CUT" and path["color"] == "#1766ee"
               for path in paths)
    boxes = sorted((path_bbox(path) for path in paths), key=lambda box: box[2] - box[0])
    inner, outer = boxes
    np.testing.assert_allclose(outer, [36, 36, 125, 124], atol=1.5)
    np.testing.assert_allclose(inner, [44, 44, 116, 116], atol=1.5)
    assert outer[2] - outer[0] > inner[2] - inner[0] + 12
    assert len(paths[0]["points"]) + len(paths[1]["points"]) >= 100


def test_outline_filled_rectangle_is_one_closed_contour():
    image = white_rgb(140, 180)
    image[30:101, 25:136] = 0
    paths, warnings = tracing.trace(image, {"mode": "outline"})
    assert_contract(paths, warnings, 180, 140)
    assert warnings == [] and len(paths) == 1
    path = paths[0]
    assert path["closed"] and len(path["points"]) == 4
    np.testing.assert_allclose(path_bbox(path), [25, 30, 135, 100], atol=1.0)
    area = float(cv2.contourArea(np.asarray(path["points"], dtype=np.float32)))
    # cv2.contourArea works on boundary pixel centres, so the expected area is
    # (135-25) by (100-30), not the inclusive pixel count 111 by 71.
    assert area == pytest.approx(110 * 70, rel=0.02)


def test_outline_small_hole_is_filtered_by_denoise():
    image = white_rgb(120, 140)
    image[25:95, 25:115] = 0
    image[55:58, 65:68] = 255  # 3x3 white pinhole inside the filled block
    noisy, warnings = tracing.trace(image, {"mode": "outline", "denoise": 12})
    assert warnings == [] and len(noisy) == 1 and noisy[0]["closed"]
    clean, warnings = tracing.trace(image, {"mode": "outline", "denoise": 0})
    assert warnings == [] and len(clean) == 2
    assert all(path["closed"] for path in clean)


# ---------------------------------------------------------------------------
# Gap bridging, direction checks and pruning


def test_collinear_gap_is_bridged_only_when_enough_gap_budget():
    image = white_rgb(100, 260)
    image[47:54, 20:109] = 0
    image[47:54, 115:225] = 0
    off, warnings = tracing.trace(image, {"gap": 0, "prune": 0})
    assert warnings == []
    assert len(off) == 2 and all(not path["closed"] for path in off)
    assert all(len(path["points"]) == 2 for path in off)
    bridged, warnings = tracing.trace(image, {"gap": 8, "prune": 0})
    assert warnings == [] and len(bridged) == 1
    assert bridged[0]["closed"] is False
    pts = np.asarray(bridged[0]["points"], dtype=float)
    if pts[0, 0] > pts[-1, 0]:
        pts = pts[::-1]
    assert pts[0, 0] == pytest.approx(23, abs=2)
    assert pts[-1, 0] == pytest.approx(220, abs=2)
    assert np.allclose(pts[:, 1], 50.0, atol=0.75)
    assert np.all(np.diff(pts[:, 0]) >= -0.1)
    too_small, warnings = tracing.trace(image, {"gap": 4, "prune": 0})
    assert warnings == [] and len(too_small) == 2


def test_thick_stroke_gap_accounts_for_inward_skeleton_endpoints():
    image = white_rgb(100, 280)
    image[45:56, 20:110] = 0   # 11 px thick, half-width 5.5
    image[45:56, 115:230] = 0  # 5 px air gap; skeleton ends are ~17 px apart
    off, warnings = tracing.trace(image, {"gap": 0, "prune": 0})
    assert warnings == [] and len(off) == 2
    bridged, warnings = tracing.trace(image, {"gap": 7, "prune": 0})
    assert warnings == [] and len(bridged) == 1
    pts = np.asarray(bridged[0]["points"], dtype=float)
    if pts[0, 0] > pts[-1, 0]:
        pts = pts[::-1]
    assert pts[0, 0] == pytest.approx(25, abs=2)
    assert pts[-1, 0] == pytest.approx(223, abs=2)
    assert np.allclose(pts[:, 1], 50.0, atol=0.75)


@pytest.mark.parametrize("thickness", [11, 41, 71, 101])
@pytest.mark.parametrize("air_gap", [10, 20])
def test_thick_stroke_gap_budget_covers_the_whole_air_gap(thickness, air_gap):
    image = white_rgb(260, 400)
    y = 130 - thickness // 2
    image[y : y + thickness, 20:160] = 0
    image[y : y + thickness, 160 + air_gap : 300 + air_gap] = 0
    params = {"denoise": 0, "prune": 0}
    off, warnings = tracing.trace(image, dict(params, gap=0))
    assert warnings == [] and len(off) == 2
    # One pixel short of the geometric air gap must leave the pieces apart.
    short, warnings = tracing.trace(image, dict(params, gap=air_gap - 1))
    assert warnings == [] and len(short) == 2
    # The gap budget is measured in air-gap pixels, not skeleton distance:
    # inward thinning insets of thick butt caps are compensated separately.
    bridged, warnings = tracing.trace(image, dict(params, gap=air_gap))
    assert warnings == [] and len(bridged) == 1
    assert bridged[0]["closed"] is False
    pts = np.asarray(bridged[0]["points"], dtype=float)
    if pts[0, 0] > pts[-1, 0]:
        pts = pts[::-1]
    assert pts[0, 0] == pytest.approx(20 + thickness // 2, abs=2)
    assert pts[-1, 0] == pytest.approx(
        300 + air_gap - (thickness // 2 + 2), abs=2
    )
    assert np.allclose(pts[:, 1], 130.0, atol=0.75)


def test_unrelated_neighbours_are_not_bridged():
    cases = []

    # Parallel horizontal lines: endpoints line up, but tangents are parallel.
    im = white_rgb(140, 260)
    im[46:53, 20:181] = 0
    im[62:69, 20:181] = 0
    cases.append(("parallel", im, {"gap": 25, "prune": 0}, 2))

    # A vertical stroke ends beside the middle of a horizontal stroke; its
    # tangent points across the side, not into the line's end.
    im = white_rgb(140, 260)
    im[46:53, 20:181] = 0
    im[60:130, 183:190] = 0
    cases.append(("side", im, {"gap": 8, "prune": 0}, 2))

    # Collinear-ish pieces laterally offset by a full stroke width.
    im = white_rgb(140, 260)
    im[48:55, 20:110] = 0
    im[55:62, 115:220] = 0
    cases.append(("lateral", im, {"gap": 12, "prune": 0}, 2))

    # A broken right angle: the two inward-facing ends are not on one axis.
    im = white_rgb(160, 180)
    im[30:37, 30:113] = 0
    im[42:132, 116:123] = 0
    cases.append(("corner", im, {"gap": 8, "prune": 0}, 2))

    for name, image, params, expected in cases:
        paths, warnings = tracing.trace(image, params)
        assert warnings == [], name
        assert len(paths) == expected, name
        assert all(not path["closed"] for path in paths), name


def test_background_gap_is_measured_along_the_actual_crossing():
    # A four-pixel vertical white strip.  The same strip costs more gap
    # budget when the endpoint chord traverses it at an angle.
    mask = np.ones((24, 40), dtype=np.uint8)
    mask[6:18, 16:20] = 0
    horizontal = tracing._background_run_lengths(mask, 10.0, 12.0, 26.0, 12.0)
    slanted = tracing._background_run_lengths(mask, 10.0, 9.0, 26.0, 15.0)
    assert len(horizontal) == len(slanted) == 1
    assert horizontal[0] == pytest.approx(4.0, abs=0.26)
    assert slanted[0] == pytest.approx(
        4.0 * math.sqrt(1.0 + (6.0 / 16.0) ** 2), abs=0.2
    )
    assert slanted[0] > horizontal[0] + 0.15


@pytest.mark.parametrize("thickness", range(2, 51))
def test_thick_ring_four_pixel_cut_closes_for_every_stroke_width(thickness):
    image = white_rgb(480, 800)
    cv2.circle(
        image, (380, 240), 180, (0, 0, 0), thickness=thickness, lineType=cv2.LINE_AA
    )
    image[0:140, 380:384] = 255

    paths, warnings = tracing.trace(image)
    assert_contract(paths, warnings, width=800, height=480)
    assert warnings == [] and len(paths) == 1
    ring = paths[0]
    assert ring["closed"] is True and len(ring["points"]) >= 24
    pts = np.asarray(ring["points"], dtype=float)
    radii = np.hypot(pts[:, 0] - 380.0, pts[:, 1] - 240.0)
    # Every point stays inside the painted ring's width band, so the closure
    # joins the two cut ends instead of wandering around the canvas.
    half_width = thickness / 2.0
    assert radii.min() >= 180.0 - half_width - 2.5
    assert radii.max() <= 180.0 + half_width + 2.5
    x0, y0, x1, y1 = path_bbox(ring)
    assert x0 < 210 and y0 < 70 and x1 > 550 and y1 > 410

    # The bridge is opt-in: zero budget must leave the same cut open.
    open_paths, warnings = tracing.trace(image, {"gap": 0})
    assert_contract(open_paths, warnings, width=800, height=480)
    assert warnings == [] and len(open_paths) == 1
    assert open_paths[0]["closed"] is False


@pytest.mark.parametrize("gap", [5.0, 25.0, 50.0])
@pytest.mark.parametrize("kind", ["rect", "aa"])
def test_staggered_parallel_lines_are_not_bridged(gap, kind):
    if kind == "rect":
        image = white_rgb(220, 340)
        image[40:42, 20:120] = 0
        image[43:45, 128:248] = 0
        width, height = 340, 220
    else:
        image = white_rgb(180, 400)
        cv2.line(image, (20, 40), (160, 40), (0, 0, 0), 10, cv2.LINE_AA)
        cv2.line(image, (190, 51), (330, 51), (0, 0, 0), 10, cv2.LINE_AA)
        width, height = 400, 180

    paths, warnings = tracing.trace(image, {"gap": gap})
    assert_contract(paths, warnings, width=width, height=height)
    assert warnings == [] and len(paths) == 2
    assert all(path["closed"] is False for path in paths)


def test_short_spur_is_removed_by_prune_without_losing_main_line():
    image = white_rgb(140, 240)
    image[64:71, 20:220] = 0
    image[56:65, 104:108] = 0
    raw, warnings = tracing.trace(image, {"gap": 0, "prune": 0})
    assert warnings == [] and len(raw) == 3
    cleaned, warnings = tracing.trace(image, {"gap": 0, "prune": 12})
    assert warnings == [] and len(cleaned) == 1
    path = cleaned[0]
    assert not path["closed"]
    pts = np.asarray(path["points"], dtype=float)
    assert pts[:, 0].min() == pytest.approx(23, abs=2)
    assert pts[:, 0].max() == pytest.approx(215, abs=2)
    assert pts[:, 1].min() >= 66.0 and pts[:, 1].max() <= 68.0
    # The spur is gone: no point rises toward y=56..60.


# ---------------------------------------------------------------------------
# Colour boundary extraction


def test_adjacent_colour_blocks_share_each_boundary_edge_once():
    image = three_color_blocks()
    paths, warnings = tracing.trace(image, {"mode": "color"})
    assert_contract(paths, warnings, 240, 160)
    assert warnings == [] and len(paths) == 6
    assert all(path["closed"] is False for path in paths)
    assert {path["layer"] for path in paths} == {"COLOR_01", "COLOR_02", "COLOR_03"}
    assert {path["color"] for path in paths} == {"#dc2828", "#2846dc", "#e6be1e"}
    # Layer colour is stable and unique across all paths of that layer.
    by_layer = {}
    for path in paths:
        by_layer.setdefault(path["layer"], set()).add(path["color"])
    assert all(len(colors) == 1 for colors in by_layer.values())
    edges = unit_edges(paths)
    assert len(edges) == len(set(edges))
    assert set(edges) == set(expected_region_edges(three_block_labels()))
    counts = Counter(edges)
    assert sum(1 for (u, v) in counts if u[0] == v[0] == 100) == 100
    assert sum(1 for (u, v) in counts if u[0] == v[0] == 170) == 100
    # Each shared border belongs to exactly one polyline, not one per block.
    assert sum(1 for path in paths
               if any(u[0] == v[0] == 100 for u, v in unit_edges([path]))) == 1
    # At x=170 the blue block touches white above y=70 and yellow below it;
    # those are two different face pairs and both are emitted exactly once.
    assert sum(1 for path in paths
               if any(u[0] == v[0] == 170 for u, v in unit_edges([path]))) == 2
    assert paths == tracing.trace(image, {"mode": "color"})[0]


def test_antialiased_colour_blocks_do_not_create_halo_layers():
    large = white_rgb(320, 480)
    large[40:240, 30:190] = (220, 40, 40)
    large[40:240, 190:360] = (40, 70, 220)
    large[130:260, 360:450] = (230, 190, 30)
    image = cv2.resize(large, (240, 160), interpolation=cv2.INTER_AREA)
    paths, warnings = tracing.trace(image, {"mode": "color"})
    assert_contract(paths, warnings, 240, 160)
    assert warnings == []
    assert {path["layer"] for path in paths} == {"COLOR_01", "COLOR_02", "COLOR_03"}
    assert {path["color"] for path in paths} == {"#dc2828", "#2846dc", "#e6be1e"}
    edges = unit_edges(paths)
    assert len(edges) == len(set(edges)), "抗锯齿边缘不得生成重边"
    labels = np.zeros((160, 240), dtype=np.int32)
    labels[20:120, 15:95] = 1
    labels[20:120, 95:180] = 2
    labels[65:130, 180:225] = 3
    assert set(edges) == set(expected_region_edges(labels))
    assert all(color not in {"#ffffff", "#e6e6e6"} for color in
               (path["color"] for path in paths))


def test_isolated_colour_block_is_a_closed_colour_loop():
    image = white_rgb(160, 220)
    image[30:130, 20:120] = (220, 40, 40)
    paths, warnings = tracing.trace(image, {"mode": "color"})
    assert_contract(paths, warnings, 220, 160)
    assert warnings == [] and len(paths) == 1
    path = paths[0]
    assert path["closed"] is True
    assert path["layer"] == "COLOR_01" and path["color"] == "#dc2828"
    np.testing.assert_allclose(path_bbox(path), [20, 30, 120, 130], atol=0.5)
    labels = np.zeros((160, 220), dtype=np.int32)
    labels[30:130, 20:120] = 1
    edges = unit_edges(paths)
    assert len(edges) == len(set(edges))
    assert set(edges) == set(expected_region_edges(labels))


def test_background_coloured_ring_with_white_hole_gives_two_loops():
    image = white_rgb(160, 220)
    image[30:135, 25:135] = (220, 40, 40)
    image[60:105, 60:100] = (255, 255, 255)
    paths, warnings = tracing.trace(image, {"mode": "color"})
    assert_contract(paths, warnings, 220, 160)
    assert warnings == [] and len(paths) == 2
    assert all(path["closed"] for path in paths)
    assert {path["layer"] for path in paths} == {"COLOR_01"}
    assert {path["color"] for path in paths} == {"#dc2828"}
    boxes = sorted((path_bbox(path) for path in paths), key=lambda box: box[2] - box[0])
    np.testing.assert_allclose(boxes[0], [60, 60, 100, 105], atol=0.5)
    np.testing.assert_allclose(boxes[1], [25, 30, 135, 135], atol=0.5)
    labels = np.zeros((160, 220), dtype=np.int32)
    labels[30:135, 25:135] = 1
    labels[60:105, 60:100] = 0
    edges = unit_edges(paths)
    assert len(edges) == len(set(edges))
    assert set(edges) == set(expected_region_edges(labels))


def test_dark_background_is_inferred_and_not_emitted_as_a_layer():
    image = np.full((140, 200, 3), 20, dtype=np.uint8)
    image[30:100, 30:90] = (230, 80, 50)
    image[50:110, 110:170] = (40, 150, 220)
    paths, warnings = tracing.trace(image, {"mode": "color"})
    assert_contract(paths, warnings, 200, 140)
    assert warnings == [] and len(paths) == 2
    assert all(path["closed"] for path in paths)
    assert {path["color"] for path in paths} == {"#e65032", "#2896dc"}
    assert len({path["layer"] for path in paths}) == 2
    boxes = sorted((path_bbox(path) for path in paths), key=lambda box: box[0])
    np.testing.assert_allclose(boxes[0], [30, 30, 90, 100], atol=0.5)
    np.testing.assert_allclose(boxes[1], [110, 50, 170, 110], atol=0.5)


def test_colour_noise_specks_are_removed_and_nested_detail_respects_denoise():
    image = white_rgb(160, 240)
    image[35:125, 35:115] = (220, 40, 40)
    image[50:70, 52:72] = (40, 70, 220)  # 400 px2 blue inset
    image[140:143, 200:203] = (20, 200, 40)  # 9 px2 green speck
    paths, warnings = tracing.trace(image, {"mode": "color"})
    assert_contract(paths, warnings, 240, 160)
    assert warnings == []
    # The inset is its own painted colour, so it keeps its own paint layer;
    # the red container supplies the outer loop and the blue inset the inner
    # loop.  Their shared interface is still emitted only once.
    assert {path["color"] for path in paths} == {"#dc2828", "#2846dc"}
    assert all(path["closed"] for path in paths)
    assert len(paths) == 2
    boxes = sorted((path_bbox(path) for path in paths), key=lambda box: box[2] - box[0])
    np.testing.assert_allclose(boxes[0], [52, 50, 72, 70], atol=0.5)
    np.testing.assert_allclose(boxes[1], [35, 35, 115, 125], atol=0.5)
    assert len({path["layer"] for path in paths}) == 2
    edges = unit_edges(paths)
    assert len(edges) == len(set(edges))

    detail = white_rgb(160, 240)
    detail[35:125, 35:115] = (220, 40, 40)
    detail[60:68, 60:68] = (40, 70, 220)  # 64 px2 blue inset
    kept, warnings = tracing.trace(detail, {"mode": "color", "denoise": 12})
    assert warnings == [] and len(kept) == 2
    removed, warnings = tracing.trace(detail, {"mode": "color", "denoise": 80})
    assert warnings == [] and len(removed) == 1
    np.testing.assert_allclose(path_bbox(removed[0]), [35, 35, 115, 125], atol=0.5)


@pytest.mark.parametrize(
    ("outer", "inner"),
    [
        ((220, 40, 40), (40, 70, 220)),
        ((40, 70, 220), (220, 40, 40)),
    ],
)
def test_nested_colour_islands_keep_both_paint_layers_in_either_order(outer, inner):
    image = white_rgb(160, 240)
    image[30:130, 20:200] = outer
    image[60:100, 70:150] = inner
    paths, warnings = tracing.trace(image, {"mode": "color"})
    assert_contract(paths, warnings, 240, 160)
    assert warnings == [] and len(paths) == 2
    assert all(path["closed"] for path in paths)
    expected_colours = {
        "#%02x%02x%02x" % tuple(outer),
        "#%02x%02x%02x" % tuple(inner),
    }
    assert {path["color"] for path in paths} == expected_colours
    assert len({path["layer"] for path in paths}) == 2
    boxes = sorted((path_bbox(path) for path in paths), key=lambda box: box[2] - box[0])
    np.testing.assert_allclose(boxes[0], [70, 60, 150, 100], atol=0.5)
    np.testing.assert_allclose(boxes[1], [20, 30, 200, 130], atol=0.5)
    labels = np.zeros((160, 240), dtype=np.int32)
    labels[30:130, 20:200] = 1
    labels[60:100, 70:150] = 2
    edges = unit_edges(paths)
    assert len(edges) == len(set(edges))
    assert set(edges) == set(expected_region_edges(labels))


# ---------------------------------------------------------------------------
# Large images and adversarial complexity


def test_3000px_line_art_is_processed_within_reasonable_time():
    image = white_rgb(3000, 3000)
    for index in range(8):
        y = 300 + index * 300
        cv2.line(image, (100, y), (2900, y), (0, 0, 0), thickness=5)
        x = 300 + index * 300
        cv2.line(image, (x, 100), (x, 2900), (0, 0, 0), thickness=5)
    cv2.circle(image, (1500, 1500), 500, (0, 0, 0), thickness=9)
    cv2.line(image, (300, 300), (2700, 2700), (0, 0, 0), thickness=7)
    started = time.perf_counter()
    paths, warnings = tracing.trace(image)
    elapsed = time.perf_counter() - started
    assert warnings == [] and len(paths) > 50
    assert elapsed < 20.0, f"3000x3000 centerline took {elapsed:.2f}s"
    assert all(path["layer"] == "CUT" for path in paths)
    assert all(path["color"] == "#1766ee" for path in paths)
    # All returned coordinates stay inside the work image.
    for path in paths:
        arr = np.asarray(path["points"], dtype=float)
        assert np.isfinite(arr).all()
        assert arr[:, 0].min() >= 0 and arr[:, 0].max() <= 3000
        assert arr[:, 1].min() >= 0 and arr[:, 1].max() <= 3000
    started = time.perf_counter()
    outlines, warnings = tracing.trace(image, {"mode": "outline"})
    elapsed = time.perf_counter() - started
    assert warnings == [] and len(outlines) > 10
    assert all(path["closed"] for path in outlines)
    assert elapsed < 20.0, f"3000x3000 outline took {elapsed:.2f}s"


def test_adversarial_checkerboards_are_rejected_quickly():
    size = 1200
    yy, xx = np.indices((size, size))
    checker = np.where((yy + xx) % 2 == 0, 0, 255).astype(np.uint8)
    checker_rgb = np.repeat(checker[:, :, None], 3, axis=2)

    started = time.perf_counter()
    with pytest.raises(ValueError, match="骨架|复杂"):
        tracing.trace(checker_rgb, {"denoise": 0})
    assert time.perf_counter() - started < 5.0

    started = time.perf_counter()
    with pytest.raises(ValueError, match="轮廓|边界|复杂"):
        tracing.trace(checker_rgb, {"mode": "outline", "denoise": 0})
    assert time.perf_counter() - started < 5.0


def test_adversarial_checkerboard_colour_boundary_is_capped():
    size = 1000
    yy, xx = np.indices((size, size))
    checker = np.where(((yy + xx) % 2 == 0)[:, :, None],
                       np.array([0, 0, 0], np.uint8),
                       np.array([255, 255, 255], np.uint8)).astype(np.uint8)
    started = time.perf_counter()
    with pytest.raises(ValueError, match="彩色|边界|复杂"):
        tracing.trace(checker, {"mode": "color", "colors": 2, "denoise": 0})
    assert time.perf_counter() - started < 10.0
