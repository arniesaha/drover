# Drover

<p align="center">
  <img src="docs/assets/drover-hero.png" alt="Drover watching over a fleet of coding-agent terminals" width="480">
</p>

> Drive your coding-agent fleet from your pocket.

## What Drover is

Drover is a local-first cockpit and context store for a personal fleet of CLI
coding agents. It runs sessions on Claude Code, Codex, Antigravity (agy),
DeepSeek Harness, and compatible harnesses on machines you control, and ingests
activity from others, including OpenClaw and Hermes, as context. A native iOS
client lets you inspect sessions, answer prompts, send turns, hand work off,
and attach to a terminal.

Drover is self-hosted software for one trusted operator. The supported network
boundary is localhost, a private LAN, or a private Tailscale network.
It does not require a Drover cloud service.

## Screenshots

<p align="center">
  <img src="docs/assets/screenshots/2026-11-26/ios-home-idle-fixture.png" alt="Native Home idle state showing one synthetic Fixture Mac and no running work" width="200">
  <img src="docs/assets/screenshots/2026-11-26/ios-configuration-findings-fixture.png" alt="Configuration review with an explicitly labelled model-judgment fixture finding" width="200">
  <img src="docs/assets/screenshots/2026-11-26/ios-configuration-setup-fixture.png" alt="Optional configuration review setup distinguishing permissions from verified readiness" width="200">
</p>

Native iOS simulator captures from November 26, 2026 (UTC), using synthetic
fixtures. Home shows idle work; optional Configuration review separates model
suggestions from confirmed faults and permission from readiness. These are UI
illustrations, not live fleet metrics, production AI results, or outcome
acceptance evidence. The illustrated application source matches the reviewed
`7133442d` baseline; see [capture provenance](docs/assets/screenshots/2026-11-26/README.md).

## From sessions to outcomes

The product direction is a durable, self-hostable execution and orchestration
layer whose harnesses and clients can be replaced. Success means an intended
result was independently verified, not that a session ended, a ticket closed,
or tokens were consumed. This is a direction, not a claim that every harness
already delivers autonomous end-to-end outcomes.

Today Drover provides host-local execution, capability-based adapters, durable
context, and bounded work coordination. Configured native-owner `local_file`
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

![Drover command and context planes](docs/drover-architecture.png)

- The **command plane** connects the iOS app to `drover-server` and per-host
  `drover-harnessd` daemons for session control, structured chat, approvals,
  handoff, and terminal streaming.
- The **context plane V2** sends all central events through one ingest path.
  PostgreSQL owns operational state and the durable outbox; the fenced
  `LakeOutboxExporter` publishes canonical facts to DuckLake's PostgreSQL
  catalog and Parquet data files before acknowledging each batch.
- Verified reads run in disposable, memory-capped query children. Cockpit, MCP,
  iOS, recall, and summarizer paths fail closed if their serving proof, epoch,
  catalog snapshot, or PostgreSQL identity binding changes.
- DuckDB remains available as a compatibility control store and backs
  host-local harness spools. OpenTelemetry spans are optional diagnostic data,
  off by default.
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
- The **MCP surface** exposes that context to coding agents as `drover_*` tools.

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
[changelog](CHANGELOG.md) and the release page for upgrade notes and checksums. Verify a pinned public release with `install.sh --verify-release`; private validation artifacts are not public releases. The Python server and
native iOS client are
functional. The iOS app is built from source or distributed to testers through
the TestFlight production lane; it is not on the public App Store. Push notifications work when the
hub is configured with an APNs key (see the
[iOS guide](apps/drover/README.md#push-notifications)); otherwise the app falls
back to best-effort local notifications. Packaging, host-bound credential
enforcement, and broader context interchange standards remain future work.

See [open issues](https://github.com/arniesaha/drover/issues) for current bugs
and accepted user-visible work.

## License

Apache-2.0. See [LICENSE](LICENSE).
