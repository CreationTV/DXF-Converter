"""Geometry and DXF acceptance tests.

The tests only use the public API through ``import geometry``.  Synthetic
point paths are expressed in image coordinates: +X right, +Y down.
"""

from __future__ import annotations

import copy
import io
import json
import math
from pathlib import Path
import sys

import cv2
import ezdxf
from ezdxf import bbox as dxf_bbox
import numpy as np
import pytest


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import geometry  # noqa: E402


DEFAULT_PARAMS = {"smooth": 2, "tolerance": 1.2, "arcs": True}


def polar_arc(cx, cy, r, a0, a1, n=81):
    return [
        [cx + r * math.cos(a), cy + r * math.sin(a)]
        for a in np.linspace(a0, a1, n)
    ]


def circle_raw(cx, cy, r, n=360, clockwise=True):
    angles = np.linspace(0.0, 2.0 * math.pi, n, endpoint=False)
    if not clockwise:
        angles = angles[::-1]
    pts = [[cx + r * math.cos(a), cy + r * math.sin(a)] for a in angles]
    return {"points": pts, "closed": True, "layer": "CUT", "color": "#123456"}


def line_points(a, b, n, endpoint=True):
    return [
        [a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t]
        for t in np.linspace(0.0, 1.0, n, endpoint=endpoint)
    ]


def arc_points(cx, cy, r, a0, a1, n):
    return [
        [cx + r * math.cos(a), cy + r * math.sin(a)]
        for a in np.linspace(a0, a1, n, endpoint=False)
    ]


def rounded_rect_raw(x0=10.0, y0=10.0, w=120.0, h=70.0, r=15.0, per_side=25):
    """Clockwise rounded rectangle in image coordinates."""
    x1, y1 = x0 + w, y0 + h
    p = []
    p += line_points((x0 + r, y0), (x1 - r, y0), per_side, endpoint=False)
    p += arc_points(x1 - r, y0 + r, r, -math.pi / 2, 0.0, per_side)
    p += line_points((x1, y0 + r), (x1, y1 - r), per_side, endpoint=False)
    p += arc_points(x1 - r, y1 - r, r, 0.0, math.pi / 2, per_side)
    p += line_points((x1 - r, y1), (x0 + r, y1), per_side, endpoint=False)
    p += arc_points(x0 + r, y1 - r, r, math.pi / 2, math.pi, per_side)
    p += line_points((x0, y1 - r), (x0, y0 + r), per_side, endpoint=False)
    p += arc_points(x0 + r, y0 + r, r, math.pi, 3.0 * math.pi / 2, per_side)
    return {"points": p, "closed": True, "layer": "CUT", "color": "#abcdef"}


def bulge_center(start, end, bulge):
    """Circle centre for an image-space bulge segment."""
    x1, y1 = start
    x2, y2 = end
    dx, dy = x2 - x1, y2 - y1
    factor = (1.0 - bulge * bulge) / (4.0 * bulge)
    return (x1 + x2) / 2.0 - dy * factor, (y1 + y2) / 2.0 + dx * factor


def bulge_midpoint(start, end, bulge):
    """Evaluate a bulge segment at t=0.5 using its geometric definition."""
    if abs(bulge) < 1e-14:
        return [(start[0] + end[0]) / 2.0, (start[1] + end[1]) / 2.0]
    cx, cy = bulge_center(start, end, bulge)
    r = math.hypot(start[0] - cx, start[1] - cy)
    a1 = math.atan2(start[1] - cy, start[0] - cx)
    # A bulge is tan(sweep / 4); at t=0.5 the angular travel is half the sweep.
    angle = a1 + 2.0 * math.atan(bulge)
    return [cx + r * math.cos(angle), cy + r * math.sin(angle)]


def bulge_sample(start, end, bulge, t):
    """Point on a bulge segment at normalized arc parameter t."""
    if abs(bulge) < 1e-14:
        return [start[0] + (end[0] - start[0]) * t,
                start[1] + (end[1] - start[1]) * t]
    cx, cy = bulge_center(start, end, bulge)
    r = math.hypot(start[0] - cx, start[1] - cy)
    a1 = math.atan2(start[1] - cy, start[0] - cx)
    angle = a1 + 4.0 * math.atan(bulge) * t
    return [cx + r * math.cos(angle), cy + r * math.sin(angle)]


def sample_path(path, step_deg=1.5):
    """Dense samples of a fitted bulge polyline, including the closing edge."""
    pts = path["points"]
    n = len(pts)
    if n == 0:
        return []
    edges = n if path["closed"] and n > 1 else n - 1
    out = []
    for i in range(edges):
        a, b = pts[i], pts[(i + 1) % n]
        step = max(2, int(math.ceil(abs(a[2]) * 360.0 / step_deg)))
        for k in range(step):
            t = k / step
            out.append(bulge_sample(a[:2], b[:2], a[2], t))
    if not path["closed"]:
        out.append([pts[-1][0], pts[-1][1]])
    return out


def point_segment_distance(p, a, b):
    vx, vy = b[0] - a[0], b[1] - a[1]
    if vx == 0.0 and vy == 0.0:
        return math.hypot(p[0] - a[0], p[1] - a[1])
    t = ((p[0] - a[0]) * vx + (p[1] - a[1]) * vy) / (vx * vx + vy * vy)
    t = min(1.0, max(0.0, t))
    return math.hypot(p[0] - (a[0] + t * vx), p[1] - (a[1] + t * vy))


def point_polyline_distance(p, polyline):
    best = float("inf")
    for a, b in zip(polyline, polyline[1:]):
        d = point_segment_distance(p, a, b)
        if d < best:
            best = d
    return best


def directed_max_distance(samples, target_polyline):
    return max(point_polyline_distance(p, target_polyline) for p in samples)


def reference_polyline(raw, step=0.3):
    """Dense points from a raw list (curved reference may have short chords)."""
    p = raw["points"]
    out = []
    edges = len(p) if raw["closed"] else len(p) - 1
    for i in range(edges):
        a, b = p[i], p[(i + 1) % len(p)]
        k = max(1, math.ceil(math.hypot(b[0] - a[0], b[1] - a[1]) / step))
        for j in range(k):
            t = j / k
            out.append([a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t])
    out.append([p[0][0], p[0][1]])
    return out


def assert_close_bounds(actual, expected, tol=1e-6):
    assert len(actual) == 4
    assert all(abs(a - b) <= tol for a, b in zip(actual, expected)), (actual, expected)


def parse_dxf(data):
    assert isinstance(data, (bytes, bytearray))
    text = bytes(data).decode("ascii")
    assert "AC1015" in text and "LWPOLYLINE" in text and text.rstrip().endswith("EOF")
    doc = ezdxf.read(io.StringIO(text))
    auditor = doc.audit()
    assert not auditor.errors, [str(e) for e in auditor.errors]
    assert not auditor.fixes, [str(f) for f in auditor.fixes]
    return doc


def dxf_bounds(doc):
    ext = dxf_bbox.extents(doc.modelspace())
    return [ext.extmin.x, ext.extmin.y, ext.extmax.x, ext.extmax.y]


# ---------------------------------------------------------------------------
# Circle and arc fitting
# ---------------------------------------------------------------------------


def test_full_circle_is_one_closed_two_vertex_bulge_path():
    raw = circle_raw(50.0, 50.0, 20.0, n=360)
    out = geometry.fit_paths([raw], DEFAULT_PARAMS)
    assert len(out) == 1
    path = out[0]
    assert path["closed"] is True and len(path["points"]) == 2
    (x1, y1, b1), (x2, y2, b2) = path["points"]
    assert abs(b1) == pytest.approx(1.0, abs=1e-9)
    assert abs(b2) == pytest.approx(1.0, abs=1e-9)
    assert b1 == pytest.approx(b2, abs=1e-9)
    # Either chord through the centre is valid; both vertices must be antipodal.
    assert (x1 - x2) ** 2 + (y1 - y2) ** 2 == pytest.approx(40.0 ** 2, rel=1e-6)
    assert (x1 + x2) / 2.0 == pytest.approx(50.0, abs=1e-6)
    assert (y1 + y2) / 2.0 == pytest.approx(50.0, abs=1e-6)
    assert_close_bounds(geometry.get_bounds(out), [30, 30, 70, 70], tol=5e-3)


def test_quarter_arc_bulge_magnitude_and_clockwise_sign():
    raw = {"points": polar_arc(50, 50, 20, 0, math.pi / 2, 81),
           "closed": False, "layer": "CUT", "color": "#010203"}
    out = geometry.fit_paths([raw], {**DEFAULT_PARAMS, "smooth": 0, "tolerance": 0.08})
    assert len(out) == 1 and out[0]["closed"] is False
    pts = out[0]["points"]
    assert len(pts) == 2
    assert pts[0][:2] == pytest.approx([70, 50], abs=1e-6)
    assert pts[1][:2] == pytest.approx([50, 70], abs=1e-6)
    expected = math.tan(math.pi / 8.0)
    assert pts[0][2] == pytest.approx(expected, abs=1e-4)
    assert pts[1][2] == 0.0
    mid = bulge_midpoint(pts[0][:2], pts[1][:2], pts[0][2])
    assert mid == pytest.approx([50 + 20 / math.sqrt(2)] * 2, abs=2e-3)
    assert_close_bounds(geometry.get_bounds(out), [50, 50, 70, 70], tol=2e-3)


def test_arc_reverse_traversal_flips_bulge_sign():
    forward = polar_arc(50, 50, 20, 0, math.pi / 2, 81)
    for name, pts, sign in (("forward", forward, +1), ("reverse", forward[::-1], -1)):
        raw = {"points": pts, "closed": False, "layer": "CUT"}
        out = geometry.fit_paths([raw], {**DEFAULT_PARAMS, "smooth": 0, "tolerance": 0.08})
        path = out[0]
        assert len(path["points"]) == 2, name
        assert path["points"][0][2] == pytest.approx(sign * math.tan(math.pi / 8), abs=1e-4)
        if sign < 0:
            assert path["points"][0][:2] == pytest.approx([50, 70], abs=1e-6)
            assert path["points"][1][:2] == pytest.approx([70, 50], abs=1e-6)


def test_semicircle_is_single_bulge_of_one():
    raw = {"points": polar_arc(40, 30, 15, 0, math.pi, 101),
           "closed": False, "layer": "CUT"}
    out = geometry.fit_paths([raw], {**DEFAULT_PARAMS, "smooth": 0, "tolerance": 0.08})
    pts = out[0]["points"]
    assert len(pts) == 2
    assert pts[0][:2] == pytest.approx([55, 30], abs=1e-6)
    assert pts[1][:2] == pytest.approx([25, 30], abs=1e-6)
    assert pts[0][2] == pytest.approx(1.0, abs=2e-3)
    # With +Y down, the positive sweep 0 -> pi is the lower semicircle.
    assert_close_bounds(geometry.get_bounds(out), [25, 30, 55, 45], tol=2e-3)


def test_large_arc_more_than_semicircle_and_short_arc():
    raw = {"points": polar_arc(10, 10, 8, 0, 1.5 * math.pi, 151),
           "closed": False, "layer": "CUT"}
    out = geometry.fit_paths([raw], {**DEFAULT_PARAMS, "smooth": 0, "tolerance": 0.1})
    pts = out[0]["points"]
    assert len(pts) >= 2 and len(pts) <= 4
    assert any(abs(p[2]) > 0.1 for p in pts[:-1])
    assert pts[0][:2] == pytest.approx([18, 10], abs=1e-5)
    assert pts[-1][:2] == pytest.approx([10, 2], abs=1e-5)
    assert_close_bounds(geometry.get_bounds(out), [2, 2, 18, 18], tol=5e-3)

    short = {"points": polar_arc(0, 0, 30, 0.0, math.radians(40), 81),
             "closed": False, "layer": "CUT"}
    out_short = geometry.fit_paths([short], {**DEFAULT_PARAMS, "smooth": 0, "tolerance": 0.08})
    sp = out_short[0]["points"]
    assert len(sp) == 2
    assert sp[0][2] == pytest.approx(math.tan(math.radians(10)), abs=2e-3)


def test_arc_bounds_include_extreme_not_just_endpoints():
    # Vertical endpoints x=10; a positive (clockwise in image space) semicircle
    # bulges to x=20.  A bounds routine using only endpoints would say maxX=10.
    # The single outgoing segment spans y=0..20; a bulge of 1 is a semicircle.
    raw = {"points": [[10, 0, 1.0], [10, 20, 0.0]], "closed": False, "layer": "CUT"}
    assert_close_bounds(geometry.get_bounds([raw]), [10, 0, 20, 20], tol=1e-9)
    raw_neg = {"points": [[10, 0, -1.0], [10, 20, 0.0]], "closed": False, "layer": "CUT"}
    assert_close_bounds(geometry.get_bounds([raw_neg]), [0, 0, 10, 20], tol=1e-9)


def test_arcs_false_disables_all_bulges_but_keeps_tolerance():
    raw = circle_raw(0, 0, 30, n=240)
    out = geometry.fit_paths([raw], {**DEFAULT_PARAMS, "smooth": 0, "tolerance": 0.5, "arcs": False})
    pts = out[0]["points"]
    assert len(pts) > 4
    assert all(p[2] == 0.0 for p in pts)
    # Chords must still approximate the circle to the requested tolerance.
    mid_radius = math.hypot(pts[0][0], pts[0][1])
    n = len(pts)
    for i in range(n):
        a, b = pts[i], pts[(i + 1) % n]
        mid = bulge_midpoint(a[:2], b[:2], 0.0)
        assert math.hypot(*mid) == pytest.approx(mid_radius, abs=0.51)


# ---------------------------------------------------------------------------
# Corners, smoothing and topology
# ---------------------------------------------------------------------------


def square_dense(side_x=100.0, side_y=60.0, per_side=100):
    pts = []
    pts += [[x, 0.0] for x in np.linspace(0, side_x, per_side + 1)[:-1]]
    pts += [[side_x, y] for y in np.linspace(0, side_y, per_side + 1)[:-1]]
    pts += [[x, side_y] for x in np.linspace(side_x, 0, per_side + 1)[:-1]]
    pts += [[0.0, y] for y in np.linspace(side_y, 0, per_side + 1)[:-1]]
    return {"points": pts, "closed": True, "layer": "CUT", "color": "#112233"}


def test_dense_rectangle_keeps_exact_corners_under_max_smoothing():
    raw = square_dense()
    out = geometry.fit_paths([raw], {"smooth": 5, "tolerance": 5.0, "arcs": True})
    assert len(out) == 1 and out[0]["closed"] is True
    pts = out[0]["points"]
    assert len(pts) == 4, pts
    assert all(p[2] == 0.0 for p in pts)
    got = sorted((round(p[0], 6), round(p[1], 6)) for p in pts)
    assert got == [(0, 0), (0, 60), (100, 0), (100, 60)]
    assert_close_bounds(geometry.get_bounds(out), [0, 0, 100, 60], tol=1e-9)


def test_open_polyline_keeps_endpoints_and_sharp_corners():
    raw = {"points": line_points((0, 0), (80, 0), 60)
                    + line_points((80, 0), (80, 50), 41)[1:]
                    + line_points((80, 50), (20, 50), 51)[1:],
           "closed": False, "layer": "CUT"}
    out = geometry.fit_paths([raw], {"smooth": 4, "tolerance": 2.5, "arcs": True})
    pts = out[0]["points"]
    assert out[0]["closed"] is False
    assert len(pts) == 4, pts
    assert pts[0][:2] == pytest.approx([0, 0], abs=1e-9)
    assert pts[1][:2] == pytest.approx([80, 0], abs=1e-9)
    assert pts[2][:2] == pytest.approx([80, 50], abs=1e-9)
    assert pts[3][:2] == pytest.approx([20, 50], abs=1e-9)
    assert pts[-1][2] == 0.0 and all(p[2] == 0.0 for p in pts)


def test_rounded_rectangle_becomes_lines_and_real_arcs_within_tolerance():
    raw = rounded_rect_raw()
    out = geometry.fit_paths([raw], DEFAULT_PARAMS)
    path = out[0]
    pts = path["points"]
    assert path["closed"] is True
    assert len(pts) < len(raw["points"]) * 0.1
    real_arcs = [p for p in pts if abs(p[2]) > 1e-4]
    assert len(real_arcs) >= 3, pts
    assert all(abs(p[2]) <= 1.0 + 1e-6 for p in pts)
    assert_close_bounds(geometry.get_bounds(out), [10, 10, 130, 80], tol=0.35)
    # Compare the reconstructed curve with the original rounded rectangle.
    ref = reference_polyline(raw, step=0.4)
    fitted_samples = sample_path(path, step_deg=1.5)
    assert directed_max_distance(fitted_samples, ref) <= DEFAULT_PARAMS["tolerance"]
    # Reverse direction guards against a fitted path that skips part of the outline.
    ref_sampled = ref[::8]
    fitted_polyline = fitted_samples + [fitted_samples[0]]
    assert directed_max_distance(ref_sampled, fitted_polyline) <= DEFAULT_PARAMS["tolerance"]


def test_smoothing_reduces_jitter_and_does_not_emit_micro_jags():
    # Mostly flat sides with alternating 0.45 px raster jitter.  With smoothing
    # enabled, RDP at 1.2 px must collapse the sides instead of zig-zagging.
    rng = np.random.default_rng(7)
    raw = square_dense(per_side=90)
    pts = np.array(raw["points"], dtype=float)
    inner = (pts[:, 0] > 3) & (pts[:, 0] < 97) & (pts[:, 1] > 3) & (pts[:, 1] < 57)
    pts[inner] += rng.uniform(-0.45, 0.45, size=(int(inner.sum()), 2))
    raw["points"] = pts.tolist()
    smoothed = geometry.fit_paths([raw], {"smooth": 3, "tolerance": 1.2, "arcs": False})[0]
    assert len(smoothed["points"]) == 4
    assert_close_bounds(geometry.get_bounds([smoothed]), [0, 0, 100, 60], tol=0.02)
    # No arcs were manufactured from the noisy straight sides.
    assert all(p[2] == 0.0 for p in smoothed["points"])

    circle = circle_raw(0, 0, 30, n=360)
    noisy = copy.deepcopy(circle)
    radial = np.array([math.hypot(x, y) for x, y in noisy["points"]])
    phase = np.arange(len(radial))
    jitter = 0.35 * np.where(phase % 2 == 0, 1.0, -1.0)
    noisy["points"] = [[x * (r + j) / r, y * (r + j) / r]
                       for (x, y), r, j in zip(noisy["points"], radial, jitter)]
    smooth_out = geometry.fit_paths([noisy], {"smooth": 3, "tolerance": 1.2, "arcs": True})
    assert len(smooth_out[0]["points"]) == 2
    assert abs(smooth_out[0]["points"][0][2]) == pytest.approx(1.0, abs=1e-9)
    # Smoothing should tame the alternating radial tooth pattern.
    radial_err = max(abs(math.hypot(x, y) - 30.0) for x, y, _ in smooth_out[0]["points"])
    assert radial_err <= 0.75


def test_shared_junction_is_protected_across_paths():
    # Two open paths share (40, 20).  Per-path smoothing must not pull that
    # shared point apart, or the exported sketch would open a gap.
    a = {"points": line_points((0, 0), (80, 0), 81), "closed": False, "layer": "A"}
    b = {"points": line_points((40, 0), (40, 70), 71), "closed": False, "layer": "B"}
    out = geometry.fit_paths([a, b], {"smooth": 5, "tolerance": 2.0, "arcs": True})
    assert [p["layer"] for p in out] == ["A", "B"]
    assert len(out[0]["points"]) == 3, out[0]["points"]
    assert out[0]["points"][1][:2] == pytest.approx([40, 0], abs=1e-9)
    assert len(out[1]["points"]) == 2
    assert out[1]["points"][0][:2] == pytest.approx([40, 0], abs=1e-9)
    assert all(p[2] == 0.0 for path in out for p in path["points"])


def test_closed_multi_path_order_layers_colors_and_closed_flags_preserved():
    raw = [circle_raw(10, 10, 5), circle_raw(30, 30, 6, clockwise=False)]
    raw[0]["layer"], raw[0]["color"] = "RED_1", "#ff0000"
    raw[1]["layer"], raw[1]["color"] = "BLUE_2", "#0000ff"
    raw.append({"points": line_points((0, 0), (20, 0), 20), "closed": False,
                "layer": "RED_1", "color": "#ff0000"})
    out = geometry.fit_paths(raw, DEFAULT_PARAMS)
    assert [(p["layer"], p["color"], p["closed"]) for p in out] == [
        ("RED_1", "#ff0000", True), ("BLUE_2", "#0000ff", True), ("RED_1", "#ff0000", False)
    ]
    assert len(out[0]["points"]) == len(out[1]["points"]) == 2
    assert out[0]["points"][0][2] * out[1]["points"][0][2] < 0  # opposite traversal signs
    assert len(out[2]["points"]) == 2 and out[2]["points"][-1][2] == 0.0


def test_open_arc_last_bulge_is_zero_and_closed_full_circle_retains_both_bulges():
    open_raw = {"points": polar_arc(0, 0, 10, 0, math.pi, 81), "closed": False, "layer": "CUT"}
    out_open = geometry.fit_paths([open_raw], {**DEFAULT_PARAMS, "smooth": 0, "tolerance": 0.1})
    assert out_open[0]["points"][-1][2] == 0.0
    assert out_open[0]["points"][0][2] != 0.0
    closed_raw = dict(open_raw, closed=True)
    out_closed = geometry.fit_paths([closed_raw], {**DEFAULT_PARAMS, "smooth": 0, "tolerance": 0.1})
    pts = out_closed[0]["points"]
    assert out_closed[0]["closed"] is True
    assert any(abs(p[2]) > 0.01 for p in pts), pts
    circle = geometry.fit_paths([circle_raw(0, 0, 10)], DEFAULT_PARAMS)[0]
    assert abs(circle["points"][-1][2]) == pytest.approx(1.0, abs=1e-9)


def test_degenerate_and_tiny_raw_paths_are_ignored_unless_none_remains():
    good = {"points": line_points((0, 0), (10, 0), 11), "closed": False, "layer": "CUT"}
    bad = [
        {"points": [], "closed": False, "layer": "CUT"},
        {"points": [[5, 5]], "closed": False, "layer": "CUT"},
        {"points": [[5, 5], [5, 5], [5, 5]], "closed": True, "layer": "CUT"},
    ]
    out = geometry.fit_paths(bad + [good], DEFAULT_PARAMS)
    assert len(out) == 1 and out[0]["layer"] == "CUT"
    assert out[0]["points"][0][:2] == pytest.approx([0, 0]) and out[0]["points"][-1][:2] == pytest.approx([10, 0])
    with pytest.raises(ValueError):
        geometry.fit_paths(bad, DEFAULT_PARAMS)
    with pytest.raises(ValueError):
        geometry.fit_paths([], DEFAULT_PARAMS)


# ---------------------------------------------------------------------------
# Public contract: bounds, immutability, serialisation
# ---------------------------------------------------------------------------


def test_fit_paths_does_not_mutate_inputs_and_returns_plain_finite_json():
    raws = [rounded_rect_raw(), circle_raw(80, 40, 12), square_dense(30, 20, 30)]
    for r in raws:
        r["points"] = [list(map(float, p)) for p in r["points"]]
    before = copy.deepcopy(raws)
    params = {"smooth": 2, "tolerance": 1.2, "arcs": True}
    before_params = copy.deepcopy(params)
    out = geometry.fit_paths(raws, params)
    assert raws == before and params == before_params
    assert isinstance(out, list)
    for path in out:
        assert set(path) == {"points", "closed", "layer", "color"}
        assert isinstance(path["points"], list) and isinstance(path["closed"], bool)
        for pt in path["points"]:
            assert isinstance(pt, list) and len(pt) == 3
            assert all(isinstance(v, float) and math.isfinite(v) for v in pt)
    text = json.dumps(out, allow_nan=False)
    assert json.loads(text) == out
    # Returned containers are fresh, not the caller's lists.
    out[0]["points"][0][0] = -999.0
    assert raws[0]["points"][0][0] != -999.0


def test_fit_paths_defaults_and_documented_parameter_ranges():
    raw = rounded_rect_raw()
    default = geometry.fit_paths([raw])
    explicit = geometry.fit_paths([raw], {"smooth": 2, "tolerance": 1.2, "arcs": True})
    assert default == explicit
    # Out-of-range values are clamped to the contract's documented intervals.
    assert geometry.fit_paths([raw], {"smooth": -9, "tolerance": 0.0001, "arcs": True}) == \
        geometry.fit_paths([raw], {"smooth": 0, "tolerance": 0.1, "arcs": True})
    assert geometry.fit_paths([raw], {"smooth": 99, "tolerance": 1e6, "arcs": True}) == \
        geometry.fit_paths([raw], {"smooth": 5, "tolerance": 10.0, "arcs": True})
    # arcs defaults to True; a non-boolean/omitted value still enables it.
    assert geometry.fit_paths([circle_raw(0, 0, 10)], {"smooth": 0})[0]["points"][0][2] == \
        pytest.approx(1.0)


def test_bounds_union_over_paths_and_ignore_degenerate_entries():
    p1 = {"points": [[10, 20, 0], [30, 20, 0]], "closed": False, "layer": "CUT"}
    p2 = {"points": [[-5, 5, 0], [0, 25, 0]], "closed": False, "layer": "CUT"}
    out = geometry.fit_paths([p1, p2, {"points": [[999, 999]], "closed": False, "layer": "CUT"}], DEFAULT_PARAMS)
    assert_close_bounds(geometry.get_bounds(out), [-5, 5, 30, 25], tol=1e-9)
    assert_close_bounds(geometry.get_bounds([p1, {"points": [[1, 1]], "closed": False}]), [10, 20, 30, 20])
    with pytest.raises(ValueError):
        geometry.get_bounds([])
    with pytest.raises(ValueError):
        geometry.get_bounds([{"points": [[1, 1], [1, 1]], "closed": True}])


# ---------------------------------------------------------------------------
# DXF export and independent ezdxf verification
# ---------------------------------------------------------------------------


def test_dxf_uniform_ring_has_valid_audit_bulges_layers_and_exact_bounds():
    raw = [circle_raw(60, 60, 40, n=360, clockwise=True),
           circle_raw(60, 60, 20, n=240, clockwise=False)]
    raw[0]["layer"], raw[0]["color"] = "OUTER", "#ff0000"
    raw[1]["layer"], raw[1]["color"] = "INNER", "#00ff00"
    fitted = geometry.fit_paths(raw, DEFAULT_PARAMS)
    assert len(fitted) == 2
    inner_sign = math.copysign(1, fitted[1]["points"][0][2])
    data = geometry.export_dxf(fitted, 240, 240)
    doc = parse_dxf(data)
    entities = list(doc.modelspace())
    assert len(entities) == 2
    assert all(e.dxftype() == "LWPOLYLINE" for e in entities)
    assert [e.dxf.layer for e in entities] == ["OUTER", "INNER"]
    assert all(e.closed for e in entities)
    for e in entities:
        pts = list(e.get_points("xyb"))
        assert len(pts) == 2
        assert all(abs(abs(p[2]) - 1.0) < 1e-8 for p in pts)
    # Y is flipped into CAD coordinates, so both bulge signs reverse.
    assert entities[0].get_points("xyb")[0][2] * fitted[0]["points"][0][2] < 0
    assert entities[1].get_points("xyb")[0][2] == pytest.approx(-inner_sign, abs=1e-9)
    assert_close_bounds(dxf_bounds(doc), [0, 0, 240, 240], tol=1e-6)
    layers = {layer.dxf.name for layer in doc.layers}
    assert {"0", "OUTER", "INNER"}.issubset(layers)
    assert "LWPOLYLINE" in data.decode("ascii")


def test_dxf_quarter_arc_y_flip_maps_to_correct_bulge_side_and_extents():
    raw = {"points": polar_arc(50, 50, 20, 0, math.pi / 2, 81),
           "closed": False, "layer": "ARC_1", "color": "#123456"}
    fitted = geometry.fit_paths([raw], {**DEFAULT_PARAMS, "smooth": 0, "tolerance": 0.08})
    expected_img = geometry.get_bounds(fitted)
    doc = parse_dxf(geometry.export_dxf(fitted, 200, 200))
    ent = list(doc.modelspace())[0]
    pts = list(ent.get_points("xyb"))
    assert len(pts) == 2
    assert pts[0][2] < 0.0 and pts[1][2] == 0.0
    assert ent.closed is False
    # In Y-up DXF, start is top-right and the clockwise (negative-bulge) quarter
    # goes down-right, so the arc's bounding box is the transformed image box.
    min_x, min_y, max_x, max_y = expected_img
    sx = 200.0 / (max_x - min_x)
    sy = 200.0 / (max_y - min_y)
    expected = [0, 0, 200, 200]
    assert_close_bounds(dxf_bounds(doc), expected, tol=1e-6)
    assert pts[0][0] == pytest.approx((70 - min_x) * sx, abs=1e-6)
    assert pts[0][1] == pytest.approx((max_y - 50) * sy, abs=1e-6)
    assert pts[1][0] == pytest.approx((50 - min_x) * sx, abs=1e-6)
    assert pts[1][1] == pytest.approx((max_y - 70) * sy, abs=1e-6)


def test_dxf_nonuniform_scaling_discretises_arcs_and_exact_bounds():
    raw = circle_raw(50, 50, 20, n=360)
    fitted = geometry.fit_paths([raw], DEFAULT_PARAMS)
    assert len(fitted[0]["points"]) == 2 and abs(fitted[0]["points"][0][2]) == 1.0
    data = geometry.export_dxf(fitted, 300, 100)
    doc = parse_dxf(data)
    entities = list(doc.modelspace())
    assert len(entities) == 1
    ent = entities[0]
    pts = list(ent.get_points("xyb"))
    assert len(pts) > 8
    assert all(abs(p[2]) == 0.0 for p in pts)
    assert ent.closed is True
    assert_close_bounds(dxf_bounds(doc), [0, 0, 300, 100], tol=1e-6)
    # The former 1:1 circle must really be an ellipse, not a circular 2-point bulge.
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    assert max(xs) - min(xs) == pytest.approx(300.0, abs=1e-6)
    assert max(ys) - min(ys) == pytest.approx(100.0, abs=1e-6)


def test_dxf_handles_data_outside_source_bounds_and_negative_coordinates():
    raw = {"points": [[-20, -10, 0], [80, 30, 0]], "closed": False,
           "layer": "SHIFT", "color": "#000000"}
    fitted = geometry.fit_paths([raw], DEFAULT_PARAMS)
    doc = parse_dxf(geometry.export_dxf(fitted, 100, 50))
    ent = list(doc.modelspace())[0]
    pts = list(ent.get_points("xyb"))
    assert pts[0][0] == pytest.approx(0.0, abs=1e-7)
    assert pts[0][1] == pytest.approx(50.0, abs=1e-7)
    assert pts[1][0] == pytest.approx(100.0, abs=1e-7)
    assert pts[1][1] == pytest.approx(0.0, abs=1e-7)
    assert_close_bounds(dxf_bounds(doc), [0, 0, 100, 50], tol=1e-6)


@pytest.mark.parametrize("axis", ["horizontal", "vertical"])
def test_single_horizontal_or_vertical_line_allows_zero_other_target_dimension(axis):
    if axis == "horizontal":
        raw = {"points": line_points((10, 20), (60, 20), 40), "closed": False, "layer": "LINE"}
        fitted = geometry.fit_paths([raw], DEFAULT_PARAMS)
        doc = parse_dxf(geometry.export_dxf(fitted, 125, 0))
        assert_close_bounds(dxf_bounds(doc), [0, 0, 125, 0], tol=1e-6)
    else:
        raw = {"points": line_points((30, 10), (30, 70), 40), "closed": False, "layer": "LINE"}
        fitted = geometry.fit_paths([raw], DEFAULT_PARAMS)
        doc = parse_dxf(geometry.export_dxf(fitted, 0, 80))
        assert_close_bounds(dxf_bounds(doc), [0, 0, 0, 80], tol=1e-6)
    ent = list(list(doc.modelspace())[0].get_points("xyb"))
    assert len(ent) == 2 and all(p[2] == 0.0 for p in ent)


def test_dxf_rejects_degenerate_targets_and_mismatched_zero_dimensions():
    fitted = geometry.fit_paths([circle_raw(0, 0, 10)], DEFAULT_PARAMS)
    for width, height in [(0, 0), (-1, 100), (100, -1), (0, 100), (100, 0),
                          (math.nan, 100), (100, math.inf)]:
        with pytest.raises(ValueError):
            geometry.export_dxf(fitted, width, height)
    with pytest.raises(ValueError):
        geometry.export_dxf([], 100, 100)
    with pytest.raises(ValueError):
        geometry.export_dxf([{"points": [[1, 2]], "closed": False, "layer": "P"}], 100, 100)
    # Zero target for a non-zero source dimension is a real collapse and invalid.
    line = geometry.fit_paths([{"points": [[0, 0], [20, 0]], "closed": False, "layer": "L"}], DEFAULT_PARAMS)
    with pytest.raises(ValueError):
        geometry.export_dxf(line, 100, 20)
    with pytest.raises(ValueError):
        geometry.export_dxf(line, 0, 0)
    diag = geometry.fit_paths([{"points": [[0, 0], [20, 10]], "closed": False, "layer": "D"}], DEFAULT_PARAMS)
    with pytest.raises(ValueError):
        geometry.export_dxf(diag, 0, 100)
    with pytest.raises(ValueError):
        geometry.export_dxf(diag, 100, 0)


def test_dxf_sanitizes_layer_names_and_survives_special_ascii_names():
    raw = circle_raw(0, 0, 5)
    raw["layer"] = "Bad Layer/Name: with spaces*"
    fitted = geometry.fit_paths([raw], DEFAULT_PARAMS)
    doc = parse_dxf(geometry.export_dxf(fitted, 80, 80))
    ent = list(doc.modelspace())[0]
    name = ent.dxf.layer
    assert name and all(ch.isalnum() or ch in "_$.-" for ch in name)
    assert name in {layer.dxf.name for layer in doc.layers}
    assert_close_bounds(dxf_bounds(doc), [0, 0, 80, 80], tol=1e-6)


def test_export_does_not_mutate_fitted_paths_and_works_with_defaults():
    fitted = geometry.fit_paths([rounded_rect_raw()], DEFAULT_PARAMS)
    before = copy.deepcopy(fitted)
    geometry.export_dxf(fitted, 250, 150)
    assert fitted == before
    doc = parse_dxf(geometry.export_dxf(fitted, 250, 150))
    assert_close_bounds(dxf_bounds(doc), [0, 0, 250, 150], tol=1e-6)
    assert len(list(doc.modelspace())) == 1


def test_raster_ring_end_to_end_is_compact_arcs_and_exports():
    """A raster-derived ring should become a compact curved DXF, not pixel stair-steps."""
    img = np.zeros((130, 130), dtype=np.uint8)
    cv2.circle(img, (65, 65), 45, 255, thickness=-1)
    cv2.circle(img, (65, 65), 25, 0, thickness=-1)
    contours, _ = cv2.findContours(img, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_NONE)
    raw = [{"points": c.reshape(-1, 2).astype(float).tolist(), "closed": True,
            "layer": "CUT", "color": "#987654"} for c in contours if len(c) >= 3]
    assert len(raw) == 2
    fitted = geometry.fit_paths(raw, {"smooth": 2, "tolerance": 1.2, "arcs": True})
    assert len(fitted) == 2 and all(p["closed"] for p in fitted)
    total_vertices = sum(len(p["points"]) for p in fitted)
    assert total_vertices < 20, [len(p["points"]) for p in fitted]
    assert all(any(abs(pt[2]) > 1e-4 for pt in p["points"]) for p in fitted)
    bounds = geometry.get_bounds(fitted)
    assert bounds == pytest.approx([20, 20, 110, 110], abs=2.0)
    doc = parse_dxf(geometry.export_dxf(fitted, 200, 200))
    assert len(list(doc.modelspace())) == 2
    assert_close_bounds(dxf_bounds(doc), [0, 0, 200, 200], tol=1e-6)


def test_nonuniform_export_flattens_open_partial_arc_and_calibrates_bounds():
    raw = {"points": polar_arc(50, 50, 20, 0, math.pi / 2, 81), "closed": False, "layer": "CUT"}
    fitted = geometry.fit_paths([raw], {"smooth": 0, "tolerance": 0.1, "arcs": True})
    assert len(fitted[0]["points"]) == 2
    assert fitted[0]["points"][0][2] == pytest.approx(math.sqrt(2.0) - 1.0, abs=1e-6)
    assert_close_bounds(geometry.get_bounds(fitted), [50, 50, 70, 70], tol=1e-9)
    doc = parse_dxf(geometry.export_dxf(fitted, 300, 80))
    entities = list(doc.modelspace())
    assert len(entities) == 1 and entities[0].dxftype() == "LWPOLYLINE"
    pts = list(entities[0].get_points("xyb"))
    assert len(pts) > 20
    assert all(abs(pt[2]) < 1e-12 for pt in pts)
    assert_close_bounds(dxf_bounds(doc), [0, 0, 300, 80], tol=1e-6)


def test_single_horizontal_or_vertical_line_allows_zero_other_dimension():
    horizontal = geometry.fit_paths(
        [{"points": [[5, 7], [45, 7]], "closed": False, "layer": "CUT"}]
    )
    hdoc = parse_dxf(geometry.export_dxf(horizontal, 80, 0))
    assert_close_bounds(dxf_bounds(hdoc), [0, 0, 80, 0], tol=1e-6)

    vertical = geometry.fit_paths(
        [{"points": [[9, 3], [9, 33]], "closed": False, "layer": "CUT"}]
    )
    vdoc = parse_dxf(geometry.export_dxf(vertical, 0, 50))
    assert_close_bounds(dxf_bounds(vdoc), [0, 0, 0, 50], tol=1e-6)


def test_near_uniform_target_falls_back_to_flattened_exact_bounds():
    # sx-sy is tiny relative to the scale, but the resulting vertical error
    # (2.5e-5 mm) is much larger than DXF serialization precision.
    paths = [{"points": [[70, 50, 1], [30, 50, 1]], "closed": True, "layer": "CUT"}]
    doc = parse_dxf(geometry.export_dxf(paths, 100000, 99999.99995))
    entities = list(doc.modelspace())
    assert len(entities) == 1 and entities[0].closed
    pts = list(entities[0].get_points("xyb"))
    assert len(pts) > 100
    assert all(abs(pt[2]) < 1e-12 for pt in pts)
    assert_close_bounds(dxf_bounds(doc), [0, 0, 100000, 99999.99995], tol=1e-6)


def test_extreme_finite_bulge_is_computed_without_overflow_or_silent_loss():
    paths = [{"points": [[0, 0, 1e200], [10, 0, 0]], "closed": False, "layer": "CUT"}]
    bounds = geometry.get_bounds(paths)
    # b=1e200 is an almost complete circle with radius about 2.5e200.
    assert bounds == pytest.approx(
        [-2.5e200, -5e200, 2.5e200, 0.0], rel=1e-9, abs=1e190
    )
    doc = parse_dxf(geometry.export_dxf(paths, 200, 100))
    entities = list(doc.modelspace())
    assert len(entities) == 1 and len(entities[0]) > 20
    assert_close_bounds(dxf_bounds(doc), [0, 0, 200, 100], tol=1e-6)

    # A finite bulge whose arc radius exceeds float range must fail explicitly.
    overflow = [{"points": [[0, 0, 1e308], [1e308, 0, 0]], "closed": False}]
    with pytest.raises(ValueError):
        geometry.get_bounds(overflow)
    with pytest.raises(ValueError):
        geometry.export_dxf(overflow, 100, 50)


def test_exported_arc_extremes_stay_at_dxf_serialization_precision():
    raw = {"points": polar_arc(50, 50, 20, 0, math.pi / 2, 81),
           "closed": False, "layer": "CUT"}
    fitted = geometry.fit_paths([raw], {"smooth": 0, "tolerance": 0.08, "arcs": True})
    doc = parse_dxf(geometry.export_dxf(fitted, 100000, 100000))
    assert_close_bounds(dxf_bounds(doc), [0, 0, 100000, 100000], tol=2e-9)
