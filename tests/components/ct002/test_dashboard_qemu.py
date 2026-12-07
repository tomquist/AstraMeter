"""The ESP32 dashboard's HTTP layer, run for real in Espressif's QEMU.

``test_dashboard_e2e.py`` covers everything behind the HTTP handler on the
host binary, but ESPHome has no web server for the ``host`` platform, so
``dashboard.cpp`` itself only ever ran on a board. That is how #787 shipped:
ESPHome 2026.7 began reading a JSON POST's body off the socket before calling
the handler, the handler went on reading the now-empty socket, and every
control answered "body not received" — while every build still compiled.

Here the firmware from ``test.dashboard-qemu.esp32-idf.yaml`` boots in
``qemu-system-xtensa`` with its emulated Ethernet card, and the tests talk to
ESPHome's real ESP-IDF web server through a forwarded port.

Needs the compiled firmware (``esphome compile`` that YAML) and Espressif's
QEMU build, named by ``ESP32_QEMU`` — see the ``ct002-esp32-qemu`` CI job for
both. Skips without them.
"""

from __future__ import annotations

import gzip
import json
import os
import shutil
import socket
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from pathlib import Path

import pytest

pytestmark = [pytest.mark.esp32_qemu, pytest.mark.timeout(240)]

HERE = Path(__file__).parent
BUILD = HERE / ".esphome/build/ct002-dashboard-qemu"
# Where `esphome compile` leaves the image: its native ESP-IDF build (2026.7+)
# or PlatformIO (earlier releases). The newer of the two is the last build.
FIRMWARE_CANDIDATES = (
    BUILD / "build/firmware.factory.bin",
    BUILD / ".pioenvs/ct002-dashboard-qemu/firmware.factory.bin",
)
# QEMU takes only a flash image of a real chip size.
FLASH_SIZE = 4 * 1024 * 1024
BOOT_TIMEOUT_S = 120
# Must match MAX_CONTROL_BODY in dashboard.cpp.
MAX_CONTROL_BODY = 512


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _request(
    base: str,
    path: str,
    body: bytes | None = None,
    content_type: str = "application/json",
) -> tuple[int, bytes]:
    request = urllib.request.Request(base + path, data=body)
    if body is not None:
        request.add_header("Content-Type", content_type)
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()


def _post_device(base: str, payload: dict) -> tuple[int, dict]:
    status, body = _request(base, "/api/control/device", json.dumps(payload).encode())
    return status, json.loads(body)


def _control(base: str) -> dict:
    status, body = _request(base, "/api/status")
    assert status == 200, body
    return json.loads(body)["devices"][0]["control"]


@pytest.fixture(scope="module")
def device() -> Iterator[str]:
    """Boot the firmware in QEMU; yield the dashboard's base URL."""
    qemu = os.environ.get("ESP32_QEMU") or shutil.which("qemu-system-xtensa")
    if not qemu:
        pytest.skip("ESP32_QEMU not set and qemu-system-xtensa not on PATH")
    built = [path for path in FIRMWARE_CANDIDATES if path.exists()]
    if not built:
        pytest.skip(
            "firmware not built: esphome compile "
            "tests/components/ct002/test.dashboard-qemu.esp32-idf.yaml"
        )
    firmware = max(built, key=lambda path: path.stat().st_mtime)

    with tempfile.TemporaryDirectory() as tmp:
        flash = Path(tmp) / "flash.bin"
        flash.write_bytes(firmware.read_bytes().ljust(FLASH_SIZE, b"\xff"))
        log = Path(tmp) / "qemu.log"
        port = _free_port()
        with log.open("wb") as log_file:
            process = subprocess.Popen(
                [
                    qemu,
                    "-nographic",
                    "-machine",
                    "esp32",
                    "-m",
                    "4M",
                    "-drive",
                    f"file={flash},if=mtd,format=raw",
                    "-nic",
                    f"user,model=open_eth,hostfwd=tcp:127.0.0.1:{port}-:80",
                    # Emulation is slower than the chip; a watchdog reset
                    # mid-test would read as a flaky failure.
                    "-global",
                    "driver=timer.esp32.timg,property=wdt_disable,value=true",
                ],
                stdin=subprocess.DEVNULL,
                stdout=log_file,
                stderr=subprocess.STDOUT,
            )
        base = f"http://127.0.0.1:{port}"
        try:
            deadline = time.monotonic() + BOOT_TIMEOUT_S
            while True:
                if process.poll() is not None:
                    pytest.fail(f"QEMU exited:\n{log.read_text(errors='replace')}")
                try:
                    if _request(base, "/api/status")[0] == 200:
                        break
                except OSError:
                    pass
                if time.monotonic() > deadline:
                    pytest.fail(
                        "dashboard never came up:\n"
                        + log.read_text(errors="replace")[-4000:]
                    )
                time.sleep(1)
            yield base
        finally:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def test_page_is_served(device: str) -> None:
    status, body = _request(device, "/")
    assert status == 200
    # Shipped gzipped from flash; urllib does not undo Content-Encoding.
    assert b"<html" in gzip.decompress(body).lower()


def test_json_write_is_applied(device: str) -> None:
    """#787: the JSON body must reach the handler on current ESPHome."""
    assert _control(device)["active_control"] is True
    try:
        status, reply = _post_device(
            device, {"field": "active_control", "value": False}
        )
        assert (status, reply) == (200, {"applied": True})
        assert _control(device)["active_control"] is False
    finally:
        _post_device(device, {"field": "active_control", "value": True})
    assert _control(device)["active_control"] is True


def test_consecutive_writes_each_read_their_own_body(device: str) -> None:
    """A body kept from one request must never stand in for the next's."""
    for value in (False, True, False, True):
        status, _ = _post_device(device, {"field": "active_control", "value": value})
        assert status == 200
        assert _control(device)["active_control"] is value


def test_non_json_content_type_is_refused(device: str) -> None:
    body = json.dumps({"field": "active_control", "value": False}).encode()
    status, reply = _request(
        device, "/api/control/device", body, content_type="text/plain"
    )
    assert status == 415, reply
    assert _control(device)["active_control"] is True


def test_oversized_body_is_refused(device: str) -> None:
    padding = "x" * MAX_CONTROL_BODY
    body = json.dumps(
        {"field": "active_control", "value": False, "pad": padding}
    ).encode()
    status, reply = _request(device, "/api/control/device", body)
    assert status == 400, reply
    assert b"bad body length" in reply
    assert _control(device)["active_control"] is True


def test_malformed_json_is_refused(device: str) -> None:
    status, reply = _request(device, "/api/control/device", b"{not json")
    assert status == 400, reply
    assert _control(device)["active_control"] is True


def test_refused_body_never_reaches_a_later_request(device: str) -> None:
    """Bytes the server buffered for one request must not answer for the next.

    The first POST is refused (415) after the server has already handed its
    body over. The second carries a form-encoded media type inside a parameter,
    so the server drains it as a form and hands nothing over, while the
    dashboard still parses the essence as JSON. With the same length, a body
    left over from the first would be taken as the second's and switch active
    control off; the second's own body would turn it on.
    """
    stale = json.dumps({"field": "active_control", "value": False}).encode()
    own = json.dumps({"field": "active_control", "value": True}).encode()
    own = own.ljust(len(stale))
    assert len(own) == len(stale)

    status, _ = _request(device, "/api/control/device", stale, "text/plain")
    assert status == 415
    _request(
        device,
        "/api/control/device",
        own,
        "application/json; x=application/x-www-form-urlencoded",
    )
    assert _control(device)["active_control"] is True
