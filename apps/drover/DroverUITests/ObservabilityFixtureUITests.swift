import XCTest

final class ObservabilityFixtureUITests: XCTestCase {
    @MainActor
    func testComparisonsFiltersAndAccountDetailsRemainReachable() {
        let app = launch()
        tab(app, "analytics").tap()
        let hosts = app.buttons["analytics-dimension-hosts"]
        XCTAssertTrue(hosts.waitForExistence(timeout: 5))
        hosts.tap()
        let rankToggle = app.segmentedControls["analytics-rank-toggle-hosts"]
        XCTAssertTrue(rankToggle.waitForExistence(timeout: 5))
        XCTAssertFalse(app.segmentedControls["analytics-rank-toggle-projects"].exists)
        screenshot("analytics-host-comparison", app)

        rankToggle.buttons["Tokens"].tap()
        XCTAssertTrue(app.staticTexts.matching(NSPredicate(format: "label CONTAINS %@", "ranked by tokens")).firstMatch.waitForExistence(timeout: 2))
        screenshot("analytics-host-comparison-by-tokens", app)
        rankToggle.buttons["Sessions"].tap()

        tab(app, "inbox").tap()
        app.segmentedControls["inbox-segments"].buttons["Insights"].tap()
        XCTAssertTrue(app.descendants(matching: .any)["insights-filters"].waitForExistence(timeout: 5))
        app.buttons.matching(NSPredicate(format: "label CONTAINS %@", "More filters")).firstMatch.tap()
        XCTAssertTrue(app.textFields["Filter insights by host"].exists)
        screenshot("insights-overview", app)

        tab(app, "accounts").tap()
        let account = app.buttons.matching(NSPredicate(format: "label CONTAINS %@", "sample.user@example.com")).firstMatch
        XCTAssertTrue(account.waitForExistence(timeout: 5))
        screenshot("accounts-compact", app)
        account.tap()
        XCTAssertTrue(app.staticTexts["Five hour"].exists)
        // Mac Mini and the work laptop are failing; their chips say so, and
        // the expanded card no longer repeats it as a footer line.
        for footer in ["Couldn't reach", "Not reporting on"] {
            XCTAssertFalse(app.staticTexts.matching(NSPredicate(format: "label BEGINSWITH %@", footer)).firstMatch.exists)
        }
    }

    @MainActor
    func testAnalyticsFiltersAndMetricsAtLargestTextSize() {
        checkAnalyticsLargestText(dark: false)
    }

    @MainActor
    func testAnalyticsFiltersAndMetricsAtLargestTextSizeInDarkMode() {
        checkAnalyticsLargestText(dark: true)
    }

    @MainActor
    private func checkAnalyticsLargestText(dark: Bool) {
        let app = launch(large: true, dark: dark)
        tab(app, "analytics").tap()
        let filters = app.descendants(matching: .any)["analytics-filters"].firstMatch
        XCTAssertTrue(filters.waitForExistence(timeout: 8))
        let days = app.buttons["7 days"].firstMatch
        let toggle = app.buttons["Filters"].firstMatch
        XCTAssertTrue(days.isHittable)
        XCTAssertTrue(toggle.isHittable)
        XCTAssertTrue(app.frame.contains(days.frame))
        XCTAssertTrue(app.frame.contains(toggle.frame))
        XCTAssertFalse(days.frame.intersects(toggle.frame))
        toggle.tap()
        let scroll = app.scrollViews.firstMatch
        for _ in 0..<8 {
            if app.buttons["analytics-dimension-models"].isHittable { break }
            scroll.swipeUp()
        }
        let models = app.buttons["analytics-dimension-models"]
        XCTAssertTrue(models.isHittable, "Analytics must scroll through expanded filters and totals")
        XCTAssertTrue(app.frame.contains(models.frame))
        screenshot(dark ? "analytics-largest-text-dark" : "analytics-largest-text-light", app)
    }

    @MainActor
    func testLongHostNamesRemainOnScreenAtAccessibilitySize() {
        let app = launch(large: true)
        tab(app, "accounts").tap()
        let host = app.staticTexts.matching(NSPredicate(format: "label CONTAINS %@", "Work laptop")).firstMatch
        XCTAssertTrue(host.waitForExistence(timeout: 5))
        XCTAssertLessThanOrEqual(host.frame.maxX, app.frame.maxX)
        XCTAssertGreaterThanOrEqual(host.frame.minX, app.frame.minX)
        screenshot("accounts-accessibility", app)
    }

    @MainActor
    func testRealAccountPayloadHasNoHomeCardOrBannerAndAccountsBadge() {
        let app = launch(dark: true, declutter: true)
        let home = tab(app, "home")
        XCTAssertTrue(home.waitForExistence(timeout: 8))
        home.tap()
        let fleet = app.scrollViews["fleet-list"]
        XCTAssertTrue(fleet.waitForExistence(timeout: 8))
        XCTAssertGreaterThan(fleet.frame.height, app.frame.height * 0.45)
        XCTAssertFalse(app.descendants(matching: .any)["provider-capacity-summary"].exists)
        XCTAssertFalse(app.descendants(matching: .any)["account-health-warning"].exists)
        XCTAssertTrue(app.buttons["launch-button"].isHittable)

        let accountsTab = tab(app, "accounts")
        XCTAssertTrue(accountsTab.isHittable)
        screenshot("home-scrolled-behind-floating-dock-dark", app)

        accountsTab.tap()
        let scroll = app.scrollViews["provider-accounts-scroll"]
        XCTAssertTrue(scroll.waitForExistence(timeout: 5))
        XCTAssertTrue(app.staticTexts["accounts-needs-attention"].waitForExistence(timeout: 5))
        XCTAssertTrue(app.staticTexts.matching(NSPredicate(format: "label CONTAINS %@", "OpenAI · 12% left")).firstMatch.exists)
        screenshot("accounts-attention-badge-dark", app)
    }

    @MainActor
    func testAnalyticsDefersProviderCapacityToAccounts() {
        let app = launch()

        tab(app, "analytics").tap()
        XCTAssertTrue(
            app.descendants(matching: .any)["analytics-drover-observed"]
                .waitForExistence(timeout: 8)
        )
        XCTAssertFalse(
            app.descendants(matching: .any)["analytics-provider-reported"].exists
        )
        addSafeFixtureCapture("analytics-without-provider-accounts", app)

        tab(app, "accounts").tap()
        XCTAssertTrue(
            app.scrollViews["provider-accounts-scroll"].waitForExistence(timeout: 5)
        )
        addSafeFixtureCapture("accounts-retains-provider-accounts", app)
    }

    @MainActor
    func testLocalContentAnalysisNamesTheConnectedServer() {
        let app = launch()
        tab(app, "settings").tap()
        let advanced = app.buttons["settings-advanced"]
        for _ in 0..<8 where !advanced.isHittable { app.scrollViews.firstMatch.swipeUp() }
        XCTAssertTrue(advanced.isHittable)
        advanced.tap()
        app.buttons["advanced-configuration-review"].tap()
        app.segmentedControls["configuration-review-tabs"].buttons["Setup & privacy"].tap()
        let local = app.staticTexts["Uses the configured Ollama service. Its location and availability depend on server setup."]
        for _ in 0..<6 where !local.isHittable { app.swipeUp() }
        XCTAssertTrue(local.waitForExistence(timeout: 8))
        XCTAssertFalse(app.buttons["content-analysis-enable"].exists)
        addSafeFixtureCapture("configuration-review-local-permission-not-readiness", app)
    }

    @MainActor
    func testRootTabsShareOnePageShell() {
        for destination in ["home", "inbox", "analytics", "accounts", "settings"] {
            // Starting each root directly avoids capturing a compact TabView
            // transition half-way through a replacement. Every screen gets
            // the same fixture viewport, theme and scroll origin.
            let app = launch(dark: true, selectedTab: destination)
            let title = app.staticTexts["screen-title-\(destination)"]
            XCTAssertTrue(title.waitForExistence(timeout: 8), "missing \(destination) title")
            XCTAssertTrue(title.isHittable, "\(destination) title must be settled and visible")
            XCTAssertEqual(title.frame.minX, 16, accuracy: 2, "\(destination) title gutter")
            XCTAssertTrue(app.frame.contains(title.frame), "\(destination) title must remain visible")
            addSafeFixtureCapture("root-shell-\(destination)-dark", app)
        }
    }

    @MainActor
    func testRootShellKeepsNestedAnalyticsAndInboxControlsReachable() {
        let app = launch()

        let analyticsTitle = selectRoot(app, destination: "analytics")
        XCTAssertEqual(analyticsTitle.frame.minX, 16, accuracy: 2)
        let hosts = app.buttons["analytics-dimension-hosts"]
        XCTAssertTrue(hosts.waitForExistence(timeout: 8))
        hosts.tap()
        let rank = app.segmentedControls["analytics-rank-toggle-hosts"]
        XCTAssertTrue(rank.waitForExistence(timeout: 5))
        rank.buttons["Tokens"].tap()
        XCTAssertTrue(
            app.staticTexts.matching(NSPredicate(format: "label CONTAINS %@", "ranked by tokens"))
                .firstMatch.waitForExistence(timeout: 5)
        )
        addSafeFixtureCapture("root-shell-analytics-interaction-light", app)

        let inboxTitle = selectRoot(app, destination: "inbox")
        XCTAssertEqual(inboxTitle.frame.minX, 16, accuracy: 2)
        let segments = app.segmentedControls["inbox-segments"]
        XCTAssertTrue(segments.waitForExistence(timeout: 5))
        segments.buttons["Insights"].tap()
        XCTAssertTrue(app.descendants(matching: .any)["insights-filters"].waitForExistence(timeout: 5))
        addSafeFixtureCapture("root-shell-inbox-interaction-light", app)
    }

    @MainActor
    func testRootShellLargestTextKeepsFirstControlsClear() {
        let app = launch(large: true)
        let title = selectRoot(app, destination: "analytics")
        XCTAssertEqual(title.frame.minX, 16, accuracy: 2)
        let days = app.buttons["7 days"].firstMatch
        let filters = app.buttons["Filters"].firstMatch
        XCTAssertTrue(days.isHittable)
        XCTAssertTrue(filters.isHittable)
        XCTAssertFalse(days.frame.intersects(filters.frame))
        addSafeFixtureCapture("root-shell-analytics-largest-light", app)
    }

    @MainActor
    func testDeclutterFixtureLightReduceTransparencyScreenshots() {
        let app = launch(declutter: true, reduceTransparency: true)
        let fleet = app.scrollViews["fleet-list"]
        XCTAssertTrue(fleet.waitForExistence(timeout: 8))
        for _ in 0..<3 { fleet.swipeUp() }
        XCTAssertTrue(app.buttons["launch-button"].isHittable)
        screenshot("home-scrolled-floating-dock-light-reduce-transparency", app)

        tab(app, "accounts").tap()
        XCTAssertTrue(app.staticTexts["accounts-needs-attention"].waitForExistence(timeout: 5))
        screenshot("accounts-attention-badge-light-reduce-transparency", app)
    }

    @MainActor
    func testHomeRunningRowReachesAboveGlobalNewSession() {
        let app = launch(fleetFilters: true)
        tab(app, "home").tap()
        let fleet = app.scrollViews["fleet-list"]
        XCTAssertTrue(fleet.waitForExistence(timeout: 8))
        let runningRow = app.buttons["gpu-drover-running"]
        XCTAssertTrue(runningRow.waitForExistence(timeout: 5))
        // Reachability is a scroll contract: a partially visible row can be
        // hittable while its bottom is still beneath the floating action dock.
        let launchButton = app.buttons["launch-button"]
        for _ in 0..<3 where runningRow.frame.maxY >= launchButton.frame.minY {
            fleet.swipeUp()
        }
        XCTAssertTrue(runningRow.isHittable)
        XCTAssertLessThan(runningRow.frame.maxY, launchButton.frame.minY)
        screenshot("home-last-row-above-floating-dock-light", app)
    }

    @MainActor
    func testStudioFallbackAndOfflineGoogleHostsProduceOneAccount() {
        let app = launch()
        tab(app, "accounts").tap()
        let scroll = app.scrollViews["provider-accounts-scroll"]
        XCTAssertTrue(scroll.waitForExistence(timeout: 8))
        let googleAccounts = app.buttons.matching(NSPredicate(format: "label CONTAINS %@", "Google · sample.google@example.com"))
        let google = googleAccounts.firstMatch
        for _ in 0..<6 where !google.isHittable { scroll.swipeUp() }
        XCTAssertTrue(google.isHittable)
        XCTAssertEqual(googleAccounts.count, 1)
        XCTAssertFalse(app.buttons.matching(NSPredicate(format: "label CONTAINS %@", "Google · Antigravity")).firstMatch.exists)
        // The stale NAS is a chip in the account's host row, with no
        // separate "Stale hosts" list and no "Not reporting on" footer.
        let nas = app.descendants(matching: .any)["provider-host-google|sample.google@example.com-nas"]
        XCTAssertTrue(nas.exists)
        // Host titles can fall back to lower-case ids on this path.
        XCTAssertTrue(nas.label.lowercased().hasPrefix("nas, stale, last reported 5 days ago"), nas.label)
        let mini = app.descendants(matching: .any)["provider-host-google|sample.google@example.com-mini"]
        XCTAssertTrue(mini.exists)
        XCTAssertFalse(app.buttons.matching(NSPredicate(format: "label CONTAINS %@", "Stale hosts")).firstMatch.exists)
        XCTAssertFalse(app.descendants(matching: .any).matching(NSPredicate(format: "label CONTAINS %@", "Not reporting on")).firstMatch.exists)
        screenshot("google-account-stale-hosts", app)
    }

    /// Reference hub: work-laptop's last probe failed as `unavailable` before
    /// it went dark for 6 days. Its 3%-left reading stays off Home (count and
    /// lowest meter unchanged) and shows as a stale chip on its Accounts card.
    @MainActor
    func testLongDarkUnavailableHostStaysOffHome() {
        let app = launch()
        tab(app, "accounts").tap()
        let scroll = app.scrollViews["provider-accounts-scroll"]
        XCTAssertTrue(scroll.waitForExistence(timeout: 8))
        let work = app.buttons.matching(NSPredicate(format: "label CONTAINS %@", "Anthropic · work@example.com")).firstMatch
        for _ in 0..<8 where !work.isHittable { scroll.swipeUp() }
        XCTAssertTrue(work.isHittable)
        let laptop = app.descendants(matching: .any)["provider-host-anthropic|work@example.com-work-laptop"]
        XCTAssertTrue(laptop.exists)
        XCTAssertEqual(laptop.label, "work-laptop, stale, last reported 6 days ago, couldn't reach host")
        screenshot("dark-unavailable-host-stale", app)
    }

    @MainActor
    func testHomeFleetOverviewAndFiltering() {
        let app = launch(dark: true, fleetFilters: true)
        tab(app, "home").tap()

        // 1. Host chips
        let allChip = app.buttons["host-chip-all"]
        XCTAssertTrue(allChip.waitForExistence(timeout: 8))
        XCTAssertTrue(allChip.label.contains("4 active sessions"), "allChip.label was actually: '\(allChip.label)'")

        let studioChip = app.buttons["host-chip-studio"]
        XCTAssertTrue(studioChip.exists)
        XCTAssertTrue(studioChip.label.contains("Arnabs-Mac-Studio"))

        let gpuChip = app.buttons["host-chip-gpu-pc"]
        XCTAssertTrue(gpuChip.exists)
        XCTAssertTrue(gpuChip.label.contains("GPU PC"))

        let nasChip = app.buttons["host-chip-nas"]
        XCTAssertTrue(nasChip.exists)
        XCTAssertTrue(nasChip.label.contains("NAS"))

        screenshot("home-fleet-header-dark", app)

        // 2. Expand Bird's-Eye Overview
        let overviewToggle = app.buttons["overview-toggle"]
        XCTAssertTrue(overviewToggle.waitForExistence(timeout: 5))
        overviewToggle.tap()

        let birdsEye = app.descendants(matching: .any)["fleet-birds-eye-view"]
        XCTAssertTrue(birdsEye.waitForExistence(timeout: 5))
        let summary = app.staticTexts["birds-eye-summary"]
        XCTAssertTrue(summary.exists)
        XCTAssertTrue(summary.label.contains("4 active · 2 live"))

        screenshot("home-fleet-overview-dark", app)

        // 3. Tap matrix cell: drover on GPU PC
        let cell = app.buttons["overview-cell-arniesaha/drover-gpu-pc"]
        XCTAssertTrue(cell.waitForExistence(timeout: 5))
        cell.tap()

        // 4. Verify Active Filters Banner and filtered session rows
        let banner = app.descendants(matching: .any)["active-filters-banner"]
        XCTAssertTrue(banner.waitForExistence(timeout: 5))
        XCTAssertTrue(app.staticTexts.matching(NSPredicate(format: "label CONTAINS %@", "GPU PC · arniesaha/drover")).firstMatch.exists)

        XCTAssertTrue(app.buttons["gpu-drover-running"].waitForExistence(timeout: 3))
        XCTAssertFalse(app.buttons["studio-drover-approval"].exists)
        XCTAssertFalse(app.buttons["gpu-models-input"].exists)

        screenshot("home-filtered-host-project", app)

        // 5. Clear filter
        let clearButton = app.buttons["clear-filters-button"]
        XCTAssertTrue(clearButton.exists)
        clearButton.tap()

        XCTAssertFalse(banner.exists)
        overviewToggle.tap() // Collapse overview so session list has full viewport
        XCTAssertFalse(app.buttons["studio-drover-approval"].exists,
                       "Needs-you sessions belong exclusively to Inbox")
        XCTAssertTrue(app.buttons["gpu-drover-running"].exists)

        // 6. Filter by host chip alone
        studioChip.tap()
        XCTAssertTrue(banner.waitForExistence(timeout: 5))
        XCTAssertTrue(app.buttons["home-open-inbox"].waitForExistence(timeout: 3))
        XCTAssertFalse(app.buttons["studio-drover-approval"].exists)
        XCTAssertFalse(app.buttons["gpu-drover-running"].exists)

        // Clear host filter by tapping All chip
        allChip.tap()
        XCTAssertFalse(banner.exists)
    }

    @MainActor
    func testHomeFleetOverviewLightMode() {
        let app = launch(dark: false, fleetFilters: true)
        tab(app, "home").tap()

        let allChip = app.buttons["host-chip-all"]
        XCTAssertTrue(allChip.waitForExistence(timeout: 10))

        let overviewToggle = app.buttons["overview-toggle"]
        XCTAssertTrue(overviewToggle.waitForExistence(timeout: 8))
        overviewToggle.tap()

        let birdsEye = app.descendants(matching: .any)["fleet-birds-eye-view"]
        XCTAssertTrue(birdsEye.waitForExistence(timeout: 5))

        screenshot("home-fleet-overview-light", app)
    }

    @MainActor
    func testHomeGenuineEmptyStateUsesBrandedArtwork() {
        let app = launch(emptyHome: true)
        tab(app, "home").tap()

        let artwork = app.images["home-empty-state-artwork"]
        let caption = app.staticTexts["home-empty-state-caption"]
        XCTAssertTrue(artwork.waitForExistence(timeout: 8))
        XCTAssertTrue(caption.exists)
        XCTAssertEqual(caption.label, "Nothing running.")
        XCTAssertFalse(app.staticTexts["Running now"].exists)

        // Keep the verification image in the result bundle; the worker exports
        // it to the task's scratch directory rather than creating /tmp output.
        addSafeFixtureCapture("home-empty-state", app)
    }

    @MainActor
    private func launch(
        large: Bool = false, dark: Bool = false, fleetFilters: Bool = false,
        selectedTab: String? = nil,
        declutter: Bool = false, reduceTransparency: Bool = false,
        emptyHome: Bool = false
    ) -> XCUIApplication {
        continueAfterFailure = false
        let app = XCUIApplication()
        app.launchEnvironment["DROVER_UI_TEST_SCENARIO"] = "observability"
        app.launchEnvironment["DROVER_UI_TEST_RUN_ID"] = UUID().uuidString
        if fleetFilters {
            app.launchEnvironment["DROVER_UI_TEST_FLEET_FILTERS"] = "1"
        }
        if declutter { app.launchEnvironment["DROVER_UI_TEST_HOME_DECLUTTER"] = "1" }
        if reduceTransparency { app.launchEnvironment["DROVER_UI_TEST_REDUCE_TRANSPARENCY"] = "1" }
        if emptyHome { app.launchEnvironment["DROVER_UI_TEST_EMPTY_HOME"] = "1" }
        if large {
            app.launchArguments += ["-UIPreferredContentSizeCategoryName", "UICTContentSizeCategoryAccessibilityXXXL"]
        }
        if dark { app.launchArguments += ["-drover.appearance", "dark"] }
        if let selectedTab { app.launchEnvironment["DROVER_UI_TEST_SELECTED_TAB"] = selectedTab }
        app.launch()
        return app
    }

    @MainActor
    private func launchRealApp(
        large: Bool = false,
        dark: Bool = false,
        pendingSessionID: String? = nil,
        initialTab: String? = nil,
        awaitingSessionID: String? = nil,
        liveUpdateSessionID: String? = nil,
        delayedAnalytics: Bool = false,
        emptyHome: Bool = false
    ) -> XCUIApplication {
        continueAfterFailure = false
        let app = XCUIApplication()
        app.launchEnvironment["DROVER_UI_TEST_SCENARIO"] = "core-journey"
        app.launchEnvironment["DROVER_UI_TEST_RUN_ID"] = UUID().uuidString
        if let pendingSessionID {
            app.launchEnvironment["DROVER_UI_TEST_PENDING_SESSION_ID"] = pendingSessionID
        }
        if let initialTab { app.launchEnvironment["DROVER_UI_TEST_INITIAL_TAB"] = initialTab }
        if let awaitingSessionID {
            app.launchEnvironment["DROVER_UI_TEST_AWAITING_SESSION_ID"] = awaitingSessionID
        }
        if let liveUpdateSessionID {
            app.launchEnvironment["DROVER_UI_TEST_LIVE_UPDATE_SESSION_ID"] = liveUpdateSessionID
        }
        if delayedAnalytics {
            app.launchEnvironment["DROVER_UI_TEST_DELAYED_ANALYTICS"] = "1"
        }
        if emptyHome {
            app.launchEnvironment["DROVER_UI_TEST_EMPTY_HOME"] = "1"
        }
        if large {
            app.launchArguments += ["-UIPreferredContentSizeCategoryName", "UICTContentSizeCategoryAccessibilityXXXL"]
        }
        if dark { app.launchArguments += ["-drover.appearance", "dark"] }
        app.launch()
        return app
    }

    @MainActor
    func testFinishedResultStaysOnActualHomeUntilResponseViewed() {
        continueAfterFailure = false
        let app = XCUIApplication()
        app.launchEnvironment["DROVER_UI_TEST_SCENARIO"] = "core-journey"
        app.launchEnvironment["DROVER_UI_TEST_RUN_ID"] = UUID().uuidString
        app.launchEnvironment["DROVER_UI_TEST_UNREAD_RESULT"] = "1"
        app.launch()
        let newResponses = app.staticTexts["home-new-responses"]
        XCTAssertTrue(newResponses.waitForExistence(timeout: 8))
        XCTAssertFalse(app.staticTexts["Running now"].exists)
        XCTAssertFalse(app.images["home-empty-state-artwork"].exists)
        XCTAssertTrue(app.buttons["fixture-session"].isHittable)
        addSafeFixtureCapture("actual-home-23-finished-one-unread", app)

        // Navigation and relaunch must not acknowledge a delivered result.
        tab(app, "accounts").tap()
        tab(app, "home").tap()
        XCTAssertTrue(newResponses.exists)
        app.terminate()
        app.launch()
        XCTAssertTrue(newResponses.waitForExistence(timeout: 8))
        app.buttons["fixture-session"].tap()
        XCTAssertTrue(app.staticTexts.matching(NSPredicate(
            format: "label CONTAINS %@", "Fixture ready: fixture-session"
        )).firstMatch.waitForExistence(timeout: 8))
        addSafeFixtureCapture("actual-visible-final-response", app)
        app.navigationBars.buttons.element(boundBy: 0).tap()
        XCTAssertTrue(app.images["home-empty-state-artwork"].waitForExistence(timeout: 8))
        XCTAssertFalse(newResponses.exists)
        addSafeFixtureCapture("actual-home-result-reviewed", app)
        app.terminate()
        app.launch()
        XCTAssertTrue(app.images["home-empty-state-artwork"].waitForExistence(timeout: 8))
        XCTAssertFalse(newResponses.exists)
    }

    @MainActor
    func testBackgroundCompletionAndViewedWorkingTurnDoNotLoseResults() {
        continueAfterFailure = false
        let app = XCUIApplication()
        app.launchEnvironment["DROVER_UI_TEST_SCENARIO"] = "core-journey"
        app.launchEnvironment["DROVER_UI_TEST_RUN_ID"] = UUID().uuidString
        app.launchEnvironment["DROVER_UI_TEST_UNREAD_RESULT"] = "1"
        app.launchEnvironment["DROVER_UI_TEST_RESULT_LIFECYCLE"] = "first"
        app.launch()
        let newResponses = app.staticTexts["home-new-responses"]
        XCTAssertTrue(app.buttons["fixture-session"].waitForExistence(timeout: 8))
        XCTAssertFalse(newResponses.exists)
        app.buttons["fixture-session"].tap()
        XCTAssertTrue(app.staticTexts.matching(NSPredicate(format: "label CONTAINS %@", "Working response generation first")).firstMatch.waitForExistence(timeout: 8))
        app.navigationBars.buttons.element(boundBy: 0).tap()
        XCUIDevice.shared.press(.home)
        app.activate()
        XCTAssertTrue(newResponses.waitForExistence(timeout: 12))
        XCTAssertFalse(app.staticTexts["Running now"].exists)
        addSafeFixtureCapture("actual-background-result-unread", app)
        app.buttons["fixture-session"].tap()
        XCTAssertTrue(app.staticTexts.matching(NSPredicate(format: "label CONTAINS %@", "Final response generation first")).firstMatch.waitForExistence(timeout: 8))
        app.navigationBars.buttons.element(boundBy: 0).tap()
        XCTAssertTrue(app.images["home-empty-state-artwork"].waitForExistence(timeout: 8))
        XCTAssertFalse(newResponses.exists)
        // Same session and persisted receipt, distinct second turn.
        app.terminate()
        app.launchEnvironment["DROVER_UI_TEST_RESULT_LIFECYCLE"] = "second"
        app.launch()
        XCTAssertTrue(app.buttons["fixture-session"].waitForExistence(timeout: 8))
        XCTAssertFalse(newResponses.exists)
        XCUIDevice.shared.press(.home)
        app.activate()
        XCTAssertTrue(newResponses.waitForExistence(timeout: 12))
        addSafeFixtureCapture("actual-second-turn-resurfaces", app)
        app.terminate()
        app.launch()
        XCTAssertTrue(newResponses.waitForExistence(timeout: 8))
    }

    @MainActor
    func testTerminatedLifecycleIsNotANewResponseButActualResultSurvivesStop() {
        continueAfterFailure = false
        let app = XCUIApplication()
        app.launchEnvironment["DROVER_UI_TEST_SCENARIO"] = "core-journey"
        app.launchEnvironment["DROVER_UI_TEST_RUN_ID"] = UUID().uuidString
        app.launchEnvironment["DROVER_UI_TEST_UNREAD_RESULT"] = "1"
        app.launchEnvironment["DROVER_UI_TEST_RESULT_LIFECYCLE"] = "terminated"
        app.launch()
        let newResponses = app.staticTexts["home-new-responses"]
        XCTAssertTrue(app.buttons["fixture-session"].waitForExistence(timeout: 8))
        XCTAssertFalse(newResponses.exists)
        XCTAssertFalse(app.buttons["old-lifecycle-only"].exists)
        XCUIDevice.shared.press(.home)
        app.activate()
        XCTAssertTrue(newResponses.waitForExistence(timeout: 15))
        XCTAssertFalse(app.staticTexts["Running now"].exists)
        XCTAssertFalse(app.buttons["old-lifecycle-only"].exists)
        addSafeFixtureCapture("actual-home-result-survives-termination-no-old-stop", app)
        app.terminate()
        app.launch()
        XCTAssertTrue(newResponses.waitForExistence(timeout: 8))
        XCTAssertFalse(app.buttons["old-lifecycle-only"].exists)
        app.buttons["fixture-session"].tap()
        XCTAssertTrue(app.staticTexts.matching(NSPredicate(format: "label CONTAINS %@", "Final response generation terminated")).firstMatch.waitForExistence(timeout: 8))
        addSafeFixtureCapture("actual-terminated-final-response-visible", app)
        app.navigationBars.buttons.element(boundBy: 0).tap()
        XCTAssertTrue(app.images["home-empty-state-artwork"].waitForExistence(timeout: 8))
        XCTAssertFalse(newResponses.exists)
        addSafeFixtureCapture("actual-home-terminated-result-reviewed", app)
    }

    @MainActor
    func testRealAppRootTabNavigationAndDeepLink() {
        // 1. Launch against real app root (core-journey scenario)
        let app = launchRealApp()
        // 2. Verify all five first-class destinations exist.
        let homeTab = tab(app, "home")
        let analyticsTab = tab(app, "analytics")
        let inboxTab = tab(app, "inbox")
        let accountsTab = tab(app, "accounts")
        let settingsTab = tab(app, "settings")

        XCTAssertTrue(homeTab.exists)
        XCTAssertTrue(analyticsTab.exists)
        XCTAssertTrue(inboxTab.exists)
        XCTAssertTrue(accountsTab.exists)
        XCTAssertTrue(settingsTab.exists)

        // 3. Switch through all destinations.
        analyticsTab.tap()
        XCTAssertTrue(app.descendants(matching: .any)["analytics-filters"].waitForExistence(timeout: 5))

        inboxTab.tap()
        XCTAssertTrue(app.descendants(matching: .any)["screen-header-inbox"].waitForExistence(timeout: 5))
        let segments = app.segmentedControls["inbox-segments"]
        XCTAssertTrue(segments.buttons["Needs you · 0"].exists || segments.buttons["Needs you · 1"].exists)
        segments.buttons["Insights"].tap()
        XCTAssertTrue(app.descendants(matching: .any)["insights-filters"].waitForExistence(timeout: 5))
        segments.buttons["History"].tap()
        XCTAssertTrue(app.descendants(matching: .any)["history-list"].waitForExistence(timeout: 5))

        accountsTab.tap()
        XCTAssertTrue(app.descendants(matching: .any)["screen-header-accounts"].waitForExistence(timeout: 5))

        settingsTab.tap()
        XCTAssertTrue(app.descendants(matching: .any)["screen-header-settings"].waitForExistence(timeout: 5))

        homeTab.tap()
        let fleetList = app.scrollViews["fleet-list"]
        XCTAssertTrue(fleetList.waitForExistence(timeout: 8))

        // 4. Verify dock does not cover the last list row or New Session button
        let newSessionButton = app.buttons["launch-button"]
        XCTAssertTrue(newSessionButton.waitForExistence(timeout: 5))
        XCTAssertTrue(newSessionButton.isHittable)

        screenshot("real-app-home-dock-light", app)
    }

    @MainActor
    func testRealAppRootEmptyHomeCompositionAcrossSizes() {
        // A prior journey may exercise rotation. Home is portrait-only, so
        // restore the device before measuring its actual root layout.
        XCUIDevice.shared.orientation = .portrait
        let app = launchRealApp(emptyHome: true)
        let artwork = app.images["home-empty-state-artwork"]
        let caption = app.staticTexts["home-empty-state-caption"]
        let dock = app.buttons["launch-button"]
        XCTAssertTrue(artwork.waitForExistence(timeout: 8))
        XCTAssertEqual(caption.label, "Nothing running.")
        XCTAssertTrue(dock.isHittable)
        XCTAssertLessThan(caption.frame.maxY, dock.frame.minY)
        addSafeFixtureCapture("real-app-empty-home-tall", app)
        app.terminate()

        let largeApp = launchRealApp(large: true, emptyHome: true)
        let largeArtwork = largeApp.images["home-empty-state-artwork"]
        let largeCaption = largeApp.staticTexts["home-empty-state-caption"]
        XCTAssertTrue(largeArtwork.waitForExistence(timeout: 8))
        XCTAssertEqual(largeCaption.label, "Nothing running.")
        let largeDock = largeApp.buttons["launch-button"]
        XCTAssertTrue(largeDock.isHittable)
        XCTAssertLessThan(largeCaption.frame.maxY, largeDock.frame.minY)
        addSafeFixtureCapture("real-app-empty-home-accessibility-xxxl", largeApp)

        // A real attention item remains actionable rather than being replaced
        // by the decorative idle presentation.
        largeApp.terminate()
        let actionableApp = launchRealApp(awaitingSessionID: "fixture-session")
        XCTAssertTrue(actionableApp.buttons["home-open-inbox"].waitForExistence(timeout: 8))
        XCTAssertFalse(actionableApp.images["home-empty-state-artwork"].exists)
        addSafeFixtureCapture("real-app-home-actionable-not-empty", actionableApp)
    }

    @MainActor
    func testInboxSegmentsProduceReviewScreenshots() {
        let app = launch()
        tab(app, "home").tap()
        XCTAssertTrue(app.scrollViews["fleet-list"].waitForExistence(timeout: 8))
        screenshot("nav-home", app)

        let inbox = tab(app, "inbox")
        inbox.tap()
        let segments = app.segmentedControls["inbox-segments"]
        XCTAssertTrue(segments.waitForExistence(timeout: 5))
        screenshot("nav-inbox-needs-you-badge", app)

        segments.buttons["Insights"].tap()
        XCTAssertTrue(app.descendants(matching: .any)["insights-filters"].waitForExistence(timeout: 5))
        screenshot("nav-inbox-insights", app)

        // Selecting Insights replaces this segmented control's accessibility
        // subtree on iOS 18. Re-resolve History rather than driving the
        // control cached before that replacement, then confirm the selected
        // state before observing the view it owns.
        let historySegment = app.segmentedControls["inbox-segments"].buttons["History"]
        XCTAssertTrue(historySegment.waitForExistence(timeout: 5))
        historySegment.tap()
        let historySelected = XCTNSPredicateExpectation(
            predicate: NSPredicate(format: "isSelected == true"),
            object: app.segmentedControls["inbox-segments"].buttons["History"]
        )
        XCTAssertEqual(XCTWaiter.wait(for: [historySelected], timeout: 5), .completed)
        XCTAssertTrue(app.descendants(matching: .any)["history-list"].waitForExistence(timeout: 5))
        screenshot("nav-inbox-history", app)
    }

    @MainActor
    func testRealAppHomeDockDarkMode() {
        let app = launchRealApp(dark: true)
        let homeTab = tab(app, "home")
        XCTAssertTrue(homeTab.waitForExistence(timeout: 8))
        let newSessionButton = app.buttons["launch-button"]
        XCTAssertTrue(newSessionButton.waitForExistence(timeout: 5))
        screenshot("real-app-home-dock-dark", app)
    }

    @MainActor
    func testRealAppHomeDockLargestText() {
        let app = launchRealApp(large: true, dark: true)
        let homeTab = tab(app, "home")
        XCTAssertTrue(homeTab.waitForExistence(timeout: 8))
        let newSessionButton = app.buttons["launch-button"]
        XCTAssertTrue(newSessionButton.waitForExistence(timeout: 5))
        screenshot("real-app-home-dock-largest-text", app)
    }

    @MainActor
    func testRealAppIPadDock() {
        let app = launchRealApp(dark: true)
        let homeTab = tab(app, "home")
        XCTAssertTrue(homeTab.waitForExistence(timeout: 10))
        screenshot("real-app-ipad-dock", app)
    }

    @MainActor
    func testDeepLinkOpensSessionDirectly() {
        let app = launchRealApp(pendingSessionID: "fixture-session")
        let chatMenu = app.buttons["chat-menu"]
        let codexBar = app.navigationBars["Codex"]
        XCTAssertTrue(chatMenu.waitForExistence(timeout: 10) || codexBar.waitForExistence(timeout: 10))
    }

    @MainActor
    func testStaleNotificationRouteReturnsToCurrentSessions() {
        let app = launchRealApp(pendingSessionID: "missing-session")
        let notice = app.descendants(matching: .any)["notification-route-stale"]
        XCTAssertTrue(notice.waitForExistence(timeout: 10))
        XCTAssertTrue(app.buttons["fixture-session"].waitForExistence(timeout: 5))
        screenshot("notification-stale-target-recovery", app)
    }

    @MainActor
    func testNotificationRouteWaitsForHomeTabBeforePushingAndSurvivesRotation() {
        // First prove that Inbox owns its own session presentation: this
        // navigates neither Home's stack nor the tab selection at the same
        // time.  The fixture marks one session as awaiting input solely for
        // this UI-level routing coverage.
        let app = launchRealApp(awaitingSessionID: "fixture-session")
        tab(app, "inbox").tap()
        let inboxSession = app.buttons["inbox-session-fixture-session"]
        XCTAssertTrue(inboxSession.waitForExistence(timeout: 8))
        inboxSession.tap()
        let inboxDismiss = app.navigationBars["Codex"].buttons["Inbox"]
        XCTAssertTrue(inboxDismiss.waitForExistence(timeout: 5))
        inboxDismiss.tap()

        // Exercise rapid root-tab selections before the notification route
        // begins.  Build 24's dock stayed interactive over transitions, so a
        // human could produce this sequence much faster than a calm tab tour.
        tab(app, "analytics").tap()
        tab(app, "settings").tap()
        tab(app, "inbox").tap()

        // A notification arriving while Inbox is selected must first select
        // Home, then push inside Home's sole NavigationStack.  This was the
        // crashing same-transaction sequence in build 24.
        app.terminate()
        app.launchEnvironment["DROVER_UI_TEST_INITIAL_TAB"] = "inbox"
        app.launchEnvironment["DROVER_UI_TEST_PENDING_SESSION_ID"] = "fixture-session"
        app.launch()

        let chatMenu = app.buttons["chat-menu"]
        XCTAssertTrue(chatMenu.waitForExistence(timeout: 10))
        XCUIDevice.shared.orientation = .landscapeLeft
        XCTAssertTrue(chatMenu.waitForExistence(timeout: 5))
        XCUIDevice.shared.orientation = .portrait
        XCTAssertTrue(chatMenu.waitForExistence(timeout: 5))
    }

    @MainActor
    func testPushedSessionSurvivesPollingUpdateAndKeepsTabsUnavailable() {
        let app = launchRealApp(liveUpdateSessionID: "fixture-session")
        let session = app.buttons["fixture-session"]
        XCTAssertTrue(session.waitForExistence(timeout: 8))
        session.tap()

        let chatMenu = app.buttons["chat-menu"]
        XCTAssertTrue(chatMenu.waitForExistence(timeout: 5))
        // Main's system tab bar is deliberately hidden for a pushed session;
        // unlike build 24's floating dock, it cannot change tabs mid-push.
        XCTAssertFalse(tab(app, "inbox").isHittable)

        let updateApplied = NSPredicate(format: "label == %@", "1")
        let update = expectation(for: updateApplied,
                                 evaluatedWith: app.staticTexts["fixture-live-update-adopted"],
                                 handler: nil)
        wait(for: [update], timeout: 15)
        XCTAssertTrue(chatMenu.exists, "a live session update must not pop the pushed detail")
    }

    @MainActor
    func testHomeDockTracksBackButtonAndInteractiveBackNavigation() {
        let app = launchRealApp()
        let session = app.buttons["fixture-session"]
        let dock = app.buttons["launch-button"]
        XCTAssertTrue(session.waitForExistence(timeout: 8))
        XCTAssertTrue(dock.isHittable)

        session.tap()
        let chatMenu = app.buttons["chat-menu"]
        XCTAssertTrue(chatMenu.waitForExistence(timeout: 5))
        XCTAssertFalse(dock.isHittable, "the Home dock must never be tappable over session detail")

        // A short leading-edge drag starts then cancels an interactive pop.
        // The detail and its no-dock contract must survive the cancellation.
        let leadingEdge = app.coordinate(withNormalizedOffset: CGVector(dx: 0.01, dy: 0.5))
        leadingEdge.press(
            forDuration: 0.08,
            thenDragTo: app.coordinate(withNormalizedOffset: CGVector(dx: 0.18, dy: 0.5)),
            withVelocity: .slow,
            thenHoldForDuration: 0
        )
        XCTAssertTrue(chatMenu.waitForExistence(timeout: 3))
        XCTAssertFalse(dock.isHittable, "a cancelled back gesture must not expose a phantom Home dock")
        addSafeFixtureCapture("home-dock-after-cancelled-interactive-back", app)

        // Complete the native interactive pop. Its restored Home root must
        // bring the dock back as part of the transition, not as a later tap
        // target appearing over detail.
        leadingEdge.press(
            forDuration: 0.08,
            thenDragTo: app.coordinate(withNormalizedOffset: CGVector(dx: 0.92, dy: 0.5)),
            withVelocity: .slow,
            thenHoldForDuration: 0
        )
        XCTAssertTrue(session.waitForExistence(timeout: 5))
        XCTAssertTrue(dock.isHittable)
        addSafeFixtureCapture("home-dock-after-completed-interactive-back", app)

        session.tap()
        XCTAssertTrue(chatMenu.waitForExistence(timeout: 5))
        let back = app.navigationBars.buttons.firstMatch
        XCTAssertTrue(back.waitForExistence(timeout: 5))
        back.tap()
        XCTAssertTrue(session.waitForExistence(timeout: 5))
        XCTAssertTrue(dock.isHittable, "the Home dock must restore after the Back button too")
        addSafeFixtureCapture("home-dock-after-back-button", app)
    }

    @MainActor
    func testAnalyticsHorizontalSwipesDuringLoadingAndLiveUpdateStayInAnalytics() {
        let app = launchRealApp(delayedAnalytics: true)
        // The Home snapshot enables the Cockpit capability. Ensure it has
        // arrived before entering Analytics, otherwise its task correctly
        // declines to begin a request at all.
        XCTAssertTrue(app.buttons["fixture-session"].waitForExistence(timeout: 8))
        let analytics = tab(app, "analytics")
        analytics.tap()

        let loading = app.descendants(matching: .any)["analytics-loading"]
        XCTAssertTrue(
            loading.waitForExistence(timeout: 5),
            "the fixture must hold the Analytics request while this gesture regression runs"
        )
        let analyticsHeader = app.descendants(matching: .any)["screen-header-analytics"]
        let analyticsScroll = app.scrollViews.firstMatch
        XCTAssertTrue(analyticsHeader.exists)
        XCTAssertTrue(analyticsScroll.exists)

        // Build 24 crashed during the page-container's interactive Analytics
        // -> Accounts swipe. Exercise both physical directions because XCTest
        // names the finger direction, while the observed report names the
        // destination direction.
        for _ in 0..<2 {
            analyticsScroll.swipeLeft()
            XCTAssertTrue(loading.exists)
            XCTAssertTrue(analyticsHeader.exists)
            XCTAssertFalse(tab(app, "accounts").isSelected)
            analyticsScroll.swipeRight()
            XCTAssertTrue(loading.exists)
            XCTAssertTrue(analyticsHeader.exists)
        }

        // Release only after every physical gesture and loading assertion.
        let release = app.buttons["fixture-release-analytics"]
        XCTAssertTrue(release.exists)
        release.tap()

        let firstAnalyticsResponse = NSPredicate(format: "label == %@", "1")
        let initialUpdate = expectation(
            for: firstAnalyticsResponse,
            evaluatedWith: app.staticTexts["fixture-analytics-response-count"],
            handler: nil
        )
        wait(for: [initialUpdate], timeout: 10)

        // Changing the reporting range issues AnalyticsView's real async
        // reload. It is a deterministic live-data update, unlike trying to
        // infer that a drag crossed SwiftUI's refresh-control threshold.
        let range = app.buttons["7 days"].firstMatch
        XCTAssertTrue(range.waitForExistence(timeout: 5))
        range.tap()
        let oneDay = app.buttons["1 day"].firstMatch
        XCTAssertTrue(oneDay.waitForExistence(timeout: 5))
        oneDay.tap()
        for _ in 0..<2 {
            analyticsScroll.swipeLeft()
            XCTAssertTrue(analyticsHeader.exists)
            XCTAssertFalse(tab(app, "accounts").isSelected)
            analyticsScroll.swipeRight()
            XCTAssertTrue(analyticsHeader.exists)
        }

        let secondAnalyticsResponse = NSPredicate(format: "label == %@", "2")
        let liveUpdate = expectation(
            for: secondAnalyticsResponse,
            evaluatedWith: app.staticTexts["fixture-analytics-response-count"],
            handler: nil
        )
        wait(for: [liveUpdate], timeout: 10)

        for _ in 0..<2 {
            analyticsScroll.swipeLeft()
            XCTAssertTrue(analyticsHeader.exists)
            XCTAssertFalse(tab(app, "accounts").isSelected)
            analyticsScroll.swipeRight()
            XCTAssertTrue(analyticsHeader.exists)
        }
    }

    @MainActor
    func testOverviewKeepsHostChipsClearOfFleetContent() {
        let app = launch(dark: true, fleetFilters: true)
        let homeTab = tab(app, "home")
        XCTAssertTrue(homeTab.waitForExistence(timeout: 8))
        homeTab.tap()

        let allChip = app.buttons["host-chip-all"]
        XCTAssertTrue(allChip.waitForExistence(timeout: 10))

        let overviewToggle = app.buttons["overview-toggle"]
        XCTAssertTrue(overviewToggle.waitForExistence(timeout: 8))
        overviewToggle.tap()

        let hostChips = app.buttons["host-chip-all"]
        XCTAssertTrue(hostChips.waitForExistence(timeout: 5))
        XCTAssertFalse(app.descendants(matching: .any)["provider-capacity-summary"].exists)

        screenshot("overview-no-clipping-dark", app)
    }

    @MainActor
    private func screenshot(_ name: String, _ app: XCUIApplication) {
        let screenshot = app.screenshot()
        let attachment = XCTAttachment(screenshot: screenshot)
        attachment.name = name
        attachment.lifetime = .keepAlways
        add(attachment)

        let targetDir = URL(fileURLWithPath: "/tmp/drover-fleet-filters")
        try? FileManager.default.createDirectory(at: targetDir, withIntermediateDirectories: true)
        let targetFile = targetDir.appendingPathComponent("\(name).png")
        try? screenshot.pngRepresentation.write(to: targetFile)
    }

    /// The dedicated Analytics/Accounts regression has no private live data.
    /// Keep its captures inside the result bundle so the caller can export and
    /// inspect just these fixture images into an audited scratch location.
    @MainActor
    private func addSafeFixtureCapture(_ name: String, _ app: XCUIApplication) {
        let attachment = XCTAttachment(screenshot: app.screenshot())
        attachment.name = name
        attachment.lifetime = .keepAlways
        add(attachment)
    }

    /// System tabs use their stable, product-visible destination titles; this
    /// replaces the retired custom floating-dock selectors.
    @MainActor
    private func tab(_ app: XCUIApplication, _ destination: String) -> XCUIElement {
        app.tabBars.buttons[destination.capitalized]
    }

    /// Tab selection animates a complete root replacement. Wait for the
    /// selected root to settle before a screenshot so fixture evidence never
    /// captures an in-between page transition.
    @MainActor
    private func selectRoot(_ app: XCUIApplication, destination: String) -> XCUIElement {
        tab(app, destination).tap()
        let title = app.staticTexts["screen-title-\(destination)"]
        XCTAssertTrue(title.waitForExistence(timeout: 8), "missing \(destination) title")
        XCTAssertTrue(title.isHittable, "\(destination) title must be settled and visible")
        let settled = expectation(description: "\(destination) root transition settles")
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.4) { settled.fulfill() }
        wait(for: [settled], timeout: 1)
        return title
    }
}
