"""Self-signed ECDSA P-256 TLS certificate generator using OpenSSL."""

from __future__ import annotations

import ipaddress
import os
import re
import socket
import subprocess
import sys
import tempfile
from pathlib import Path


def _is_valid_dns_label(name: str) -> bool:
    if not name or len(name) > 253:
        return False
    return bool(re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?", name))


def detect_local_ips() -> list[str]:
    ips: list[str] = []
    seen: set[str] = set()

    def add(value: str) -> None:
        try:
            addr = ipaddress.ip_address(value)
        except ValueError:
            return
        if addr.version == 4 and not addr.is_unspecified:
            text = str(addr)
            if text not in seen:
                seen.add(text)
                ips.append(text)

    add("127.0.0.1")
    # UDP connect does not emit packets; it only queries the preferred outbound interface.
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("192.0.2.1", 80))
            add(sock.getsockname()[0])
    except OSError:
        pass

    if sys.platform == "darwin":
        # A Mac's hostname may be absent from DNS. Read its interfaces locally
        # so first pairing does not wait for the resolver to time out.
        try:
            interfaces = subprocess.check_output(
                ["/sbin/ifconfig", "-a", "inet"], text=True, timeout=2
            )
            for address in re.findall(r"^\s*inet\s+([0-9.]+)\s", interfaces, re.M):
                add(address)
        except (OSError, subprocess.SubprocessError):
            pass
    else:
        try:
            hostname = socket.gethostname()
            for info in socket.getaddrinfo(hostname, None, family=socket.AF_INET):
                add(info[4][0])
        except OSError:
            pass

    return ips


def _build_sans(extra_sans: tuple[str, ...] | list[str]) -> tuple[list[str], list[str]]:
    dns_names: list[str] = []
    ip_addrs: list[str] = []

    def add_dns(name: str) -> None:
        name = name.strip()
        if name and _is_valid_dns_label(name) and name not in dns_names:
            dns_names.append(name)

    def add_ip(value: str) -> None:
        try:
            addr = str(ipaddress.ip_address(value.strip()))
        except ValueError:
            return
        if addr not in ip_addrs:
            ip_addrs.append(addr)

    add_dns("localhost")
    add_ip("127.0.0.1")
    add_ip("::1")

    hostname = socket.gethostname().strip()
    if hostname:
        add_dns(hostname)
        if not hostname.endswith(".local") and "." not in hostname:
            add_dns(f"{hostname}.local")

    for ip in detect_local_ips():
        add_ip(ip)

    for entry in extra_sans:
        item = entry.strip()
        if not item:
            continue
        try:
            ipaddress.ip_address(item)
            add_ip(item)
        except ValueError:
            add_dns(item)

    return dns_names, ip_addrs


def cert_fingerprint_sha256(cert_path: Path) -> str:
    proc = subprocess.run(
        ["openssl", "x509", "-in", str(cert_path), "-noout", "-fingerprint", "-sha256"],
        check=True,
        capture_output=True,
        text=True,
    )
    line = proc.stdout.strip()
    return line.split("=", 1)[-1] if "=" in line else line


def ensure_tls_cert(
    state_dir: Path,
    extra_sans: tuple[str, ...] | list[str] = (),
    regenerate: bool = False,
) -> tuple[Path, Path, str]:
    tls_dir = Path(state_dir) / "tls"
    tls_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(tls_dir, 0o700)

    cert_path = tls_dir / "cert.pem"
    key_path = tls_dir / "key.pem"

    if not regenerate and cert_path.is_file() and key_path.is_file():
        os.chmod(key_path, 0o600)
        return cert_path, key_path, cert_fingerprint_sha256(cert_path)

    dns_names, ip_addrs = _build_sans(extra_sans)
    alt_lines = []
    for idx, dns in enumerate(dns_names, start=1):
        alt_lines.append(f"DNS.{idx} = {dns}")
    for idx, ip in enumerate(ip_addrs, start=1):
        alt_lines.append(f"IP.{idx} = {ip}")

    openssl_cfg = "\n".join(
        [
            "[req]",
            "distinguished_name = dn",
            "x509_extensions = v3_req",
            "prompt = no",
            "",
            "[dn]",
            "CN = Righty Mobile Bridge",
            "",
            "[v3_req]",
            "basicConstraints = critical,CA:FALSE",
            "keyUsage = critical,digitalSignature",
            "extendedKeyUsage = serverAuth",
            "subjectAltName = @alt_names",
            "",
            "[alt_names]",
            *alt_lines,
            "",
        ]
    )

    with tempfile.TemporaryDirectory(dir=tls_dir) as tmpdir:
        tmp = Path(tmpdir)
        cfg_file = tmp / "openssl.cnf"
        raw_key = tmp / "key.pem"
        raw_cert = tmp / "cert.pem"
        cfg_file.write_text(openssl_cfg, encoding="utf-8")

        subprocess.run(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "ec",
                "-pkeyopt",
                "ec_paramgen_curve:prime256v1",
                "-nodes",
                "-days",
                "365",
                "-config",
                str(cfg_file),
                "-extensions",
                "v3_req",
                "-keyout",
                str(raw_key),
                "-out",
                str(raw_cert),
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        os.chmod(raw_key, 0o600)
        os.chmod(raw_cert, 0o644)
        os.replace(raw_key, key_path)
        os.replace(raw_cert, cert_path)

    os.chmod(key_path, 0o600)
    os.chmod(cert_path, 0o644)
    return cert_path, key_path, cert_fingerprint_sha256(cert_path)
