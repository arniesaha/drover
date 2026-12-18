# Drover for iOS

Drover is a native iOS client for supervising coding-agent sessions across your
machines. It connects directly to the `/harness` REST and WebSocket API exposed
by `drover-server`.

[Download Drover on the App Store](https://apps.apple.com/in/app/drover/id6814012759)
and pair it with your self-hosted hub over a private network. The requirements
below are for building from source.

Operators preparing a production-lane
TestFlight candidate should follow
[TestFlight runbook](docs/internal-testflight-runbook.md) and
[distribution configuration](docs/distribution.md); that path is separate from
`scripts/deploy-ios.sh` development installs.

## Requirements

- Xcode 16 or newer
- An iOS 18 simulator or device
- [XcodeGen](https://github.com/yonaskolb/XcodeGen)
- A reachable `drover-server`

Install XcodeGen with Homebrew:

```bash
brew install xcodegen
```

## Generate And Build

```bash
cd apps/drover
xcodegen generate
xcodebuild -project Drover.xcodeproj -scheme Drover \
  -destination 'platform=iOS Simulator,name=iPhone 17 Pro' \
  build
```

`Drover.xcodeproj` is generated from `project.yml` and is not committed. Run
`xcodegen generate` after changing the project definition or source layout.

To install on an iPhone, open the generated project in Xcode, select the
`Drover` scheme and your device, choose your development team under Signing &
Capabilities, and press Run. Builds signed with a free Apple developer account
must be installed again after their provisioning profile expires.

The same thing without the GUI, for when the change you are deploying came out
of a terminal in the first place:

```bash
scripts/deploy-ios.sh              # regenerate, build, install, launch
scripts/deploy-ios.sh --no-launch  # stop after installing
scripts/deploy-ios.sh --device iPad
```

It regenerates the project, resolves the first paired device matching the name,
signs with automatic provisioning, and installs over `devicectl`. Override the
team with `DROVER_TEAM_ID`. The device must be paired and unlocked.

## Connect

On a first computer, choose **Set Up Drover** and run the one install command it
shows. The installer starts the hub and local harness, then prints a pairing QR
code. Scan that code in **Pair & Connect**. If the camera is unavailable, use
**Or enter it by hand** and enter the server URL and pairing code from
`drover-server pair`.

After pairing, choose an authenticated supported agent and a project the agent
can read, then send a small task. `drover-server setup-check --host HOST
--harness HARNESS --project PROJECT` is an optional terminal-side diagnosis if
that path is not ready. It reports read-only recovery categories; add `--json`
when a structured result is useful.

Drover v0.1 is intended for trusted private networks. Do not expose the server
directly to the public internet. See [Security](../../docs/security.md) and
[Multi-host setup](../../docs/multi-host.md).

## Push notifications

When a session starts waiting for you, the hub can send an APNs alert. Push is
off until the operator configures the hub's `config.toml`:

```toml
[apns]
enabled = true
key_path = "/path/to/AuthKey_KEYID.p8"   # APNs auth key from the Apple Developer portal
key_id = "KEYID"
team_id = "TEAMID"
bundle_id = "com.arnab.drover"
```

Development builds register `sandbox` device tokens; TestFlight and App Store
builds register `production` tokens. Create the APNs key with **Sandbox &
Production** enabled: a sandbox-only key works for development installs, but
Apple rejects production sends with `BadEnvironmentKeyInToken`, so TestFlight
alerts never arrive. Restart `drover-server` after changing `[apns]`.

If the hub has no usable APNs sender, it refuses the device registration and the
app keeps its own local notifications (foreground watcher and background
refresh) instead of assuming push will arrive. Local alerts are best effort and
depend on iOS scheduling background refresh.

The same refusal covers Apple rejecting delivery after a phone registered. If
Apple rejects one phone's token (`BadDeviceToken`, `Unregistered`, ...), the
hub clears that registration and keeps refusing that token. If Apple rejects
the hub's key or topic for an APNs environment (for example
`BadEnvironmentKeyInToken` from a sandbox-only key and a TestFlight build), the
hub stops offering push for that environment until it restarts and logs one
error naming the key. Throttling and network errors change nothing. The app
re-sends its token each time it comes to the foreground, so it learns of a
rejection there (or on its next launch) and resumes local notifications. The
operator can see the hub's push state in `/readyz` (`push.state` is
`disabled`, `ok` or `degraded`; authenticated callers also see which
environment failed and why).

## Sign out

**Settings → Sign Out** asks the hub to revoke this phone's own credential and
clear its push registration (`DELETE /auth/device/credential`; a device can
only revoke itself), then erases the local token, server address and chat
recovery data. If the hub cannot be reached, or is too old to support the
call, the phone still signs out locally, keeps no credential or queued retry,
and shows a warning; the operator can then revoke it with
`drover-server credentials list` and `drover-server credentials revoke <id>`.

## When the hub is busy

The hub answers `503` with `Retry-After` while it sheds analytical or fleet
load, or while its analytical store recovers. The app never retries sooner than
that delay: session polling, stream reconnects, cockpit and insight loads and
background refresh wait it out (plus a little jitter) and show
"Hub busy, retrying in Ns" instead of an error. Analytical reads (cockpit,
analytics, insights) and session/fleet reads keep separate cooldowns, so a
busy cockpit does not stall the session list or chat. Push registration is not
retried on `503`; the app falls back to local notifications.

## Test

Run these commands from the repository root. Generate the project before
running an Xcode suite:

```bash
(cd apps/drover && xcodegen generate)
```

The `Drover` scheme selects the `DroverTests` target. Run it with an installed
iPhone simulator:

```bash
DROVER_SIMULATOR_ID="$(xcrun simctl list devices available | awk -F '[()]' '/iPhone/ {print $2; exit}')"
test -n "$DROVER_SIMULATOR_ID"
xcodebuild -project apps/drover/Drover.xcodeproj -scheme Drover \
  -destination "id=$DROVER_SIMULATOR_ID" \
  test
```

The `DroverKit` package has a separate test target. Run its full deterministic
suite directly so its recovery and bounded-work tests execute:

```bash
swift test --package-path apps/drover/DroverKit --jobs 2
```

The credential-free deterministic journey and its Accessibility XXXL companion
exercise the app's real navigation against the synthetic `core-journey`
fixture. `CapabilityJourneyUITests` runs the same navigation against the
`capability-journey` fleet. That fleet has a fixture adapter with an unusual
capability mix, Codex without approvals and a legacy host with no matrix
(#420). None of these tests need a server URL, token, or network access:

```bash
DROVER_SIMULATOR_ID="$(xcrun simctl list devices available | awk -F '[()]' '/iPhone/ {print $2; exit}')"
test -n "$DROVER_SIMULATOR_ID"
xcodebuild -project apps/drover/Drover.xcodeproj -scheme DroverUITests \
  -destination "id=$DROVER_SIMULATOR_ID" \
  -only-testing:DroverUITests/DeterministicJourneyUITests \
  -only-testing:DroverUITests/AccessibilityJourneyUITests \
  -only-testing:DroverUITests/CapabilityJourneyUITests \
  test
```

Live UI checks stay opt-in. Run `E2EValidationUITests` only when a developer
has supplied a disposable live server and credential through local environment
variables. Pass them to the test runner without printing their values:

```bash
: "${DROVER_SMOKE_URL:?set a disposable live server URL}"
: "${DROVER_SMOKE_TOKEN:?set a disposable live-server token}"
DROVER_SIMULATOR_ID="$(xcrun simctl list devices available | awk -F '[()]' '/iPhone/ {print $2; exit}')"
test -n "$DROVER_SIMULATOR_ID"
xcodebuild -project apps/drover/Drover.xcodeproj -scheme DroverUITests \
  -destination "id=$DROVER_SIMULATOR_ID" \
  TEST_RUNNER_DROVER_SMOKE_URL="$DROVER_SMOKE_URL" \
  TEST_RUNNER_DROVER_SMOKE_TOKEN="$DROVER_SMOKE_TOKEN" \
  -only-testing:DroverUITests/E2EValidationUITests \
  test
```

`SettingsSmokeUITests` is also manual-only. Do not add either live class to
the required CI selection.

## Release-device evidence

After a production-lane TestFlight upload, use the physical-device checklist in
[TestFlight runbook](docs/internal-testflight-runbook.md) together
with the targets below.

Root records this evidence before release on the smallest supported physical
iPhone. Record the reference iPhone model and OS, app build, local network,
and data fixture. Exercise light and dark appearance, the largest Dynamic
Type size, VoiceOver, Reduce Motion, keyboard and paste, camera pairing,
background and foreground, a notification tap on the build's APNs
environment (production for TestFlight), and a
long-code or diff session.

Measure cached-screen, latest-page, and send-acknowledgement behavior on that
device before comparing the results with the 1 s, 3 s, and 1.5 s targets.
Record an unavailable measurement as unavailable. These observations are
physical-device release evidence, not simulator timings or phone p95 claims.

## Project Layout

```text
apps/drover/
  project.yml       XcodeGen source of truth
  Drover/           SwiftUI app target
  DroverKit/        Client, models, streaming, and presentation package
  DroverTests/      App test target
  DroverUITests/    UI test target
```

`DroverKit` keeps the network and state model independent of SwiftUI. The app
target owns navigation, screens, notification handling, and terminal UI.

## Long streaming transcript fixture

For a DEBUG simulator demo, set `DROVER_UI_TEST_SCENARIO=long-streaming`
and `DROVER_UI_TEST_RUN_ID` to a fresh UUID in the scheme launch environment.
Open **Long streaming sample transcript** in the inbox. The fixture supplies
281 history events with forty step groups and an approval, then delivers
80 assistant chunks at 250 ms intervals (20 seconds) through the real message
stream. The final chunk carries the complete answer as a single tall bubble. Older history uses the same paginated fixture transport. Reopening
chat starts the deterministic stream again. The **Long streaming transcript**
SwiftUI preview uses the same fixture. `LongStreamingTranscriptFixtureTests`
checks paging and live events; the accessibility UI suite captures the approval
and recovery actions at the largest text size.

## Documentation screenshots

The [November 26 native capture set](../../docs/assets/screenshots/2026-11-26/README.md)
records exact source commits, XCUITest attachments, fixture status and image
hashes. Use those captions when reusing the images. UI fixtures demonstrate
presentation, not production model availability, physical-device acceptance or
successful autonomous delivery. The app is a client of Drover's execution and
context services, not the authority that accepts a completed work item; see
[Outcome delivery](../../docs/outcome-delivery.md).
