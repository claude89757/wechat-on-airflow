# 0017: Pure SwiftUI Native iOS App with Isolated `zacks_ios` Core

Date: 2026-12-11. Status: accepted design (M1 foundation implemented; M2–M4 follow in phased milestones).

## Context

The production Shenzhen tennis availability platform serves subscribers via a responsive React web app,
host-owned Tencent SES email delivery, and durable WeChat group alerts backed by PostgreSQL schema `zacks`.
Court release windows are short, making native iOS push notifications (APNs) significantly more timely
than email while offering a clean native subscription model via StoreKit 2.

## Decision

1. **Pure SwiftUI native iOS client (`ios/` in this Monorepo)**
   - Target iOS 17.0+, iPhone-only (portrait primary), with a 3-tab structure (`空场 / 订阅 / 我的`),
     native `WidgetKit` home/lock-screen widgets, and the existing 6-state Lulu visual language.
   - Omit web-only modules that conflict with App Store guidelines or add unnecessary privacy scope:
     WeChat Pay coffee QR, legacy invite code redemption, gear promo popup, WeChat group QR sheet,
     community user directory, and admin panel.
   - Zero WeChat OpenSDK in V1.0: venue detail sheets present the booking mini-program name and
     one-tap copy of the `#小程序://...` booking link from `booking_links.py`.

2. **Completely isolated Apple-only identity and PostgreSQL schema `zacks_ios`**
   - iOS users authenticate solely via Sign in with Apple (`apple_sub`) and are isolated from the
     existing email-keyed Web accounts in schema `zacks`.
   - iOS does not send email reminders (APNs push only), removing any dependency on Apple Private
     Email Relay or Tencent SES for iOS traffic.
   - Store all iOS durable state (users, rotating refresh tokens, push devices, StoreKit 2
     entitlements/transactions, Apple Server Notifications V2 events, subscriptions, playing-date
     pauses, `push_outbox`, and daily push quotas) in a dedicated PostgreSQL schema `zacks_ios`.
   - Share `zacks.venues` / `zacks.venue_status` / `zacks.observed_slots` strictly read-only from the
     shared Airflow observation pipeline without altering `zacks` schema revisions or existing tables.
   - Maintain an independent `zacks_ios.runtime_control.push_enabled` delivery switch so iOS push
     delivery cannot disrupt existing email or WeChat delivery.

3. **Native StoreKit 2 subscriptions and self-hosted verification**
   - Single subscription group `Zacks Pro` (monthly / quarterly / yearly + 7-day introductory trial),
     differentiated by subscription rule limit (2 vs 20), duration (7–14d vs ongoing), daily push
     quota & priority (10 vs 200 + Time Sensitive), and WidgetKit access.
   - Verify StoreKit 2 JWS payloads on `zacks-api`, reconcile via App Store Server API and Server
     Notifications V2 webhooks, and use Apple native Offer Codes for promotional access.

4. **China Mainland ICP filing resilience & review readiness**
   - Keep `API_BASE_URL` configurable via `.xcconfig` so development and TestFlight run through the
     existing Cloudflare edge (`/api/ios/*`) while allowing a zero-code-change switch to a domestic
     ICP-filed reverse proxy domain if China App Store ICP exemption is declined.
   - Support guest browsing without login (`5.1.1(v)`), instant self-service account deletion with
     Apple `/auth/revoke`, friendly off-hours status copy for Shenzhen overnight windows (Cupertino
     daytime review), and a rate-limited user-facing self-test push button.

5. **Scoped Monorepo CI and release isolation**
   - Classify `ios/**` and `.github/workflows/ios-*.yml` as the isolated `ios` CI surface in
     `scripts/release_plan.py` so iOS-only changes never trigger Airflow, Web, Sender, or Docker
     checks/deployments.
   - Run SwiftUI build/test checks on macOS GitHub Actions (`ios-pr-check.yml`) and automate signed
     TestFlight/App Store releases via `xcodebuild` + `asc` CLI (`ios-release.yml`, introduced in M2).
