#!/usr/bin/env bash
# Builds a signed, installable Android APK for the AI Business Operator.
#
# The APK is a thin shell: it hosts the operator's web interface and remembers
# which server address you use. The server keeps doing all the real work, so the
# app stays tiny and updates arrive the moment you redeploy the server.
#
# Requires: JDK 17+, Android SDK build-tools + platform (see android/README.md).
#
# Usage: ./android/build_apk.sh
# Output: dist/business-operator.apk
set -euo pipefail
cd "$(dirname "$0")/.."

SDK="${ANDROID_HOME:-${ANDROID_SDK_ROOT:-/opt/android-sdk}}"
BUILD_TOOLS="${BUILD_TOOLS:-$(ls -d "$SDK"/build-tools/* 2>/dev/null | sort -V | tail -1)}"
PLATFORM="${PLATFORM:-$(ls -d "$SDK"/platforms/android-* 2>/dev/null | sort -V | tail -1)}"

[ -n "$BUILD_TOOLS" ] || { echo "ERROR: no Android build-tools found under $SDK"; exit 1; }
[ -n "$PLATFORM" ]    || { echo "ERROR: no Android platform found under $SDK"; exit 1; }

AAPT2="$BUILD_TOOLS/aapt2"
D8="$BUILD_TOOLS/d8"
ZIPALIGN="$BUILD_TOOLS/zipalign"
APKSIGNER="$BUILD_TOOLS/apksigner"
ANDROID_JAR="$PLATFORM/android.jar"

for t in "$AAPT2" "$D8" "$ZIPALIGN" "$APKSIGNER" "$ANDROID_JAR"; do
  [ -e "$t" ] || { echo "ERROR: missing $t"; exit 1; }
done

SRC=android
OUT=build/android
DIST=dist
rm -rf "$OUT"
mkdir -p "$OUT/res" "$OUT/gen" "$OUT/classes" "$OUT/dex" "$DIST"

echo "==> [1/7] Compiling resources"
"$AAPT2" compile --dir "$SRC/res" -o "$OUT/res/resources.zip"

echo "==> [2/7] Linking resources and generating R.java"
"$AAPT2" link \
  -o "$OUT/base.apk" \
  -I "$ANDROID_JAR" \
  --manifest "$SRC/AndroidManifest.xml" \
  --java "$OUT/gen" \
  --min-sdk-version 24 \
  --target-sdk-version 34 \
  "$OUT/res/resources.zip"

echo "==> [3/7] Compiling Java"
# android.jar goes on the classpath, never the bootclasspath: as a bootclasspath it
# hides LambdaMetafactory and javac rejects lambdas. --release 11 pins the java.*
# API to a real Java 11 signature set, which avoids the version mismatch that makes
# d8 fail with an internal NPE on JDK-21-produced Java 8 bytecode.
javac --release 11 -nowarn \
  -classpath "$ANDROID_JAR" \
  -d "$OUT/classes" \
  $(find "$SRC/java" "$OUT/gen" -name '*.java')
[ -n "$(find "$OUT/classes" -name '*.class' -print -quit)" ] || {
  echo "ERROR: javac produced no classes"; exit 1; }

echo "==> [4/7] Dexing"
"$D8" --min-api 24 --output "$OUT/dex" $(find "$OUT/classes" -name '*.class')
[ -f "$OUT/dex/classes.dex" ] || { echo "ERROR: d8 produced no dex"; exit 1; }

echo "==> [5/7] Packaging APK"
cp "$OUT/base.apk" "$OUT/unsigned.apk"
# Copy dex files into the APK zip without re-compressing them.
python3 - "$OUT/unsigned.apk" "$OUT/dex" <<'PY'
import sys, zipfile, os
apk, dexdir = sys.argv[1], sys.argv[2]
with zipfile.ZipFile(apk, 'a', zipfile.ZIP_DEFLATED) as z:
    for name in sorted(os.listdir(dexdir)):
        if name.endswith('.dex'):
            z.write(os.path.join(dexdir, name), name)
            print('  added', name)
PY

echo "==> [6/7] Aligning"
"$ZIPALIGN" -f -p 4 "$OUT/unsigned.apk" "$OUT/aligned.apk"

echo "==> [7/7] Signing"
KEYSTORE="$SRC/keystore.jks"
# A debug keystore is generated once and reused. It is fine for sideloading;
# swap in your own key if you ever publish to Play.
if [ ! -f "$KEYSTORE" ]; then
  echo "    generating a signing key (android/keystore.jks)"
  keytool -genkeypair -v -keystore "$KEYSTORE" -storepass android -keypass android \
    -alias operator -keyalg RSA -keysize 2048 -validity 10000 \
    -dname "CN=AI Business Operator, OU=Personal, O=Personal, L=, S=, C=" >/dev/null 2>&1
fi

"$APKSIGNER" sign \
  --ks "$KEYSTORE" --ks-pass pass:android --key-pass pass:android --ks-key-alias operator \
  --out "$DIST/business-operator.apk" "$OUT/aligned.apk"

"$APKSIGNER" verify --print-certs "$DIST/business-operator.apk" | head -4

echo
echo "==> Built $DIST/business-operator.apk ($(wc -c < "$DIST/business-operator.apk") bytes)"
echo "    Install: copy to the phone and tap it, or run 'adb install $DIST/business-operator.apk'"
