#!/usr/bin/env bash
# Build a signed universal APK with only the JDK and Google's Android SDK.
set -euo pipefail
umask 077
here=$(cd "$(dirname "$0")" && pwd)
root=$(cd "$here/../../.." && pwd)
sdk=${ANDROID_HOME:?Set ANDROID_HOME to an Android SDK with API 35}
tools="$sdk/build-tools/35.0.0"
platform="$sdk/platforms/android-35/android.jar"
host=${1:-${RIGHTY_MOBILE_HOST:-$(cat "$here/default-host.txt")}}
host=$(printf '%s' "$host" | LC_ALL=C tr '[:upper:]' '[:lower:]')
host=${host#https://}
host=${host%/}
host=${host%:443}
if [[ ${#host} -gt 253 || ! $host =~ ^([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$ ]]; then
    echo "Expected a public HTTPS hostname without a path" >&2
    exit 2
fi
version=$(sed -n 's/^version = "\(.*\)"/\1/p' "$root/Cargo.toml")
repo=${RIGHTY_RELEASE_REPO:-HeyXinbo/Righty}
[[ $repo =~ ^[a-zA-Z0-9][a-zA-Z0-9-]*/[a-zA-Z0-9][a-zA-Z0-9._-]*$ ]] || exit 2
[[ $version =~ ^(0|[1-9][0-9]{0,3})(\.(0|[1-9][0-9]{0,2})){2}$ ]] || exit 2
code=$(awk -F. '{printf "%.0f", $1*1000000+$2*1000+$3}' <<<"$version")
(( code > 0 && code <= 2100000000 )) || exit 2
out="$root/dist/Righty-$version-android.apk"
work=$(mktemp -d)
trap 'rm -r "$work"' EXIT
mkdir -p "$work"/{classes,dex,assets/web} "$root/dist"
cp "$here"/../righty_mobile/web/{app.js,web-preview.js,locale.js,markdown-it.min.js,index.html,righty.svg,styles.css,mobile.webmanifest} "$work/assets/web/"
cp "$here/ZXing-LICENSE.txt" "$work/assets/"
printf 'ZXing Core 3.5.3, Copyright ZXing authors. See ZXing-LICENSE.txt.\n' > "$work/assets/NOTICE"
cat > "$work/Endpoint.java" <<JAVA
package ai.righty.mobile;
final class Endpoint {
    static final String HOST = "$host";
    static final String REPO = "$repo";
}
JAVA
lib="$work/zxing.jar"
if [[ -n ${ZXING_JAR:-} ]]; then
    cp "$ZXING_JAR" "$lib"
else
    curl -fsSL --retry 2 https://repo.maven.apache.org/maven2/com/google/zxing/core/3.5.3/core-3.5.3.jar -o "$lib"
fi
[[ $(shasum -a 256 "$lib" | awk '{print $1}') == 8d8064c1636fdaef7189dd9055c7d59950a8940a12f2293956446ec3c109fd82 ]]
"$tools/aapt2" compile --dir "$here/res" -o "$work/res.zip"
"$tools/aapt2" link -o "$work/app.apk" -I "$platform" --manifest "$here/AndroidManifest.xml" \
    --version-code "$code" --version-name "$version" -A "$work/assets" "$work/res.zip"
javac --release 8 -encoding UTF-8 -cp "$platform:$lib" -d "$work/classes" \
    "$here"/java/ai/righty/mobile/*.java "$work/Endpoint.java"
javac --release 8 -encoding UTF-8 -cp "$work/classes:$lib:$platform" -d "$work/tests" "$here"/test/*.java
java -cp "$work/tests:$work/classes:$lib" ai.righty.mobile.PairingTest
java -cp "$work/tests:$work/classes:$platform" ai.righty.mobile.ReleaseTest "$version" "$code"
jar cf "$work/app.jar" -C "$work/classes" .
"$tools/d8" --release --min-api 26 --lib "$platform" --output "$work/dex" "$work/app.jar" "$lib"
(cd "$work/dex" && zip -q -0 "$work/app.apk" classes.dex)
"$tools/zipalign" -f 4 "$work/app.apk" "$work/aligned.apk"
keys=${RIGHTY_ANDROID_KEYS:-"$HOME/.config/righty-release/android"}
mkdir -p "$keys"
if [[ ! -e "$keys/righty.p12" && ! -e "$keys/store.pass" ]]; then
    openssl rand -hex 32 > "$keys/store.pass"
    keytool -genkeypair -keystore "$keys/righty.p12" -alias righty -storetype PKCS12 \
        -keyalg RSA -keysize 3072 -validity 10000 -dname 'CN=Righty Android' \
        -storepass:file "$keys/store.pass"
fi
"$tools/apksigner" sign --ks "$keys/righty.p12" --ks-key-alias righty --ks-pass "file:$keys/store.pass" \
    --v4-signing-enabled false --out "$work/signed.apk" "$work/aligned.apk"
"$tools/apksigner" verify --verbose "$work/signed.apk"
"$tools/zipalign" -c 4 "$work/signed.apk"
mv "$work/signed.apk" "$out"
shasum -a 256 "$out"
