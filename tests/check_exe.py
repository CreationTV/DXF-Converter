"""Start the packaged Windows program outside the source tree and exercise its API."""
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request


def run():
    root = Path(__file__).resolve().parents[1]
    exe = root / "dist" / "DXF-Converter.exe"
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    with tempfile.TemporaryDirectory(prefix="dxf-test-") as work:
        started = time.monotonic()
        process = subprocess.Popen(
            [str(exe), "--no-browser", "--port", str(port)],
            cwd=work, creationflags=subprocess.CREATE_NO_WINDOW,
        )
        try:
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            while True:
                if process.poll() is not None:
                    raise RuntimeError(f"EXE exited early with status {process.returncode}")
                try:
                    with opener.open(url + "/", timeout=0.75) as response:
                        page = response.read().decode()
                        assert "DXF" in page and "app.js" in page
                    break
                except OSError:
                    if time.monotonic() - started > 45:
                        raise
                    time.sleep(0.15)
            print(f"EXE ready after {time.monotonic()-started:.2f} s", flush=True)
            for route in ("/app.js", "/style.css"):
                with opener.open(url + route, timeout=5) as response:
                    assert len(response.read()) > 1000
            env = dict(os.environ, DXF_TEST_URL=url)
            subprocess.run([sys.executable, "-m", "pytest", "-q", "tests/test_end_to_end.py"],
                           cwd=root, env=env, check=True)
            if len(sys.argv) > 1:
                subprocess.run(sys.argv[1:], env=env, cwd=root, check=True)
        finally:
            # The one-file bootloader starts a child, so only stop this test's process tree.
            if process.poll() is None:
                subprocess.run(["taskkill.exe", "/T", "/F", "/PID", str(process.pid)],
                               creationflags=subprocess.CREATE_NO_WINDOW, check=False)
                process.wait(timeout=12)


if __name__ == "__main__":
    run()
