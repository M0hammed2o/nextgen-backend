"""Local print bridge (tools/print-bridge): exact drawer bytes, job_id dedupe,
drawer refused when the printer has no drawer. Runs the real HTTP handler on
an ephemeral loopback port with the `file` transport, so the bytes asserted
are the bytes that would reach a printer. No printer or drawer is touched."""
from __future__ import annotations

import base64
import importlib.util
import json
import pathlib
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

_PATH = pathlib.Path(__file__).resolve().parents[1] / "tools" / "print-bridge" / "nextgen_print_bridge.py"
_spec = importlib.util.spec_from_file_location("nextgen_print_bridge", _PATH)
bridge = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bridge)

TOKEN = "t" * 32


def test_drawer_pulse_exact_bytes():
    assert bridge.drawer_pulse(2, 0x19, 0xFA) == bytes.fromhex("1B 70 00 19 FA")
    assert bridge.drawer_pulse(5, 0x19, 0xFA) == bytes.fromhex("1B 70 01 19 FA")


@pytest.mark.parametrize("args", [(3, 25, 250), (2, 256, 0), (2, -1, 0), (2, True, 0), (2, "25", 0)])
def test_drawer_pulse_refuses_bad_values(args):
    with pytest.raises(ValueError):
        bridge.drawer_pulse(*args)


def test_job_registry_claim_release_expire(tmp_path):
    now = [1000.0]
    path = tmp_path / "jobs.json"
    reg = bridge.JobRegistry(str(path), clock=lambda: now[0])
    assert reg.claim("a")
    assert not reg.claim("a")  # in flight
    reg.release("a")
    assert reg.claim("a")
    reg.complete("a")
    assert not reg.claim("a")
    # survives a bridge restart
    assert not bridge.JobRegistry(str(path), clock=lambda: now[0]).claim("a")
    now[0] += 25 * 3600
    assert reg.claim("a")


@pytest.fixture
def server(tmp_path):
    out = tmp_path / "printer.bin"
    config = {
        "token": TOKEN,
        "allowed_origins": ["http://localhost:8083"],
        "printers": {
            "CUSTOMER_RECEIPT": {"transport": "file", "file_path": str(out), "capabilities": {"supports_drawer": True}},
            "KITCHEN": {"transport": "file", "file_path": str(tmp_path / "kitchen.bin"), "capabilities": {"supports_drawer": False}},
        },
    }

    class H(bridge.Handler):
        pass

    H.config = config
    H.jobs = bridge.JobRegistry()
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}", out, tmp_path, config
    srv.shutdown()
    srv.server_close()


def _post(base, path, body, token=TOKEN):
    req = urllib.request.Request(base + path, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def test_drawer_sends_exact_bytes_once_per_job_id(server):
    base, out, _, _ = server
    body = {"job_id": "drawer:payment:p1", "profile": "CUSTOMER_RECEIPT", "pin": 2, "on_time": 0x19, "off_time": 0xFA}
    status, data = _post(base, "/drawer", body)
    assert (status, data["status"], data["bytes"]) == (200, "printed", 5)
    status, data = _post(base, "/drawer", body)
    assert (status, data["status"]) == (200, "duplicate")
    assert out.read_bytes() == bytes.fromhex("1B 70 00 19 FA")


def test_drawer_pin5(server):
    base, out, _, _ = server
    _post(base, "/drawer", {"job_id": "m1", "profile": "CUSTOMER_RECEIPT", "pin": 5, "on_time": 0x19, "off_time": 0xFA})
    assert out.read_bytes() == bytes.fromhex("1B 70 01 19 FA")


def test_drawer_refused_without_drawer_capability(server):
    base, _, tmp, _ = server
    status, data = _post(base, "/drawer", {"job_id": "k1", "profile": "KITCHEN"})
    assert status == 409 and data["error"] == "drawer_not_supported"
    assert not (tmp / "kitchen.bin").exists()


def test_print_dedupes_job_id(server):
    base, out, _, _ = server
    payload = base64.b64encode(b"\x1b@hello\n").decode()
    assert _post(base, "/print", {"job_id": "receipt:o1", "profile": "CUSTOMER_RECEIPT", "data_base64": payload})[0] == 200
    assert _post(base, "/print", {"job_id": "receipt:o1", "profile": "CUSTOMER_RECEIPT", "data_base64": payload})[1]["status"] == "duplicate"
    assert out.read_bytes() == b"\x1b@hello\n"


def test_failed_send_releases_job_id(server):
    base, _, tmp, config = server
    bad = tmp / "is-a-directory"
    bad.mkdir()
    receipt = config["printers"]["CUSTOMER_RECEIPT"]
    receipt["file_path"] = str(bad)  # a directory: the file transport fails
    payload = base64.b64encode(b"x").decode()
    status, data = _post(base, "/print", {"job_id": "r9", "profile": "CUSTOMER_RECEIPT", "data_base64": payload})
    assert status == 502 and "Reprint" in data["hint"]
    receipt["file_path"] = str(tmp / "ok.bin")
    status, data = _post(base, "/print", {"job_id": "r9", "profile": "CUSTOMER_RECEIPT", "data_base64": payload})
    assert (status, data["status"]) == (200, "printed")  # released, so the retry went through
    assert (tmp / "ok.bin").read_bytes() == b"x"


def test_requires_token(server):
    base, out, _, _ = server
    status, _ = _post(base, "/drawer", {"profile": "CUSTOMER_RECEIPT"}, token="wrong-token-wrong-token")
    assert status == 401
    assert not out.exists()


# ── dedupe key is (printer profile, job_id), never job_id alone ──────────────

def test_registry_scopes_job_ids_per_profile(tmp_path):
    reg = bridge.JobRegistry(str(tmp_path / "j.json"))
    assert reg.claim("order:1", "CUSTOMER_RECEIPT")
    assert reg.claim("order:1", "KITCHEN")  # same id, other printer: NOT a duplicate
    assert not reg.claim("order:1", "KITCHEN")  # in flight on the same printer
    reg.complete("order:1", "CUSTOMER_RECEIPT")
    reg.complete("order:1", "KITCHEN")
    assert not reg.claim("order:1", "CUSTOMER_RECEIPT")
    assert not reg.claim("order:1", "KITCHEN")
    # survives a restart, still per profile
    again = bridge.JobRegistry(str(tmp_path / "j.json"))
    assert not again.claim("order:1", "KITCHEN") and again.claim("order:1", "BAR")
    # release only frees that profile's claim
    reg.claim("x", "A")
    reg.claim("x", "B")
    reg.release("x", "A")
    assert reg.claim("x", "A") and not reg.claim("x", "B")


def test_registry_profile_name_cannot_collide_with_job_id(tmp_path):
    reg = bridge.JobRegistry()
    assert reg.claim("b:c", "a")
    assert reg.claim("c", "a:b")  # ("a","b:c") vs ("a:b","c") are different jobs


def test_same_job_id_prints_on_both_printers_but_not_twice_on_one(server):
    base, out, tmp, _ = server
    payload = base64.b64encode(b"slip").decode()
    job = {"job_id": "order:42:ticket", "data_base64": payload}
    assert _post(base, "/print", {**job, "profile": "CUSTOMER_RECEIPT"})[1]["status"] == "printed"
    assert _post(base, "/print", {**job, "profile": "KITCHEN"})[1]["status"] == "printed"
    assert _post(base, "/print", {**job, "profile": "KITCHEN"})[1]["status"] == "duplicate"
    assert _post(base, "/print", {**job, "profile": "CUSTOMER_RECEIPT"})[1]["status"] == "duplicate"
    assert out.read_bytes() == b"slip" and (tmp / "kitchen.bin").read_bytes() == b"slip"


def test_failed_send_on_one_printer_does_not_release_the_other(server):
    base, _, tmp, config = server
    config["printers"]["KITCHEN"]["file_path"] = str(tmp)  # a directory: fails
    payload = base64.b64encode(b"s").decode()
    job = {"job_id": "o:9", "data_base64": payload}
    assert _post(base, "/print", {**job, "profile": "CUSTOMER_RECEIPT"})[1]["status"] == "printed"
    assert _post(base, "/print", {**job, "profile": "KITCHEN"})[0] == 502
    config["printers"]["KITCHEN"]["file_path"] = str(tmp / "k2.bin")
    assert _post(base, "/print", {**job, "profile": "KITCHEN"})[1]["status"] == "printed"  # retry allowed
    assert _post(base, "/print", {**job, "profile": "CUSTOMER_RECEIPT"})[1]["status"] == "duplicate"
