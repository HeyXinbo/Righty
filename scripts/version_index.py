"""Update the stable component index from a published GitHub release."""
import argparse
import json
from pathlib import Path
import re
import sys

VERSION = re.compile(r"(0|[1-9][0-9]{0,3})\.(0|[1-9][0-9]{0,2})\.(0|[1-9][0-9]{0,2})")
SHA256 = re.compile(r"sha256:([0-9a-f]{64})")
ROOT = Path(__file__).resolve().parents[1]


def number(version):
    match = VERSION.fullmatch(version)
    if not match:
        raise ValueError("Expected a stable major.minor.patch version")
    return tuple(map(int, match.groups()))


def updated(current, release, *, require_android=True):
    if current.get("schema") != 1:
        raise ValueError("Unexpected version.json schema")
    if release["isDraft"] or release["isPrerelease"]:
        raise ValueError("Only a public stable release may update version.json")
    tag = release["tagName"]
    if not tag.startswith("v"):
        raise ValueError("Expected a v-prefixed stable tag")
    version = tag[1:]
    parts = number(version)
    assets = {item["name"]: item for item in release["assets"]}

    def require(name):
        asset = assets.get(name)
        if not asset or asset["state"] != "uploaded" or asset["size"] <= 0:
            raise ValueError(f"Missing or incomplete asset: {name}")
        return asset

    def advance(component, **metadata):
        if component in current and number(current[component]["version"]) > parts:
            return
        result[component] = {"version": version, **metadata}

    result = dict(current)
    # Today's stable bundle delivers the plugin executable and the Mac helper together.
    for name in ("righty-macos-aarch64", "manifest.txt", "manifest.sig",
                 f"Righty-{version}-macos-aarch64.dmg"):
        require(name)
    advance("plugin")
    advance("mac")
    name = f"Righty-{version}-android.apk"
    if require_android or name in assets:
        apk = require(name)
        match = SHA256.fullmatch(apk.get("digest") or "")
        if not match or apk["size"] > 64 * 1024 * 1024:
            raise ValueError("Invalid APK SHA-256 or size")
        advance("mobile", size=apk["size"], sha256=match.group(1))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--allow-missing-apk", action="store_true", help="For unsigned forks only")
    parser.add_argument("--file", type=Path, default=ROOT / "version.json")
    args = parser.parse_args()
    path = args.file
    current = json.loads(path.read_text()) if path.exists() else {"schema": 1}
    result = updated(current, json.load(sys.stdin), require_android=not args.allow_missing_apk)
    if result != current:
        path.write_text(json.dumps(result, indent=2) + "\n")


if __name__ == "__main__":
    main()
