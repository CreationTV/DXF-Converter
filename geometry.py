"""Geometry fitting and DXF export for the bitmap-to-DXF converter.

Public API (see CONTRACT.md):

    fit_paths(raw_paths, params) -> paths
    get_bounds(paths) -> [minX, minY, maxX, maxY]
    export_dxf(paths, width, height) -> bytes

Image coordinates use a top-left origin with Y pointing down.  A positive
bulge means a visually clockwise arc (matching SVG's positive sweep), which is
the algebraic positive-angle direction in the image coordinate system.
"""

from __future__ import annotations

import math
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np


_DEFAULT_COLOR = "#1766ee"
_GEOM_EPS = 1e-9
_NODE_EPS = 1e-6
_TWO_PI = 2.0 * math.pi
_ARC_ERROR_FACTOR = 0.95


# ---------------------------------------------------------------------------
# Small geometry helpers


def _point_distance(p: Sequence[float], q: Sequence[float]) -> float:
    return math.hypot(float(q[0]) - float(p[0]), float(q[1]) - float(p[1]))


def _wrap_angle(angle: float) -> float:
    return (angle + math.pi) % _TWO_PI - math.pi


def _arc_center_radius(
    p0: Sequence[float], p1: Sequence[float], bulge: float
) -> Optional[Tuple[Tuple[float, float], float]]:
    """Return the centre and radius of the circular arc defined by a bulge."""
    if abs(bulge) < 1e-14:
        return None
    dx = float(p1[0]) - float(p0[0])
    dy = float(p1[1]) - float(p0[1])
    if math.hypot(dx, dy) < 1e-14:
        return None
    mx = 0.5 * (float(p0[0]) + float(p1[0]))
    my = 0.5 * (float(p0[1]) + float(p1[1]))
    # (1 - b*b)/(4b) == (1/b - b)/4, but the latter does not overflow for
    # very large finite bulges (a near-full or full circle).
    factor = (1.0 / bulge - bulge) * 0.25
    cx = mx + (-dy) * factor
    cy = my + dx * factor
    radius = math.hypot(float(p0[0]) - cx, float(p0[1]) - cy)
    if not math.isfinite(radius) or radius <= 1e-12:
        return None
    return (cx, cy), radius


def _bulge_point(
    p0: Sequence[float], p1: Sequence[float], bulge: float, t: float
) -> Tuple[float, float]:
    """Point at normalized arc parameter t in [0, 1]."""
    if abs(bulge) < 1e-14:
        return (
            float(p0[0]) + (float(p1[0]) - float(p0[0])) * t,
            float(p0[1]) + (float(p1[1]) - float(p0[1])) * t,
        )
    cr = _arc_center_radius(p0, p1, bulge)
    if cr is None:
        raise ValueError("圆弧凸度过大或数值溢出，无法表示该圆弧")
    (cx, cy), radius = cr
    start_angle = math.atan2(float(p0[1]) - cy, float(p0[0]) - cx)
    sweep = 4.0 * math.atan(bulge)
    angle = start_angle + t * sweep
    return cx + radius * math.cos(angle), cy + radius * math.sin(angle)


def _arc_extreme_points(
    p0: Sequence[float], p1: Sequence[float], bulge: float
) -> List[Tuple[float, float]]:
    """Circle cardinal points covered by the arc (for exact bounds)."""
    cr = _arc_center_radius(p0, p1, bulge)
    if cr is None:
        return []
    (cx, cy), radius = cr
    sweep = abs(4.0 * math.atan(bulge))
    start_angle = math.atan2(float(p0[1]) - cy, float(p0[0]) - cx)
    result: List[Tuple[float, float]] = []
    for k in range(4):
        cardinal = k * math.pi / 2.0
        if bulge > 0:
            delta = (cardinal - start_angle) % _TWO_PI
        else:
            delta = (start_angle - cardinal) % _TWO_PI
        if sweep >= _TWO_PI - 1e-12 or delta <= sweep + 1e-11:
            result.append(
                (cx + radius * math.cos(cardinal), cy + radius * math.sin(cardinal))
            )
    return result


def _arc_point_distances(
    points: np.ndarray,
    p0: Sequence[float],
    p1: Sequence[float],
    bulge: float,
) -> np.ndarray:
    """Distance from each point to the actual circular arc p0->p1."""
    pts = np.asarray(points, dtype=float)
    if len(pts) == 0:
        return np.zeros(0, dtype=float)
    if abs(bulge) < 1e-14:
        a = np.asarray(p0, dtype=float)
        b = np.asarray(p1, dtype=float)
        ab = b - a
        denom = float(np.dot(ab, ab))
        if denom < 1e-24:
            return np.linalg.norm(pts - a, axis=1)
        t = np.clip(((pts - a) @ ab) / denom, 0.0, 1.0)
        closest = a + t[:, None] * ab
        return np.linalg.norm(pts - closest, axis=1)
    cr = _arc_center_radius(p0, p1, bulge)
    if cr is None:
        return np.full(len(pts), np.inf)
    (cx, cy), radius = cr
    center = np.array([cx, cy], dtype=float)
    v0 = np.asarray(p0, dtype=float) - center
    rel = pts - center
    radial = np.abs(np.linalg.norm(rel, axis=1) - radius)
    sweep = abs(4.0 * math.atan(bulge))
    dot = v0[0] * rel[:, 0] + v0[1] * rel[:, 1]
    cross = v0[0] * rel[:, 1] - v0[1] * rel[:, 0]
    rel_angle = np.arctan2(cross, dot)
    if bulge > 0:
        inside_angle = np.mod(rel_angle, _TWO_PI) <= sweep + 1e-9
    else:
        inside_angle = np.mod(-rel_angle, _TWO_PI) <= sweep + 1e-9
    endpoint_dist = np.minimum(
        np.linalg.norm(pts - np.asarray(p0, dtype=float), axis=1),
        np.linalg.norm(pts - np.asarray(p1, dtype=float), axis=1),
    )
    return np.where(inside_angle, radial, endpoint_dist)


# ---------------------------------------------------------------------------
# Circle / arc fitting


def _fit_circle(points: np.ndarray) -> Optional[Tuple[float, float, float]]:
    """Algebraic circle fit followed by geometric (radial-distance) refinement."""
    pts = np.asarray(points, dtype=float)
    if pts.ndim != 2 or len(pts) < 3:
        return None
    if not np.all(np.isfinite(pts)):
        return None
    mean = pts.mean(axis=0)
    q = pts - mean
    scale = float(np.sqrt(np.mean(np.sum(q * q, axis=1))))
    if not math.isfinite(scale) or scale < 1e-9:
        return None
    qn = q / scale
    A = np.column_stack((2.0 * qn[:, 0], 2.0 * qn[:, 1], np.ones(len(qn))))
    rhs = qn[:, 0] * qn[:, 0] + qn[:, 1] * qn[:, 1]
    try:
        sol, *_ = np.linalg.lstsq(A, rhs, rcond=None)
    except np.linalg.LinAlgError:
        return None
    if not np.all(np.isfinite(sol)):
        return None
    a, b, c = (float(sol[0]), float(sol[1]), float(sol[2]))
    r2 = a * a + b * b + c
    if not math.isfinite(r2) or r2 <= 1e-18:
        return None
    rr = math.sqrt(r2)

    # Refine in normalized coordinates with Gauss-Newton on radial residuals.
    x = qn[:, 0]
    y = qn[:, 1]
    for _ in range(12):
        dx = x - a
        dy = y - b
        d = np.hypot(dx, dy)
        if np.any(d < 1e-12):
            break
        res = d - rr
        jac = np.column_stack(((a - x) / d, (b - y) / d, -np.ones_like(x)))
        try:
            delta, *_ = np.linalg.lstsq(jac, -res, rcond=None)
        except np.linalg.LinAlgError:
            break
        if not np.all(np.isfinite(delta)):
            break
        max_step = float(np.max(np.abs(delta)))
        limit = max(1.0, rr * 0.5)
        if max_step > limit:
            delta = delta * (limit / max_step)
        a += float(delta[0])
        b += float(delta[1])
        rr += float(delta[2])
        if not math.isfinite(rr) or rr <= 1e-9:
            break
        if float(np.linalg.norm(delta)) < 1e-11 * max(1.0, rr):
            break

    if (
        not math.isfinite(a)
        or not math.isfinite(b)
        or not math.isfinite(rr)
        or rr <= 1e-9
    ):
        return None
    cx = float(mean[0] + a * scale)
    cy = float(mean[1] + b * scale)
    radius = float(rr * scale)
    if radius > 1e8 or not (math.isfinite(cx) and math.isfinite(cy)):
        return None
    return cx, cy, radius


def _circle_dense_error(
    pts: np.ndarray, center: Tuple[float, float], radius: float
) -> float:
    """Max radial error at vertices and chord midpoints of a closed polygon."""
    c = np.asarray(center, dtype=float)
    vertex_err = np.abs(np.linalg.norm(pts - c, axis=1) - radius)
    mids = 0.5 * (pts + np.roll(pts, -1, axis=0))
    mid_err = np.abs(np.linalg.norm(mids - c, axis=1) - radius)
    return float(max(float(np.max(vertex_err)), float(np.max(mid_err))))


def _try_full_circle(
    raw_pts: np.ndarray, smooth_pts: np.ndarray, tolerance: float
) -> Optional[List[List[float]]]:
    if len(raw_pts) < 3 or len(smooth_pts) < 3:
        return None
    # Fit the actual contour vertices, not the smoothed copy: Laplacian
    # smoothing shrinks a closed circle slightly (more so at high strength).
    # Smoothing only denoises the acceptance test; it must not bias the radius.
    fit = _fit_circle(raw_pts)
    if fit is None:
        return None
    cx, cy, radius = fit
    if max(
        _circle_dense_error(raw_pts, (cx, cy), radius),
        _circle_dense_error(smooth_pts, (cx, cy), radius),
    ) > tolerance * _ARC_ERROR_FACTOR:
        return None

    angles = np.arctan2(smooth_pts[:, 1] - cy, smooth_pts[:, 0] - cx)
    diffs = np.diff(np.concatenate((angles, angles[:1])))
    diffs = np.mod(diffs + math.pi, _TWO_PI) - math.pi
    total = float(np.sum(diffs))
    if abs(abs(total) - _TWO_PI) > 0.12:
        return None

    sign = 1.0 if total > 0.0 else -1.0
    vx = float(raw_pts[0, 0]) - cx
    vy = float(raw_pts[0, 1]) - cy
    if math.hypot(vx, vy) < 1e-9:
        theta0 = 0.0
    else:
        theta0 = math.atan2(vy, vx)
    p0x = cx + radius * math.cos(theta0)
    p0y = cy + radius * math.sin(theta0)
    p1x = 2.0 * cx - p0x
    p1y = 2.0 * cy - p0y
    return [[float(p0x), float(p0y), sign], [float(p1x), float(p1y), sign]]


def _fit_arc_candidate(
    pts: np.ndarray,
    q_edges: int,
    tolerance: float,
    direct: bool,
) -> Optional[float]:
    """Try to fit P[0..end] with one circular arc; return its image-space bulge."""
    n = len(pts)
    if n < 3:
        return None
    raw_edges = n - 1
    fit = _fit_circle(pts)
    if fit is None:
        return None
    cx, cy, radius = fit
    angles = np.arctan2(pts[:, 1] - cy, pts[:, 0] - cx)
    increments = np.diff(angles)
    increments = np.mod(increments + math.pi, _TWO_PI) - math.pi
    total = float(np.sum(increments))
    sweep = abs(total)
    if sweep < math.radians(18.0):
        return None
    # A single bulge represents up to a semicircle reliably.
    if sweep > math.pi + 0.035:
        return None

    # Reject curves that double back on the fitted circle (S-shapes, etc.).
    positive = int(np.sum(increments > 1e-9))
    negative = int(np.sum(increments < -1e-9))
    major_count = positive if total > 0.0 else negative
    if major_count < 0.82 * len(increments):
        return None
    total_variation = float(np.sum(np.abs(increments)))
    if total_variation <= 0.0 or sweep < 0.82 * total_variation:
        return None

    arc_length = radius * sweep
    if arc_length < max(6.0, 2.5 * tolerance):
        return None
    if direct:
        support_ok = raw_edges >= 4 and arc_length >= max(6.0, 3.5 * tolerance)
    else:
        support_ok = (q_edges >= 3 and raw_edges >= 4) or (
            q_edges >= 2
            and raw_edges >= 6
            and arc_length >= max(6.0, 3.5 * tolerance)
        )
    if not support_ok:
        return None

    bulge = math.tan(total / 4.0)
    if abs(bulge) > 1.0:
        if sweep <= math.pi + 0.035:
            bulge = math.copysign(1.0, bulge)
        else:
            return None
    if _point_distance(pts[0], pts[-1]) < 1e-7:
        return None
    err = float(np.max(_arc_point_distances(pts, pts[0], pts[-1], bulge)))
    if not math.isfinite(err) or err > tolerance * _ARC_ERROR_FACTOR:
        return None
    return float(bulge)


# ---------------------------------------------------------------------------
# Smoothing, corner detection and simplification


def _smooth_points(
    pts: np.ndarray,
    closed: bool,
    anchor_mask: np.ndarray,
    smooth: int,
    tolerance: float,
) -> np.ndarray:
    """Corner/node-protected Laplacian smoothing with fixed topological anchors."""
    q = np.array(pts, dtype=float, copy=True)
    if smooth <= 0 or len(q) < 3:
        return q
    n = len(q)
    # Smaller tolerances get gentler smoothing so fine-detail requests are not
    # blurred away before simplification.
    strength = min(1.0, max(0.15, tolerance / 1.2))
    lam = 0.5 * strength
    if closed:
        free = ~anchor_mask if np.any(anchor_mask) else np.ones(n, dtype=bool)
    else:
        free = ~anchor_mask
    if not np.any(free):
        return q
    for _ in range(int(smooth)):
        if closed:
            prev = np.roll(q, 1, axis=0)
            nxt = np.roll(q, -1, axis=0)
        else:
            prev = np.vstack((q[:1], q[:-1]))
            nxt = np.vstack((q[1:], q[-1:]))
        average = 0.25 * prev + 0.5 * q + 0.25 * nxt
        new_q = q.copy()
        new_q[free] = (1.0 - lam) * q[free] + lam * average[free]
        q = new_q
    return q


def _detect_corners(
    pts: np.ndarray, closed: bool, window: float = 3.0, threshold_deg: float = 55.0
) -> List[int]:
    """Detect sharp corners using chord directions over a small arc-length window.

    Averaging the local points on each side suppresses single-pixel staircase
    turns, while a true right angle still shows a large, stable turn.  Detected
    vertices become hard anchors for smoothing, simplification and arc fitting.
    """
    n = len(pts)
    if n < 3:
        return []
    seg_lengths = np.linalg.norm(np.diff(pts, axis=0), axis=1)
    cumulative = np.concatenate(([0.0], np.cumsum(seg_lengths)))
    total_len = float(cumulative[-1])
    if closed:
        total_len += float(_point_distance(pts[-1], pts[0]))

    def arc_distance(i: int, j: int) -> float:
        if not closed:
            return abs(float(cumulative[i]) - float(cumulative[j]))
        diff = abs(float(cumulative[i]) - float(cumulative[j]))
        return min(diff, max(0.0, total_len - diff))

    def side_points(index: int, step: int) -> List[np.ndarray]:
        collected: List[np.ndarray] = []
        j = (index + step) % n if closed else index + step
        prev = index
        length = 0.0
        max_points = min(n - 1, 48)
        count = 0
        while count < max_points and (closed or 0 <= j < n):
            length += float(_point_distance(pts[prev], pts[j]))
            collected.append(pts[j])
            count += 1
            prev = j
            if length >= window - 1e-12 or count >= max_points:
                break
            j = (j + step) % n if closed else j + step
        return collected

    candidates: List[Tuple[float, int]] = []
    for i in range(n):
        if not closed and (i == 0 or i == n - 1):
            continue
        left = side_points(i, -1)
        right = side_points(i, 1)
        if not left or not right:
            continue
        left_mean = np.mean(np.asarray(left, dtype=float), axis=0)
        right_mean = np.mean(np.asarray(right, dtype=float), axis=0)
        v_in = pts[i] - left_mean
        v_out = right_mean - pts[i]
        n_in = float(np.linalg.norm(v_in))
        n_out = float(np.linalg.norm(v_out))
        if n_in < 1e-9 or n_out < 1e-9:
            continue
        cosine = float(np.dot(v_in, v_out) / (n_in * n_out))
        cosine = max(-1.0, min(1.0, cosine))
        angle = math.degrees(math.acos(cosine))
        if angle >= threshold_deg:
            candidates.append((angle, i))

    candidates.sort(key=lambda item: (-item[0], item[1]))
    selected: List[int] = []
    separation = window * 1.25
    for _, idx in candidates:
        if all(arc_distance(idx, other) >= separation for other in selected):
            selected.append(idx)
    return sorted(selected)


def _rdp_indices(pts: np.ndarray, tolerance: float) -> List[int]:
    """Iterative Ramer-Douglas-Peucker, returning kept indices."""
    n = len(pts)
    if n <= 2:
        return list(range(n))
    keep = {0, n - 1}
    stack = [(0, n - 1)]
    while stack:
        start, end = stack.pop()
        if end <= start + 1:
            continue
        a = pts[start]
        b = pts[end]
        ab = b - a
        seg_len = float(np.linalg.norm(ab))
        middle = pts[start + 1 : end]
        if len(middle) == 0:
            continue
        if seg_len < 1e-14:
            distances = np.linalg.norm(middle - a, axis=1)
        else:
            rel = middle - a
            distances = np.abs(ab[0] * rel[:, 1] - ab[1] * rel[:, 0]) / seg_len
        idx = int(np.argmax(distances))
        max_dist = float(distances[idx])
        if max_dist > tolerance + 1e-12:
            pivot = start + 1 + idx
            keep.add(pivot)
            stack.append((start, pivot))
            stack.append((pivot, end))
    return sorted(keep)


def _fit_run(
    pts: np.ndarray, tolerance: float, arcs: bool
) -> List[Tuple[np.ndarray, np.ndarray, float]]:
    """Fit one anchor-to-anchor run into line/arc segments."""
    if len(pts) < 2:
        return []
    if len(pts) == 2:
        if _point_distance(pts[0], pts[1]) > 1e-10:
            return [(pts[0], pts[1], 0.0)]
        return []

    if arcs:
        whole_bulge = _fit_arc_candidate(pts, 0, tolerance, True)
        if whole_bulge is not None:
            return [(pts[0], pts[-1], whole_bulge)]

    key_idx = _rdp_indices(pts, tolerance)
    if len(key_idx) < 2:
        return []
    keys = pts[key_idx]
    segments: List[Tuple[np.ndarray, np.ndarray, float]] = []
    a = 0
    while a < len(keys) - 1:
        chosen: Optional[Tuple[int, float]] = None
        if arcs:
            for b in range(len(keys) - 1, a + 1, -1):
                sub = pts[key_idx[a] : key_idx[b] + 1]
                bulge = _fit_arc_candidate(sub, b - a, tolerance, False)
                if bulge is not None:
                    chosen = (b, bulge)
                    break
        if chosen is not None:
            b, bulge = chosen
            if _point_distance(keys[a], keys[b]) > 1e-10:
                segments.append((keys[a], keys[b], float(bulge)))
            a = b
        else:
            if _point_distance(keys[a], keys[a + 1]) > 1e-10:
                segments.append((keys[a], keys[a + 1], 0.0))
            a += 1
    return segments


# ---------------------------------------------------------------------------
# Public API: fit_paths


def _as_params(params: Optional[Dict[str, Any]]) -> Tuple[int, float, bool]:
    params = params if isinstance(params, dict) else {}
    try:
        smooth_val = int(round(float(params.get("smooth", 2))))
    except (TypeError, ValueError):
        smooth_val = 2
    smooth_val = max(0, min(5, smooth_val))
    try:
        tolerance_val = float(params.get("tolerance", 1.2))
    except (TypeError, ValueError):
        tolerance_val = 1.2
    if not math.isfinite(tolerance_val):
        tolerance_val = 1.2
    tolerance_val = max(0.1, min(10.0, tolerance_val))
    arcs_val = params.get("arcs", True)
    arcs_enabled = arcs_val if isinstance(arcs_val, bool) else bool(arcs_val)
    return smooth_val, tolerance_val, arcs_enabled


def _normalize_raw_paths(
    raw_paths: Sequence[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    normalized: List[Dict[str, Any]] = []
    if not isinstance(raw_paths, (list, tuple)):
        return normalized
    for raw in raw_paths:
        if not isinstance(raw, dict):
            continue
        closed = bool(raw.get("closed", False))
        try:
            arr = np.asarray(raw.get("points", []), dtype=float)
        except (TypeError, ValueError):
            continue
        if arr.ndim != 2 or arr.shape[0] < 1 or arr.shape[1] < 2:
            continue
        pts = arr[:, :2]
        if not np.all(np.isfinite(pts)):
            continue
        # Remove consecutive duplicate vertices.
        kept = [pts[0]]
        for p in pts[1:]:
            if np.linalg.norm(p - kept[-1]) > 1e-9:
                kept.append(p)
        pts = np.asarray(kept, dtype=float)
        if closed and len(pts) >= 2 and np.linalg.norm(pts[-1] - pts[0]) <= 1e-9:
            pts = pts[:-1]
        if closed:
            if len(pts) < 3:
                continue
        elif len(pts) < 2:
            continue
        layer = raw.get("layer", "CUT")
        color = raw.get("color", _DEFAULT_COLOR)
        normalized.append(
            {
                "pts": pts,
                "closed": closed,
                "layer": layer if isinstance(layer, str) and layer else "CUT",
                "color": color if isinstance(color, str) and color else _DEFAULT_COLOR,
            }
        )
    return normalized


def _junction_points(items: Sequence[Dict[str, Any]]) -> np.ndarray:
    nodes: List[np.ndarray] = []
    for item in items:
        if not item["closed"]:
            nodes.append(item["pts"][0])
            nodes.append(item["pts"][-1])
    if not nodes:
        return np.zeros((0, 2), dtype=float)
    arr = np.asarray(nodes, dtype=float)
    return np.unique(np.round(arr, 12), axis=0)


def _junction_mask(pts: np.ndarray, nodes: np.ndarray) -> np.ndarray:
    mask = np.zeros(len(pts), dtype=bool)
    if len(nodes) == 0 or len(pts) == 0:
        return mask
    for start in range(0, len(nodes), 512):
        chunk = nodes[start : start + 512]
        delta = pts[:, None, :] - chunk[None, :, :]
        sq = np.sum(delta * delta, axis=2)
        if np.any(np.min(sq, axis=1) <= _NODE_EPS * _NODE_EPS):
            mask |= np.min(sq, axis=1) <= _NODE_EPS * _NODE_EPS
    return mask


def _fit_one_path(
    item: Dict[str, Any],
    nodes: np.ndarray,
    smooth: int,
    tolerance: float,
    arcs: bool,
) -> Optional[Dict[str, Any]]:
    raw = item["pts"]
    closed = item["closed"]
    n = len(raw)
    junction_mask = _junction_mask(raw, nodes)

    # Circular closed loops are recognized as real arcs, not polygons.  Skip
    # this shortcut when a junction node must remain fixed.
    if closed and arcs and n >= 3 and not np.any(junction_mask):
        precircle = _smooth_points(
            raw, True, np.zeros(n, dtype=bool), smooth, tolerance
        )
        circle_points = _try_full_circle(raw, precircle, tolerance)
        if circle_points is not None:
            return {
                "points": circle_points,
                "closed": True,
                "layer": item["layer"],
                "color": item["color"],
            }

    anchor_mask = junction_mask.copy()
    if not closed:
        anchor_mask[0] = True
        anchor_mask[-1] = True
    corners = _detect_corners(raw, closed)
    if corners:
        anchor_mask[corners] = True

    smoothed = _smooth_points(raw, closed, anchor_mask, smooth, tolerance)

    if closed:
        anchors = np.flatnonzero(anchor_mask).tolist()
        if len(anchors) == 0:
            base = 0
            far = int(np.argmax(np.linalg.norm(smoothed - smoothed[0], axis=1)))
            if far == 0:
                far = n // 2
            anchors = sorted({0, far})
        elif len(anchors) == 1:
            base = anchors[0]
            far = int(
                np.argmax(np.linalg.norm(smoothed - smoothed[anchors[0]], axis=1))
            )
            if far == anchors[0]:
                far = (anchors[0] + n // 2) % n
            anchors = sorted(set(anchors + [far]))
        base = anchors[0]
        linear = np.vstack((smoothed[base:], smoothed[: base + 1]))
        anchor_positions = [int(idx - base) for idx in anchors] + [n]
        runs = [
            (anchor_positions[k], anchor_positions[k + 1])
            for k in range(len(anchor_positions) - 1)
        ]
    else:
        anchors = sorted(set(np.flatnonzero(anchor_mask).tolist()) | {0, n - 1})
        linear = smoothed
        runs = [(anchors[k], anchors[k + 1]) for k in range(len(anchors) - 1)]

    all_segments: List[Tuple[np.ndarray, np.ndarray, float]] = []
    for start, end in runs:
        sub = linear[start : end + 1]
        all_segments.extend(_fit_run(sub, tolerance, arcs))

    if not all_segments:
        return None
    out_points: List[List[float]] = []
    for seg_start, _seg_end, bulge in all_segments:
        b = float(bulge) if abs(float(bulge)) > 1e-12 else 0.0
        out_points.append([float(seg_start[0]), float(seg_start[1]), b])
    if not closed:
        end_pt = all_segments[-1][1]
        out_points.append([float(end_pt[0]), float(end_pt[1]), 0.0])

    if closed and len(out_points) < 2:
        return None
    return {
        "points": out_points,
        "closed": closed,
        "layer": item["layer"],
        "color": item["color"],
    }


def fit_paths(
    raw_paths: Sequence[Dict[str, Any]], params: Optional[Dict[str, Any]] = None
) -> List[Dict[str, Any]]:
    """Clean, simplify, smooth and arc-fit raw traced paths.

    The returned paths use ``[x, y, bulge]`` vertices.  Open endpoints, shared
    topology nodes and detected sharp corners are hard anchors: smoothing and
    simplification never move or delete them.
    """
    smooth, tolerance, arcs = _as_params(params)
    items = _normalize_raw_paths(raw_paths)
    if not items:
        raise ValueError("没有可拟合的几何路径：所有路径均退化为点或为空")
    nodes = _junction_points(items)
    fitted: List[Dict[str, Any]] = []
    for item in items:
        path = _fit_one_path(item, nodes, smooth, tolerance, arcs)
        if path is not None and len(path["points"]) >= 2:
            fitted.append(path)
    return fitted


# ---------------------------------------------------------------------------
# Bounds


def _path_segments(
    path: Dict[str, Any]
) -> Tuple[np.ndarray, bool, List[Tuple[np.ndarray, np.ndarray, float]]]:
    """Return usable vertices/segments; raise on malformed non-numeric data."""
    if not isinstance(path, dict):
        raise ValueError("路径格式无效")
    try:
        arr = np.asarray(path.get("points", []), dtype=float)
    except (TypeError, ValueError) as exc:
        raise ValueError("路径包含无效坐标") from exc
    if arr.ndim != 2 or len(arr) < 1 or arr.shape[1] < 2:
        return np.zeros((0, 2), dtype=float), False, []
    if not np.all(np.isfinite(arr[:, :2])):
        raise ValueError("路径包含非有限坐标")
    closed = bool(path.get("closed", False))
    n = len(arr)
    segments: List[Tuple[np.ndarray, np.ndarray, float]] = []
    if n >= 2:
        pairs = (
            [(i, (i + 1) % n) for i in range(n)]
            if closed
            else [(i, i + 1) for i in range(n - 1)]
        )
        for i, j in pairs:
            p0 = arr[i, :2]
            p1 = arr[j, :2]
            if _point_distance(p0, p1) <= _GEOM_EPS:
                continue
            bulge = float(arr[i, 2]) if arr.shape[1] >= 3 else 0.0
            if not math.isfinite(bulge):
                raise ValueError("路径包含非有限凸度")
            if abs(bulge) > 1e-14 and _arc_center_radius(p0, p1, bulge) is None:
                raise ValueError("圆弧凸度过大或半径溢出，无法表示该圆弧")
            segments.append((p0, p1, bulge))
    # Keep the optional bulge column: export_dxf needs it for uniform bulge
    # output and for adaptive arc flattening on non-uniform scaling.
    return arr, closed, segments


def _usable_paths(
    paths: Sequence[Dict[str, Any]]
) -> List[Tuple[Dict[str, Any], np.ndarray, bool, List[Tuple[np.ndarray, np.ndarray, float]]]]:
    usable = []
    if not isinstance(paths, (list, tuple)):
        raise ValueError("路径列表无效")
    for path in paths:
        arr, closed, segments = _path_segments(path)
        if segments:
            usable.append((path, arr, closed, segments))
    if not usable:
        raise ValueError("没有可导出的几何路径：所有路径均退化为点")
    return usable


def get_bounds(paths: Sequence[Dict[str, Any]]) -> List[float]:
    """Exact geometric bounds of vertices and circular-arc extrema in pixels."""
    usable = _usable_paths(paths)
    min_x = math.inf
    min_y = math.inf
    max_x = -math.inf
    max_y = -math.inf
    for _path, _arr, _closed, segments in usable:
        for p0, p1, bulge in segments:
            for p in (p0, p1):
                min_x = min(min_x, float(p[0]))
                max_x = max(max_x, float(p[0]))
                min_y = min(min_y, float(p[1]))
                max_y = max(max_y, float(p[1]))
            if abs(bulge) > 1e-14:
                for px, py in _arc_extreme_points(p0, p1, bulge):
                    min_x = min(min_x, px)
                    max_x = max(max_x, px)
                    min_y = min(min_y, py)
                    max_y = max(max_y, py)
    if not all(math.isfinite(v) for v in (min_x, min_y, max_x, max_y)):
        raise ValueError("没有可导出的几何路径：所有路径均退化为点")
    return [float(min_x), float(min_y), float(max_x), float(max_y)]


# ---------------------------------------------------------------------------
# DXF export


def _sanitize_layer(value: Any) -> str:
    name = str(value).strip() if value is not None else ""
    name = re.sub(r"[^A-Za-z0-9_$.\-]", "_", name)
    name = name[:255]
    return name if name else "0"


def _fmt_coord(value: float, decimals: int = 9) -> str:
    v = round(float(value), decimals)
    if abs(v) < 0.5 * (10.0 ** -decimals):
        v = 0.0
    text = f"{v:.{decimals}f}".rstrip("0").rstrip(".")
    return "0" if text in ("", "-0") else text


def _fmt_bulge(value: float) -> str:
    # 15 decimals keep arc-height quantization well below 1e-9 mm even for
    # chords of ~1.4e5 mm (12 decimals could contribute ~3.5e-8 mm).
    v = round(float(value), 15)
    if abs(v) < 0.5e-15:
        v = 0.0
    text = f"{v:.15f}".rstrip("0").rstrip(".")
    return "0" if text in ("", "-0") else text


def _flatten_count(
    sweep_abs: float,
    radius_src: float,
    sx: float,
    sy: float,
    width: float,
    height: float,
) -> int:
    """Adaptive angular sampling for elliptical (non-uniformly scaled) arcs."""
    max_axis = max(float(sx), float(sy), 1e-12)
    ref_radius = max(float(radius_src) * max_axis, 1e-9)
    allow_err = min(0.02, max(1e-4, max(float(width), float(height)) * 2e-5))
    ratio = min(1.0, max(-1.0, 1.0 - allow_err / ref_radius))
    step = 2.0 * math.acos(ratio)
    if not math.isfinite(step) or step <= 1e-9:
        step = math.radians(3.0)
    step = min(step, math.radians(3.0))
    count = int(math.ceil(sweep_abs / step))
    return max(4, min(4096, count))


def _snap_target(value: float, target: float) -> float:
    if abs(value) < 1e-7:
        return 0.0
    if abs(value - target) < 1e-7:
        return float(target)
    return float(value)


def _layer_colors(paths) -> dict[str, int]:
    """Use distinct indexed colors for separated fills, leaving CUT at BYLAYER white."""
    palette = {
        1: (255, 0, 0), 2: (255, 255, 0), 3: (0, 255, 0),
        4: (0, 255, 255), 5: (0, 0, 255), 6: (255, 0, 255),
        7: (0, 0, 0), 8: (128, 128, 128), 9: (192, 192, 192),
        30: (255, 127, 0), 70: (127, 255, 0), 110: (0, 255, 127),
        150: (0, 127, 255), 190: (127, 0, 255), 230: (255, 0, 127),
        250: (51, 51, 51),
    }
    indices = {}
    for path in paths:
        layer = _sanitize_layer(path.get("layer", "CUT"))
        color = str(path.get("color", ""))
        if not palette or not layer.startswith("COLOR_") or layer in indices:
            continue
        if len(color) != 7 or color[0] != "#":
            continue
        try:
            rgb = tuple(int(color[i:i+2], 16) for i in (1, 3, 5))
        except ValueError:
            continue
        nearest = min(palette, key=lambda i: sum((a-b)**2 for a,b in zip(rgb, palette[i])))
        indices[layer] = nearest
        del palette[nearest]
    return indices


def _build_dxf_ascii(
    layer_entities: List[Tuple[str, bool, List[List[float]]]],
    width: float,
    height: float,
    layer_colors: dict[str, int],
) -> bytes:
    """Write a compact AC1015 ASCII DXF with LWPOLYLINE entities."""
    used_layers = sorted({layer for layer, _closed, _pts in layer_entities if layer != "0"})
    layer_names = ["0"] + used_layers
    next_handle = 0x10

    def alloc() -> str:
        nonlocal next_handle
        value = format(next_handle, "X")
        next_handle += 1
        return value

    ltype_table = alloc()
    continuous = alloc()
    layer_table = alloc()
    layer_handles = {name: alloc() for name in layer_names}
    blockrec_table = alloc()
    model_record = alloc()
    paper_record = alloc()
    model_block = alloc()
    model_end = alloc()
    paper_block = alloc()
    paper_end = alloc()
    entity_handles = [alloc() for _ in layer_entities]
    handseed = format(next_handle, "X")

    pairs: List[Tuple[int, str]] = []

    def add(code: int, value: Any) -> None:
        pairs.append((code, str(value)))

    # HEADER ---------------------------------------------------------------
    add(0, "SECTION")
    add(2, "HEADER")
    add(9, "$ACADVER")
    add(1, "AC1015")
    add(9, "$DWGCODEPAGE")
    add(3, "ANSI_1252")
    add(9, "$INSUNITS")
    add(70, 4)
    add(9, "$MEASUREMENT")
    add(70, 1)
    add(9, "$EXTMIN")
    add(10, _fmt_coord(0.0))
    add(20, _fmt_coord(0.0))
    add(30, _fmt_coord(0.0))
    add(9, "$EXTMAX")
    add(10, _fmt_coord(width))
    add(20, _fmt_coord(height))
    add(30, _fmt_coord(0.0))
    add(9, "$LIMMIN")
    add(10, _fmt_coord(0.0))
    add(20, _fmt_coord(0.0))
    add(9, "$LIMMAX")
    add(10, _fmt_coord(width))
    add(20, _fmt_coord(height))
    add(9, "$CLAYER")
    add(8, "0")
    add(9, "$HANDSEED")
    add(5, handseed)
    add(0, "ENDSEC")

    # TABLES ---------------------------------------------------------------
    add(0, "SECTION")
    add(2, "TABLES")

    add(0, "TABLE")
    add(2, "LTYPE")
    add(5, ltype_table)
    add(330, "0")
    add(100, "AcDbSymbolTable")
    add(70, 1)
    add(0, "LTYPE")
    add(5, continuous)
    add(330, ltype_table)
    add(100, "AcDbSymbolTableRecord")
    add(100, "AcDbLinetypeTableRecord")
    add(2, "Continuous")
    add(70, 0)
    add(3, "Solid line")
    add(72, 65)
    add(73, 0)
    add(40, _fmt_coord(0.0))
    add(0, "ENDTAB")

    add(0, "TABLE")
    add(2, "LAYER")
    add(5, layer_table)
    add(330, "0")
    add(100, "AcDbSymbolTable")
    add(70, len(layer_names))
    for name in layer_names:
        add(0, "LAYER")
        add(5, layer_handles[name])
        add(330, layer_table)
        add(100, "AcDbSymbolTableRecord")
        add(100, "AcDbLayerTableRecord")
        add(2, name)
        add(70, 0)
        add(62, layer_colors.get(name, 7))
        add(6, "Continuous")
    add(0, "ENDTAB")

    add(0, "TABLE")
    add(2, "BLOCK_RECORD")
    add(5, blockrec_table)
    add(330, "0")
    add(100, "AcDbSymbolTable")
    add(70, 2)
    for handle, name in ((model_record, "*Model_Space"), (paper_record, "*Paper_Space")):
        add(0, "BLOCK_RECORD")
        add(5, handle)
        add(330, blockrec_table)
        add(100, "AcDbSymbolTableRecord")
        add(100, "AcDbBlockTableRecord")
        add(2, name)
    add(0, "ENDTAB")
    add(0, "ENDSEC")

    # BLOCKS ---------------------------------------------------------------
    add(0, "SECTION")
    add(2, "BLOCKS")
    add(0, "BLOCK")
    add(5, model_block)
    add(330, model_record)
    add(100, "AcDbEntity")
    add(8, "0")
    add(100, "AcDbBlockBegin")
    add(2, "*Model_Space")
    add(70, 0)
    add(10, _fmt_coord(0.0))
    add(20, _fmt_coord(0.0))
    add(30, _fmt_coord(0.0))
    add(3, "*Model_Space")
    add(1, "")
    add(0, "ENDBLK")
    add(5, model_end)
    add(330, model_record)
    add(100, "AcDbEntity")
    add(8, "0")
    add(100, "AcDbBlockEnd")

    add(0, "BLOCK")
    add(5, paper_block)
    add(330, paper_record)
    add(100, "AcDbEntity")
    add(67, 1)
    add(8, "0")
    add(100, "AcDbBlockBegin")
    add(2, "*Paper_Space")
    add(70, 0)
    add(10, _fmt_coord(0.0))
    add(20, _fmt_coord(0.0))
    add(30, _fmt_coord(0.0))
    add(3, "*Paper_Space")
    add(1, "")
    add(0, "ENDBLK")
    add(5, paper_end)
    add(330, paper_record)
    add(100, "AcDbEntity")
    add(67, 1)
    add(8, "0")
    add(100, "AcDbBlockEnd")
    add(0, "ENDSEC")

    # ENTITIES -------------------------------------------------------------
    add(0, "SECTION")
    add(2, "ENTITIES")
    for (layer, closed, points), handle in zip(layer_entities, entity_handles):
        add(0, "LWPOLYLINE")
        add(5, handle)
        add(330, model_record)
        add(100, "AcDbEntity")
        add(8, layer)
        add(100, "AcDbPolyline")
        add(90, len(points))
        add(70, 1 if closed else 0)
        for px, py, bulge in points:
            add(10, _fmt_coord(px))
            add(20, _fmt_coord(py))
            if abs(float(bulge)) > 1e-12:
                add(42, _fmt_bulge(bulge))
    add(0, "ENDSEC")
    add(0, "EOF")

    text = "\n".join(f"{code:>3}\n{value}" for code, value in pairs) + "\n"
    return text.encode("ascii")


def export_dxf(
    paths: Sequence[Dict[str, Any]], width: float, height: float
) -> bytes:
    """Export fitted paths as AC1015 ASCII DXF in millimetres.

    Uniform scaling preserves circular bulges; anisotropic scaling flattens
    arcs adaptively and calibrates the actual flattened bounds to exactly
    match ``width`` and ``height`` (within 9-decimal DXF serialization).
    """
    try:
        target_w = float(width)
        target_h = float(height)
    except (TypeError, ValueError) as exc:
        raise ValueError("导出宽度/高度必须是数值") from exc
    if (
        not math.isfinite(target_w)
        or not math.isfinite(target_h)
        or target_w < 0.0
        or target_h < 0.0
    ):
        raise ValueError("导出宽度/高度必须是非负有限数值")

    usable = _usable_paths(paths)
    min_x, min_y, max_x, max_y = get_bounds(paths)
    src_w = max_x - min_x
    src_h = max_y - min_y
    src_w_at = src_w <= _GEOM_EPS
    src_h_at = src_h <= _GEOM_EPS
    if src_w_at and target_w > _GEOM_EPS:
        raise ValueError("图形没有水平尺寸，目标宽度应为 0")
    if not src_w_at and target_w <= _GEOM_EPS:
        raise ValueError("图形存在水平尺寸，目标宽度必须大于 0")
    if src_h_at and target_h > _GEOM_EPS:
        raise ValueError("图形没有垂直尺寸，目标高度应为 0")
    if not src_h_at and target_h <= _GEOM_EPS:
        raise ValueError("图形存在垂直尺寸，目标高度必须大于 0")
    if target_w <= _GEOM_EPS and target_h <= _GEOM_EPS:
        raise ValueError("导出尺寸为 0：所有路径会退化为点")
    if src_w_at and src_h_at:
        raise ValueError("没有可导出的几何路径：所有路径均退化为点")

    sx = (target_w / src_w) if not src_w_at else 0.0
    sy = (target_h / src_h) if not src_h_at else 0.0
    uniform = (
        not src_w_at
        and not src_h_at
        and abs(sx - sy) <= 4e-15 * max(sx, sy)
    )

    def map_xy(x: float, y: float) -> Tuple[float, float]:
        return (x - min_x) * sx, (max_y - y) * sy

    layer_entities: List[Tuple[str, bool, List[List[float]]]] = []

    if uniform:
        for path, arr, closed, _segments in usable:
            layer = _sanitize_layer(path.get("layer", "CUT"))
            n = len(arr)
            points: List[List[float]] = []
            for i in range(n):
                px, py = map_xy(float(arr[i, 0]), float(arr[i, 1]))
                bulge = 0.0
                if arr.shape[1] >= 3 and (closed or i < n - 1):
                    j = (i + 1) % n if closed else i + 1
                    if _point_distance(arr[i, :2], arr[j, :2]) > _GEOM_EPS:
                        raw_bulge = float(arr[i, 2])
                        if math.isfinite(raw_bulge):
                            bulge = -raw_bulge
                points.append([px, py, bulge])
            layer_entities.append((layer, closed, points))
        # Near-equal ratios can still differ enough that preserving circular
        # bulges misses the requested bounds. Keep arcs only when their real
        # extents already match the target box; otherwise use exact flattening.
        actual = get_bounds(
            [{"points": points, "closed": closed} for _layer, closed, points in layer_entities]
        )
        # 1e-9 is the quantum of the 9-decimal DXF coordinates: a candidate
        # that misses by more is flattened and calibrated exactly instead.
        if any(
            abs(a - b) > 1e-9
            for a, b in zip(actual, (0.0, 0.0, target_w, target_h))
        ):
            uniform = False
            layer_entities = []

    if not uniform:
        # Flatten in target coordinates, then calibrate the actual flattened
        # extents to the requested box.
        flattened: List[Tuple[str, bool, List[List[float]]]] = []
        for path, arr, closed, _segments in usable:
            layer = _sanitize_layer(path.get("layer", "CUT"))
            n = len(arr)
            mapped: List[List[float]] = []
            if n >= 2:
                pairs = (
                    [(i, (i + 1) % n) for i in range(n)]
                    if closed
                    else [(i, i + 1) for i in range(n - 1)]
                )
                for i, j in pairs:
                    p0 = arr[i, :2]
                    p1 = arr[j, :2]
                    if _point_distance(p0, p1) <= _GEOM_EPS:
                        continue
                    bulge = float(arr[i, 2]) if arr.shape[1] >= 3 else 0.0
                    if not math.isfinite(bulge):
                        bulge = 0.0
                    if abs(bulge) < 1e-14:
                        mx0, my0 = map_xy(float(p0[0]), float(p0[1]))
                        mapped.append([mx0, my0, 0.0])
                    else:
                        cr = _arc_center_radius(p0, p1, bulge)
                        if cr is None:
                            raise ValueError("圆弧凸度过大或数值溢出，无法表示该圆弧")
                        radius = cr[1]
                        sweep = abs(4.0 * math.atan(bulge))
                        count = _flatten_count(
                            sweep, radius, sx, sy, target_w, target_h
                        )
                        for k in range(count):
                            if k == 0:
                                qx, qy = float(p0[0]), float(p0[1])
                            else:
                                qx, qy = _bulge_point(p0, p1, bulge, k / count)
                            mx0, my0 = map_xy(qx, qy)
                            mapped.append([mx0, my0, 0.0])
            if not closed:
                mx0, my0 = map_xy(float(arr[-1, 0]), float(arr[-1, 1]))
                if not mapped or math.hypot(mapped[-1][0] - mx0, mapped[-1][1] - my0) > 1e-10:
                    mapped.append([mx0, my0, 0.0])
            if len(mapped) >= 2:
                flattened.append((layer, closed, mapped))

        if not flattened:
            raise ValueError("没有可导出的几何路径：所有路径退化为点")
        all_x = [pt[0] for _l, _c, pts in flattened for pt in pts]
        all_y = [pt[1] for _l, _c, pts in flattened for pt in pts]
        ax0, ax1 = min(all_x), max(all_x)
        ay0, ay1 = min(all_y), max(all_y)
        dx = ax1 - ax0
        dy = ay1 - ay0
        for layer, closed, mapped in flattened:
            points = []
            for x, y, _b in mapped:
                if target_w > _GEOM_EPS:
                    if dx <= 1e-15:
                        raise ValueError("校准后的几何宽度退化")
                    x = (x - ax0) * target_w / dx
                else:
                    x = 0.0
                if target_h > _GEOM_EPS:
                    if dy <= 1e-15:
                        raise ValueError("校准后的几何高度退化")
                    y = (y - ay0) * target_h / dy
                else:
                    y = 0.0
                x = _snap_target(x, target_w)
                y = _snap_target(y, target_h)
                points.append([x, y, 0.0])
            layer_entities.append((layer, closed, points))

    if not layer_entities:
        raise ValueError("没有可导出的几何路径：所有路径退化为点")
    return _build_dxf_ascii(layer_entities, target_w, target_h,
                            _layer_colors(p for p, *_ in usable))
