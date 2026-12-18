"""Raster-to-vector asset extraction for the DXF converter.

Public API (see CONTRACT.md):

    trace(rgb, params) -> (raw_paths, warnings)

Only extraction, connectivity repair and light geometric cleanup happen here.
Smoothing, tolerance based simplification and arc fitting belong to geometry.py.
Coordinates use image convention: x grows right, y grows down.
"""

from __future__ import annotations

import math
from collections import deque
from typing import Any

import cv2
import numpy as np


_CUT_LAYER = "CUT"
_CUT_COLOR = "#1766ee"

# Deliberate safety valves for pathological input.  The server caps the long
# side to 3000 px; normal line drawings are far below these graph limits.
_MAX_PIXELS = 12_000_000
_MAX_SKELETON_PIXELS = 600_000
_MAX_RAW_PATHS = 100_000
_MAX_CONTOURS = 20_000
_MAX_CONTOUR_POINTS = 2_000_000
_MAX_CONTOUR_EDGES = 1_500_000
_MAX_COLOR_EDGES = 400_000
_MAX_BRIDGE_PAIRS = 300_000

_DEFAULTS: dict[str, Any] = {
    "mode": "centerline",
    "threshold": 0,
    "invert": False,
    "denoise": 12,
    "gap": 5,
    "prune": 6,
    "colors": 5,
    "smooth": 2,
    "tolerance": 1.2,
    "arcs": True,
}

_NEIGHBOR_DIRS = (
    (-1, 0),
    (-1, 1),
    (0, 1),
    (1, 1),
    (1, 0),
    (1, -1),
    (0, -1),
    (-1, -1),
)


# ---------------------------------------------------------------------------
# Parameter and input handling


def _number(
    params: dict[str, Any],
    key: str,
    default: float,
    low: float,
    high: float,
    *,
    integer: bool = True,
) -> float | int:
    value = params.get(key, default)
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        parsed = float(default)
    except OverflowError:
        # A very large Python integer cannot be converted to float directly;
        # numeric overflow is still an out-of-range value and must clamp.
        parsed = float("inf") if value > 0 else float("-inf")
    if math.isnan(parsed):
        parsed = float(default)
    if math.isinf(parsed):
        parsed = float(high if parsed > 0 else low)
    parsed = min(max(parsed, low), high)
    return int(round(parsed)) if integer else parsed


def _boolean(params: dict[str, Any], key: str, default: bool) -> bool:
    value = params.get(key, default)
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def _normalise_params(params: Any) -> dict[str, Any]:
    source = params if isinstance(params, dict) else {}
    mode = str(source.get("mode", _DEFAULTS["mode"])).strip().lower()
    if mode not in {"centerline", "outline", "color"}:
        raise ValueError("未知的追踪模式：%s" % mode)
    threshold = int(_number(source, "threshold", 0, 0, 254))
    return {
        "mode": mode,
        "threshold": threshold,
        "invert": _boolean(source, "invert", False),
        "denoise": int(_number(source, "denoise", 12, 0, 5000)),
        "gap": float(_number(source, "gap", 5, 0, 50, integer=False)),
        "prune": float(_number(source, "prune", 6, 0, 100, integer=False)),
        "colors": int(_number(source, "colors", 5, 2, 16)),
    }


def _validate_rgb(rgb: Any) -> np.ndarray:
    arr = np.asarray(rgb)
    if arr.ndim != 3 or arr.shape[2] != 3 or arr.shape[0] == 0 or arr.shape[1] == 0:
        raise ValueError("空图或输入图像格式无效：需要 H×W×3 RGB 图像")
    if arr.dtype != np.uint8:
        raise ValueError("RGB 图像必须是 uint8 数组")
    height, width = arr.shape[:2]
    if height * width > _MAX_PIXELS:
        raise ValueError(
            "图像过大（%dx%d），单次最多处理 %d 万像素"
            % (width, height, _MAX_PIXELS // 10_000)
        )
    return np.ascontiguousarray(arr)


def _gray(rgb: np.ndarray) -> np.ndarray:
    return cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)


def _auto_threshold(gray: np.ndarray) -> int | None:
    low = int(gray.min())
    high = int(gray.max())
    if high - low <= 4:
        return None
    value, _ = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    value = int(min(max(round(float(value)), 1), 254))
    dark = gray <= value
    light = ~dark
    if dark.any() and light.any():
        separation = abs(float(gray[dark].mean()) - float(gray[light].mean()))
        if separation < 8.0:
            return None
    elif not dark.any() and not light.any():
        return None
    return value


def _foreground_mask(gray: np.ndarray, params: dict[str, Any]) -> np.ndarray:
    threshold = int(params["threshold"])
    if threshold <= 0:
        auto = _auto_threshold(gray)
        if auto is None:
            return np.zeros(gray.shape, dtype=np.uint8)
        threshold = auto
    if params["invert"]:
        return (gray > threshold).astype(np.uint8)
    return (gray <= threshold).astype(np.uint8)


def _remove_small_components(mask: np.ndarray, min_area: int) -> np.ndarray:
    if min_area <= 0 or not np.any(mask):
        return mask
    count, labels, stats, _ = cv2.connectedComponentsWithStats(mask, connectivity=8)
    if count <= 1:
        return np.zeros_like(mask)
    keep = stats[:, cv2.CC_STAT_AREA] >= min_area
    keep[0] = False
    if not np.any(keep):
        return np.zeros_like(mask)
    return keep[labels].astype(np.uint8)


# ---------------------------------------------------------------------------
# Polyline helpers


def _polyline_length(points: list[tuple[float, float]], closed: bool) -> float:
    if len(points) < 2:
        return 0.0
    total = 0.0
    for index in range(1, len(points)):
        dx = points[index][0] - points[index - 1][0]
        dy = points[index][1] - points[index - 1][1]
        total += math.hypot(dx, dy)
    if closed:
        dx = points[0][0] - points[-1][0]
        dy = points[0][1] - points[-1][1]
        total += math.hypot(dx, dy)
    return total


def _dedupe_consecutive(
    points: list[tuple[float, float]], tolerance: float = 1e-9
) -> list[tuple[float, float]]:
    if not points:
        return []
    result = [points[0]]
    for point in points[1:]:
        if math.hypot(point[0] - result[-1][0], point[1] - result[-1][1]) > tolerance:
            result.append(point)
    return result


def _is_collinear(
    a: tuple[float, float], b: tuple[float, float], c: tuple[float, float]
) -> bool:
    abx, aby = b[0] - a[0], b[1] - a[1]
    bcx, bcy = c[0] - b[0], c[1] - b[1]
    len_ab = math.hypot(abx, aby)
    len_bc = math.hypot(bcx, bcy)
    if len_ab <= 1e-12 or len_bc <= 1e-12:
        return True
    cross = abx * bcy - aby * bcx
    if abs(cross) > 1e-8 * len_ab * len_bc + 1e-10:
        return False
    return abx * bcx + aby * bcy > 0.0


def _remove_collinear(
    points: list[tuple[float, float]], closed: bool
) -> list[tuple[float, float]]:
    pts = list(points)
    if len(pts) < 3:
        return pts
    if not closed:
        out = [pts[0]]
        for index in range(1, len(pts) - 1):
            if not _is_collinear(out[-1], pts[index], pts[index + 1]):
                out.append(pts[index])
        out.append(pts[-1])
        return out

    # A closed loop can have collinear vertices near the arbitrary seam.
    # Repeating the pass also handles the new wrap-around neighbours.
    for _ in range(3):
        if len(pts) < 3:
            break
        kept: list[tuple[float, float]] = []
        size = len(pts)
        for index in range(size):
            prev_point = pts[index - 1]
            point = pts[index]
            next_point = pts[(index + 1) % size]
            if not _is_collinear(prev_point, point, next_point):
                kept.append(point)
        if len(kept) == len(pts):
            break
        if len(kept) < 3:
            break
        pts = kept
    return pts


# ---------------------------------------------------------------------------
# Centerline extraction: skeleton -> topological pixel graph -> repair


def _neighbor_count(skeleton: np.ndarray) -> np.ndarray:
    kernel = np.uint8([[1, 1, 1], [1, 0, 1], [1, 1, 1]])
    return cv2.filter2D(
        skeleton, cv2.CV_16S, kernel, borderType=cv2.BORDER_CONSTANT
    ).astype(np.int16)


def _clean_staircases(skeleton: np.ndarray, max_rounds: int = 8) -> np.ndarray:
    """Remove redundant elbow pixels in 2x2 windows of a one-pixel skeleton.

    A 3-of-4 pixel block has one elbow pixel joining two orthogonally adjacent
    neighbours which are already 8-connected diagonally.  Dropping such an
    elbow keeps connectivity, removes pixel staircase triangles and therefore
    prevents fake tiny branches and fake tiny loops on slanted strokes.
    Only a raster-order independent set is removed per round so two adjacent
    elbows are never removed simultaneously.
    """
    height, width = skeleton.shape
    if height < 2 or width < 2:
        return skeleton
    for _ in range(max_rounds):
        nbr = _neighbor_count(skeleton)
        block_sum = (
            skeleton[:-1, :-1].astype(np.uint8)
            + skeleton[:-1, 1:]
            + skeleton[1:, :-1]
            + skeleton[1:, 1:]
        )
        candidates = np.zeros(skeleton.shape, dtype=bool)
        for miss_y, miss_x in ((0, 0), (0, 1), (1, 0), (1, 1)):
            elbow_y, elbow_x = 1 - miss_y, 1 - miss_x
            missing = skeleton[miss_y : miss_y + height - 1, miss_x : miss_x + width - 1] == 0
            local = (block_sum == 3) & missing & (
                nbr[elbow_y : elbow_y + height - 1, elbow_x : elbow_x + width - 1] == 2
            )
            if np.any(local):
                yy, xx = np.nonzero(local)
                candidates[yy + elbow_y, xx + elbow_x] = True
        if not np.any(candidates):
            break

        cand_u8 = candidates.astype(np.uint8)
        blocked = np.zeros_like(candidates)
        # Preceding 8-neighbours in raster order make a maximal independent set.
        for dy, dx in ((-1, -1), (-1, 0), (-1, 1), (0, -1)):
            y0, y1 = max(0, dy), min(height, height + dy)
            x0, x1 = max(0, dx), min(width, width + dx)
            blocked[y0:y1, x0:x1] |= (
                cand_u8[y0 - dy : y1 - dy, x0 - dx : x1 - dx] > 0
            )
        selected = candidates & ~blocked
        if not np.any(selected):
            # A cycle of candidates can have every pixel blocked by an earlier
            # neighbour; build an independent set greedily in raster order.
            yy, xx = np.nonzero(candidates)
            selected = np.zeros_like(candidates)
            for y, x in zip(yy, xx):
                y0, y1 = max(0, y - 1), min(height, y + 2)
                x0, x1 = max(0, x - 1), min(width, x + 2)
                if not np.any(selected[y0:y1, x0:x1]):
                    selected[y, x] = True
        skeleton = skeleton.copy()
        skeleton[selected] = 0
    return skeleton


def _build_skeleton_graph(
    skeleton: np.ndarray,
) -> tuple[list[tuple[float, float]], list[dict[str, Any]]]:
    """Turn an 8-connected one-pixel skeleton into nodes and polyline edges."""
    height, width = skeleton.shape
    nbr = _neighbor_count(skeleton)
    ys_all, xs_all = np.nonzero(skeleton)
    if len(ys_all) > _MAX_SKELETON_PIXELS:
        raise ValueError(
            "线条骨架过于复杂（%d 个像素），超过安全上限，请提高降噪或简化图像"
            % len(ys_all)
        )

    # Junction pixels (degree >= 3) connected to each other form one node.
    junction_mask = ((skeleton > 0) & (nbr >= 3)).astype(np.uint8)
    count_j, jlabels, _, _ = cv2.connectedComponentsWithStats(
        junction_mask, connectivity=8
    )
    nodes: list[tuple[float, float]] = []
    pixel_node: dict[int, int] = {}
    if count_j > 1:
        jy, jx = np.nonzero(junction_mask)
        jlab = jlabels[jy, jx]
        sum_x = np.bincount(jlab, weights=jx, minlength=count_j)
        sum_y = np.bincount(jlab, weights=jy, minlength=count_j)
        counts = np.bincount(jlab, minlength=count_j)
        for label_id in range(1, count_j):
            nodes.append(
                (
                    float(sum_x[label_id] / counts[label_id]),
                    float(sum_y[label_id] / counts[label_id]),
                )
            )
        for y, x, label_id in zip(jy, jx, jlab):
            pixel_node[int(y) * width + int(x)] = int(label_id) - 1

    # Degree-1 pixels are endpoints.  Each keeps its exact pixel centre.
    ey, ex = np.nonzero((skeleton > 0) & (nbr == 1))
    for y, x in zip(ey, ex):
        node_id = len(nodes)
        nodes.append((float(x), float(y)))
        pixel_node[int(y) * width + int(x)] = node_id

    edges: list[dict[str, Any]] = []
    visited_chain: set[int] = set()
    visited_direct: set[tuple[int, int]] = set()

    def node_pixels() -> list[tuple[int, int, int]]:
        # Junction pixels first (in label order), then endpoints.
        result: list[tuple[int, int, int]] = []
        if count_j > 1:
            for y, x in zip(jy, jx):
                pixel_id = int(y) * width + int(x)
                result.append((int(y), int(x), pixel_node[pixel_id]))
        for y, x in zip(ey, ex):
            result.append((int(y), int(x), pixel_node[int(y) * width + int(x)]))
        return result

    for start_y, start_x, start_node in node_pixels():
        start_pixel = start_y * width + start_x
        for dy, dx in _NEIGHBOR_DIRS:
            ny, nx = start_y + dy, start_x + dx
            if ny < 0 or ny >= height or nx < 0 or nx >= width:
                continue
            if skeleton[ny, nx] == 0:
                continue
            next_pixel = ny * width + nx
            next_node = pixel_node.get(next_pixel)
            if next_node is not None:
                if next_node == start_node:
                    continue
                key = (
                    (start_pixel, next_pixel)
                    if start_pixel < next_pixel
                    else (next_pixel, start_pixel)
                )
                if key in visited_direct:
                    continue
                visited_direct.add(key)
                edges.append(
                    {
                        "u": start_node,
                        "v": next_node,
                        "mid": [],
                        "alive": True,
                        "kind": "trace",
                    }
                )
                continue
            if nbr[ny, nx] != 2 or next_pixel in visited_chain:
                continue

            mid: list[tuple[float, float]] = []
            prev_y, prev_x = start_y, start_x
            cur_y, cur_x = ny, nx
            end_node: int | None = None
            while True:
                cur_pixel = int(cur_y) * width + int(cur_x)
                visited_chain.add(cur_pixel)
                mid.append((float(cur_x), float(cur_y)))
                next_step: tuple[int, int] | None = None
                for ddy, ddx in _NEIGHBOR_DIRS:
                    ty, tx = cur_y + ddy, cur_x + ddx
                    if ty < 0 or ty >= height or tx < 0 or tx >= width:
                        continue
                    if ty == prev_y and tx == prev_x:
                        continue
                    if skeleton[ty, tx] != 0:
                        next_step = (ty, tx)
                        break
                if next_step is None:
                    break
                ty, tx = next_step
                next_pixel = ty * width + tx
                found_node = pixel_node.get(next_pixel)
                if found_node is not None:
                    end_node = found_node
                    break
                prev_y, prev_x = cur_y, cur_x
                cur_y, cur_x = ty, tx
            if end_node is not None:
                edges.append(
                    {
                        "u": start_node,
                        "v": end_node,
                        "mid": mid,
                        "alive": True,
                        "kind": "trace",
                    }
                )

    # Pure closed loops contain no degree-1 or degree>=3 pixel.  Attach each to
    # a synthetic single node so every loop is represented as a self-edge.
    deg2_y, deg2_x = np.nonzero((skeleton > 0) & (nbr == 2))
    for sy, sx in zip(deg2_y, deg2_x):
        start_pixel = int(sy) * width + int(sx)
        if start_pixel in visited_chain:
            continue
        node_id = len(nodes)
        nodes.append((float(sx), float(sy)))
        mid = []
        prev_pixel = -1
        cur_pixel = start_pixel
        while True:
            if cur_pixel in visited_chain:
                break
            visited_chain.add(cur_pixel)
            cy, cx = divmod(cur_pixel, width)
            next_pixel: int | None = None
            for dy, dx in _NEIGHBOR_DIRS:
                ty, tx = cy + dy, cx + dx
                if ty < 0 or ty >= height or tx < 0 or tx >= width:
                    continue
                if skeleton[ty, tx] == 0:
                    continue
                candidate = ty * width + tx
                if candidate == prev_pixel:
                    continue
                next_pixel = candidate
                break
            if next_pixel is None or next_pixel == start_pixel:
                break
            if next_pixel in visited_chain:
                break
            ny, nx = divmod(next_pixel, width)
            mid.append((float(nx), float(ny)))
            prev_pixel, cur_pixel = cur_pixel, next_pixel
        edges.append(
            {
                "u": node_id,
                "v": node_id,
                "mid": mid,
                "alive": True,
                "kind": "trace",
            }
        )
    return nodes, edges


def _edge_geometry(
    nodes: list[tuple[float, float]], edge: dict[str, Any]
) -> tuple[list[tuple[float, float]], bool]:
    u, v = edge["u"], edge["v"]
    mid = edge["mid"]
    if u == v:
        return [nodes[u]] + list(mid), True
    return [nodes[u]] + list(mid) + [nodes[v]], False


def _edge_length(nodes: list[tuple[float, float]], edge: dict[str, Any]) -> float:
    points, closed = _edge_geometry(nodes, edge)
    return _polyline_length(points, closed)


def _build_incidence(
    node_count: int, edges: list[dict[str, Any]]
) -> list[set[int]]:
    incidence: list[set[int]] = [set() for _ in range(node_count)]
    for edge_id, edge in enumerate(edges):
        if not edge["alive"]:
            continue
        incidence[edge["u"]].add(edge_id)
        incidence[edge["v"]].add(edge_id)
    return incidence


def _contract_degree_two(
    nodes: list[tuple[float, float]], edges: list[dict[str, Any]]
) -> None:
    """Dissolve degree-2 graph nodes and join their two incident edges."""
    incidence = _build_incidence(len(nodes), edges)

    def mergeable(node_id: int) -> bool:
        ids = incidence[node_id]
        if len(ids) != 2:
            return False
        first, second = tuple(ids)
        e1, e2 = edges[first], edges[second]
        return e1["u"] != e1["v"] and e2["u"] != e2["v"]

    queue: deque[int] = deque(
        node_id for node_id in range(len(nodes)) if mergeable(node_id)
    )

    def oriented(edge: dict[str, Any], start_node: int) -> list[tuple[float, float]]:
        if edge["u"] == start_node:
            return [nodes[edge["u"]]] + list(edge["mid"]) + [nodes[edge["v"]]]
        return [nodes[edge["v"]]] + list(reversed(edge["mid"])) + [nodes[edge["u"]]]

    while queue:
        node_id = queue.popleft()
        if not mergeable(node_id):
            continue
        first_id, second_id = tuple(incidence[node_id])
        e1, e2 = edges[first_id], edges[second_id]
        other1 = e1["v"] if e1["u"] == node_id else e1["u"]
        other2 = e2["v"] if e2["u"] == node_id else e2["u"]
        full = oriented(e1, other1) + oriented(e2, node_id)[1:]
        new_mid = full[1:-1]

        for edge_id in (first_id, second_id):
            old = edges[edge_id]
            old["alive"] = False
            incidence[old["u"]].discard(edge_id)
            incidence[old["v"]].discard(edge_id)
        incidence[node_id].discard(first_id)
        incidence[node_id].discard(second_id)

        new_edge = {
            "u": other1,
            "v": other2,
            "mid": new_mid,
            "alive": True,
            "kind": "trace",
        }
        new_id = len(edges)
        edges.append(new_edge)
        incidence[other1].add(new_id)
        if other2 != other1:
            incidence[other2].add(new_id)
        for affected in (other1, other2):
            if mergeable(affected):
                queue.append(affected)


def _remove_short_spurs(
    nodes: list[tuple[float, float]], edges: list[dict[str, Any]], prune: float
) -> int:
    if prune <= 0:
        return 0
    incidence = _build_incidence(len(nodes), edges)
    removed = 0
    for edge_ids in incidence:
        if len(edge_ids) != 1:
            continue
        edge_id = next(iter(edge_ids))
        edge = edges[edge_id]
        if not edge["alive"] or edge["u"] == edge["v"]:
            continue
        if _edge_length(nodes, edge) < prune - 1e-9:
            edge["alive"] = False
            removed += 1
    return removed


def _remove_tiny_loops(
    nodes: list[tuple[float, float]], edges: list[dict[str, Any]]
) -> int:
    removed = 0
    for edge in edges:
        if not edge["alive"] or edge["u"] != edge["v"]:
            continue
        if len(edge["mid"]) <= 2 and _edge_length(nodes, edge) < 3.0 - 1e-9:
            edge["alive"] = False
            removed += 1
    return removed


def _clean_graph(
    nodes: list[tuple[float, float]], edges: list[dict[str, Any]], prune: float
) -> None:
    for _ in range(32):
        removed_spurs = _remove_short_spurs(nodes, edges, prune)
        _contract_degree_two(nodes, edges)
        removed_loops = _remove_tiny_loops(nodes, edges)
        if removed_loops:
            _contract_degree_two(nodes, edges)
        if removed_spurs == 0 and removed_loops == 0:
            break


def _endpoint_tangent(
    points: list[tuple[float, float]], window: float = 8.0, skip: float = 0.0
) -> tuple[float, float] | None:
    """Outward unit tangent at points[-1], estimated from a local tail.

    ``skip`` starts the fit a little farther back from the endpoint.  Thick
    butt caps often leave a short, nearly perpendicular hook at the thinned
    endpoint; fitting only the two or three pixels nearest the tip would
    mistake that end-cap burr for the direction of the stroke.
    """
    if len(points) < 2:
        return None
    cumulative: list[float] = []
    travelled = 0.0
    for index in range(len(points) - 2, -1, -1):
        near = points[index + 1]
        far = points[index]
        travelled += math.hypot(far[0] - near[0], far[1] - near[1])
        cumulative.append(travelled)
        if travelled >= skip + window:
            break
    tail = [
        points[-1 - offset]
        for offset, distance_from_end in enumerate([0.0] + cumulative)
        if skip <= distance_from_end <= skip + window
    ]
    if len(tail) < 2:
        if skip > 0.0:
            return _endpoint_tangent(points, window)
        return None
    arr = np.asarray(tail[::-1], dtype=np.float64)
    dispersion = arr[-1] - arr[0]
    if math.hypot(float(dispersion[0]), float(dispersion[1])) < 0.5:
        if skip > 0.0:
            return _endpoint_tangent(points, window)
        return None
    mean = arr.mean(axis=0)
    centered = arr - mean
    cxx = float(np.dot(centered[:, 0], centered[:, 0]))
    cyy = float(np.dot(centered[:, 1], centered[:, 1]))
    cxy = float(np.dot(centered[:, 0], centered[:, 1]))
    if cxx + cyy <= 1e-12:
        return None
    theta = 0.5 * math.atan2(2.0 * cxy, cxx - cyy)
    tx, ty = math.cos(theta), math.sin(theta)
    last_vec = arr[-1] - mean
    if tx * float(last_vec[0]) + ty * float(last_vec[1]) < 0.0:
        tx, ty = -tx, -ty
    norm = math.hypot(tx, ty)
    if norm <= 1e-12:
        return None
    return tx / norm, ty / norm


def _background_run_lengths(
    mask: np.ndarray,
    ax: float,
    ay: float,
    bx: float,
    by: float,
    step: float = 0.25,
) -> list[float]:
    """Measure contiguous background runs actually crossed by segment a-b.

    Midpoint sampling avoids counting a boundary sample twice.  A quarter
    pixel step is fine enough to keep a straight air gap of N pixels at N
    while still following a slanted chord where it genuinely travels farther
    through the background than its horizontal width.
    """
    distance = math.hypot(bx - ax, by - ay)
    if distance <= 1e-9:
        return []
    steps = max(1, int(math.ceil(distance / step)))
    height, width = mask.shape
    runs: list[float] = []
    run_start: int | None = None
    for sample in range(steps):
        t = (sample + 0.5) / steps
        x = int(math.floor(ax + (bx - ax) * t + 0.5))
        y = int(math.floor(ay + (by - ay) * t + 0.5))
        is_background = (
            x < 0 or x >= width or y < 0 or y >= height or not bool(mask[y, x])
        )
        if is_background and run_start is None:
            run_start = sample
        elif not is_background and run_start is not None:
            runs.append((sample - run_start) * distance / steps)
            run_start = None
    if run_start is not None:
        runs.append((steps - run_start) * distance / steps)
    return runs


def _bridge_gaps(
    nodes: list[tuple[float, float]],
    edges: list[dict[str, Any]],
    mask: np.ndarray,
    gap: float,
) -> int:
    """Bridge short broken strokes using position, tangent and stroke radius.

    Skeleton endpoints of butt-capped thick strokes sit roughly half a stroke
    width inside the ink boundary (distance transform gives this radius).  The
    search radius therefore includes both endpoint radii; connection direction
    must still align with both outward tangents, which rejects nearby parallel
    rails whose offset is lateral rather than along the stroke direction.
    """
    if gap <= 0.0:
        return 0
    incidence = _build_incidence(len(nodes), edges)
    endpoints = [node_id for node_id, ids in enumerate(incidence) if len(ids) == 1]
    if len(endpoints) < 2:
        return 0
    distance_map = cv2.distanceTransform(mask, cv2.DIST_L2, 5)
    height, width = mask.shape
    radius_limit = max(32.0, 6.0 * gap)
    infos: list[dict[str, Any]] = []

    for node_id in endpoints:
        edge_id = next(iter(incidence[node_id]))
        edge = edges[edge_id]
        if not edge["alive"] or edge["u"] == edge["v"]:
            continue
        points, _ = _edge_geometry(nodes, edge)
        # _edge_geometry starts at edge["u"], so reverse when the endpoint
        # node is the starting node in order to put it at points[-1].
        if edge["u"] == node_id:
            points = list(reversed(points))
        if _polyline_length(points, False) < 1.5:
            continue
        px, py = nodes[node_id]
        sample_x = min(max(int(round(px)), 0), width - 1)
        sample_y = min(max(int(round(py)), 0), height - 1)
        radius = max(0.0, float(distance_map[sample_y, sample_x]) - 0.5)
        radius = min(radius, radius_limit)
        # The pixel directly at the thinned tip sits on the cap's outer ridge,
        # so its distance value is not the stroke radius.  Look a little way
        # back along the edge for the local half-width, then fit the direction
        # beyond the cap hook rather than at the tip itself.
        local_radius = radius
        travelled = 0.0
        near = points[-1]
        for far in reversed(points[:-1]):
            travelled += math.hypot(far[0] - near[0], far[1] - near[1])
            if travelled > radius_limit:
                break
            sx = min(max(int(round(far[0])), 0), width - 1)
            sy = min(max(int(round(far[1])), 0), height - 1)
            local_radius = max(
                local_radius, float(distance_map[sy, sx]) - 0.5
            )
            near = far
        local_radius = min(max(radius, local_radius), radius_limit)
        tangent = _endpoint_tangent(
            points,
            # Keep this fit local: on a tight arc a window that grows with
            # the whole stroke half-width rotates into the already-curving
            # part of the stroke (w=49 here), while 16 px is enough to step
            # past the short cap hook on the thickest test strokes.
            window=max(16.0, min(1.2 * local_radius, 20.0)),
            skip=min(0.8 * local_radius, 16.0),
        )
        if tangent is None:
            continue
        infos.append(
            {
                "node": node_id,
                "edge": edge_id,
                "pos": (px, py),
                "tan": tangent,
                "radius": radius,
                "local_radius": local_radius,
            }
        )
    if len(infos) < 2:
        return 0

    cell_size = max(16.0, gap + 2.0 * radius_limit + 1.0)
    grid: dict[tuple[int, int], list[int]] = {}
    for info_id, info in enumerate(infos):
        cx = int(math.floor(info["pos"][0] / cell_size))
        cy = int(math.floor(info["pos"][1] / cell_size))
        grid.setdefault((cx, cy), []).append(info_id)

    candidates: list[tuple[float, float, int, int]] = []
    for i, first in enumerate(infos):
        ax, ay = first["pos"]
        t1x, t1y = first["tan"]
        cell_x = int(math.floor(ax / cell_size))
        cell_y = int(math.floor(ay / cell_size))
        for dy_cell in (-1, 0, 1):
            for dx_cell in (-1, 0, 1):
                for j in grid.get((cell_x + dx_cell, cell_y + dy_cell), ()):
                    if j <= i:
                        continue
                    second = infos[j]
                    bx, by = second["pos"]
                    delta_x, delta_y = bx - ax, by - ay
                    distance = math.hypot(delta_x, delta_y)
                    if distance <= 1e-6:
                        continue
                    # Thinning can pull both tips a long way back from a
                    # convex cut, so endpoint separation is only a generous
                    # search bound.  The accepted distance is the background
                    # actually crossed by the connecting segment, measured
                    # below, not the skeleton-to-skeleton span.
                    reach = gap + 2.0 * (first["radius"] + second["radius"]) + 1.0
                    if distance > reach + 0.25:
                        continue
                    ux, uy = delta_x / distance, delta_y / distance
                    cos_a = t1x * ux + t1y * uy
                    t2x, t2y = second["tan"]
                    cos_b = -(t2x * ux + t2y * uy)
                    # A slightly farther local direction can differ from the
                    # chord by the thickness-induced inset (about 30 degrees
                    # on the thickest test arcs), while parallel rails, side
                    # neighbours and broken right angles remain well outside
                    # this cone.
                    if cos_a < 0.82 or cos_b < 0.82:
                        continue
                    opposite = t1x * t2x + t1y * t2y
                    if opposite > -0.80:
                        continue
                    lateral_a = abs(t1x * delta_y - t1y * delta_x)
                    lateral_b = abs(t2x * delta_y - t2y * delta_x)
                    lateral = max(lateral_a, lateral_b)
                    # A stroke's centerline may drift sideways by at most its
                    # own half-width when it continues across a cut.  Do not
                    # scale this allowance with the chord: a large gap budget
                    # must not make two staggered parallel rails (whose
                    # tangents are antiparallel) look collinear.
                    lateral_bound = max(
                        2.0,
                        max(first["radius"], second["radius"]) + 1.0,
                    )
                    if lateral > lateral_bound:
                        continue
                    background_runs = _background_run_lengths(
                        mask, ax, ay, bx, by
                    )
                    if len(background_runs) != 1:
                        continue
                    background = background_runs[0]
                    if background > gap + 1e-6:
                        continue
                    score = (
                        background / max(1.0, gap)
                        + 3.0 * ((1.0 - cos_a) + (1.0 - cos_b))
                        + 1.5 * (1.0 + opposite)
                        + 0.5 * lateral / max(1.0, distance)
                    )
                    candidates.append((score, distance, i, j))
                    if len(candidates) > _MAX_BRIDGE_PAIRS:
                        raise ValueError("断线候选对过多，请降低降噪或简化图像后再试")

    if not candidates:
        return 0
    candidates.sort()
    used = [False] * len(infos)
    added = 0
    for _score, _distance, i, j in candidates:
        if used[i] or used[j]:
            continue
        used[i] = used[j] = True
        first, second = infos[i], infos[j]
        ax, ay = first["pos"]
        bx, by = second["pos"]
        distance = math.hypot(bx - ax, by - ay)
        steps = max(1, int(math.ceil(distance)))
        mid = [
            (ax + (bx - ax) * k / steps, ay + (by - ay) * k / steps)
            for k in range(1, steps)
        ]
        edges.append(
            {
                "u": first["node"],
                "v": second["node"],
                "mid": mid,
                "alive": True,
                "kind": "bridge",
            }
        )
        added += 1
    if added:
        _contract_degree_two(nodes, edges)
    return added


def _raw_from_edges(
    nodes: list[tuple[float, float]],
    edges: list[dict[str, Any]],
    layer: str,
    color: str,
) -> list[dict[str, Any]]:
    paths: list[dict[str, Any]] = []
    for edge in edges:
        if not edge["alive"]:
            continue
        points, closed = _edge_geometry(nodes, edge)
        points = _dedupe_consecutive(points)
        if closed:
            points = _remove_collinear(points, closed=True)
            if len(points) < 3:
                continue
        else:
            points = _remove_collinear(points, closed=False)
            if len(points) < 2:
                continue
        paths.append(
            {
                "points": [[float(x), float(y)] for x, y in points],
                "closed": bool(closed),
                "layer": layer,
                "color": color,
            }
        )
        if len(paths) > _MAX_RAW_PATHS:
            raise ValueError("提取出的路径数量超过安全上限，请提高降噪或简化图像")
    return paths


def _trace_centerline(
    gray: np.ndarray, params: dict[str, Any]
) -> tuple[list[dict[str, Any]], list[str]]:
    if not hasattr(cv2, "ximgproc") or not hasattr(cv2.ximgproc, "thinning"):
        raise RuntimeError("当前 OpenCV 缺少 ximgproc.thinning，无法提取中心线")
    mask = _foreground_mask(gray, params)
    mask = _remove_small_components(mask, int(params["denoise"]))
    if not np.any(mask):
        return [], ["未检测到有效的线条前景"]

    thinned = cv2.ximgproc.thinning(mask * 255, thinningType=cv2.ximgproc.THINNING_ZHANGSUEN)
    skeleton = (thinned > 0).astype(np.uint8)
    skeleton = _clean_staircases(skeleton)
    nodes, edges = _build_skeleton_graph(skeleton)
    _clean_graph(nodes, edges, float(params["prune"]))
    _bridge_gaps(nodes, edges, mask, float(params["gap"]))
    # A small loop can only be created by a very short component; the loop
    # cleanup already ran, and gap bridging only turns open chains into proper
    # closed loops, so no second loop deletion is performed here.
    paths = _raw_from_edges(nodes, edges, _CUT_LAYER, _CUT_COLOR)
    if not paths:
        return [], ["未检测到可输出的线条骨架"]
    return paths, []


# ---------------------------------------------------------------------------
# Outline extraction: all foreground contours with holes, no duplicates


def _trace_outline(
    gray: np.ndarray, params: dict[str, Any]
) -> tuple[list[dict[str, Any]], list[str]]:
    mask = _foreground_mask(gray, params)
    denoise = int(params["denoise"])
    mask = _remove_small_components(mask, denoise)
    if not np.any(mask):
        return [], ["未检测到有效的轮廓前景"]
    # findContours can spend tens of seconds tracing an adversarial
    # checkerboard with millions of unit edges.  A boundary-transition count
    # is a cheap upper-bound proxy for contour perimeter, so reject it first.
    boundary_steps = int(np.count_nonzero(mask[:, :-1] != mask[:, 1:])) + int(
        np.count_nonzero(mask[:-1, :] != mask[1:, :])
    )
    if boundary_steps > _MAX_CONTOUR_EDGES:
        raise ValueError("闭合轮廓边界过于复杂，超过安全上限，请提高降噪或简化图像")
    contours, hierarchy = cv2.findContours(mask, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_NONE)
    if len(contours) > _MAX_CONTOURS:
        raise ValueError("闭合轮廓数量过多，超过安全上限，请提高降噪或简化图像")
    total_points = sum(len(contour) for contour in contours)
    if total_points > _MAX_CONTOUR_POINTS:
        raise ValueError("闭合轮廓点数过多，超过安全上限，请提高降噪或简化图像")
    if hierarchy is None:
        return [], ["未检测到有效的轮廓前景"]

    # The contour traced around a hole lies on the surrounding foreground
    # pixels, so its contourArea includes a one-pixel halo on every side.
    # denoise is specified in actual connected-component pixels, therefore
    # measure each hole from the background labels instead.
    hole_areas: dict[int, int] = {}
    has_holes = any(int(h[3]) != -1 for h in hierarchy[0])
    if denoise > 0 and has_holes:
        _, background_labels, background_stats, _ = cv2.connectedComponentsWithStats(
            (mask == 0).astype(np.uint8), connectivity=4
        )
        for index, contour in enumerate(contours):
            if hierarchy[0][index][3] == -1:
                continue
            x, y, w, h = cv2.boundingRect(contour)
            patch = background_labels[y : y + h, x : x + w]
            labels_inside = patch[patch > 0]
            if labels_inside.size:
                ids, counts = np.unique(labels_inside, return_counts=True)
                hole_id = int(ids[int(np.argmax(counts))])
                hole_areas[index] = int(background_stats[hole_id, cv2.CC_STAT_AREA])

    paths: list[dict[str, Any]] = []
    for index, contour in enumerate(contours):
        if len(contour) < 3:
            continue
        is_hole = hierarchy[0][index][3] != -1
        if is_hole and denoise > 0:
            hole_area = hole_areas.get(
                index, int(abs(float(cv2.contourArea(contour))))
            )
            if hole_area < denoise:
                continue
        points = [(float(x), float(y)) for x, y in contour[:, 0, :]]
        points = _dedupe_consecutive(points)
        points = _remove_collinear(points, closed=True)
        if len(points) < 3:
            continue
        paths.append(
            {
                "points": [[float(x), float(y)] for x, y in points],
                "closed": True,
                "layer": _CUT_LAYER,
                "color": _CUT_COLOR,
            }
        )
        if len(paths) > _MAX_RAW_PATHS:
            raise ValueError("提取出的路径数量超过安全上限，请提高降噪或简化图像")
    if not paths:
        return [], ["未检测到可输出的闭合轮廓"]
    return paths, []


# ---------------------------------------------------------------------------
# Color extraction: quantize flat regions, infer background, unique boundaries


def _flat_color_sample(
    lab: np.ndarray, rgb: np.ndarray, limit: int = 30_000
) -> np.ndarray:
    """Indices of pixels away from anti-aliased/coloured edges."""
    height, width = lab.shape[:2]
    edge = np.zeros((height, width), dtype=np.uint8)
    for channel in range(3):
        gx = cv2.Sobel(lab[:, :, channel], cv2.CV_16S, 1, 0, ksize=3)
        gy = cv2.Sobel(lab[:, :, channel], cv2.CV_16S, 0, 1, ksize=3)
        magnitude = np.abs(gx).astype(np.int32) + np.abs(gy).astype(np.int32)
        edge |= (magnitude > 40).astype(np.uint8)
    edge = cv2.dilate(edge, np.ones((3, 3), np.uint8), iterations=2)
    flat_indices = np.flatnonzero(edge == 0)
    total = height * width
    if flat_indices.size < 64 or flat_indices.size < total // 1000:
        # Thin or heavily textured artwork: fall back to the calmest half.
        gray_grad = np.zeros((height, width), dtype=np.int32)
        for channel in range(3):
            gx = cv2.Sobel(lab[:, :, channel], cv2.CV_16S, 1, 0, ksize=3)
            gy = cv2.Sobel(lab[:, :, channel], cv2.CV_16S, 0, 1, ksize=3)
            gray_grad += np.abs(gx).astype(np.int32) + np.abs(gy).astype(np.int32)
        cutoff = np.percentile(gray_grad, 50.0)
        flat_indices = np.flatnonzero(gray_grad <= cutoff)
    if flat_indices.size > limit:
        picks = np.linspace(0, flat_indices.size - 1, limit).astype(np.int64)
        flat_indices = flat_indices[picks]
    return flat_indices


def _kmeans_lab(sample: np.ndarray, k: int) -> np.ndarray:
    sample = sample.astype(np.float32, copy=False)
    count = len(sample)
    if k <= 1 or count <= 1:
        return sample[:1].copy()
    rng = np.random.default_rng(0)
    median = np.median(sample, axis=0)
    first = int(np.argmin(((sample - median) ** 2).sum(axis=1)))
    centers = [sample[first].copy()]
    min_dist2 = ((sample - centers[0]) ** 2).sum(axis=1)
    for _ in range(1, k):
        total = float(min_dist2.sum())
        if total <= 1e-9:
            centers.append(sample[int(rng.integers(0, count))].copy())
            continue
        probabilities = min_dist2 / total
        index = int(rng.choice(count, p=probabilities))
        centers.append(sample[index].copy())
        new_dist2 = ((sample - centers[-1]) ** 2).sum(axis=1)
        min_dist2 = np.minimum(min_dist2, new_dist2)
    center_array = np.asarray(centers, dtype=np.float32)

    labels = np.zeros(count, dtype=np.int64)
    for _ in range(30):
        dist2 = ((sample[:, None, :] - center_array[None, :, :]) ** 2).sum(axis=2)
        labels = dist2.argmin(axis=1)
        updated = center_array.copy()
        for cluster in range(k):
            members = labels == cluster
            if np.any(members):
                updated[cluster] = sample[members].mean(axis=0)
        shift = float(np.sqrt(((updated - center_array) ** 2).sum(axis=1)).max())
        center_array = updated
        if shift < 0.05:
            break

    counts = np.bincount(labels, minlength=k).astype(np.float64)
    active = [[float(center_array[i][0]), float(center_array[i][1]), float(center_array[i][2]), float(counts[i])] for i in range(k) if counts[i] > 0]
    # Merge near-identical centres (texture/anti-alias remnants, duplicate
    # clusters when the requested palette is larger than the flat palette).
    while len(active) > 1:
        best_pair: tuple[int, int] | None = None
        best_distance = 5.0
        for a in range(len(active)):
            for b in range(a + 1, len(active)):
                distance = math.sqrt(
                    (active[a][0] - active[b][0]) ** 2
                    + (active[a][1] - active[b][1]) ** 2
                    + (active[a][2] - active[b][2]) ** 2
                )
                if distance < best_distance:
                    best_distance = distance
                    best_pair = (a, b)
        if best_pair is None:
            break
        a, b = best_pair
        weight_a, weight_b = active[a][3], active[b][3]
        total_weight = max(weight_a + weight_b, 1.0)
        merged = [
            (active[a][i] * weight_a + active[b][i] * weight_b) / total_weight
            for i in range(3)
        ] + [weight_a + weight_b]
        active[a] = merged
        active.pop(b)
    return np.asarray([row[:3] for row in active], dtype=np.float32)


def _assign_colors(lab: np.ndarray, centers: np.ndarray) -> np.ndarray:
    """Assign every pixel to its nearest Lab centre in bounded-memory chunks."""
    height, width = lab.shape[:2]
    flat = lab.reshape(-1, 3)
    total = flat.shape[0]
    result = np.empty(total, dtype=np.int32)
    centers = centers.astype(np.float32)
    center_norm = (centers * centers).sum(axis=1)
    chunk = 250_000
    for start in range(0, total, chunk):
        end = min(total, start + chunk)
        block = flat[start:end].astype(np.float32)
        block_norm = (block * block).sum(axis=1)[:, None]
        distances = block_norm - 2.0 * (block @ centers.T) + center_norm[None, :]
        result[start:end] = distances.argmin(axis=1)
    return result.reshape(height, width)


def _fill_small_regions(
    labels: np.ndarray, bg_label: int, min_area: int
) -> np.ndarray:
    """Keep substantial components plus border-connected background, then
    fill removed fragments from the nearest valid regional component."""
    height, width = labels.shape
    valid = np.zeros((height, width), dtype=bool)
    for label_id in range(int(labels.max()) + 1):
        region = labels == label_id
        if not np.any(region):
            continue
        count, components, stats, _ = cv2.connectedComponentsWithStats(
            region.astype(np.uint8), connectivity=4
        )
        if count <= 1:
            continue
        keep = np.zeros(count, dtype=bool)
        for component_id in range(1, count):
            area = int(stats[component_id, cv2.CC_STAT_AREA])
            x = int(stats[component_id, cv2.CC_STAT_LEFT])
            y = int(stats[component_id, cv2.CC_STAT_TOP])
            w = int(stats[component_id, cv2.CC_STAT_WIDTH])
            h = int(stats[component_id, cv2.CC_STAT_HEIGHT])
            touches_border = x == 0 or y == 0 or x + w == width or y + h == height
            if label_id == bg_label and touches_border:
                keep[component_id] = True
            elif min_area <= 0 or area >= min_area:
                keep[component_id] = True
        valid |= keep[components]
    if np.all(valid):
        return labels.copy()

    if not np.any(valid):
        return labels.copy()

    # DIST_LABEL_PIXEL assigns a unique id to every valid pixel, including
    # adjacent pixels of different colour labels.  That is essential here:
    # an ids-by-connected-component mapping would merge touching colours and
    # overwrite the whole image with whichever label was scattered last.
    _, nearest = cv2.distanceTransformWithLabels(
        (~valid).astype(np.uint8),
        cv2.DIST_L2,
        3,
        labelType=cv2.DIST_LABEL_PIXEL,
    )
    pixel_label = np.zeros(int(nearest.max()) + 1, dtype=np.int32)
    pixel_label[nearest[valid]] = labels[valid]
    return pixel_label[nearest]


def _color_boundaries(
    region: np.ndarray,
    bg_label: int,
    total_labels: int,
    layer_map: dict[int, str],
    layer_colors: dict[int, str],
    enclosed_bg_label: int | None = None,
) -> list[dict[str, Any]]:
    """Trace every boundary edge of the region partition exactly once.

    Boundaries live on the integer grid of pixel corners.  Each unit edge has
    exactly one unordered pair of adjacent region labels.  Trails follow a
    fixed label pair and choose the straightest continuation at corners, so
    two adjacent colour blocks share one geometric polyline instead of each
    emitting its own copy.
    """
    height, width = region.shape
    diff_h = region[:, :-1] != region[:, 1:]
    diff_v = region[:-1, :] != region[1:, :]
    top = np.flatnonzero(region[0, :] != bg_label)
    bottom = np.flatnonzero(region[-1, :] != bg_label)
    left = np.flatnonzero(region[:, 0] != bg_label)
    right = np.flatnonzero(region[:, -1] != bg_label)
    edge_count = (
        int(np.count_nonzero(diff_h))
        + int(np.count_nonzero(diff_v))
        + len(top)
        + len(bottom)
        + len(left)
        + len(right)
    )
    if edge_count == 0:
        return []
    if edge_count > _MAX_COLOR_EDGES:
        raise ValueError("彩色区域边界过于复杂，超过安全上限，请提高降噪或减少颜色")

    u_parts: list[np.ndarray] = []
    v_parts: list[np.ndarray] = []
    key_parts: list[np.ndarray] = []
    dir_parts: list[np.ndarray] = []
    stride = width + 1

    ys, xs = np.nonzero(diff_h)
    if len(ys):
        u_parts.append((ys * stride + xs + 1).astype(np.int32))
        v_parts.append(((ys + 1) * stride + xs + 1).astype(np.int32))
        a = region[ys, xs].astype(np.int64)
        b = region[ys, xs + 1].astype(np.int64)
        key_parts.append((np.minimum(a, b) * total_labels + np.maximum(a, b)).astype(np.int32))
        dir_parts.append(np.full(len(ys), 1, dtype=np.int8))

    ys, xs = np.nonzero(diff_v)
    if len(ys):
        u_parts.append(((ys + 1) * stride + xs).astype(np.int32))
        v_parts.append(((ys + 1) * stride + xs + 1).astype(np.int32))
        a = region[ys, xs].astype(np.int64)
        b = region[ys + 1, xs].astype(np.int64)
        key_parts.append((np.minimum(a, b) * total_labels + np.maximum(a, b)).astype(np.int32))
        dir_parts.append(np.zeros(len(ys), dtype=np.int8))

    # The outside of the image is treated as background; foreground colour
    # blocks touching the frame are closed along the frame edge.
    if len(top):
        u_parts.append(top.astype(np.int32))
        v_parts.append((top + 1).astype(np.int32))
        key_parts.append(((np.full(len(top), bg_label, dtype=np.int64) * total_labels + region[0, top].astype(np.int64))).astype(np.int32))
        dir_parts.append(np.zeros(len(top), dtype=np.int8))
    if len(bottom):
        base = height * stride
        u_parts.append((base + bottom).astype(np.int32))
        v_parts.append((base + bottom + 1).astype(np.int32))
        key_parts.append(((np.full(len(bottom), bg_label, dtype=np.int64) * total_labels + region[-1, bottom].astype(np.int64))).astype(np.int32))
        dir_parts.append(np.zeros(len(bottom), dtype=np.int8))
    if len(left):
        u_parts.append((left * stride).astype(np.int32))
        v_parts.append(((left + 1) * stride).astype(np.int32))
        key_parts.append(((np.full(len(left), bg_label, dtype=np.int64) * total_labels + region[left, 0].astype(np.int64))).astype(np.int32))
        dir_parts.append(np.full(len(left), 1, dtype=np.int8))
    if len(right):
        u_parts.append((right * stride + width).astype(np.int32))
        v_parts.append(((right + 1) * stride + width).astype(np.int32))
        key_parts.append(((np.full(len(right), bg_label, dtype=np.int64) * total_labels + region[right, -1].astype(np.int64))).astype(np.int32))
        dir_parts.append(np.full(len(right), 1, dtype=np.int8))

    u_arr = np.concatenate(u_parts)
    v_arr = np.concatenate(v_parts)
    key_arr = np.concatenate(key_parts)
    dir_arr = np.concatenate(dir_parts)
    edges_total = len(u_arr)
    u_list = u_arr.tolist()
    v_list = v_arr.tolist()
    key_list = key_arr.tolist()
    dir_list = dir_arr.tolist()

    adjacency: dict[int, list[int]] = {}
    for edge_id in range(edges_total):
        first = u_list[edge_id]
        second = v_list[edge_id]
        adjacency.setdefault(first, []).append(edge_id)
        adjacency.setdefault(second, []).append(edge_id)

    visited = bytearray(edges_total)
    starts: list[tuple[int, int]] = []
    for vertex, edge_ids in adjacency.items():
        if len(edge_ids) == 1:
            starts.append((vertex, key_list[edge_ids[0]]))
            continue
        by_key: dict[int, list[int]] = {}
        for edge_id in edge_ids:
            by_key.setdefault(key_list[edge_id], []).append(edge_id)
        for pair_key, ids in by_key.items():
            if len(ids) % 2 == 1:
                starts.append((vertex, pair_key))

    def run_trail(start_vertex: int, first_edge: int) -> tuple[list[int], bool]:
        pair_key = key_list[first_edge]
        path = [start_vertex]
        visited[first_edge] = 1
        if u_list[first_edge] == start_vertex:
            current = v_list[first_edge]
            travel_dir = dir_list[first_edge]
        else:
            current = u_list[first_edge]
            travel_dir = (dir_list[first_edge] + 2) & 3
        path.append(current)
        while True:
            candidates: list[tuple[int, int, int]] = []
            for edge_id in adjacency[current]:
                if visited[edge_id] or key_list[edge_id] != pair_key:
                    continue
                if u_list[edge_id] == current:
                    outgoing_dir = dir_list[edge_id]
                    other = v_list[edge_id]
                else:
                    outgoing_dir = (dir_list[edge_id] + 2) & 3
                    other = u_list[edge_id]
                candidates.append((edge_id, outgoing_dir, other))
            if not candidates:
                break
            chosen: tuple[int, int, int] | None = None
            for preferred in (
                travel_dir,
                (travel_dir + 1) & 3,
                (travel_dir + 3) & 3,
                (travel_dir + 2) & 3,
            ):
                for candidate in candidates:
                    if candidate[1] == preferred:
                        chosen = candidate
                        break
                if chosen is not None:
                    break
            if chosen is None:
                break
            edge_id, outgoing_dir, other = chosen
            visited[edge_id] = 1
            path.append(other)
            current = other
            travel_dir = outgoing_dir
        closed = current == start_vertex and len(path) >= 4
        if closed:
            path.pop()
        return path, closed

    paths: list[dict[str, Any]] = []

    def emit(start_vertex: int, first_edge: int) -> None:
        vertices, closed = run_trail(start_vertex, first_edge)
        if len(vertices) < (3 if closed else 2):
            return
        points: list[tuple[float, float]] = []
        for vertex in vertices:
            y, x = divmod(vertex, stride)
            points.append((float(x), float(y)))
        points = _dedupe_consecutive(points)
        points = _remove_collinear(points, closed=closed)
        if len(points) < (3 if closed else 2):
            return
        pair_key = key_list[first_edge]
        first_label = pair_key // total_labels
        second_label = pair_key % total_labels
        if first_label == bg_label:
            owner = second_label
        elif second_label == bg_label:
            owner = first_label
        elif enclosed_bg_label is not None and first_label == enclosed_bg_label:
            # An enclosed background-coloured hole is a hole in its coloured
            # container, not a white/dark paint layer of its own.
            owner = second_label
        elif enclosed_bg_label is not None and second_label == enclosed_bg_label:
            owner = first_label
        else:
            owner = min(first_label, second_label)
            if closed and len(vertices) >= 3:
                # A closed interface between two foreground colours surrounds
                # its inner region.  Give that loop to the inner colour (not
                # to whichever k-means label happens to be smaller), so nested
                # islands keep their paint layer for both label orders.
                area2 = 0
                for index, vertex in enumerate(vertices):
                    y0, x0 = divmod(vertex, stride)
                    y1, x1 = divmod(vertices[(index + 1) % len(vertices)], stride)
                    area2 += x0 * y1 - x1 * y0
                if area2 != 0:
                    y0, x0 = divmod(vertices[0], stride)
                    y1, x1 = divmod(vertices[1], stride)
                    dx, dy = x1 - x0, y1 - y0
                    sign = 1 if area2 > 0 else -1
                    # Image y grows down: positive shoelace area is clockwise,
                    # so the interior lies on the right of the travel direction.
                    nx, ny = sign * (-dy), sign * dx
                    interior: int | None = None
                    if ny == 1 and 0 <= y0 < height and 0 <= x0 < width:
                        interior = int(region[y0, x0])
                    elif ny == -1 and 0 <= y0 - 1 < height and 0 <= x0 < width:
                        interior = int(region[y0 - 1, x0])
                    elif nx == 1 and 0 <= y0 < height and 0 <= x0 < width:
                        interior = int(region[y0, x0])
                    elif nx == -1 and 0 <= y0 < height and 0 <= x0 - 1 < width:
                        interior = int(region[y0, x0 - 1])
                    if interior in (first_label, second_label):
                        owner = interior
        layer = layer_map.get(owner)
        if layer is None:
            return
        paths.append(
            {
                "points": [[x, y] for x, y in points],
                "closed": bool(closed),
                "layer": layer,
                "color": layer_colors[owner],
            }
        )
        if len(paths) > _MAX_RAW_PATHS:
            raise ValueError("彩色边界路径数量超过安全上限，请提高降噪或减少颜色")

    for vertex, pair_key in starts:
        for edge_id in adjacency[vertex]:
            if not visited[edge_id] and key_list[edge_id] == pair_key:
                emit(vertex, edge_id)
                break
    for edge_id in range(edges_total):
        if visited[edge_id]:
            continue
        emit(u_list[edge_id], edge_id)
    return paths


def _trace_color(
    rgb: np.ndarray, params: dict[str, Any]
) -> tuple[list[dict[str, Any]], list[str]]:
    lab = cv2.cvtColor(rgb, cv2.COLOR_RGB2LAB)
    sample_indices = _flat_color_sample(lab, rgb)
    flat_rgb = rgb.reshape(-1, 3)
    flat_lab = lab.reshape(-1, 3)
    sample_rgb = flat_rgb[sample_indices]
    sample_lab = flat_lab[sample_indices]
    unique_rgb = np.unique(sample_rgb, axis=0)
    requested = int(params["colors"])
    k = int(min(requested, len(unique_rgb)))
    if k <= 1:
        return [], ["未检测到可提取的前景色块"]
    centers = _kmeans_lab(sample_lab, k)
    k = len(centers)
    if k <= 1:
        return [], ["未检测到可提取的前景色块"]
    labels = _assign_colors(lab, centers)
    height, width = labels.shape

    border = np.concatenate(
        [labels[0, :], labels[-1, :], labels[:, 0], labels[:, -1]]
    )
    border_counts = np.bincount(border, minlength=k)
    bg_label = int(
        max(range(k), key=lambda cid: (int(border_counts[cid]), float(centers[cid][0])))
    )
    labels = _fill_small_regions(labels, bg_label, int(params["denoise"]))

    # Enclosed areas sharing the background colour are foreground shapes (e.g.
    # a white hole/inset inside a coloured block), not the outside background.
    bg_components_count, bg_components, bg_stats, _ = cv2.connectedComponentsWithStats(
        (labels == bg_label).astype(np.uint8), connectivity=4
    )
    bg_touches = np.zeros(bg_components_count, dtype=bool)
    for component_id in range(1, bg_components_count):
        x = int(bg_stats[component_id, cv2.CC_STAT_LEFT])
        y = int(bg_stats[component_id, cv2.CC_STAT_TOP])
        w = int(bg_stats[component_id, cv2.CC_STAT_WIDTH])
        h = int(bg_stats[component_id, cv2.CC_STAT_HEIGHT])
        if x == 0 or y == 0 or x + w == width or y + h == height:
            bg_touches[component_id] = True
    enclosed_bg = (bg_components > 0) & (~bg_touches[bg_components])
    region = labels.copy()
    total_labels = k
    enclosed_bg_label: int | None = None
    if np.any(enclosed_bg):
        region[enclosed_bg] = k
        total_labels = k + 1
        enclosed_bg_label = k
    if not np.any(region != bg_label):
        return [], ["未检测到可提取的前景色块"]

    active = [int(v) for v in np.unique(region) if int(v) != bg_label]
    layer_map = {label_id: "COLOR_%02d" % (index + 1) for index, label_id in enumerate(active)}
    flat_region = region.reshape(-1)
    layer_colors: dict[int, str] = {}
    for label_id in active:
        indices = np.flatnonzero(flat_region == label_id)
        if indices.size > 6000:
            picks = np.linspace(0, indices.size - 1, 6000).astype(np.int64)
            indices = indices[picks]
        median = np.median(flat_rgb[indices], axis=0)
        red, green, blue = (int(min(max(round(float(v)), 0), 255)) for v in median)
        layer_colors[label_id] = "#%02x%02x%02x" % (red, green, blue)

    paths = _color_boundaries(
        region,
        bg_label,
        total_labels,
        layer_map,
        layer_colors,
        enclosed_bg_label=enclosed_bg_label,
    )
    if not paths:
        return [], ["未检测到可提取的前景色块"]
    return paths, []


# ---------------------------------------------------------------------------
# Public entry point


def trace(
    rgb: Any, params: dict[str, Any] | None = None
) -> tuple[list[dict[str, Any]], list[str]]:
    """Extract raw centreline/outline/colour-boundary paths from an RGB image.

    Parameters are clamped to the ranges in CONTRACT.md.  Smoothing, tolerance
    simplification and arc fitting are intentionally left to geometry.py.
    """
    params = _normalise_params(params)
    image = _validate_rgb(rgb)
    mode = params["mode"]
    if mode == "centerline":
        return _trace_centerline(_gray(image), params)
    if mode == "outline":
        return _trace_outline(_gray(image), params)
    return _trace_color(image, params)
