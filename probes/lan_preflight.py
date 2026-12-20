"""Verify a prepared private Relaydesk endpoint from Linux without claiming the Windows ticket."""
import argparse
import hashlib
import json
from pathlib import Path
import ssl
import uuid
from urllib.error import HTTPError, URLError
from urllib.request import build_opener, HTTPSHandler, ProxyHandler, Request

from desk.enrollment import read_profile
from desk.worker import Client


def check(state):
    grant = read_profile(state)
    pickup = state / "windows-lan/pickup"
    base = grant["url"]
    ca = pickup / "ca.pem"
    token = (pickup / "frontend.token").read_text().strip()
    assert hashlib.sha256(ca.read_bytes()).hexdigest() == grant["ca_file_sha256"]
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    tls.load_verify_locations(cafile=str(ca))
    opener = build_opener(ProxyHandler({}), HTTPSHandler(context=tls))

    def status(path, bearer=None, data=None):
        body = json.dumps(data).encode() if data is not None else None
        headers = {"Content-Type": "application/json"}
        if bearer is not None:
            headers["Authorization"] = "Bearer " + bearer
        req = Request(base + path, data=body, headers=headers)
        try:
            with opener.open(req, timeout=6) as res:
                return res.status, json.load(res)
        except HTTPError as error:
            return error.code, json.load(error)

    code, health = status("/healthz")
    assert code == 200 and health == {"service": "relaydesk", "mode": "windows-lan", "version": 1}
    assert status("/api/me")[0] == 401
    assert status("/api/login", data={})[0] == 404
    assert status("/api/me", "invalid-probe-credential")[0] == 401
    client = Client(base, token, ca)
    assert client.call("/api/me")["id"] == grant["agent"]
    path = f"/api/threads/{grant['thread']}"
    thread = client.call(path)
    task, = thread["tasks"]
    assert (thread["scope"], task["id"], task["target"]) == (grant["scope"], grant["task"], grant["agent"])
    assert status("/api/threads/" + str(uuid.uuid4()), token)[0] == 403
    assert status(path + "/tasks", token, {})[0] == 403
    assert status(f"/api/tasks/{task['id']}/decision", token, {})[0] == 403
    try:
        strict = build_opener(ProxyHandler({}), HTTPSHandler(context=ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)))
        strict.open(base + "/healthz", timeout=6)
    except URLError as error:
        assert isinstance(error.reason, ssl.SSLCertVerificationError)
    else:
        raise AssertionError("untrusted CA unexpectedly accepted")
    print(json.dumps({"url": base, "tls_verified_from_linux": True, "bad_ca_rejected": True,
                      "health": code, "anonymous_worker_api": 401, "lan_browser_login": 404,
                      "agent": grant["agent"], "thread": thread["id"], "task": task["id"],
                      "other_thread": 403, "dispatch": 403, "approve": 403,
                      "task_status": task["status"], "claimed_at": task["claimed_at"]}, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, default=Path(".relay"))
    check(parser.parse_args().state)
