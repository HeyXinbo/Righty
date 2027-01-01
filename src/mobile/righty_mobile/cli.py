"""Command-line interface for Righty Mobile."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from datetime import datetime
from pathlib import Path

import uvicorn

from .bridge import BridgeError, RightyMobileBridge
from .config import (
    BridgeConfig,
    default_bots_toml,
    default_codex_home,
    default_codex_socket,
    default_state_dir,
)
from .server import create_app
from .store import AllowlistStore, AuthStore
from .tls import cert_fingerprint_sha256, detect_local_ips, ensure_tls_cert


def _fmt_ts(ts: float | None) -> str:
    if not ts:
        return "-"
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


def _configure_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )


def _cmd_serve(args: argparse.Namespace) -> int:
    _configure_logging()
    codex_home = Path(args.codex_home).expanduser()
    codex_socket = (
        Path(args.codex_socket).expanduser()
        if args.codex_socket
        else default_codex_socket(codex_home)
    )
    if args.lan:
        from ipaddress import ip_address, ip_network

        nets = [ip_network(cidr) for cidr in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")]
        args.host = next(
            (ip for ip in detect_local_ips() if any(ip_address(ip) in n for n in nets)), None
        )
        if not args.host:
            print("未找到私有 IPv4 地址，请用 --host 指定 Mac 的局域网地址。", file=sys.stderr)
            return 2
    cfg = BridgeConfig(
        host=args.host,
        port=args.port,
        state_dir=Path(args.state_dir).expanduser(),
        codex_socket=codex_socket,
        codex_home=codex_home,
        bots_toml=Path(args.bots_toml).expanduser(),
        tls_cert=Path(args.tls_cert).expanduser() if args.tls_cert else None,
        tls_key=Path(args.tls_key).expanduser() if args.tls_key else None,
        tls_sans=tuple(args.tls_san or ()),
        regenerate_tls=args.regenerate_tls,
        insecure_http_loopback=args.insecure_http_loopback_only,
        allow_threads=tuple(args.allow_thread or ()),
        allow_cwds=tuple(args.allow_cwd or ()),
    )
    try:
        cfg.validate()
    except ValueError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 2

    store = AuthStore(cfg.state_dir / "auth.json")
    allow = AllowlistStore(
        cfg.state_dir / "allowlist.json",
        extra_threads=cfg.allow_threads,
        extra_cwds=cfg.allow_cwds,
    )

    ssl_certfile: str | None = None
    ssl_keyfile: str | None = None
    scheme = "http" if cfg.insecure_http_loopback else "https"
    fingerprint: str | None = None

    if not cfg.insecure_http_loopback:
        if cfg.tls_cert and cfg.tls_key:
            ssl_certfile = str(cfg.tls_cert)
            ssl_keyfile = str(cfg.tls_key)
            fingerprint = cert_fingerprint_sha256(cfg.tls_cert)
        else:
            cert_path, key_path, fingerprint = ensure_tls_cert(
                cfg.state_dir,
                extra_sans=(*cfg.tls_sans, cfg.host),
                regenerate=cfg.regenerate_tls,
            )
            ssl_certfile = str(cert_path)
            ssl_keyfile = str(key_path)

    print(f"Righty Mobile 桥接服务准备启动 ({scheme.upper()})")
    print(f"  监听地址: {scheme}://{cfg.host}:{cfg.port}")
    if cfg.host == "0.0.0.0":
        for ip in detect_local_ips():
            if ip != "127.0.0.1":
                print(f"  局域网地址: {scheme}://{ip}:{cfg.port}")
    if fingerprint:
        print(f"  TLS SHA-256 指纹: {fingerprint}")
    print(f"  Codex Unix 套接字: {cfg.codex_socket}")
    print(f"  状态目录: {cfg.state_dir}")
    allow_snap = allow.snapshot()
    if not allow_snap["thread_ids"] and not allow_snap["cwds"]:
        print("  会话白名单: 当前为空（默认拒绝所有会话）")
        print(
            f"    添加目录: uv run --project src/mobile righty-mobile allow add-cwd /项目绝对路径 --state-dir {cfg.state_dir}"
        )
    else:
        print(
            f"  会话白名单: {len(allow_snap['thread_ids'])} 个会话 ID, {len(allow_snap['cwds'])} 个目录"
        )

    if args.print_pair_code:
        info = store.create_pairing_code(label="启动配对", ttl_seconds=300)
        display_host = cfg.host if cfg.host != "0.0.0.0" else "127.0.0.1"
        print(f"  一次性配对码（5 分钟有效）: {info.code}")
        print(f"  快速配对链接: {scheme}://{display_host}:{cfg.port}/#pair={info.code}")

    app = create_app(cfg, auth_store=store, allowlist=allow)
    uvicorn.run(
        app,
        host=cfg.host,
        port=cfg.port,
        access_log=False,
        proxy_headers=False,
        timeout_graceful_shutdown=3,
        ssl_certfile=ssl_certfile,
        ssl_keyfile=ssl_keyfile,
        log_level="warning",
    )
    return 0


def _cmd_pair_create(args: argparse.Namespace) -> int:
    store = AuthStore(Path(args.state_dir).expanduser() / "auth.json")
    info = store.create_pairing_code(label=args.label, ttl_seconds=args.ttl)
    if args.json:
        print(
            json.dumps(
                {
                    "id": info.id,
                    "code": info.code,
                    "label": info.label,
                    "expiresAt": info.expires_at,
                },
                ensure_ascii=False,
            )
        )
    else:
        print(f"一次性配对码: {info.code}")
        print(f"有效期至: {_fmt_ts(info.expires_at)}")
        if info.label:
            print(f"备注: {info.label}")
        print("在手机打开网页后输入配对码，或在地址后附带 #pair=" + info.code)
    return 0


def _cmd_devices(args: argparse.Namespace) -> int:
    store = AuthStore(Path(args.state_dir).expanduser() / "auth.json")
    if args.devices_cmd == "list":
        devices = store.list_devices()
        if args.json:
            print(json.dumps([d.public_dict() for d in devices], ensure_ascii=False, indent=2))
            return 0
        if not devices:
            print("暂无已配对设备。")
            return 0
        for d in devices:
            state = "有效" if d.revoked_at is None else f"已撤销 ({_fmt_ts(d.revoked_at)})"
            print(f"{d.id}  {d.name}  [{state}]  最近访问: {_fmt_ts(d.last_seen_at)}")
        return 0
    if args.devices_cmd == "revoke":
        if store.revoke_device(args.device_id):
            print(f"已撤销设备 {args.device_id}。")
            return 0
        print(f"未找到可撤销的设备 {args.device_id}。", file=sys.stderr)
        return 1
    if args.devices_cmd == "revoke-all":
        n = store.revoke_all()
        print(f"已撤销 {n} 台设备。")
        return 0
    return 2


def _cmd_allow(args: argparse.Namespace) -> int:
    allow = AllowlistStore(Path(args.state_dir).expanduser() / "allowlist.json")
    if args.allow_cmd == "list":
        snap = allow.snapshot()
        if args.json:
            print(json.dumps(snap, ensure_ascii=False, indent=2))
            return 0
        print("允许的会话 ID:")
        for tid in snap["thread_ids"] or ["(无)"]:
            print(f"  - {tid}")
        print("允许的项目目录:")
        for cwd in snap["cwds"] or ["(无)"]:
            print(f"  - {cwd}")
        return 0
    if args.allow_cmd == "add-thread":
        allow.add_thread(args.thread_id)
        print(f"已加入白名单会话: {args.thread_id}")
        return 0
    if args.allow_cmd == "remove-thread":
        if allow.remove_thread(args.thread_id):
            print(f"已移除白名单会话: {args.thread_id}")
            return 0
        print(f"未找到白名单会话: {args.thread_id}", file=sys.stderr)
        return 1
    if args.allow_cmd == "add-cwd":
        resolved = allow.add_cwd(args.path)
        print(f"已加入白名单目录: {resolved}")
        return 0
    if args.allow_cmd == "remove-cwd":
        if allow.remove_cwd(args.path):
            print(f"已移除白名单目录: {args.path}")
            return 0
        print(f"未找到白名单目录: {args.path}", file=sys.stderr)
        return 1
    return 2


async def _status_async(cfg: BridgeConfig) -> dict:
    store = AuthStore(cfg.state_dir / "auth.json")
    allow = AllowlistStore(cfg.state_dir / "allowlist.json")
    bridge = RightyMobileBridge(cfg, store, allow)
    await bridge.start()
    try:
        connected = await bridge.rpc.wait_connected(timeout=3.0)
        loaded_count = None
        bots = []
        if connected:
            try:
                loaded_ids = await bridge._fetch_loaded_ids()
                loaded_count = len(loaded_ids)
                bots = await bridge.list_bots()
            except BridgeError as exc:
                print(exc.message, file=sys.stderr)
        return {
            "codexSocket": str(cfg.codex_socket),
            "codexConnected": connected,
            "loadedThreads": loaded_count,
            "enabledRightyBots": [b["id"] for b in bots],
            "activeDevices": sum(1 for d in store.list_devices() if d.revoked_at is None),
            "allowlist": allow.snapshot(),
            "lastError": bridge.rpc.last_error,
        }
    finally:
        await bridge.close()


def _cmd_status(args: argparse.Namespace) -> int:
    codex_home = Path(args.codex_home).expanduser()
    codex_socket = (
        Path(args.codex_socket).expanduser()
        if args.codex_socket
        else default_codex_socket(codex_home)
    )
    cfg = BridgeConfig(
        state_dir=Path(args.state_dir).expanduser(),
        codex_socket=codex_socket,
        codex_home=codex_home,
        bots_toml=Path(args.bots_toml).expanduser(),
    )
    result = asyncio.run(_status_async(cfg))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="righty-mobile",
        description="Righty Mobile HTTPS web bridge for shared Codex App Server",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    common_state = argparse.ArgumentParser(add_help=False)
    common_state.add_argument(
        "--state-dir",
        default=str(default_state_dir()),
        help="State directory for auth, allowlist, and TLS files",
    )

    p_serve = sub.add_parser("serve", parents=[common_state], help="Start the mobile HTTPS bridge")
    bind = p_serve.add_mutually_exclusive_group()
    bind.add_argument("--lan", action="store_true", help="Bind to a detected private IPv4 address")
    bind.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    p_serve.add_argument("--port", type=int, default=8765, help="Bind port (default: 8765)")
    p_serve.add_argument("--codex-socket", default=None, help="Path to Codex Unix domain socket")
    p_serve.add_argument("--codex-home", default=str(default_codex_home()), help="CODEX_HOME path")
    p_serve.add_argument("--bots-toml", default=str(default_bots_toml()), help="Path to bots.toml")
    p_serve.add_argument("--allow-thread", action="append", default=[], help="Allowlist thread ID")
    p_serve.add_argument("--allow-cwd", action="append", default=[], help="Allowlist project cwd")
    p_serve.add_argument("--tls-cert", default=None, help="Custom TLS certificate PEM")
    p_serve.add_argument("--tls-key", default=None, help="Custom TLS private key PEM")
    p_serve.add_argument("--tls-san", action="append", default=[], help="Extra SAN (IP or DNS)")
    p_serve.add_argument(
        "--regenerate-tls", action="store_true", help="Regenerate self-signed cert"
    )
    p_serve.add_argument(
        "--insecure-http-loopback-only",
        action="store_true",
        help="Allow plain HTTP ONLY when bound to loopback",
    )
    p_serve.add_argument(
        "--print-pair-code",
        action="store_true",
        help="Generate and print a one-time pairing code at startup",
    )
    p_serve.set_defaults(func=_cmd_serve)

    p_pair = sub.add_parser("pair", help="Manage one-time pairing codes")
    pair_sub = p_pair.add_subparsers(dest="pair_cmd", required=True)
    p_pair_create = pair_sub.add_parser(
        "create", parents=[common_state], help="Create pairing code"
    )
    p_pair_create.add_argument("--label", default="", help="Optional label for this pairing code")
    p_pair_create.add_argument("--ttl", type=int, default=300, help="TTL in seconds (default: 300)")
    p_pair_create.add_argument("--json", action="store_true", help="Output JSON")
    p_pair_create.set_defaults(func=_cmd_pair_create)

    p_dev = sub.add_parser("devices", help="List or revoke paired devices")
    dev_sub = p_dev.add_subparsers(dest="devices_cmd", required=True)
    p_dev_list = dev_sub.add_parser("list", parents=[common_state], help="List paired devices")
    p_dev_list.add_argument("--json", action="store_true", help="Output JSON")
    p_dev_list.set_defaults(func=_cmd_devices)
    p_dev_rev = dev_sub.add_parser("revoke", parents=[common_state], help="Revoke a device")
    p_dev_rev.add_argument("device_id")
    p_dev_rev.set_defaults(func=_cmd_devices)
    p_dev_rev_all = dev_sub.add_parser("revoke-all", parents=[common_state], help="Revoke all")
    p_dev_rev_all.set_defaults(func=_cmd_devices)

    p_allow = sub.add_parser("allow", help="Manage session/project allowlist")
    allow_sub = p_allow.add_subparsers(dest="allow_cmd", required=True)
    p_allow_list = allow_sub.add_parser("list", parents=[common_state], help="Show allowlist")
    p_allow_list.add_argument("--json", action="store_true", help="Output JSON")
    p_allow_list.set_defaults(func=_cmd_allow)
    for name, arg_name in [
        ("add-thread", "thread_id"),
        ("remove-thread", "thread_id"),
        ("add-cwd", "path"),
        ("remove-cwd", "path"),
    ]:
        sp = allow_sub.add_parser(name, parents=[common_state])
        sp.add_argument(arg_name)
        sp.set_defaults(func=_cmd_allow)

    p_status = sub.add_parser("status", parents=[common_state], help="Read-only bridge status")
    p_status.add_argument("--codex-socket", default=None)
    p_status.add_argument("--codex-home", default=str(default_codex_home()))
    p_status.add_argument("--bots-toml", default=str(default_bots_toml()))
    p_status.set_defaults(func=_cmd_status)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))
