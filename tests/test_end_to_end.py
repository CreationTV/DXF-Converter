"""Exercise the production HTTP and CAD paths together, without mocking conversion."""

import base64
import io
import json
import os
import threading
import urllib.request

import ezdxf
from ezdxf import bbox
from PIL import Image, ImageDraw
import pytest


@pytest.fixture(scope="module")
def service():
    # Also run against the packaged EXE with DXF_TEST_URL=http://127.0.0.1:PORT.
    if os.environ.get("DXF_TEST_URL"):
        yield os.environ["DXF_TEST_URL"].rstrip("/")
        return
    from app import make_server
    with make_server(port=0) as server:
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            worker.join(5)


def post(service, route, data):
    req = urllib.request.Request(
        service + "/api/" + route,
        json.dumps(data).encode(),
        headers={"Content-Type": "application/json", "Origin": service},
    )
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=25) as res:
        return res.read()


def trace(service, image, fmt="PNG", **params):
    buf = io.BytesIO()
    image.save(buf, format=fmt)
    data_url = f"data:{Image.MIME[fmt]};base64," + base64.b64encode(buf.getvalue()).decode("ascii")
    result = json.loads(post(service, "trace", {"image": data_url, "params": params}))
    assert result["paths"] and result["preview"].startswith("data:image/")
    assert result["width"] == image.width and result["height"] == image.height
    return result


def export(service, result, width, height):
    payload = post(service, "export", {"id": result["id"], "width": width, "height": height})
    doc = ezdxf.read(io.StringIO(payload.decode("ascii")))
    assert doc.units == ezdxf.units.MM
    audit = doc.audit()
    assert not audit.errors and not audit.fixes, [e.message for e in audit.errors + audit.fixes]
    model = doc.modelspace()
    assert len(model) == len(result["paths"])
    assert all(e.dxftype() == "LWPOLYLINE" for e in model)
    box = bbox.extents(model)
    assert tuple(box.extmin) == pytest.approx((0, 0, 0), abs=0.02)
    assert tuple(box.extmax) == pytest.approx((width, height, 0), abs=0.02)
    return list(model)


@pytest.mark.parametrize("fmt", ["PNG", "JPEG", "WEBP", "BMP", "TIFF", "GIF"])
def test_ring_and_mm_scaling(service, fmt):
    image = Image.new("RGB", (320, 300), "white")
    ImageDraw.Draw(image).ellipse((40, 30, 280, 270), outline="black", width=18)
    result = trace(service, image, fmt)
    assert len(result["paths"]) == 1
    assert result["paths"][0]["closed"]
    x0, y0, x1, y1 = result["bounds"]
    assert (x1 - x0) / (y1 - y0) == pytest.approx(1, abs=0.01)
    [ring] = export(service, result, 105.75, 105.75 * (y1-y0) / (x1-x0))
    assert ring.closed and ring.has_arc
    [ellipse] = export(service, result, 137.25, 58.125)
    assert ellipse.closed and not ellipse.has_arc and len(ellipse) >= 32


def test_single_stroke_gap_and_zero_height(service):
    image = Image.new("RGBA", (480, 70), (0, 0, 0, 0))
    drawing = ImageDraw.Draw(image)
    for x0, x1 in ((25, 220), (225, 450)):
        drawing.line((x0, 35, x1, 35), fill="black", width=15)
    result = trace(service, image, gap=8)
    assert len(result["paths"]) == 1
    [cut] = export(service, result, 210, 0)
    assert not cut.closed and not cut.has_arc
    split = trace(service, image, gap=0)
    assert len(split["paths"]) == 2


def test_holes_and_coordinate_orientation(service):
    image = Image.new("RGB", (450, 300), "white")
    drawing = ImageDraw.Draw(image)
    drawing.rectangle((35, 25, 415, 275), fill="black")
    drawing.ellipse((65, 55, 115, 105), fill="white")
    result = trace(service, image, mode="outline")
    cuts = export(service, result, 190, 125)
    assert len(cuts) == 2 and all(cut.closed for cut in cuts)
    holes = [bbox.extents([cut]) for cut in cuts]
    hole = min(holes, key=lambda b: b.size.x)
    # The hole at the upper left of the input must still be there in a Y-up CAD viewport.
    assert tuple(hole.center) == pytest.approx((27.5, 97.5, 0), abs=1)


def test_two_fill_layers(service):
    image = Image.new("RGB", (450, 300), "white")
    drawing = ImageDraw.Draw(image)
    drawing.ellipse((40, 45, 210, 215), fill="#1557E5")
    drawing.rectangle((265, 40, 405, 240), fill="#F23F17")
    result = trace(service, image, mode="color", colors=3)
    cuts = export(service, result, 180, 100)
    assert len(cuts) == 2 and all(cut.closed for cut in cuts)
    assert len({e.dxf.layer for e in cuts}) == 2
    assert len({e.doc.layers.get(e.dxf.layer).color for e in cuts}) == 2
