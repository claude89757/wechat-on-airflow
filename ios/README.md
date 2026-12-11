# Zacks Tennis · Native SwiftUI iOS App

Pure SwiftUI iOS 17+ native client (iPhone-only) for the Shenzhen tennis court availability alert platform.
See [ADR 0017](../docs/adr/0017-ios-native-app.md) for the full architectural contract.

## Architecture Highlights

- **Isolated backend**: Connects only to `/api/ios/*` backed by PostgreSQL schema `zacks_ios`, sharing `zacks.venue_status` and `zacks.observed_slots` read-only.
- **Configurable API Base URL**: Defined in `Config/Debug.xcconfig` and `Config/Release.xcconfig` so development runs against Cloudflare edge while allowing a zero-code-change switch to a domestic ICP-filed reverse-proxy domain if required for China Mainland distribution.
- **Zero-SDK booking flow (V1.0)**: Venue detail sheets display the official WeChat Mini Program name and provide one-tap copy of the `#小程序://...` booking link.
- **Monorepo CI isolation**: Changes under `ios/` only trigger `.github/workflows/ios-pr-check.yml` and do not run Airflow, Web, or Sender builds/deployments.

## Local Setup & Build

```bash
brew install xcodegen
cd ios
xcodegen generate
open ZacksTennis.xcodeproj
```

Command-line simulator build check:

```bash
cd ios
xcodebuild \
  -project ZacksTennis.xcodeproj \
  -scheme ZacksTennisApp \
  -destination 'generic/platform=iOS Simulator' \
  CODE_SIGNING_ALLOWED=NO \
  build-for-testing
```
