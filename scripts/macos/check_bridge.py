"""Run the packaged runtime with the smoke fixture's fake Codex and local HTTPS."""

import hashlib
import http.client
import json
import os
import select
import ssl
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlparse


def check(child):
    def send(line):
        child.stdin.write((line + "\n").encode())
        child.stdin.flush()

    def expect(predicate):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if select.select([child.stdout], [], [], 1)[0]:
                data = json.loads(child.stdout.readline())
                if predicate(data):
                    return data
        raise RuntimeError("timed out waiting for packaged bridge")

    send("network localhost")
    send("pair")
    state = expect(lambda s: s["code"])
    url = urlparse(state["url"])
    assert url.hostname == "127.0.0.1"
    root = Path(os.environ["HOME"]) / ".local/state/righty-mobile/managed"
    # Apple's legacy LibreSSL cannot use a CA:FALSE leaf as a root.
    # Pin the exact certificate on each connection before sending any HTTP.
    expected = ssl.PEM_cert_to_DER_cert((root / "tls/cert.pem").read_text())
    assert (
        hashlib.sha256(expected).hexdigest().upper()
        == state["fingerprint"].replace(":", "").upper()
    )

    class LocalConnection(http.client.HTTPSConnection):
        def connect(self):
            super().connect()
            if self.sock.getpeercert(binary_form=True) != expected:
                self.close()
                raise ssl.CertificateError("unexpected bridge certificate")

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    web = LocalConnection(url.hostname, url.port, context=context, timeout=5)
    web.request("GET", "/")
    assert b"Righty Mobile" in web.getresponse().read()
    web.request(
        "POST",
        "/api/pair/exchange",
        json.dumps({"code": state["code"]}),
        {"Content-Type": "application/json"},
    )
    response = web.getresponse()
    assert response.status == 200
    device = json.load(response)["device"]["id"]
    web.close()
    expect(lambda s: s["result"] == "paired")
    send("pause")
    expect(lambda s: s["paused"] and not s["ready"])
    send("revoke " + device)
    expect(lambda s: not s["devices"])
    child.stdin.close()
    assert child.wait(timeout=10) == 0


if __name__ == "__main__":
    with subprocess.Popen(
        [sys.argv[1]], stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0
    ) as proc:
        try:
            check(proc)
        finally:
            if proc.poll() is None:
                proc.terminate()
