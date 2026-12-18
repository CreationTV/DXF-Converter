#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""切图工坊本地 Web 服务与启动器。

只在本机回环地址提供服务；页面资源、转换和 DXF 导出都在本机完成，不访问外网。
"""

from __future__ import annotations

import argparse
import base64
import binascii
import ctypes
import importlib
import io
import json
import math
import os
import re
import secrets
import sys
import threading
import time
import traceback
import webbrowser
from collections import OrderedDict
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional
from urllib.parse import unquote, urlsplit

import numpy as np
from PIL import Image, ImageOps, UnidentifiedImageError

# 核心转换模块由其它模块负责；独立测试本模块时允许它们稍后才落盘。
try:
    import tracing
except ImportError:  # pragma: no cover - 独立测试环境
    tracing = None  # type: ignore[assignment]
try:
    import geometry
except ImportError:  # pragma: no cover - 独立测试环境
    geometry = None  # type: ignore[assignment]


APP_TITLE = "切图工坊"
LOOPBACK_HOST = "127.0.0.1"

# ---- 限额与运行参数 -------------------------------------------------------
MAX_WORK_IMAGE_SIDE = 3000        # 工作图像长边上限（采样后的像素）
PREVIEW_MAX_SIDE = 1200           # 返回前端的原图缩略图长边上限
MAX_IMAGE_PIXELS = 50_000_000     # 解码前检查的像素上限，避免超大位图耗尽内存
MAX_IMAGE_BYTES = 45 * 1024 * 1024
MAX_REQUEST_BYTES = 64 * 1024 * 1024
CACHE_CAPACITY = 8                # 最近转换结果条数
MAX_CONCURRENT_JOBS = 1           # 转换/导出共用工作槽，单用户按顺序处理
JOB_WAIT_TIMEOUT = 30.0           # 排队等待秒数，超时返回 503
IDLE_TIMEOUT_SECONDS = 15 * 60    # 无页面活动 15 分钟后自动退出
BOUNDS_EPSILON = 1e-9

# Pillow 自身的炸弹保护设在两倍上限；我们会在 load() 前按 MAX_IMAGE_PIXELS 精确拒绝。
Image.MAX_IMAGE_PIXELS = max(int(Image.MAX_IMAGE_PIXELS or 0), MAX_IMAGE_PIXELS * 2)

# 测试可覆盖为临时目录；正式运行时为资源根目录下的 web/。
WEB_ROOT: Optional[Path] = None

DEFAULT_PARAMS: dict[str, Any] = {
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
VALID_MODES = ("centerline", "outline", "color")
SUPPORTED_FORMATS_TEXT = "PNG、JPEG、BMP、WebP、TIFF、GIF"
ALLOWED_FORMATS = frozenset(("PNG", "JPEG", "BMP", "WEBP", "TIFF", "GIF"))
DATA_URL_RE = re.compile(r"data:image/[A-Za-z0-9.+-]+;base64,", re.IGNORECASE)

STATIC_MIME = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".ico": "image/x-icon",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".ttf": "font/ttf",
    ".wasm": "application/wasm",
}
HTML_CSP = (
    "default-src 'self'; img-src 'self' data: blob:; "
    "style-src 'self' 'unsafe-inline'; "
    "script-src 'self' 'unsafe-inline' blob:; connect-src 'self'; "
    "font-src 'self' data:; worker-src 'self' blob:; "
    "object-src 'none'; base-uri 'self'; frame-ancestors 'none'; form-action 'self'"
)
SECURITY_HEADERS = (
    ("X-Content-Type-Options", "nosniff"),
    ("X-Frame-Options", "DENY"),
    ("Referrer-Policy", "no-referrer"),
    ("Cross-Origin-Resource-Policy", "same-origin"),
)


class ApiError(Exception):
    """携带 HTTP 状态码和面向用户的中文原因。"""

    def __init__(self, status: int, message: str, *, close: bool = False) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.close = close


def _core_module(name: str) -> Any:
    """延迟取得 tracing/geometry；若已注入（测试）则直接使用注入对象。"""
    module = globals().get(name)
    if module is None:
        try:
            module = importlib.import_module(name)
        except Exception as exc:  # 缺模块或依赖错误都转成服务端 500
            raise RuntimeError(f"核心模块 {name} 不可用") from exc
        globals()[name] = module
    return module


def resource_root() -> Path:
    """打包(onefile)时资源解压在 sys._MEIPASS；源码运行时在 app.py 所在目录。"""
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        return Path(meipass).resolve()
    return Path(__file__).resolve().parent


def get_web_root() -> Path:
    if WEB_ROOT is not None:
        return Path(WEB_ROOT)
    return resource_root() / "web"


# ---- 参数与数值校验 -------------------------------------------------------
def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_finite_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def normalize_params(raw: Any) -> dict[str, Any]:
    """合并默认参数并严格校验范围；返回全新 dict，供 trace/fit_paths 共用。"""
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ApiError(400, "params 必须是 JSON 对象")

    params: dict[str, Any] = dict(DEFAULT_PARAMS)

    if "mode" in raw:
        mode = raw["mode"]
        if not isinstance(mode, str) or mode not in VALID_MODES:
            raise ApiError(400, "mode 必须是 centerline、outline 或 color")
        params["mode"] = mode

    if "threshold" in raw:
        value = raw["threshold"]
        if not _is_int(value) or not (value == 0 or 1 <= value <= 254):
            raise ApiError(400, "threshold 必须为 0（自动）或 1–254 的整数")
        params["threshold"] = value

    if "invert" in raw:
        value = raw["invert"]
        if not isinstance(value, bool):
            raise ApiError(400, "invert 必须是布尔值")
        params["invert"] = value

    def _int_range(key: str, low: int, high: int, label: str) -> None:
        if key not in raw:
            return
        value = raw[key]
        if not _is_int(value) or not (low <= value <= high):
            raise ApiError(400, f"{key}（{label}）必须是 {low}–{high} 的整数")
        params[key] = value

    _int_range("denoise", 0, 5000, "最小连通域面积 px²")
    _int_range("gap", 0, 50, "断线搭桥距离 px")
    _int_range("prune", 0, 100, "短毛刺长度 px")
    _int_range("colors", 2, 16, "颜色数，含背景")
    _int_range("smooth", 0, 5, "平滑程度")

    if "tolerance" in raw:
        value = raw["tolerance"]
        if not _is_finite_number(value) or not (0.1 <= float(value) <= 10.0):
            raise ApiError(400, "tolerance 必须是 0.1–10 之间的数字（像素）")
        params["tolerance"] = float(value)

    if "arcs" in raw:
        value = raw["arcs"]
        if not isinstance(value, bool):
            raise ApiError(400, "arcs 必须是布尔值")
        params["arcs"] = value

    return params


def _validate_export_dimension(label: str, value: Any) -> float:
    if not _is_finite_number(value):
        raise ApiError(400, f"{label}必须是数字，单位为 mm")
    number = float(value)
    if number < 0:
        raise ApiError(400, f"{label}不能为负数，单位为 mm")
    if number > 100000.0:
        raise ApiError(400, f"{label}不能超过 100000 mm")
    return number


def _coerce_bounds(bounds: Any) -> list[float]:
    if not isinstance(bounds, (list, tuple)) or len(bounds) != 4:
        raise ValueError("bounds 必须是四个数字")
    values: list[float] = []
    for value in bounds:
        if not _is_finite_number(value):
            raise ValueError("bounds 含非有限数字")
        values.append(float(value))
    if values[2] < values[0] or values[3] < values[1]:
        raise ValueError("bounds 上下界顺序错误")
    return values


# ---- 图片读入 -------------------------------------------------------------
def decode_image_data(image: Any) -> bytes:
    """解析 data:image/...;base64 并返回位图字节，不解码像素。"""
    if not isinstance(image, str) or not image.strip():
        raise ApiError(400, "图片数据为空，请重新选择图片")
    match = DATA_URL_RE.match(image)
    if match is None:
        raise ApiError(400, "图片数据格式无效，应为 data:image/...;base64,...")
    payload = re.sub(r"\s+", "", image[match.end():])
    if not payload:
        raise ApiError(400, "图片数据为空，请重新选择图片")

    # 在真正 b64decode 之前先按长度做粗检，避免无谓的大块内存分配。
    estimated = (len(payload) * 3) // 4
    if estimated > MAX_IMAGE_BYTES + 3:
        raise ApiError(413, f"图片文件过大，最大支持 {MAX_IMAGE_BYTES // (1024 * 1024)} MB")
    try:
        data = base64.b64decode(payload, validate=True)
    except (binascii.Error, ValueError):
        raise ApiError(400, "图片数据不是有效的 Base64 编码")
    if not data:
        raise ApiError(400, "图片数据为空，请重新选择图片")
    if len(data) > MAX_IMAGE_BYTES:
        raise ApiError(413, f"图片文件过大，最大支持 {MAX_IMAGE_BYTES // (1024 * 1024)} MB")
    return data


def _image_has_alpha(img: Image.Image) -> bool:
    if img.mode in ("RGBA", "LA", "PA", "RGBa", "La"):
        return True
    return "transparency" in img.info


def _to_rgb_over_white(img: Image.Image) -> Image.Image:
    """把任意受支持模式的位图转成 RGB；有透明像素时合成到纯白底。"""
    mode = img.mode
    if _image_has_alpha(img):
        rgba = img if mode == "RGBA" else img.convert("RGBA")
        rgb = rgba.convert("RGB")
        alpha = rgba.getchannel("A")
        transparency = alpha.point(lambda value: 255 - value)
        rgb.paste((255, 255, 255), mask=transparency)
        return rgb

    if mode in ("I;16", "I;16L", "I;16B", "I;16N", "I"):
        array = np.asarray(img)
        if mode == "I":
            array = np.clip(array, 0, 255)
        else:
            array = array.astype(np.uint32) >> 8
        return Image.fromarray(array.astype(np.uint8), mode="L").convert("RGB")

    if mode == "RGB":
        return img.copy()
    return img.convert("RGB")


def load_working_image(data: bytes) -> tuple[np.ndarray, list[str]]:
    """解码首帧、纠正 EXIF、透明合成白色、长边采样到 3000px，返回 RGB 与提示。"""
    if not data:
        raise ApiError(400, "图片数据为空，请重新选择图片")
    warnings: list[str] = []
    try:
        with Image.open(io.BytesIO(data)) as opened:
            fmt = (opened.format or "").upper()
            if fmt not in ALLOWED_FORMATS:
                raise ApiError(400, f"不支持的图片格式，仅支持 {SUPPORTED_FORMATS_TEXT}")
            width, height = opened.size
            if width <= 0 or height <= 0:
                raise ApiError(400, "图片尺寸无效")
            pixels = width * height
            if pixels > MAX_IMAGE_PIXELS:
                raise ApiError(
                    413,
                    f"图片尺寸过大（{width}×{height}，共 {pixels:,} 像素），"
                    f"最大支持 {MAX_IMAGE_PIXELS:,} 像素",
                )

            try:
                opened.seek(0)  # GIF/WebP/TIFF 多帧时只取首帧
            except (EOFError, AttributeError):
                pass
            opened.load()

            # 先纠正 EXIF 方向（手机照片等），后续尺寸和坐标全部以纠正后的方向为准。
            orientation = 1
            try:
                orientation = opened.getexif().get(0x0112, 1)
            except Exception:
                orientation = 1
            img: Image.Image = opened
            if orientation not in (None, 1):
                try:
                    transposed = ImageOps.exif_transpose(opened)
                    if transposed is not None:
                        img = transposed
                except Exception:
                    img = opened

            rgb_img = _to_rgb_over_white(img)
            original_w, original_h = rgb_img.size
            max_side = max(original_w, original_h)
            if max_side > MAX_WORK_IMAGE_SIDE:
                scale = MAX_WORK_IMAGE_SIDE / float(max_side)
                new_w = min(MAX_WORK_IMAGE_SIDE, max(1, int(round(original_w * scale))))
                new_h = min(MAX_WORK_IMAGE_SIDE, max(1, int(round(original_h * scale))))
                rgb_img = rgb_img.resize((new_w, new_h), Image.Resampling.LANCZOS)
                warnings.append(
                    f"原图尺寸为 {original_w}×{original_h}px，已等比缩小为 {new_w}×{new_h}px"
                    f"（长边上限 {MAX_WORK_IMAGE_SIDE}px），参数按缩小后的像素计算。"
                )

            rgb = np.array(rgb_img, dtype=np.uint8, copy=True)
            if rgb.ndim != 3 or rgb.shape[2] != 3:
                raise ApiError(500, "图片颜色转换失败，请更换图片后重试")
            return rgb, warnings
    except ApiError:
        raise
    except Image.DecompressionBombError:
        raise ApiError(413, "图片尺寸过大，超过可安全解码的上限")
    except Image.DecompressionBombWarning:
        raise ApiError(413, "图片尺寸过大，超过可安全解码的上限")
    except MemoryError:
        raise ApiError(507, "图片过大，内存不足，请缩小图片后重试")
    except UnidentifiedImageError:
        raise ApiError(400, f"无法识别图片格式，仅支持 {SUPPORTED_FORMATS_TEXT}")
    except (OSError, ValueError, SyntaxError, EOFError, OverflowError):
        raise ApiError(400, "图片解码失败，文件可能已损坏或不完整")
    except Exception:
        _log_exception("图片解码异常")
        raise ApiError(500, "图片解码失败，请更换图片后重试")


def make_preview(rgb: np.ndarray) -> str:
    """把工作图（处理前）缩成等比例 PNG data URL。"""
    image = Image.fromarray(rgb, mode="RGB")
    width, height = image.size
    max_side = max(width, height)
    if max_side > PREVIEW_MAX_SIDE:
        scale = PREVIEW_MAX_SIDE / float(max_side)
        image = image.resize(
            (max(1, int(round(width * scale))), max(1, int(round(height * scale)))),
            Image.Resampling.LANCZOS,
        )
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")


# ---- 结果缓存 -------------------------------------------------------------
@dataclass(frozen=True)
class TraceRecord:
    id: str
    paths: list[Any]
    bounds: tuple[float, float, float, float]


class ResultCache:
    """按最近使用顺序保存少量转换结果；导出只接受缓存中的 id。"""

    def __init__(self, capacity: int) -> None:
        self.capacity = max(1, int(capacity))
        self._items: "OrderedDict[str, TraceRecord]" = OrderedDict()
        self._lock = threading.Lock()

    def put(self, record: TraceRecord) -> None:
        with self._lock:
            self._items[record.id] = record
            self._items.move_to_end(record.id)
            while len(self._items) > self.capacity:
                self._items.popitem(last=False)

    def get(self, key: str) -> Optional[TraceRecord]:
        with self._lock:
            record = self._items.get(key)
            if record is not None:
                self._items.move_to_end(key)
            return record

    def clear(self) -> None:
        with self._lock:
            self._items.clear()


# ---- HTTP 服务 ------------------------------------------------------------
def _local_authority_sets(port: int) -> tuple[frozenset[str], frozenset[str]]:
    """返回允许的 Host 与 Origin；端口 80 按浏览器规则省略默认端口。"""
    hosts = ("127.0.0.1", "localhost")
    if port == 80:
        allowed_hosts = frozenset(hosts) | frozenset(f"{host}:80" for host in hosts)
        allowed_origins = frozenset(f"http://{host}" for host in hosts) | frozenset(
            f"http://{host}:80" for host in hosts
        )
    else:
        allowed_hosts = frozenset(f"{host}:{port}" for host in hosts)
        allowed_origins = frozenset(f"http://{host}:{port}" for host in hosts)
    return allowed_hosts, allowed_origins


class DxfHTTPServer(ThreadingHTTPServer):
    """只绑定回环地址；请求并发由线程处理，重任务由工作槽限流。"""

    daemon_threads = True
    block_on_close = False
    # Windows 上 SO_REUSEADDR 语义允许不受控的重复绑定，显式端口冲突应报错。
    allow_reuse_address = os.name != "nt"

    def __init__(
        self,
        server_address: tuple[str, int],
        RequestHandlerClass: type[BaseHTTPRequestHandler],
        *,
        idle_timeout: Optional[float] = None,
    ) -> None:
        self.idle_timeout = float(IDLE_TIMEOUT_SECONDS if idle_timeout is None else idle_timeout)
        self.last_activity = time.monotonic()
        self._activity_lock = threading.Lock()
        self._serving = threading.Event()
        self._stop_monitor = threading.Event()
        self.idle_expired = False
        super().__init__(server_address, RequestHandlerClass)
        port = int(self.server_address[1])
        self.allowed_hosts, self.allowed_origins = _local_authority_sets(port)
        self.results = ResultCache(CACHE_CAPACITY)
        self.jobs = threading.BoundedSemaphore(max(1, int(MAX_CONCURRENT_JOBS)))
        self.job_wait_seconds = max(0.0, float(JOB_WAIT_TIMEOUT))

    def touch(self) -> None:
        with self._activity_lock:
            self.last_activity = time.monotonic()

    def wait_until_serving(self, timeout: Optional[float] = None) -> bool:
        return self._serving.wait(timeout)

    def _idle_monitor(self) -> None:
        while True:
            timeout = max(0.0, float(self.idle_timeout))
            poll = max(0.02, min(0.5, timeout / 4.0 if timeout > 0 else 0.02))
            if self._stop_monitor.wait(poll):
                return
            if not self._serving.is_set():
                return
            with self._activity_lock:
                idle_for = time.monotonic() - self.last_activity
            if idle_for >= timeout and self._serving.is_set():
                self.idle_expired = True
                try:
                    self.shutdown()
                except Exception:
                    pass
                return

    def serve_forever(self, poll_interval: float = 0.5) -> None:
        """启动空闲看门狗；无活动超时后主动 shutdown，让主线程自然退出。"""
        self.idle_expired = False
        self.touch()
        self._stop_monitor.clear()
        self._serving.set()
        monitor = threading.Thread(
            target=self._idle_monitor, name="dxf-idle-monitor", daemon=True
        )
        monitor.start()
        try:
            super().serve_forever(poll_interval=poll_interval)
        finally:
            self._serving.clear()
            self._stop_monitor.set()
            monitor.join(timeout=1.0)


class AppHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "DXFConverter/1.0"
    sys_version = ""
    timeout = 30  # 空闲 keep-alive 连接不长期占用线程
    server: DxfHTTPServer

    # 不在控制台打印访问日志；--windowed 下 stdout/stderr 可能为 None。
    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _log_exception(self, context: str) -> None:
        stream = sys.stderr
        if stream is None:
            return
        try:
            stream.write(f"[app] {context}\n")
            traceback.print_exc(file=stream)
            stream.flush()
        except Exception:
            pass

    def _send_bytes(
        self,
        status: int,
        body: bytes,
        content_type: str,
        *,
        extra_headers: Optional[dict[str, str]] = None,
        close: bool = False,
        head_only: bool = False,
    ) -> None:
        # HTTP/0.9（含请求行非法的降级状态）下 send_response/send_header
        # 不会输出任何内容；所有响应（包括错误信封）统一提升为 HTTP/1.0。
        if getattr(self, "request_version", "HTTP/0.9") in ("", "HTTP/0.9"):
            self.request_version = "HTTP/1.0"
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for name, value in SECURITY_HEADERS:
                self.send_header(name, value)
            if content_type.startswith("text/html"):
                self.send_header("Content-Security-Policy", HTML_CSP)
            if extra_headers:
                for name, value in extra_headers.items():
                    self.send_header(name, value)
            if close:
                self.send_header("Connection", "close")
                self.close_connection = True
            self.end_headers()
            if not head_only and body:
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            self.close_connection = True

    def _send_json(
        self,
        status: int,
        payload: Any,
        *,
        close: bool = False,
        head_only: bool = False,
        extra_headers: Optional[dict[str, str]] = None,
    ) -> None:
        try:
            body = json.dumps(
                payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False
            ).encode("utf-8")
        except (TypeError, ValueError):
            status = 500
            body = '{"error":"服务器响应生成失败，请稍后重试"}'.encode("utf-8")
        self._send_bytes(
            status,
            body,
            "application/json; charset=utf-8",
            extra_headers=extra_headers,
            close=close,
            head_only=head_only,
        )

    def _send_api_error(
        self,
        status: int,
        message: str,
        *,
        close: bool = False,
        head_only: bool = False,
        extra_headers: Optional[dict[str, str]] = None,
    ) -> None:
        self._send_json(
            status,
            {"error": message},
            close=close,
            head_only=head_only,
            extra_headers=extra_headers,
        )

    def send_error(self, code: int, message: Optional[str] = None, explain: Optional[str] = None) -> None:
        reasons = {
            400: "请求格式无效",
            404: "资源不存在",
            405: "不支持的请求方法",
            411: "请求缺少必要长度信息",
            413: "请求内容过大",
            414: "请求地址过长",
            431: "请求头过大",
            500: "服务器内部错误",
            501: "不支持该请求方式",
            505: "不支持的 HTTP 版本",
        }
        reason = reasons.get(code, f"请求失败（状态码 {code}）")
        # 请求行无法解析时，BaseHTTPRequestHandler 仍停留在默认的
        # HTTP/0.9；该模式下 send_response/send_header 不会写出状态行与
        # 响应头，客户端只能收到一段没有 HTTP 信封的 JSON。错误响应必须
        # 显式改用 HTTP/1.x，再由我们自己补上 Connection: close。
        if getattr(self, "request_version", "HTTP/0.9") in ("", "HTTP/0.9"):
            self.request_version = "HTTP/1.0"
        self._send_json(code, {"error": reason}, close=True)

    def _guard(self) -> bool:
        host = (self.headers.get("Host") or "").strip().lower()
        if host not in self.server.allowed_hosts:
            self._send_api_error(403, "拒绝访问：只允许通过本机回环地址访问服务", close=True)
            return False

        sec_fetch_site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if sec_fetch_site and sec_fetch_site not in ("same-origin", "none"):
            self._send_api_error(403, "拒绝跨站请求", close=True)
            return False

        origin = self.headers.get("Origin")
        if origin is not None and origin.strip().lower() not in self.server.allowed_origins:
            self._send_api_error(403, "拒绝跨站请求：来源校验失败", close=True)
            return False
        return True

    def _touch(self) -> None:
        self.server.touch()

    def _request_path(self) -> str:
        raw = self.path or ""
        if not raw.startswith("/"):
            raise ApiError(400, "请求地址无效", close=True)
        try:
            return urlsplit(raw).path
        except ValueError:
            raise ApiError(400, "请求地址无效", close=True)

    # ---- 静态资源 ---------------------------------------------------------
    def _resolve_static(self, path: str) -> Optional[tuple[Path, str]]:
        if path == "/":
            parts = ["index.html"]
        else:
            try:
                decoded = unquote(path, encoding="utf-8", errors="strict")
            except (UnicodeDecodeError, ValueError):
                return None
            if not decoded.startswith("/"):
                return None
            # 反斜杠、盘符/ADS 冒号、NUL 一律拒绝；所有段必须是最普通的单级名字。
            if "\x00" in decoded or "\\" in decoded or ":" in decoded:
                return None
            rel = decoded[1:]
            if not rel:
                return None
            parts = rel.split("/")
            if any(part in ("", ".", "..") for part in parts):
                return None

        try:
            root = get_web_root().resolve(strict=True)
        except (OSError, RuntimeError):
            return None
        if not root.is_dir():
            return None
        try:
            candidate = root.joinpath(*parts).resolve(strict=True)
            candidate.relative_to(root)
        except (OSError, RuntimeError, ValueError):
            return None
        if not candidate.is_file():
            return None
        content_type = STATIC_MIME.get(candidate.suffix.lower())
        if content_type is None:
            return None
        return candidate, content_type

    def _serve_static(self, path: str, *, head_only: bool = False) -> None:
        resolved = self._resolve_static(path)
        if resolved is None:
            self._send_api_error(404, "资源不存在", head_only=head_only)
            return
        file_path, content_type = resolved
        try:
            body = file_path.read_bytes()
        except OSError:
            self._send_api_error(404, "资源不存在", head_only=head_only)
            return
        self._send_bytes(200, body, content_type, head_only=head_only)

    # ---- 请求体 -----------------------------------------------------------
    def _read_json(self) -> dict[str, Any]:
        content_type = self.headers.get("Content-Type") or ""
        media_type = content_type.split(";", 1)[0].strip().lower()
        if media_type != "application/json":
            # 尚未读取请求体，必须关闭连接，避免把剩余字节当作下一个请求。
            raise ApiError(415, "请求必须使用 application/json 格式", close=True)

        for transfer_value in self.headers.get_all("Transfer-Encoding") or []:
            transfer_encoding = transfer_value.strip().lower()
            if transfer_encoding and transfer_encoding != "identity":
                raise ApiError(501, "不支持分块传输的请求", close=True)

        length_values = self.headers.get_all("Content-Length") or []
        if not length_values:
            raise ApiError(411, "请求缺少 Content-Length", close=True)
        normalized = {value.strip() for value in length_values}
        if len(normalized) != 1:
            raise ApiError(400, "Content-Length 请求头无效", close=True)
        length_text = next(iter(normalized))
        if not re.fullmatch(r"[0-9]+", length_text):
            raise ApiError(400, "Content-Length 请求头无效", close=True)
        # 先限制位数再转整数，避免超长数字串触发 int() 的 ValueError 并变成 500。
        if len(length_text) > 16:
            raise ApiError(400, "Content-Length 请求头无效", close=True)
        length = int(length_text)
        if length > MAX_REQUEST_BYTES:
            raise ApiError(
                413,
                f"请求内容过大，最大支持 {MAX_REQUEST_BYTES // (1024 * 1024)} MB",
                close=True,
            )
        if length == 0:
            raise ApiError(400, "请求体不能为空")

        try:
            body = self.rfile.read(length)
        except (OSError, ValueError):
            raise ApiError(400, "读取请求体失败", close=True)
        if len(body) != length:
            raise ApiError(400, "请求体不完整", close=True)

        try:
            text = body.decode("utf-8-sig")
        except UnicodeDecodeError:
            raise ApiError(400, "请求体不是有效的 UTF-8 文本")
        try:
            payload = json.loads(text, parse_constant=_reject_json_constant)
        except (json.JSONDecodeError, ValueError, RecursionError):
            raise ApiError(400, "请求体不是有效的 JSON")
        if not isinstance(payload, dict):
            raise ApiError(400, "请求体必须是 JSON 对象")
        return payload

    # ---- 业务处理 ---------------------------------------------------------
    def _handle_ping(self) -> None:
        try:
            self._read_json()
        except ApiError as exc:
            self._send_api_error(exc.status, exc.message, close=exc.close)
            return
        except Exception:
            self._log_exception("保活请求失败")
            self._send_api_error(500, "服务器处理保活请求时发生错误", close=True)
            return
        self._send_json(200, {"ok": True})

    def _handle_trace(self) -> None:
        payload = self._read_json()
        if "image" not in payload:
            raise ApiError(400, "缺少图片数据，请重新选择图片")
        image_data = decode_image_data(payload.get("image"))
        params = normalize_params(payload.get("params"))
        rgb, warnings = load_working_image(image_data)
        height, width = int(rgb.shape[0]), int(rgb.shape[1])

        # 预览必须来自处理前的原图，因此在调用 trace 之前生成。
        preview = make_preview(rgb)

        tracing_module = _core_module("tracing")
        geometry_module = _core_module("geometry")
        try:
            traced = tracing_module.trace(rgb, dict(params))
            if not isinstance(traced, (tuple, list)) or len(traced) != 2:
                raise TypeError("trace 返回值结构错误")
            raw_paths, trace_warnings = traced
        except MemoryError:
            raise ApiError(507, "图像识别时内存不足，请缩小图片或降低参数后重试")
        except Exception:
            self._log_exception("调用 tracing.trace 失败")
            raise ApiError(500, "图像识别失败，请稍后重试")

        if trace_warnings:
            if isinstance(trace_warnings, str):
                warnings.append(trace_warnings)
            else:
                warnings.extend(str(item) for item in trace_warnings)
        if not raw_paths:
            raise ApiError(400, "未识别到可转换的线条或色块，请检查图片、模式或阈值")

        try:
            fitted = geometry_module.fit_paths(raw_paths, dict(params))
        except MemoryError:
            raise ApiError(507, "路径拟合时内存不足，请缩小图片或降低精度后重试")
        except (ValueError, TypeError):
            self._log_exception("调用 geometry.fit_paths 失败（参数或退化路径）")
            raise ApiError(422, "路径拟合失败，图形可能已退化，请调整参数后重试")
        except Exception:
            self._log_exception("调用 geometry.fit_paths 失败")
            raise ApiError(500, "路径拟合失败，请稍后重试")
        if not fitted:
            raise ApiError(400, "未识别到可转换的图形，请检查图片、模式或阈值")

        try:
            bounds = _coerce_bounds(geometry_module.get_bounds(fitted))
        except MemoryError:
            raise ApiError(507, "计算图形边界时内存不足，请缩小图片或降低复杂度后重试")
        except Exception:
            self._log_exception("调用 geometry.get_bounds 失败")
            raise ApiError(500, "计算图形边界失败，请稍后重试")
        if (bounds[2] - bounds[0]) <= BOUNDS_EPSILON and (bounds[3] - bounds[1]) <= BOUNDS_EPSILON:
            raise ApiError(422, "所有路径均已退化为点，无法生成可切割图形；请调整参数后重试")

        record_id = secrets.token_hex(16)
        record = TraceRecord(id=record_id, paths=fitted, bounds=tuple(bounds))  # type: ignore[arg-type]
        self.server.results.put(record)
        self._send_json(
            200,
            {
                "id": record_id,
                "width": width,
                "height": height,
                "preview": preview,
                "paths": fitted,
                "bounds": bounds,
                "warnings": warnings,
            },
        )

    def _handle_export(self) -> None:
        payload = self._read_json()
        record_id = payload.get("id")
        if not isinstance(record_id, str) or not record_id.strip():
            raise ApiError(400, "缺少有效的转换结果编号 id")
        record_id = record_id.strip()
        width = _validate_export_dimension("宽度", payload.get("width"))
        height = _validate_export_dimension("高度", payload.get("height"))
        if width == 0.0 and height == 0.0:
            raise ApiError(400, "宽度和高度不能同时为 0")

        record = self.server.results.get(record_id)
        if record is None:
            raise ApiError(404, "转换结果不存在或已失效，请重新转换图片")

        span_x = record.bounds[2] - record.bounds[0]
        span_y = record.bounds[3] - record.bounds[1]
        if span_x <= BOUNDS_EPSILON:
            if width != 0.0:
                raise ApiError(400, "该图形没有水平长度，宽度只能为 0")
        elif width <= 0.0:
            raise ApiError(400, "宽度必须大于 0，单位为 mm")
        if span_y <= BOUNDS_EPSILON:
            if height != 0.0:
                raise ApiError(400, "该图形没有垂直长度，高度只能为 0")
        elif height <= 0.0:
            raise ApiError(400, "高度必须大于 0，单位为 mm")

        geometry_module = _core_module("geometry")
        try:
            dxf_data = geometry_module.export_dxf(record.paths, width, height)
        except MemoryError:
            raise ApiError(507, "导出时内存不足，请减小尺寸或降低精度后重试")
        except (ValueError, TypeError):
            self._log_exception("调用 geometry.export_dxf 失败（尺寸或退化路径）")
            raise ApiError(422, "导出失败：图形已退化或尺寸无效，请重新转换或调整尺寸")
        except Exception:
            self._log_exception("调用 geometry.export_dxf 失败")
            raise ApiError(500, "导出 DXF 失败，请稍后重试")
        if not isinstance(dxf_data, (bytes, bytearray, memoryview)) or not dxf_data:
            raise ApiError(500, "导出 DXF 失败：未生成有效文件")
        self._send_bytes(200, bytes(dxf_data), "application/dxf")

    def _handle_job(self, path: str) -> None:
        # 先占工作槽再读请求体，使排队期间不把大请求体留在内存里。
        if not self.server.jobs.acquire(timeout=self.server.job_wait_seconds):
            self._send_api_error(503, "服务正忙，正在处理其他转换任务，请稍后重试", close=True)
            return
        try:
            try:
                if path == "/api/trace":
                    self._handle_trace()
                else:
                    self._handle_export()
            except ApiError as exc:
                self._send_api_error(exc.status, exc.message, close=exc.close)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                self.close_connection = True
            except MemoryError:
                self._log_exception("处理请求时内存不足")
                self._send_api_error(507, "内存不足，请缩小图片或降低参数后重试", close=True)
            except Exception:
                self._log_exception("处理请求时发生未预期错误")
                self._send_api_error(500, "服务器处理请求时发生错误，请稍后重试", close=True)
        finally:
            self.server.jobs.release()

    # ---- HTTP 方法 --------------------------------------------------------
    def do_GET(self) -> None:  # noqa: N802
        if not self._guard():
            return
        self._touch()
        try:
            path = self._request_path()
        except ApiError as exc:
            self._send_api_error(exc.status, exc.message, close=exc.close)
            return
        if path == "/api/trace" or path == "/api/export":
            self._send_api_error(
                405, "该接口只接受 POST 请求", extra_headers={"Allow": "POST"}
            )
            return
        if path == "/api/ping":
            self._send_api_error(
                405, "保活接口只接受 POST 请求", extra_headers={"Allow": "POST"}
            )
            return
        self._serve_static(path)

    def do_HEAD(self) -> None:  # noqa: N802
        if not self._guard():
            return
        self._touch()
        try:
            path = self._request_path()
        except ApiError as exc:
            self._send_api_error(exc.status, exc.message, close=exc.close, head_only=True)
            return
        if path in ("/api/trace", "/api/export", "/api/ping"):
            self._send_api_error(
                405,
                "该接口只接受 POST 请求",
                head_only=True,
                extra_headers={"Allow": "POST"},
            )
            return
        self._serve_static(path, head_only=True)

    def do_POST(self) -> None:  # noqa: N802
        if not self._guard():
            return
        self._touch()
        try:
            path = self._request_path()
        except ApiError as exc:
            self._send_api_error(exc.status, exc.message, close=exc.close)
            return
        if path == "/api/ping":
            self._handle_ping()
            return
        if path in ("/api/trace", "/api/export"):
            self._handle_job(path)
            return
        # 未消费请求体就返回，必须要求客户端关闭连接。
        if path == "/" or self._resolve_static(path) is not None:
            self._send_api_error(405, "不支持的请求方法", close=True)
        else:
            self._send_api_error(404, "接口不存在", close=True)

    def _method_not_allowed(self) -> None:
        if not self._guard():
            return
        self._touch()
        self._send_api_error(
            405,
            "不支持的请求方法",
            extra_headers={"Allow": "GET, HEAD, POST"},
            close=True,
        )

    def do_PUT(self) -> None:  # noqa: N802
        self._method_not_allowed()

    def do_DELETE(self) -> None:  # noqa: N802
        self._method_not_allowed()

    def do_PATCH(self) -> None:  # noqa: N802
        self._method_not_allowed()

    def do_OPTIONS(self) -> None:  # noqa: N802
        self._method_not_allowed()


def _reject_json_constant(value: str) -> Any:
    raise ValueError(f"不允许的 JSON 常量: {value}")


# ---- 启动与退出 -----------------------------------------------------------
def launch_browser(url: str) -> bool:
    """尝试用系统默认浏览器打开本机页面；返回是否成功发起。"""
    try:
        return bool(webbrowser.open(url, new=2, autoraise=True))
    except Exception:
        return False


def _win_message_box(message: str, title: str, flags: int) -> int:
    return int(ctypes.windll.user32.MessageBoxW(None, message, title, flags))


def show_message(message: str, title: str = APP_TITLE, *, error: bool = False) -> None:
    """--windowed 没有控制台：Windows 用原生对话框，其他环境退回 stderr。"""
    if os.name == "nt":
        try:
            flags = (0x10 if error else 0x40) | 0x10000  # 图标 + 置前
            _win_message_box(message, title, flags)
            return
        except Exception:
            pass
    stream = sys.stderr
    if stream is not None:
        try:
            stream.write(f"{title}: {message}\n")
            stream.flush()
        except Exception:
            pass


def show_browser_error(url: str) -> None:
    message = (
        "未能自动打开默认浏览器。\n\n"
        "请手动打开浏览器，在地址栏输入下面的本机地址：\n"
        f"{url}\n\n"
        "为避免留下后台服务，本程序在长时间没有页面活动时会自动退出。"
    )
    show_message(message, APP_TITLE, error=True)


def _log_exception(context: str) -> None:
    stream = sys.stderr
    if stream is None:
        return
    try:
        stream.write(f"[app] {context}\n")
        traceback.print_exc(file=stream)
        stream.flush()
    except Exception:
        pass


def _cli_port(text: str) -> int:
    try:
        port = int(text)
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError("端口必须是 0–65535 的整数")
    if not (0 <= port <= 65535):
        raise argparse.ArgumentTypeError("端口必须是 0–65535 的整数")
    return port


class _SafeArgumentParser(argparse.ArgumentParser):
    """窗口化模式下 sys.stderr 可能为 None，避免 argparse 输出帮助/错误时崩溃。"""

    def print_usage(self, file=None) -> None:
        if file is None and sys.stderr is None:
            return
        super().print_usage(file)

    def print_help(self, file=None) -> None:
        if file is None and sys.stderr is None:
            return
        super().print_help(file)

    def error(self, message: str) -> None:
        if sys.stderr is None:
            raise SystemExit(2)
        super().error(message)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = _SafeArgumentParser(
        prog="切图工坊",
        description="本地位图转 DXF 服务（仅监听 127.0.0.1，不访问外网）",
    )
    parser.add_argument(
        "--no-browser", action="store_true", help="不自动打开浏览器（开发、测试或手动访问时使用）"
    )
    parser.add_argument(
        "--port", type=_cli_port, default=0, help="监听端口；0 表示随机端口，仅绑定 127.0.0.1"
    )
    return parser


def make_server(port: int = 0) -> DxfHTTPServer:
    """创建（并绑定）仅监听 127.0.0.1 的 HTTP 服务；port=0 由系统分配随机端口。"""
    if isinstance(port, bool) or not isinstance(port, int) or not (0 <= port <= 65535):
        raise ValueError("端口必须是 0–65535 的整数")
    return DxfHTTPServer((LOOPBACK_HOST, port), AppHandler)


def main(argv: Optional[list[str]] = None) -> int:
    """主入口：启动服务并打开默认浏览器；无活动超时后自动退出。"""
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    web_index = get_web_root() / "index.html"
    if not web_index.is_file():
        show_message(
            "找不到界面资源（web/index.html）。\n请重新下载或完整解压程序后再运行。",
            APP_TITLE,
            error=True,
        )
        return 2

    try:
        server = make_server(args.port)
    except OSError:
        show_message(
            f"无法启动本地服务：端口 {args.port} 可能已被占用，或没有权限监听该端口。\n"
            "请关闭占用该端口的程序后重试。",
            APP_TITLE,
            error=True,
        )
        return 1
    except Exception:
        _log_exception("创建本地服务失败")
        show_message("无法启动本地服务，请重新下载或完整解压程序后再试。", APP_TITLE, error=True)
        return 1

    port = int(server.server_address[1])
    url = f"http://{LOOPBACK_HOST}:{port}/"

    if args.no_browser:
        try:
            server.serve_forever(poll_interval=0.25)
        except KeyboardInterrupt:
            pass
        finally:
            try:
                server.server_close()
            except Exception:
                pass
        return 0

    http_thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": 0.25},
        name="dxf-http-server",
        daemon=False,
    )
    http_thread.start()
    server.wait_until_serving(timeout=3.0)
    try:
        if not launch_browser(url):
            # 弹窗不阻塞 HTTP 线程；看门狗仍会在无活动时结束服务。
            show_browser_error(url)
        http_thread.join()
    except KeyboardInterrupt:
        pass
    finally:
        if http_thread.is_alive():
            try:
                server.shutdown()
            except Exception:
                pass
            http_thread.join(timeout=5.0)
        try:
            server.server_close()
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except Exception:
        _log_exception("程序启动失败")
        show_message("程序启动失败，请重新下载或完整解压程序后再试。", APP_TITLE, error=True)
        raise SystemExit(1)
