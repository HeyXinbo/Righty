#!/usr/bin/env bash
# Embed the Rust bridge alongside the native menu bar app.
set -euo pipefail
out=${1:?expected output directory}
version=${2:?expected version}
work=$(mktemp -d)
trap 'rm -r "$work"' EXIT
app="$work/Righty Mobile.app"
bin="$app/Contents/MacOS"
mkdir -p "$bin"
src="$PWD/src/mobile"
resources="$app/Contents/Resources"
icons="$work/Righty.iconset"
mkdir -p "$resources" "$icons"
sips -s format png -z 1024 1024 "$src/web/righty.svg" --out "$work/Righty.png" >/dev/null
for points in 16 32 128 256 512; do
  for scale in 1 2; do
    suffix=""
    if [[ "$scale" == 2 ]]; then suffix="@2x"; fi
    pixels=$((points * scale))
    sips -Z "$pixels" "$work/Righty.png" --out "$icons/icon_${points}x${points}${suffix}.png" >/dev/null
  done
done
iconutil -c icns "$icons" -o "$resources/Righty.icns"
sips -s format png -z 36 36 "$src/brand/mark.svg" --out "$resources/MenuTemplate.png" >/dev/null
bridge="$src/bridge-rs"
cargo build --locked --release --manifest-path "$bridge/Cargo.toml" --target-dir "$bridge/target"
install -m 755 "$bridge/target/release/righty-bridge" "$bin/righty-bridge"
xcrun swiftc -target "$(uname -m)-apple-macos13" -O "$src/macos/main.swift" -o "$bin/Righty Mobile"
cat > "$app/Contents/Info.plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>CFBundleName</key><string>Righty Mobile</string>
<key>CFBundleIdentifier</key><string>com.yikebocai.righty.mobile</string>
<key>CFBundleExecutable</key><string>Righty Mobile</string>
<key>CFBundleIconFile</key><string>Righty.icns</string>
<key>CFBundlePackageType</key><string>APPL</string>
<key>CFBundleVersion</key><string>$version</string>
<key>CFBundleShortVersionString</key><string>$version</string>
<key>LSMinimumSystemVersion</key><string>13.0</string>
<key>LSUIElement</key><true/>
<key>LSMultipleInstancesProhibited</key><true/>
<key>NSLocalNetworkUsageDescription</key><string>允许已配对的手机通过局域网连接这台 Mac 上的 Righty。</string>
</dict></plist>
PLIST
xcrun swiftc -target "$(uname -m)-apple-macos13" -O "$src/macos/preview.swift" -o "$bin/righty-preview"
codesign --force --sign - "$bin/righty-preview"
codesign --force --sign - "$bin/righty-bridge"
codesign --force --sign - "$app"
codesign --verify --strict --deep "$app"
ditto -c -k --keepParent --norsrc "$app" "$out/mobile.zip"
