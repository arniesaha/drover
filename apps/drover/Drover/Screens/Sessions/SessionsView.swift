import SwiftUI
import DroverKit
import WidgetKit

/// The fleet inbox: a wordmark row carrying the two app-level controls, a
/// pinned status header (the count that says how much wants you, the host
/// strip that says where the herd is, and the provider capacity strip), then
/// one list of live sessions, over a pinned "New Session" footer.
///
/// At standard text sizes only the list scrolls. At accessibility sizes the
/// status header scrolls with it to leave room for sessions. The action bar stays
/// available below. At standard sizes the header above it and action bar stay
/// put, so capacity is always in the first viewport instead of being scrolled
/// past — and, more importantly, the list is one uninterrupted run. It used to
/// be two runs with four analytics sections wedged between them, which read as
/// a sort bug (#80); the analytics that are not capacity now sit *below* the
/// list, where they can no longer split it.
///
/// Conversation and terminal sessions share that list — `SessionRow` gives
/// each species its own form, and the card's verb ("Answer", "Attach") carries
/// what tapping it does. Structured sessions navigate to `ChatView`, PTY
/// sessions to `TerminalScreen`, exactly as before.
///
/// Degraded states live in `FleetHeader` rather than in chrome of their own:
/// an unreachable hub turns the fleet line into the error and drops every host
/// dot to its offline form, which is why there is no longer a banner inset or
/// a whole-screen dim here.
struct SessionsView: View {
    @State private var store: SessionStore
    @State private var cockpitStore: CockpitStore
    private let client: DroverClient
    private let notifier: Notifying
    private let recoveryStore: (any ChatRecoveryPersisting)?
    private let recoveryWriteGate: ChatRecoveryWriteGate
    private let recoveryGeneration: Int
    private let chatModelFactory: ChatModelFactory?
    private let defaults: UserDefaults
    private let onOpenInbox: () -> Void
    private let showsNewSessionAction: Bool
    private let isHomeSelected: Bool
    @Binding private var notificationRoute: HomeNotificationRoute?
    @Environment(\.scenePhase) private var scenePhase
    @Environment(AppearanceStore.self) private var appearance
    @State private var exporterFreshness = ExporterFreshnessGate()
    @State private var showLaunch = false
    @State private var launchedSession: LaunchedSession?
    let isDemoMode: Bool
    @State private var notificationSessionIDs: Set<String>?
    @State private var notificationRouteNotice: String?
    @State private var filterState: FleetFilterState
    @State private var isOverviewExpanded = false
    @State private var resultReceiptRevision = 0
    @State private var refreshingResultEvidence = false
    @State private var lastResultEvidenceCandidateID: String?

    init(
        client: DroverClient,
        isDemoMode: Bool = false,
        notifier: Notifying = LocalNotifier(),
        recoveryStore: (any ChatRecoveryPersisting)?,
        recoveryWriteGate: ChatRecoveryWriteGate,
        recoveryGeneration: Int,
        chatModelFactory: ChatModelFactory? = nil,
        defaults: UserDefaults = .standard,
        sessionStore: SessionStore? = nil,
        cockpitStore: CockpitStore? = nil,
        onOpenInbox: @escaping () -> Void = {},
        notificationRoute: Binding<HomeNotificationRoute?> = .constant(nil),
        showsNewSessionAction: Bool = true,
        isHomeSelected: Bool = true
    ) {
        self.client = client
        self.isDemoMode = isDemoMode
        self.notifier = notifier
        self.recoveryStore = recoveryStore
        self.recoveryWriteGate = recoveryWriteGate
        self.recoveryGeneration = recoveryGeneration
        self.chatModelFactory = chatModelFactory
        self.defaults = defaults
        self.onOpenInbox = onOpenInbox
        self.showsNewSessionAction = showsNewSessionAction
        self.isHomeSelected = isHomeSelected
        _notificationRoute = notificationRoute
        _filterState = State(initialValue: FleetFilterState.load(from: defaults))
        _store = State(initialValue: sessionStore ?? SessionStore(client: client))
        _cockpitStore = State(initialValue: cockpitStore ?? CockpitStore(client: client))
    }

    @Environment(\.dynamicTypeSize) private var dynamicTypeSize

    var body: some View {
        VStack(spacing: 0) {
            chromeRow
            if let notificationRouteNotice {
                Label(notificationRouteNotice, systemImage: "info.circle")
                    .droverText(.subtitle)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .padding(.horizontal, 18)
                    .padding(.vertical, 8)
                    .background(DroverColor.accentTint)
                    .accessibilityIdentifier("notification-route-stale")
            }
            if notificationSessionIDs != nil {
                HStack {
                    Text("Notification sessions")
                    Spacer()
                    Button("Show all") { notificationSessionIDs = nil }
                }
                .padding(.horizontal, 18)
            }

            if !dynamicTypeSize.isAccessibilitySize {
                statusHeader
            }

            if let warning = exporterFreshness.warningText {
                Label(warning, systemImage: "exclamationmark.triangle")
                    .font(.footnote)
                    .foregroundStyle(.orange)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .padding(.horizontal)
                    .padding(.vertical, 8)
                    .accessibilityIdentifier("exporterFreshnessWarning")
            }

            GeometryReader { contentRegion in
                ScrollViewReader { _ in
                    ScrollView {
                        LazyVStack(alignment: .leading, spacing: 10) {
                        if dynamicTypeSize.isAccessibilitySize { statusHeader }
                        // Action errors (e.g. a failed continueSession) land here.
                        // They are distinct from an unreachable hub: connected, but
                        // the last thing you asked for didn't happen. Refresh
                        // failures flip `isReachable` and are reported by the fleet
                        // line instead, so the two can never both be showing.
                        if store.hasLoadedOnce, store.isReachable, let lastError = store.lastError {
                            actionFailedRow(lastError)
                        }

                        // Home is the live fleet: needs-you and working sessions
                        // stay together, while decisions and findings live in Inbox.
                        // Attention is rendered independently of working rows: an
                        // otherwise-idle fleet must never hide a real question or
                        // approval behind the decorative empty state.
                        if !store.needsYou.isEmpty {
                            Button {
                                onOpenInbox()
                            } label: {
                                Label("\(store.needsYou.count) item\(store.needsYou.count == 1 ? "" : "s") need your attention", systemImage: "tray.full")
                                    .font(DroverTypeScale.section)
                                    .foregroundStyle(DroverTheme.accent)
                                    .frame(maxWidth: .infinity, alignment: .leading)
                                    .padding(DroverSpace.x3)
                            }
                            .buttonStyle(.plain)
                            .background(DroverTheme.accentSubtle,
                                        in: RoundedRectangle(cornerRadius: DroverRadius.control, style: .continuous))
                            .accessibilityIdentifier("home-open-inbox")
                        }

                        if !unreadResults.isEmpty {
                            Text("New responses")
                                .font(DroverTypeScale.section)
                                .foregroundStyle(DroverTheme.textPrimary)
                                .accessibilityIdentifier("home-new-responses")
                            ForEach(unreadResults) { session in
                                VStack(alignment: .leading, spacing: 6) {
                                    row(for: session)
                                    Button("Mark reviewed") {
                                        resultReceipts.dismiss(session)
                                        resultReceiptRevision += 1
                                    }
                                    .font(.caption)
                                    .accessibilityLabel("Mark result reviewed for " + (session.repoName ?? session.harness))
                                }
                            }
                        }

                        switch sessionContentState {
                        case .filteredEmpty:
                            StateView(
                                kind: .empty,
                                title: "No matching running sessions",
                                message: "Try clearing the active filter to see running work.",
                                actionTitle: "Clear filters",
                                action: { filterState.clear(); filterState.save(to: defaults) }
                            )
                        case .empty:
                            // `contentRegion` starts below Home's fixed fleet
                            // filters. Keep the empty state within the portion
                            // that also clears the floating New Session dock;
                            // it must not be centered against the full screen.
                            HomeEmptyState(
                                availableContentHeight: max(
                                    0,
                                    contentRegion.size.height - DroverRootPageLayout.dockClearance
                                ),
                                isHomeSelected: isHomeSelected
                            )
                        case .running:
                            Text("Running now")
                                .font(DroverTypeScale.section)
                                .foregroundStyle(DroverTheme.textPrimary)
                                .padding(.top, DroverSpace.x1)
                            ForEach(runningSessions, id: \.id) { session in
                                row(for: session)
                                    .id(session.id)
                            }
                            .animation(.easeInOut(duration: 0.2), value: runningSessions.map(\.id))
                        case .loading, .error, .actionRequired:
                            EmptyView()
                        }

                        }
                        .padding(.horizontal, DroverRootPageLayout.horizontalInset)
                        .padding(.top, DroverRootPageLayout.topInset)
                        .padding(.bottom, DroverRootPageLayout.dockClearance)
                    }
                    .accessibilityIdentifier("fleet-list")
                    .refreshable {
                        await store.refresh()
                        if let snapshot = store.snapshot {
                            await cockpitStore.refresh(for: snapshot)
                        }
                        syncWidgetSnapshot()
                    }
                    .overlay {
                        if !store.hasLoadedOnce {
                            if let deadline = store.busyUntil {
                                Label(RetryPolicy.busyMessage(until: deadline), systemImage: "clock")
                                    .droverText(.subtitle)
                            } else if let error = store.lastError {
                                if store.isTailscaleTransportFailure {
                                    ContentUnavailableView {
                                        Label("Can't reach the hub over Tailscale", systemImage: "network.badge.shield.half.filled")
                                    } description: {
                                        let host = client.config.tailscaleHost ?? client.config.baseURL.host ?? "Tailscale"
                                        Text("Your Drover hub is configured at a Tailscale address (\(host)). Check that Tailscale is connected on this device and that the hub is running.")
                                    } actions: {
                                        Button("Retry") {
                                            Task { await store.refresh() }
                                        }
                                        .buttonStyle(.bordered)
                                    }
                                } else {
                                    ContentUnavailableView {
                                        Label("Can't reach the Drover server", systemImage: "wifi.exclamationmark")
                                    } description: {
                                        Text(error)
                                    } actions: {
                                        Button("Retry") {
                                            Task { await store.refresh() }
                                        }
                                        .buttonStyle(.bordered)
                                    }
                                }
                            } else {
                                // The spinner alone cannot distinguish a hub that is
                                // unreachable from a first load repeatedly torn down
                                // before it lands, which is exactly why a recurring
                                // stuck "Connecting…" could not be diagnosed from the
                                // phone (#85). After the second failure it says which.
                                VStack(spacing: 8) {
                                    ProgressView("Connecting…")
                                    if let detail = store.connectingDetail {
                                        Text(detail)
                                            .droverText(.subtitle)
                                            .multilineTextAlignment(.center)
                                            .accessibilityIdentifier("connecting-detail")
                                    }
                                }
                            }
                        }
                    }
                }
            }
        }

        .background(DroverColor.bg)
        // This is deliberately an overlay on Home's navigation source rather
        // than a safe-area inset. During the native interactive pop, UIKit
        // moves the source view back on screen before SwiftUI recomputes an
        // inset; an inset therefore appeared only after the pop completed.
        // The scroll view already reserves `dockClearance`, so this keeps the
        // same row clearance and hit target without covering a final row.
        .overlay(alignment: .bottomTrailing) {
            if showsNewSessionAction, store.hasLoadedOnce {
                actionBar
                    .padding(.trailing, DroverRootPageLayout.horizontalInset)
                    .padding(.vertical, DroverRootPageLayout.horizontalInset)
            }
        }
        // The design's chrome row *is* this screen's header, so the navigation
        // bar it would otherwise sit under has nothing left to carry. Pushed
        // screens (chat, terminal, the launch sheet) declare their own bars
        // and are unaffected.
        .toolbar(.hidden, for: .navigationBar)
        .task(id: scenePhase) {
            guard scenePhase == .active else { return }
            while !Task.isCancelled {
                do {
                    let health = try await client.exporterHealth()
                    guard !Task.isCancelled else { return }
                    exporterFreshness.fetched(health)
                }
                catch { /* Keep the last known warning during transient failures. */ }
                do { try await Task.sleep(for: .seconds(15)) }
                catch { return }
            }
        }
        // Foreground polling drives the same AttentionWatcher diff the
        // background refresh uses: newly-needy sessions (a response
        // completed → "your turn", or an approval appeared) fire a banner
        // near-real-time, the badge stays in sync, and the shared persisted
        // seen-set means the BGTask path never double-alerts for the same
        // transition.
        //
        // Once the hub is pushing it announces every transition itself, and
        // `AttentionWatcher` falls back to badge-and-seen-set only — otherwise
        // each pushed alert was followed by a second, generic, local one.
        .onChange(of: store.needsYou) { _, _ in
            guard let snapshot = store.snapshot else { return }
            let watcher = AttentionWatcher(notifier: notifier, seenStore: defaults)
            Task { await watcher.evaluate(snapshot) }
        }
        // `MainTabView` delivers this only after Home has been selected and
        // the tab transition has settled.  Retain an unresolved session route
        // until the first snapshot arrives on a cold notification launch.
        .onChange(of: notificationRoute) { _, _ in
            openNotificationRoute()
        }
        .onChange(of: store.snapshot?.sessions.count) { _, _ in
            openNotificationRoute()
        }
        .onChange(of: store.lastSuccessfulRefresh) { _, _ in
            updateResultReceipts()
            syncWidgetSnapshot()
        }
        .onChange(of: cockpitStore.providerAccounts) { _, _ in
            syncWidgetSnapshot()
        }
        .onAppear {
            updateResultReceipts()
            openNotificationRoute()
        }
        .onChange(of: scenePhase) { _, phase in
            if phase == .active { updateResultReceipts() }
        }
        .sheet(isPresented: $showLaunch) {
            NavigationStack {
                LaunchView(
                    client: client, snapshot: store.snapshot,
                    providerAccounts: cockpitStore.providerAccounts,
                    catalogStore: HarnessModelCatalogStore(defaults: defaults)
                ) { sessionID, isStructured, harness in
                    launchedSession = LaunchedSession(
                        id: sessionID,
                        isStructured: isStructured,
                        harness: harness
                    )
                }
            }
            .presentationDetents([.large])
            .presentationCornerRadius(24)
        }
        .navigationDestination(item: $launchedSession) { launched in
            Group {
                if launched.isStructured {
                    ChatView(
                        client: isEffectiveDemoMode ? nil : client,
                        sessionID: launched.id,
                        harness: launched.harness,
                        recoveryStore: recoveryStore,
                        recoveryWriteGate: recoveryWriteGate,
                        recoveryGeneration: recoveryGeneration,
                        chatModelFactory: chatModelFactory,
                        onSessionEnded: { id, ended in store.markSessionEnded(id, ended: ended) },
                        isDemoMode: isEffectiveDemoMode,
                        resultReceiptDefaults: defaults
                    )
                } else {
                    TerminalScreen(client: client, sessionID: launched.id, harness: launched.harness)
                }
            }
            .toolbar(.hidden, for: .tabBar)
        }
    }

    @ViewBuilder
    private var statusHeader: some View {
        if store.hasLoadedOnce {
            VStack(alignment: .leading, spacing: 8) {
                InboxStatusHeader(
                    summary: summary,
                    hostGroups: store.hostGroups,
                    selectedHostID: filterState.hostID,
                    onSelectHost: { hostID in
                        withAnimation(.easeInOut(duration: 0.2)) {
                            filterState.hostID = hostID
                            filterState.save(to: defaults)
                        }
                    },
                    isOverviewExpanded: isOverviewExpanded,
                    onToggleOverview: {
                        withAnimation(.easeInOut(duration: 0.2)) {
                            isOverviewExpanded.toggle()
                        }
                    },
                    onRetry: { Task { await store.refresh() } }
                )
                .accessibilityIdentifier("home-status-header")

                if isOverviewExpanded {
                    FleetOverviewView(
                        overview: store.overview,
                        filterState: filterState,
                        onSelectCell: { hostID, project in
                            withAnimation(.easeInOut(duration: 0.2)) {
                                if filterState.hostID == hostID && filterState.project == project {
                                    filterState.clear()
                                } else {
                                    filterState.hostID = hostID
                                    filterState.project = project
                                }
                                filterState.save(to: defaults)
                            }
                        },
                        onSelectHost: { hostID in
                            withAnimation(.easeInOut(duration: 0.2)) {
                                if filterState.hostID == hostID {
                                    filterState.hostID = nil
                                } else {
                                    filterState.hostID = hostID
                                }
                                filterState.save(to: defaults)
                            }
                        },
                        onSelectProject: { project in
                            withAnimation(.easeInOut(duration: 0.2)) {
                                if filterState.project == project {
                                    filterState.project = nil
                                } else {
                                    filterState.project = project
                                }
                                filterState.save(to: defaults)
                            }
                        }
                    )
                    .padding(.horizontal, DroverRootPageLayout.horizontalInset)
                }

                if store.overview.projects.count > 1 {
                    projectStrip
                        .padding(.horizontal, DroverRootPageLayout.horizontalInset)
                }

                if filterState.isFiltered {
                    filterBanner
                        .padding(.horizontal, DroverRootPageLayout.horizontalInset)
                }
            }
        }
    }

    private var projectStrip: some View {
        ScrollView(.horizontal, showsIndicators: false) {
            HStack(spacing: 6) {
                Button {
                    withAnimation(.easeInOut(duration: 0.2)) {
                        filterState.project = nil
                        filterState.save(to: defaults)
                    }
                } label: {
                    Text("All Projects")
                        .font(.system(.caption, design: .default, weight: filterState.project == nil ? .medium : .regular))
                        .foregroundStyle(filterState.project == nil ? DroverColor.accentHi : DroverColor.muted)
                        .padding(.horizontal, 9)
                        .background {
                            if filterState.project == nil {
                                Capsule().fill(DroverColor.accentTint)
                            }
                        }
                        .overlay {
                            Capsule().strokeBorder(filterState.project == nil ? DroverColor.accent : DroverColor.line, lineWidth: filterState.project == nil ? 1.5 : 1)
                        }
                }
                .buttonStyle(.plain)
                .accessibilityIdentifier("project-chip-all")

                ForEach(store.overview.projects) { proj in
                    let isSelected = filterState.project == proj.name
                    Button {
                        withAnimation(.easeInOut(duration: 0.2)) {
                            if filterState.project == proj.name {
                                filterState.project = nil
                            } else {
                                filterState.project = proj.name
                            }
                            filterState.save(to: defaults)
                        }
                    } label: {
                        HStack(spacing: 5) {
                            Text(proj.name)
                                .font(.system(.caption, design: .default, weight: isSelected ? .medium : .regular))
                                .foregroundStyle(isSelected ? DroverColor.accentHi : DroverColor.text)
                                .lineLimit(1)
                            Text("\(proj.activeCount)")
                                .droverText(.marker)
                                .foregroundStyle(isSelected ? AnyShapeStyle(DroverColor.accentHi) : AnyShapeStyle(DroverColor.faint))
                        }
                        .padding(.horizontal, 9)
                        .padding(.vertical, 5)
                        .background {
                            if isSelected {
                                Capsule().fill(DroverColor.accentTint)
                            }
                        }
                        .overlay {
                            Capsule().strokeBorder(isSelected ? DroverColor.accent : DroverColor.line, lineWidth: isSelected ? 1.5 : 1)
                        }
                    }
                    .buttonStyle(.plain)
                    .accessibilityIdentifier("project-chip-\(proj.name)")
                    .accessibilityLabel("\(proj.name), \(proj.activeCount) active\(isSelected ? ", selected" : "")")
                }
            }
        }
        .scrollClipDisabled()
    }

    private var filterBanner: some View {
        HStack(spacing: 8) {
            Image(systemName: "line.3.horizontal.decrease.circle.fill")
                .font(.system(size: 13, weight: .medium))
                .foregroundStyle(DroverColor.accentHi)

            Text(filterDescriptionText)
                .font(.system(.caption, design: .monospaced))
                .foregroundStyle(DroverColor.text)
                .lineLimit(1)
                .truncationMode(.middle)

            Text("(\(runningSessions.count) running)")
                .droverText(.marker)
                .foregroundStyle(DroverColor.muted)

            Spacer(minLength: 8)

            Button("Clear") {
                withAnimation(.easeInOut(duration: 0.2)) {
                    filterState.clear()
                    filterState.save(to: defaults)
                }
            }
            .font(.system(.caption2, design: .default, weight: .semibold))
            .foregroundStyle(DroverColor.accentHi)
            .padding(.horizontal, 8)
            .padding(.vertical, 4)
            .background(DroverColor.bg, in: Capsule())
            .overlay {
                Capsule().strokeBorder(DroverColor.accent, lineWidth: 1)
            }
            .accessibilityIdentifier("clear-filters-button")
            .accessibilityLabel("Clear active filters")
        }
        .padding(.horizontal, 10)
        .padding(.vertical, 6)
        .background(DroverColor.accentTint, in: RoundedRectangle(cornerRadius: 8, style: .continuous))
        .overlay {
            RoundedRectangle(cornerRadius: 8, style: .continuous)
                .strokeBorder(DroverColor.accent.opacity(0.4), lineWidth: 1)
        }
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("active-filters-banner")
    }

    private var filterDescriptionText: String {
        var parts: [String] = []
        if let hostID = filterState.hostID {
            let title = store.snapshot?.hosts.first { $0.id == hostID }?.title ?? hostID
            parts.append(title)
        }
        if let project = filterState.project {
            parts.append(project)
        }
        return parts.joined(separator: " · ")
    }

    private var summary: FleetSummaryPresentation {
        FleetSummaryPresentation(
            snapshot: store.snapshot,
            isReachable: store.isReachable,
            error: store.lastError,
            isTailscaleTransportFailure: store.isTailscaleTransportFailure
        )
    }

    /// The filtered live list, in one piece: needs-you first, then working, each
    /// stabilized by hysteresis.
    private var runningSessions: [SessionSummary] {
        if let ids = notificationSessionIDs {
            return store.snapshot?.sessions.filter { ids.contains($0.id) } ?? []
        }
        return filterState.filter(store.working)
    }

    private var resultReceipts: ResultReadReceipts {
        ResultReadReceipts(hub: client.config.baseURL.absoluteString, defaults: defaults)
    }

    private var unreadResults: [SessionSummary] {
        _ = resultReceiptRevision
        let sessions = resultReceipts.unread(in: store.snapshot?.sessions ?? [])
        if let ids = notificationSessionIDs { return sessions.filter { ids.contains($0.id) } }
        return filterState.filter(sessions)
    }

    private func updateResultReceipts() {
        if let sessions = store.snapshot?.sessions { resultReceipts.bootstrap(sessions) }
        resultReceiptRevision += 1
        guard !refreshingResultEvidence, scenePhase == .active else { return }
        let candidates = resultReceipts.evidenceCandidates(
            in: store.snapshot?.sessions ?? [], after: lastResultEvidenceCandidateID)
        guard !candidates.isEmpty else { return }
        refreshingResultEvidence = true
        Task { @MainActor in
            defer { refreshingResultEvidence = false }
            // Four bounded tail reads per refresh; stable revisions persist.
            for session in candidates {
                guard !Task.isCancelled, scenePhase == .active else { return }
                lastResultEvidenceCandidateID = session.id
                do {
                    let page = try await client.messagePage(sessionID: session.id, request: .newest(limit: 100))
                    guard !page.hasNewer, page.decodeIssues.isEmpty else { continue }
                    // A long lifecycle tail may put the actual result on an
                    // older page. Never cache a truncated tail as "no result".
                    var messages = page.messages
                    var older = page.hasOlder
                    var before = page.pageMinSeq
                    for _ in 0..<2 where older && ResultReadReceipts.completedResponse(in: messages) == nil {
                        guard let seq = before else { break }
                        let previous = try await client.messagePage(sessionID: session.id, request: .older(beforeSeq: seq, limit: 100))
                        guard previous.decodeIssues.isEmpty else { break }
                        messages = previous.messages + messages
                        older = previous.hasOlder
                        before = previous.pageMinSeq
                    }
                    guard !older || ResultReadReceipts.completedResponse(in: messages) != nil else { continue }
                    resultReceipts.recordResponseEvidence(session, messages: messages)
                    resultReceiptRevision += 1
                } catch { /* A failed tail read never marks a result read. */ }
            }
        }
    }

    private var sessionContentState: HomeSessionContentState {
        HomeSessionContentState.select(
            hasLoadedOnce: store.hasLoadedOnce,
            isReachable: store.isReachable,
            hasRunningSessions: !runningSessions.isEmpty,
            hasActionRequiredSessions: !store.needsYou.isEmpty || !unreadResults.isEmpty,
            hasError: store.lastError != nil,
            isFiltered: filterState.isFiltered
        )
    }

    /// How far behind the snapshot every card below is drawn from.
    ///
    /// Recomputed on each render, which is what keeps the age honest: a failed
    /// poll still mutates `refreshAttempts` and `lastRefreshOutcome`, so an
    /// unreachable hub re-renders this screen every five seconds and the cards'
    /// ages climb even though no snapshot lands.
    private var freshness: SnapshotFreshness {
        store.freshness()
    }

    private var isEffectiveDemoMode: Bool {
        isDemoMode || client.config.baseURL.host == DemoHubData.syntheticHost
    }

    // MARK: - Pieces

    private var chromeRow: some View {
        ScreenHeader(
            title: "Home",
            eyebrow: isEffectiveDemoMode ? "Demo" : nil,
            subtitle: "Fleet health and running work"
        ) {
            Button {
                appearance.toggle(displaying: colorScheme)
            } label: {
                Image(systemName: DroverAppearance.symbolName(displaying: colorScheme))
                    .frame(width: 44, height: 44)
            }
            .accessibilityLabel(DroverAppearance.accessibilityLabel(displaying: colorScheme))
            .accessibilityIdentifier("theme-toggle")
        }
    }

    private func actionFailedRow(_ message: String) -> some View {
        HStack(spacing: 8) {
            Image(systemName: "exclamationmark.circle")
                .font(.system(size: 12, weight: .medium))
            Text(message)
                .lineLimit(2)
        }
        .droverText(.subtitle)
        .foregroundStyle(DroverColor.accentHi)
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding(.horizontal, 12)
        .padding(.vertical, 9)
        .background(DroverColor.accentTint, in: RoundedRectangle(cornerRadius: 10, style: .continuous))
        .accessibilityIdentifier("action-failed")
    }

    private var actionBar: some View {
        NewSessionBar { showLaunch = true }
    }

    @Environment(\.colorScheme) private var colorScheme

    private func row(for session: SessionSummary) -> some View {
        NavigationLink {
            Group {
                if session.isStructured {
                    ChatView(
                        client: isEffectiveDemoMode ? nil : client,
                        sessionID: session.id,
                        harness: session.harness,
                        recap: session.recap ?? session.preview,
                        recapSourceSeq: session.recapSourceSeq,
                        recoveryStore: recoveryStore,
                        recoveryWriteGate: recoveryWriteGate,
                        recoveryGeneration: recoveryGeneration,
                        chatModelFactory: chatModelFactory,
                        onSessionEnded: { id, ended in store.markSessionEnded(id, ended: ended) },
                        isDemoMode: isEffectiveDemoMode,
                        resultReceiptDefaults: defaults
                    )
                } else {
                    TerminalScreen(client: client, sessionID: session.id, harness: session.harness)
                }
            }
            .toolbar(.hidden, for: .tabBar)
            // Opening the session is what clears it from the badge. Marked
            // here rather than inside the destination screens because this is
            // the only place that holds the snapshot the count is derived
            // from, and it keeps both screens ignorant of badges entirely.
            .task { await markRead(session) }
            .onDisappear { Task { await markRead(session) } }
        } label: {
            SessionRow(
                session: session,
                hostTitle: hostTitle(for: session),
                freshness: freshness
            )
        }
        .buttonStyle(.plain)
        .accessibilityIdentifier(session.id)
        .contextMenu {
            Button {
                Task { await continueSession(session) }
            } label: {
                Label("Continue session", systemImage: "arrow.triangle.branch")
            }
            .disabled(!crossHarnessTargets(for: session).contains(session.harness))
            // Cross-harness targets from the session's host (via the polled
            // snapshot): structured launchers only — a PTY-only target would
            // execute the typed-in handoff seed as commands.
            ForEach(crossHarnessTargets(for: session), id: \.self) { harness in
                let presentation = HarnessPresentation(harness)
                Button {
                    Task { await continueSession(session, targetHarness: harness) }
                } label: {
                    Label("Continue with \(presentation.name)", systemImage: presentation.symbolName)
                }
            }
        }
    }

    /// Marked on open and again on leaving: the session may only start asking
    /// for something while the user is already reading it, and that should
    /// not leave a badge behind them.
    /// Push a route only after `MainTabView` has handed it to this Home stack.
    /// A session route survives until a matching snapshot arrives, which keeps
    /// cold-launch notification taps reliable without ever mutating navigation
    /// during the tab-selection transaction.
    private func openNotificationRoute() {
        guard let route = notificationRoute else { return }
        switch route {
        case .summary(let ids):
            guard let snapshot = store.snapshot else { return }
            let active = Set(snapshot.sessions.map(\.id))
            let matching = Set(ids).intersection(active)
            guard !matching.isEmpty else {
                notificationSessionIDs = nil
                notificationRouteNotice = "Those notification sessions are no longer active. Showing current sessions."
                notificationRoute = nil
                return
            }
            notificationRouteNotice = nil
            notificationSessionIDs = matching
            launchedSession = nil
            notificationRoute = nil
        case .session(let id):
            guard let snapshot = store.snapshot else { return }
            guard let session = snapshot.sessions.first(where: { $0.id == id }) else {
                notificationSessionIDs = nil
                notificationRouteNotice = "That notification is no longer active. Showing current sessions."
                notificationRoute = nil
                return
            }
            notificationRouteNotice = nil
            notificationSessionIDs = nil
            notificationRoute = nil
            launchedSession = LaunchedSession(
                id: session.id,
                isStructured: session.isStructured,
                harness: session.harness
            )
        }
    }

    private func markRead(_ session: SessionSummary) async {
        guard let snapshot = store.snapshot else { return }
        await AttentionWatcher(notifier: notifier, seenStore: defaults).markRead(session.id, in: snapshot)
    }

    private func hostTitle(for session: SessionSummary) -> String {
        store.snapshot?.hosts.first { $0.id == session.hostID }?.title ?? session.hostDisplayName ?? session.hostID
    }

    /// Harnesses the session's host advertises a structured launch for. The
    /// handoff seed becomes their first turn; a PTY-only target would type it
    /// into a terminal as commands, so those are left out.
    private func crossHarnessTargets(for session: SessionSummary) -> [String] {
        let offers = store.snapshot?.hosts
            .first { $0.id == session.hostID }?
            .launchableOffers ?? []
        return offers.filter { $0.launchMode == .structured }.map(\.name)
    }

    /// Server-side handoff: continues this session's context in a fresh one
    /// (structured chat for structured-capable targets, seeded PTY for
    /// shell), then navigates into whichever the server created. Works on
    /// finished sessions too — the real "resume a dead session" path.
    /// `targetHarness` picks the new session's harness (nil keeps the
    /// source's). Failures surface through the store's `lastError`, rendered
    /// as the inline action-failed row above the list (while connected — the
    /// fleet line takes over if the hub itself goes offline).
    private func continueSession(_ session: SessionSummary, targetHarness: String? = nil) async {
        guard let continued = await store.continueSession(session.id, targetHarness: targetHarness) else {
            return
        }
        let harness = targetHarness ?? session.harness
        launchedSession = LaunchedSession(id: continued.sessionID,
                                          isStructured: continued.isStructured,
                                          harness: harness)
    }

    private func syncWidgetSnapshot() {
        guard let snapshot = store.snapshot else { return }
        let widgetSnapshot = WidgetFleetSnapshot.build(
            snapshot: snapshot,
            accounts: cockpitStore.providerAccounts
        )
        try? WidgetSnapshotStore.writeSnapshot(widgetSnapshot)
        WidgetCenter.shared.reloadAllTimelines()
    }
}

private struct HomeEmptyState: View {
    let availableContentHeight: CGFloat
    let isHomeSelected: Bool
    @Environment(\.dynamicTypeSize) private var dynamicTypeSize

    private var artworkMaximumHeight: CGFloat {
        if dynamicTypeSize.isAccessibilitySize {
            // The fixed dock grows at Accessibility sizes. Keep the artwork
            // compact enough that the caption arrives above that control;
            // the surrounding ScrollView still handles any further growth.
            return 110
        }
        // Preserve the responsive allocation rather than scaling beyond the
        // layout frame: regular Home now gives the hero 15% more room.
        return min(299, max(134, availableContentHeight * 0.644))
    }

    var body: some View {
        VStack(spacing: DroverSpace.x3) {
            IdleBannerArtwork(
                maximumHeight: artworkMaximumHeight,
                isHomeSelected: isHomeSelected
            )

            Text("Nothing running.")
                .droverText(.subtitle)
                .foregroundStyle(DroverTheme.textSecondary)
                .accessibilityIdentifier("home-empty-state-caption")
        }
        .frame(maxWidth: .infinity)
        // At accessibility sizes, allow the complete group to take its
        // intrinsic height and scroll with the fleet header. On a compact or
        // regular layout this frame centers the group in the true Home content
        // region, not beneath the floating dock or against the whole screen.
        .frame(
            minHeight: dynamicTypeSize.isAccessibilitySize ? nil : availableContentHeight,
            alignment: .center
        )
    }
}

/// Keep the original illustration stationary while small source-aligned raster
/// layers reproduce the approved terminal stream and localized wink. Reduce
/// Motion, offscreen, inactive, and non-Home states render the exact static asset.
private struct IdleBannerArtwork: View {
    let maximumHeight: CGFloat
    let isHomeSelected: Bool
    @Environment(\.accessibilityReduceMotion) private var reduceMotion
    @Environment(\.scenePhase) private var scenePhase
    @State private var isVisible = false
    @State private var frozenPhase: TimeInterval = 0
    @State private var playbackStarted: Date?

    private var motionEnabled: Bool {
        isHomeSelected && isVisible && scenePhase == .active && !reduceMotion
    }

    var body: some View {
        ZStack {
            Image(decorative: "DroverHero")
                .resizable()
                .aspectRatio(contentMode: .fit)
                // Preserve one stable inspection handle for UI tests without
                // exposing this decorative image to VoiceOver.
                .accessibilityIdentifier("home-empty-state-artwork")
                .accessibilityHidden(true)

            // This is deliberately a compact raster-layer compositor, not a
            // video or a Rive export. Every patch is source-aligned to the
            // canonical illustration, which remains untouched beneath it.
            // When motion is disabled, no patch is drawn at all.
            if motionEnabled {
                TimelineView(.animation(minimumInterval: 1.0 / 30.0)) { context in
                    NativeHeroAnimatedLayers(phase: playbackPhase(at: context.date))
                }
            }
        }
        .aspectRatio(1, contentMode: .fit)
        .frame(maxWidth: 300, maxHeight: maximumHeight)
        .allowsHitTesting(false)
        // The base art is hidden above, but the optional TimelineView is a
        // sibling. Hide the compositor as one decorative unit so animated
        // patches cannot become an accessibility element on older runtimes.
        .accessibilityHidden(true)
        .onAppear {
            isVisible = true
            updatePlayback(motionEnabled)
        }
        .onScrollVisibilityChange(threshold: 0.01) { isVisible = $0 }
        .onChange(of: motionEnabled) { _, enabled in
            updatePlayback(enabled)
        }
        .onDisappear {
            updatePlayback(false)
            isVisible = false
        }
    }

    private func updatePlayback(_ enabled: Bool, at date: Date = .now) {
        if enabled {
            guard playbackStarted == nil else { return }
            playbackStarted = date
        } else if let started = playbackStarted {
            frozenPhase = (frozenPhase + date.timeIntervalSince(started))
                .truncatingRemainder(dividingBy: NativeHeroTimeline.loopDuration)
            playbackStarted = nil
        }
    }

    private func playbackPhase(at date: Date) -> TimeInterval {
        guard let started = playbackStarted else { return frozenPhase }
        return (frozenPhase + date.timeIntervalSince(started))
            .truncatingRemainder(dividingBy: NativeHeroTimeline.loopDuration)
    }
}

/// Six source-pixel reveal steps per CRT and an opaque near-eye pose swap.
/// All coordinates are canonical 1254 px artwork coordinates from approved V5.
private struct NativeHeroAnimatedLayers: View {
    let phase: TimeInterval

    var body: some View {
        GeometryReader { geometry in
            let side = min(geometry.size.width, geometry.size.height)
            let frame = NativeHeroTimeline.frame(for: phase)
            ZStack {
                NativeHeroPatch(asset: "NativeHeroStreamRearEmpty", size: .init(width: 105, height: 77), center: .init(x: 736.5, y: 875.5))
                NativeHeroPatch(asset: NativeHeroTimeline.asset(screen: .rear, stage: NativeHeroTimeline.stage(for: frame, screen: .rear)), size: .init(width: 105, height: 77), center: .init(x: 736.5, y: 875.5))
                NativeHeroPatch(asset: "NativeHeroStreamFrontEmpty", size: .init(width: 128, height: 90), center: .init(x: 788, y: 1026))
                NativeHeroPatch(asset: NativeHeroTimeline.asset(screen: .front, stage: NativeHeroTimeline.stage(for: frame, screen: .front)), size: .init(width: 128, height: 90), center: .init(x: 788, y: 1026))
                NativeHeroPatch(asset: "NativeHeroStreamRightEmpty", size: .init(width: 112, height: 92), center: .init(x: 1021, y: 931))
                NativeHeroPatch(asset: NativeHeroTimeline.asset(screen: .right, stage: NativeHeroTimeline.stage(for: frame, screen: .right)), size: .init(width: 112, height: 92), center: .init(x: 1021, y: 931))

                switch NativeHeroTimeline.wink(for: frame) {
                case .half:
                    NativeHeroPatch(asset: "NativeHeroWinkHalf", size: .init(width: 70, height: 55), center: .init(x: 410, y: 227.5))
                case .closed:
                    NativeHeroPatch(asset: "NativeHeroWinkClosed", size: .init(width: 70, height: 55), center: .init(x: 410, y: 227.5))
                case .open:
                    EmptyView()
                }
            }
            .frame(width: side, height: side)
            .position(x: geometry.size.width / 2, y: geometry.size.height / 2)
        }
        .allowsHitTesting(false)
        .accessibilityHidden(true)
    }
}

private struct NativeHeroPatch: View {
    let asset: String?
    let size: CGSize
    let center: CGPoint

    var body: some View {
        if let asset {
            GeometryReader { geometry in
                let side = min(geometry.size.width, geometry.size.height)
                Image(decorative: asset)
                    .resizable()
                    .interpolation(.high)
                    .frame(
                        width: size.width / NativeHeroTimeline.canvasSide * side,
                        height: size.height / NativeHeroTimeline.canvasSide * side
                    )
                    .position(
                        x: center.x / NativeHeroTimeline.canvasSide * side,
                        y: center.y / NativeHeroTimeline.canvasSide * side
                    )
            }
        }
    }
}

private enum NativeHeroTimeline {
    static let canvasSide = 1254.0
    static let loopDuration = 6.0

    enum Screen: String { case rear, front, right }
    enum Wink { case open, half, closed }

    static func frame(for phase: TimeInterval) -> Int {
        min(359, max(0, Int((phase * 60).rounded(.down))))
    }

    static func stage(for frame: Int, screen: Screen) -> Int {
        let timing: (start: Int, clear: Int, restart: Int) = switch screen {
        case .rear: (16, 180, 196)
        case .front: (28, 188, 208)
        case .right: (40, 196, 220)
        }
        if frame < timing.start || (frame >= timing.clear && frame < timing.restart) { return 0 }
        let streamStart = frame < timing.clear ? timing.start : timing.restart
        return min(6, (frame - streamStart) / 10 + 1)
    }

    static func asset(screen: Screen, stage: Int) -> String? {
        guard stage > 0 else { return nil }
        let name = switch screen {
        case .rear: "Rear"
        case .front: "Front"
        case .right: "Right"
        }
        return "NativeHeroStream\(name)S\(stage)"
    }

    static func wink(for frame: Int) -> Wink {
        switch frame {
        case 97...99, 111...113, 247...249, 261...263: .half
        case 100...110, 250...260: .closed
        default: .open
        }
    }
}

/// Result of a successful `LaunchView` launch, carried through
/// `.navigationDestination(item:)` so `SessionsView` can push straight into
/// the new session once the sheet dismisses.
private struct LaunchedSession: Identifiable, Hashable {
    let id: String
    let isStructured: Bool
    let harness: String
}
