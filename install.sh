#!/usr/bin/env bash
#
# install.sh — Create a new Obsidian Brain vault.
#
# One-liner:
#   bash <(curl -fsSL https://raw.githubusercontent.com/rob-morris/obsidian-brain/main/install.sh)
#
# From a clone:
#   bash install.sh ~/my-brain
#   bash install.sh --skip-mcp ~/my-brain       # skip MCP registration only
#   bash install.sh --skip-cli ~/my-brain
#   bash install.sh --system ~/my-brain          # install brain CLI to /usr/local/bin
#   bash install.sh --enable-semantic ~/my-brain
#   bash install.sh --non-interactive ~/my-brain
#   bash install.sh              # prompts for path
#
# Uninstall:
#   bash install.sh --uninstall ~/my-brain
#
# What it does:
#   1. Clones the repo to a temp directory (or uses existing clone)
#   2. Copies template-vault to your chosen location
#   3. Copies brain-core into the vault as .brain-core
#   4. Installs Python dependencies into the central managed runtime under ~/.brain/venvs/
#   5. Registers the Brain MCP server for Claude Code, Codex and Grok (unless skipped)
#   6. Optionally delegates semantic setup to configure.py
#   7. Installs the `brain` CLI to ~/.local/bin (or /usr/local/bin with --system) unless --skip-cli
#
# Requirements: git, python3 (basic preflight), python3.12+ for upgrade + MCP setup
# Safe to re-run with a new path.

set -euo pipefail

# ---------------------------------------------------------------------------
# Stdin check — detect curl | bash (stdin is not a terminal)
# ---------------------------------------------------------------------------

HAS_NON_INTERACTIVE=false
HAS_LEGACY_FORCE=false
for arg in "$@"; do
    case "$arg" in
        --non-interactive)
            HAS_NON_INTERACTIVE=true
            ;;
        --force|-f)
            HAS_LEGACY_FORCE=true
            ;;
    esac
done

if [ "$HAS_LEGACY_FORCE" = true ]; then
    printf '\033[31mError: --force has been renamed to --non-interactive.\033[0m\n' >&2
    printf '\n' >&2
    printf '  Use this instead:\n' >&2
    printf '\n' >&2
    printf '    bash install.sh --non-interactive /path/to/brain\n' >&2
    printf '\n' >&2
    exit 1
fi

if [ ! -t 0 ] && [ "$HAS_NON_INTERACTIVE" != true ]; then
    printf '\033[31mError: stdin is not a terminal.\033[0m\n' >&2
    printf '\n' >&2
    printf '  It looks like you piped this script (curl ... | bash).\n' >&2
    printf '  Use this instead:\n' >&2
    printf '\n' >&2
    printf '    bash <(curl -fsSL https://raw.githubusercontent.com/rob-morris/obsidian-brain/main/install.sh)\n' >&2
    printf '\n' >&2
    printf '  Or pass --non-interactive to skip all prompts:\n' >&2
    printf '\n' >&2
    printf '    bash <(curl -fsSL https://raw.githubusercontent.com/rob-morris/obsidian-brain/main/install.sh) --non-interactive /path/to/brain\n' >&2
    printf '\n' >&2
    exit 1
fi

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

info()  { printf '  %s\n' "$*" >&2; }
step()  { printf '\n\033[1m▸ %s\033[0m\n' "$*" >&2; }
err()   { printf '\033[31mError: %s\033[0m\n' "$*" >&2; exit 1; }
warn()  { printf '\033[33mWarning: %s\033[0m\n' "$*" >&2; }

# Parse flags and positional path from arguments
parse_flags() {
    ORIGINAL_ARGS=("$@")
    RELEASE_VERSION=""
    REPLACE_CLI=false
    local expect_version=false
    NON_INTERACTIVE=false
    SKIP_MCP=false
    SKIP_CLI=false
    INSTALL_SYSTEM=false
    ENABLE_SEMANTIC=false
    ACKNOWLEDGE_GLOBAL_CLI_CUTOVER=false
    STALE_BRAIN_EXCLUSIONS=()
    BRAIN_ID=""
    MCP_CLIENT=""
    APPROVAL_CLIENT=""
    APPROVAL_SCOPE=""
    APPROVAL_SURFACES=""
    APPROVAL_ARGS=()
    local expect_approval=""
    local has_approval=false
    VAULT_PATH=""
    local expect_id=false
    local expect_client=false
    local expect_stale_exclusion=false
    for arg in "$@"; do
        if [ "$expect_version" = true ]; then
            RELEASE_VERSION="$arg"
            expect_version=false
            continue
        fi
        if [ -n "$expect_approval" ]; then
            case "$expect_approval" in
                --approval-client) APPROVAL_CLIENT="$arg" ;;
                --approval-scope) APPROVAL_SCOPE="$arg" ;;
                --approvals) APPROVAL_SURFACES="$arg" ;;
            esac
            expect_approval=""
            continue
        fi
        if [ "$expect_client" = true ]; then
            MCP_CLIENT="$arg"
            expect_client=false
            continue
        fi
        if [ "$expect_id" = true ]; then
            BRAIN_ID="$arg"
            expect_id=false
            continue
        fi
        if [ "$expect_stale_exclusion" = true ]; then
            STALE_BRAIN_EXCLUSIONS+=("$arg")
            expect_stale_exclusion=false
            continue
        fi
        case "$arg" in
            --approvals|--approval-client|--approval-scope)
                has_approval=true
                expect_approval="$arg"
                ;;
            --client)
                expect_client=true
                ;;
            --non-interactive)
                NON_INTERACTIVE=true
                ;;
            --force|-f)
                err "--force has been renamed to --non-interactive."
                ;;
            --skip-mcp|--no-mcp)
                SKIP_MCP=true
                ;;
            --skip-cli|--no-cli)
                SKIP_CLI=true
                ;;
            --version)
                expect_version=true
                ;;
            --replace-cli)
                REPLACE_CLI=true
                ;;
            --system)
                INSTALL_SYSTEM=true
                ;;
            --enable-semantic)
                ENABLE_SEMANTIC=true
                ;;
            --acknowledge-global-cli-cutover)
                ACKNOWLEDGE_GLOBAL_CLI_CUTOVER=true
                ;;
            --exclude-stale-brain)
                expect_stale_exclusion=true
                ;;
            --id)
                # Next arg is the Brain ID value.
                expect_id=true
                ;;
            *)
                VAULT_PATH="$arg"
                ;;
        esac
    done
    if [ "$SKIP_CLI" = true ] && [ "$REPLACE_CLI" = true ]; then
        err "--skip-cli and --replace-cli cannot be combined."
    fi
    [ "$expect_version" = false ] || err "--version requires latest or an exact X.Y.Z."
    [ "$expect_stale_exclusion" = false ] || err "--exclude-stale-brain requires a Brain ID."
    [ -z "$expect_approval" ] || err "$expect_approval requires a value."
    if [ "$has_approval" = true ]; then
        [ -n "$APPROVAL_CLIENT" ] && [ -n "$APPROVAL_SCOPE" ] && [ -n "$APPROVAL_SURFACES" ] ||
            err "Approval opt-in requires --approval-client, --approval-scope and --approvals."
        case "$APPROVAL_CLIENT" in
            codex|claude|all) ;; *) err "Unknown approval client: $APPROVAL_CLIENT" ;;
        esac
        case "$APPROVAL_SCOPE" in
            user|project|local) ;; *) err "Unknown approval scope: $APPROVAL_SCOPE" ;;
        esac
        case "$APPROVAL_SURFACES" in
            mcp|cli|both) ;; *) err "Unknown approval surfaces: $APPROVAL_SURFACES" ;;
        esac
        APPROVAL_ARGS=(--approval-client "$APPROVAL_CLIENT" --approval-scope "$APPROVAL_SCOPE" --approvals "$APPROVAL_SURFACES")
    fi
}

configure_existing_approvals() {
    [ -n "$APPROVAL_SURFACES" ] || return 0
    [ -n "$PYTHON" ] || err "Python 3.12+ is required to configure approvals."
    local surfaces=("$APPROVAL_SURFACES")
    if [ "$APPROVAL_SURFACES" = "both" ]; then
        surfaces=(mcp cli)
    fi
    step "Configuring requested client approvals"
    "$PYTHON" "$REPO_DIR/src/brain-core/scripts/configure.py" approvals \
        --client "$APPROVAL_CLIENT" --scope "$APPROVAL_SCOPE" \
        --workspace "$VAULT_PATH" --surfaces "${surfaces[@]}"
}

# upgrade.py argv for this invocation; the same options drive the equal-version
# preview and the real run, so a preview can never be refused for options the
# run would have carried.
build_upgrade_cmd() {
    upgrade_cmd=(
        "$PYTHON"
        "$REPO_DIR/src/brain-core/scripts/upgrade.py"
        --source "$REPO_DIR/src/brain-core"
        --vault "$VAULT_PATH"
    )
    if [ "$REPLACE_CLI" = true ]; then
        upgrade_cmd+=(--replace-cli)
    fi
    if [ "$SKIP_CLI" = true ]; then
        upgrade_cmd+=(--skip-cli)
    fi
    if [ "$NON_INTERACTIVE" = true ]; then
        upgrade_cmd+=(--unattended)
    fi
    build_cutover_consent
    upgrade_cmd+=(${CUTOVER_CONSENT[@]+"${CUTOVER_CONSENT[@]}"})
}

# The same refresh consent drives the CLI refresh and the upgrade route.
build_cutover_consent() {
    CUTOVER_CONSENT=()
    if [ "$ACKNOWLEDGE_GLOBAL_CLI_CUTOVER" = true ]; then
        CUTOVER_CONSENT+=(--acknowledge-global-cli-cutover)
    fi
    # Bash 3.2 (the macOS system shell) treats "${empty_array[@]}" as an
    # unbound variable under `set -u`. The `+` form expands to zero arguments
    # when no exclusions were supplied while preserving spaces in populated
    # entries.
    for stale_brain_id in ${STALE_BRAIN_EXCLUSIONS[@]+"${STALE_BRAIN_EXCLUSIONS[@]}"}; do
        CUTOVER_CONSENT+=(--exclude-stale-brain "$stale_brain_id")
    done
}

# Expand ~ and resolve to absolute path
resolve_path() {
    local p="${1/#\~/$HOME}"
    if [ -d "$(dirname "$p")" ]; then
        p="$(cd "$(dirname "$p")" && pwd)/$(basename "$p")"
    fi
    printf '%s' "$p"
}

is_semver() {
    [[ "$1" =~ ^[0-9]+(\.[0-9]+)*$ ]]
}

compare_versions() {
    local IFS=.
    local left=($1)
    local right=($2)
    local left_len=${#left[@]}
    local right_len=${#right[@]}
    local len=$left_len
    local i left_part right_part

    if [ "$right_len" -gt "$len" ]; then
        len=$right_len
    fi

    for (( i=0; i<len; i++ )); do
        left_part=${left[i]:-0}
        right_part=${right[i]:-0}
        if (( 10#$left_part > 10#$right_part )); then
            return 1
        fi
        if (( 10#$left_part < 10#$right_part )); then
            return 2
        fi
    done

    return 0
}

print_semantic_retry_hint() {
    local vault_path="$1"
    local python_cmd="$2"
    info "  \"$python_cmd\" \"$vault_path/.brain-core/scripts/configure.py\" semantic --enable --vault \"$vault_path\""
}

# Locate Python 3.12+ on PATH. On success sets _PY312_PATH and _PY312_VERSION.
find_python_312() {
    _PY312_PATH=""
    _PY312_VERSION=""
    local candidate path ver major minor
    for candidate in \
        python3.13 \
        python3.12 \
        /opt/homebrew/bin/python3.13 \
        /opt/homebrew/bin/python3.12 \
        /usr/local/bin/python3.13 \
        /usr/local/bin/python3.12 \
        python3; do
        if [[ "$candidate" == */* ]]; then
            path="$candidate"
            [ -x "$path" ] || continue
        else
            path=$(command -v "$candidate" 2>/dev/null) || continue
        fi
        ver=$("$path" -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")' 2>/dev/null) || continue
        major=$(echo "$ver" | cut -d. -f1)
        minor=$(echo "$ver" | cut -d. -f2)
        if [ "$major" -gt 3 ] || { [ "$major" -eq 3 ] && [ "$minor" -ge 12 ]; }; then
            _PY312_PATH="$path"
            _PY312_VERSION="$ver"
            return 0
        fi
    done
    return 1
}

spin() {
    local msg="$1"; shift
    local frames='⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏'
    local pid time_str
    local start_time=$SECONDS

    _elapsed() {
        local e=$(( SECONDS - start_time ))
        if [ $e -ge 5 ]; then time_str=" (${e}s)"; else time_str=""; fi
    }

    local errlog
    errlog=$(mktemp)
    "$@" 2>"$errlog" &
    pid=$!

    while kill -0 "$pid" 2>/dev/null; do
        _elapsed
        for (( i=0; i<${#frames}; i++ )); do
            printf '\r  \033[36m%s\033[0m %s\033[2m%s\033[0m' "${frames:$i:1}" "$msg" "$time_str" >&2
            sleep 0.08
            kill -0 "$pid" 2>/dev/null || break
        done
    done

    wait "$pid"
    local exit_code=$?
    _elapsed
    if [ $exit_code -eq 0 ]; then
        printf '\r  \033[32m✓\033[0m %s\033[2m%s\033[0m\n' "$msg" "$time_str" >&2
    else
        printf '\r  \033[31m✗\033[0m %s\033[2m%s\033[0m\n' "$msg" "$time_str" >&2
        if [ -s "$errlog" ]; then
            printf '    \033[31m%s\033[0m\n' "$(head -5 "$errlog")" >&2
        fi
    fi
    rm -f "$errlog"
    return $exit_code
}

# Find a Python that can actually run the target script. Probes by invoking
# `<python> <script> <probe-arg>` rather than just `-c 'pass'` — the weaker
# probe only proves the interpreter can start, not that it can import the
# script's dependencies. A stub or stripped interpreter that succeeds on
# `pass` can still fail on `import _common` (or any modern-Python feature
# the script relies on). Probing with the actual call shape eliminates that
# false-positive class. The default probe arg is `--list`, which every
# registry-style helper supports and which is read-only.
find_python_for_script() {
    local script="$1"
    local probe_arg="${2:---list}"
    local candidate path
    for candidate in python3.13 python3.12 python3 python; do
        path=$(command -v "$candidate" 2>/dev/null) || continue
        if "$path" "$script" "$probe_arg" >/dev/null 2>&1; then
            printf '%s\n' "$path"
            return 0
        fi
    done
    return 1
}

# Best-effort vault registry update. Never blocks install.
#
# Prefers the version-probed `_PY312_PATH` when available — that's the
# canonical interpreter the rest of the install/upgrade flow uses. Falls back
# to any Python that can actually execute `vault_registry.py` (probed via
# `--list`) because the script is stdlib + `_common`-only; a 3.10/3.11 host
# still gets its registry updated even though it lacks the 3.12 floor
# everything else enforces. The probe matches the actual invocation shape we're about to
# make, so we never accept an interpreter that can start but cannot import
# the script's dependencies.
#
# Bare `python3` is never invoked directly: on machines where `python3` is an
# asdf shim with no configured version the shim fails to run anything, the
# registry update silently no-ops, and the resulting registry drift makes the
# "last vault" uninstall hint and `brain doctor` cross-vault discovery wrong.
registry_update() {
    local action="$1"
    local path="$2"
    local script="${3:-$REPO_DIR/src/brain-core/scripts/vault_registry.py}"
    [ -f "$script" ] || return 0
    local py="${_PY312_PATH:-}"
    if [ -z "$py" ]; then
        if ! py=$(find_python_for_script "$script"); then
            warn "Brain registry update skipped: no Python could run vault_registry.py."
            info "Register this Brain once a Python 3.12+ interpreter is available:"
            info "  brain register --request-json '{\"vault_root\":\"$path\"}'"
            return 0
        fi
    fi
    local registry_output
    if ! registry_output=$("$py" "$script" "$action" "$path" 2>&1); then
        warn "Brain registry update did not complete."
        info "$registry_output"
    fi
}

# Print the path of the single non-stale registered vault, or empty.
# Reads the registry directly — no dependency on $REPO_DIR.
# Vault-root check must stay in sync with Python's _common.is_vault_root:
# a dir is a vault if it has .brain-core/VERSION (modern), AGENTS.md
# (canonical bootstrap), or Agents.md (legacy bootstrap).
registry_single_valid_vault() {
    local config_home="${XDG_CONFIG_HOME:-$HOME/.config}"
    local registry="$config_home/brain/vaults"
    [ -f "$registry" ] || return 0
    local valid_count=0
    local valid_path=""
    local alias path
    while IFS=$'\t' read -r alias path; do
        case "$alias" in ''|\#*) continue ;; esac
        # Defensive CR strip in case the file was edited on Windows.
        path="${path%$'\r'}"
        [ -z "$path" ] && continue
        if [ -d "$path" ] && { [ -f "$path/.brain-core/VERSION" ] || [ -f "$path/AGENTS.md" ] || [ -f "$path/Agents.md" ]; }; then
            valid_count=$((valid_count + 1))
            valid_path="$path"
        fi
    done < "$registry"
    if [ "$valid_count" -eq 1 ]; then
        printf '%s' "$valid_path"
    fi
}

# ---------------------------------------------------------------------------
# Uninstall
# ---------------------------------------------------------------------------

if [ "${1:-}" = "--uninstall" ]; then
    shift
    parse_flags "$@"

    if [ -z "$VAULT_PATH" ]; then
        if [ "$NON_INTERACTIVE" = true ]; then
            err "Path is required with --non-interactive. Usage: bash install.sh --uninstall --non-interactive /path/to/vault"
        fi
        printf 'Which vault? Path: ' >&2
        read -r VAULT_PATH
        [ -z "$VAULT_PATH" ] && err "No path provided."
    fi

    VAULT_PATH="$(resolve_path "$VAULT_PATH")"

    [ -d "$VAULT_PATH" ] || err "Directory not found: $VAULT_PATH"
    [ -d "$VAULT_PATH/.brain-core" ] || err "Not a brain vault (no .brain-core/ found): $VAULT_PATH"

    step "Uninstalling the brain from $VAULT_PATH"
    printf '\n'
    printf '  \033[1mThis will uninstall the brain from your Obsidian vault.\033[0m\n' >&2
    info "Your notes and other files will not be affected."
    printf '\n'
    info "The uninstall will remove the following brain files only:"
    printf '\n'
    info "  - .brain-core/  (brain engine)"
    info "  - .brain/       (compiled data, caches)"
    info "  - .venv/        (legacy Python virtual environment, if present)"
    info "  - Brain bootstrap line in CLAUDE.md (deletes the file only if it becomes empty)"
    info "  - recorded Brain-managed project MCP entries in .mcp.json / .codex/config.toml / .grok/config.toml"
    info "  - recorded Brain-managed Claude local MCP state in .claude/"
    printf '\n'
    info "Brain runtimes at ~/.brain/venvs/ are kept — they may be shared with other vaults."
    info "The brain CLI binary (e.g. ~/.local/bin/brain) is kept — other vaults may rely on it."
    printf '\n'
    info "User-scope Claude/Codex/Grok cleanup is explicit and is not run automatically."
    info "User-scope registrations are shared and retained. To remove them explicitly:"
    info "  python3 \"$VAULT_PATH/.brain-core/scripts/configure.py\" mcp --vault \"$VAULT_PATH\" --user --client all --remove"

    if [ "$NON_INTERACTIVE" = false ]; then
        printf '\n' >&2
        printf '  Remove brain system files from \033[1m%s\033[0m? [Y/n]: ' "$VAULT_PATH" >&2
        read -r confirm
        if [ -n "$confirm" ] && [ "$confirm" != "y" ] && [ "$confirm" != "Y" ]; then
            printf '\n\033[1;32m━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\033[0m\n\n' >&2
            printf '  \033[1;32m✓ Uninstall cancelled. No changes made.\033[0m\n' >&2
            printf '  You clearly still have a brain.\n' >&2
            printf '\n\033[1;32m━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\033[0m\n\n' >&2
            exit 0
        fi
    fi
    MCP_CLEANUP_CLI="$(command -v brain || true)"
    installer_directory="$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
    if [ -f "$installer_directory/cli/_local_cli/main.py" ]; then
        MCP_CLEANUP_CLI="$installer_directory/cli/brain"
    fi
    [ -n "$MCP_CLEANUP_CLI" ] || err "Install Brain CLI 4+ before uninstalling; registration cleanup must be verified."
    cleanup_version="$("$MCP_CLEANUP_CLI" --version)"
    case "$cleanup_version" in
        "brain 0."*|"brain 1."*|"brain 2."*|"brain 3."*)
            err "Upgrade the Brain CLI before uninstalling; this CLI cannot clean canonical registrations."
            ;;
    esac
    if ! "$MCP_CLEANUP_CLI" uninstall --vault "$VAULT_PATH" --request-json '{}' --json; then
        err "Uninstall stopped. Resolve the reported registration/migration conflict and rerun; no further deletion was attempted."
    fi
    info "Shared user MCP registrations, the CLI and managed runtimes are retained."
    info "Use brain doctor and brain runtime remove-orphans for reference-aware runtime maintenance."
    if [ "$NON_INTERACTIVE" = false ]; then
        printf '\n' >&2
        printf '  Also delete the Obsidian vault and all data at \033[1m%s\033[0m? [y/N]: ' "$VAULT_PATH" >&2
        read -r delete_all
        if [ "$delete_all" = "y" ] || [ "$delete_all" = "Y" ]; then
            # Count user artefacts (markdown files outside system directories)
            artefact_count=$(find "$VAULT_PATH" \
                -path "$VAULT_PATH/.brain-core" -prune -o \
                -path "$VAULT_PATH/.brain" -prune -o \
                -path "$VAULT_PATH/.venv" -prune -o \
                -path "$VAULT_PATH/.obsidian" -prune -o \
                -path "$VAULT_PATH/_Config" -prune -o \
                -path "$VAULT_PATH/_Assets" -prune -o \
                -path "$VAULT_PATH/.pytest_cache" -prune -o \
                -name '*.md' -type f -print 2>/dev/null | wc -l | tr -d ' ')
            printf '\n' >&2
            printf '\033[1;31m  PERMANENTLY DELETE everything in %s, not just the brain.\033[0m\n' "$VAULT_PATH" >&2
            if [ "$artefact_count" -gt 0 ] 2>/dev/null; then
                info "That's ~$artefact_count artefacts — notes, projects, documents, and Obsidian settings."
            else
                info "This includes all notes, projects, documents, and Obsidian settings."
            fi
            printf '\033[1;31m  This cannot be undone.\033[0m Not even by your agent.\n' >&2
            printf '\n' >&2
            printf '  Type "farewell, cruel world" to confirm: ' >&2
            read -r confirm_all
            if [ "$confirm_all" = "farewell, cruel world" ]; then
                rm -rf "$VAULT_PATH"
                info "Deleted $VAULT_PATH"
            else
                info "Good call. Your data lives on, brain-free and care-free."
            fi
        fi
    fi

    printf '\n\033[1;32m━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\033[0m\n\n'
    printf '  \033[1;32m✓ Your brain has been removed. Hopefully just this one.\033[0m\n'
    printf '\n\033[1;32m━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\033[0m\n\n'
    exit 0
fi

# ---------------------------------------------------------------------------
# Preflight checks
# ---------------------------------------------------------------------------

parse_flags "$@"

step "Checking prerequisites"

command -v git >/dev/null 2>&1 || err "git is required. Install it and try again."
command -v python3 >/dev/null 2>&1 || err "python3 is required. Install it and try again."

# Find Python 3.12+ for installer-managed upgrade + MCP setup
find_python_312 || true
PYTHON="$_PY312_PATH"
py_version="$_PY312_VERSION"

if [ -n "$PYTHON" ]; then
    printf '  \033[1mgit\033[0m ✓  \033[1mpython %s\033[0m ✓  \033[1mfrontal lobe\033[0m (recommended but not required) ✓\n' "$py_version" >&2
else
    py_version=$(python3 -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")' 2>/dev/null || echo "?")
    printf '  \033[1mgit\033[0m ✓  \033[1mpython %s\033[0m ✓  \033[1mfrontal lobe\033[0m (recommended but not required) ✓\n' "$py_version" >&2
    printf '  \033[33mNote: Python 3.12+ not found. Install and upgrade need it (the managed runtime and MCP setup run on it); install it, then rerun.\033[0m\n' >&2
    info "Install later with: brew install python@3.12"
fi

# ---------------------------------------------------------------------------
# Vault path
# ---------------------------------------------------------------------------

if [ -z "$VAULT_PATH" ]; then
    if [ "$NON_INTERACTIVE" = true ]; then
        VAULT_PATH="$(pwd)"
    else
        DEFAULT_PATH="$(pwd)"
        REGISTERED_VAULT="$(registry_single_valid_vault)"
        if [ -n "$REGISTERED_VAULT" ]; then
            printf '\n  Found a registered brain at \033[1m%s\033[0m\n' "$REGISTERED_VAULT" >&2
            printf '  Upgrade it, or enter a different path? [%s]: ' "$REGISTERED_VAULT" >&2
            read -r VAULT_PATH
            [ -z "$VAULT_PATH" ] && VAULT_PATH="$REGISTERED_VAULT"
        else
            printf '\nWhere should your brain live? [%s]: ' "$DEFAULT_PATH" >&2
            read -r VAULT_PATH
            [ -z "$VAULT_PATH" ] && VAULT_PATH="$DEFAULT_PATH"
        fi
    fi
fi

VAULT_PATH="$(resolve_path "$VAULT_PATH")"

# Detect if we're running from inside an existing clone (used for safety check + clone step)
SCRIPT_DIR=""
if [ -n "${BASH_SOURCE[0]:-}" ] && [ "${BASH_SOURCE[0]}" != "bash" ]; then
    SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" 2>/dev/null && pwd)" || true
fi

# Guard against dangerous target paths
case "$VAULT_PATH" in
    /|/usr|/usr/*|/bin|/sbin|/etc|/var|/tmp|/System|/Library)
        err "Refusing to install into system directory: $VAULT_PATH" ;;
esac
if [ "$VAULT_PATH" = "$HOME" ]; then
    err "Refusing to install into your home directory. Choose a subdirectory."
fi
# Prevent installing into the source repo itself
if [ -n "${SCRIPT_DIR:-}" ] && [ "$VAULT_PATH" = "$SCRIPT_DIR" ]; then
    err "Cannot install into the source repo. Choose a different path."
fi
# Ensure parent directory exists (vault dir itself will be created)
VAULT_PARENT="$(dirname "$VAULT_PATH")"
if [ ! -d "$VAULT_PARENT" ]; then
    err "Parent directory does not exist: $VAULT_PARENT"
fi

UPGRADE_MODE=false
EXISTING_VAULT=false
EXISTING_VERSION=""
if [ -d "$VAULT_PATH/.brain-core" ]; then
    EXISTING_VERSION=$(cat "$VAULT_PATH/.brain-core/VERSION" 2>/dev/null || echo "unknown")
elif [ -d "$VAULT_PATH" ] && [ -n "$(ls -A "$VAULT_PATH" 2>/dev/null)" ]; then
    # Non-empty directory without brain-core — install brain-core only, not the template
    EXISTING_VAULT=true
    if [ -d "$VAULT_PATH/.obsidian" ]; then
        printf '\n  Existing Obsidian vault detected at \033[1m%s\033[0m\n' "$VAULT_PATH" >&2
    else
        printf '\n  Existing directory detected at \033[1m%s\033[0m\n' "$VAULT_PATH" >&2
    fi
    info "Will install brain-core and config only (your existing files won't be touched)."
fi

# ---------------------------------------------------------------------------
# Clone repo (to temp dir if running via curl or outside a clone)
# ---------------------------------------------------------------------------

REPO_URL="https://github.com/rob-morris/obsidian-brain.git"
REPO_DIR=""
CLEANUP_REPO=false

cleanup() {
    local outcome=$?
    if [ "$CLEANUP_REPO" = true ] && [ -n "$REPO_DIR" ]; then
        if [ "$outcome" -eq 0 ] || [ ! -f "$REPO_DIR/.brain-source-receipt.json" ]; then
            rm -rf "$REPO_DIR"
        else
            warn "Retained verified source for retry: $REPO_DIR"
            retry_args=()
            omit_version=false
            for retry_arg in "${ORIGINAL_ARGS[@]}"; do
                if [ "$omit_version" = true ]; then omit_version=false; continue; fi
                if [ "$retry_arg" = --version ]; then omit_version=true; continue; fi
                retry_args+=("$retry_arg")
            done
            printf '  Retry the same source: bash %q ' "$REPO_DIR/install.sh" >&2
            printf '%q ' "${retry_args[@]}" "$VAULT_PATH" >&2
            printf '\n' >&2
        fi
    fi
}
trap cleanup EXIT

if [ -n "$RELEASE_VERSION" ] && [ "$RELEASE_VERSION" != latest ] && ! is_semver "$RELEASE_VERSION"; then
    err "--version requires latest or an exact X.Y.Z"
fi

if [ -n "$SCRIPT_DIR" ] && [ -f "$SCRIPT_DIR/src/brain-core/VERSION" ] && { [ -z "$RELEASE_VERSION" ] || [ "${BRAIN_INSTALL_ACQUIRED:-}" = "$SCRIPT_DIR" ]; }; then
    REPO_DIR="$SCRIPT_DIR"
    if [ -f "$REPO_DIR/.brain-source-receipt.json" ]; then
        "$PYTHON" "$REPO_DIR/cli/_acquisition.py" latest "$REPO_DIR" --verify-retained >/dev/null || err "Retained source verification failed."
    fi
    SOURCE_VERSION=$(cat "$REPO_DIR/src/brain-core/VERSION" 2>/dev/null || echo "unknown")
    printf '\n  \033[1mInstalling from local copy\033[0m at %s (v%s)\n' "$REPO_DIR" "$SOURCE_VERSION" >&2
else
    REPO_DIR="$(mktemp -d)"
    CLEANUP_REPO=true
    printf '\n' >&2
    selected_ref=main
    if [ -n "$RELEASE_VERSION" ] && [ "$RELEASE_VERSION" != latest ]; then selected_ref="v$RELEASE_VERSION"; fi
    spin "Downloading obsidian-brain" git clone --branch "$selected_ref" --depth 1 --quiet "$REPO_URL" "$REPO_DIR"
    [ -f "$REPO_DIR/cli/_acquisition.py" ] || err "This historical release does not support verified installation. Use an explicit local checkout; historical compatibility is best-effort."
    "$PYTHON" "$REPO_DIR/cli/_acquisition.py" "${RELEASE_VERSION:-latest}" "$REPO_DIR" --certify-checkout >/dev/null || err "Release source verification failed."
    # Run the installer from the verified source, not the downloaded bootstrap.
    set +e
    BRAIN_INSTALL_ACQUIRED="$REPO_DIR" bash "$REPO_DIR/install.sh" "${ORIGINAL_ARGS[@]}" "$VAULT_PATH"
    child_status=$?
    set -e
    exit "$child_status"
    SOURCE_VERSION=$(cat "$REPO_DIR/src/brain-core/VERSION" 2>/dev/null || echo "unknown")
    printf '    \033[1mVersion:\033[0m v%s\n' "$SOURCE_VERSION" >&2
fi

# ---------------------------------------------------------------------------
# Upgrade prompt or fresh install
# ---------------------------------------------------------------------------

if [ -n "$EXISTING_VERSION" ]; then
    if [ -n "$BRAIN_ID" ]; then
        warn "--id '$BRAIN_ID' is ignored for an existing vault: a registered vault keeps its Brain ID, and an unregistered one is registered under an ID derived from its folder name."
    fi
    registry_update --register "$VAULT_PATH"

    if is_semver "$EXISTING_VERSION" && is_semver "$SOURCE_VERSION"; then
        if compare_versions "$EXISTING_VERSION" "$SOURCE_VERSION"; then
            version_cmp=0
        else
            version_cmp=$?
        fi
        if [ "$version_cmp" -eq 0 ]; then
            # upgrade.py owns the same-version outcome: its side-effect-free
            # preview shares the real run's guards, so "skipped" means the
            # installed core already matches this source and nothing runs.
            printf '\n' >&2
            [ -n "$PYTHON" ] || err "Python 3.12+ is required for upgrade. Install it and rerun, or call upgrade.py with a compatible interpreter."
            # A preview never prompts: an unacknowledged cutover is reported, not asked.
            build_upgrade_cmd
            preview_stderr=$(mktemp)
            set +e
            preview_json=$("${upgrade_cmd[@]}" --unattended --dry-run --json 2>"$preview_stderr")
            preview_rc=$?
            set -e
            preview_status=$(printf '%s' "$preview_json" | "$PYTHON" -c '
import json, sys
try:
    data = json.load(sys.stdin)
except ValueError:
    sys.exit(0)
result = data.get("result")
status = result.get("status") if isinstance(result, dict) and "status" in result else data.get("status")
print({"noop": "skipped", "planned": "ok"}.get(status, status))
print(data.get("message") or (result.get("message") if isinstance(result, dict) else "") or (data.get("error") or {}).get("message", ""))
for warning in (data.get("cli_refresh") or {}).get("warnings", []):
    print(" ".join(str(warning).split()))
' 2>/dev/null || true)
            preview_message=$(printf '%s' "$preview_status" | sed -n '2p')
            preview_cli_warnings=$(printf '%s' "$preview_status" | sed -n '3,$p')
            preview_status=$(printf '%s' "$preview_status" | sed -n '1p')
            if [ "$preview_rc" -ne 0 ]; then
                cat "$preview_stderr" >&2
                rm -f "$preview_stderr"
                err "Upgrade refused: ${preview_message:-upgrade.py --dry-run exited $preview_rc}"
            fi
            rm -f "$preview_stderr"
            [ -n "$preview_status" ] || err "upgrade.py preview produced no result"
            if [ "$preview_status" = "skipped" ]; then
                info "Brain is already at v$SOURCE_VERSION. No core upgrade needed."
                # The shared CLI is not refreshed without a Core upgrade; say what it leaves and its fix.
                while IFS= read -r cli_warning; do
                    [ -n "$cli_warning" ] && warn "$cli_warning"
                done <<< "$preview_cli_warnings"
                configure_existing_approvals
                exit 0
            fi
            info "Brain is at v$SOURCE_VERSION but its installed core differs from this source; re-applying it overwrites any local edits under .brain-core/."
            UPGRADE_MODE=true
        fi
        if [ "$version_cmp" -eq 1 ]; then
            printf '\n' >&2
            warn "Installed brain is newer than this source copy (v$EXISTING_VERSION > v$SOURCE_VERSION)."
            info "Brain does not downgrade: migrations only run forward."
            info "Upgrade from a source at or above v$EXISTING_VERSION (a current clone, or a checkout of that version or later)."
            configure_existing_approvals
            exit 0
        fi
    fi

    if [ "$UPGRADE_MODE" = true ]; then
        :
    elif [ "$NON_INTERACTIVE" = true ]; then
        UPGRADE_MODE=true
        printf '\n  Upgrading v%s → v%s (--non-interactive)\n' "$EXISTING_VERSION" "$SOURCE_VERSION" >&2
    else
        printf '\n' >&2
        printf '  \033[1mThe brain is already installed (v%s).\033[0m\n' "$EXISTING_VERSION" >&2
        printf '  Would you like to upgrade it to \033[1mv%s\033[0m? [Y/n]: ' "$SOURCE_VERSION" >&2
        read -r UPGRADE
        if [ -z "$UPGRADE" ] || [ "$UPGRADE" = "y" ] || [ "$UPGRADE" = "Y" ]; then
            UPGRADE_MODE=true
        else
            printf '\n\033[1;32m━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\033[0m\n\n' >&2
            printf '  \033[1;32m✓ Upgrade skipped.\033[0m\n' >&2
            printf '\n\033[1;32m━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\033[0m\n\n' >&2
            configure_existing_approvals
            exit 0
        fi
    fi
fi

printf '\n' >&2


if [ "$UPGRADE_MODE" = true ]; then
    [ -n "$PYTHON" ] || err "Python 3.12+ is required for upgrade. Install it and rerun, or call upgrade.py with a compatible interpreter."
    step "Upgrading brain-core"
    # --skip-mcp skips MCP registration only: an upgrade still syncs the managed runtime.
    # Run upgrade.py --no-sync-deps directly to defer that sync.
    build_upgrade_cmd
    "${upgrade_cmd[@]}"
    configure_existing_approvals
    NEW_VERSION=$(cat "$VAULT_PATH/.brain-core/VERSION" 2>/dev/null || echo "unknown")
    printf '    \033[1mUpgraded to:\033[0m v%s\n' "$NEW_VERSION" >&2
else
    [ -n "$PYTHON" ] || err "Python 3.12+ is required for install. Install it and rerun."

    # ---------------------------------------------------------------------------
    # Exclusive scope choice: this vault only (project) OR default brain (user).
    # NEVER register both — BRAIN_SERVER_NAME is a single hardcoded name and
    # two scopes for the same vault would collide.
    # ---------------------------------------------------------------------------
    MCP_SCOPE_CHOICE=""
    if [ "$SKIP_MCP" = true ]; then
        MCP_SCOPE_CHOICE="skip"
    elif [ "$NON_INTERACTIVE" = true ]; then
        # Non-interactive default: this vault only (project scope, vault-self mode).
        MCP_SCOPE_CHOICE="project"
    else
        # Detect whether a machine default already exists for the prompt wording.
        CURRENT_DEFAULT=""
        _reg_script="$REPO_DIR/src/brain-core/scripts/vault_registry.py"
        if [ -f "$_reg_script" ]; then
            _reg_py="${_PY312_PATH:-}"
            if [ -z "$_reg_py" ]; then
                _reg_py=$(find_python_for_script "$_reg_script") || true
            fi
            if [ -n "$_reg_py" ]; then
                CURRENT_DEFAULT=$("$_reg_py" "$_reg_script" --get-default 2>/dev/null || true)
            fi
        fi

        printf '  \033[1mHow would you like to register this Brain MCP server?\033[0m\n' >&2
        printf '\n' >&2
        printf '    1) This vault only  (project scope — recommended)\n' >&2
        if [ -n "$CURRENT_DEFAULT" ]; then
            printf '    2) Override current default brain (%s) with this vault  (user scope)\n' "$CURRENT_DEFAULT" >&2
        else
            printf '    2) Make this your default brain  (user scope)\n' >&2
        fi
        printf '    3) Skip MCP registration  (the managed runtime and CLI are still installed)\n' >&2
        printf '\n' >&2
        printf '  Choice [1]: ' >&2
        read -r MCP_SCOPE_CHOICE_RAW
        case "${MCP_SCOPE_CHOICE_RAW:-1}" in
            1|"") MCP_SCOPE_CHOICE="project" ;;
            2)    MCP_SCOPE_CHOICE="user" ;;
            3)    MCP_SCOPE_CHOICE="skip" ;;
            *)    MCP_SCOPE_CHOICE="project" ;;
        esac
    fi

    if [ "$MCP_SCOPE_CHOICE" != "skip" ] && [ -z "$MCP_CLIENT" ]; then
        if [ "$NON_INTERACTIVE" = true ]; then
            err "MCP setup requires --client claude|codex|grok|all (or --skip-mcp)."
        fi
        printf '  MCP clients: claude, codex, grok, or all (All supported clients): ' >&2
        read -r MCP_CLIENT
    fi
    case "${MCP_CLIENT:-all}" in
        claude|codex|grok|all) ;;
        *) err "Unknown MCP client: $MCP_CLIENT" ;;
    esac
    # ---------------------------------------------------------------------------
    # brain CLI distribution install (~/.local, or /usr/local with --system)
    # ---------------------------------------------------------------------------

    if [ "$UPGRADE_MODE" != true ] && [ "$SKIP_CLI" != true ]; then
        if [ "$INSTALL_SYSTEM" = true ]; then
            CLI_TARGET_DIR="/usr/local/bin"
        else
            CLI_TARGET_DIR="$HOME/.local/bin"
        fi
        CLI_TARGET="$CLI_TARGET_DIR/brain"
        if [ "$REPLACE_CLI" != true ] && command -v brain >/dev/null 2>&1; then
            CLI_TARGET="$(command -v brain)"
            CLI_TARGET_DIR="$(dirname "$CLI_TARGET")"
        fi
        # One refresh decision for every route: refresh when absent, damaged or
        # bundling an older Brain Core, always through the whole-registry preflight.
        cli_policy=()
        if [ "$REPLACE_CLI" != true ]; then cli_policy+=(--when-needed); fi
        build_cutover_consent
        cli_policy+=(${CUTOVER_CONSENT[@]+"${CUTOVER_CONSENT[@]}"})
        cli_exit=1
        if [ -n "$PYTHON" ]; then
            set +e
            "$PYTHON" "$REPO_DIR/cli/_distribution.py" "$REPO_DIR" "$CLI_TARGET" ${cli_policy[@]+"${cli_policy[@]}"} >/dev/null
            cli_exit=$?
            set -e
        fi
        # 3 is _distribution.EXIT_REFRESH_REFUSED: the refresh was refused before any change.
        if [ "$cli_exit" -eq 3 ]; then
            printf '\n' >&2
            info "The CLI refresh was refused before any change; follow the guidance above."
            info "Vault installation has not started."
            err "CLI refresh refused before target-vault creation."
        elif [ "$cli_exit" -eq 0 ]; then
            printf '\n' >&2
            info "Brain CLI distribution ready: $CLI_TARGET"
            export PATH="$CLI_TARGET_DIR:$PATH"
            case ":${PATH}:" in
                *":${CLI_TARGET_DIR}:"*) ;;
                *)
                    warn "$CLI_TARGET_DIR is not on your PATH."
                    info "Add this to your shell profile (~/.zshrc, ~/.bashrc):"
                    info "  export PATH=\"$CLI_TARGET_DIR:\$PATH\""
                    ;;
            esac
        else
            printf '\n' >&2
            warn "Could not install the Brain CLI distribution to $CLI_TARGET."
            info "Vault installation has not started. Retry from the same local source snapshot."
            info "Retry CLI installation with Python 3.12+:"
            info "  python3.12 \"$REPO_DIR/cli/_distribution.py\" \"$REPO_DIR\" \"$CLI_TARGET\""
            err "CLI bootstrap failed before target-vault creation."
        fi
    elif [ "$UPGRADE_MODE" != true ] && [ "$SKIP_CLI" = true ]; then
        info "brain CLI install skipped (--skip-cli)."
    fi


    install_cmd=(
        "$PYTHON"
        "$REPO_DIR/src/brain-core/scripts/install.py"
        "$VAULT_PATH"
        --source-root "$REPO_DIR"
        --launcher "$PYTHON"
        --mcp-scope "$MCP_SCOPE_CHOICE"
        --client "${MCP_CLIENT:-all}"
    )
    if [ -n "$BRAIN_ID" ]; then
        install_cmd+=(--id "$BRAIN_ID")
    fi

    if [ "$SKIP_CLI" = true ]; then install_cmd+=(--skip-cli); fi

    step "Installing brain vault"
    if [ "${#APPROVAL_ARGS[@]}" -gt 0 ]; then
        install_cmd+=("${APPROVAL_ARGS[@]}")
    fi
    set +e
    "${install_cmd[@]}" >&2
    install_exit=$?
    set -e
    if [ "$install_exit" -eq 2 ]; then
        err "Brain install failed."
    fi
    if [ "$install_exit" -eq 1 ]; then
        warn "Brain install completed with follow-up work. Review the notes above."
    elif [ "$install_exit" -ne 0 ]; then
        err "Brain install exited unexpectedly (code $install_exit)."
    fi
fi

# ---------------------------------------------------------------------------
# Optional local branch protection; never infer a policy noninteractively.
# The existing configuration owner offers this only for an applicable Git vault.
# Upgrades preserve the user's current local capability configuration.
# ---------------------------------------------------------------------------

if [ "$UPGRADE_MODE" = false ] && [ "$NON_INTERACTIVE" = false ] && [ -n "$PYTHON" ] && [ -f "$VAULT_PATH/.brain-core/scripts/_bootstrap/branch_guard.py" ]; then
    if ! "$PYTHON" "$VAULT_PATH/.brain-core/scripts/configure.py" branch-guard --interactive --vault "$VAULT_PATH"; then
        warn "Optional branch guard setup was not completed; the vault remains installed."
        info "Inspect vault.read-config before retrying explicit branch guard configuration."
    fi
fi

# ---------------------------------------------------------------------------
# Optional semantic retrieval setup
# ---------------------------------------------------------------------------

printf '\n' >&2
CONFIGURE_SEMANTIC=""
if [ "$UPGRADE_MODE" = true ]; then
    info "Upgrade mode does not change local capability configuration."
elif [ -n "$PYTHON" ]; then
    if [ "$ENABLE_SEMANTIC" = true ]; then
        CONFIGURE_SEMANTIC=y
    elif [ "$NON_INTERACTIVE" = false ]; then
        printf '  \033[1mEnable semantic retrieval locally? (optional)\033[0m [y/N]: ' >&2
        read -r CONFIGURE_SEMANTIC
    fi
elif [ "$ENABLE_SEMANTIC" = true ]; then
    warn "Semantic retrieval setup skipped (requires Python 3.12+)."
    info "Install Python 3.12+, then run:"
    print_semantic_retry_hint "$VAULT_PATH" "python3.12"
fi

if [ -n "$PYTHON" ] && { [ "${CONFIGURE_SEMANTIC:-}" = "y" ] || [ "${CONFIGURE_SEMANTIC:-}" = "Y" ]; }; then
    printf '\n' >&2
    if spin "Configuring semantic retrieval" "$PYTHON" "$VAULT_PATH/.brain-core/scripts/configure.py" semantic --enable --vault "$VAULT_PATH"; then
        info "Semantic retrieval is enabled for this vault."
    else
        printf '\n' >&2
        warn "Vault is ready, but semantic retrieval setup was incomplete."
        info "Retry later with:"
        print_semantic_retry_hint "$VAULT_PATH" "$PYTHON"
    fi
fi

# ---------------------------------------------------------------------------
# Done
# ---------------------------------------------------------------------------

printf '\n\033[1;32m━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\033[0m\n\n'
printf '  \033[1;32m✓ Your brain is ready.\033[0m\n'
printf '\n'
info "Next steps:"
printf '\n'
printf '  \033[1m1. Open as a vault in Obsidian\033[0m\n'
printf '     → %s\n' "$VAULT_PATH"
printf '\n'
printf '  \033[1m2. Enable the CSS snippet\033[0m\n'
printf '     → Settings > Appearance > CSS Snippets > brain-folder-colours\n'
printf '\n'
printf '  \033[1m3. Open your agent in the vault folder\033[0m\n'
printf '     → cd %s\n' "$VAULT_PATH"
printf '\n'
printf '  \033[1m4. Start a conversation\033[0m\n'
printf '     → try "I just had an idea about..."\n'
printf '\n'
printf '  \033[1m5. Optional: enable semantic retrieval later\033[0m\n'
printf '     → python3 .brain-core/scripts/configure.py semantic --enable\n'
printf '\n\033[1;32m━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\033[0m\n\n'
