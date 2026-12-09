# 🌃 [Nightwave Plaza](https://plaza.one) iOS App

iOS client for **Nightwave Plaza**, an ad-free 24/7 vaporwave radio station.

[![App Store](https://img.shields.io/itunes/v/1532678227.svg?label=App%20Store&logo=apple&style=flat-square)](https://apps.apple.com/us/app/nightwave-plaza/id1532678227)

## Requirements

- Xcode 27.1 or newer
- `jq` for the fetch script (`brew install jq`)

## Building

1. Download the latest web UI bundle:

```
./Scripts/fetch_view.sh
```

Run `./Scripts/fetch_view.sh dev` for the dev snapshot.

2. Create `AppConfig.xcconfig` in the project root (gitignored):

```
SENTRY_DSN =
```

Leave the value empty if you do not need Sentry.

3. Open `NightwavePlaza.xcodeproj` and build. Swift Package Manager resolves Sentry and Swifter on the first build.

## How it works

- `Scripts/fetch_view.sh` downloads the pre-built web UI into `NightwavePlaza/WebApp`, which git ignores.
- On launch, the app starts a local server on `127.0.0.1:8080` and opens it in a WKWebView.
- The web UI sends playback, background, sleep timer, theme color, and language commands to Swift over a JS bridge.
- The app reads ID3 tags from the HLS stream and fetches song details from the Plaza API for the lock screen.

## License

This project uses the [MIT License](LICENSE).
