# Native Home hero V5 receipt

## Scope

This is the focused native replacement for the held Rive integration. It does
not include a Rive package, a `.riv` file, a video player, or any generated
full-frame artwork. `DroverHero` remains the stationary canonical 1254 px
source image. SwiftUI overlays only 23 source-aligned transparent raster
patches: three clean CRT interiors, six cumulative original-phosphor reveal
steps for each screen, and two approved near-eye poses.

The source material is the approved V5 reference commit
`312621eb988a45c8fe2c283d43cad9a9b347b4c3`, extracted directly from
`docs/design/rive-home-preview-20261205/rive/assets/`. The canonical image is
already product-owned and byte-identical to that reference:

```
DroverHero sha256 e09b3cf77231b4bec5834e71bca2c00d97e207bc33b657cc8f1be2a221e14e5b
Wink half  sha256 458ac7ecb66aaba44c2ef153c040b7f0a481540424d3806ffd5c64060cc9a776
Wink closed sha256 8bcc454240a2361b56afec3a5009390cbd7a27eaa68408450b4ee1368c705e17
```

The stream patches are exactly the small V5 crop files (160 KiB total,
including both eye patches). Their complete SHA-256 manifest is available from
the checked-in asset paths with:

```sh
shasum -a 256 apps/drover/Drover/Assets.xcassets/NativeHero*.imageset/*.png
```

## Native behavior

`NativeHeroTimeline` is a six-second, 60-frame-per-second-equivalent loop.
It preserves V5's source timing:

| Screen | first s1 | complete | clear | restart | second complete |
| --- | ---: | ---: | ---: | ---: | ---: |
| Rear | 0.267 s | 1.100 s | 3.000 s | 3.267 s | 4.100 s |
| Front | 0.467 s | 1.300 s | 3.133 s | 3.467 s | 4.300 s |
| Right | 0.667 s | 1.500 s | 3.267 s | 3.667 s | 4.500 s |

Each screen draws its clean, masked backing first and then a cumulative
source-pixel reveal patch. The backing masks are contained inside the approved
CRT interiors; the original hero still supplies all bezel, casing, highlight,
dog, paw, ground, and landscape pixels.

The near-eye opaque half/closed swaps occur at frames `97...113` and
`247...263` (1.617...1.900 s and 4.117...4.400 s). There is no fractional
eye crossfade. The far eye, ears, tail, body, paws, and ground remain static.

When Reduce Motion is enabled, when the app is inactive/backgrounded, when
Home is not selected, or when the hero leaves its scroll viewport, the view
draws only `DroverHero`. The playback clock freezes its phase and resumes only
when that state becomes eligible again. The complete hero is decorative:
hidden from VoiceOver and excluded from hit testing.

## Reproducible local build and simulator evidence

Run from `apps/drover` after generating the local Xcode project:

```sh
xcodegen generate
xcodebuild -project Drover.xcodeproj -scheme Drover -configuration Debug \
  -destination 'platform=iOS Simulator,id=<iphone-udid>' \
  -derivedDataPath "$HOME/scratch/drover-native-hero-build" build

# First enable the simulator's system Reduce Motion setting in Settings, then:
xcodebuild -project Drover.xcodeproj -scheme DroverUITests \
  -destination 'platform=iOS Simulator,id=<iphone-udid>' \
  -derivedDataPath "$HOME/scratch/drover-native-hero-uitest" \
  -only-testing:DroverUITests/AccessibilityJourneyUITests/testIdleTerminalIsExactStaticWithSystemReduceMotion \
  test
```

Executed on Studio (iPhone 18 Pro simulator, iOS 27.0):

- Debug `Drover` build: passed (`xcodebuild ... build`).
- Focused `testIdleTerminalIsExactStaticWithSystemReduceMotion`: passed 1/1.
- Focused `testIdleBannerReturnsAfterTabAndBackgroundTransitions`: passed 1/1
  after exercising Home → Accounts → Home and app background/foreground. It
  also asserts that the artwork remains non-interactive before and after that
  journey.
- Direct system Reduce Motion capture, two seconds apart: both full screenshots
  SHA-256 `22b161af5e4682f41e042567214f00bbf8ce5e520d3e9446b2b9ec17fd960379`.
  The simulator setting was restored to disabled after the test.
- iPhone 18 Pro and iPad Pro 13-inch (M5) fixture Home screenshots were
  captured from the built native app, not the Rive authoring preview.

Bulky local-only evidence is under
`/Users/arnab/scratch/drover-native-hero-captures/` and is intentionally not
committed:

| Artifact | SHA-256 |
| --- | --- |
| `iphone-home-native-v5-12s.mp4` (12.000 s, H.264/yuv420p/faststart) | `5ff0bb40f271f5c97d6eebbfb494a8b24a9bbd4ac235dffb1884db3de2835771` |
| `iphone-home-native-v5-12s-contact-sheet.png` (phone-size 12-pose sheet) | `62a4c08714bc15731cb1788955c27dd344be370c3a53d0722f310d34ac07afc5` |
| `iphone-home-native-v5-hero-250-contact-sheet.png` (12 native hero poses at 250 px wide) | `45d2e8a9acd2d308d11f63ef0d98721df07cbde40f5ab3e79924b03687b5f415` |
| `iphone-home-native-v5-screen-contact-sheet.png` (enlarged all-screen review) | `d824ebb39a0a72917bbd459202effed040c0a62ac2bc83edd41416b5722b210d` |
| `iphone-home-native-v5-face-contact-sheet.png` (open/wink review) | `ad0e64eb698ce757344a79f83534dd19555bff9690994639399985870c5626bb` |
| `iphone-home-live.png` | `73bb9b9fc7558c96930f3c07cf0bc80a690fb09b6b52c06a71fb5674ad97d60d` |
| `ipad-home-live.png` | `eaf2a567e114355cf049e33e983994fddfa32da20edfd06bace88b37cb97f77c` |

Visual review of the native decoded recording and the enlarged contact sheets
confirmed: all three screens clear and stream original green content, no text
leaks over a bezel/casing, the one-eye wink is localized, and the dog/body/paws
and ground stay fixed. This is simulator-only implementation evidence; it is
not physical-device, owner visual acceptance, or TestFlight evidence.
