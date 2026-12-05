import Foundation
import DroverKit
import SwiftUI

/// The root navigation dock of the application.
///
/// Presents the five first-class destinations.  The system tab bar becomes a
/// sidebar automatically on iPad, preserving the same information
/// architecture at every size class.
///
/// Hosts:
/// - Home (`SessionsView`)
/// - Inbox (`InboxView`)
/// - Analytics (`AnalyticsView`)
/// - Accounts (`ProviderAccountsView`)
/// - Settings (`SettingsView`)
struct MainTabView: View {
    let client: DroverClient
    let environment: AppEnvironment
    let notifier: Notifying
    let defaults: UserDefaults
    let chatModelFactory: ChatModelFactory?

    @State private var sessionStore: SessionStore
    @State private var cockpitStore: CockpitStore
    @State private var workStore: WorkAttentionStore
    @State private var inboxAttentionStore: InboxAttentionStore
    @State private var selectedTab: AppTab
    @State private var showGlobalLaunch = false
    @State private var pendingGlobalLaunch: GlobalSessionRoute?
    @State private var globalLaunchedSession: GlobalSessionRoute?
    @State private var inboxSession: InboxSessionRoute?
    /// Notification taps must select Home before they can push a detail in
    /// Home's stack.  Keeping that handoff here gives the tab root exclusive
    /// ownership of the transition rather than asking two independently
    /// updating views to change UIKit navigation state in one transaction.
    @State private var homeNotificationRoute: HomeNotificationRoute?
    @Environment(\.dynamicTypeSize) private var dynamicTypeSize
    @Environment(\.scenePhase) private var scenePhase

    init(
        client: DroverClient,
        environment: AppEnvironment,
        notifier: Notifying,
        defaults: UserDefaults = .standard,
        chatModelFactory: ChatModelFactory? = nil,
        initialTab: AppTab? = nil,
        sessionStore: SessionStore? = nil,
        cockpitStore: CockpitStore? = nil
    ) {
        self.client = client
        self.environment = environment
        self.notifier = notifier
        self.defaults = defaults
        self.chatModelFactory = chatModelFactory
        _sessionStore = State(initialValue: sessionStore ?? SessionStore(client: client))
        _cockpitStore = State(initialValue: cockpitStore ?? CockpitStore(client: client))
        _workStore = State(initialValue: WorkAttentionStore(service: client))
        _inboxAttentionStore = State(initialValue: InboxAttentionStore(client: client))
        _selectedTab = State(initialValue: initialTab ?? AppTab.load(from: defaults, default: .home))
    }

    private var providerSectionStatus: DataStatus {
        let responseStatus = cockpitStore.overview?.providerCapacity.status ?? .ok
        if cockpitStore.providerError != nil, responseStatus == .ok {
            return .unknown
        }
        return responseStatus
    }

    private var hostTitles: [String: String] {
        Dictionary(
            (sessionStore.snapshot?.hosts ?? []).map { ($0.id, $0.title) },
            uniquingKeysWith: { first, _ in first }
        )
    }

    @ViewBuilder
    private func tabLabel(for tab: AppTab) -> some View {
        if dynamicTypeSize.isAccessibilitySize {
            Image(systemName: tab.systemImage)
                .accessibilityLabel(tab.title)
        } else {
            Label(tab.title, systemImage: tab.systemImage)
        }
    }

    var body: some View {
        TabView(selection: $selectedTab) {
            NavigationStack {
                SessionsView(
                    client: client,
                    isDemoMode: environment.isDemoMode,
                    notifier: notifier,
                    recoveryStore: environment.chatRecoveryStore,
                    recoveryWriteGate: environment.chatRecoveryWriteGate,
                    recoveryGeneration: environment.chatRecoveryGeneration,
                    chatModelFactory: chatModelFactory,
                    defaults: defaults,
                    sessionStore: sessionStore,
                    cockpitStore: cockpitStore,
                    onOpenInbox: { selectedTab = .inbox },
                    notificationRoute: $homeNotificationRoute,
                    // Home owns the same action inside its navigation stack,
                    // so it naturally leaves with a pushed session detail.
                    showsNewSessionAction: true,
                    isHomeSelected: selectedTab == .home
                )
            }
            .tabItem { tabLabel(for: .home) }
            .tag(AppTab.home)
            .accessibilityLabel(AppTab.home.title)
            .accessibilityIdentifier(AppTab.home.accessibilityIdentifier)

            NavigationStack {
                LazyTabRoot(isSelected: selectedTab == .inbox) {
                    InboxView(
                        client: client,
                        sessionStore: sessionStore,
                        cockpitStore: cockpitStore,
                        workStore: workStore,
                        attentionStore: inboxAttentionStore,
                        onOpenSession: { sessionID in
                            guard let session = sessionStore.snapshot?.sessions.first(where: { $0.id == sessionID }) else {
                                return
                            }
                            inboxSession = InboxSessionRoute(session: session)
                        }
                    )
                }
            }
            // Keep Inbox aligned with the other four labels at accessibility
            // sizes.  A direct Label here left it as the only spoken tab
            // title while the rest intentionally compact to their symbols.
            .tabItem { tabLabel(for: .inbox) }
            .tag(AppTab.inbox)
            .accessibilityLabel(AppTab.inbox.title)
            .accessibilityIdentifier(AppTab.inbox.accessibilityIdentifier)

            NavigationStack {
                LazyTabRoot(isSelected: selectedTab == .analytics) {
                    AnalyticsView(store: cockpitStore)
                }
            }
            .tabItem { tabLabel(for: .analytics) }
            .tag(AppTab.analytics)
            .accessibilityLabel(AppTab.analytics.title)
            .accessibilityIdentifier(AppTab.analytics.accessibilityIdentifier)

            NavigationStack {
                LazyTabRoot(isSelected: selectedTab == .accounts) {
                    ProviderAccountsView(
                        accounts: cockpitStore.providerAccounts,
                        status: providerSectionStatus,
                        statusMessage: cockpitStore.providerError,
                        hostTitles: hostTitles,
                        onRefresh: {
                            await sessionStore.refresh()
                            if let snapshot = sessionStore.snapshot {
                                await cockpitStore.refresh(for: snapshot)
                            }
                        }
                    )
                }
            }
            .tabItem { tabLabel(for: .accounts) }
            .tag(AppTab.accounts)
            .accessibilityLabel(AppTab.accounts.title)
            .accessibilityIdentifier(AppTab.accounts.accessibilityIdentifier)

            NavigationStack {
                LazyTabRoot(isSelected: selectedTab == .settings) {
                    SettingsView(environment: environment, showsDismissButton: false)
                }
            }
            .tabItem { tabLabel(for: .settings) }
            .tag(AppTab.settings)
            .accessibilityLabel(AppTab.settings.title)
            .accessibilityIdentifier(AppTab.settings.accessibilityIdentifier)
        }
#if DEBUG
        .overlay(alignment: .topTrailing) {
            if let liveUpdateSessionID = ProcessInfo.processInfo.environment[
                "DROVER_UI_TEST_LIVE_UPDATE_SESSION_ID"
            ], sessionStore.snapshot?.sessions.contains(where: {
                $0.id == liveUpdateSessionID && $0.awaiting == "approval"
            }) == true {
                Text("1")
                    .accessibilityIdentifier("fixture-live-update-adopted")
                    .font(.caption2)
                    .foregroundStyle(.clear)
                    .allowsHitTesting(false)
            }
        }
#endif
        // iOS 18 renders this as the familiar tab bar on iPhone and promotes
        // the same ordered destinations to a persistent sidebar on iPad.
        .tabViewStyle(.sidebarAdaptable)
        // This remains available from every destination on compact layouts,
        // rather than being embedded in (and duplicated by) the Home feed.
        .safeAreaInset(edge: .bottom, alignment: .trailing, spacing: 0) {
            if selectedTab != .home {
                NewSessionBar { showGlobalLaunch = true }
                    .padding(.trailing, DroverSpace.x4)
                    // TabView's compact tab bar occupies the lower safe area.
                    // Keep the global action above it so every destination stays
                    // visually and physically reachable (including at large text).
                    .padding(.bottom, DroverSpace.x12 + DroverSpace.x4)
                    .padding(.vertical, DroverSpace.x2)
            }
        }
        .sheet(isPresented: $showGlobalLaunch, onDismiss: {
            // LaunchView dismisses its own sheet after invoking its callback.
            // Wait for that dismissal before presenting the new session so a
            // global launch follows the same launch -> session contract as Home.
            globalLaunchedSession = pendingGlobalLaunch
            pendingGlobalLaunch = nil
        }) {
            NavigationStack {
                LaunchView(
                    client: client,
                    snapshot: sessionStore.snapshot,
                    providerAccounts: cockpitStore.providerAccounts,
                    catalogStore: HarnessModelCatalogStore(defaults: defaults)
                ) { sessionID, isStructured, harness in
                    pendingGlobalLaunch = GlobalSessionRoute(
                        id: sessionID,
                        isStructured: isStructured,
                        harness: harness
                    )
                    // Return to Home once the session detail is dismissed;
                    // launching remains global rather than an Inbox workflow.
                    selectedTab = .home
                }
                .navigationTitle("New Session")
            }
            .presentationDetents([.large])
            .presentationCornerRadius(DroverRadius.sheet)
        }
        .sheet(item: $globalLaunchedSession) { route in
            NavigationStack {
                Group {
                    if route.isStructured {
                        ChatView(
                            client: environment.isDemoMode ? nil : client,
                            sessionID: route.id,
                            harness: route.harness,
                            recoveryStore: environment.chatRecoveryStore,
                            recoveryWriteGate: environment.chatRecoveryWriteGate,
                            recoveryGeneration: environment.chatRecoveryGeneration,
                            chatModelFactory: chatModelFactory,
                            isDemoMode: environment.isDemoMode
                        )
                    } else {
                        TerminalScreen(client: client, sessionID: route.id, harness: route.harness)
                    }
                }
                .toolbar {
                    ToolbarItem(placement: .topBarLeading) {
                        Button("Home") { globalLaunchedSession = nil }
                    }
                }
            }
        }
        // A detail launched in Inbox is presented over that navigation stack.
        // Dismissing it therefore lands exactly back in Inbox, instead of
        // silently switching the user to Home.
        .sheet(item: $inboxSession) { route in
            NavigationStack {
                Group {
                    if route.isStructured {
                        ChatView(
                            client: environment.isDemoMode ? nil : client,
                            sessionID: route.id,
                            harness: route.harness,
                            recap: route.recap,
                            recapSourceSeq: route.recapSourceSeq,
                            recoveryStore: environment.chatRecoveryStore,
                            recoveryWriteGate: environment.chatRecoveryWriteGate,
                            recoveryGeneration: environment.chatRecoveryGeneration,
                            chatModelFactory: chatModelFactory,
                            isDemoMode: environment.isDemoMode
                        )
                    } else {
                        TerminalScreen(client: client, sessionID: route.id, harness: route.harness)
                    }
                }
                .toolbar {
                    ToolbarItem(placement: .topBarLeading) {
                        Button("Inbox") { inboxSession = nil }
                    }
                }
            }
        }
        .onChange(of: selectedTab) { _, newTab in
            newTab.save(to: defaults)
        }
        .task(id: notificationSessionRouteKey) {
            await deliverNotificationSessionRouteToHome()
        }
        .onChange(of: NotificationRoute.shared.pendingAttentionRef) { _, pending in
            if pending != nil {
                selectedTab = .inbox
                selectedTab.save(to: defaults)
            }
        }
        .onAppear {
            if NotificationRoute.shared.pendingAttentionRef != nil { selectedTab = .inbox }
        }
        // The first snapshot must bootstrap cockpit state here, rather than
        // relying solely on the snapshot-keyed task below.  A persisted
        // non-Home tab can otherwise never mount a child that observes the
        // initial snapshot transition, leaving Accounts and Analytics empty
        // until the user visits Home.
        .task(id: scenePhase) {
            guard scenePhase == .active else { return }
            await sessionStore.refresh()
            guard !Task.isCancelled, scenePhase == .active else { return }
            await startCockpitPolling(for: sessionStore.snapshot)
            guard !Task.isCancelled, scenePhase == .active else { return }
            sessionStore.startPolling()
        }
        .task(id: sessionStore.snapshot?.cockpitAPIVersion) {
            // This task is owned by the persistent tab root, not Home. A
            // previously selected non-Home tab must receive the same initial
            // cockpit refresh after a cold launch as a Home-first launch. A
            // snapshot can also land after backgrounding; that must update
            // capability state without reviving the stopped foreground poller.
            await reconcileCockpit(for: sessionStore.snapshot, isActive: scenePhase == .active)
        }
        .task(id: scenePhase) {
            guard scenePhase == .active else { return }
            while !Task.isCancelled {
                await workStore.refresh()
                if workStore.isReachable {
                    await WorkAttentionNotifications.evaluate(
                        workStore.items,
                        resolvedWorkspaceIDs: workStore.resolvedWorkspaceIDs,
                        notifier: notifier, defaults: defaults
                    )
                }
                guard let interval = workStore.pollIntervalSeconds else { return }
                do { try await Task.sleep(for: .seconds(interval)) }
                catch { return }
            }
        }
        // The tab root remains mounted when a non-Home destination is
        // persisted. Keep the shared session and cockpit lifecycles here so
        // backgrounding does not depend on `SessionsView` being selected.
        .onChange(of: scenePhase) { _, phase in
            guard phase != .active else { return }
            sessionStore.stopPolling()
            cockpitStore.stopForegroundPolling()
        }
    }

    /// A stable task identity lets a newer notification cancel an obsolete
    /// delayed handoff.  `NotificationRoute` intentionally permits just one
    /// of these values at a time.
    private var notificationSessionRouteKey: String? {
        if let id = NotificationRoute.shared.pendingSessionID { return "session:\(id)" }
        if let ids = NotificationRoute.shared.pendingSessionIDs {
            return "summary:\(ids.joined(separator: ","))"
        }
        return nil
    }

    /// Applies a newly fetched snapshot at the durable tab root.  This keeps
    /// the first cold-launch capability handoff independent of which tab is
    /// selected, while the snapshot-keyed task above still observes later
    /// capability changes.
    @MainActor
    private func startCockpitPolling(for snapshot: HarnessSnapshot?) async {
        await reconcileCockpit(for: snapshot, isActive: true)
    }

    @MainActor
    private func reconcileCockpit(for snapshot: HarnessSnapshot?, isActive: Bool) async {
        guard CockpitRootLifecycle.apply(
            snapshot: snapshot,
            isActive: isActive,
            cockpitStore: cockpitStore
        ) else { return }
        await inboxAttentionStore.refresh(isAvailable: cockpitStore.isInsightsAvailable)
    }

    /// UIKit is particularly sensitive to a navigation destination changing
    /// in the same SwiftUI transaction as a tab selection.  Make the tab
    /// selection first, then hand the destination to Home after the standard
    /// compact-tab transition has completed.  If the user changes tabs during
    /// that interval, select Home again and wait for that new transition too.
    @MainActor
    private func deliverNotificationSessionRouteToHome() async {
        guard let key = notificationSessionRouteKey else { return }
        selectedTab = .home

        do { try await Task.sleep(for: .milliseconds(400)) }
        catch { return }
        guard !Task.isCancelled, notificationSessionRouteKey == key else { return }

        if selectedTab != .home {
            selectedTab = .home
            do { try await Task.sleep(for: .milliseconds(400)) }
            catch { return }
            guard !Task.isCancelled, notificationSessionRouteKey == key else { return }
        }

        if let id = NotificationRoute.shared.consume() {
            homeNotificationRoute = .session(id)
        } else if let ids = NotificationRoute.shared.consumeSummary() {
            homeNotificationRoute = .summary(ids)
        }
    }
}

/// The tab root is the sole owner of foreground cockpit polling. Capability
/// may still be updated from a late snapshot while backgrounded, but only an
/// active scene is permitted to create a foreground polling task.
@MainActor
enum CockpitRootLifecycle {
    @discardableResult
    static func apply(
        snapshot: HarnessSnapshot?,
        isActive: Bool,
        cockpitStore: CockpitStore
    ) -> Bool {
        guard isActive, let snapshot else {
            cockpitStore.updateCapability(from: snapshot)
            return false
        }
        cockpitStore.startForegroundPolling(for: snapshot)
        return true
    }
}

/// A route becomes visible to `SessionsView` only after `MainTabView` has
/// finished selecting Home.  It keeps detail pushes in the one Home-owned
/// `NavigationStack` and out of tab-selection transactions.
enum HomeNotificationRoute: Equatable {
    case session(String)
    case summary([String])
}

private struct InboxSessionRoute: Identifiable {
    let id: String
    let isStructured: Bool
    let harness: String
    let recap: String?
    let recapSourceSeq: Int?

    init(session: SessionSummary) {
        id = session.id
        isStructured = session.isStructured
        harness = session.harness
        recap = session.recap ?? session.preview
        recapSourceSeq = session.recapSourceSeq
    }
}

private struct GlobalSessionRoute: Identifiable {
    let id: String
    let isStructured: Bool
    let harness: String
}

/// Defers constructing and loading a tab's view hierarchy until the tab is first visited,
/// preventing unneeded network requests, tasks, and accessibility snapshot overhead on launch.
private struct LazyTabRoot<Content: View>: View {
    let isSelected: Bool
    @ViewBuilder let content: () -> Content
    @State private var hasAppeared = false

    var body: some View {
        Group {
            if hasAppeared || isSelected {
                content()
                    .onAppear { hasAppeared = true }
            } else {
                Color.clear
            }
        }
    }
}
