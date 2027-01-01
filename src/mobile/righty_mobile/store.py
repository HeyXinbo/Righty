"""Atomic file-backed stores for pairing/devices and session allowlist."""

from __future__ import annotations

import fcntl
import hashlib
import hmac
import json
import os
import re
import secrets
import tempfile
import threading
import time
import uuid
from collections import defaultdict, deque
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

PAIR_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
MAX_PAIR_FAILURES = 5
PAIR_WINDOW_SECONDS = 300.0
DEVICE_LIFETIME = 30 * 86400
MAX_GLOBAL_FAILURES = 100


def _active(record: dict[str, Any]) -> bool:
    return record.get("revoked_at") is None and time.time() < float(record["created_at"]) + DEVICE_LIFETIME


def utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def normalize_pair_code(code: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", (code or "").upper())


def ensure_private_dir(path: Path) -> None:
    # Never change permissions on an existing user-supplied --state-dir.
    path.mkdir(mode=0o700, parents=True, exist_ok=True)


@contextmanager
def _transaction(path: Path):
    # The server and the CLI are separate processes. Lock a stable sibling
    # across read/modify/replace, since os.replace changes the data file inode.
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock_path = path.with_suffix(path.suffix + ".lock")
    with os.fdopen(os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600), "rb+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def write_json_atomic(path: Path, data: Any) -> None:
    ensure_private_dir(path.parent)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        payload = (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        with os.fdopen(fd, "wb") as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, path)
        os.chmod(path, 0o600)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _stat_sig(path: Path) -> tuple[int, int, int] | None:
    try:
        st = path.stat()
    except FileNotFoundError:
        return None
    return (st.st_ino, st.st_mtime_ns, st.st_size)


class RateLimitError(Exception):
    """Raised when pairing attempts exceed the allowed rate."""


class PairingError(Exception):
    """Raised when a pairing code is missing, invalid, expired, or already used."""


@dataclass(frozen=True)
class PairingCodeInfo:
    id: str
    code: str
    label: str
    created_at: float
    expires_at: float


@dataclass(frozen=True)
class DeviceRecord:
    id: str
    name: str
    csrf_token: str
    created_at: float
    last_seen_at: float
    revoked_at: float | None = None

    def public_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "createdAt": self.created_at,
            "lastSeenAt": self.last_seen_at,
            "revokedAt": self.revoked_at,
            "active": self.revoked_at is None,
        }


class AuthStore:
    """File-backed store storing only SHA-256 hashes of pairing codes and device tokens."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._sig: tuple[int, int, int] | None = None
        self._data: dict[str, Any] = {"codes": [], "devices": []}
        self._global_failures: deque[float] = deque()
        self._failures: dict[str, deque[float]] = defaultdict(deque)
        self._reload_locked(force=True)

    def _reload_locked(self, force: bool = False) -> None:
        sig = _stat_sig(self.path)
        if not force and sig == self._sig:
            return
        if sig is None:
            self._data = {"codes": [], "devices": []}
            self._sig = None
            return
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise TypeError("Invalid auth store format")
        self._data = {
            "codes": list(raw.get("codes", [])),
            "devices": list(raw.get("devices", [])),
        }
        self._sig = sig

    def _save_locked(self) -> None:
        now = time.time()
        # Retain unexpired codes (including recently used ones for auditing until expiry).
        self._data["codes"] = [
            c for c in self._data["codes"] if float(c.get("expires_at", 0)) > now
        ]
        self._data["devices"] = [
            d for d in self._data["devices"]
            if now - (d.get("revoked_at") or float(d["created_at"]) + DEVICE_LIFETIME) < DEVICE_LIFETIME
        ]
        write_json_atomic(self.path, self._data)
        self._sig = _stat_sig(self.path)

    def create_pairing_code(self, label: str = "", ttl_seconds: int = 300) -> PairingCodeInfo:
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        raw = "".join(secrets.choice(PAIR_ALPHABET) for _ in range(12))
        formatted = f"{raw[0:4]}-{raw[4:8]}-{raw[8:12]}"
        now = time.time()
        expires = now + ttl_seconds
        code_id = str(uuid.uuid4())
        entry = {
            "id": code_id,
            "code_hash": _sha256_hex(raw),
            "label": (label or "").strip()[:80],
            "created_at": now,
            "expires_at": expires,
            "used_at": None,
        }
        with self._lock, _transaction(self.path):
            self._reload_locked()
            self._data["codes"].append(entry)
            self._save_locked()
        return PairingCodeInfo(
            id=code_id,
            code=formatted,
            label=entry["label"],
            created_at=now,
            expires_at=expires,
        )

    def clear_pairing_codes(self) -> None:
        with self._lock, _transaction(self.path):
            self._reload_locked()
            if self._data["codes"]:
                self._data["codes"] = []
                self._save_locked()

    def pairing_used(self, code_id: str) -> bool:
        with self._lock:
            self._reload_locked()
            return any(
                c["id"] == code_id and c.get("used_at") is not None
                for c in self._data["codes"]
            )

    def _check_rate_limit_locked(self, client_key: str) -> None:
        now = time.monotonic()
        while self._global_failures and now - self._global_failures[0] > PAIR_WINDOW_SECONDS:
            self._global_failures.popleft()
        if len(self._global_failures) >= MAX_GLOBAL_FAILURES:
            raise RateLimitError("尝试次数过多，请稍后再试。")
        if client_key not in self._failures and len(self._failures) >= 4096:
            # Keep the public endpoint's in-memory per-IP budget bounded.
            oldest = next(iter(self._failures))
            self._failures.pop(oldest)
        dq = self._failures[client_key]
        while dq and now - dq[0] > PAIR_WINDOW_SECONDS:
            dq.popleft()
        if len(dq) >= MAX_PAIR_FAILURES:
            raise RateLimitError("尝试次数过多，请稍后再试。")

    def _record_failure_locked(self, client_key: str) -> None:
        now = time.monotonic()
        dq = self._failures[client_key]
        while dq and now - dq[0] > PAIR_WINDOW_SECONDS:
            dq.popleft()
        dq.append(now)
        self._global_failures.append(now)

    def exchange_pairing_code(
        self,
        code: str,
        device_name: str,
        client_key: str = "default",
    ) -> tuple[DeviceRecord, str]:
        normalized = normalize_pair_code(code)
        with self._lock, _transaction(self.path):
            self._check_rate_limit_locked(client_key)
            if len(normalized) != 12:
                self._record_failure_locked(client_key)
                raise PairingError("配对码无效或已过期。")

            candidate_hash = _sha256_hex(normalized)
            now = time.time()
            self._reload_locked(force=True)

            matched_idx: int | None = None
            for idx, entry in enumerate(self._data["codes"]):
                stored_hash = str(entry.get("code_hash", ""))
                if not hmac.compare_digest(candidate_hash, stored_hash):
                    continue
                if entry.get("used_at") is not None:
                    continue
                if float(entry.get("expires_at", 0)) <= now:
                    continue
                matched_idx = idx

            if matched_idx is None:
                self._record_failure_locked(client_key)
                raise PairingError("配对码无效、已使用或已过期。")

            self._data["codes"][matched_idx]["used_at"] = now
            token = secrets.token_urlsafe(32)
            csrf = secrets.token_urlsafe(24)
            device_id = str(uuid.uuid4())
            clean_name = (device_name or "手机浏览器").strip()[:80] or "手机浏览器"
            record = {
                "id": device_id,
                "name": clean_name,
                "token_hash": _sha256_hex(token),
                "csrf_token": csrf,
                "created_at": now,
                "last_seen_at": now,
                "revoked_at": None,
            }
            self._data["devices"].append(record)
            self._save_locked()
            self._failures.pop(client_key, None)

        return (
            DeviceRecord(
                id=device_id,
                name=clean_name,
                csrf_token=csrf,
                created_at=now,
                last_seen_at=now,
                revoked_at=None,
            ),
            token,
        )

    def authenticate(self, raw_token: str, touch: bool = False) -> DeviceRecord | None:
        if not raw_token:
            return None
        candidate_hash = _sha256_hex(raw_token)
        with self._lock, _transaction(self.path) if touch else nullcontext():
            self._reload_locked()
            matched: dict[str, Any] | None = None
            for entry in self._data["devices"]:
                stored_hash = str(entry.get("token_hash", ""))
                is_match = hmac.compare_digest(candidate_hash, stored_hash)
                if is_match and _active(entry):
                    matched = entry
            if matched is None:
                return None
            if touch:
                now = time.time()
                if now - float(matched.get("last_seen_at", 0)) >= 30.0:
                    matched["last_seen_at"] = now
                    self._save_locked()
            return DeviceRecord(
                id=str(matched["id"]),
                name=str(matched.get("name", "")),
                csrf_token=str(matched.get("csrf_token", "")),
                created_at=float(matched.get("created_at", 0)),
                last_seen_at=float(matched.get("last_seen_at", 0)),
                revoked_at=matched.get("revoked_at"),
            )

    def is_device_active(self, device_id: str) -> bool:
        with self._lock:
            self._reload_locked()
            for entry in self._data["devices"]:
                if entry.get("id") == device_id:
                    return _active(entry)
            return False

    def list_devices(self) -> list[DeviceRecord]:
        with self._lock:
            self._reload_locked()
            return [
                DeviceRecord(
                    id=str(d["id"]),
                    name=str(d.get("name", "")),
                    csrf_token="",
                    created_at=float(d.get("created_at", 0)),
                    last_seen_at=float(d.get("last_seen_at", 0)),
                    revoked_at=(None if _active(d) else d.get("revoked_at") or
                                float(d["created_at"]) + DEVICE_LIFETIME),
                )
                for d in self._data["devices"]
            ]

    def revoke_device(self, device_id: str) -> bool:
        with self._lock, _transaction(self.path):
            self._reload_locked(force=True)
            changed = False
            now = time.time()
            for entry in self._data["devices"]:
                if entry.get("id") == device_id and entry.get("revoked_at") is None:
                    entry["revoked_at"] = now
                    changed = True
            if changed:
                self._save_locked()
            return changed

    def revoke_all(self) -> int:
        with self._lock, _transaction(self.path):
            self._reload_locked(force=True)
            count = 0
            now = time.time()
            for entry in self._data["devices"]:
                if entry.get("revoked_at") is None:
                    entry["revoked_at"] = now
                    count += 1
            if count:
                self._save_locked()
            return count


def _resolve_cwd(path: str) -> str:
    return str(Path(path).expanduser().resolve())


class AllowlistStore:
    """Exact-match allowlist for thread IDs and project working directories."""

    def __init__(
        self,
        path: Path,
        extra_threads: tuple[str, ...] | list[str] = (),
        extra_cwds: tuple[str, ...] | list[str] = (),
    ) -> None:
        self.path = Path(path)
        self._extra_threads = {t.strip() for t in extra_threads if t.strip()}
        self._extra_cwds = {_resolve_cwd(c) for c in extra_cwds if c.strip()}
        self._lock = threading.RLock()
        self._sig: tuple[int, int, int] | None = None
        self._thread_ids: list[str] = []
        self._cwds: list[str] = []
        self._reload_locked(force=True)

    def _reload_locked(self, force: bool = False) -> None:
        sig = _stat_sig(self.path)
        if not force and sig == self._sig:
            return
        if sig is None:
            self._thread_ids = []
            self._cwds = []
            self._sig = None
            return
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise TypeError("Invalid allowlist format")
        self._thread_ids = [str(x).strip() for x in raw.get("thread_ids", []) if str(x).strip()]
        self._cwds = [_resolve_cwd(str(x)) for x in raw.get("cwds", []) if str(x).strip()]
        self._sig = sig

    def _save_locked(self) -> None:
        write_json_atomic(
            self.path,
            {
                "thread_ids": sorted(set(self._thread_ids)),
                "cwds": sorted(set(self._cwds)),
            },
        )
        self._sig = _stat_sig(self.path)

    def snapshot(self) -> dict[str, list[str]]:
        with self._lock:
            self._reload_locked()
            return {
                "thread_ids": sorted(set(self._thread_ids) | self._extra_threads),
                "cwds": sorted(set(self._cwds) | self._extra_cwds),
                "persisted_thread_ids": sorted(set(self._thread_ids)),
                "persisted_cwds": sorted(set(self._cwds)),
            }

    def has_any_rules(self) -> bool:
        snap = self.snapshot()
        return bool(snap["thread_ids"] or snap["cwds"])

    def is_allowed(self, thread_id: str, cwd: str | None = None) -> bool:
        if not thread_id:
            return False
        with self._lock:
            self._reload_locked()
            allowed_threads = set(self._thread_ids) | self._extra_threads
            if thread_id in allowed_threads:
                return True
            if cwd:
                try:
                    resolved = _resolve_cwd(cwd)
                except OSError:
                    return False
                allowed_cwds = set(self._cwds) | self._extra_cwds
                if resolved in allowed_cwds:
                    return True
            return False

    def add_thread(self, thread_id: str) -> None:
        tid = thread_id.strip()
        if not tid:
            raise ValueError("thread_id cannot be empty")
        with self._lock, _transaction(self.path):
            self._reload_locked(force=True)
            if tid not in self._thread_ids:
                self._thread_ids.append(tid)
                self._save_locked()

    def remove_thread(self, thread_id: str) -> bool:
        tid = thread_id.strip()
        with self._lock, _transaction(self.path):
            self._reload_locked(force=True)
            if tid in self._thread_ids:
                self._thread_ids = [t for t in self._thread_ids if t != tid]
                self._save_locked()
                return True
            return False

    def add_cwd(self, cwd: str) -> str:
        resolved = _resolve_cwd(cwd)
        with self._lock, _transaction(self.path):
            self._reload_locked(force=True)
            if resolved not in self._cwds:
                self._cwds.append(resolved)
                self._save_locked()
        return resolved

    def remove_cwd(self, cwd: str) -> bool:
        resolved = _resolve_cwd(cwd)
        with self._lock, _transaction(self.path):
            self._reload_locked(force=True)
            if resolved in self._cwds:
                self._cwds = [c for c in self._cwds if c != resolved]
                self._save_locked()
                return True
            return False
