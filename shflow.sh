# shflow.sh -- source this file in bash or zsh.
#
# Usage:
#   source /path/to/shflow.sh
#   shflow [options] <command> [args...]
#
# Options:
#   --trace              execute the command under shell tracing (opt-in)
#   --executed-only      with --trace, show only the path that actually ran
#   --all                with --trace, also show unexecuted static branches
#   --main-flow          show only function calls, script sourcing/execution
#   --hide-functions L   hide calls (and subtrees) of comma-separated functions/classes
#   --version            print the shflow version and exit
#   --no-lsp             disable the LSP and use AST-only analysis
#   --show-builtins      include echo, printf, local, etc.
#   --no-python          do not follow Python commands/scripts
#   --no-gaudi           do not add the Gaudi/Athena C++ component workflow
#                        parsed from auditor messages (needs --trace)
#   --gaudi-auditors     with --trace, run athena jobs with the Gaudi
#                        auditors enabled, so the C++ workflow is captured
#                        without editing the job options (adds monitoring
#                        output to the traced job)
#   --no-cpp             do not look up C++ definition locations from the
#                        release debug info (component `def` rows)
#   --no-assignments     hide captured variable/argument values
#   --no-timing         hide per-node wall-clock times and the hotspot summary
#   --min-time SEC       hide node times below SEC seconds (default: 0.001)
#   --hotspots N         list the N slowest commands by exclusive time (default: 8)
#   --output FILE        save command stdout+stderr (requires --trace)
#   --show-output N      show the last N lines of command output
#   --tui                interactive 5-tab terminal UI (implies --trace)
#   --lsp-server PATH    override the LSP executable
#   --depth N            maximum graph depth (default: 8)
#   --max-nodes N        maximum rendered nodes (default: 250)
#   --format FORMAT      ascii, mermaid, or json (default: ascii)
#   --no-color           disable ANSI colors
#   --ascii              ASCII-only tree connectors
#   --keep               keep the captured environment snapshot
#   --verbose            print LSP/snapshot diagnostics to stderr
#   --                   end of tool options
#
# Environment:
#   SHFLOW_TRACE=1       same as --trace
#   SHFLOW_KEEP=1        same as --keep
#   SHFLOW_PYTHON        Python interpreter to use
#   SHFLOW_BASH_LSP      bash-language-server executable
#   SHFLOW_ZSH_LSP       shuck executable (Zsh LSP)
#   SHFLOW_LSP_SERVER    force one LSP executable
#   SHFLOW_LSP_ARGS      LSP server arguments (default: "start" for bashls,
#                        "server" for shuck)
#   SHFLOW_NO_LSP=1      disable LSP and use AST-only analysis
#   SHFLOW_PYTRACE_INCLUDE  colon-separated files/directories to line-trace
#                        even under skipped prefixes (e.g. venv
#                        site-packages)
#   SHFLOW_NO_GAUDI=1    same as --no-gaudi
#   SHFLOW_GAUDI_AUDITORS=1   same as --gaudi-auditors
#   SHFLOW_CPP_SRC       athena checkout(s) to open C++ definitions from
#                        (colon-separated)
#   SHFLOW_NO_CPP=1      same as --no-cpp
#
# The shell function must run in the current shell: a child process cannot see
# non-exported functions, aliases, or variables. Aliases are fully supported:
# an alias entry command is re-parsed before execution (aliases expand at
# parse time, never from "$@"), and the analysis expands alias bodies.

SHFLOW_VERSION=20261217-r01-gaudi

if [ -n "${BASH_SOURCE:-}" ]; then
    SHFLOW_HOME=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
elif [ -n "${ZSH_VERSION:-}" ]; then
    SHFLOW_HOME=$(cd "$(dirname "${(%):-%N}")" && pwd)
else
    SHFLOW_HOME=$(pwd)
fi
export SHFLOW_HOME
[ -d "$SHFLOW_HOME/.node/bin" ] && PATH="$SHFLOW_HOME/.node/bin:$PATH"

# Minimum Python required by shflow.py (tree-sitter >= 0.24 needs 3.10+).
SHFLOW_PY_MIN_MAJOR=3
SHFLOW_PY_MIN_MINOR=10

_shflow_check_python() {
    local py="$1" ver
    if ! command -v "$py" >/dev/null 2>&1; then
        printf 'shflow: Python not found: %s\n' "$py" >&2
        printf '  Run %s/Build-env.sh to create the environment.\n' "$SHFLOW_HOME" >&2
        return 1
    fi
    ver=$(env -u PYTHONHOME "$py" -c 'import sys; print("%d.%d" % sys.version_info[:2])' 2>/dev/null)
    case "$ver" in
        [0-9]*.[0-9]*) ;;
        *) printf 'shflow: cannot run Python: %s\n' "$py" >&2; return 1 ;;
    esac
    if [ "${ver%%.*}" -lt "$SHFLOW_PY_MIN_MAJOR" ] ||
       { [ "${ver%%.*}" -eq "$SHFLOW_PY_MIN_MAJOR" ] && [ "${ver#*.}" -lt "$SHFLOW_PY_MIN_MINOR" ]; }; then
        printf 'shflow: Python %s.%s+ is required, but %s is %s\n' \
            "$SHFLOW_PY_MIN_MAJOR" "$SHFLOW_PY_MIN_MINOR" "$py" "$ver" >&2
        printf '  Run %s/Build-env.sh, or set SHFLOW_PYTHON to a newer python.\n' "$SHFLOW_HOME" >&2
        return 1
    fi
}

_shflow_snapshot_bash() {
    local out="$1"
    shift
    local cmd_name="$1"

    printf '%s\n' "$BASH_VERSION" > "$out/shell_version"
    pwd > "$out/cwd"
    printf '%s\n' "$PATH" > "$out/path"
    printf '%s\n' "$cmd_name" > "$out/entry_name"
    type -a -- "$cmd_name" > "$out/entry.txt" 2>&1
    command -v -- "$cmd_name" > "$out/command_path.txt" 2>/dev/null || true
    env > "$out/env.txt" 2>/dev/null || true

    local had_extdebug=0
    shopt -q extdebug 2>/dev/null && had_extdebug=1
    shopt -s extdebug 2>/dev/null || true

    : > "$out/functions.txt"
    : > "$out/function_locations.txt"
    local f
    for f in $(declare -F | awk '{print $3}'); do
        printf '#@@SHFLOW_FUNCTION@@ %s\n' "$f" >> "$out/functions.txt"
        declare -f "$f" >> "$out/functions.txt"
        declare -F "$f" >> "$out/function_locations.txt"
    done

    [ "$had_extdebug" -eq 0 ] && shopt -u extdebug 2>/dev/null || true

    alias -p > "$out/aliases.txt" 2>/dev/null || true
    declare -p > "$out/variables.txt" 2>/dev/null || true
    shopt -p > "$out/shopt.txt" 2>/dev/null || true
    set +o > "$out/set.txt" 2>/dev/null || true
    trap -p > "$out/traps.txt" 2>/dev/null || true
    compgen -b > "$out/builtins.txt" 2>/dev/null || true
    compgen -A keyword > "$out/keywords.txt" 2>/dev/null || true
}

_shflow_snapshot_zsh() {
    local out="$1"
    shift
    local cmd_name="$1"

    printf '%s\n' "$ZSH_VERSION" > "$out/shell_version"
    pwd > "$out/cwd"
    printf '%s\n' "$PATH" > "$out/path"
    printf '%s\n' "$cmd_name" > "$out/entry_name"
    whence -a -v -- "$cmd_name" > "$out/entry.txt" 2>&1
    command -v -- "$cmd_name" > "$out/command_path.txt" 2>/dev/null || true
    env > "$out/env.txt" 2>/dev/null || true

    zmodload zsh/parameter 2>/dev/null || true
    functions > "$out/functions.txt" 2>/dev/null || true
    : > "$out/function_sources.txt"
    local f
    for f in ${(k)functions}; do
        printf '%s\t%s\n' "$f" "${functions_source[$f]}" >> "$out/function_sources.txt"
    done

    alias -L > "$out/aliases.txt" 2>/dev/null || true
    alias -g >> "$out/aliases.txt" 2>/dev/null || true
    alias -s >> "$out/aliases.txt" 2>/dev/null || true
    typeset -p > "$out/variables.txt" 2>/dev/null || true
    setopt > "$out/setopt.txt" 2>/dev/null || true
    set -o > "$out/set.txt" 2>/dev/null || true
    trap > "$out/traps.txt" 2>/dev/null || true
    print -rl -- ${(k)builtins} > "$out/builtins.txt" 2>/dev/null || true
    print -rl -- ${(k)reswords} > "$out/keywords.txt" 2>/dev/null || true
}

_shflow_pyrun() {
    # Run `python script.py ...` through shflow_pytrace.py so executed Python
    # lines are recorded (also `-m module`); other invocations (-c, no script)
    # run unchanged.  With --gaudi-auditors, athena scripts additionally run
    # through shflow_gaudiinject.py so their C++ workflow is reported.
    local interp="$1"
    shift
    local -a orig flags
    local inject=""
    orig=("$@")
    flags=()
    while [ $# -gt 0 ]; do
        case "$1" in
            -c|-m) break ;;
            -W|-X|-Q) flags+=("$1" "$2"); shift 2 ;;
            -*) flags+=("$1"); shift ;;
            *) break ;;
        esac
    done
    if [ $# -gt 1 ] && [ "$1" = "-m" ] && [ -n "$SHFLOW_PYTRACE_FILE" ]; then
        env -u PYTHONHOME "$interp" ${flags[@]+"${flags[@]}"} "$SHFLOW_HOME/shflow_pytrace.py" "$@"
    elif [ $# -gt 0 ] && [ "$1" != "-c" ] && [ "$1" != "-m" ] && [ -f "$1" ] && [ -n "$SHFLOW_PYTRACE_FILE" ]; then
        if [ -n "$SHFLOW_GAUDI_AUDITORS" ]; then
            case "${1##*/}" in
                athena*) inject="$SHFLOW_HOME/shflow_gaudiinject.py" ;;
            esac
        fi
        env -u PYTHONHOME "$interp" ${flags[@]+"${flags[@]}"} "$SHFLOW_HOME/shflow_pytrace.py" ${inject:+"$inject"} "$@"
    else
        env -u PYTHONHOME "$interp" ${orig[@]+"${orig[@]}"}
    fi
}

_shflow_pyshims() {
    # PATH shims so Python started by child processes (polyglot shell/Python
    # scripts such as athena.py that `exec python -tt "$0"`) is line-traced too.
    local dir="$1/shims" name
    mkdir -p "$dir" || return 0
    cat > "$dir/.shim" <<'EOF'
#!/bin/sh
name=${0##*/}
real=
oldifs=$IFS; IFS=:
for d in $PATH; do
    [ "$d" = "$SHFLOW_SHIM_DIR" ] && continue
    if [ -x "$d/$name" ] && [ ! -d "$d/$name" ]; then real="$d/$name"; break; fi
done
IFS=$oldifs
[ -n "$real" ] || { echo "shflow shim: $name not found" >&2; exit 127; }
n=0
for a in "$@"; do
    case "$a" in
        -c|-m|-W|-X|-Q) break ;;
        -*) n=$((n + 1)) ;;
        *) break ;;
    esac
done
traced=0
if [ -n "$SHFLOW_PYTRACE_FILE" ]; then
    i=0
    for a in "$@"; do
        if [ $i -ge $n ]; then
            case "$a" in
                -c) ;;
                -m) traced=1 ;;
                # _shflow_pyrun already routes through shflow_pytrace.py;
                # wrapping again would trace the tracer itself.
                "$SHFLOW_HOME/shflow_pytrace.py") ;;
                "$SHFLOW_HOME/shflow_gaudiinject.py") ;;
                *) [ -f "$a" ] && traced=1 ;;
            esac
            break
        fi
        i=$((i + 1))
    done
fi
if [ $traced = 1 ]; then
    flags=
    i=0
    while [ $i -lt $n ]; do
        flags="$flags $1"; shift; i=$((i + 1))
    done
    # --gaudi-auditors: athena scripts run through shflow_gaudiinject.py
    # (inside the pytrace wrapper) so their C++ workflow is reported.
    inject=
    if [ -n "$SHFLOW_GAUDI_AUDITORS" ]; then
        case "${1##*/}" in
            shflow_gaudiinject.py) ;;
            athena*) inject="$SHFLOW_HOME/shflow_gaudiinject.py" ;;
        esac
    fi
    exec env -u PYTHONHOME "$real" $flags "$SHFLOW_HOME/shflow_pytrace.py" ${inject:+"$inject"} "$@"
fi
exec env -u PYTHONHOME "$real" "$@"
EOF
    chmod +x "$dir/.shim"
    for name in python python3 python3.8 python3.9 python3.10 python3.11 python3.12 python3.13 python3.14; do
        ln -sf .shim "$dir/$name"
    done
    export SHFLOW_SHIM_DIR="$dir"
    PATH="$dir:$PATH"
}

_shflow_pywrap() {
    export SHFLOW_PYTRACE_FILE="$1/pytrace.log"
    export SHFLOW_HOME
    # --gaudi-auditors (a local of shflow(), visible through the trace
    # subshell): the python shims wrap athena with shflow_gaudiinject.py.
    [ "${gaudi_auditors:-0}" = "1" ] && export SHFLOW_GAUDI_AUDITORS=1
    : > "$SHFLOW_PYTRACE_FILE"
    _shflow_pyshims "$1"
    python() { _shflow_pyrun python "$@"; }
    python3() { _shflow_pyrun python3 "$@"; }
}

_shflow_trace_bash() {
    local out="$1"
    shift
    (
        unset PYTHONHOME
        _shflow_pywrap "$out"
        exec 9>"$out/trace.log"
        export BASH_XTRACEFD=9
        export PS4='+${EPOCHREALTIME}@${BASHPID}@${BASH_SOURCE}:${LINENO}:${FUNCNAME[*]}: '
        export SHELLOPTS
        cat > "$out/bash_env.sh" <<'EOF'
PS4='+${EPOCHREALTIME}@${BASHPID}@${BASH_SOURCE}:${LINENO}:${FUNCNAME[*]}: '
BASH_XTRACEFD=9
set -x
EOF
        export BASH_ENV="$out/bash_env.sh"
        # Aliases expand when the shell parses a command line, never when a
        # command word comes from "$@"; an alias entry executed through "$@"
        # fails with status 127.  Re-parse the entry through eval when its
        # first word is an alias, exactly as an interactive shell would.
        shopt -s expand_aliases 2>/dev/null || true
        local entry="" word quoted
        if [ $# -gt 0 ] && alias "$1" >/dev/null 2>&1; then
            for word in "$@"; do
                printf -v quoted '%q ' "$word"
                entry+="$quoted"
            done
        fi
        printf '%s\n' "${EPOCHREALTIME:-}" > "$out/start_ts"
        set -x
        if [ -n "$entry" ]; then
            eval "$entry" > "$out/command.out" 2> "$out/command.err"
        else
            "$@" > "$out/command.out" 2> "$out/command.err"
        fi
        rc=$?
        set +x
        printf '%s\n' "${EPOCHREALTIME:-}" > "$out/end_ts"
        printf '%s\n' "$rc" > "$out/rc"
        cat "$out/command.out" "$out/command.err" > "$out/command.combined" 2>/dev/null || true
        tail -n 40 "$out/command.combined" > "$out/command.tail" 2>/dev/null || true
        exec 9>&-
        return $rc
    )
}

_shflow_trace_zsh() {
    local out="$1"
    shift
    (
        unset PYTHONHOME
        _shflow_pywrap "$out"
        : > "$out/trace.log"
        zmodload zsh/datetime zsh/system 2>/dev/null
        exec 9>>"$out/trace.log"
        export BASH_XTRACEFD=9
        export SHFLOW_TRACE_FILE="$out/trace.log"

        _shflow_pending_vars=()
        _shflow_zsh_trap() {
            emulate -L zsh
            local _sf_cmd=${ZSH_DEBUG_CMD%%$'\n'*}
            local _sf_extra="__ts=$EPOCHREALTIME;__pid=$sysparams[pid];" _sf_v _sf_val _sf_t
            for _sf_v in ext_path_atlas lcg_release packageName os compiler opt version i fullpath mode check_deps python; do
                _sf_t=${(Pt)_sf_v:-}
                case "$_sf_t" in
                    scalar*|array*|integer*|float*)
                        _sf_val=${(P)_sf_v:-}
                        _sf_extra+="$_sf_v=${_sf_val//$'\n'/ };"
                        ;;
                    *) _sf_extra+="$_sf_v=;" ;;
                esac
            done
            for _sf_v in "${_shflow_pending_vars[@]:-}"; do
                case "$_sf_v" in
                    ""|ext_path_atlas|lcg_release|packageName|os|compiler|opt|version|i|fullpath|mode|check_deps|python|_sf_*|PATH|PS4|IFS|PROMPT|RPROMPT|SHFLOW_*|ZSH_*|EPOCHREALTIME|LINENO|RANDOM|SECONDS|_) continue ;;
                esac
                _sf_t=${(Pt)_sf_v:-}
                case "$_sf_t" in
                    scalar*|array*|integer*|float*)
                        _sf_val=${(P)_sf_v:-}
                        if [[ -n "$_sf_val" && "$_sf_val" != *$'\n'* && "$_sf_val" != *';'* && ${#_sf_val} -le 512 ]]; then
                            _sf_extra+="$_sf_v=$_sf_val;"
                        fi
                        ;;
                esac
            done
            _shflow_pending_vars=()
            if [[ "$_sf_cmd" == *=* ]]; then
                local _sf_rest="$_sf_cmd" MATCH MBEGIN MEND
                local -a match mbegin mend
                while [[ "$_sf_rest" =~ ([A-Za-z_][A-Za-z0-9_]*)= ]]; do
                    _shflow_pending_vars+=("${match[1]}")
                    _sf_rest="${_sf_rest[$((mend[1] + 1)),-1]}"
                done
            fi
            eval 'print -r -- "#SHFLOW:${(j:>:)funcstack}:${funcfiletrace[3]:-${funcfiletrace[1]}}:$_sf_cmd#VARS#$_sf_extra" >> "$SHFLOW_TRACE_FILE"'
        }

        mkdir -p "$out/zdotdir"
        cat > "$out/zdotdir/.zshenv" <<'EOF'
if [ -n "$SHFLOW_TRACE_FILE" ]; then
    zmodload zsh/datetime zsh/system 2>/dev/null
    _shflow_pending_vars=()
    _shflow_zsh_trap() {
        emulate -L zsh
        local _sf_cmd=${ZSH_DEBUG_CMD%%$'\n'*}
        local _sf_extra="__ts=$EPOCHREALTIME;__pid=$sysparams[pid];" _sf_v _sf_val _sf_t
        for _sf_v in ext_path_atlas lcg_release packageName os compiler opt version i fullpath mode check_deps python; do
            _sf_t=${(Pt)_sf_v:-}
            case "$_sf_t" in
                scalar*|array*|integer*|float*)
                    _sf_val=${(P)_sf_v:-}
                    _sf_extra+="$_sf_v=${_sf_val//$'\n'/ };"
                    ;;
                *) _sf_extra+="$_sf_v=;" ;;
            esac
        done
        for _sf_v in "${_shflow_pending_vars[@]:-}"; do
            case "$_sf_v" in
                ""|ext_path_atlas|lcg_release|packageName|os|compiler|opt|version|i|fullpath|mode|check_deps|python|_sf_*|PATH|PS4|IFS|PROMPT|RPROMPT|SHFLOW_*|ZSH_*|EPOCHREALTIME|LINENO|RANDOM|SECONDS|_) continue ;;
            esac
            _sf_t=${(Pt)_sf_v:-}
            case "$_sf_t" in
                scalar*|array*|integer*|float*)
                    _sf_val=${(P)_sf_v:-}
                    if [[ -n "$_sf_val" && "$_sf_val" != *$'\n'* && "$_sf_val" != *';'* && ${#_sf_val} -le 512 ]]; then
                        _sf_extra+="$_sf_v=$_sf_val;"
                    fi
                    ;;
            esac
        done
        _shflow_pending_vars=()
        if [[ "$_sf_cmd" == *=* ]]; then
            local _sf_rest="$_sf_cmd" MATCH MBEGIN MEND
            local -a match mbegin mend
            while [[ "$_sf_rest" =~ ([A-Za-z_][A-Za-z0-9_]*)= ]]; do
                _shflow_pending_vars+=("${match[1]}")
                _sf_rest="${_sf_rest[$((mend[1] + 1)),-1]}"
            done
        fi
        eval 'print -r -- "#SHFLOW:${(j:>:)funcstack}:${funcfiletrace[3]:-${funcfiletrace[1]}}:$_sf_cmd#VARS#$_sf_extra" >> "$SHFLOW_TRACE_FILE"'
    }
    TRAPDEBUG() { _shflow_zsh_trap; }
fi
EOF
        export ZDOTDIR="$out/zdotdir"

        cat > "$out/bash_env.sh" <<'EOF'
PS4='+${EPOCHREALTIME}@${BASHPID}@${BASH_SOURCE}:${LINENO}:${FUNCNAME[*]}: '
BASH_XTRACEFD=9
set -x
EOF
        export BASH_ENV="$out/bash_env.sh"
        # Child shell scripts run through a `#!/bin/sh` shebang (bash in POSIX
        # mode ignores BASH_ENV), so enable xtrace through the environment.
        export PS4='+${EPOCHREALTIME}@${BASHPID}@${BASH_SOURCE}:${LINENO}:${FUNCNAME[*]}: '
        export SHELLOPTS=xtrace

        # Aliases expand when the shell parses a command line, never when a
        # command word comes from "$@"; an alias entry executed through "$@"
        # fails with status 127.  Re-parse the entry through eval when its
        # first word is an alias, exactly as an interactive shell would.
        zmodload zsh/parameter 2>/dev/null || true
        local entry="" word
        if [ $# -gt 0 ] && [ -n "${aliases[$1]:-}" ]; then
            for word in "$@"; do
                entry+="${(q)word} "
            done
        fi

        printf '%s\n' "$EPOCHREALTIME" > "$out/start_ts"
        TRAPDEBUG() { _shflow_zsh_trap; }
        if [ -n "$entry" ]; then
            eval "$entry" > "$out/command.out" 2> "$out/command.err"
        else
            "$@" > "$out/command.out" 2> "$out/command.err"
        fi
        rc=$?
        unset TRAPDEBUG
        printf '%s\n' "$EPOCHREALTIME" > "$out/end_ts"
        printf '%s\n' "$rc" > "$out/rc"
        cat "$out/command.out" "$out/command.err" > "$out/command.combined" 2>/dev/null || true
        tail -n 40 "$out/command.combined" > "$out/command.tail" 2>/dev/null || true
        exec 9>&-
        return $rc
    )
}

shflow() {
    local trace=0
    local depth=8
    local max_nodes=250
    local format=ascii
    local color=1
    local ascii=0
    local keep=0
    local verbose=0
    local executed_only=0
    local show_all=0
    local no_lsp=0
    local main_flow=0
    local hide_functions=()
    local show_builtins=0
    local no_assignments=0
    local no_python=0
    local gaudi_auditors=0
    local no_timing=0
    local min_time=0.001
    local hotspots=8
    local lsp_server=""
    local output=""
    local show_output=0
    local tui=0

    if [ "${SHFLOW_TRACE:-0}" = "1" ]; then trace=1; fi
    if [ "${SHFLOW_KEEP:-0}" = "1" ]; then keep=1; fi
    if [ "${SHFLOW_GAUDI_AUDITORS:-0}" = "1" ]; then gaudi_auditors=1; fi

    while [ $# -gt 0 ]; do
        case "$1" in
            --trace) trace=1; shift ;;
            --no-trace) trace=0; shift ;;
            --depth) depth="$2"; shift 2 ;;
            --max-nodes) max_nodes="$2"; shift 2 ;;
            --format) format="$2"; shift 2 ;;
            --no-color) color=0; shift ;;
            --ascii) ascii=1; shift ;;
            --keep) keep=1; shift ;;
            --verbose) verbose=1; shift ;;
            --executed-only) executed_only=1; shift ;;
            --all) show_all=1; shift ;;
            --main-flow) main_flow=1; shift ;;
            --hide-functions) hide_functions+=("$2"); shift 2 ;;
            --version) printf 'shflow %s\n' "$SHFLOW_VERSION"; return 0 ;;
            --no-lsp) no_lsp=1; shift ;;
            --show-builtins) show_builtins=1; shift ;;
            --no-python) no_python=1; shift ;;
            --gaudi-auditors) gaudi_auditors=1; shift ;;
            --no-assignments) no_assignments=1; shift ;;
            --no-timing) no_timing=1; shift ;;
            --min-time) min_time="$2"; shift 2 ;;
            --hotspots) hotspots="$2"; shift 2 ;;
            --output) output="$2"; shift 2 ;;
            --show-output) show_output="$2"; shift 2 ;;
            --tui) tui=1; trace=1; shift ;;
            --lsp-server) lsp_server="$2"; shift 2 ;;
            --) shift; break ;;
            -h|--help)
                sed -n '2,64p' "$SHFLOW_HOME/shflow.sh" 2>/dev/null || true
                return 0
                ;;
            -*)
                printf 'shflow: unknown option: %s\n' "$1" >&2
                return 2
                ;;
            *)
                break
                ;;
        esac
    done

    if [ $# -eq 0 ]; then
        printf 'Usage: shflow [options] <command> [args...]\n' >&2
        return 2
    fi

    if [ "$gaudi_auditors" = "1" ] && [ "$trace" != "1" ]; then
        printf 'shflow: --gaudi-auditors needs --trace (or --tui); ignored\n' >&2
        gaudi_auditors=0
    fi

    local py="$SHFLOW_HOME/.venv/bin/python"
    [ -x "$py" ] || py="${SHFLOW_PYTHON:-python3}"
    _shflow_check_python "$py" || return 1

    local out
    out=$(mktemp -d "${TMPDIR:-/tmp}/shflow.XXXXXX") || return 1
    printf '%s\n' "$*" > "$out/command.txt"
    : > "$out/argv"
    local a
    for a in "$@"; do
        printf '%s\0' "$a" >> "$out/argv"
    done

    if [ -n "${ZSH_VERSION:-}" ]; then
        printf 'zsh\n' > "$out/shell"
        _shflow_snapshot_zsh "$out" "$@"
        [ "$trace" = "1" ] && _shflow_trace_zsh "$out" "$@"
    else
        printf 'bash\n' > "$out/shell"
        _shflow_snapshot_bash "$out" "$@"
        [ "$trace" = "1" ] && _shflow_trace_bash "$out" "$@"
    fi

    local -a opts
    opts=(--snapshot "$out" --format "$format" --depth "$depth" --max-nodes "$max_nodes")
    [ "$color" = "1" ] || opts+=(--no-color)
    [ "$ascii" = "1" ] && opts+=(--ascii)
    [ "$verbose" = "1" ] && opts+=(--verbose)
    [ "$executed_only" = "1" ] && opts+=(--executed-only)
    [ "$show_all" = "1" ] && opts+=(--all)
    [ "$main_flow" = "1" ] && opts+=(--main-flow)
    local hf
    for hf in "${hide_functions[@]}"; do opts+=(--hide-functions "$hf"); done
    [ "$no_lsp" = "1" ] && opts+=(--no-lsp)
    [ "$show_builtins" = "1" ] && opts+=(--show-builtins)
    [ "$no_python" = "1" ] && opts+=(--no-python)
    [ "$no_assignments" = "1" ] && opts+=(--no-assignments)
    [ "$no_timing" = "1" ] && opts+=(--no-timing)
    opts+=(--min-time "$min_time" --hotspots "$hotspots")
    [ -n "$output" ] && opts+=(--output "$output")
    [ "$show_output" -gt 0 ] && opts+=(--show-output "$show_output")
    [ "$tui" = "1" ] && opts+=(--tui)
    [ -n "$lsp_server" ] && opts+=(--lsp-server "$lsp_server")
    [ -f "$out/trace.log" ] && [ "$trace" = "1" ] && opts+=(--trace)

    PATH="$SHFLOW_HOME/.venv/bin:$PATH" env -u PYTHONHOME "$py" "$SHFLOW_HOME/shflow.py" analyze "${opts[@]}"
    local rc=$?

    if [ "$keep" = "1" ]; then
        printf 'shflow: snapshot kept at %s\n' "$out" >&2
    else
        rm -rf "$out"
    fi
    return $rc
}
