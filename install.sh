#!/usr/bin/env bash
# Drover installer.
#
#   curl -fsSL https://raw.githubusercontent.com/arniesaha/drover/main/install.sh | bash
#   curl -fsSL … | bash -s -- --join 'drover://100.64.0.10:7080?v=1&code=H3TW-9KQ2'
#   bash install.sh --no-start --version v0.0.0  # automation: install only
#
# Targets bash 3.2, the version macOS ships: no associative arrays, no ${x^^},
# no mapfile. Every path is quoted, because a home or checkout containing a
# space is normal and unquoted paths fail there in ways that look like a bug
# in Drover rather than in this script.
set -euo pipefail

REPO="arniesaha/drover"
DROVER_HOME="${HOME}/.drover"
JOIN_URL="" EXPLICIT_URL="" ADOPT=0 DRY_RUN=0 VERIFY_RELEASE=0 NO_START=0 WANT_VERSION="" CONTROL_STORE_MODE=""

RED=$'\033[0;31m'; GREEN=$'\033[0;32m'; YELLOW=$'\033[1;33m'
CYAN=$'\033[0;36m'; NC=$'\033[0m'
info()    { printf '%s%s%s\n' "$CYAN" "$1" "$NC"; }
success() { printf '%s✓ %s%s\n' "$GREEN" "$1" "$NC"; }
warn()    { printf '%s⚠ %s%s\n' "$YELLOW" "$1" "$NC"; }
fail()    { printf '%s✗ %s%s\n' "$RED" "$1" "$NC" >&2; exit 1; }

validate_explicit_port() {
  [ -n "$EXPLICIT_URL" ] || return 0
  local address port port_value
  address="${EXPLICIT_URL#http://}"; address="${address#https://}"
  case "$address" in
    *:*)
      port="${address#*:}"
      # A TOML integer cannot preserve a leading-zero port, and a port outside
      # this range cannot name the listener that the config and unit advertise.
      case "$port" in
        ''|0|0[0-9]*|*[!0-9]*|??????*)
          fail "--url port must be an integer from 1 to 65535 (got: $port)" ;;
      esac
      port_value=$((10#$port))
      if [ "$port_value" -gt 65535 ]; then
        fail "--url port must be an integer from 1 to 65535 (got: $port)"
      fi
      ;;
  esac
}

while [ $# -gt 0 ]; do
  case "$1" in
    --join)    JOIN_URL="${2:-}"; shift 2 ;;
    --url)     EXPLICIT_URL="${2:-}"; shift 2 ;;
    --version) WANT_VERSION="${2:-}"; shift 2 ;;
    --control-store) CONTROL_STORE_MODE="${2:-}"; shift 2 ;;
    --adopt)   ADOPT=1; shift ;;
    --dry-run) DRY_RUN=1; shift ;;
    --verify-release) VERIFY_RELEASE=1; shift ;;
    --no-start) NO_START=1; shift ;;
    -h|--help)
      sed -n '2,10p' "$0" | sed 's/^# \{0,1\}//'
      exit 0 ;;
    *) fail "unknown flag: $1" ;;
  esac
done

[ "$NO_START" -eq 1 ] && [ -n "$JOIN_URL" ] \
  && fail "--no-start cannot be used with --join"
[ -n "$JOIN_URL" ] && [ -n "$CONTROL_STORE_MODE" ] && fail "--control-store cannot be used with --join"
[ "$VERIFY_RELEASE" -eq 1 ] && [ "$DRY_RUN" -eq 1 ] \
  && fail "--verify-release cannot be combined with --dry-run"
[ "$VERIFY_RELEASE" -eq 1 ] && [ -n "$JOIN_URL" ] \
  && fail "--verify-release cannot be used with --join"

# Port syntax needs no helper library. Check it before a piped installer would
# fetch or source helpers, so an invalid invocation is deterministic offline.
validate_explicit_port

OS="${DROVER_OS:-$(uname -s | tr '[:upper:]' '[:lower:]')}"
case "$OS" in
  darwin|linux) ;;
  *) fail "unsupported platform: $OS (macOS and Linux only)" ;;
esac

# When piped from curl there is no checkout on disk, so fetch the helpers.
# `BASH_SOURCE[0]` is unset for stdin on Bash 3.2; do not turn that into the
# current directory, which could make a piped install source unrelated files.
# When run from a checkout, prefer the local copies so the shell tests
# exercise exactly what is committed rather than what is published.
SELF_SOURCE="${BASH_SOURCE[0]:-}"
SELF_DIR=""
if [ -n "$SELF_SOURCE" ] && [ -f "$SELF_SOURCE" ]; then
  SELF_DIR="$(cd "$(dirname "$SELF_SOURCE")" && pwd)"
fi
if [ -n "$SELF_DIR" ] && [ -r "$SELF_DIR/scripts/lib/verify.sh" ]; then
  . "$SELF_DIR/scripts/lib/verify.sh"
  . "$SELF_DIR/scripts/lib/detect.sh"
  . "$SELF_DIR/scripts/lib/health.sh"
  . "$SELF_DIR/scripts/lib/managed_postgres.sh"
else
  LIB_TMP="$(mktemp -d)"
  trap 'rm -rf "$LIB_TMP"' EXIT
  for lib in verify detect health managed_postgres; do
    curl -fsSL "https://raw.githubusercontent.com/${REPO}/main/scripts/lib/${lib}.sh" \
      -o "$LIB_TMP/${lib}.sh" || fail "could not fetch scripts/lib/${lib}.sh"
    . "$LIB_TMP/${lib}.sh"
  done
fi

# --- refuse to clobber a hand-rolled install ---------------------------------
# Someone running this on a machine that already has a source-built Drover
# should get a clear refusal, not a surprise migration. --adopt is the
# explicit opt-in; it leaves ~/.drover state untouched either way.
check_existing_install() {
  local found=""
  if [ "$OS" = "darwin" ]; then
    local plist
    for plist in "$HOME/Library/LaunchAgents"/com.drover.*.plist; do
      [ -e "$plist" ] || continue
      grep -q "$DROVER_HOME/runtime" "$plist" 2>/dev/null && continue
      found="$plist"; break
    done
  else
    local unit
    for unit in "$HOME/.config/systemd/user"/drover-*.service; do
      [ -e "$unit" ] || continue
      grep -q "$DROVER_HOME/runtime" "$unit" 2>/dev/null && continue
      found="$unit"; break
    done
  fi
  [ -n "$found" ] || return 0
  if [ "$ADOPT" -eq 1 ]; then
    warn "adopting existing install: $found"
    return 0
  fi
  printf '%s✗ found an existing Drover service this installer did not create:%s\n' \
    "$RED" "$NC" >&2
  printf '    %s\n\n' "$found" >&2
  printf '  It points outside %s/runtime, so replacing it would be a surprise.\n' \
    "$DROVER_HOME" >&2
  printf '  Re-run with --adopt to migrate it. Your config, token, and database\n' >&2
  printf '  are preserved either way.\n' >&2
  exit 1
}

# --- join URL ----------------------------------------------------------------
# Parsed in the main shell for the same reason validate_explicit_url is: a
# `fail` inside a command substitution exits only the subshell, so a refusal
# would print and the install would carry on regardless.
HUB_ADDRESS="" JOIN_CODE=""
parse_join_url() {
  local url="$1" query pair host
  case "$url" in
    drover://*) ;;
    *) fail "join URL must start with drover:// (got: $url)" ;;
  esac
  url="${url#drover://}"
  HUB_ADDRESS="${url%%\?*}"
  [ -n "$HUB_ADDRESS" ] || fail "join URL has no host"
  case "$url" in
    *\?*) query="${url#*\?}" ;;
    *)    query="" ;;
  esac
  # bash 3.2 has no associative arrays, so walk the pairs.
  local IFS='&'
  for pair in $query; do
    case "$pair" in
      code=*) JOIN_CODE="${pair#code=}" ;;
    esac
  done
  unset IFS
  [ -n "$JOIN_CODE" ] || fail "join URL has no code parameter"
  host="${HUB_ADDRESS%%:*}"
  is_private_address "$host" \
    || fail "$host is not a private address; refusing to join a public hub"
}

# --- address -----------------------------------------------------------------
# Validated in the main shell, deliberately NOT inside resolve_address: that
# runs in a command substitution, where `fail` exits only the subshell. The
# refusal would print and the install would carry on with a public address.
validate_explicit_url() {
  [ -n "$EXPLICIT_URL" ] || return 0
  local address host
  address="${EXPLICIT_URL#http://}"; address="${address#https://}"
  host="${address%%:*}"
  is_private_address "$host" \
    || fail "$host is not a private address; Drover must not be published publicly"
}

resolve_address() {
  local kind address
  if [ -n "$EXPLICIT_URL" ]; then
    address="${EXPLICIT_URL#http://}"; address="${address#https://}"
    case "$address" in
      *:*) printf 'explicit %s\n' "$address" ;;
      *)   printf 'explicit %s:7080\n' "$address" ;;
    esac
    return 0
  fi
  read -r kind address <<EOF
$(detect_address)
EOF
  case "$kind" in
    tailscale|lan) printf '%s %s:7080\n' "$kind" "$address" ;;
    *)             printf 'loopback 127.0.0.1:7080\n' ;;
  esac
}

if [ "$VERIFY_RELEASE" -eq 0 ]; then
  check_existing_install
fi
validate_explicit_url
[ -n "$JOIN_URL" ] && parse_join_url "$JOIN_URL"
read -r ADDRESS_KIND ADDRESS <<EOF
$(resolve_address)
EOF

info "Drover installer"
info "  platform:  $OS"
info "  address:   $ADDRESS ($ADDRESS_KIND)"
info "  runtime:   $DROVER_HOME/runtime"
if [ -n "$CONTROL_STORE_MODE" ]; then info "  control store: $CONTROL_STORE_MODE"; elif [ -n "${DROVER_CONTROL_DSN:-}" ]; then info "  control store: existing (DROVER_CONTROL_DSN)"; else info "  control store: selection required"; fi
if [ "$ADDRESS_KIND" = "loopback" ]; then
  warn "no private address found; only this machine will reach the server"
fi

if [ "$DRY_RUN" -eq 1 ]; then
  case "$CONTROL_STORE_MODE" in managed) info "  would create or reuse a Drover-owned PostgreSQL 17 container, loopback port 127.0.0.1:54329, and named volume $DROVER_POSTGRES_VOLUME" ;; existing) info "  would validate the supplied existing PostgreSQL DSN; no database would be created" ;; "") if [ -n "${DROVER_CONTROL_DSN:-}" ]; then info "  would validate the supplied existing PostgreSQL DSN; no database would be created"; else info "  control-store selection required; would make no database mutations"; fi ;; *) fail "--control-store must be existing or managed" ;; esac
  info "  would write $DROVER_HOME/config.toml with [server] advertised_url"
  if [ "$OS" = "darwin" ]; then
    info "  would install $HOME/Library/LaunchAgents/com.drover.server.plist"
    info "  would install $HOME/Library/LaunchAgents/com.drover.harnessd.plist"
  else
    info "  would install ~/.config/systemd/user/drover-server.service"
    info "  would install ~/.config/systemd/user/drover-harnessd.service"
    info "  would enable linger so the units survive logout"
  fi
  info "  would link drover-server into $HOME/.local/bin"
  if [ -n "$JOIN_URL" ]; then
    # Never echo the code itself: a join one-liner ends up in chat logs and
    # terminal scrollback often enough to matter, and it is a live credential
    # until it is redeemed or expires.
    info "  would join hub $HUB_ADDRESS with a single-use code"
    info "  would probe reachability, then register as direct or relay"
  elif [ "$NO_START" -eq 1 ]; then
    info "  automation mode would not start services, wait for readiness, or pair"
  else
    info "  would run: drover-server pair"
  fi
  success "dry run complete; nothing was changed"
  exit 0
fi

# --- host runtime preflight --------------------------------------------------
# These are deliberately checked, not installed.  Installing a package manager
# package changes the host's security/update policy and is outside the scope of
# a Drover installer.  Agent CLIs remain opt-in: harnessd advertises only the
# ones it finds when it starts, while Git is required for the advertised
# worktree and repository-evidence capabilities.
require_host_runtime_dependencies() {
  if ! command -v git >/dev/null 2>&1; then
    fail "missing runtime dependency: git. Install it before rerunning: macOS: brew install git (or install Xcode Command Line Tools); Debian/Ubuntu: sudo apt-get install -y git; Fedora: sudo dnf install -y git; Alpine: sudo apk add git"
  fi
  case "$OS" in
    darwin)
      command -v launchctl >/dev/null 2>&1 \
        || fail "missing runtime dependency: launchctl. It is supplied by macOS; use a supported macOS host."
      ;;
    linux)
      command -v systemctl >/dev/null 2>&1 \
        || fail "missing runtime dependency: systemctl. Drover's native Linux installer requires a systemd user service; use a systemd host (Debian/Ubuntu: sudo apt-get install -y systemd)."
      ;;
  esac
}

# --- uv ----------------------------------------------------------------------
ensure_uv() {
  command -v uv >/dev/null 2>&1 && return 0
  info "installing uv..."
  curl -fsSL https://astral.sh/uv/install.sh | sh >/dev/null 2>&1 || true
  export PATH="$HOME/.local/bin:$PATH"
  command -v uv >/dev/null 2>&1 \
    || fail "uv is required but could not be installed; see https://docs.astral.sh/uv/"
  success "uv installed"
}

require_uv_for_release_verification() {
  command -v uv >/dev/null 2>&1 && return 0
  fail "--verify-release requires uv already on PATH; install uv first, or use --dry-run for an offline preview"
}

# --- version -----------------------------------------------------------------
resolve_version() {
  if [ -n "$WANT_VERSION" ]; then
    printf '%s' "${WANT_VERSION#v}"
    return 0
  fi
  local tag
  tag="$(curl -fsSL "https://api.github.com/repos/${REPO}/releases/latest" 2>/dev/null \
    | grep '"tag_name"' | sed -E 's/.*"([^"]+)".*/\1/' | head -1)"
  [ -n "$tag" ] || fail "could not determine the latest release of ${REPO}"
  printf '%s' "${tag#v}"
}

# --- install -----------------------------------------------------------------
runtime_supports_postgres_default() {
  local runtime_python="$1"
  local runtime_server="$2"
  "$runtime_python" - <<'PY'
import inspect
from dataclasses import fields

from drover.config import DroverConfig
from drover.server.service_units import render_launchd, render_systemd

if "control_store" not in {field.name for field in fields(DroverConfig)}:
    raise SystemExit(1)
if "environment_file" not in inspect.signature(render_launchd).parameters:
    raise SystemExit(1)
if "environment_file" not in inspect.signature(render_systemd).parameters:
    raise SystemExit(1)
PY
  [ "$?" -eq 0 ] || return 1
  "$runtime_server" control-store init --help >/dev/null 2>&1
}

runtime_supports_first_host_enrollment() {
  local runtime_server="$1"
  "$runtime_server" pair-host --help 2>&1 | grep -F -q -- '--join-url'
}

# Resolve and exercise a release without touching ~/.drover. This is separate
# from --dry-run deliberately: plain dry-runs remain useful offline previews,
# while this explicit mode downloads the selected artifacts and creates a
# disposable runtime to prove the release can satisfy a PostgreSQL-default
# central installation.
verify_release_candidate() (
  local version="$1"
  local base="https://github.com/${REPO}/releases/download/v${version}"
  local temporary; temporary="$(mktemp -d)"
  local runtime="$temporary/runtime"
  local wheel=""

  cleanup_release_verification() { rm -rf "$temporary"; }
  # `fail` exits this subshell. EXIT runs on success and every failure on
  # Bash 3.2, unlike a RETURN trap which is skipped by `exit`.
  trap cleanup_release_verification EXIT

  curl -fsSL "$base/SHA256SUMS.txt" -o "$temporary/SHA256SUMS.txt" \
    || fail "release v${version} has no SHA256SUMS.txt (does it have artifacts?)"
  wheel="$(awk '$2 ~ /^\*?\.?\/?drover-.*-py3-none-any\.whl$/ {
                  sub(/^[*.]*\//, "", $2); sub(/^\*/, "", $2); print $2; exit }' \
           "$temporary/SHA256SUMS.txt")"
  [ -n "$wheel" ] \
    || fail "release v${version} lists no drover wheel in SHA256SUMS.txt"
  curl -fsSL "$base/$wheel" -o "$temporary/$wheel" \
    || fail "could not download $wheel from release v${version}"
  curl -fsSL "$base/requirements.lock.txt" -o "$temporary/requirements.lock.txt" \
    || fail "could not download requirements.lock.txt"
  verify_against_manifest "$temporary/$wheel" "$wheel" "$temporary/SHA256SUMS.txt" \
    || fail "refusing to verify: $wheel failed checksum verification"
  verify_against_manifest "$temporary/requirements.lock.txt" "requirements.lock.txt" \
    "$temporary/SHA256SUMS.txt" \
    || fail "refusing to verify: requirements.lock.txt failed checksum verification"

  uv venv --relocatable "$runtime" >/dev/null 2>&1 \
    || fail "could not create a disposable verification runtime"
  uv pip install --python "$runtime/bin/python" --require-hashes \
    -r "$temporary/requirements.lock.txt" >/dev/null \
    || fail "candidate dependency install failed (hash mismatch?)"
  uv pip install --python "$runtime/bin/python" --no-deps "$temporary/$wheel" >/dev/null \
    || fail "installing candidate $wheel failed"
  # Older released harnessd entry points predate --version. Candidate
  # verification must remain able to inspect those releases; activation of a
  # newly installed runtime stays strict below.
  verify_runtime_entrypoints "$runtime" "" allow_legacy_harness_version \
    || fail "release v${version} failed its candidate runtime check"
  runtime_supports_postgres_default "$runtime/bin/python" "$runtime/bin/drover-server" \
    || fail "release v${version} predates PostgreSQL-default setup; choose a current release"
  runtime_supports_first_host_enrollment "$runtime/bin/drover-server" \
    || fail "release v${version} predates first-local-host enrollment; choose a current release"
  success "release v${version} satisfies the PostgreSQL-default installer contract"
)

verify_runtime_entrypoints() {
  # Console scripts may retain the absolute venv path they were generated in.
  # The install path below stages then renames a runtime, so reject that stale
  # reference before runtime/current can be flipped to an unexecutable tree.
  local runtime="$1"
  local staging="${2:-}"
  local compatibility="${3:-}"
  local entry
  if [ -n "$staging" ] && /usr/bin/grep -r -F -q -- "$staging" "$runtime/bin"; then
    return 1
  fi
  for entry in drover drover-server drover-harnessd; do
    [ -x "$runtime/bin/$entry" ] || return 1
    if "$runtime/bin/$entry" --version >/dev/null 2>&1; then
      continue
    fi
    # Releases before #741's follow-up have no harnessd --version option.
    # This is only accepted for disposable candidate verification; the final
    # staged-to-final activation check requires --version for every entry.
    if [ "$entry" = drover-harnessd ] \
      && [ "$compatibility" = allow_legacy_harness_version ] \
      && "$runtime/bin/$entry" --help >/dev/null 2>&1; then
      continue
    fi
    return 1
  done
}

install_runtime() {
  # Two statements, not one. Under `set -u`, bash declares every name in a
  # single `local` before assigning any of them, so a later assignment that
  # expands an earlier one on the same line sees it unset and aborts —
  # "install.sh: line N: version: unbound variable", at install time, on
  # someone else's machine.
  local version="$1"
  local runtime_root="$DROVER_HOME/runtime"
  local target="$runtime_root/$version"
  local staging="$runtime_root/.${version}.install.$$"
  local backup=""
  local base="https://github.com/${REPO}/releases/download/v${version}"
  local tmp; tmp="$(mktemp -d)"

  curl -fsSL "$base/SHA256SUMS.txt" -o "$tmp/SHA256SUMS.txt" \
    || fail "release v${version} has no SHA256SUMS.txt (does it have artifacts?)"

  # Read the wheel's filename out of the manifest rather than building it from
  # the tag. A wheel is named after the version in pyproject.toml, which is
  # not guaranteed to equal the tag: constructing the name here would 404 on
  # any release where those drifted, and would do it only at install time on
  # someone else's machine.
  local wheel
  wheel="$(awk '$2 ~ /^\*?\.?\/?drover-.*-py3-none-any\.whl$/ {
                  sub(/^[*.]*\//, "", $2); sub(/^\*/, "", $2); print $2; exit }' \
           "$tmp/SHA256SUMS.txt")"
  [ -n "$wheel" ] \
    || fail "release v${version} lists no drover wheel in SHA256SUMS.txt"

  info "downloading ${wheel}..."
  curl -fsSL "$base/$wheel" -o "$tmp/$wheel" \
    || fail "could not download $wheel from release v${version}"
  curl -fsSL "$base/requirements.lock.txt" -o "$tmp/requirements.lock.txt" \
    || fail "could not download requirements.lock.txt"

  verify_against_manifest "$tmp/$wheel" "$wheel" "$tmp/SHA256SUMS.txt" \
    || fail "refusing to install: $wheel failed checksum verification"
  verify_against_manifest "$tmp/requirements.lock.txt" "requirements.lock.txt" \
    "$tmp/SHA256SUMS.txt" \
    || fail "refusing to install: requirements.lock.txt failed verification"
  success "artifacts verified"

  mkdir -p "$runtime_root"
  rm -rf "$staging"
  uv venv --relocatable "$staging" >/dev/null 2>&1 \
    || fail "could not create a venv at $target"
  # Dependencies are hash-pinned; the wheel is installed --no-deps because it
  # has already been verified against the manifest itself.
  uv pip install --python "$staging/bin/python" --require-hashes \
    -r "$tmp/requirements.lock.txt" >/dev/null \
    || fail "dependency install failed (hash mismatch?)"
  uv pip install --python "$staging/bin/python" --no-deps "$tmp/$wheel" >/dev/null \
    || fail "installing $wheel failed"
  rm -rf "$tmp"

  # A version that cannot state its own version or support PostgreSQL-default
  # setup never replaces runtime/current. Stage first so an incompatible pin
  # cannot modify a currently active runtime of the same version either.
  "$staging/bin/drover-server" --version >/dev/null 2>&1 \
    || fail "$version failed its smoke test; leaving the current install alone"
  if ! runtime_supports_postgres_default "$staging/bin/python" "$staging/bin/drover-server"; then
    rm -rf "$staging"
    fail "release v${version} predates PostgreSQL-default setup; choose a current release"
  fi
  if ! runtime_supports_first_host_enrollment "$staging/bin/drover-server"; then
    rm -rf "$staging"
    fail "release v${version} predates first-local-host enrollment; choose a current release"
  fi

  # The active target might name the requested version. Preserve it until the
  # relocatable staged entry point has been verified at its final path, so a
  # failed replacement can be restored without leaving runtime/current broken.
  if [ -e "$target" ]; then
    backup="$runtime_root/.${version}.previous.$$"
    rm -rf "$backup"
    mv "$target" "$backup" || fail "could not prepare the current runtime for replacement"
  fi
  if ! mv "$staging" "$target"; then
    [ -z "$backup" ] || mv "$backup" "$target" || true
    fail "could not activate the verified runtime"
  fi
  if ! verify_runtime_entrypoints "$target" "$staging"; then
    rm -rf "$target"
    [ -z "$backup" ] || mv "$backup" "$target" || true
    fail "$version failed final runtime verification; leaving the current install alone"
  fi
  [ -z "$backup" ] || rm -rf "$backup"

  ln -sfn "$version" "$DROVER_HOME/runtime/.current.new"
  mv -f "$DROVER_HOME/runtime/.current.new" "$DROVER_HOME/runtime/current"
  success "installed $version"
}

# --- config ------------------------------------------------------------------
control_store_settings() {
  "$DROVER_HOME/runtime/current/bin/python" - "$DROVER_HOME/config.toml" <<'PY'
import sys
from pathlib import Path

from drover.config import load_config

path = Path(sys.argv[1])
if path.exists():
    config = load_config(path)
    print(f"{config.control_store.backend}\t{config.control_store.dsn_env}")
else:
    # This is the one new-central-install policy. Existing files still pass
    # through load_config(), whose omitted control_store section remains
    # DuckDB-compatible.
    print("postgres\tDROVER_CONTROL_DSN")
PY
}

write_control_store_environment() {
  local dsn_env="$1"
  local value
  CONTROL_STORE_ENV_FILE="$DROVER_HOME/server.env"
  value="$(printenv "$dsn_env" 2>/dev/null || true)"
  if [ -z "$value" ]; then
    if [ -r "$CONTROL_STORE_ENV_FILE" ]; then
      "$DROVER_HOME/runtime/current/bin/python" - "$CONTROL_STORE_ENV_FILE" \
        "$dsn_env" <<'PY' || fail "PostgreSQL control-store environment is invalid; set $dsn_env and rerun the installer"
import os
import stat
import sys
from pathlib import Path

path = Path(sys.argv[1])
name = sys.argv[2]
metadata = path.lstat()
if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.getuid():
    raise SystemExit(1)
if stat.S_IMODE(metadata.st_mode) & 0o077:
    os.chmod(path, 0o600)
line = path.read_text(encoding="utf-8")
prefix = f'{name}="'
if not line.startswith(prefix) or not line.endswith('"\n'):
    raise SystemExit(1)
body = line[len(prefix):-2]
decoded: list[str] = []
index = 0
while index < len(body):
    character = body[index]
    if character != "\\":
        decoded.append(character)
        index += 1
        continue
    index += 1
    if index == len(body) or body[index] not in {'\\', '"', '$', '`'}:
        raise SystemExit(1)
    decoded.append(body[index])
    index += 1
if not "".join(decoded):
    raise SystemExit(1)
PY
      return
    fi
    fail "PostgreSQL control store requires $dsn_env; export it and rerun the installer"
  fi

  "$DROVER_HOME/runtime/current/bin/python" - "$CONTROL_STORE_ENV_FILE" \
    "$dsn_env" <<'PY' || fail "could not safely persist the PostgreSQL control-store environment"
import os
import sys
import tempfile
from pathlib import Path

path = Path(sys.argv[1])
name = sys.argv[2]
value = os.environ.get(name, "")
if not value or "\x00" in value or "\n" in value or "\r" in value:
    raise SystemExit(1)

def environment_file_value(raw: str) -> str:
    # Both POSIX sh and systemd's EnvironmentFile parser accept this strict
    # double-quoted subset. Do not use shlex.quote(): an apostrophe becomes
    # concatenated shell fragments that systemd does not parse the same way.
    escaped = raw.replace("\\", "\\\\")
    for character in ('"', '$', '`'):
        escaped = escaped.replace(character, f"\\{character}")
    return f'"{escaped}"'

path.parent.mkdir(parents=True, exist_ok=True)
fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent, text=True)
try:
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as output:
        output.write(f"{name}={environment_file_value(value)}\n")
    os.replace(temporary, path)
    os.chmod(path, 0o600)
except Exception:
    try:
        os.unlink(temporary)
    except FileNotFoundError:
        pass
    raise
PY
}

initialize_control_store() {
  (
    set -a
    # The file is generated with mode 0600 above. Source it only for this
    # short-lived explicit lifecycle command; neither config.toml nor service
    # definitions contain the DSN value.
    . "$CONTROL_STORE_ENV_FILE"
    exec "$DROVER_HOME/runtime/current/bin/drover-server" control-store init
  ) >/dev/null || fail "PostgreSQL control-store initialization failed; service units were not started"
  success "PostgreSQL control store initialized"
}

verify_control_store_ready() {
  local status
  status="$(
    set -a
    . "$CONTROL_STORE_ENV_FILE"
    "$DROVER_HOME/runtime/current/bin/drover-server" control-store status
  )" || fail "could not check PostgreSQL control-store readiness"
  DROVER_CONTROL_STORE_STATUS="$status" \
    "$DROVER_HOME/runtime/current/bin/python" -c \
    'import json, os, sys; sys.exit(0 if json.loads(os.environ["DROVER_CONTROL_STORE_STATUS"]).get("ready") is True else 1)' \
    || fail "PostgreSQL control store is not ready; finish the explicit init or import/verify procedure before starting services"
  success "PostgreSQL control store is ready"
}

write_config() {
  local address="$1" host="${1%%:*}" port="${1##*:}"
  [ -f "$DROVER_HOME/config.toml" ] \
    || "$DROVER_HOME/runtime/current/bin/drover-server" init >/dev/null 2>&1 \
    || fail "could not create the initial config.toml"
  # The bind and the advertised address live in config, never only in a unit's
  # argv: a regenerated unit that dropped the flag would silently revert the
  # server to loopback, which has happened before and is invisible until the
  # app stops loading.
  "$DROVER_HOME/runtime/current/bin/python" - "$DROVER_HOME/config.toml" \
    "$address" "$host" "$port" <<'PY'
import re, sys
path, advertised, host, port = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]
try:
    text = open(path, encoding="utf-8").read()
except OSError:
    text = ""
if "[server]" not in text:
    text += "\n[server]\n"
def upsert(text, key, value):
    pattern = re.compile(rf'^{key}\s*=.*$', re.MULTILINE)
    line = f'{key} = {value}'
    if pattern.search(text):
        return pattern.sub(line, text)
    return re.sub(r'^\[server\]$', f'[server]\n{line}', text, count=1, flags=re.MULTILINE)
text = upsert(text, "advertised_url", f'"{advertised}"')
text = upsert(text, "metrics_host", f'"{host}"')
text = upsert(text, "metrics_http_port", port)
open(path, "w", encoding="utf-8").write(text)
PY
  success "config.toml points at $address"
}


harness_url_args() {
  local kind="$1" address="$2" url
  url="http://${address%%:*}:7081"
  case "$kind" in
    tailscale) printf '%s' "--tailscale-url $url" ;;
    loopback)  printf '%s' "--local-url $url" ;;
    *)         printf '%s' "--local-url $url" ;;
  esac
}

fleet_harness_args() {
  local kind="$1" address="$2" listen_host
  case "$kind" in
    loopback) listen_host="127.0.0.1" ;;
    *)        listen_host="0.0.0.0" ;;
  esac
  printf '%s' "--listen ${listen_host}:7081 $(harness_url_args "$kind" "$address")"
}

# --- units -------------------------------------------------------------------
# install_units <mode> <central-url> [extra harnessd args] [server env] [harness env] [host id]
#   mode "fleet" installs the hub and a local harnessd.
#   mode "join"  installs harnessd only: a joining machine must not start a
#                second hub, which would give the fleet two control planes.
#   mode "server" updates an existing colocated hub without replacing its
#                 separately enrolled harness unit.
install_units() {
  local mode="$1" central_url="$2" extra="${3:-}" server_env_file="${4:-}"
  local harness_env_file="${5:-}"
  local host_id; host_id="${6:-$(hostname -s 2>/dev/null || echo drover-host)}"
  local host_kind
  case "$OS" in
    darwin) host_kind="macos" ;;
    linux) host_kind="linux" ;;
    *) host_kind="$OS" ;;
  esac
  local bin="$DROVER_HOME/runtime/current/bin"
  "$bin/python" - "$OS" "$HOME" "$DROVER_HOME" "$host_id" "$host_kind" "$mode" \
    "$central_url" "$extra" "$server_env_file" "$harness_env_file" <<'PY'
import sys
from pathlib import Path
from drover.server.service_units import render_launchd, render_systemd, runtime_bin, write_launchd

os_name = sys.argv[1]
home = Path(sys.argv[2])
drover_home = Path(sys.argv[3])
host_id, host_kind, mode, central_url, extra, server_env_file, harness_env_file = sys.argv[4:]

bin_dir = runtime_bin(drover_home)
path_entries = [
    str(bin_dir),
    str(home / ".local" / "bin"),
    "/usr/local/bin",
    "/opt/homebrew/bin",
    "/usr/bin",
    "/bin",
]

harnessd_args = ["--host-id", host_id, "--kind", host_kind, "--central-url", central_url]
harnessd_args += [part for part in extra.split() if part]

jobs = []
if mode != "server":
    jobs.append(
        (
            "harnessd",
            str(bin_dir / "drover-harnessd"),
            harnessd_args,
            Path(harness_env_file) if harness_env_file else None,
        )
    )
if mode in {"fleet", "server"}:
    jobs.insert(
        0,
        (
            "server",
            str(bin_dir / "drover-server"),
            ["run"],
            Path(server_env_file) if server_env_file else None,
        ),
    )

if os_name == "darwin":
    target = home / "Library" / "LaunchAgents"
    target.mkdir(parents=True, exist_ok=True)
    (home / "Library" / "Logs" / "drover").mkdir(parents=True, exist_ok=True)
    for short, program, args, environment_file in jobs:
        label = f"com.drover.{short}"
        write_launchd(
            target / f"{label}.plist",
            render_launchd(
                label,
                program,
                args,
                home=home,
                path_entries=path_entries,
                environment_file=environment_file,
            )
        )
        print(str(target / f"{label}.plist"))
else:
    target = home / ".config" / "systemd" / "user"
    target.mkdir(parents=True, exist_ok=True)
    for short, program, args, environment_file in jobs:
        (target / f"drover-{short}.service").write_text(
            render_systemd(
                f"Drover {short}",
                program,
                args,
                path_entries=path_entries,
                environment_file=environment_file,
            )
        )
        print(str(target / f"drover-{short}.service"))
PY

  success "service definitions installed"
}

write_harnessd_credential() {
  # A colocated hub's api_token is its operator credential.  A host credential
  # must never replace it: harnessd already supports DROVER_API_TOKEN, and the
  # service-unit renderer keeps that private environment out of the unit.
  local host_credential="$1" env_file="$DROVER_HOME/harnessd.env"
  printf '%s' "$host_credential" | "$DROVER_HOME/runtime/current/bin/python" -c '
import os
import shlex
import sys
import tempfile

path = sys.argv[1]
token = sys.stdin.read().strip()
if not token:
    raise SystemExit("empty host credential")
directory = os.path.dirname(path)
fd, staging = tempfile.mkstemp(prefix=".harnessd.", dir=directory, text=True)
try:
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write("DROVER_API_TOKEN=" + shlex.quote(token) + "\n")
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(staging, path)
finally:
    try:
        os.unlink(staging)
    except FileNotFoundError:
        pass
' "$env_file" || fail "could not store the local harness credential"
}

# Start units after their definitions have been installed. A new fleet starts
# its hub by itself first so the local harness cannot read api_token before the
# hub writes it. Joined hosts call this with harnessd only.
start_units() {
  local short
  if [ "$OS" = "darwin" ]; then
    for short in "$@"; do
      local plist="$HOME/Library/LaunchAgents/com.drover.$short.plist"
      launchctl unload "$plist" 2>/dev/null || true
      launchctl load -w "$plist" 2>/dev/null || true
    done
  else
    # Without lingering, user units stop at logout and never come back after a
    # reboot, which is the difference between a fleet host and a laptop.
    loginctl enable-linger "$USER" 2>/dev/null || true
    systemctl --user daemon-reload 2>/dev/null || true
    for short in "$@"; do
      systemctl --user enable --now "drover-$short.service" 2>/dev/null || true
    done
  fi
  success "services started"
}

# --- CLI on PATH -------------------------------------------------------------
# Without this the installer finishes and `drover-server` is still not a
# command: everything lives under ~/.drover/runtime, which is on nobody's
# PATH. The pairing hint printed at the end used the absolute path for
# exactly that reason.
#
# The link points through runtime/current, never a version directory, for the
# same reason the service units must: a pinned path keeps resolving to the old
# build after an update, which is the trap that made the symlink flip a no-op
# on every existing host.
#
# Only drover-server. drover-harnessd is a daemon nobody types, and putting it
# on PATH is an invitation to start a second one by hand beside the managed
# unit.
link_cli() {
  local target="$DROVER_HOME/runtime/current/bin/drover-server"
  local bin_dir="$HOME/.local/bin"
  local link="$bin_dir/drover-server"

  mkdir -p "$bin_dir" || {
    warn "could not create $bin_dir; run drover-server from $target"
    return 0
  }

  # Never replace something this installer did not put there. A regular file
  # at that path is someone else's binary, and silently overwriting it is a
  # worse outcome than not installing ours.
  if [ -e "$link" ] && [ ! -L "$link" ]; then
    warn "$link exists and is not a symlink, so it was left alone"
    warn "run drover-server from $target instead"
    return 0
  fi

  # -f to replace our own older link, -n so an existing symlink-to-directory
  # is replaced rather than followed into.
  ln -sfn "$target" "$link" || {
    warn "could not link drover-server into $bin_dir"
    return 0
  }
  success "linked drover-server into $bin_dir"

  # The link can succeed and the command still not be found, which reads as
  # the installer having lied. Say so loudly, with the line to fix it.
  case ":$PATH:" in
    *":$bin_dir:"*) ;;
    *)
      echo
      warn "$bin_dir is not on your PATH, so 'drover-server' will not be found yet."
      warn "Add this to your shell profile, then open a new terminal:"
      printf '\n    export PATH="%s:$PATH"\n\n' "$bin_dir"
      ;;
  esac
}

# --- join --------------------------------------------------------------------
# Probe first, redeem second. The probe deliberately does not burn the code,
# so it remains useful connectivity diagnostics without asking the hub for a
# fresh code. Bound credentials always use the authenticated relay, including
# when this probe succeeds.
join_fleet() {
  local host_id local_addr probe_body reachable listen_args paired host_token paired_scope
  local expected_host_id="${DROVER_EXPECTED_PAIRED_HOST_ID:-}"
  host_id="$(hostname -s 2>/dev/null || echo drover-host)"
  read -r _kind local_addr <<EOF
$(detect_address)
EOF
  local_addr="${local_addr%%:*}"

  info "asking the hub whether it can reach this machine..."
  # 7081 is harnessd's own port. If something is already listening there --
  # a re-run, or --adopt over an existing install -- it is already a better
  # answer to the probe than a throwaway server, and starting one would
  # either fail to bind or fight the daemon. Only start one if the port is
  # free, and only ever kill the pid we started ourselves.
  local probe_pid=""
  if lsof -nP -iTCP:7081 -sTCP:LISTEN >/dev/null 2>&1; then
    info "  something already answers on :7081; probing that"
  else
    "$DROVER_HOME/runtime/current/bin/python" -m http.server 7081 --bind 0.0.0.0 \
      >/dev/null 2>&1 &
    probe_pid=$!
    sleep 1
  fi
  probe_body="$(curl -fsS --max-time 15 -X POST \
    -H 'Content-Type: application/json' \
    -d "{\"code\":\"$JOIN_CODE\",\"url\":\"http://${local_addr}:7081\"}" \
    "http://${HUB_ADDRESS}/harness/probe" 2>/dev/null || echo '')"
  if [ -n "$probe_pid" ]; then
    kill "$probe_pid" 2>/dev/null || true
    wait "$probe_pid" 2>/dev/null || true
  fi

  case "$probe_body" in
    *'"reachable": true'*|*'"reachable":true'*) reachable=1 ;;
    *) reachable=0 ;;
  esac

  if [ "$reachable" -eq 1 ]; then
    success "hub can reach this machine; bound hosts still use the authenticated relay"
  else
    success "hub cannot reach this machine; enrolling through the authenticated relay"
  fi
  listen_args="--relay"

  info "redeeming the pairing code..."
  paired="$(curl -fsS --max-time 15 -X POST \
    -H 'Content-Type: application/json' \
    -d "{\"code\":\"$JOIN_CODE\",\"device_name\":\"$host_id\"}" \
    "http://${HUB_ADDRESS}/auth/pair" 2>/dev/null || echo '')"
  [ -n "$paired" ] || fail \
    "the hub refused the pairing code (expired, already used, or throttled). Ask for a fresh one with: drover-server pair-host --name $host_id"

  host_token="$(printf '%s' "$paired" \
    | "$DROVER_HOME/runtime/current/bin/python" -c \
      'import json,sys; print(json.load(sys.stdin)["token"])' 2>/dev/null || echo '')"
  [ -n "$host_token" ] || fail "the hub's pairing response was not understood"
  host_id="$(printf '%s' "$paired" | "$DROVER_HOME/runtime/current/bin/python" -c \
    'import json,sys; print(json.load(sys.stdin)["host_id"])')"
  [ -n "$host_id" ] && [ "$host_id" != "None" ] || fail "hub must issue a bound host credential"
  paired_scope="$(printf '%s' "$paired" | "$DROVER_HOME/runtime/current/bin/python" -c \
    'import json,sys; print(json.load(sys.stdin)["scope"])' 2>/dev/null || echo '')"
  [ "$paired_scope" = host ] || fail "the hub did not issue a host credential"
  if [ -n "$expected_host_id" ] && [ "$host_id" != "$expected_host_id" ]; then
    fail "the hub returned a credential for a different automatic local host; refusing to replace daemon credentials"
  fi
  write_harnessd_credential "$host_token"
  success "host credential stored for harnessd"
  # Rewrite the harnessd unit with the identity issued by the hub.
  install_units join "http://${HUB_ADDRESS}" "$listen_args" "" \
    "$DROVER_HOME/harnessd.env" "$host_id"
  start_units harnessd
  success "joined $HUB_ADDRESS as $host_id"
}

enroll_first_local_host() {
  local local_host join_url
  local_host="$(hostname -s 2>/dev/null || echo drover-host)"
  if [ -f "$DROVER_HOME/harnessd.env" ]; then
    info "local harness already has a separate host credential; preserving it"
    start_units harnessd
    return
  fi
  info "enrolling this computer as the first bound harness host..."
  join_url="$("$DROVER_HOME/runtime/current/bin/drover-server" pair-host \
    --name "$local_host" --join-url)" \
    || fail "could not mint the local host pairing code; the hub operator credential must be available"
  [ -n "$join_url" ] || fail "the hub did not return a local host pairing URL"
  parse_join_url "$join_url"
  DROVER_EXPECTED_PAIRED_HOST_ID="$local_host" join_fleet
}

if [ "$VERIFY_RELEASE" -eq 1 ]; then
  require_uv_for_release_verification
else
  require_host_runtime_dependencies
  ensure_uv
fi
VERSION="$(resolve_version)"
info "  version:   $VERSION"
if [ "$VERIFY_RELEASE" -eq 1 ]; then
  verify_release_candidate "$VERSION"
  success "release verification complete; nothing was changed"
  exit 0
fi
install_runtime "$VERSION"
if [ "$CONTROL_STORE_MODE" = managed ]; then
  if [ -n "$SELF_DIR" ] && [ -r "$SELF_DIR/scripts/drover-managed-postgres" ]; then
    mkdir -p "$DROVER_HOME/bin"
    cp "$SELF_DIR/scripts/drover-managed-postgres" "$DROVER_HOME/bin/drover-managed-postgres"
    chmod 700 "$DROVER_HOME/bin/drover-managed-postgres"
  elif [ -z "$SELF_DIR" ]; then
    mkdir -p "$DROVER_HOME/bin"
    curl -fsSL "https://raw.githubusercontent.com/${REPO}/main/scripts/drover-managed-postgres" \
      -o "$DROVER_HOME/bin/drover-managed-postgres" \
      || fail "could not fetch managed PostgreSQL lifecycle helper"
    chmod 700 "$DROVER_HOME/bin/drover-managed-postgres"
  fi
fi
# Both paths, not just the hub: a joined host runs harnessd only, but its
# operator still needs `drover-server --version` to see what it is running.
link_cli

if [ -n "$JOIN_URL" ]; then
  # A joining machine runs harnessd only and never writes a server config:
  # its control plane is the hub it is joining.
  join_fleet
  echo
  info "This machine is now part of the fleet at $HUB_ADDRESS."
  info "It will appear in the app shortly."
else
  fresh_central_config=0
  [ -f "$DROVER_HOME/config.toml" ] || fresh_central_config=1
  control_store_settings="$(control_store_settings)" \
    || fail "could not read the existing control-store configuration"
  IFS=$'\t' read -r control_store_backend control_store_dsn_env <<EOF
$control_store_settings
EOF
  [ -n "$control_store_backend" ] \
    || fail "could not determine the control-store configuration"
  CONTROL_STORE_ENV_FILE=""
  if [ "$control_store_backend" = "postgres" ]; then
    case "$CONTROL_STORE_MODE" in
      managed)
        CONTROL_STORE_ENV_FILE="$DROVER_HOME/server.env"
        if [ -f "$CONTROL_STORE_ENV_FILE" ]; then
          managed_postgres_start_or_reuse "$CONTROL_STORE_ENV_FILE"
        else
          mkdir -p "$DROVER_HOME"
          managed_postgres_start_or_reuse "$CONTROL_STORE_ENV_FILE"
        fi
        managed_postgres_wait_ready "$CONTROL_STORE_ENV_FILE"
        ;;
      existing|"")
        [ -n "$CONTROL_STORE_MODE" ] || [ -n "${DROVER_CONTROL_DSN:-}" ] || [ "$fresh_central_config" -eq 0 ] || fail "choose --control-store existing with DROVER_CONTROL_DSN, or --control-store managed; refusing to create a database implicitly"
        write_control_store_environment "$control_store_dsn_env"
        ;;
      *) fail "--control-store must be existing or managed" ;;
    esac
  fi
  write_config "$ADDRESS"
  FLEET_HARNESS_ARGS="$(fleet_harness_args "$ADDRESS_KIND" "$ADDRESS")"
  if [ "$control_store_backend" = "postgres" ]; then
    if [ "$fresh_central_config" -eq 1 ]; then initialize_control_store; else verify_control_store_ready; fi
  fi
  if [ -f "$DROVER_HOME/harnessd.env" ]; then
    install_units server "http://${ADDRESS}" "" "$CONTROL_STORE_ENV_FILE"
  else
    install_units fleet "http://${ADDRESS}" "$FLEET_HARNESS_ARGS" "$CONTROL_STORE_ENV_FILE"
  fi
  if [ "$NO_START" -eq 1 ]; then
    info "automation mode: service definitions were written but services were not started; hub readiness and pairing were not checked"
  else
    start_units server
    if wait_for_health "$ADDRESS"; then
      success "drover-server is up"
      enroll_first_local_host
    else
      fail "drover-server did not answer /healthz at http://${ADDRESS}; harnessd was not started. Check the server logs and rerun after the hub is healthy"
    fi
    echo
    # Run through the link when it resolves, so the QR is printed by the same
    # command the user was just told they have. Falling back to the absolute
    # path keeps pairing working when ~/.local/bin is not on PATH yet.
    if command -v drover-server >/dev/null 2>&1; then
      drover-server pair || true
    else
      "$DROVER_HOME/runtime/current/bin/drover-server" pair || true
    fi
  fi
fi
