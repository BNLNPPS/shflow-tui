#!/usr/bin/env bash
# Build the shflow environment on AlmaLinux 9:
#   .venv  Python virtual environment with the packages in requirements.txt
#   .lsp   bash-language-server (npm is installed locally if missing)
#
# Usage: ./Build-env.sh [--force]    (--force recreates .venv and .lsp)
# Env:   SHFLOW_PYTHON   Python executable to use for the venv
#        NODE_VERSION    Node.js version to download if npm is missing

set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"
HERE=$(pwd)

PY_MIN_MAJOR=3
PY_MIN_MINOR=9
NODE_VERSION="${NODE_VERSION:-20.18.1}"
BASH_LSP_VERSION=5.8.1

info() { printf '==> %s\n' "$*"; }
die()  { printf 'error: %s\n' "$*" >&2; exit 1; }

usage() {
    cat <<EOF
Usage: Build-env.sh [options]

Build the shflow environment (AlmaLinux 9):
  .venv   Python >= $PY_MIN_MAJOR.$PY_MIN_MINOR virtual environment with requirements.txt
          (+ optional shuck-cli for the Zsh LSP)
  .lsp    bash-language-server $BASH_LSP_VERSION; npm/Node.js is installed
          locally in .node if npm is not found

Options:
  -f, --force   remove and recreate .venv and .lsp
  -h, --help    show this help

Environment:
  SHFLOW_PYTHON   Python executable to use for the venv
  NODE_VERSION    Node.js version to download if npm is missing (default $NODE_VERSION)

Next steps:
  source \${ATLAS_LOCAL_ROOT_BASE}/user/atlasLocalSetup.sh -q   # optional
  source $HERE/shflow.sh
  shflow --trace --output - <command> [args...]
EOF
}

force=0
case "${1:-}" in
    "") ;;
    -f|--force) force=1 ;;
    -h|--help) usage; exit 0 ;;
    *) usage >&2; die "unknown option: $1" ;;
esac

py_ok() {
    "$1" -c "import sys; sys.exit(0 if sys.version_info >= ($PY_MIN_MAJOR, $PY_MIN_MINOR) else 1)" \
        >/dev/null 2>&1
}

find_python() {
    local c
    for c in "${SHFLOW_PYTHON:-}" python3.12 python3.11 python3.10 python3.9 python3; do
        [ -n "$c" ] && command -v "$c" >/dev/null 2>&1 && py_ok "$c" && { command -v "$c"; return 0; }
    done
    return 1
}

install_python() {
    info "installing Python 3.11 with dnf"
    local sudo=""
    [ "$(id -u)" -eq 0 ] || sudo=sudo
    $sudo dnf install -y python3.11 python3.11-pip \
        || die "cannot install Python; install python3.11 or set SHFLOW_PYTHON"
}

# ---- Python virtual environment ----
if [ "$force" = 1 ]; then rm -rf .venv .lsp; fi

if [ -x .venv/bin/python ] && ! py_ok .venv/bin/python; then
    info "existing .venv has too old a Python; recreating"
    rm -rf .venv
fi

if [ ! -x .venv/bin/python ]; then
    PYBIN=$(find_python) || { install_python; PYBIN=$(find_python) \
        || die "Python >= $PY_MIN_MAJOR.$PY_MIN_MINOR not found"; }
    info "creating .venv with $PYBIN ($("$PYBIN" --version 2>&1))"
    "$PYBIN" -m venv .venv || die "venv creation failed (try: dnf install python3-venv)"
fi

info "installing Python packages"
.venv/bin/python -m pip install --quiet --upgrade pip
.venv/bin/python -m pip install --quiet -r requirements.txt
# Shuck provides the Zsh LSP; optional.
.venv/bin/python -m pip install --quiet shuck-cli \
    || echo "warning: shuck-cli not installed; Zsh LSP unavailable" >&2

# ---- npm / bash-language-server ----
NPM=$(command -v npm || true)
if [ -z "$NPM" ] && [ -x "$HERE/.node/bin/npm" ]; then
    NPM="$HERE/.node/bin/npm"
fi
if [ -z "$NPM" ]; then
    case "$(uname -m)" in
        x86_64)  arch=x64 ;;
        aarch64) arch=arm64 ;;
        *) die "unsupported architecture for local Node.js: $(uname -m)" ;;
    esac
    info "npm not found; installing Node.js $NODE_VERSION locally in .node"
    tarball="node-v$NODE_VERSION-linux-$arch.tar.xz"
    tmp=$(mktemp -d)
    trap 'rm -rf "$tmp"' EXIT
    curl -fsSL "https://nodejs.org/dist/v$NODE_VERSION/$tarball" -o "$tmp/$tarball" \
        || die "download of Node.js failed"
    mkdir -p .node
    tar -xJf "$tmp/$tarball" -C .node --strip-components=1
    NPM="$HERE/.node/bin/npm"
fi

info "installing bash-language-server into .lsp using $NPM"
mkdir -p .lsp
PATH="$(dirname "$NPM"):$PATH" "$NPM" install --prefix .lsp \
    "bash-language-server@$BASH_LSP_VERSION" --no-audit --no-fund

echo
echo "Environment ready:"
echo "  Python:   $HERE/.venv/bin/python ($(.venv/bin/python --version 2>&1))"
echo "  Bash LSP: $HERE/.lsp/node_modules/.bin/bash-language-server"
[ -x .venv/bin/shuck ] && echo "  Zsh LSP:  $HERE/.venv/bin/shuck"
[ -d .node ] && echo "  Node.js:  $HERE/.node/bin (local; node is needed by the LSP)"
exit 0
