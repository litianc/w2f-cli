#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd -P)"

PROFILE="default"
STATE_DIR=""
VENV_DIR=""
PLIST_DIR="${HOME}/Library/LaunchAgents"
PYTHON_BIN=""
READER_BIN=""
ACCOUNT=""
PROBE_TALKER=""
CLOUD_URL=""
CA_FILE=""
CODE_FILE=""
INTERVAL=""
PROFILE_MODE="balanced"
DEFER_UNSUPPORTED=0
NO_RUN_AT_LOAD=0
START_AFTER=0
SKIP_ENROLL=0
DRY_RUN=0

usage() {
    cat <<'EOF'
Usage: scripts/install_mac_client.sh [options]

Install and configure the isolated v0.4.0 Mac collection client and LaunchAgent.

Options:
  --profile NAME          Isolated client profile name (default: default)
  --state-dir PATH        Absolute isolated state directory
                          (default: $HOME/Library/Application Support/w2f-v040-client/profiles/<profile>/state)
  --venv-dir PATH         Absolute isolated venv directory (sibling of state dir; never inside state dir)
  --plist-dir PATH        LaunchAgent directory (default: $HOME/Library/LaunchAgents)
  --python PATH           Python 3.10+ interpreter path
  --reader PATH           Path to rion-wechat-cli executable
  --account ID            Source WeChat account identifier for one-time enrollment
  --probe-talker ID       Read-only probe talker ID for one-time enrollment preflight
  --url HTTPS_URL         Cloud intake HTTPS origin (https://host[:port])
  --ca-file PATH          Trusted CA certificate PEM path
  --code-file PATH        Optional private JSON file with {"code": "..."} (otherwise prompts securely)
  --interval SECONDS      Override reconciliation interval in seconds
  --profile-mode MODE     balanced (default), eco or fast
  --defer-unsupported     Pass --defer-unsupported to the resident collector loop
  --no-run-at-load        Install LaunchAgent with RunAtLoad=false (disable login autostart)
  --start                 Start LaunchAgent immediately after install (requires completed enrollment)
  --skip-enroll           Skip enrollment step and only print enroll guidance
  --dry-run               Print planned actions and validate plist generation without changing files
  -h, --help              Show this help text
EOF
}

die() {
    echo "[error] $*" >&2
    exit 1
}

require_arg() {
    if [ "$#" -lt 2 ] || [ -z "$2" ]; then
        die "Option $1 requires a value"
    fi
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --profile)
            require_arg "$@"
            PROFILE="$2"
            shift 2
            ;;
        --state-dir)
            require_arg "$@"
            STATE_DIR="$2"
            shift 2
            ;;
        --venv-dir)
            require_arg "$@"
            VENV_DIR="$2"
            shift 2
            ;;
        --plist-dir)
            require_arg "$@"
            PLIST_DIR="$2"
            shift 2
            ;;
        --python)
            require_arg "$@"
            PYTHON_BIN="$2"
            shift 2
            ;;
        --reader)
            require_arg "$@"
            READER_BIN="$2"
            shift 2
            ;;
        --account)
            require_arg "$@"
            ACCOUNT="$2"
            shift 2
            ;;
        --probe-talker)
            require_arg "$@"
            PROBE_TALKER="$2"
            shift 2
            ;;
        --url)
            require_arg "$@"
            CLOUD_URL="$2"
            shift 2
            ;;
        --ca-file)
            require_arg "$@"
            CA_FILE="$2"
            shift 2
            ;;
        --code-file)
            require_arg "$@"
            CODE_FILE="$2"
            shift 2
            ;;
        --profile-mode)
            require_arg "$@"
            PROFILE_MODE="$2"
            shift 2
            ;;
        --interval)
            require_arg "$@"
            INTERVAL="$2"
            shift 2
            ;;
        --defer-unsupported)
            DEFER_UNSUPPORTED=1
            shift
            ;;
        --no-run-at-load)
            NO_RUN_AT_LOAD=1
            shift
            ;;
        --start)
            START_AFTER=1
            shift
            ;;
        --skip-enroll)
            SKIP_ENROLL=1
            shift
            ;;
        --dry-run)
            DRY_RUN=1
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            die "Unknown option: $1 (use --help for usage)"
            ;;
    esac
done

case "$PROFILE" in
    ""|*[^A-Za-z0-9._-]*)
        die "Invalid --profile '$PROFILE': use only letters, digits, '.', '_', '-'"
        ;;
esac

PROFILE_BASE="${HOME}/Library/Application Support/w2f-v040-client/profiles/${PROFILE}"
if [ -z "$STATE_DIR" ]; then
    STATE_DIR="${PROFILE_BASE}/state"
fi
if [ -z "$VENV_DIR" ]; then
    VENV_DIR="${PROFILE_BASE}/venv"
fi

case "$STATE_DIR" in
    /*) ;;
    *) die "--state-dir must be an absolute path: $STATE_DIR" ;;
esac
case "$VENV_DIR" in
    /*) ;;
    *) die "--venv-dir must be an absolute path: $VENV_DIR" ;;
esac
case "$PLIST_DIR" in
    /*) ;;
    *) die "--plist-dir must be an absolute path: $PLIST_DIR" ;;
esac

if [ "$VENV_DIR" = "$STATE_DIR" ] || [ "${VENV_DIR#${STATE_DIR}/}" != "$VENV_DIR" ]; then
    die "--venv-dir must not be inside --state-dir (Collector.initialize requires an unused state path)"
fi

SERVICE_DIR="$(dirname "$STATE_DIR")/$(basename "$STATE_DIR")-service"
VENV_PYTHON="${VENV_DIR}/bin/python3"
LABEL="com.w2f.client.${PROFILE}"

python_ge_310() {
    "$1" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)' >/dev/null 2>&1
}

abs_no_resolve() {
    case "$1" in
        /*) printf '%s\n' "$1" ;;
        *)
            local resolved=""
            resolved="$(command -v "$1" 2>/dev/null || true)"
            if [ -n "$resolved" ]; then
                printf '%s\n' "$resolved"
            else
                printf '%s/%s\n' "$(pwd -P)" "$1"
            fi
            ;;
    esac
}

echo "=== [1/5] Checking macOS environment, Python 3.10+, and rion-wechat-cli ==="
OS_NAME="$(uname -s)"
if [ "$OS_NAME" != "Darwin" ]; then
    if [ "$DRY_RUN" -eq 1 ]; then
        echo "[warn] Current OS is $OS_NAME (LaunchAgent runtime targets macOS Darwin)"
    else
        die "Mac installer requires macOS (Darwin); current OS is $OS_NAME"
    fi
fi

if [ -n "$PYTHON_BIN" ]; then
    PYTHON_BIN="$(abs_no_resolve "$PYTHON_BIN")"
    if [ ! -x "$PYTHON_BIN" ]; then
        die "Python interpreter is not executable: $PYTHON_BIN"
    fi
    if ! python_ge_310 "$PYTHON_BIN"; then
        die "Python 3.10+ is required; found unsupported version at $PYTHON_BIN"
    fi
else
    for candidate in "$(command -v python3 2>/dev/null || true)" "/opt/homebrew/bin/python3" "/usr/local/bin/python3" "/usr/bin/python3"; do
        if [ -n "$candidate" ] && [ -x "$candidate" ] && python_ge_310 "$candidate"; then
            PYTHON_BIN="$candidate"
            break
        fi
    done
    if [ -z "$PYTHON_BIN" ]; then
        die "Could not find Python 3.10+. Install Python 3.10+ or pass --python /path/to/python3"
    fi
fi
PY_VER="$("$PYTHON_BIN" -c 'import platform; print(platform.python_version())')"
echo "  Python: ${PYTHON_BIN} (${PY_VER})"

if [ -n "$READER_BIN" ]; then
    READER_BIN="$(abs_no_resolve "$READER_BIN")"
    if [ ! -x "$READER_BIN" ]; then
        die "Reader executable not found or not executable: $READER_BIN"
    fi
else
    for candidate in \
        "$(command -v rion-wechat-cli 2>/dev/null || true)" \
        "${HOME}/.local/bin/rion-wechat-cli" \
        "/opt/homebrew/bin/rion-wechat-cli" \
        "/usr/local/bin/rion-wechat-cli"; do
        if [ -n "$candidate" ] && [ -x "$candidate" ]; then
            READER_BIN="$candidate"
            break
        fi
    done
fi

if [ -z "$READER_BIN" ]; then
    if [ "$DRY_RUN" -eq 1 ]; then
        echo "  [warn] rion-wechat-cli not found in PATH or ~/.local/bin (continuing because --dry-run is set)"
    else
        die "rion-wechat-cli not found. Install rion-wechat-cli (and scripts/install_reader_sync.py) or pass --reader PATH"
    fi
else
    echo "  Reader: ${READER_BIN}"
fi

echo "=== [2/5] Preparing isolated Python venv ==="
if [ -x "$VENV_PYTHON" ]; then
    echo "  Reusing existing venv: ${VENV_DIR}"
    ACTIVE_PYTHON="$VENV_PYTHON"
elif [ "$DRY_RUN" -eq 1 ]; then
    echo "  [dry-run] Would create venv: ${PYTHON_BIN} -m venv \"${VENV_DIR}\""
    ACTIVE_PYTHON="$PYTHON_BIN"
else
    mkdir -p "$(dirname "$VENV_DIR")"
    "$PYTHON_BIN" -m venv "$VENV_DIR"
    ACTIVE_PYTHON="$VENV_PYTHON"
    echo "  Created isolated venv: ${VENV_DIR}"
fi

echo "=== [3/5] Checking device enrollment ==="
ENROLLED=0
if [ -f "${STATE_DIR}/cloud.json" ]; then
    ENROLLED=1
    echo "  Existing cloud credentials detected at ${STATE_DIR}/cloud.json; preserving device identity and queue."
elif [ "$SKIP_ENROLL" -eq 1 ]; then
    echo "  Skipping enrollment (--skip-enroll). Run enroll before starting collection:"
    echo "    cd \"${REPO_ROOT}\" && \"${VENV_PYTHON}\" -m client --state-dir \"${STATE_DIR}\" enroll \\"
    echo "      --reader \"\${READER_BIN:-rion-wechat-cli}\" --account <ACCOUNT> --probe-talker <TALKER> --url <HTTPS_URL> --ca-file <CA_PEM>"
elif [ -n "$ACCOUNT" ] && [ -n "$PROBE_TALKER" ] && [ -n "$CLOUD_URL" ] && [ -n "$CA_FILE" ]; then
    if [ -z "$READER_BIN" ]; then
        die "Enrollment requires a valid --reader / rion-wechat-cli executable"
    fi
    if [ "$DRY_RUN" -eq 1 ]; then
        echo "  [dry-run] Would run one-time enrollment for account '${ACCOUNT}' into '${STATE_DIR}'"
    else
        ENROLL_ARGS=(
            "$ACTIVE_PYTHON" -m client --state-dir "$STATE_DIR" enroll
            --reader "$READER_BIN"
            --account "$ACCOUNT"
            --probe-talker "$PROBE_TALKER"
            --url "$CLOUD_URL"
            --ca-file "$CA_FILE"
        )
        if [ -n "$CODE_FILE" ]; then
            ENROLL_ARGS+=(--code-file "$CODE_FILE")
        fi
        (cd "$REPO_ROOT" && "${ENROLL_ARGS[@]}")
        ENROLLED=1
    fi
else
    echo "  Enrollment parameters not provided yet. Next, ask your admin for a one-time enrollment code and run:"
    echo "    cd \"${REPO_ROOT}\" && \"${VENV_PYTHON}\" -m client --state-dir \"${STATE_DIR}\" enroll \\"
    echo "      --reader \"${READER_BIN:-/path/to/rion-wechat-cli}\" --account <ACCOUNT> --probe-talker <TALKER> --url <HTTPS_URL> --ca-file <CA_PEM>"
fi

echo "=== [4/5] Installing LaunchAgent (${LABEL}) ==="
INSTALL_ARGS=(
    "$ACTIVE_PYTHON" -m client --state-dir "$STATE_DIR" mac install
    --profile "$PROFILE"
    --service-dir "$SERVICE_DIR"
    --plist-dir "$PLIST_DIR"
    --working-dir "$REPO_ROOT"
    --python "$VENV_PYTHON"
    --profile-mode "$PROFILE_MODE"
)
if [ -n "$INTERVAL" ]; then
    INSTALL_ARGS+=(--interval "$INTERVAL")
fi
if [ "$DEFER_UNSUPPORTED" -eq 1 ]; then
    INSTALL_ARGS+=(--defer-unsupported)
fi
if [ "$NO_RUN_AT_LOAD" -eq 1 ]; then
    INSTALL_ARGS+=(--no-run-at-load)
fi
if [ "$DRY_RUN" -eq 1 ]; then
    INSTALL_ARGS+=(--dry-run)
fi
(cd "$REPO_ROOT" && "${INSTALL_ARGS[@]}")

if [ "$START_AFTER" -eq 1 ]; then
    if [ "$DRY_RUN" -eq 1 ]; then
        echo "  [dry-run] Would run: \"${VENV_PYTHON}\" -m client --state-dir \"${STATE_DIR}\" mac start --profile \"${PROFILE}\" --service-dir \"${SERVICE_DIR}\" --plist-dir \"${PLIST_DIR}\""
    elif [ "$ENROLLED" -eq 1 ]; then
        (cd "$REPO_ROOT" && "$ACTIVE_PYTHON" -m client --state-dir "$STATE_DIR" mac start \
            --profile "$PROFILE" --service-dir "$SERVICE_DIR" --plist-dir "$PLIST_DIR")
    else
        echo "  [warn] Enrollment is incomplete; skipping 'mac start' until enroll completes."
    fi
fi

echo "=== [5/5] Running sanitized diagnostics (doctor) ==="
DOCTOR_ARGS=(
    "$ACTIVE_PYTHON" -m client --state-dir "$STATE_DIR" mac doctor
    --profile "$PROFILE"
    --service-dir "$SERVICE_DIR"
    --plist-dir "$PLIST_DIR"
)
if [ -n "$READER_BIN" ]; then
    DOCTOR_ARGS+=(--reader "$READER_BIN")
fi
if [ "$DRY_RUN" -eq 1 ]; then
    (cd "$REPO_ROOT" && "${DOCTOR_ARGS[@]}") || true
else
    (cd "$REPO_ROOT" && "${DOCTOR_ARGS[@]}")
fi

echo ""
echo "=== Install Summary ==="
echo "  Profile:      ${PROFILE}"
echo "  LaunchAgent:  ${LABEL} (${PLIST_DIR}/${LABEL}.plist)"
echo "  Repo Root:    ${REPO_ROOT}"
echo "  Venv Python:  ${VENV_PYTHON}"
echo "  State Dir:    ${STATE_DIR}"
echo "  Service Dir:  ${SERVICE_DIR} (logs: ${SERVICE_DIR}/logs)"
echo ""
echo "Common commands:"
echo "  Status:    cd \"${REPO_ROOT}\" && \"${VENV_PYTHON}\" -m client --state-dir \"${STATE_DIR}\" mac status --profile \"${PROFILE}\" --plist-dir \"${PLIST_DIR}\""
echo "  Start:     cd \"${REPO_ROOT}\" && \"${VENV_PYTHON}\" -m client --state-dir \"${STATE_DIR}\" mac start --profile \"${PROFILE}\" --plist-dir \"${PLIST_DIR}\""
echo "  Stop:      cd \"${REPO_ROOT}\" && \"${VENV_PYTHON}\" -m client --state-dir \"${STATE_DIR}\" mac stop --profile \"${PROFILE}\" --plist-dir \"${PLIST_DIR}\""
echo "  Autostart: cd \"${REPO_ROOT}\" && \"${VENV_PYTHON}\" -m client --state-dir \"${STATE_DIR}\" mac autostart --disable --profile \"${PROFILE}\" --plist-dir \"${PLIST_DIR}\""
echo "  Doctor:    cd \"${REPO_ROOT}\" && \"${VENV_PYTHON}\" -m client --state-dir \"${STATE_DIR}\" mac doctor --json --profile \"${PROFILE}\" --plist-dir \"${PLIST_DIR}\""
echo "  Uninstall: cd \"${REPO_ROOT}\" && \"${VENV_PYTHON}\" -m client --state-dir \"${STATE_DIR}\" mac uninstall --profile \"${PROFILE}\" --plist-dir \"${PLIST_DIR}\""
