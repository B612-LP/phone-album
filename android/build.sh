#!/bin/bash
# Standalone SDK build. Only the APK and intermediate public artifacts go in build/.
set -euo pipefail
umask 077
root="$(cd -- "$(dirname -- "$0")" && pwd -P)"
sdk="${ALBUM_SDK:-$HOME/.cache/phone-album-sdk}"
tools="${ALBUM_TOOLS:-$sdk/android-16}"
platform="${ALBUM_PLATFORM:-$sdk/android-36/android.jar}"
export JAVA_HOME="${ALBUM_JDK:-/opt/homebrew/opt/openjdk}"
export PATH="$JAVA_HOME/bin:$PATH"
keys="$HOME/.local/share/phone-album"
store="$keys/signing.p12"
pass="$keys/signing.pass"
mkdir -p "$root/build" "$keys"
work="$(mktemp -d "$root/build/work.XXXXXXXX")"
cleanup() {
    case "$work" in
        "$root"/build/work.????????) [[ ! -L "$work" ]] && rm -rf -- "${work:?}" ;;
    esac
}
trap cleanup EXIT
mkdir -p "$work"/{gen,classes,dex}
"$tools/aapt2" compile --dir "$root/res" -o "$work/res.zip"
"$tools/aapt2" link -I "$platform" --manifest "$root/AndroidManifest.xml" \
    --java "$work/gen" -o "$work/app.apk" "$work/res.zip"
"$JAVA_HOME/bin/javac" -encoding UTF-8 -source 8 -target 8 -Xlint:-options -bootclasspath "$tools/core-lambda-stubs.jar:$platform" \
    -d "$work/classes" "$work/gen/local/spark/album/R.java" "$root"/src/local/spark/album/*.java
"$JAVA_HOME/bin/jar" cf "$work/app.jar" -C "$work/classes" .
"$tools/d8" --min-api 34 --lib "$platform" --output "$work/dex" "$work/app.jar"
zip -qj -0 "$work/app.apk" "$work/dex/classes.dex"
"$tools/zipalign" -f 4 "$work/app.apk" "$work/aligned.apk"
if [[ ! -f "$store" ]]; then
    if [[ ! -f "$pass" ]]; then
        (set -o noclobber; openssl rand -hex 32 > "$pass")
    fi
    "$JAVA_HOME/bin/keytool" -genkeypair -noprompt -alias album -keyalg RSA -keysize 3072 \
        -validity 10000 -dname 'CN=Local Phone Album' -storetype PKCS12 \
        -keystore "$store" -storepass:file "$pass"
fi
"$tools/apksigner" sign --ks "$store" --ks-key-alias album --ks-pass "file:$pass" \
    --v4-signing-enabled false --out "$work/album.apk" "$work/aligned.apk"
"$tools/apksigner" verify --verbose "$work/album.apk"
cp "$work/album.apk" "$root/build/album.apk"
printf 'APK: %s\n' "$root/build/album.apk"
