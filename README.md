# Drover

<p align="center">
  <img src="docs/assets/drover-hero.png" alt="Drover watching over a fleet of coding-agent terminals" width="480">
</p>

> Your coding agents change. Your work carries on.

## What Drover is

Drover is a local-first execution and continuity layer for coding agents. Its
host daemon owns live sessions on supported harnesses on machines you control.
The central runtime retains durable operational state and session history so a
later session can reconnect with native resume where an adapter supports it, or
start with bounded context on another host or harness. Claude Code, Codex,
Antigravity (agy) and DeepSeek Harness are drive-capable adapters; OpenClaw and
Hermes activity can be collected as context but does not become launch support.
The iOS app is an optional private-network control surface for inspection,
turns and Claude Code approvals.

Drover is self-hosted software for one trusted operator. The supported network
boundary is localhost, a private LAN, or a private Tailscale network.
It does not require a Drover cloud service.

## Screenshots

<p align="center">
  <img src="site/src/assets/screenshots/ios-fleet.png" alt="Synthetic iOS demo showing active sessions and items that need attention" width="200">
  <img src="site/src/assets/screenshots/ios-launch.png" alt="Synthetic iOS demo session with a simulated reply and feedback control" width="200">
  <img src="site/src/assets/screenshots/ios-cockpit.png" alt="Synthetic iOS demo with a Claude Code approval request" width="200">
  <img src="site/src/assets/screenshots/ios-analytics.png" alt="Synthetic iOS demo analytics view" width="200">
</p>

Native iOS simulator captures from December 4, 2026 (UTC), using the built-in
synthetic demo. They show session state, a simulated reply, a Claude Code
approval and observed analytics. They are UI illustrations, not live fleet
metrics, production AI results, outcome acceptance evidence or App Store
distribution evidence. The illustrated source is
`149b738605d3046d104f6996b637f63c36833aec`; see the [capture provenance](site/src/assets/screenshots/README.md).

## Durable execution and continuity

Drover keeps the execution boundary local to each host and the durable record
in a self-hosted control store. Native resume is adapter-specific. A
cross-harness handoff starts a new session with a bounded brief and recall, not
a live process migration, universal adapter parity or automatic recovery of
every effect. Success still means an intended result was independently
verified, not that a session ended, a ticket closed or tokens were consumed.

Today Drover provides host-local execution, capability-based adapters, durable
state and bounded work coordination. Configured native-owner `local_file`
canaries have a separate verification and acknowledgement path. For an exact,
opt-in GitHub delivery mapping, a provider-verified close can separately wake a
native owner, which re-reads current facts before recording its receipt and
ACK. An integration owner still reviews and publishes GitHub work; neither
receipt nor close is merge or deployment authority. OpenClaw collection is not
a launch adapter; Grokbot orchestration and a managed cloud service are not
established integrations.

Read [Outcome delivery: current boundaries and acceptance](docs/outcome-delivery.md)
for what is implemented, what an owner must verify, and what remains a target.

## How it works

```mermaid
flowchart LR
  controls[Controls<br/>iOS, web, CLI, API and MCP clients]
  runtime[Drover API and session runtime<br/>authenticated routing]
  state[(Owned durable state<br/>PostgreSQL sessions, events and outbox)]
  hosts[Host daemons<br/>process, terminal and file ownership]
  harnesses[Supported harnesses and providers<br/>Claude Code, Codex, Antigravity, DeepSeek Harness]
  optional[Optional external integrations<br/>DuckLake analytics, OTLP, AgentWeave and Tempo]

  controls --> runtime
  runtime <--> state
  runtime --> hosts
  hosts --> harnesses
  runtime -. selected or configured only .-> optional
```

- **Controls** use the iOS app, web cockpit, CLI, HTTP API or MCP surface to
  request authenticated operations and read bounded context.
- **Drover's runtime and state** route work and retain self-contained durable
  operational records. PostgreSQL owns session state and the durable outbox.
- **Hosts execute.** Each `drover-harnessd` owns the agent process, terminal
  and filesystem access on its own machine. Harness adapters expose only their
  declared capabilities.
- **External integrations are optional.** DuckLake can be selected for
  analytics. OTLP, AgentWeave and Tempo are diagnostic integrations, not core
  state or prerequisites.
- **Continuity has boundaries.** Native resume is adapter-specific. A
  cross-host or cross-harness handoff starts a new session with bounded context;
  it does not migrate a live process or guarantee identical adapter behavior.
- The **work coordinator and event-driven continuity** runs autonomous
  coding and verification tasks through a single, bounded coordinator:
  - For configured `local_file` native-owner canary goals, work advances across
    strict boundaries: automatic work (`run_role="work"`) in an isolated
    worktree requests deferred completion; after terminal completion, internal
    reconciliation launches a separate verification run (`run_role="verify"`) in
    a fresh isolated worktree checked out from the parent's committed HEAD; upon
    successful terminal verification, the item closes and the hub-native owner
    (`drover:owner/<goal>`) leases, consumes, and acknowledges the delivery wake.
  - For real GitHub-backed workloads, automatic queue admission and execution
    links dispatch workers commit-only in isolated worktrees. An exact opt-in
    delivery mapping can wake the native owner for a separately revalidated
    receipt and ACK after a provider-verified close. The integration owner
    separately reviews and publishes PRs; no queue receipt or close merges or
    deploys work, and this limited path is not a general automation guarantee.
- The **MCP surface** exposes bounded context to coding agents as `drover_*` tools.

See [Architecture](docs/architecture.md) for the component boundaries and
[Context Store](docs/context-store.md) for the data model. Operators should
read [Normal private server update](docs/operations/private-server-update.md),
[PostgreSQL control store](docs/postgresql-control-store.md), and the
[lake operations runbooks](docs/operations/lake-serving.md).

## Quickstart

Requires macOS or Linux with Python 3.11+.

Choose one explicit central control-store mode:

```bash
# Existing PostgreSQL you operate (backwards compatible when the DSN is set)
export DROVER_CONTROL_DSN='postgresql://USER:PASSWORD@HOST/DATABASE'
curl -fsSL https://raw.githubusercontent.com/arniesaha/drover/main/install.sh | bash -s -- --control-store existing

# Fresh trusted central server: reuse Docker/OrbStack's already-running Docker CLI
curl -fsSL https://raw.githubusercontent.com/arniesaha/drover/main/install.sh | bash -s -- --control-store managed
```

Existing mode validates connectivity and readiness without creating a database. Managed mode creates or reuses only a labeled Drover PostgreSQL 17 container, bound to `127.0.0.1:54329`, with a named Drover-owned volume. Drover never installs Docker, OrbStack, Podman, or another runtime; an unavailable CLI/daemon stops with guidance. The server and harnessd remain native processes.

The installer initializes the control store only after PostgreSQL is healthy, then starts the server and local harness host. It stores the DSN in `~/.drover/server.env` mode `0600`, never TOML or service arguments.

It also links `drover-server` into `~/.local/bin`, so it is on your PATH. When
that directory is not on your PATH, the installer says so and prints the line
to add.

Use `install.sh --dry-run` for an offline, non-mutating action preview. Before
committing a clean machine to an installation, use
`install.sh --verify-release` to download the selected release into a
disposable runtime, verify the published checksums, and confirm the
PostgreSQL-default installer contract without writing `~/.drover`.

Open the built-in web cockpit at `http://127.0.0.1:7080/ui` on the hub
machine and pair the browser with the one-time code printed by
`drover-server pair` (the same command shows a QR code for the iOS app). No
Xcode or phone is needed to start. To reach the hub from other devices, set
`[server] advertised_url` to a private LAN or Tailscale address first.

To look around before any host is connected, open
`http://127.0.0.1:7080/ui/?fixture` for a read-only preview with sample data.

Add another machine with the one-liner printed by
`drover-server pair-host --name <host>`.

## Recall and planned backups

`drover_recall_bundle` serves bounded hub context: keyword matches, summaries,
project briefs, and open loops. Its existing response envelope remains stable
and includes `sources: ["hub"]`.

Pond is deprecated and removed. Legacy `[archive]` config keys are accepted
and ignored with one warning per process; remove that section from your config.
Native history `archive source-inventory` and `archive source-eligibility`
commands remain available for private local audits.

DuckLake replaced Pond in the production analytical path in v0.6.2. The planned
R2 backup boundary is
DuckLake catalog+files generations plus a Postgres dump, with receipts and
verification. Isolated backup and restore rehearsal tooling is available; the
production off-site R2 workflow remains unimplemented. See [Backup
design](docs/backup.md).

Run the installer as `install.sh --dry-run` to preview its actions without
changing anything.

Continue with [Getting Started](docs/getting-started.md) for the source-build
path, verification, private Tailscale setup, and optional context ingestion.

## Context store

Raw agent events are durable facts. Central ingest atomically records each event,
its hot projection, and outbox intent in the control store. The lake exporter
then commits canonical facts and receipts to DuckLake's catalog-backed Parquet
storage. Mutable derived-memory jobs and projections live in PostgreSQL and
retain links to source sessions. Spans from an external OTLP producer remain
optional diagnostic input when the
[optional span integration](docs/optional-span-integration.md) is enabled.

The model and its compatibility boundary are documented in
[Context Store](docs/context-store.md). Historical telemetry may retain
`nexus.*` attributes; new public APIs, commands, and MCP tools use Drover.

## Supported networking and security

- Supported: localhost, a trusted private LAN, and a private Tailscale network.
- Not supported: Tailscale Funnel or any public-internet exposure.
- Authentication: individually issued device and host bearer credentials; the
  legacy shared token remains available for upgrades until explicitly disabled.
- Host credentials are bound to their issued host ID; bound hosts use the
  authenticated relay. This is not cryptographic machine identity.
- Not provided: multi-user isolation, RBAC, SSO, or a hosted control plane.

Read [Security](docs/security.md) before exposing a listener beyond localhost,
and [Multi-Host](docs/multi-host.md) before adding another machine.

## Build the iOS app

The iOS app ships from source. It requires Xcode 16+, iOS 18+, and XcodeGen.

```bash
brew install xcodegen
cd apps/drover
xcodegen generate
open Drover.xcodeproj
```

Select your Apple development team and run the `Drover` scheme on a simulator
or connected iPhone. See the [iOS build guide](apps/drover/README.md) for tests,
device signing, and server configuration.

## Documentation

- [Getting Started](docs/getting-started.md)
- [Outcome Delivery](docs/outcome-delivery.md)
- [Architecture](docs/architecture.md)
- [Harness Adapter Architecture](docs/harness-adapter-architecture.md)
- [ADR 0001: Harness Adapter Capability Registry](docs/adr/0001-harness-adapter-capability-registry.md)
- [Factory Observer Delegation Bridge](docs/factory-observer-bridge.md)
- [iOS app](apps/drover/README.md) and [TestFlight runbook](apps/drover/docs/internal-testflight-runbook.md)
- [Context Store](docs/context-store.md)
- [PostgreSQL Control Store](docs/postgresql-control-store.md)
- [Verified Event-Path and Automatic Flow Boundaries](docs/operations/verified-event-path-boundaries.md)
- [#924 Isolated Acceptance](docs/operations/continuity-924-isolated-acceptance.md)
- [Normal private server update](docs/operations/private-server-update.md)
- [Integrations](docs/integrations.md)
- [Multi-Host](docs/multi-host.md)
- [Security](docs/security.md)
- [GitHub Actions Runner](docs/github-actions-runner.md)
- [Agent Skills](skills/README.md)
- [Product and docs site source](site/README.md)

## Status and limitations

Drover is source-distributed software for technical users operating a trusted
personal fleet. The latest public release is listed on
[GitHub releases](https://github.com/arniesaha/drover/releases/latest); see the
[changelog](CHANGELOG.md) and the release page for upgrade notes and checksums. Verify a pinned public release with `install.sh --verify-release`; private validation artifacts are not public releases. Download [Drover for iOS](https://apps.apple.com/in/app/drover/id6814012759)
from the App Store or build it from source. To control your sessions, pair the
app with your self-hosted hub over a private network. Push notifications work when the
hub is configured with an APNs key (see the
[iOS guide](apps/drover/README.md#push-notifications)); otherwise the app falls
back to best-effort local notifications. Packaging, host-bound credential
enforcement, and broader context interchange standards remain future work.

See [open issues](https://github.com/arniesaha/drover/issues) for current bugs
and accepted user-visible work.

## License

Apache-2.0. See [LICENSE](LICENSE).
