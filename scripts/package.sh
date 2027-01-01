#!/usr/bin/env bash
# Create a self-contained installer using exactly the release installer's verification logic.
set -euo pipefail
version=${1:?expected version}
dir=${2:-dist}
[[ $version =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]
grep -Fxq "righty stable $version" "$dir/manifest.txt"
openssl dgst -sha256 -verify assets/release.pem -signature "$dir/manifest.sig" "$dir/manifest.txt"
bin="$dir/righty-macos-aarch64"
[[ -s $bin ]]
name=$(basename "$bin")
expected=$(awk -v name="$name" '$2==name {print $1}' "$dir/manifest.txt")
[[ $(openssl dgst -sha256 "$bin" | awk '{print $NF}') == "$expected" ]]
(
  work=$(mktemp -d)
  trap 'rm -r "$work"' EXIT
  bundle="Righty-$version-${name#righty-}"
  folder="$work/$bundle"
  mkdir "$folder"
  cp "$dir"/manifest.{sig,txt} "$bin" "$folder/"
  chmod +x "$folder/$name"
  # Embed the offline source at build time. The public curl entry point
  # always calls install_righty without arguments.
  sed 's|^install_righty$|install_righty "$(CDPATH= cd "$(dirname "$0")" \&\& pwd)"|' install.sh >"$folder/install.sh"
  chmod +x "$folder/install.sh"
  sh -n "$folder/install.sh"
  scripts/macos/build.sh "$version" aarch64 "$work" "$dir"
)
