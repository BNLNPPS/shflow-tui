#!/usr/bin/env bash
# Verification for the two requested commands.
#
# Do not use "set -e" here: the ALRB setup scripts intentionally probe
# optional state and can return nonzero diagnostics while still working.

cd "$(dirname "$0")" || exit 1

: "${ATLAS_LOCAL_ROOT_BASE:=/cvmfs/atlas.cern.ch/repo/ATLASLocalRootBase}"
export ATLAS_LOCAL_ROOT_BASE

setup_log=$(mktemp "${TMPDIR:-/tmp}/shflow-setup.XXXXXX")
source "${ATLAS_LOCAL_ROOT_BASE}/user/atlasLocalSetup.sh" -q 2>"$setup_log"
setup_rc=$?
if [ "$setup_rc" -ne 0 ]; then
    cat "$setup_log" >&2
fi
rm -f "$setup_log"
source ./shflow.sh

mkdir -p verification

echo "=== showVersions Athena ==="
shflow --trace --executed-only --depth 16 --max-nodes 300 --no-color \
    showVersions Athena | tee verification/showVersions-Athena.txt
rc1=${PIPESTATUS[0]}

echo
echo "=== lcgPkg -D ROOT 6.32.06,gcc14 ==="
shflow --trace --executed-only --depth 16 --max-nodes 300 --no-color \
    --output verification/lcgPkg-deps.command.txt \
    lcgPkg -D ROOT 6.32.06,gcc14 | tee verification/lcgPkg-deps.txt
rc2=${PIPESTATUS[0]}
if ! grep -q "fullpath = /cvmfs/.*/ROOT" verification/lcgPkg-deps.txt; then
    echo "ERROR: the resolved ROOT package path was not shown" >&2
    rc2=1
fi

echo
echo "=== asetup main,Athena,latest ==="
shflow --trace --executed-only --depth 16 --max-nodes 400 --no-color \
    asetup main,Athena,latest | tee verification/asetup-trace.txt
rc3=${PIPESTATUS[0]}
if ! grep -q "asetup.py" verification/asetup-trace.txt; then
    echo "ERROR: the asetup.py invocation was not shown" >&2
    rc3=1
fi
if grep -q "^import os" verification/asetup-trace.txt; then
    echo "ERROR: embedded Python was parsed as shell" >&2
    rc3=1
fi

echo
echo "=== showVersions asetup (variable expansion) ==="
shflow --trace --executed-only --depth 8 --max-nodes 250 --no-color \
    showVersions asetup > verification/showVersions-asetup.txt
rc5=$?
if ! grep -q "for alrb_requestedTool in asetup" verification/showVersions-asetup.txt; then
    echo "ERROR: alrb_requestedTool was not expanded" >&2
    rc5=1
fi
if ! grep -q "alrb_fn_asetupShowVersions" verification/showVersions-asetup.txt; then
    echo "ERROR: alrb_tool was not expanded" >&2
    rc5=1
fi

echo
echo "=== showVersions asetup (command output capture) ==="
shflow --trace --output verification/showVersions-asetup.command.txt --no-color \
    showVersions asetup > verification/showVersions-asetup-capture-run.txt
rc6=$?
if ! grep -q "asetup versions;" verification/showVersions-asetup.command.txt; then
    echo "ERROR: the actual showVersions output was not captured" >&2
    rc6=1
fi
if grep -qE '^(#SHFLOW:|\+.*:[0-9]+:)' verification/showVersions-asetup.command.txt; then
    echo "ERROR: trace lines leaked into the captured command output" >&2
    rc6=1
fi

echo
echo "=== lcgPkg julia (trace default path) ==="
shflow --trace --depth 12 --max-nodes 300 --no-color lcgPkg julia > verification/lcgPkg-julia.txt
rc7=$?
if grep -qE "print_help|print_version|restore_lcgpkg_env" verification/lcgPkg-julia.txt; then
    echo "ERROR: unreachable lcgPkg functions were not suppressed" >&2
    rc7=1
fi
if ! grep -q "list_versions" verification/lcgPkg-julia.txt; then
    echo "ERROR: the reached list_versions path was not shown" >&2
    rc7=1
fi

if command -v zsh >/dev/null 2>&1; then
    zsh -fc '
        export ATLAS_LOCAL_ROOT_BASE='"'${ATLAS_LOCAL_ROOT_BASE}'"'
        source ${ATLAS_LOCAL_ROOT_BASE}/user/atlasLocalSetup.sh -q >/dev/null 2>&1
        source '"$(pwd)"'/shflow.sh
        shflow --trace --depth 10 --max-nodes 300 --no-color lcgPkg julia
    ' > verification/zsh-lcgPkg-julia.txt
    rc8=$?
    if grep -q "case --" verification/zsh-lcgPkg-julia.txt; then
        echo "ERROR: unreachable case -- branch is still shown in zsh" >&2
        rc8=1
    fi
    if ! grep -q "case julia" verification/zsh-lcgPkg-julia.txt; then
        echo "ERROR: the reached case julia branch was not shown in zsh" >&2
        rc8=1
    fi
    if grep -qE '\$\{lcg_release\}|\$ext_path_atlas|\$[12]|\$\{[0-9]' verification/zsh-lcgPkg-julia.txt; then
        echo "ERROR: zsh runtime variables were not expanded" >&2
        rc8=1
    fi
    if grep -q 'if \[ -z "\$2"' verification/zsh-lcgPkg-julia.txt; then
        echo "ERROR: both if and else branches are present in zsh" >&2
        rc8=1
    fi
    if ! grep -q 'matched_package = julia' verification/zsh-lcgPkg-julia.txt; then
        echo "ERROR: zsh positionals/assignment values were not expanded" >&2
        rc8=1
    fi
    if ! grep -q 'list_versions("julia", "el9"' verification/zsh-lcgPkg-julia.txt; then
        echo "ERROR: function call arguments were not shown" >&2
        rc8=1
    fi
else
    rc8=0
fi

if command -v zsh >/dev/null 2>&1; then
    zsh -fc '
        export ATLAS_LOCAL_ROOT_BASE='"'${ATLAS_LOCAL_ROOT_BASE}'"'
        source ${ATLAS_LOCAL_ROOT_BASE}/user/atlasLocalSetup.sh -q >/dev/null 2>&1
        source '"$(pwd)"'/shflow.sh
        shflow --trace --depth 20 --max-nodes 400 --no-color asetup main,Athena,latest
    ' > verification/zsh-asetup-trace.txt
    rc9=$?
    if ! grep -q "asetup.sh \[script\]" verification/zsh-asetup-trace.txt; then
        echo "ERROR: zsh asetup.sh workflow is missing" >&2
        rc9=1
    fi
    if ! grep -q "asetup.py" verification/zsh-asetup-trace.txt; then
        echo "ERROR: zsh asetup.py invocation is missing" >&2
        rc9=1
    fi
    # The $(get_shellLevel) substitution runs before the python command at
    # asetup.sh:185; the location is printed in full when the previous row
    # named another file, elided to ':185' when it already named asetup.sh.
    if ! grep -qE "substitution\]  (:185|[^ ]*asetup\.sh:185)" verification/zsh-asetup-trace.txt; then
        echo "ERROR: zsh asetup line 185 is missing" >&2
        rc9=1
    fi
else
    rc9=0
fi

echo
echo "=== alias entry command (bash) ==="
alias_target=$(mktemp "${TMPDIR:-/tmp}/shflow-alias-target.sh.XXXXXX")
cat > "$alias_target" <<'EOF'
echo "alias-target version 1.2"
shflow_alias_helper() { echo helper-ran; }
shflow_alias_helper
EOF
alias shflow_asetup="source $alias_target"
shflow --trace --executed-only --depth 8 --max-nodes 250 --no-color \
    --output verification/alias-entry.command.txt \
    shflow_asetup --version | tee verification/alias-entry.txt
rc10=${PIPESTATUS[0]}
if grep -qE "command not found|exit status 127" verification/alias-entry.txt; then
    echo "ERROR: the alias entry command did not execute" >&2
    rc10=1
fi
if ! grep -q "shflow_asetup \[alias\]" verification/alias-entry.txt; then
    echo "ERROR: the alias node is missing" >&2
    rc10=1
fi
if ! grep -q "shflow_alias_helper" verification/alias-entry.txt; then
    echo "ERROR: the alias body was not expanded into the graph" >&2
    rc10=1
fi
if ! grep -q "alias-target version 1.2" verification/alias-entry.command.txt; then
    echo "ERROR: the alias output was not captured" >&2
    rc10=1
fi

if command -v zsh >/dev/null 2>&1; then
    zsh -fc '
        alias shflow_asetup="source '"$alias_target"'"
        source '"$(pwd)"'/shflow.sh
        shflow --trace --executed-only --depth 8 --max-nodes 250 --no-color \
            shflow_asetup --version
    ' > verification/zsh-alias-entry.txt
    rc11=$?
    if grep -qE "command not found|exit status 127" verification/zsh-alias-entry.txt; then
        echo "ERROR: the zsh alias entry command did not execute" >&2
        rc11=1
    fi
    if ! grep -q "shflow_asetup \[alias\]" verification/zsh-alias-entry.txt; then
        echo "ERROR: the zsh alias node is missing" >&2
        rc11=1
    fi
    if ! grep -q "shflow_alias_helper" verification/zsh-alias-entry.txt; then
        echo "ERROR: the zsh alias body was not expanded into the graph" >&2
        rc11=1
    fi
else
    rc11=0
fi
rm -f "$alias_target"
unalias shflow_asetup 2>/dev/null || true

echo
echo "=== asetup static (no --trace) ==="
shflow --depth 8 --max-nodes 250 --no-color \
    asetup main,Athena,latest > verification/asetup-static.txt
rc4=$?
if ! grep -q ":185" verification/asetup-static.txt; then
    echo "ERROR: line 185 is missing from static analysis" >&2
    rc4=1
fi

echo
echo "showVersions rc=${rc1}; lcgPkg rc=${rc2}; asetup-analysis rc=${rc3}; asetup-static rc=${rc4}; expansion rc=${rc5}; output-capture rc=${rc6}; trace-default rc=${rc7}; zsh-case rc=${rc8}; zsh-asetup rc=${rc9}; alias-bash rc=${rc10}; alias-zsh rc=${rc11}"
echo "Verification output saved under $(pwd)/verification/"
[ "$rc1" -eq 0 ] && [ "$rc2" -eq 0 ] && [ "$rc3" -eq 0 ] && [ "$rc4" -eq 0 ] && [ "$rc5" -eq 0 ] && [ "$rc6" -eq 0 ] && [ "$rc7" -eq 0 ] && [ "$rc8" -eq 0 ] && [ "$rc9" -eq 0 ] && [ "$rc10" -eq 0 ] && [ "$rc11" -eq 0 ]
