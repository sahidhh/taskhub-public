# taskhub Android client

A small Android app for a self-hosted taskhub server. It shows your task board, lets you capture and edit tasks offline, and starts and reviews runs from your phone.

It does not work alone. You need a running taskhub server. See [self-hosting](../../docs/self-hosting.md) and the [API reference](../../docs/api.md).

## How it works

- The UI is a WebView that loads local files from `app/src/main/assets`.
- A Kotlin bridge (`app/src/main/java/app/taskhub`) does all network calls, the offline outbox, and the cache.
- The page never talks to the network. The token never enters the page.

## Build

Requirements: JDK 17 and the Android SDK 35.

```
./gradlew assembleDebug        # app/build/outputs/apk/debug/app-debug.apk
./gradlew testDebugUnitTest    # Kotlin unit tests
node --test test/*.test.js     # JavaScript tests for the page
```

The debug build also allows plain `http` to `localhost` and `127.0.0.1` for testing. The release build does not.

## Pair the app with your server

1. On your server, run `th device add`. It prints a QR code and a token.
2. Open the app and start pairing.
3. Scan the QR code, or paste the token and the hub URL.

QR scanning uses Google Play Services (code scanner, no camera permission). On a phone without Play Services, paste the token instead.

## Sign a release build

A release APK needs your own signing key. The repository contains no key.

1. Make a key:
   ```
   keytool -genkeypair -v -keystore release.jks -alias release -keyalg RSA -keysize 4096 -validity 10000
   ```
2. Keep `release.jks` and its password safe. If you lose them, you cannot update installed apps.
3. Encode the key: `base64 -w0 release.jks` (Linux) or `[Convert]::ToBase64String([IO.File]::ReadAllBytes("release.jks"))` (PowerShell).
4. In your GitHub repository, add two Actions secrets:
   - `ANDROID_KEYSTORE_B64`: the encoded key
   - `ANDROID_KEY_PASSWORD`: the key and store password
5. Push a tag: `git tag v0.2.0 && git push origin v0.2.0`.

The workflow `.github/workflows/release-apk.yml` (at the repository root) builds a signed APK and attaches it to a GitHub Release.

To build a signed release on your own machine, set these environment variables and run `./gradlew assembleRelease`:

| Variable | Meaning | Default |
|---|---|---|
| `KEYSTORE_FILE` | path to the `.jks` file | none (release stays unsigned) |
| `KEYSTORE_PASSWORD` | store password | none |
| `KEY_ALIAS` | key alias | `release` |
| `KEY_PASSWORD` | key password | the store password |
| `VERSION_NAME` | for example `v1.2.3` (a leading `v` is removed) | `0.1.0` |
| `VERSION_CODE` | integer, must grow with each release | `1` |

## Install and update with Obtainium

1. Install [Obtainium](https://github.com/ImranR98/Obtainium).
2. Add an app with the source URL `https://github.com/<your-user>/<your-repo>`.
3. Obtainium reads the newest GitHub Release and installs the APK. Use the same signing key for every release, or Android refuses the update.

## Security notes

- The pairing token is stored in the Android Keystore with AES-GCM. It never goes to the WebView.
- The app requires `https` for the hub URL. Plain `http` works only for loopback addresses (and in the debug build).
- The WebView is locked down. Only `file:///android_asset/` loads inside it. `https` links open in your browser. All other URLs are blocked. A Content-Security-Policy in `index.html` forbids remote loads and network calls from the page. File and content access are off.
- Backup is off, and the data-extraction rules exclude app data from cloud backup and device transfer.

Read the [threat model](../../docs/threat-model.md). To report a vulnerability, follow [SECURITY.md](../../SECURITY.md).

## Layout

| Path | Content |
|---|---|
| `app/src/main/assets` | the page: `index.html`, `app.js`, `runs.js`, `app.css` |
| `app/src/main/java/app/taskhub` | the bridge, sync, outbox, token store, navigation policy |
| `app/src/test` | Kotlin unit tests |
| `test/` | JavaScript tests, CSP check, shared test vectors |
| `tools/probe.mjs` | end-to-end probe over `adb` against a mock hub |
| `docs/DESIGN.md` | UI design notes |
