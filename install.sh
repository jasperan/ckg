#!/usr/bin/env bash
# Installs the ckg command and connects it to the coding agents on this machine.
#
#   curl -fsSL https://raw.githubusercontent.com/jasperan/ckg/main/install.sh | bash
#
# CKG_AGENTS   agents to connect, comma-separated (default: claude,pi,codex, those installed)
# CKG_SOURCE   what to install (default: the GitHub repository; a path works too)

set -euo pipefail

SOURCE="${CKG_SOURCE:-git+https://github.com/jasperan/ckg.git}"
AGENTS="${CKG_AGENTS:-claude,pi,codex}"

say() { printf '%s\n' "$*"; }
fail() { printf 'error: %s\n' "$*" >&2; exit 1; }

command -v git > /dev/null || fail "git is required"
if command -v uv > /dev/null; then
    uv tool install --quiet --force "$SOURCE"
    BIN="$(uv tool dir --bin)"
elif command -v pipx > /dev/null; then
    pipx install --force "$SOURCE" > /dev/null
    BIN="$(pipx environment --value PIPX_BIN_DIR)"
else
    fail "uv or pipx is required: https://docs.astral.sh/uv/getting-started/installation/"
fi
say "Installed $("$BIN/ckg" --version) in $BIN"
case ":$PATH:" in
    *":$BIN:"*) ;;
    *) say "Add $BIN to your PATH so that agents find it." ;;
esac

# Runs one agent's commands; a failure is reported and the others still run.
connect() {
    local agent="$1" output
    shift
    if output="$("$@" 2>&1)"; then
        say "Connected $agent"
    else
        say "Could not connect $agent: ${output##*$'\n'}"
    fi
}

claude_plugin() {
    claude plugin marketplace add jasperan/ckg || claude plugin marketplace update ckg
    claude plugin install ckg@ckg
}

IFS=',' read -ra WANTED <<< "$AGENTS"
for agent in "${WANTED[@]}"; do
    case "$agent" in
        claude | pi | codex) command -v "$agent" > /dev/null || continue ;;
        *) say "Unknown agent: $agent (claude, pi, codex)"; continue ;;
    esac
    case "$agent" in
        claude) connect "Claude Code" claude_plugin ;;
        pi) connect pi pi install git:github.com/jasperan/ckg ;;
        codex) connect Codex codex mcp add ckg -- "$BIN/ckg" mcp ;;
    esac
done

say ""
say "Try it in a project:  ckg map \"what you want to change\""
