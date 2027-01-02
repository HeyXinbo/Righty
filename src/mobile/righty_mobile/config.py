"""Configuration helpers and validation for Righty Mobile."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def default_state_dir() -> Path:
    xdg = os.environ.get("XDG_STATE_HOME", "")
    if xdg and Path(xdg).is_absolute():
        return Path(xdg) / "righty-mobile"
    return Path.home() / ".local" / "state" / "righty-mobile"


def default_codex_home() -> Path:
    codex_home = os.environ.get("CODEX_HOME", "")
    if codex_home:
        return Path(codex_home).expanduser()
    return Path.home() / ".codex"


def default_codex_socket(codex_home: Path | None = None) -> Path:
    home = codex_home or default_codex_home()
    return home / "app-server-control" / "app-server-control.sock"


def default_bots_toml() -> Path:
    return Path.home() / ".config" / "righty" / "bots.toml"


@dataclass
class BridgeConfig:
    host: str = "127.0.0.1"
    port: int = 8765
    state_dir: Path = field(default_factory=default_state_dir)
    codex_socket: Path = field(default_factory=default_codex_socket)
    codex_home: Path = field(default_factory=default_codex_home)
    bots_toml: Path = field(default_factory=default_bots_toml)
    tls_cert: Path | None = None
    tls_key: Path | None = None
    tls_sans: tuple[str, ...] = ()
    regenerate_tls: bool = False
    insecure_http_loopback: bool = False
    allow_threads: tuple[str, ...] = ()
    allow_cwds: tuple[str, ...] = ()
    preview_all_directories: bool = False

    def validate(self) -> None:
        if self.insecure_http_loopback and self.host not in LOOPBACK_HOSTS:
            raise ValueError(
                f"Refusing plain HTTP on non-loopback host '{self.host}'. "
                "Remove --insecure-http-loopback-only or bind to 127.0.0.1/localhost/::1."
            )
        if bool(self.tls_cert) != bool(self.tls_key):
            raise ValueError("Both --tls-cert and --tls-key must be provided together.")
        if not (0 <= self.port <= 65535):
            raise ValueError(f"Invalid port: {self.port}")
        self.state_dir = Path(self.state_dir).expanduser()
        self.codex_socket = Path(self.codex_socket).expanduser()
        self.codex_home = Path(self.codex_home).expanduser()
        self.bots_toml = Path(self.bots_toml).expanduser()
        if self.tls_cert is not None:
            self.tls_cert = Path(self.tls_cert).expanduser()
        if self.tls_key is not None:
            self.tls_key = Path(self.tls_key).expanduser()
