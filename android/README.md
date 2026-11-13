# Android app

This folder holds the source for `dist/business-operator.apk`.

## It is a real native app, not a website in a wrapper

Worth stating plainly, because it is a reasonable thing to wonder about: the
interface you see in the app is the operator's web UI, but the APK itself is a
genuine Android application. It is not HTML pretending to be an app.

| Layer | Language / format | What it does |
|---|---|---|
| App shell | **Java** (`java/dev/openhands/operator/MainActivity.java`) | Native Android `Activity`, back-button handling, downloads, server setting |
| Compiled to | **DEX bytecode** (`classes.dex`) | What Android actually executes |
| Resources | **Android XML** (`AndroidManifest.xml`, `res/values/*.xml`) | App name, icon, theme, permissions |
| Interface | HTML/CSS/JS | The operator's UI, rendered in a native `WebView` |

So both are true: the app is native Java, and the interface inside it is the
web UI. That is a deliberate split, not a shortcut. The interface is where all
the changes happen, so keeping it on the server means you get updates without
reinstalling anything.

No Gradle and no Android Studio are needed. The build script calls the SDK
tools directly, which keeps the whole thing to one readable file.

## What the app does

- Hosts the operator's interface in a `WebView` with JavaScript and local storage enabled.
- Asks for the server address on first run and remembers it.
- Keeps the sign-in cookie so you do not log in on every launch.
- Shows a clear error screen with a retry button when the server is unreachable.
- Sends report downloads to Android's download manager, so files land in your Downloads folder.
- Opens outside links in your normal browser rather than trapping them in the app.
- Uses the back button to walk the app's own history first.

It holds **no credentials and no business logic**. All the work happens on the
server, so this file stays small and easy to audit.

## Building it yourself

Requirements:

- JDK 17 or newer (`openjdk-21-jdk-headless` works)
- Android SDK with `build-tools` and one `platform`
- `ANDROID_HOME` pointing at the SDK

```bash
# One-time SDK setup (Debian/Ubuntu)
sudo apt-get install -y openjdk-21-jdk-headless
mkdir -p /opt/android-sdk/cmdline-tools
curl -sSL -o /tmp/tools.zip \
  https://dl.google.com/android/repository/commandlinetools-linux-11076708_latest.zip
python3 -c "import zipfile;zipfile.ZipFile('/tmp/tools.zip').extractall('/opt/android-sdk/tmp')"
mv /opt/android-sdk/tmp/cmdline-tools /opt/android-sdk/cmdline-tools/latest
export ANDROID_HOME=/opt/android-sdk
yes | $ANDROID_HOME/cmdline-tools/latest/bin/sdkmanager --licenses
$ANDROID_HOME/cmdline-tools/latest/bin/sdkmanager "platforms;android-34" "build-tools;35.0.0"

# Build
./android/build_apk.sh
# -> dist/business-operator.apk
```

### Why build-tools 35, not 34

`d8` in build-tools 34.0.0 (R8 8.2.2) crashes with an internal
`NullPointerException` on the compiled `WebViewClient` subclass. Build-tools
35.0.0 dexes the same classes correctly. The build script picks the newest
build-tools it finds, so 35 is used automatically once installed.

## Signing

The script creates `android/keystore.jks` on first run and reuses it. It is a
debug key with the well-known password `android`, which is fine for installing
on your own phone. It is **not** suitable for publishing to Google Play.

The keystore is excluded from version control, so a fresh clone generates a new
key. Android treats a differently-signed build as a different app: if you
rebuild and the signature changed, uninstall the old app before installing the
new one, or your records in the app's storage may be orphaned. The prebuilt
`dist/business-operator.apk` is already signed and installs normally.

## Installing on a phone

1. Copy `dist/business-operator.apk` to the phone.
2. Tap it. When Android blocks the install, allow your browser or file manager
   to install unknown apps.
3. Tap Install. If Play Protect warns, choose "Install anyway" — expected for
   an app that did not come from the Play Store.
4. Open it, enter your server address, and sign in with `OPERATOR_TOKEN`.

See `../instructions.txt` for the full walkthrough.
