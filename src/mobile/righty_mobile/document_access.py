"""Short-lived, Mac-only approvals for documents linked outside a project."""
from __future__ import annotations

import secrets
import time


class DocumentAccess:
    def __init__(self):
        self.requests = {}
        self.grants = {}

    def _expire(self):
        now = time.monotonic()
        self.requests = {k: v for k, v in self.requests.items() if v[0] > now}
        self.grants = {k: v for k, v in self.grants.items() if v > now}

    def request(self, key):
        self._expire()
        if any(value[1] == key for value in self.requests.values()):
            return
        if len(self.requests) < 16:
            self.requests[secrets.token_hex(16)] = (time.monotonic() + 600, key)

    def pending(self, devices):
        self._expire()
        return [{"id": token, "thread": tid, "device": devices[device], "path": str(path)}
                for token, (_, (device, tid, path)) in self.requests.items() if device in devices]

    def decide(self, token, approve):
        self._expire()
        pending = self.requests.pop(token, None)
        if pending and approve:
            self.grants[pending[1]] = time.monotonic() + 1800

    def allowed(self, key):
        return self.grants.get(key, 0) > time.monotonic()
