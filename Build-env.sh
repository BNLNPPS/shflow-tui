#!/usr/bin/env bash
# Build the shflow environment on AlmaLinux 9:
#   .venv  Python virtual environment with the packages in requirements.txt
#   .lsp   bash-language-server (npm is installed locally if missing)
#
# Usage: ./Build-env.sh [--force] [--install-python] [--slim] [--python-version VERSION]
#        --force           recreates .venv and .lsp
#        --install-python  installs Python locally in .venv (via uv, no dnf)
#                          and builds .venv from it, ignoring any Python already available
#        --slim            creates .venv without pip and installs packages with uv
#        --python-version  use/install this Python version (e.g. 3.12 or 3.12.9)
# Env:   SHFLOW_PYTHON      Python executable to use for the venv (ignored with --install-python)
#        PY_INSTALL_VERSION Python version to use/install (overridden by --python-version)
#        UV_VERSION         uv version to download if uv is missing (also used by --slim)
#        NODE_VERSION       Node.js version to download if npm is missing

set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"
HERE=$(pwd)

PY_MIN_MAJOR=3
PY_MIN_MINOR=10
PY_VERSION_ENV="${PY_INSTALL_VERSION:-}"
PY_INSTALL_VERSION="${PY_VERSION_ENV:-3.11}"
py_version_selected=0
[ -n "$PY_VERSION_ENV" ] && py_version_selected=1
UV_VERSION="${UV_VERSION:-0.9.22}"
NODE_VERSION="${NODE_VERSION:-20.18.1}"
BASH_LSP_VERSION=5.8.1

TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT

info() { printf '==> %s\n' "$*"; }
note() { printf '==> %s\n' "$*" >&2; }   # progress from helpers that capture stdout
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
  -f, --force            remove and recreate .venv and .lsp
  -P, --install-python   install Python $PY_INSTALL_VERSION locally in .venv/.python
                         (via uv; no dnf) and recreate .venv from it, ignoring
                         the Python already available
  -s, --slim             create .venv without pip; install packages with uv instead
                         (distribution metadata is kept)
  -V, --python-version V use/install Python V (e.g. 3.12 or 3.12.9) instead of
                         $PY_INSTALL_VERSION; uv installs the exact version,
                         dnf/auto-discovery use major.minor
  -h, --help             show this help

Environment:
  SHFLOW_PYTHON      Python executable to use for the venv (ignored with --install-python)
  PY_INSTALL_VERSION Python version to use/install (default $PY_INSTALL_VERSION; overridden by -V)
  UV_VERSION         uv version to download if missing (used by --install-python and --slim; default $UV_VERSION)
  NODE_VERSION    Node.js version to download if npm is missing (default $NODE_VERSION)

Next steps:
  source \${ATLAS_LOCAL_ROOT_BASE}/user/atlasLocalSetup.sh -q   # optional
  source $HERE/shflow.sh
  shflow --trace --output - <command> [args...]
EOF
}

force=0
install_python_flag=0
slim=0
while [ $# -gt 0 ]; do
    case "$1" in
        -f|--force) force=1 ;;
        -P|--install-python) install_python_flag=1 ;;
        -s|--slim) slim=1 ;;
        -V|--python-version)
            shift
            [ $# -gt 0 ] || { usage >&2; die "--python-version needs a version"; }
            PY_INSTALL_VERSION=$1
            py_version_selected=1
            ;;
        --python-version=*)
            PY_INSTALL_VERSION=${1#*=}
            py_version_selected=1
            ;;
        -h|--help) usage; exit 0 ;;
        *) usage >&2; die "unknown option: $1" ;;
    esac
    shift
done

py_ok() {
    "$1" -c "import sys; sys.exit(0 if sys.version_info >= ($PY_MIN_MAJOR, $PY_MIN_MINOR) else 1)" \
        >/dev/null 2>&1
}

# Validate V and derive PY_MAJOR / PY_MINOR / PY_MAJOR_MINOR.
validate_python_version() {
    local v=$1 major minor
    [[ $v =~ ^([0-9]+)\.([0-9]+)(\.[0-9]+)?$ ]] \
        || die "invalid Python version '$v' (use M.m or M.m.p)"
    major=$((10#${BASH_REMATCH[1]}))
    minor=$((10#${BASH_REMATCH[2]}))
    [ "$major" -gt "$PY_MIN_MAJOR" ] \
        || { [ "$major" -eq "$PY_MIN_MAJOR" ] && [ "$minor" -ge "$PY_MIN_MINOR" ]; } \
        || die "Python $v is older than the required $PY_MIN_MAJOR.$PY_MIN_MINOR"
    PY_MAJOR=$major
    PY_MINOR=$minor
    PY_MAJOR_MINOR="$major.$minor"
}

# True if interpreter $2 reports the requested version prefix $1 (3.12 matches 3.12.9).
py_matches() {
    local want=$1 exe=$2 actual
    local -a w a
    actual=$("$exe" -c 'import sys; print(".".join(str(n) for n in sys.version_info[:3]))' 2>/dev/null) || return 1
    IFS=. read -r -a w <<< "$want"
    IFS=. read -r -a a <<< "$actual"
    [ "${#w[@]}" -le "${#a[@]}" ] || return 1
    local i
    for ((i = 0; i < ${#w[@]}; i++)); do
        [ "${w[i]}" = "${a[i]}" ] || return 1
    done
}

find_python() {
    local c
    local -a candidates
    [ -n "${SHFLOW_PYTHON:-}" ] && candidates+=("$SHFLOW_PYTHON")
    if [ "$py_version_selected" = 1 ]; then
        candidates+=("python$PY_INSTALL_VERSION")
        [ "$PY_INSTALL_VERSION" != "$PY_MAJOR_MINOR" ] && candidates+=("python$PY_MAJOR_MINOR")
    fi
    candidates+=(python3.12 python3.11 python3.10 python3)
    for c in "${candidates[@]}"; do
        command -v "$c" >/dev/null 2>&1 || continue
        py_ok "$c" || continue
        # SHFLOW_PYTHON is an explicit executable override; use it as-is.
        if [ "$py_version_selected" = 1 ] && [ "$c" != "${SHFLOW_PYTHON:-}" ]; then
            py_matches "$PY_INSTALL_VERSION" "$c" || continue
        fi
        command -v "$c"; return 0
    done
    return 1
}

install_python() {
    info "installing Python $PY_MAJOR_MINOR with dnf"
    local sudo=""
    [ "$(id -u)" -eq 0 ] || sudo=sudo
    $sudo dnf install -y "python$PY_MAJOR_MINOR" "python$PY_MAJOR_MINOR-pip" \
        || die "cannot install Python $PY_MAJOR_MINOR (use --install-python for other versions)"
}

validate_python_version "$PY_INSTALL_VERSION"

# uv is used by --install-python and --slim; install it locally in .uv if missing.
ensure_uv() {
    if command -v uv >/dev/null 2>&1; then UV_BIN=$(command -v uv); return 0; fi
    if [ -x "$HERE/.uv/bin/uv" ]; then UV_BIN="$HERE/.uv/bin/uv"; return 0; fi

    local target tarball
    case "$(uname -s):$(uname -m)" in
        Linux:x86_64)  target=x86_64-unknown-linux-gnu ;;
        Linux:aarch64) target=aarch64-unknown-linux-gnu ;;
        Darwin:x86_64) target=x86_64-apple-darwin ;;
        Darwin:arm64)  target=aarch64-apple-darwin ;;
        *) die "unsupported platform for local uv: $(uname -s) $(uname -m)" ;;
    esac
    note "uv not found; downloading uv $UV_VERSION locally in .uv"
    tarball="uv-$target.tar.gz"
    curl -fsSL "https://github.com/astral-sh/uv/releases/download/$UV_VERSION/$tarball" \
        -o "$TMP/$tarball" || die "download of uv failed"
    mkdir -p .uv/bin
    tar -xzf "$TMP/$tarball" -C .uv/bin --strip-components=1
    UV_BIN="$HERE/.uv/bin/uv"
}

# Install a standalone Python into .venv/.python; sets LOCAL_PYBIN.
install_local_python() {
    ensure_uv
    LOCAL_PY_DIR="$HERE/.venv/.python"
    note "installing Python $PY_INSTALL_VERSION locally in $LOCAL_PY_DIR"

    # uv releases differ in which of these options they support (e.g. --no-bin
    # is new). Pass only the options the installed uv advertises in its help.
    set --
    "$UV_BIN" python install --help 2>/dev/null | grep -q -- '--no-bin' \
        && set -- "$@" --no-bin
    "$UV_BIN" python install --help 2>/dev/null | grep -q -- '--no-progress' \
        && set -- "$@" --no-progress
    UV_PYTHON_INSTALL_DIR="$LOCAL_PY_DIR" "$UV_BIN" python install "$@" "$PY_INSTALL_VERSION" \
        || die "cannot install Python $PY_INSTALL_VERSION locally"

    set --
    "$UV_BIN" python find --help 2>/dev/null | grep -q -- '--managed-python' \
        && set -- "$@" --managed-python
    "$UV_BIN" python find --help 2>/dev/null | grep -q -- '--no-project' \
        && set -- "$@" --no-project
    LOCAL_PYBIN=$(UV_PYTHON_INSTALL_DIR="$LOCAL_PY_DIR" "$UV_BIN" python find "$@" "$PY_INSTALL_VERSION") \
        || die "Python $PY_INSTALL_VERSION not found in $LOCAL_PY_DIR"
    case "$LOCAL_PYBIN" in
        "$LOCAL_PY_DIR"/*) ;;
        *)  # Older uv may ignore UV_PYTHON_INSTALL_DIR in `python find`.
            LOCAL_PYBIN=""
            local candidate
            for candidate in "$LOCAL_PY_DIR"/*/bin/"python$PY_MAJOR_MINOR"; do
                if [ -x "$candidate" ]; then LOCAL_PYBIN=$candidate; break; fi
            done
            ;;
    esac
    [ -n "$LOCAL_PYBIN" ] && py_ok "$LOCAL_PYBIN" \
        || die "Python $PY_INSTALL_VERSION not found in $LOCAL_PY_DIR"
}

# Drop pip from a slim venv, but keep all *.dist-info metadata.
strip_pip() {
    local sp
    sp=$(.venv/bin/python -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])')
    rm -rf "$sp"/pip "$sp"/pip-*.dist-info .venv/bin/pip .venv/bin/pip3 .venv/bin/pip3.*
}

# venv writes .venv/bin/python* as absolute symlinks to the interpreter it was
# created from, and uv writes an absolute version-alias symlink at the top of
# .venv/.python (cpython-3.11-... -> cpython-3.11.15-...), which `uv python
# find` returns and the venv's links go through.  Rewrite both as relative
# links so the built tree keeps working when it is moved or copied elsewhere:
#   .venv/bin/python3.11 -> ../.python/cpython-3.11-.../bin/python3.11
#   .venv/.python/cpython-3.11-... -> cpython-3.11.15-...
# (everything uv installs below that already uses relative links).
# Links to interpreters outside the tree (system, dnf, pyenv) are left alone:
# a relative path to them would only be valid at this exact location.
relativize_local_python_links() {
    local link target rel count=0
    if [ -d .venv/bin ]; then
        for link in .venv/bin/*; do
            [ -L "$link" ] || continue
            target=$(readlink "$link") || continue
            case "$target" in
                "$HERE"/.venv/.python/*) ;;
                *) continue ;;
            esac
            rel="../.python/${target#"$HERE"/.venv/.python/}"
            [ "$target" = "$rel" ] && continue
            ln -sfn "$rel" "$link"
            count=$((count + 1))
        done
    fi
    # uv's version aliases sit next to the exact-version directories they
    # name, so the relative form is the bare target name.
    if [ -d .venv/.python ]; then
        for link in .venv/.python/*; do
            [ -L "$link" ] || continue
            target=$(readlink "$link") || continue
            case "$target" in
                "$HERE"/.venv/.python/*) ;;
                *) continue ;;
            esac
            rel=${target#"$HERE"/.venv/.python/}
            case "$rel" in
                */*) continue ;;   # not a sibling directory; leave it alone
            esac
            [ "$target" = "$rel" ] && continue
            ln -sfn "$rel" "$link"
            count=$((count + 1))
        done
    fi
    if [ "$count" -gt 0 ]; then
        info "rewrote $count symlink(s) to the local Python as relative paths"
    fi
    return 0
}

# ---- Python virtual environment ----
if [ "$force" = 1 ]; then rm -rf .venv .lsp; fi

PYBIN=""
if [ "$install_python_flag" = 1 ]; then
    # Do not reuse SHFLOW_PYTHON, .venv or any interpreter already on PATH.
    info "building .venv from a locally installed Python"
    rm -rf .venv
    install_local_python
    PYBIN=$LOCAL_PYBIN
elif [ -x .venv/bin/python ] && ! py_ok .venv/bin/python; then
    info "existing .venv has too old a Python; recreating"
    rm -rf .venv
fi

if [ -z "$PYBIN" ] && [ ! -x .venv/bin/python ]; then
    PYBIN=$(find_python) || { install_python; PYBIN=$(find_python) \
        || die "Python $PY_INSTALL_VERSION not found (use --install-python for a specific version)"; }
fi

if [ -n "$PYBIN" ]; then
    info "creating .venv with $PYBIN ($("$PYBIN" --version 2>&1))"
    if [ "$slim" = 1 ]; then
        "$PYBIN" -m venv --without-pip .venv || die "venv creation failed with $PYBIN"
    else
        "$PYBIN" -m venv .venv || die "venv creation failed with $PYBIN"
    fi
fi

# Also fixes a .venv built by an older script version on a rerun.
relativize_local_python_links

if [ "$slim" = 1 ]; then
    ensure_uv
    info "installing Python packages with uv (slim: no pip in .venv)"
    "$UV_BIN" pip install --quiet --python .venv/bin/python -r requirements.txt \
        || die "cannot install requirements.txt"
    # Shuck provides the Zsh LSP; optional.
    "$UV_BIN" pip install --quiet --python .venv/bin/python shuck-cli \
        || echo "warning: shuck-cli not installed; Zsh LSP unavailable" >&2
    strip_pip
else
    if ! .venv/bin/python -c 'import pip' >/dev/null 2>&1; then
        info "restoring pip in .venv (created without it)"
        .venv/bin/python -m ensurepip --upgrade || die "cannot restore pip; try --force"
    fi
    info "installing Python packages"
    .venv/bin/python -m pip install --quiet --upgrade pip
    .venv/bin/python -m pip install --quiet -r requirements.txt
    # Shuck provides the Zsh LSP; optional.
    .venv/bin/python -m pip install --quiet shuck-cli \
        || echo "warning: shuck-cli not installed; Zsh LSP unavailable" >&2
fi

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
    curl -fsSL "https://nodejs.org/dist/v$NODE_VERSION/$tarball" -o "$TMP/$tarball" \
        || die "download of Node.js failed"
    mkdir -p .node
    tar -xJf "$TMP/$tarball" -C .node --strip-components=1
    NPM="$HERE/.node/bin/npm"
fi

info "installing bash-language-server into .lsp using $NPM"
mkdir -p .lsp
PATH="$(dirname "$NPM"):$PATH" "$NPM" install --prefix .lsp \
    "bash-language-server@$BASH_LSP_VERSION" --no-audit --no-fund

echo
echo "Environment ready:"
echo "  Python:   $HERE/.venv/bin/python ($(.venv/bin/python --version 2>&1))"
[ "$slim" = 1 ] && echo "  pip:      not installed (slim; use uv pip to add packages)"
[ -d .venv/.python ] && echo "  Python base: $HERE/.venv/.python (local)"
echo "  Bash LSP: $HERE/.lsp/node_modules/.bin/bash-language-server"
[ -x .venv/bin/shuck ] && echo "  Zsh LSP:  $HERE/.venv/bin/shuck"
[ -d .node ] && echo "  Node.js:  $HERE/.node/bin (local; node is needed by the LSP)"
exit 0
