# iOS distribution configuration and privacy inventory

`Drover` is a self-hosted client. The iOS binary does not use analytics, ads,
tracking, or a publisher-operated notification service. It connects only to
the Drover server URL that the person configures or receives from a pairing QR
code. That server is the direct recipient of the app's authenticated traffic;
the server may in turn have its own configured model providers and retention
policy. Those host-side practices are not iOS-binary collection, but they must
be described accurately in the product privacy policy and App Store Connect.

## Privacy manifest inventory

`Drover/PrivacyInfo.xcprivacy` declares the following first-party collection
for `NSPrivacyCollectedDataTypePurposeAppFunctionality`. Each item is linked to
the configured Drover account/server credential, and none is used for tracking.

| Manifest data type | What the app sends or retains | Code evidence |
| --- | --- | --- |
| `Name` | The device name provided during QR pairing. | `Drover/Screens/Settings/PairingView.swift` calls `UIDevice.current.name` when it calls `DroverClient.pair`. |
| `Device ID` | The APNs device token uploaded to the configured server for notifications. | `Drover/PushRegistrar.swift` receives the APNs token and calls `registerAPNsToken`. |
| `Other User Content` | User-entered prompts, terminal input, and any clipboard text that the person explicitly pastes into a terminal. The server returns agent/session and terminal output for display. | `DroverKit/DroverClient.swift`, `MessageStream.swift`, `TerminalStream.swift`, and `Drover/Screens/Terminal/TerminalBridge.swift`. |
| `Photos or Videos` | Image data that the person explicitly selects in the chat composer or session-launch view. The app downscales it, sends it as a JPEG attachment to the configured Drover server, and that server can persist it with the session attachments. | `Drover/Screens/Chat/Composer.swift`, `Drover/Screens/Launch/LaunchView.swift`, and `DroverKit/DroverClient.swift`. |
| `Other Data` | The configured server URL, pairing code, API bearer credential, session IDs, and model choices needed to authenticate and operate the self-hosted client. | `DroverKit/ServerConfig.swift`, `Keychain.swift`, `DroverClient.swift`, and `HarnessModelCatalogStore.swift`. |

The pairing QR camera is used only to decode the pairing payload locally;
`PairingView.swift` does not save or upload camera frames. The bearer credential
is stored in the Keychain rather than `UserDefaults` and is sent only as the
`Authorization: Bearer` header to the selected Drover server. The app does not
access contacts, photos beyond images explicitly selected with `PhotosPicker`,
location, health, microphone, or advertising identifiers. The system-managed
picker provides the selected asset without broad photo-library authorization,
so the app has no photo-library usage-description key. It writes to the
pasteboard for explicit copy actions and reads pasteboard text only for an
explicit terminal-paste action.

The manifest uses the `UserDefaults` required-reason API declaration with
`CA92.1`. The app uses it solely for app-owned configuration and state: server
URL, display and terminal preferences, notification state, and a bounded model
catalog. It does not store the bearer credential there, and this declaration
does not authorize unrelated sharing of those values. Source inspection found
no file-timestamp, disk-space, boot-time, active-keyboard, or other
required-reason API use in first-party code.

The only directly declared external package is SwiftTerm 1.13.0, pinned in
`project.yml`. The Xcode 26.6 resolution also includes SwiftTerm's transitive
`swift-argument-parser` 1.8.2. Neither resolved dependency checkout contains a
privacy manifest; the built app therefore contains the first-party
`PrivacyInfo.xcprivacy` above. Recheck this on every dependency update. The app
manifest covers first-party collection and required-reason use; any dependency
manifest remains the dependency author's declaration.

## Transport and ATS

The user can currently configure an HTTPS or HTTP server URL. HTTPS maps to
`wss` for live streams; HTTP maps to `ws`. Release and StoreRelease use
`NSAllowsLocalNetworking = YES` and deliberately omit
`NSAllowsArbitraryLoads`; Debug retains the broad exception solely for
simulator fixtures and local test servers. The `DroverWidget` extension
fetches from the same hub with the same client and follows the same policy
through its own derived Info.plist; `scripts/ios/verify_widget_ipa.sh` rejects
an exported widget whose ATS dictionary is anything other than
`NSAllowsLocalNetworking = YES`. The supported Store matrix is:

| Endpoint | Store configuration | Security consequence |
| --- | --- | --- |
| HTTPS server | ATS default trust evaluation; `wss` streams. | Preferred. Bearer traffic is encrypted in transit. |
| HTTP RFC1918, link-local, or loopback IP | Allowed by the Store policy; `ws` follows the same ATS boundary. | HTTP does not encrypt bearer traffic. |
| HTTP `.local` name | Allowed by the Store policy. | HTTP does not encrypt bearer traffic. |
| HTTP CGNAT (`100.64.0.0/10`), IPv6 ULA, public IP, or hostname | Refused before pairing/configuration; the app explains that iOS transport security requires HTTPS. | Use the HTTPS Tailscale `*.ts.net` URL from [Tailscale Serve](../../../docs/getting-started.md#remote-tailscale-https). |

The hub QR generator prefers a configured or discovered Tailscale Serve HTTPS
URL. Existing stored plain-HTTP configurations outside the Store policy
intentionally enter a re-pair state rather than attempting a request that ATS
will block.

### Device ATS probe

The Debug-only **ATS probe** makes the four on-device checks visible without
shipping test controls. Build a signed Debug app for a physical phone with the
same ATS mode as StoreRelease, then install and launch it with the probe flag:

```sh
xcodebuild -project apps/drover/Drover.xcodeproj -scheme Drover \
  -configuration Debug -destination 'id=<PHONE-UDID>' \
  -derivedDataPath /tmp/drover-ats-probe DROVER_ATS_MODE=local build

xcrun devicectl device install app --device <PHONE-UDID> \
  /tmp/drover-ats-probe/Build/Products/Debug-iphoneos/Drover.app
xcrun devicectl device process launch --device <PHONE-UDID> \
  --terminate-existing --environment-variables '{"DROVER_SHOW_ATS_PROBE":"1"}' \
  com.arnab.drover
```

Enter the hub's Tailscale IP, LAN IP, its
MagicDNS `*.ts.net` name, and port 7080, then tap **Run ATS probe**. Expected
results are passes for HTTP to the Tailscale IP, `ws://` to that IP, and HTTP
to the LAN IP; HTTP to the MagicDNS FQDN should fail with ATS error `-1022`.
The WebSocket row uses `/healthz`, which is intentionally not a WebSocket
route: any handshake failure other than ATS `-1022` means URLSession passed
the `ws://` request through ATS. Remove the environment variable afterwards.

## Configurations and build inputs

`Debug` and `Release` retain `Drover/Drover.entitlements`, including
`aps-environment=development`. `StoreRelease` is a release configuration that
selects `Drover/Drover-AppStore.entitlements`, which changes only APNs to
`production`. `DroverAppStore` uses `StoreRelease` for its archive action.

Distribution builds therefore register `production` APNs device tokens with
the hub. The hub's APNs auth key must be enabled for **Sandbox & Production**;
a sandbox-only key makes every production send fail with
`BadEnvironmentKeyInToken` (see [Push notifications](../README.md#push-notifications)).

`CFBundleShortVersionString` and `CFBundleVersion` come from
`MARKETING_VERSION` and `CURRENT_PROJECT_VERSION` in both the XcodeGen source
and the checked-in `Info.plist`. The defaults (`0.1.0` and `1`) are for
development. The release owner must choose the submission values from verified
App Store Connect state; for a given marketing version, the selected build
number must exceed every uploaded build. Archive tooling accepts those values
only as explicit inputs. It does not choose a candidate version, signing
identity, team, profile, or upload destination.

Generate and inspect configuration locally from the repository root:

```sh
(cd apps/drover && xcodegen generate)
xcodebuild -project apps/drover/Drover.xcodeproj -scheme Drover -configuration Debug -showBuildSettings
xcodebuild -project apps/drover/Drover.xcodeproj -scheme DroverAppStore -configuration StoreRelease -showBuildSettings
plutil -lint apps/drover/Drover/PrivacyInfo.xcprivacy
```

For a non-submission packaging check, use explicit values and inspect the
unsigned simulator product after the build:

```sh
xcodebuild -project apps/drover/Drover.xcodeproj -scheme DroverAppStore \
  -configuration StoreRelease -sdk iphonesimulator -destination 'generic/platform=iOS Simulator' \
  -derivedDataPath /path/out/DroverD1 -jobs 2 \
  MARKETING_VERSION=0.4.5 CURRENT_PROJECT_VERSION=1 build
```

Those example values do not assert upload eligibility or select a release
candidate; they only demonstrate that build settings reach the product.

## Archive and signed-artifact verification

Use a fresh, approved version and build number. The output directory must be an
absolute path that does not already exist. The wrapper is portable and accepts
any such output parent. For this release program, the release owner retains
local candidates under the M2 artifact volume by setting the explicit path
below. The wrapper creates the archive directory, a zip of that archive, and
`archive-record.json`. The record binds the candidate to its commit,
clean-tree state, effective Xcode developer directory and iPhoneOS SDK,
version, build, and SHA-256 hash of the archive zip.

The archive command also needs an explicit private signing configuration. The
configuration is generated from the reviewed distribution identity, team, and
provisioning profile. It pins manual signing, the approved certificate common
name after an exact SHA-1 preflight, the team, the profile UUID, and the
temporary keychain path. Keep it outside the repository and do not print it.
The wrapper rejects an incomplete, ambient, or automatic signing configuration;
it never selects the first identity that a machine happens to have.

```sh
export DROVER_APP_VERSION="<approved-version>"
export DROVER_APP_BUILD="<approved-build>"
export DROVER_IOS_OUTPUT="/Volumes/M2 1/drover-data/ios-candidates/<candidate>"
export DROVER_IOS_SIGNING_CONFIG="<private-reviewed-signing-config>"

scripts/ios/archive.sh --version "$DROVER_APP_VERSION" \
  --build "$DROVER_APP_BUILD" --output "$DROVER_IOS_OUTPUT" \
  --signing-config "$DROVER_IOS_SIGNING_CONFIG"
```

`archive.sh` uses the effective `DEVELOPER_DIR` when one is set, otherwise the
selected Xcode. It requires Xcode 26 and iPhoneOS SDK 26.0 or later, generates
the project, and archives the `DroverAppStore` scheme with the supplied build
settings and private configuration. It records the working-tree state rather
than silently changing it. It does not pass a signing identity, team, profile,
or secret on a command line. Build and signing output stay in a temporary
directory and are deleted after the command; failures use short sanitized
messages.

The wrapper calls the verifier on the archive before it records a candidate.
The verifier may also be used on the application unpacked from a reviewed IPA:

```sh
scripts/ios/verify_archive.py --app "$DROVER_IOS_OUTPUT/Drover.xcarchive" \
  --expected-version "$DROVER_APP_VERSION" --expected-build "$DROVER_APP_BUILD"

ditto -x -k "$DROVER_EXPORTED_IPA" "$DROVER_EXPORTED_IPA_DIRECTORY"
scripts/ios/verify_archive.py \
  --app "$DROVER_EXPORTED_IPA_DIRECTORY/Payload/Drover.app" \
  --expected-version "$DROVER_APP_VERSION" --expected-build "$DROVER_APP_BUILD"
```

The verifier requires an iPhoneOS product and exact bundle identifier, version,
build, iPhoneOS SDK, and embedded privacy manifest. It invokes `codesign` to
verify the signed bundle, read its certificate authorities, and read its
signed entitlements. It requires an Apple Distribution authority, production
APNs, and `get-task-allow=false`. A simulator product, development APNs, a
development debugger entitlement, absent or malformed signing evidence,
unexpanded build settings, or a source entitlement file cannot make a
candidate pass. The source entitlement file is never used as signed evidence.

Before an authorized export or upload, validate both the archive and the
unpacked IPA with the same expected values. The release owner creates and
reviews the Xcode-generated App Store Connect export configuration, then
inspects the archive privacy report and dependency contents. The release owner
also verifies App Store Connect access and agreements, app identity, and
distribution provisioning. A working development installation is not evidence
that these distribution prerequisites are available.

## TestFlight artifact chains

Use Python 3.11 or later and the selected Xcode 26.6 toolchain. Per the
2026-09-30 owner decision, the production lane is the single TestFlight path;
there is no separate staging hub. Run the required read-only live-hub smoke in
the [TestFlight runbook](internal-testflight-runbook.md) before upload.

Archive with `--channel testflight-production` and the explicit version, build,
output and signing configuration above. Signed archive and IPA verification
require `NSAppTransportSecurity.NSAllowsLocalNetworking=true` and reject
`NSAllowsArbitraryLoads`. QR and manual pairing accept HTTPS plus the local
HTTP endpoint classes documented above.

```sh
scripts/ios/export_ipa.sh \
  --archive "$DROVER_IOS_OUTPUT/Drover.xcarchive" \
  --output "$DROVER_IOS_EXPORT_OUTPUT" \
  --export-options "$DROVER_IOS_SIGNING_TEMP/ExportOptions.plist" \
  --purpose internal-testflight \
  --version "$DROVER_APP_VERSION" --build "$DROVER_APP_BUILD"
```

The export output directory must be absolute and absent. The export-options
path must live in an existing owner-only temporary signing directory. An
existing plist must also be owner-only and reviewed. If the file is absent,
the wrapper generates it from the verified archive's signing authority, signed
team entitlement, and decoded embedded provisioning profile UUID. It checks
the profile team and application identifier against the signed app. Keep the
generated plist inside that signing directory until signing cleanup removes it.

Export options require `method=app-store-connect`, `destination=export`,
`signingStyle=manual`, and `manageAppVersionAndBuildNumber=false`. The explicit
`--purpose internal-testflight` default requires
`testFlightInternalTestingOnly=true`; `--purpose app-store` requires it to be
`false`. A supplied plist must already match the requested purpose: the wrapper
never rewrites a reviewed plist to widen its scope. Xcode 26.6 documents these
options in `xcodebuild -help`.

`--purpose app-store` only creates a public-eligible export configuration. It
does not upload, submit, release, or make a build selectable in App Store
Connect; that IPA may still be tested by internal testers after an authorized
upload. In particular, existing internal-only Apple 1.0 build 34 remains
preserved and cannot become selectable through an export option or metadata
edit. The historical upload run `47620337928` retained only metadata, not an
exact build-34 archive. An App Store-purpose candidate needs a fresh
absent-candidate inventory result and separate authorized Apple distribution
action.

Export cannot implicitly change the candidate build number. Exactly one IPA and
one Payload application must be present, and signed-artifact verification must
succeed before the output directory is created. The retained files are
`Drover.ipa` and `export-record.json`. That record contains only `version`,
`build`, `bundle_identifier`, `ipa_sha256`, `purpose`, and the selected
internal-only flag. Raw Xcode diagnostics, export sidecars, and the unpacked app
remain temporary and are discarded.

After the release owner has authorized upload and supplied the temporary
App Store Connect key directory:

```sh
scripts/ios/upload_testflight.sh \
  --ipa "$DROVER_IOS_EXPORT_OUTPUT/Drover.ipa" \
  --api-key-id "$DROVER_ASC_KEY_ID" --api-issuer "$DROVER_ASC_ISSUER" \
  --private-keys-dir "$DROVER_ASC_PRIVATE_KEYS_DIR" \
  --record "$DROVER_IOS_UPLOAD_RECORD"
```

`DROVER_ASC_KEY_ID`, `DROVER_ASC_ISSUER`, and `DROVER_ASC_PRIVATE_KEYS_DIR` are
local shell placeholders for those CLI flags. They are not GitHub secret names.
The protected workflow stores the same material as
`DROVER_APPSTORE_API_KEY_ID`, `DROVER_APPSTORE_API_ISSUER_ID`, and
`DROVER_APPSTORE_API_PRIVATE_KEY_BASE64` on Environment `ios-testflight-upload`
(see the [TestFlight runbook](internal-testflight-runbook.md)).

The supplied directory and `AuthKey_<id>.p8` must belong to the current user,
have no group/other permissions, and be actual directories/files rather than
symlinks. The receipt path must be absolute and absent. The wrapper sets
`API_PRIVATE_KEYS_DIR` and pins `altool`'s first `./private_keys` lookup to that
same directory from a private temporary working directory. Key contents are
never passed in command arguments. Raw JSON and stderr are captured in private
temporary files and discarded on success or failure. Only a zero exit code and
recognized positive upload confirmation without product errors produce a success
receipt containing `upload_confirmed` and `ipa_sha256`. Rejections also write a
failure receipt with `stage`, `tool_exit_code`, `diagnostic_codes` and bounded
`diagnostic_messages`. Apple message text (including ITMS codes, plist keys and
bundle identifiers) is retained in the receipt and logs after credentials,
tokens and paths under the home directory are redacted. Raw responses are never
published.

The upload wrapper uses `xcrun altool --upload-app -f` with JSON output and
returns after upload confirmation when called with the upload-only arguments
above. The production workflow passes `--validate` to run `altool --validate-app`
with the same credentials and sanitized diagnostics before any upload attempt.
A validation rejection writes a failure receipt and prevents upload. It also
passes `--version`, `--build`, `--info-plist`
(the archived app plist) and `--internal-group` to wait up to 45 minutes for ASC
processing, apply a declared non-exempt-encryption answer of NO, and confirm
internal group assignment. This mode requires Python `cryptography>=42,<47`
and app/group management permissions for the same API key. Its receipt adds
processing state, assignment status and build/group IDs on success, or a sanitized
`distribution_failure` after an acknowledged upload. See the
[TestFlight runbook](internal-testflight-runbook.md) for configuration and recovery.
Upload confirmation, Apple processing, tester availability, and physical-device
acceptance are separate checks; the upload-only receipt asserts only the first. The caller
owns removal of the supplied temporary key directory and signing workspace.
Never publish IPA/archive files, hub URLs, keys, issuer IDs, generated
signing options, or raw tool output as workflow artifacts. Disable shell tracing
when invoking commands with protected arguments.

## Protected manual CI archive

### Production TestFlight lane

[The production workflow](../../../.github/workflows/ios-testflight-production.yml)
is dispatch-only from `main`, checks out the exact dispatch SHA, and uses the
protected `ios-testflight-upload` environment with signing and ASC secrets.
Required reviewers and main-only deployment branches must be configured before
dispatch. Before tool setup or signing, it requires successful `ios.yml`
main-push check runs on the exact dispatched commit SHA through a read-only
GitHub API gate. PR results at a different SHA do not qualify, even when their
Git trees match. The package, app and UI suites run in `ios.yml`; the TestFlight
lane then performs signing, archive, verified IPA export, Apple validation and
upload without repeating those suites. Missing, unfinished or unsuccessful
checks fail immediately with their names. See the runbook for gate recovery and
expected timings.

Use the [TestFlight runbook](internal-testflight-runbook.md) for the required
manual pre-upload smoke, exact secret names, Apple processing and physical
acceptance against the operator's live hub. CI has no live-hub URL/token;
passing this manual gate is an operator responsibility, not an automated claim.
The app pairs with any valid hub. Apple export remains internal-tester-only
(`testFlightInternalTestingOnly=true`).

The workflow snapshots the user keychain search list before signing and restores
it in `always()` cleanup before deleting the temporary keychain/profile and
Apple key directory. Only sanitized archive/export/upload JSON records become
Actions artifacts. Upload confirmation does not assert Apple processing,
tester availability or physical-device acceptance.

### Distribution archive

`.github/workflows/ios-distribution.yml` is dispatch-only and uses the
protected `ios-distribution` environment. Its job is restricted to `main`
before that environment is entered and checks out the exact `github.sha` that
GitHub reviewed for the dispatch. It does not run for pull requests or execute
a selected feature branch with distribution inputs.

Before enabling it, the release owner configures required reviewers and the
seven protected signing inputs named in the workflow: a base64 PKCS#12 bundle
and its password, a base64 provisioning profile, the approved team ID, profile
UUID, certificate SHA-1, and certificate common name. The setup script creates
a fresh temporary keychain and imports the PKCS#12 material without placing
its password in command arguments. It installs and verifies the exact profile,
checks the exact
certificate SHA-1 in that keychain, and writes the private manual signing
configuration. It removes the temporary keychain, profile, and configuration
after the archive step. A missing or mismatched prerequisite fails before an
archive is attempted.

The workflow reports its selected Xcode and SDK, runs the archive wrapper, and
uploads only sanitized metadata (`archive-record.json`). The signed archive,
its zip, exported IPA, and provisioning profile are not uploaded to GitHub
Actions because protected environments do not make Actions artifact downloads
private. Retain any signed candidate locally under the explicit root-owned
output path after the release owner has completed the signing evidence review.

The workflow selects `macos-26` and
`/Applications/Xcode_26.6.app/Contents/Developer`. That path and its iPhoneOS
26.5 SDK were listed in the current GitHub runner image documentation when this
workflow was added. GitHub updates runner images regularly, so a missing path
fails clearly instead of silently using another Xcode. Recheck the
[GitHub macOS 26 image inventory](https://github.com/actions/runner-images/blob/main/images/macos/macos-26-Readme.md)
and [Apple's submission requirements](https://developer.apple.com/app-store/submitting/)
when dispatching a candidate. Apple currently requires iOS uploads to use the
iOS 26 SDK or later; this does not raise the app's iOS 18.0 deployment target.
