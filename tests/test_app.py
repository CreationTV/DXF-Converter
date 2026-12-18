# -*- coding: utf-8 -*-
"""app.py 的独立测试：不依赖尚未完成的 tracing.py / geometry.py。"""

from __future__ import annotations

import argparse
import base64
import contextlib
import copy
import http.client
import io
import json
import os
import re
import socket
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterator, Optional

import numpy as np
import pytest
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import app  # noqa: E402


HOST = "127.0.0.1"
_MISSING = object()
CHINESE_RE = re.compile(r"[\u4e00-\u9fff]")


# ---------------------------------------------------------------------------
# 通用测试替身
# ---------------------------------------------------------------------------
DEFAULT_RAW_PATHS = [
    {
        "points": [[10, 20], [110, 20], [110, 70], [10, 70]],
        "closed": True,
        "layer": "CUT",
        "color": "#1766ee",
    }
]
DEFAULT_FITTED = [
    {
        "points": [[10, 20, 0], [110, 20, 0], [110, 70, 0], [10, 70, 0]],
        "closed": True,
        "layer": "CUT",
        "color": "#1766ee",
    }
]
DEFAULT_DXF = b"0\nSECTION\n2\nENTITIES\n0\nENDSEC\n0\nEOF\n"


class FakeTracing:
    def __init__(self) -> None:
        self.raw_paths: Any = copy.deepcopy(DEFAULT_RAW_PATHS)
        self.warnings: list[str] = []
        self.error: Optional[BaseException] = None
        self.before_return = None
        self.calls: list[tuple[np.ndarray, dict[str, Any]]] = []

    def trace(self, rgb: np.ndarray, params: dict[str, Any]):
        self.calls.append((rgb.copy(), dict(params)))
        if self.before_return is not None:
            self.before_return(rgb, params)
        if self.error is not None:
            raise self.error
        raw = self.raw_paths
        return raw, list(self.warnings)


class FakeGeometry:
    def __init__(self) -> None:
        self.fitted: Any = copy.deepcopy(DEFAULT_FITTED)
        self.bounds: Any = [10, 20, 110, 70]
        self.dxf: Any = DEFAULT_DXF
        self.fit_error: Optional[BaseException] = None
        self.bounds_error: Optional[BaseException] = None
        self.export_error: Optional[BaseException] = None
        self.fit_calls: list[tuple[Any, dict[str, Any]]] = []
        self.bounds_calls: list[Any] = []
        self.export_calls: list[tuple[Any, float, float]] = []

    def fit_paths(self, raw_paths: Any, params: dict[str, Any]):
        self.fit_calls.append((copy.deepcopy(raw_paths), dict(params)))
        if self.fit_error is not None:
            raise self.fit_error
        return copy.deepcopy(self.fitted)

    def get_bounds(self, paths: Any):
        self.bounds_calls.append(copy.deepcopy(paths))
        if self.bounds_error is not None:
            raise self.bounds_error
        return self.bounds

    def export_dxf(self, paths: Any, width: float, height: float):
        self.export_calls.append((copy.deepcopy(paths), width, height))
        if self.export_error is not None:
            raise self.export_error
        return self.dxf


@dataclass
class HttpResponse:
    status: int
    headers: dict[str, str]
    body: bytes

    def json(self) -> Any:
        return json.loads(self.body.decode("utf-8"))


def image_bytes(image: Image.Image, fmt: str = "PNG", **kwargs: Any) -> bytes:
    buffer = io.BytesIO()
    image.save(buffer, format=fmt, **kwargs)
    return buffer.getvalue()


def image_data_url(image: Image.Image, fmt: str = "PNG", **kwargs: Any) -> str:
    mime = {
        "PNG": "image/png",
        "JPEG": "image/jpeg",
        "BMP": "image/bmp",
        "WEBP": "image/webp",
        "TIFF": "image/tiff",
        "GIF": "image/gif",
    }.get(fmt, "image/png")
    encoded = base64.b64encode(image_bytes(image, fmt, **kwargs)).decode("ascii")
    return f"data:{mime};base64,{encoded}"


def solid_png_data_url(width: int = 4, height: int = 3, color=(25, 110, 210)) -> str:
    return image_data_url(Image.new("RGB", (width, height), color), "PNG")


def decode_preview(preview: str) -> Image.Image:
    assert preview.startswith("data:image/png;base64,")
    return Image.open(io.BytesIO(base64.b64decode(preview.split(",", 1)[1])))


def http_request(
    server: app.DxfHTTPServer,
    method: str,
    path: str,
    *,
    json_body: Any = _MISSING,
    data: Optional[bytes] = None,
    headers: Optional[dict[str, str]] = None,
    timeout: float = 10.0,
) -> HttpResponse:
    request_headers = dict(headers or {})
    lowered = {name.lower() for name in request_headers}
    if json_body is not _MISSING and data is not None:
        raise ValueError("json_body 与 data 不能同时使用")
    if json_body is not _MISSING:
        body = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
        if "content-type" not in lowered:
            request_headers["Content-Type"] = "application/json"
        if "content-length" not in lowered:
            request_headers["Content-Length"] = str(len(body))
    else:
        body = data
        if data is not None and "content-length" not in lowered:
            request_headers["Content-Length"] = str(len(data))

    connection = http.client.HTTPConnection(
        HOST, int(server.server_address[1]), timeout=timeout
    )
    try:
        connection.request(method, path, body=body, headers=request_headers)
        response = connection.getresponse()
        response_body = response.read()
        response_headers = {key.lower(): value for key, value in response.getheaders()}
        return HttpResponse(response.status, response_headers, response_body)
    finally:
        connection.close()


def raw_http(server: app.DxfHTTPServer, request_bytes: bytes, timeout: float = 5.0) -> bytes:
    with socket.create_connection(
        (HOST, int(server.server_address[1])), timeout=timeout
    ) as sock:
        sock.sendall(request_bytes)
        sock.settimeout(timeout)
        chunks: list[bytes] = []
        while True:
            try:
                chunk = sock.recv(65536)
            except socket.timeout:
                break
            if not chunk:
                break
            chunks.append(chunk)
    return b"".join(chunks)


def parse_raw_json(raw: bytes) -> tuple[int, dict[str, str], Any]:
    head, separator, body = raw.partition(b"\r\n\r\n")
    assert separator, raw[:300]
    lines = head.decode("iso-8859-1").split("\r\n")
    status = int(lines[0].split()[1])
    headers: dict[str, str] = {}
    for line in lines[1:]:
        name, _, value = line.partition(":")
        headers[name.strip().lower()] = value.strip()
    return status, headers, json.loads(body.decode("utf-8"))


def assert_api_error(response: HttpResponse, status: int) -> str:
    assert response.status == status, response.body[:800]
    assert response.headers.get("content-type", "").startswith("application/json")
    payload = response.json()
    assert set(payload) == {"error"}
    message = payload["error"]
    assert isinstance(message, str) and CHINESE_RE.search(message), payload
    return message


def trace_success(
    server: app.DxfHTTPServer,
    *,
    image: Optional[str] = None,
    params: Any = _MISSING,
) -> dict[str, Any]:
    payload: dict[str, Any] = {"image": image if image is not None else solid_png_data_url()}
    if params is not _MISSING:
        payload["params"] = params
    response = http_request(server, "POST", "/api/trace", json_body=payload)
    assert response.status == 200, response.body[:800]
    return response.json()


@contextlib.contextmanager
def managed_server(*, idle_timeout: Optional[float] = None) -> Iterator[tuple[app.DxfHTTPServer, threading.Thread]]:
    server = app.make_server(0)
    if idle_timeout is not None:
        server.idle_timeout = idle_timeout
    thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": 0.05},
        name="test-dxf-http-server",
        daemon=True,
    )
    thread.start()
    assert server.wait_until_serving(2.0), "测试服务未能启动"
    try:
        yield server, thread
    finally:
        if thread.is_alive():
            server.shutdown()
        thread.join(timeout=5.0)
        server.server_close()


# ---------------------------------------------------------------------------
# pytest fixtures
# ---------------------------------------------------------------------------
@pytest.fixture
def web_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    web = tmp_path / "web"
    web.mkdir()
    (web / "index.html").write_text(
        '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
        "<title>切图工坊测试页</title></head><body><h1>切图工坊</h1></body></html>",
        encoding="utf-8",
    )
    (web / "app.js").write_text("console.log('ok');\n", encoding="utf-8")
    (web / "style.css").write_text("body { color: #202020; }\n", encoding="utf-8")
    monkeypatch.setattr(app, "WEB_ROOT", web)
    return web


@pytest.fixture
def server(web_root: Path) -> Iterator[app.DxfHTTPServer]:
    with managed_server() as (instance, _thread):
        yield instance


@pytest.fixture
def core(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    fake_tracing = FakeTracing()
    fake_geometry = FakeGeometry()
    monkeypatch.setattr(app, "tracing", fake_tracing)
    monkeypatch.setattr(app, "geometry", fake_geometry)
    return SimpleNamespace(tracing=fake_tracing, geometry=fake_geometry)


class FakeServer:
    def __init__(self, port: int = 54321, *, block: bool = False) -> None:
        self.server_address = ("127.0.0.1", port)
        self.block = block
        self.started = threading.Event()
        self.stop_event = threading.Event()
        self.serve_called = False
        self.shutdown_called = False
        self.closed = False
        self.poll_intervals: list[float] = []

    def serve_forever(self, poll_interval: float = 0.5) -> None:
        self.serve_called = True
        self.poll_intervals.append(poll_interval)
        self.started.set()
        if self.block:
            self.stop_event.wait(5.0)

    def wait_until_serving(self, timeout: Optional[float] = None) -> bool:
        return self.started.wait(5.0 if timeout is None else timeout)

    def shutdown(self) -> None:
        self.shutdown_called = True
        self.stop_event.set()

    def server_close(self) -> None:
        self.closed = True


# ---------------------------------------------------------------------------
# 资源定位、常量与基础工具
# ---------------------------------------------------------------------------
def test_constants_and_default_params_match_contract() -> None:
    assert app.MAX_WORK_IMAGE_SIDE == 3000
    assert app.PREVIEW_MAX_SIDE == 1200
    assert app.MAX_IMAGE_PIXELS == 50_000_000
    assert app.CACHE_CAPACITY == 8
    assert app.IDLE_TIMEOUT_SECONDS == 900
    assert app.DEFAULT_PARAMS == {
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
    assert Image.MAX_IMAGE_PIXELS >= app.MAX_IMAGE_PIXELS * 2


def test_resource_root_prefers_meipass_and_web_root_override(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(app, "WEB_ROOT", None)
    monkeypatch.delattr(sys, "_MEIPASS", raising=False)
    source_dir = Path(app.__file__).resolve().parent
    assert app.resource_root() == source_dir
    assert app.get_web_root() == source_dir / "web"

    bundle = tmp_path / "bundle"
    bundle.mkdir()
    monkeypatch.setattr(sys, "_MEIPASS", str(bundle), raising=False)
    assert app.resource_root() == bundle.resolve()
    assert app.get_web_root() == bundle.resolve() / "web"

    override = tmp_path / "custom-web"
    monkeypatch.setattr(app, "WEB_ROOT", override)
    assert app.get_web_root() == override


def test_cli_port_and_argument_parser() -> None:
    assert app._cli_port("0") == 0
    assert app._cli_port("65535") == 65535
    for bad in ("-1", "65536", "abc", "1.5"):
        with pytest.raises(argparse.ArgumentTypeError):
            app._cli_port(bad)

    parser = app.build_arg_parser()
    default = parser.parse_args([])
    assert default.port == 0 and default.no_browser is False
    parsed = parser.parse_args(["--no-browser", "--port", "8123"])
    assert parsed.no_browser is True and parsed.port == 8123


def test_cli_parser_handles_missing_stderr(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "stderr", None)
    parser = app.build_arg_parser()
    with pytest.raises(SystemExit) as help_exit:
        parser.parse_args(["--help"])
    assert help_exit.value.code == 0
    with pytest.raises(SystemExit) as bad_exit:
        parser.parse_args(["--port", "not-a-port"])
    assert bad_exit.value.code == 2


def test_make_server_binds_loopback_random_port_and_detects_conflict() -> None:
    for bad in (-1, 65536, True, "80", 1.5):
        with pytest.raises(ValueError):
            app.make_server(bad)  # type: ignore[arg-type]

    server = app.make_server(0)
    second = None
    try:
        address, port = server.server_address[:2]
        assert address == "127.0.0.1"
        assert isinstance(port, int) and 1 <= port <= 65535
        try:
            second = app.make_server(port)
        except OSError:
            pass
        else:
            pytest.fail("相同端口再次监听应抛出 OSError")
    finally:
        server.server_close()
        if second is not None:
            second.server_close()


def test_default_port_authority_whitelist() -> None:
    hosts, origins = app._local_authority_sets(80)
    assert {
        "127.0.0.1",
        "localhost",
        "127.0.0.1:80",
        "localhost:80",
    } <= hosts
    assert {
        "http://127.0.0.1",
        "http://localhost",
        "http://127.0.0.1:80",
        "http://localhost:80",
    } <= origins
    assert not any(":81" in item for item in hosts | origins)

    other_hosts, other_origins = app._local_authority_sets(54321)
    assert {"127.0.0.1:54321", "localhost:54321"} == other_hosts
    assert {"http://127.0.0.1:54321", "http://localhost:54321"} == other_origins


def test_result_cache_is_lru_with_capacity() -> None:
    cache = app.ResultCache(2)
    a = app.TraceRecord("a", [["a"]], (0.0, 0.0, 1.0, 1.0))
    b = app.TraceRecord("b", [["b"]], (0.0, 0.0, 1.0, 1.0))
    c = app.TraceRecord("c", [["c"]], (0.0, 0.0, 1.0, 1.0))
    cache.put(a)
    cache.put(b)
    assert cache.get("a") is a          # a 变为最近使用
    cache.put(c)                        # 淘汰最久未用的 b
    assert cache.get("b") is None
    assert cache.get("a") is a and cache.get("c") is c
    cache.put(a)                        # 更新已存在项不增加数量，但移到最新
    cache.put(b)                        # 淘汰 c
    assert cache.get("c") is None
    assert cache.get("a") is a and cache.get("b") is b
    cache.clear()
    assert cache.get("a") is None


# ---------------------------------------------------------------------------
# 参数校验
# ---------------------------------------------------------------------------
def test_normalize_params_defaults_and_valid_overrides() -> None:
    defaults = app.normalize_params(None)
    assert defaults == app.DEFAULT_PARAMS
    assert defaults is not app.DEFAULT_PARAMS
    defaults["mode"] = "color"
    assert app.DEFAULT_PARAMS["mode"] == "centerline"
    assert app.normalize_params({}) == app.DEFAULT_PARAMS
    assert app.normalize_params({"unknown": 123}) == app.DEFAULT_PARAMS

    supplied = {
        "mode": "color",
        "threshold": 180,
        "invert": True,
        "denoise": 0,
        "gap": 50,
        "prune": 0,
        "colors": 16,
        "smooth": 5,
        "tolerance": 10,
        "arcs": False,
    }
    result = app.normalize_params(supplied)
    assert result["mode"] == "color"
    assert result["threshold"] == 180
    assert result["invert"] is True
    assert result["denoise"] == 0
    assert result["gap"] == 50
    assert result["prune"] == 0
    assert result["colors"] == 16
    assert result["smooth"] == 5
    assert result["tolerance"] == 10.0 and isinstance(result["tolerance"], float)
    assert result["arcs"] is False

    low = app.normalize_params(
        {"mode": "outline", "threshold": 1, "gap": 0, "colors": 2, "tolerance": 0.1}
    )
    assert low["mode"] == "outline" and low["threshold"] == 1
    assert low["gap"] == 0 and low["colors"] == 2 and low["tolerance"] == 0.1


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("mode", "bad"),
        ("mode", 1),
        ("threshold", -1),
        ("threshold", 255),
        ("threshold", True),
        ("threshold", 1.5),
        ("threshold", "100"),
        ("invert", 1),
        ("invert", "true"),
        ("denoise", -1),
        ("denoise", 5001),
        ("denoise", 12.0),
        ("denoise", True),
        ("gap", -1),
        ("gap", 51),
        ("gap", 1.0),
        ("prune", -1),
        ("prune", 101),
        ("prune", False),
        ("colors", 1),
        ("colors", 17),
        ("colors", 5.0),
        ("smooth", -1),
        ("smooth", 6),
        ("smooth", True),
        ("tolerance", 0.09),
        ("tolerance", 10.01),
        ("tolerance", True),
        ("tolerance", "1.2"),
        ("tolerance", float("nan")),
        ("tolerance", float("inf")),
        ("arcs", 1),
        ("arcs", "yes"),
    ],
)
def test_normalize_params_rejects_invalid_values(key: str, value: Any) -> None:
    with pytest.raises(app.ApiError) as exc_info:
        app.normalize_params({key: value})
    assert exc_info.value.status == 400
    assert CHINESE_RE.search(exc_info.value.message)


def test_normalize_params_requires_object() -> None:
    for value in ([], "centerline", 1, True):
        with pytest.raises(app.ApiError) as exc_info:
            app.normalize_params(value)
        assert exc_info.value.status == 400


# ---------------------------------------------------------------------------
# data URL 与图片解码
# ---------------------------------------------------------------------------
def test_decode_image_data_accepts_base64_with_whitespace() -> None:
    raw = b"\x89PNG\r\n\x1a\n fake bytes"
    encoded = base64.b64encode(raw).decode("ascii")
    decorated = "data:image/png;base64," + encoded[:8] + "\n " + encoded[8:] + "\r\n"
    assert app.decode_image_data(decorated) == raw


@pytest.mark.parametrize(
    "image",
    [
        None,
        123,
        "",
        "   ",
        "not a data url",
        "data:image/png;base64,",
        "data:image/png;base64,@@@not-base64@@@",
        "data:text/plain;base64,aGVsbG8=",
        "https://example.com/a.png",
        "data:image/png;base64,AAAA!!!!",
    ],
)
def test_decode_image_data_rejects_invalid_values(image: Any) -> None:
    with pytest.raises(app.ApiError) as exc_info:
        app.decode_image_data(image)
    assert exc_info.value.status == 400
    assert CHINESE_RE.search(exc_info.value.message)


def test_decode_image_data_rejects_oversized_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(app, "MAX_IMAGE_BYTES", 4)
    too_big = "data:image/png;base64," + base64.b64encode(b"12345").decode("ascii")
    with pytest.raises(app.ApiError) as exc_info:
        app.decode_image_data(too_big)
    assert exc_info.value.status == 413
    assert CHINESE_RE.search(exc_info.value.message)
    # 恰好等于上限的负载允许通过解码层。
    exact = "data:image/png;base64," + base64.b64encode(b"1234").decode("ascii")
    assert app.decode_image_data(exact) == b"1234"


@pytest.mark.parametrize(
    ("fmt", "mode"),
    [
        ("PNG", "RGB"),
        ("JPEG", "RGB"),
        ("BMP", "RGB"),
        ("WEBP", "RGB"),
        ("TIFF", "RGB"),
        ("GIF", "P"),
    ],
)
def test_loads_all_supported_image_formats(fmt: str, mode: str) -> None:
    if mode == "P":
        image = Image.new("P", (5, 4))
        image.putpalette([210, 40, 30] + [0] * 765)
        image.putdata([0] * 20)
        save_kwargs: dict[str, Any] = {}
    else:
        image = Image.new("RGB", (5, 4), (210, 40, 30))
        save_kwargs = {"lossless": True} if fmt == "WEBP" else {}
    data = image_bytes(image, fmt, **save_kwargs)
    rgb, warnings = app.load_working_image(data)
    assert warnings == []
    assert rgb.shape == (4, 5, 3)
    assert rgb.dtype == np.uint8
    pixel = rgb[1, 1].astype(int)
    assert pixel[0] >= 175 and pixel[1] <= 85 and pixel[2] <= 75


def test_animated_gif_uses_first_frame() -> None:
    frame0 = Image.new("P", (4, 3))
    frame0.putpalette([255, 0, 0, 0, 255, 0] + [0] * 762)
    frame0.putdata([0] * 12)
    frame1 = Image.new("P", (4, 3))
    frame1.putpalette([255, 0, 0, 0, 255, 0] + [0] * 762)
    frame1.putdata([1] * 12)
    buffer = io.BytesIO()
    frame0.save(
        buffer,
        format="GIF",
        save_all=True,
        append_images=[frame1],
        duration=80,
        loop=0,
    )
    rgb, warnings = app.load_working_image(buffer.getvalue())
    assert warnings == []
    assert rgb.shape == (3, 4, 3)
    assert rgb[1, 1].tolist() == [255, 0, 0]


def test_rgba_transparency_is_composited_over_white() -> None:
    image = Image.new("RGBA", (3, 1))
    image.putdata([(255, 0, 0, 0), (0, 255, 0, 128), (0, 0, 255, 255)])
    rgb, _ = app.load_working_image(image_bytes(image, "PNG"))
    assert rgb[0, 0].tolist() == [255, 255, 255]
    middle = rgb[0, 1].astype(int)
    assert 120 <= middle[0] <= 135
    assert middle[1] >= 250
    assert 120 <= middle[2] <= 135
    assert rgb[0, 2].tolist() == [0, 0, 255]


def test_palette_transparency_is_composited_over_white() -> None:
    image = Image.new("P", (2, 1))
    image.putpalette([255, 0, 0, 0, 255, 0] + [0] * 762)
    image.putdata([0, 1])
    rgb, _ = app.load_working_image(image_bytes(image, "PNG", transparency=0))
    assert rgb[0, 0].tolist() == [255, 255, 255]
    assert rgb[0, 1].tolist() == [0, 255, 0]


def test_grayscale_alpha_is_composited_over_white() -> None:
    image = Image.new("LA", (2, 1))
    image.putdata([(10, 128), (0, 255)])
    rgb, _ = app.load_working_image(image_bytes(image, "PNG"))
    first = rgb[0, 0].astype(int)
    assert first[0] == first[1] == first[2]
    assert 125 <= first[0] <= 145
    assert rgb[0, 1].tolist() == [0, 0, 0]


@pytest.mark.parametrize(
    ("orientation", "expected_shape"),
    [(1, (4, 8, 3)), (6, (8, 4, 3))],
)
def test_exif_orientation_is_corrected_before_sizing(
    orientation: int, expected_shape: tuple[int, int, int]
) -> None:
    image = Image.new("RGB", (8, 4), (0, 0, 0))
    image.paste((255, 0, 0), (0, 0, 4, 4))   # 左半红
    image.paste((0, 0, 255), (4, 0, 8, 4))   # 右半蓝
    exif = Image.Exif()
    exif[0x0112] = orientation
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", exif=exif, quality=100, subsampling=0)
    rgb, warnings = app.load_working_image(buffer.getvalue())
    assert warnings == []
    assert rgb.shape == expected_shape
    if orientation == 6:
        # 顺时针转 90° 后，原来的左半红变成上半红，右半蓝变成下半蓝。
        top = rgb[0, 1].astype(int)
        bottom = rgb[-1, 1].astype(int)
        assert top[0] > 200 and top[2] < 80
        assert bottom[2] > 200 and bottom[0] < 80
    else:
        left = rgb[1, 0].astype(int)
        right = rgb[1, -1].astype(int)
        assert left[0] > 200 and left[2] < 80
        assert right[2] > 200 and right[0] < 80


def test_corrupt_or_unsupported_images_raise_400() -> None:
    ppm = image_bytes(Image.new("RGB", (2, 2), (1, 2, 3)), "PPM")
    for data in (b"", b"this is definitely not an image", ppm):
        with pytest.raises(app.ApiError) as exc_info:
            app.load_working_image(data)
        assert exc_info.value.status == 400
        assert CHINESE_RE.search(exc_info.value.message)


def test_pixel_limit_checked_before_decode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(app, "MAX_IMAGE_PIXELS", 100)
    data = image_bytes(Image.new("RGB", (11, 10), (1, 2, 3)), "PNG")
    with pytest.raises(app.ApiError) as exc_info:
        app.load_working_image(data)
    assert exc_info.value.status == 413
    assert "100" in exc_info.value.message and CHINESE_RE.search(exc_info.value.message)

    rgb, warnings = app.load_working_image(image_bytes(Image.new("RGB", (10, 10)), "PNG"))
    assert rgb.shape == (10, 10, 3) and warnings == []


def test_working_image_resize_warning_and_preview(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(app, "MAX_WORK_IMAGE_SIDE", 40)
    monkeypatch.setattr(app, "PREVIEW_MAX_SIDE", 20)
    image = Image.new("RGB", (100, 50), (0, 0, 0))
    image.paste((255, 0, 0), (0, 0, 50, 50))
    image.paste((0, 0, 255), (50, 0, 100, 50))
    rgb, warnings = app.load_working_image(image_bytes(image, "PNG"))
    assert rgb.shape == (20, 40, 3)
    assert len(warnings) == 1
    assert "100×50" in warnings[0] and "40×20" in warnings[0]
    assert "已等比缩小" in warnings[0] and CHINESE_RE.search(warnings[0])
    assert rgb[5, 5, 0] >= 245 and rgb[5, 35, 2] >= 245

    preview = decode_preview(app.make_preview(rgb))
    assert preview.size == (20, 10) and preview.mode == "RGB"
    assert preview.getpixel((2, 2))[0] >= 245 and preview.getpixel((17, 2))[2] >= 245


# ---------------------------------------------------------------------------
# 静态资源与 HTTP 安全
# ---------------------------------------------------------------------------
def test_static_resources_and_security_headers(server: app.DxfHTTPServer, web_root: Path) -> None:
    (web_root / "secret.py").write_text("print('do not serve')\n", encoding="utf-8")
    index = http_request(server, "GET", "/")
    assert index.status == 200
    assert index.headers["content-type"].startswith("text/html")
    assert index.body == (web_root / "index.html").read_bytes()
    csp = index.headers.get("content-security-policy", "")
    assert "default-src 'self'" in csp and "frame-ancestors 'none'" in csp
    assert index.headers.get("x-content-type-options") == "nosniff"
    assert index.headers.get("x-frame-options") == "DENY"
    assert index.headers.get("cache-control") == "no-store"

    script = http_request(server, "GET", "/app.js?v=1")
    assert script.status == 200
    assert script.headers["content-type"].startswith("text/javascript")
    assert script.body == (web_root / "app.js").read_bytes()
    style = http_request(server, "GET", "/style.css")
    assert style.status == 200 and style.headers["content-type"].startswith("text/css")
    assert style.body == (web_root / "style.css").read_bytes()

    missing = http_request(server, "GET", "/missing.js")
    assert_api_error(missing, 404)
    not_whitelisted = http_request(server, "GET", "/secret.py")
    assert_api_error(not_whitelisted, 404)
    assert b"print" not in not_whitelisted.body


def test_static_head_and_encoded_unicode_filename(
    server: app.DxfHTTPServer, web_root: Path
) -> None:
    (web_root / "说明.txt").write_text("中文资源\n", encoding="utf-8")
    head = http_request(server, "HEAD", "/")
    assert head.status == 200 and head.body == b""
    assert int(head.headers["content-length"]) == len((web_root / "index.html").read_bytes())
    assert "text/html" in head.headers["content-type"]
    assert "content-security-policy" in head.headers

    unicode_get = http_request(server, "GET", "/%E8%AF%B4%E6%98%8E.txt")
    assert unicode_get.status == 200
    assert unicode_get.headers["content-type"].startswith("text/plain")
    assert unicode_get.body == (web_root / "说明.txt").read_bytes()

    head_missing = http_request(server, "HEAD", "/no-such-file.txt")
    assert head_missing.status == 404 and head_missing.body == b""
    assert head_missing.headers["content-type"].startswith("application/json")


@pytest.mark.parametrize(
    "path",
    [
        "/../secret.txt",
        "/%2e%2e/secret.txt",
        "/..%2fsecret.txt",
        "/%2e%2e%2fsecret.txt",
        "/sub/..%2f..%2fsecret.txt",
        "/%2e%2e%5csecret.txt",
        "/..%5csecret.txt",
        "/C:%5cWindows%5cwin.ini",
        "/sub/%2e%2e/%2e%2e/secret.txt",
    ],
)
def test_static_path_traversal_is_blocked(
    server: app.DxfHTTPServer, tmp_path: Path, path: str
) -> None:
    secret = tmp_path / "secret.txt"
    secret.write_text("TOP-SECRET-CONTENT", encoding="utf-8")
    response = http_request(server, "GET", path)
    assert_api_error(response, 404)
    assert b"TOP-SECRET-CONTENT" not in response.body


def test_static_link_escaping_web_root_is_blocked(
    server: app.DxfHTTPServer, web_root: Path, tmp_path: Path
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("LINKED-SECRET", encoding="utf-8")
    link = web_root / "linked"
    created = False
    try:
        try:
            if os.name == "nt":
                import _winapi

                _winapi.CreateJunction(str(outside), str(link))  # type: ignore[attr-defined]
            else:
                link.symlink_to(outside, target_is_directory=True)
            created = True
        except (OSError, ImportError, AttributeError) as exc:
            pytest.skip(f"当前系统无法创建目录链接: {exc}")

        response = http_request(server, "GET", "/linked/secret.txt")
        assert_api_error(response, 404)
        assert b"LINKED-SECRET" not in response.body
    finally:
        if created and os.path.lexists(link):
            try:
                if os.name == "nt":
                    os.rmdir(link)
                else:
                    link.unlink()
            except OSError:
                pass


def test_host_origin_and_sec_fetch_guards(server: app.DxfHTTPServer) -> None:
    port = int(server.server_address[1])

    for headers in (
        {"Host": "evil.example"},
        {"Host": f"127.0.0.1:{port}.evil.example"},
        {"Host": "127.0.0.1"},  # 缺少端口
        {"Origin": "http://evil.example"},
        {"Origin": "null"},
        {"Origin": f"http://127.0.0.1:{port + 1}"},
        {"Sec-Fetch-Site": "cross-site"},
        {"Sec-Fetch-Site": "same-site"},
    ):
        response = http_request(server, "POST", "/api/ping", json_body={}, headers=headers)
        assert_api_error(response, 403)

    allowed_headers = (
        {"Origin": f"http://127.0.0.1:{port}"},
        {"Origin": f"http://localhost:{port}"},
        {"Host": f"localhost:{port}"},
        {"Sec-Fetch-Site": "same-origin"},
        {"Sec-Fetch-Site": "none"},
    )
    for headers in allowed_headers:
        response = http_request(server, "POST", "/api/ping", json_body={}, headers=headers)
        assert response.status == 200, (headers, response.body)
        assert response.json() == {"ok": True}


def test_raw_missing_host_and_malformed_request_are_json(server: app.DxfHTTPServer) -> None:
    no_host = raw_http(
        server,
        b"GET / HTTP/1.1\r\nConnection: close\r\n\r\n",
    )
    status, headers, payload = parse_raw_json(no_host)
    assert status == 403
    assert headers["content-type"].startswith("application/json")
    assert CHINESE_RE.search(payload["error"])

    malformed = raw_http(server, b"BOGUS\r\n\r\n")
    # 请求行本身非法时也必须回 JSON 中文错误，而不是 Python 默认 HTML。
    status, headers, payload = parse_raw_json(malformed)
    assert status == 400
    assert headers["content-type"].startswith("application/json")
    assert CHINESE_RE.search(payload["error"])

    # HTTP/0.9 或只有两段的 GET 也必须输出状态行和响应头，不能只回裸 JSON。
    for request_bytes in (b"GET /\r\n\r\n", b"GET / HTTP/0.9\r\n\r\n"):
        response = raw_http(server, request_bytes)
        assert response.startswith(b"HTTP/1.1 403 "), response[:200]
        status, headers, payload = parse_raw_json(response)
        assert status == 403
        assert headers["content-type"].startswith("application/json")
        assert headers.get("connection") == "close"
        assert CHINESE_RE.search(payload["error"])


def test_method_and_route_errors(server: app.DxfHTTPServer) -> None:
    for path in ("/api/trace", "/api/export", "/api/ping"):
        get_response = http_request(server, "GET", path)
        assert_api_error(get_response, 405)
        assert get_response.headers.get("allow") == "POST"
        head_response = http_request(server, "HEAD", path)
        assert head_response.status == 405 and head_response.body == b""
        assert head_response.headers.get("allow") == "POST"

    post_index = http_request(server, "POST", "/", json_body={})
    assert_api_error(post_index, 405)
    post_unknown = http_request(server, "POST", "/api/unknown", json_body={})
    assert_api_error(post_unknown, 404)
    get_unknown = http_request(server, "GET", "/api/unknown")
    assert_api_error(get_unknown, 404)

    for method in ("PUT", "DELETE", "PATCH", "OPTIONS"):
        response = http_request(server, method, "/")
        assert_api_error(response, 405)
        assert "GET" in response.headers.get("allow", "")
        assert "POST" in response.headers.get("allow", "")


# ---------------------------------------------------------------------------
# /api/ping 与请求体错误
# ---------------------------------------------------------------------------
def test_ping_accepts_object_and_rejects_invalid_body(server: app.DxfHTTPServer) -> None:
    ok = http_request(server, "POST", "/api/ping", json_body={})
    assert ok.status == 200
    assert ok.headers["content-type"].startswith("application/json")
    assert ok.headers.get("cache-control") == "no-store"
    assert ok.json() == {"ok": True}
    assert http_request(server, "POST", "/api/ping", json_body={"t": 1}).status == 200

    for body in ([], "text", 1, None):
        assert_api_error(http_request(server, "POST", "/api/ping", json_body=body), 400)
    assert_api_error(
        http_request(
            server,
            "POST",
            "/api/ping",
            data=b"{bad",
            headers={"Content-Type": "application/json"},
        ),
        400,
    )


def test_request_content_type_and_body_errors(server: app.DxfHTTPServer) -> None:
    port = int(server.server_address[1])
    wrong_type = http_request(
        server, "POST", "/api/trace", data=b"{}", headers={"Content-Type": "text/plain"}
    )
    assert_api_error(wrong_type, 415)
    assert wrong_type.headers.get("connection") == "close"

    empty = http_request(
        server,
        "POST",
        "/api/trace",
        data=b"",
        headers={"Content-Type": "application/json", "Content-Length": "0"},
    )
    assert_api_error(empty, 400)

    invalid_utf8 = http_request(
        server,
        "POST",
        "/api/trace",
        data=b'{"image":"\xff"}',
        headers={"Content-Type": "application/json"},
    )
    assert_api_error(invalid_utf8, 400)

    nan_payload = http_request(
        server,
        "POST",
        "/api/export",
        data=b'{"id":"x","width":NaN,"height":1}',
        headers={"Content-Type": "application/json"},
    )
    assert_api_error(nan_payload, 400)

    for body in (b"[1, 2]", b'"text"', b"true", b"null"):
        response = http_request(
            server,
            "POST",
            "/api/trace",
            data=body,
            headers={"Content-Type": "application/json"},
        )
        assert_api_error(response, 400)

    # JSON Content-Type 可带 charset 参数。
    accepted = http_request(
        server,
        "POST",
        "/api/ping",
        json_body={},
        headers={"Content-Type": "application/json; charset=utf-8"},
    )
    assert accepted.status == 200

    def raw_post(extra_headers: str, body: bytes = b"{}") -> bytes:
        request = (
            "POST /api/trace HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{port}\r\n"
            "Content-Type: application/json\r\n"
            f"{extra_headers}"
            "Connection: close\r\n\r\n"
        ).encode("ascii") + body
        return raw_http(server, request)

    no_length = raw_http(
        server,
        (
            "POST /api/trace HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{port}\r\n"
            "Content-Type: application/json\r\n"
            "Connection: close\r\n\r\n{}"
        ).encode("ascii"),
    )
    status, headers, payload = parse_raw_json(no_length)
    assert status == 411 and CHINESE_RE.search(payload["error"])

    for extra in ("Content-Length: abc\r\n", "Content-Length: -1\r\n", "Content-Length: 2\r\nContent-Length: 3\r\n"):
        raw = raw_post(extra)
        status, headers, payload = parse_raw_json(raw)
        assert status == 400
        assert headers["content-type"].startswith("application/json")
        assert CHINESE_RE.search(payload["error"])

    too_large = raw_post(f"Content-Length: {app.MAX_REQUEST_BYTES + 1}\r\n", body=b"")
    status, headers, payload = parse_raw_json(too_large)
    assert status == 413 and CHINESE_RE.search(payload["error"])
    assert headers.get("connection") == "close"

    chunked = raw_post("Transfer-Encoding: chunked\r\nContent-Length: 2\r\n")
    status, _headers, payload = parse_raw_json(chunked)
    assert status == 501 and CHINESE_RE.search(payload["error"])

    huge_length = "Content-Length: " + ("9" * 5000) + "\r\n"
    for extra, body, expected_status in (
        (huge_length, b"", 400),
        (
            "Transfer-Encoding: identity\r\n"
            "Transfer-Encoding: chunked\r\n"
            "Content-Length: 0\r\n",
            b"",
            501,
        ),
    ):
        raw = raw_post(extra, body=body)
        status, headers, payload = parse_raw_json(raw)
        assert status == expected_status
        assert headers["content-type"].startswith("application/json")
        assert headers.get("connection") == "close"
        assert CHINESE_RE.search(payload["error"])


# ---------------------------------------------------------------------------
# /api/trace
# ---------------------------------------------------------------------------
def test_trace_success_response_and_core_calls(
    server: app.DxfHTTPServer, core: SimpleNamespace
) -> None:
    core.tracing.warnings = ["线条已简化"]
    response = http_request(
        server,
        "POST",
        "/api/trace",
        json_body={
            "image": solid_png_data_url(4, 3, (20, 130, 220)),
            "params": {"mode": "outline", "smooth": 0},
        },
    )
    assert response.status == 200, response.body[:800]
    assert response.headers["content-type"].startswith("application/json")
    assert response.headers.get("x-content-type-options") == "nosniff"
    assert response.headers.get("cache-control") == "no-store"
    result = response.json()
    assert re.fullmatch(r"[0-9a-f]{32}", result["id"])
    assert result["width"] == 4 and result["height"] == 3
    assert result["paths"] == core.geometry.fitted
    assert result["bounds"] == [10.0, 20.0, 110.0, 70.0]
    assert result["warnings"] == ["线条已简化"]

    preview = decode_preview(result["preview"])
    assert preview.size == (4, 3) and preview.mode == "RGB"
    pixel = preview.getpixel((1, 1))
    assert pixel[0] < 70 and pixel[1] > 90 and pixel[2] > 175

    assert len(core.tracing.calls) == 1
    rgb, trace_params = core.tracing.calls[0]
    assert rgb.shape == (3, 4, 3) and rgb.dtype == np.uint8
    expected_params = dict(app.DEFAULT_PARAMS)
    expected_params.update({"mode": "outline", "smooth": 0})
    assert trace_params == expected_params
    assert len(core.geometry.fit_calls) == 1
    raw_paths, fit_params = core.geometry.fit_calls[0]
    assert raw_paths == DEFAULT_RAW_PATHS
    assert fit_params == expected_params
    assert core.geometry.export_calls == []

    # 再次转换必须得到不同的结果编号。
    second = trace_success(server)
    assert second["id"] != result["id"]


def test_trace_accepts_charset_and_missing_params(
    server: app.DxfHTTPServer, core: SimpleNamespace
) -> None:
    response = http_request(
        server,
        "POST",
        "/api/trace",
        json_body={"image": solid_png_data_url(2, 2)},
        headers={"Content-Type": "application/json; charset=utf-8"},
    )
    assert response.status == 200, response.body[:500]
    result = response.json()
    assert result["width"] == 2 and result["height"] == 2
    assert core.tracing.calls[-1][1] == app.DEFAULT_PARAMS
    assert core.geometry.fit_calls[-1][1] == app.DEFAULT_PARAMS


def test_trace_resizes_reports_warnings_and_previews_before_trace(
    server: app.DxfHTTPServer, core: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(app, "MAX_WORK_IMAGE_SIDE", 40)
    monkeypatch.setattr(app, "PREVIEW_MAX_SIDE", 20)
    core.tracing.warnings = ["附加提示"]

    def blacken_working_image(rgb: np.ndarray, params: dict[str, Any]) -> None:
        mutated["working"] = rgb
        rgb.fill(0)

    mutated: dict[str, np.ndarray] = {}
    core.tracing.before_return = blacken_working_image

    source = Image.new("RGB", (100, 50), (0, 0, 0))
    source.paste((255, 0, 0), (0, 0, 50, 50))
    source.paste((0, 0, 255), (50, 0, 100, 50))
    result = trace_success(server, image=image_data_url(source, "PNG"))

    assert result["width"] == 40 and result["height"] == 20
    assert len(core.tracing.calls) == 1
    working, _params = core.tracing.calls[0]
    assert working.shape == (20, 40, 3)
    assert np.any(working != 0), "调用 trace 时收到的工作图应仍是彩色原图"
    assert np.all(mutated["working"] == 0), "假 trace 在返回前把工作图涂黑"

    assert len(result["warnings"]) == 2
    assert "100×50" in result["warnings"][0] and "40×20" in result["warnings"][0]
    assert "已等比缩小" in result["warnings"][0]
    assert result["warnings"][1] == "附加提示"

    preview = decode_preview(result["preview"])
    assert preview.size == (20, 10)
    # trace 已把工作图涂黑，预览仍应保留处理前的红蓝原图。
    left = preview.getpixel((2, 2))
    right = preview.getpixel((17, 2))
    assert left[0] >= 245 and left[2] <= 10
    assert right[2] >= 245 and right[0] <= 10


def test_trace_uses_exif_oriented_dimensions_and_preview(
    server: app.DxfHTTPServer, core: SimpleNamespace
) -> None:
    source = Image.new("RGB", (8, 4), (0, 0, 0))
    source.paste((255, 0, 0), (0, 0, 4, 4))
    source.paste((0, 0, 255), (4, 0, 8, 4))
    exif = Image.Exif()
    exif[0x0112] = 6
    buffer = io.BytesIO()
    source.save(buffer, format="JPEG", exif=exif, quality=100, subsampling=0)
    data_url = "data:image/jpeg;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")

    result = trace_success(server, image=data_url)
    assert result["width"] == 4 and result["height"] == 8
    rgb, _ = core.tracing.calls[0]
    assert rgb.shape == (8, 4, 3)
    preview = decode_preview(result["preview"])
    assert preview.size == (4, 8)
    top = preview.getpixel((1, 0))
    bottom = preview.getpixel((1, 7))
    assert top[0] > 200 and top[2] < 80
    assert bottom[2] > 200 and bottom[0] < 80


def test_trace_empty_and_degenerate_results(
    server: app.DxfHTTPServer, core: SimpleNamespace
) -> None:
    core.tracing.raw_paths = []
    message = assert_api_error(
        http_request(server, "POST", "/api/trace", json_body={"image": solid_png_data_url()}),
        400,
    )
    assert "未识别" in message
    assert len(core.tracing.calls) == 1 and core.geometry.fit_calls == []

    core.tracing.raw_paths = copy.deepcopy(DEFAULT_RAW_PATHS)
    core.geometry.fitted = []
    assert_api_error(
        http_request(server, "POST", "/api/trace", json_body={"image": solid_png_data_url()}),
        400,
    )
    assert len(core.geometry.fit_calls) == 1

    core.geometry.fitted = copy.deepcopy(DEFAULT_FITTED)
    core.geometry.bounds = [10, 10, 10, 10]
    message = assert_api_error(
        http_request(server, "POST", "/api/trace", json_body={"image": solid_png_data_url()}),
        422,
    )
    assert "退化" in message
    assert len(core.geometry.bounds_calls) == 1


def test_trace_maps_core_failures_to_chinese_errors(
    server: app.DxfHTTPServer, core: SimpleNamespace
) -> None:
    valid_payload = {"image": solid_png_data_url()}

    def post() -> HttpResponse:
        return http_request(server, "POST", "/api/trace", json_body=valid_payload)

    core.tracing.error = RuntimeError("trace boom")
    assert_api_error(post(), 500)
    core.tracing.error = MemoryError()
    assert_api_error(post(), 507)
    core.tracing.error = None

    core.geometry.fit_error = ValueError("bad fit")
    assert_api_error(post(), 422)
    core.geometry.fit_error = RuntimeError("fit boom")
    assert_api_error(post(), 500)
    core.geometry.fit_error = MemoryError()
    assert_api_error(post(), 507)
    core.geometry.fit_error = None

    core.geometry.bounds = (1, 2, 3)  # 非四元组
    assert_api_error(post(), 500)
    core.geometry.bounds = [10, 20, 110, 70]
    core.geometry.bounds_error = MemoryError()
    assert_api_error(post(), 507)
    core.geometry.bounds_error = RuntimeError("bounds boom")
    assert_api_error(post(), 500)
    core.geometry.bounds_error = None

    # 错误全部恢复后，服务仍可正常转换。
    recovered = trace_success(server)
    assert recovered["id"] and recovered["paths"] == core.geometry.fitted


def test_trace_request_and_image_validation(
    server: app.DxfHTTPServer, core: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing_image = http_request(server, "POST", "/api/trace", json_body={})
    assert_api_error(missing_image, 400)
    assert core.tracing.calls == []

    for image in (
        None,
        "",
        "not-a-data-url",
        "data:image/png;base64,@@@",
        "data:image/png;base64," + base64.b64encode(b"not an image").decode("ascii"),
        image_data_url(Image.new("RGB", (2, 2)), "PPM"),
    ):
        response = http_request(server, "POST", "/api/trace", json_body={"image": image})
        assert_api_error(response, 400)
    assert core.tracing.calls == []

    bad_params = http_request(
        server, "POST", "/api/trace", json_body={"image": solid_png_data_url(), "params": {"gap": 999}}
    )
    assert "gap" in assert_api_error(bad_params, 400)
    assert core.tracing.calls == []

    with monkeypatch.context() as patch:
        patch.setattr(app, "MAX_IMAGE_PIXELS", 100)
        too_many_pixels = http_request(
            server,
            "POST",
            "/api/trace",
            json_body={"image": solid_png_data_url(11, 10)},
        )
        message = assert_api_error(too_many_pixels, 413)
        assert "像素" in message and CHINESE_RE.search(message)
    assert core.tracing.calls == []

    with monkeypatch.context() as patch:
        patch.setattr(app, "MAX_IMAGE_BYTES", 8)
        too_many_bytes = http_request(
            server, "POST", "/api/trace", json_body={"image": solid_png_data_url(2, 2)}
        )
        assert_api_error(too_many_bytes, 413)
    assert core.tracing.calls == []


# ---------------------------------------------------------------------------
# /api/export
# ---------------------------------------------------------------------------
def test_export_success_and_dimension_validation(
    server: app.DxfHTTPServer, core: SimpleNamespace
) -> None:
    record_id = trace_success(server)["id"]

    exported = http_request(
        server, "POST", "/api/export", json_body={"id": record_id, "width": 100, "height": 60}
    )
    assert exported.status == 200, exported.body[:500]
    assert exported.headers["content-type"] == "application/dxf"
    assert exported.headers.get("x-content-type-options") == "nosniff"
    assert exported.headers.get("cache-control") == "no-store"
    assert exported.headers["content-length"] == str(len(DEFAULT_DXF))
    assert exported.body == DEFAULT_DXF
    assert len(core.geometry.export_calls) == 1
    paths, width, height = core.geometry.export_calls[-1]
    assert paths == core.geometry.fitted
    assert width == 100.0 and height == 60.0

    upper = http_request(
        server, "POST", "/api/export", json_body={"id": record_id, "width": 100000, "height": 100000}
    )
    assert upper.status == 200 and upper.body == DEFAULT_DXF
    assert core.geometry.export_calls[-1][1:] == (100000.0, 100000.0)
    calls_after_valid = len(core.geometry.export_calls)

    invalid_bodies = [
        {"id": record_id, "width": 0, "height": 50},
        {"id": record_id, "width": 100, "height": 0},
        {"id": record_id, "width": -1, "height": 50},
        {"id": record_id, "width": 100, "height": -0.01},
        {"id": record_id, "width": 100001, "height": 50},
        {"id": record_id, "width": 100, "height": 100001},
        {"id": record_id, "width": "100", "height": 50},
        {"id": record_id, "width": 100, "height": True},
        {"id": record_id, "width": 100},
        {"id": record_id, "width": 0, "height": 0},
        {"id": record_id, "width": None, "height": 50},
        {"id": 123, "width": 100, "height": 50},
        {"id": "", "width": 100, "height": 50},
        {"id": "   ", "width": 100, "height": 50},
        {"width": 100, "height": 50},
    ]
    for body in invalid_bodies:
        raw = http_request(server, "POST", "/api/export", json_body=body)
        assert_api_error(raw, 400)
    assert len(core.geometry.export_calls) == calls_after_valid

    unknown = http_request(
        server, "POST", "/api/export", json_body={"id": "missing-id", "width": 10, "height": 10}
    )
    assert_api_error(unknown, 404)
    assert len(core.geometry.export_calls) == calls_after_valid


def test_export_zero_span_rules(server: app.DxfHTTPServer, core: SimpleNamespace) -> None:
    core.geometry.bounds = [0, 10, 100, 10]  # 水平线
    horizontal_id = trace_success(server)["id"]
    ok = http_request(
        server, "POST", "/api/export", json_body={"id": horizontal_id, "width": 50, "height": 0}
    )
    assert ok.status == 200 and ok.body == DEFAULT_DXF
    assert core.geometry.export_calls[-1][1:] == (50.0, 0.0)
    for width, height in ((50, 10), (0, 0), (0, 20)):
        assert_api_error(
            http_request(
                server,
                "POST",
                "/api/export",
                json_body={"id": horizontal_id, "width": width, "height": height},
            ),
            400,
        )

    core.geometry.bounds = [5, 0, 5, 80]  # 竖直线
    vertical_id = trace_success(server)["id"]
    ok = http_request(
        server, "POST", "/api/export", json_body={"id": vertical_id, "width": 0, "height": 100}
    )
    assert ok.status == 200 and ok.body == DEFAULT_DXF
    assert core.geometry.export_calls[-1][1:] == (0.0, 100.0)
    for width, height in ((1, 100), (0, 0), (5, 0)):
        assert_api_error(
            http_request(
                server,
                "POST",
                "/api/export",
                json_body={"id": vertical_id, "width": width, "height": height},
            ),
            400,
        )

    core.geometry.bounds = [3, 4, 3 + 1e-12, 84]  # 水平方向极微小跨度按零处理
    tiny_id = trace_success(server)["id"]
    assert_api_error(
        http_request(
            server,
            "POST",
            "/api/export",
            json_body={"id": tiny_id, "width": 10, "height": 100},
        ),
        400,
    )
    vertical_tiny = http_request(
        server,
        "POST",
        "/api/export",
        json_body={"id": tiny_id, "width": 0, "height": 100},
    )
    assert vertical_tiny.status == 200
    assert core.geometry.export_calls[-1][1:] == (0.0, 100.0)

    core.geometry.bounds = [3, 4, 3 + 1e-12, 4 + 1e-12]  # 两个方向都退化，trace 即拒绝
    assert_api_error(
        http_request(
            server,
            "POST",
            "/api/trace",
            json_body={"image": solid_png_data_url()},
        ),
        422,
    )


def test_export_maps_core_failures(server: app.DxfHTTPServer, core: SimpleNamespace) -> None:
    record_id = trace_success(server)["id"]
    body = {"id": record_id, "width": 100, "height": 60}

    def post() -> HttpResponse:
        return http_request(server, "POST", "/api/export", json_body=body)

    core.geometry.export_error = ValueError("bad geometry")
    assert_api_error(post(), 422)
    core.geometry.export_error = RuntimeError("export boom")
    assert_api_error(post(), 500)
    core.geometry.export_error = MemoryError()
    assert_api_error(post(), 507)
    core.geometry.export_error = None

    core.geometry.dxf = b""
    assert_api_error(post(), 500)
    core.geometry.dxf = "not bytes"
    assert_api_error(post(), 500)
    core.geometry.dxf = DEFAULT_DXF
    assert post().status == 200


def test_export_cache_uses_lru_eviction(server: app.DxfHTTPServer, core: SimpleNamespace) -> None:
    server.results = app.ResultCache(2)
    first = trace_success(server)["id"]
    second = trace_success(server)["id"]

    # 导出 first 会刷新它的最近使用时间。
    ok_first = http_request(
        server, "POST", "/api/export", json_body={"id": first, "width": 100, "height": 60}
    )
    assert ok_first.status == 200
    third = trace_success(server)["id"]

    expired = http_request(
        server, "POST", "/api/export", json_body={"id": second, "width": 100, "height": 60}
    )
    assert_api_error(expired, 404)
    for cached_id in (first, third):
        response = http_request(
            server, "POST", "/api/export", json_body={"id": cached_id, "width": 100, "height": 60}
        )
        assert response.status == 200


# ---------------------------------------------------------------------------
# 并发限流、保活与空闲自动退出
# ---------------------------------------------------------------------------
def test_busy_returns_503_while_ping_stays_responsive(
    server: app.DxfHTTPServer, core: SimpleNamespace
) -> None:
    server.job_wait_seconds = 0.15
    started = threading.Event()
    release = threading.Event()
    original_trace = core.tracing.trace
    payload = {"image": solid_png_data_url()}

    def gated_trace(rgb: np.ndarray, params: dict[str, Any]):
        started.set()
        assert release.wait(5.0), "测试未释放第一个转换任务"
        return original_trace(rgb, params)

    core.tracing.trace = gated_trace  # type: ignore[method-assign]
    first_result: dict[str, HttpResponse] = {}

    def run_first() -> None:
        first_result["response"] = http_request(server, "POST", "/api/trace", json_body=payload)

    first_thread = threading.Thread(target=run_first)
    first_thread.start()
    assert started.wait(2.0), "第一个转换任务未进入 trace"

    ping = http_request(server, "POST", "/api/ping", json_body={}, timeout=2.0)
    assert ping.status == 200 and ping.json() == {"ok": True}

    begin = time.monotonic()
    busy = http_request(server, "POST", "/api/trace", json_body=payload, timeout=5.0)
    elapsed = time.monotonic() - begin
    message = assert_api_error(busy, 503)
    assert "正忙" in message
    assert elapsed >= 0.10, f"排队等待时间过短: {elapsed}"

    release.set()
    first_thread.join(timeout=5.0)
    assert not first_thread.is_alive()
    assert "response" in first_result and first_result["response"].status == 200

    after = trace_success(server, image=solid_png_data_url())
    assert after["id"]


def test_job_slot_is_released_after_errors(
    server: app.DxfHTTPServer, core: SimpleNamespace
) -> None:
    server.job_wait_seconds = 0.2
    core.tracing.error = RuntimeError("trace boom")
    assert_api_error(
        http_request(server, "POST", "/api/trace", json_body={"image": solid_png_data_url()}), 500
    )
    core.tracing.error = None

    core.geometry.export_error = RuntimeError("export boom")
    record_id = trace_success(server)["id"]
    assert_api_error(
        http_request(
            server, "POST", "/api/export", json_body={"id": record_id, "width": 20, "height": 30}
        ),
        500,
    )
    core.geometry.export_error = None
    ok = http_request(
        server, "POST", "/api/export", json_body={"id": record_id, "width": 20, "height": 30}
    )
    assert ok.status == 200
    assert trace_success(server)["id"]


def test_idle_server_exits_without_activity(web_root: Path) -> None:
    begin = time.monotonic()
    with managed_server(idle_timeout=0.3) as (server, thread):
        thread.join(timeout=3.0)
        elapsed = time.monotonic() - begin
        assert not thread.is_alive(), "空闲超时后 HTTP 线程应已退出"
        assert server.idle_expired is True
        assert elapsed >= 0.2
    # 正常退出后仍能创建新的服务实例。
    with managed_server() as (new_server, new_thread):
        assert new_thread.is_alive()
        assert new_server.server_address[1] > 0


def test_ping_activity_keeps_server_alive_then_idle_exits(web_root: Path) -> None:
    with managed_server(idle_timeout=0.8) as (server, thread):
        begin = time.monotonic()
        for _ in range(5):
            time.sleep(0.2)
            ping = http_request(server, "POST", "/api/ping", json_body={})
            assert ping.status == 200 and thread.is_alive()
        # 多次 ping 总时长约 1.0 秒，已超过 0.8 秒的空闲阈值；服务应仍存活。
        assert time.monotonic() - begin > 0.8
        thread.join(timeout=3.0)
        assert not thread.is_alive()
        assert server.idle_expired is True


# ---------------------------------------------------------------------------
# 启动器、浏览器与退出清理
# ---------------------------------------------------------------------------
def test_launch_browser_uses_webbrowser_and_handles_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    def fake_open(url: str, **kwargs: Any) -> bool:
        captured["url"] = url
        captured["kwargs"] = kwargs
        return True

    monkeypatch.setattr(app.webbrowser, "open", fake_open)
    assert app.launch_browser("http://127.0.0.1:12345/") is True
    assert captured == {
        "url": "http://127.0.0.1:12345/",
        "kwargs": {"new": 2, "autoraise": True},
    }

    def boom(*args: Any, **kwargs: Any) -> bool:
        raise RuntimeError("没有可用浏览器")

    monkeypatch.setattr(app.webbrowser, "open", boom)
    assert app.launch_browser("http://127.0.0.1:12345/") is False


def test_browser_error_and_windows_message_box(monkeypatch: pytest.MonkeyPatch) -> None:
    shown: dict[str, Any] = {}

    def fake_show(message: str, title: str = app.APP_TITLE, *, error: bool = False) -> None:
        shown.update(message=message, title=title, error=error)

    with monkeypatch.context() as patch:
        patch.setattr(app, "show_message", fake_show)
        app.show_browser_error("http://127.0.0.1:4321/")
    assert "未能自动打开默认浏览器" in shown["message"]
    assert "http://127.0.0.1:4321/" in shown["message"]
    assert "自动退出" in shown["message"]
    assert shown["title"] == app.APP_TITLE and shown["error"] is True

    calls: list[tuple[str, str, int]] = []

    def fake_box(message: str, title: str, flags: int) -> int:
        calls.append((message, title, flags))
        return 1

    monkeypatch.setattr(app, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(app, "_win_message_box", fake_box)
    app.show_message("发生错误", "标题", error=True)
    app.show_message("普通提示", error=False)
    assert calls[0][0] == "发生错误" and calls[0][1] == "标题"
    assert calls[0][2] & 0x10 and calls[0][2] & 0x10000
    assert calls[1][0] == "普通提示" and calls[1][1] == app.APP_TITLE
    assert calls[1][2] & 0x40 and not (calls[1][2] & 0x10)


def test_main_missing_index_shows_message_and_returns_2(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    empty_web = tmp_path / "empty-web"
    empty_web.mkdir()
    monkeypatch.setattr(app, "WEB_ROOT", empty_web)
    messages: list[dict[str, Any]] = []
    monkeypatch.setattr(
        app,
        "show_message",
        lambda message, title=app.APP_TITLE, **kwargs: messages.append(
            {"message": message, "title": title, **kwargs}
        ),
    )

    def forbidden_make_server(port: int = 0):
        raise AssertionError("缺少界面资源时不应创建服务")

    monkeypatch.setattr(app, "make_server", forbidden_make_server)
    assert app.main(["--no-browser", "--port", "0"]) == 2
    assert len(messages) == 1
    assert "web/index.html" in messages[0]["message"]
    assert messages[0]["error"] is True


def test_main_bind_failure_shows_message_and_returns_1(
    web_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ports: list[int] = []
    messages: list[dict[str, Any]] = []

    def failing_make_server(port: int = 0):
        ports.append(port)
        raise OSError("端口被占用")

    monkeypatch.setattr(app, "make_server", failing_make_server)
    monkeypatch.setattr(
        app,
        "show_message",
        lambda message, title=app.APP_TITLE, **kwargs: messages.append(
            {"message": message, "title": title, **kwargs}
        ),
    )
    assert app.main(["--no-browser", "--port", "54321"]) == 1
    assert ports == [54321]
    assert len(messages) == 1
    assert "无法启动本地服务" in messages[0]["message"]
    assert "54321" in messages[0]["message"]
    assert messages[0]["error"] is True


def test_main_no_browser_serves_and_closes_without_opening_browser(
    web_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeServer(block=False)
    created: list[int] = []

    def fake_make_server(port: int = 0):
        created.append(port)
        return fake

    monkeypatch.setattr(app, "make_server", fake_make_server)
    monkeypatch.setattr(
        app, "launch_browser", lambda url: (_ for _ in ()).throw(AssertionError("不应打开浏览器"))
    )
    messages: list[Any] = []
    monkeypatch.setattr(app, "show_message", lambda *args, **kwargs: messages.append((args, kwargs)))

    assert app.main(["--no-browser", "--port", "0"]) == 0
    assert created == [0]
    assert fake.serve_called is True and fake.poll_intervals
    assert fake.closed is True
    assert messages == []


def test_main_opens_browser_url_and_cleans_up_after_server_exit(
    web_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeServer(block=True)
    monkeypatch.setattr(app, "make_server", lambda port=0: fake)
    opened: list[str] = []

    def fake_launch(url: str) -> bool:
        opened.append(url)
        fake.stop_event.set()
        return True

    monkeypatch.setattr(app, "launch_browser", fake_launch)
    monkeypatch.setattr(
        app,
        "show_browser_error",
        lambda url: (_ for _ in ()).throw(AssertionError("成功打开浏览器时不应报错")),
    )
    assert app.main(["--port", "0"]) == 0
    assert opened == ["http://127.0.0.1:54321/"]
    assert fake.serve_called is True and fake.started.is_set()
    assert fake.closed is True
    assert fake.shutdown_called is False  # 线程已自行退出，不需要强制 shutdown


def test_main_browser_failure_shows_manual_url_and_cleans_up(
    web_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeServer(block=True)
    monkeypatch.setattr(app, "make_server", lambda port=0: fake)
    monkeypatch.setattr(app, "launch_browser", lambda url: False)
    errors: list[str] = []

    def fake_error(url: str) -> None:
        errors.append(url)
        fake.stop_event.set()  # 模拟用户关闭错误提示后，后台看门狗/退出流程继续

    monkeypatch.setattr(app, "show_browser_error", fake_error)
    assert app.main([]) == 0
    assert errors == ["http://127.0.0.1:54321/"]
    assert fake.closed is True
    assert fake.started.is_set()


def test_main_keyboard_interrupt_shuts_down_and_closes(
    web_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeServer(block=True)
    monkeypatch.setattr(app, "make_server", lambda port=0: fake)

    def interrupted(url: str) -> bool:
        raise KeyboardInterrupt()

    monkeypatch.setattr(app, "launch_browser", interrupted)
    assert app.main([]) == 0
    assert fake.closed is True
    assert fake.shutdown_called is True
    assert fake.stop_event.is_set()
