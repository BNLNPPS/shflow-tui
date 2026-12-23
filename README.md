# shflow

A runtime workflow chart for shell commands: a text tree, or an interactive
[Textual](https://textual.textualize.io/) TUI with timing hotspots and the
command output.

`shflow` takes a command, as it is defined in your **current Bash or Zsh
session**, and shows how it really runs:

- **See** which functions, scripts, aliases, builtins and external programs it calls, and in what order
- **Follow** only the path that actually ran (`--trace`), with variable values at the line where they were assigned
- **Time** every step, and list the slowest commands (hotspots)
- **Explore** the result in a 5-tab TUI (`--tui`): workflow tree with mouse and search, hotspots, command output, source code, legend

```text
$ source ${ATLAS_LOCAL_ROOT_BASE}/user/atlasLocalSetup.sh -q
$ source ./shflow.sh
$ shflow --trace showVersions asetup

shflow  ·  bash 5.1.8(1)-release  ·  LSP bash-language-server  ·  trace on

showVersions asetup  ⏱ 132ms 100%
    └─ showVersions("asetup") [function]  swConfig/Post/showversions/menu.sh:15 ✔
        └─ …/swConfig/showVersions.sh [script]  swConfig/showVersions.sh:1 ✔  ⏱ 132ms 100%
            ├─ alrb_secondaryPackages = container [value]  :20 ✔
            ├─ $() [substitution]  :21 ✔
            │   └─ grep asetup [external]  :21 ✔
            ├─ if [ $? -eq 0 ] ;  :22 ✔
            │   └─ alrb_secondaryPackages = container dbrelease athena views lcgenv [value]  :23 ✔
            [...]
```

---

## Features

| Feature | Description |
|---|---|
| Live environment | Sees the functions, aliases, variables and builtins that exist in your current shell |
| Reached path | With `--trace`, unexecuted branches are pruned; `--all` shows them too |
| Timing | Per-node wall-clock time and share, and a hotspots list ranked by exclusive time (Bash and Zsh) |
| Arguments and locals | Function arguments are grouped under `arguments`; local assignments appear in place, at the line they ran |
| Compact lines | `call` and `def` locations are on separate lines (CLI and TUI); a file name is dropped when it equals the previous one |
| Self-explanatory tags | `[function]`, `[script]`, `[external]`, `[builtin]`, `[value]`, `[substitution]`, … with a legend at the end |
| Python aware | Follows `python script.py`, `-m`, `-c` and Python shebangs with `ast`; the interpreter command is shown expanded at its call site with the script under it; with `--trace` unexecuted Python branches are pruned |
| C++ (Gaudi) workflow | With `--trace`, Athena/Gaudi component steps (algorithms, tools, services, sequences) and their times, parsed from the auditor messages in the command output — no recompile needed |
| Polyglot scripts | Shell/Python scripts such as `athena.py` and `rucio-tui`: the shell header is shown, then the command that re-executes the file with Python (expanded, at its line), then the Python body |
| Dynamic targets | With `--trace`, `runpy.run_path`/`runpy.run_module` calls (e.g. `athena.py` running the job options) are followed to the script the line trace saw starting at the call site |
| Traced sources | `source \`which x\`` / `source $(cmd)` / `source $var` are resolved to the file the trace saw sourced (bash records commands expanded) |
| TUI | `--tui`: tabs for Workflow, Hotspots, Output, Source and Legend; mouse click/scroll, selection by character, copy and search |
| Other formats | ASCII tree (default), Mermaid and JSON |
| LSP and AST | `bash-language-server` (Bash) or Shuck (Zsh) plus Tree-sitter; falls back to AST-only |

---

## Requirements

- Linux (AlmaLinux 9 is the tested platform) or macOS, with Bash 4+ or Zsh 5+
- Python ≥ 3.10 (checked by `shflow` at start-up)
- Node.js and npm for `bash-language-server` (installed locally by `Build-env.sh` if missing)
- Python packages in [`requirements.txt`](requirements.txt): `tree-sitter`, `tree-sitter-bash`, `tree-sitter-zsh`, `textual`
- Optional: `shuck-cli` (Zsh LSP)

---

## Build the environment

Run the builder directly; do **not** source it:

```bash
./Build-env.sh                  # create .venv and .lsp
./Build-env.sh --force          # recreate both
./Build-env.sh --install-python # install Python locally in .venv and rebuild it
./Build-env.sh --slim           # create .venv without pip; install packages with uv
./Build-env.sh --force --python-version 3.12   # use an existing/installed Python 3.12
./Build-env.sh --install-python --python-version 3.12.9  # install that exact version
./Build-env.sh --help
```

This creates:

- `.venv/` — Python ≥ 3.10 virtual environment with the packages above (default version 3.11; it installs Python with `dnf` if no suitable one is found; `--install-python` instead installs a standalone Python locally in `.venv/.python` with `uv` and recreates `.venv` from it, even when another Python is available). The symlinks between `.venv/bin` and `.venv/.python` (including uv's version alias) are relative, so a tree built with `--install-python` keeps working when it is moved to another path.
- `.lsp/` — `bash-language-server`; if npm is not found, Node.js is downloaded to `.node/`

`--slim` creates `.venv` with `--without-pip` and installs the packages with `uv pip`, so no pip is left in the venv; `*.dist-info` metadata is kept. Adding packages later needs `uv pip install --python .venv/bin/python <package>`. A plain rerun of `Build-env.sh` restores pip automatically; use `--force` to also drop `setuptools` from a previously non-slim venv.

`-V, --python-version V` (or `PY_INSTALL_VERSION=V`) selects the Python version: `--install-python` asks uv for that exact version (e.g. `3.12.9`), while the dnf fallback and auto-discovery use `major.minor` (e.g. `3.12`) and require a matching interpreter. Use `--force` when switching the version of an existing `.venv`.

`SHFLOW_PYTHON` selects a specific Python executable for the venv (takes precedence in auto-discovery; ignored with `--install-python`); `UV_VERSION` selects the `uv` version (downloaded to `.uv/` if missing, used by `--install-python` and `--slim`), and `NODE_VERSION` the local Node.js version.
`./setup.sh` is an older, simpler installer.

---

## Activate and run

`shflow` must be a shell function: a child process cannot see your functions,
aliases and variables, so do **not** run it as an executable.

```bash
source ${ATLAS_LOCAL_ROOT_BASE}/user/atlasLocalSetup.sh -q   # your own environment
source /path/to/shflow/shflow.sh

shflow showVersions Athena               # static analysis, does not run the command
shflow --trace showVersions Athena       # run it and show the path that ran, with timing
shflow --tui showVersions Athena         # the interactive UI
```

Source `shflow.sh` again after updating it. `shflow` checks that a usable
Python (≥ 3.10) is found, in `.venv/bin/python` or `$SHFLOW_PYTHON` or `python3`,
and otherwise tells you to run `Build-env.sh`.

---

## Reading the output

### Tags and legend

Every node ends with a tag, and the end of the output has a legend for the
tags that appeared:

| Tag | Meaning |
|---|---|
| `[function]` | function call (`call` location, then the `def` location on the next line) |
| `[component]` | Gaudi/Athena C++ component step (algorithm, tool or service), from auditor messages |
| `[script]` | script that was sourced or executed |
| `[external]` / `[builtin]` / `[alias]` | external program / shell builtin / alias |
| `[value]` | variable assignment (`name = value`) at the line it ran |
| `[substitution]` | command substitution `$( … )` |
| `[block]` | other grouped commands |
| `[dynamic]` / `[unresolved]` | target only known at run time / could not be resolved |
| `[failed]` | command exit status |

Control-flow nodes (`if`, `elif`, `else`, `case`, loops, Python `try`/`except`)
are named by their label and have no tag. `arguments` groups the function
arguments (`$1`, `$@`, …).

A `$( … )` in a command's arguments runs before the command itself (the shell
expands the whole line first), so its `[substitution]` node is listed before
the command. A `python script.py …` invocation is two nodes: the interpreter
command — expanded from the trace, at the caller's line — and the script with
its arguments at its own `file:1`; a polyglot's re-execution line
(`"exec" "$python_path" -tt "$0" "$@"`) gets the same treatment inside the
shell header. Alternatives that share one source line (`a || b`) are checked
against the trace one by one, so with `--trace` only the ones that ran are
shown; repeated assignments on one line show the last traced value once.

`✔` marks a node confirmed by the trace, `·` one that was not reached
(`--all`). A bare `:LINE` refers to the closest earlier printed file.

### File paths

A header line `…  =  <directory>` names the directory that is shortened to `…`
in the rest of the output. It is the shared directory that saves the most
characters across the workflow tree **and** the hotspot locations, so a few
files outside it keep their full path. Up to two further header lines
(`…2`, `…3`) name directories for the remaining long paths — for example the
LCG release directory next to an Athena install area — so no location is
repeated at full length. Paths under `ATLAS_LOCAL_ROOT_BASE` are shown
relative to it.

### C++ workflow (Gaudi auditors)

With `--trace`, shflow scans the captured command output for Gaudi auditor
messages and places each phase under the real executed runtime call in the
Python workflow tree. The ordered Python line trace records which executed
source line enters each `Gaudi/Main.py` driver method (`app.initialize`,
`app.start`, `app.run`, `app.stop`, `app.finalize`); the auditor phase block
is attached under that exact call node, so the C++ workflow appears where it
ran instead of being appended after `sys.exit`. If an ordered trace cannot
identify those calls (for example an older trace log), the subtree falls back
to the script that ran the framework.

Every audited component step — algorithm, tool, service or sequence — appears
in the order and nesting the auditors saw, grouped by phase, with per-component
times from the ChronoStatSvc exit report. Repeated per-event calls merge into
one node with `×count`; the times are inclusive. This needs no recompile and
no external tool.

The zero-edit way is `shflow --trace --gaudi-auditors athena …`: shflow then
runs the athena job with the auditors switched on itself (a small wrapper
around `athena.py`, inside the Python line tracer), so the stock job options
work unchanged. The auditors add monitoring to the traced job — NameAuditor
prints two lines per component step, which is fine for configuration tests
and small event counts but would flood a 10k-event reconstruction; for large
jobs enable them in the job options instead, possibly ChronoAuditor only
(times without the per-step tree):

```python
cfg.addAuditor(CompFactory.ChronoAuditor())   # creates the AuditorSvc
cfg.addAuditor(CompFactory.NameAuditor())
cfg.setAppProperty('AuditAlgorithms', True)
cfg.setAppProperty('AuditServices', True)
cfg.setAppProperty('AuditTools', True)
cfg.addService(CompFactory.ChronoStatSvc(PrintEllapsedTime=True))  # wall clock
```

```text
ComponentAccumulator.run() [function]  call …/AuditorDemoConfig.py:35  [python] ✔
  ├─ … the Python configuration tree …
  ├─ app.initialize [builtin]  …/AthenaConfiguration/ComponentAccumulator.py:1166 ✔
  │   └─ initialize [block] ✔  ⏱ 134ms 1%
  │       ├─ CoreDumpSvc.initialize [component] ✔  ⏱ 3ms
  │       └─ AthenaEventLoopMgr.initialize [component] ✔  ⏱ 131ms 1%
  │           ├─ … StoreGateSvc.initialize [component] ✔  ⏱ 48ms
  │           │   └─ …
  │           ├─ AthMasterSeq.initialize [component] ✔  ⏱ 28ms
  │           │   └─ AthAlgEvtSeq.initialize [component]  cfg …/python/AthenaConfiguration/MainServicesConfig.py:304 ✔
  │           │       └─ … HelloWorld.initialize [component]  cfg …/python/AthExHelloWorld/HelloWorldConfig.py:31 ✔  ⏱ 2ms
  │           │       │       def /home/you/athena/Control/AthenaExamples/AthExHelloWorld/src/HelloAlg.cxx:25
  │           │           ├─ HelloWorld.HelloTool.initialize [component]  cfg :13 ✔
  │           │           └─ ToolSvc.PublicHello.initialize [component] ✔
  ├─ app.start [builtin]  :1169 ✔
  │   └─ start [block] ✔
  ├─ app.run maxEvents [builtin]  :1181 ✔
  │   └─ execute (10 events) [block] ✔  ⏱ 3ms
  │       └─ AthMasterSeq.execute [component] ✔  ⏱ 3ms ×10
  │           └─ … HelloWorld.execute [component]  cfg …/python/AthExHelloWorld/HelloWorldConfig.py:31 ✔
  │                   def /home/you/athena/Control/AthenaExamples/AthExHelloWorld/src/HelloAlg.cxx:75
  ├─ app.stop [builtin]  :1184 ✔
  │   └─ stop [block] ✔
  └─ app.finalize [builtin]  :1190 ✔
      └─ finalize [block] ✔  ⏱ 3ms
          └─ …
```

(Captured outputs: [`verification/athena-helloworld-injected-shflow.txt`](verification/athena-helloworld-injected-shflow.txt) — the stock job options with `--gaudi-auditors` — and [`verification/athena-helloworld-auditors-shflow.txt`](verification/athena-helloworld-auditors-shflow.txt) — auditors enabled in the job options.)

`--no-gaudi` (or `SHFLOW_NO_GAUDI=1`) removes the subtree. If the auditors
are not enabled but the output shows a Gaudi application ran, the tree says so
with a `gaudi runtime (auditors not enabled; …)` row at the traced runtime
host (inside `ComponentAccumulator.run()` for an Athena job; under `athena.py`
when no ordered trace can identify the host) — that is the reminder that the
C++ part stays invisible until the job options add the recipe above. `--hide-functions` also matches component names, so
`--hide-functions 'Ath*Seq'` hides the Athena sequences and
`--hide-functions 'ToolSvc.*'` the public tools. Without NameAuditor, the
ChronoStatSvc report alone still yields a flat component list with times. The
time shown is the audited wall clock (`TimeElapsed`), falling back to CPU
time (`Time User`), and the subtree covers the audited phases only: the C++
library loading (and the Python imports) before the first audited component
stays in the parent script node — most of a dbg-build `athena` startup lands
there.

Components carry two source locations:

- **`cfg file:line`** — the Python line that created the component, matched
  against the traced configuration (a `CompFactory.HelloAlg("HelloWorld", …)`
  creation call, an `AthSequencer('AthMasterSeq', …)` sequence, or the
  enclosing `HelloWorldCfg(flags)` function). `o` opens it in the Source tab.
- **a `def` row** — the C++ method the step runs, read from the release's
  debug info (`dbg` builds): the `*.components` registries (Athena's
  `lib/*.components` and Gaudi's `lib/gaudi-plugins/Gaudi.components`) map
  the component type to its library, and `nm` + `addr2line` give
  `Type::method`'s `file:line` from the DWARF — `HelloWorld.execute` →
  `def …/AthExHelloWorld/src/HelloAlg.cxx:75`. Set `SHFLOW_CPP_SRC` to your
  athena checkout and the Source tab opens the actual file at that line; the
  line numbers refer to the nightly's source revision, so a checkout on a
  different commit may be a few lines off. `--no-cpp` (or `SHFLOW_NO_CPP=1`)
  skips the lookup.

Components whose creation line is not in the traced configuration and whose
type is not in a registry show no location; methods not exported by the
library (or opt-only builds without DWARF) have no `def` row.

### Timing

With `--trace`, nodes show `⏱ time share% ×count`. The *hotspots* list at the
end ranks commands by **exclusive** time (the gap until the next traced
command), so it adds up to the total run time, and names the source file and
line where the command ran. Commands from shflow itself, and commands without
a source file (child `sh -c` shells spawned inside a program, e.g. ROOT/Cling
startup probes), are not ranked; their time folds into the previous located
command, which is the one that was actually running. Python invocations are
located at their `PATH` shim (`<snapshot>/shims/python:LINE`) — the shim is
the code that ran, and the interpreter binary has no lines; the shims live in
the snapshot, so `--keep` preserves them for later reading. Tree times are
inclusive and can overlap for concurrent pipelines. Use `--no-timing`,
`--min-time SEC` and `--hotspots N` to tune it.

---

## The TUI (`--tui`)

`--tui` switches the output from text to an interactive screen with five tabs
(it implies `--trace`; it needs a terminal and falls back to text otherwise).

| Tab | Content |
|---|---|
| **1 Workflow** | the runtime tree |
| **2 Hotspots** | sortable table of the slowest commands |
| **3 Output** | the command's stdout and stderr |
| **4 Source** | the source file of the highlighted row, at its line |
| **5 Legend** | directory prefix contractions and the tag legend |

**Workflow tab:** click a node (or press Space/Enter) to open or close it;
scroll with the mouse wheel. Drag to select characters (also in Hotspots); `y` or
`Ctrl+C` copies the selection (or the cursor line), `Y` copies the node's
subtree, `Esc` clears. In the Output tab, dragging selects characters. Shift+drag uses the terminal's own
selection.

| Key | Action |
|---|---|
| `/` | search the **active tab**: workflow rows, hotspot rows (the pattern also filters them), output, source or legend lines; each tab keeps its own pattern |
| `n` / `N` | next / previous match |
| `f` | filter: hide branches without a match (Workflow tab only) |
| `o` | open the highlighted row's source (Workflow and Hotspots tabs; left-click a row in Hotspots, or the `file:line` part in Workflow) |
| `Esc` | clear the search |
| `→` / `←` | expand / collapse (or go to the parent) |
| `*` / `x` / `z` | expand the subtree / expand all / collapse all |

The bar just above the status line shows the active tab's search pattern and
match count (or `no search`), and reminds you that `Esc` clears the search; in
the Workflow tab it also shows the filter
state, since `f` only applies there. So a
Workflow search no longer filters the Hotspots tab: each tab has its own
pattern. The bottom line lists the keys that apply to the focused tab.

**Hotspots tab:** click a column header to sort; left-click a row to open its
source at the corresponding line (like a leaf row in Workflow) — a python
invocation opens the `PATH` shim that ran it (`<snapshot>/shims/python`, part
of the snapshot, so it is browsable while the TUI is open and kept with
`--keep`); rows that name a binary have no source to open and only select the
row; `Enter` jumps
to the node in the workflow. **Output tab:** scrollable, with the same `/` search.
**Source tab:** read-only, with line numbers and syntax highlighting
(bash, zsh, python). A fixed header names the open file and line (it does not
scroll with the text); long paths are contracted with the same `…`/`…2`
prefixes as the tree, and if the short form still does not fit, the header
keeps the last path components so the file name stays visible — the full
path is shown in the status line when the tab opens. The tab follows the
highlighted workflow row in the background; `o` opens the highlighted row —
a function row at its call site, a `def` row at the definition — and
on a branch row, a left click on the `file:line` part (e.g. `…/bin/athena.py:42`)
opens its source without expanding/collapsing, while a click on the
command/tag part expands/collapses it — this works for untagged rows such as
`if [ "1" = "1" ] ;  file:line` too. Clicking a leaf row (or a `def` row)
opens it. The opened line is marked with a
background band, the caret sits at its *beginning*, and `y` copies it. From
the Hotspots tab, `o` or a left click opens the cursor row's location.
**Legend tab:** read-only reference listing the `…`/`…2` directory prefixes
that shorten paths in the tree and Source header, together with the bracketed
tag legend (`[function]`, `[script]`, …). It keeps both notes off the status
line; `/` searches it and `y` copies the caret line.
Global keys: `1` `2` `3` `4` `5` or click to switch tabs, `?` help, `q` quit. After
the UI closes, `--output FILE` still saves the command output, but `--output -`
and `--show-output` do not print it again: the Output tab already showed it.

---

## Options

| Option | Meaning |
|---|---|
| `--trace` | Run the command under shell tracing (opt-in; **executes the command**) |
| `--tui` | Interactive 5-tab UI instead of text (implies `--trace`) |
| `--executed-only` | Show only reached paths (default with `--trace`) |
| `--all` | With `--trace`, also show unexecuted static branches |
| `--main-flow` | Show only function calls, script sourcing and execution |
| `--hide-functions NAMES` | Hide calls (with subtrees) to comma-separated names, classes or globs; also matches Gaudi component names (`Ath*Seq`, `ToolSvc.*`); repeatable |
| `--depth N` | Maximum depth (default 8) |
| `--max-nodes N` | Maximum rendered nodes (default 250) |
| `--format ascii\|mermaid\|json` | Output format (default `ascii`) |
| `--no-color`, `--ascii` | No ANSI colors; ASCII-only connectors |
| `--show-builtins` | Include `echo`, `printf`, `local`, … |
| `--no-python` | Do not follow Python commands/scripts |
| `--no-gaudi` | Do not add the Gaudi/Athena C++ workflow from auditor messages (needs `--trace`) |
| `--gaudi-auditors` | With `--trace`, run athena jobs with the Gaudi auditors enabled, so the C++ workflow is captured without editing the job options |
| `--no-cpp` | Do not look up C++ definition locations from the release debug info (component `def` rows) |
| `--no-assignments` | Hide captured variable and argument values |
| `--no-timing` | Hide times and the hotspot summary |
| `--min-time SEC` | Hide node times below SEC seconds (default `0.001`) |
| `--hotspots N` | List the N slowest commands (default 8; 0 disables) |
| `--output FILE` | Save command stdout+stderr to FILE; `-` prints it (needs `--trace`) |
| `--show-output N` | Show the last N lines of the command output |
| `--keep` | Keep the captured snapshot and print its path |
| `--verbose` | Print LSP/snapshot diagnostics |
| `--lsp-server PATH` | Override the LSP executable |
| `--no-lsp` | AST-only analysis |
| `--version` | Print the version and exit |
| `--` | End of `shflow` options |

Environment variables:

| Variable | Effect |
|---|---|
| `SHFLOW_TRACE=1` / `SHFLOW_KEEP=1` | Same as `--trace` / `--keep` |
| `SHFLOW_PYTHON` | Python interpreter to use |
| `SHFLOW_BASH_LSP` / `SHFLOW_ZSH_LSP` | Override `bash-language-server` / `shuck` |
| `SHFLOW_LSP_SERVER`, `SHFLOW_LSP_ARGS` | Force one LSP executable and its arguments |
| `SHFLOW_NO_LSP=1` | Disable the LSP |
| `SHFLOW_PYTRACE_INCLUDE` | Colon-separated files/directories to line-trace even under skipped prefixes (e.g. a package in a venv's `site-packages`) |
| `SHFLOW_NO_GAUDI=1` | Same as `--no-gaudi` |
| `SHFLOW_GAUDI_AUDITORS=1` | Same as `--gaudi-auditors` |
| `SHFLOW_CPP_SRC` | Athena checkout(s) to open C++ definitions from (colon-separated) |
| `SHFLOW_NO_CPP=1` | Same as `--no-cpp` |

---

## Examples

```bash
# Reached path with timing and the command output
shflow --trace --output - --depth 15 lcgPkg -D ROOT 6.32.06,gcc14

# Only the high-level flow
shflow --trace --main-flow showVersions Athena

# Explore interactively
shflow --tui --depth 15 lcgPkg -d Python 3.11.9,gcc14

# Trace an Athena Python configuration in the TUI (after asetup)
shflow --tui athena AthExHelloWorld/HelloWorldConfig.py

# Save the output, print the chart
shflow --trace --output /tmp/showVersions.out showVersions Athena

# Machine-readable graph
shflow --trace --format json showVersions asetup > flow.json
```

![shflow TUI showing the traced AthExHelloWorld configuration](Screenshot-shflow_tui.png)

If the traced command fails, `shflow` adds an `exit status N [failed]` node
with the last output lines. Python commands are expanded too, with `--trace`
via `shflow_pytrace.py`; without `--trace` the Python chart is static and shows
every branch. A wrapper that runs the real script through
`runpy.run_path(...)` (as `athena.py` does for the job options) is followed
when `--trace` is on: the argument is usually a runtime value, so the target
is the file the line trace saw starting right after the call site, shown as
e.g. `HelloWorldConfig.py [script]  …  [python, runpy.run_path (trace)]`.

---

## How it works

```text
current shell
  │
  ├─ shflow() shim (shflow.sh)
  │    ├─ snapshot: declare -F/-f, alias, declare -p      (Bash)
  │    │            whence, functions, typeset            (Zsh)
  │    └─ optional trace: PS4 with time, pid, file, line  (Bash)
  │                       TRAPDEBUG with timestamps       (Zsh)
  │
  ├─ shflow.py
  │    ├─ LSP: bash-language-server / shuck
  │    ├─ Tree-sitter: tree-sitter-bash / tree-sitter-zsh
  │    └─ graph builder + timing → ASCII / Mermaid / JSON
  │
  └─ shflow_tui.py (--tui): Textual app with the 5 tabs
```

The runtime snapshot is the source of truth for what exists in the shell, and
the trace for which branches ran and how long they took.

### Bash and Zsh

| Layer | Bash | Zsh |
|---|---|---|
| Function lookup | `declare -F` + `extdebug` | `whence -a -v`, `functions_source` |
| Variables | `declare -p` | `typeset -p`, `env` |
| Trace | `PS4` + `BASH_SOURCE`/`FUNCNAME` | `TRAPDEBUG` + `funcstack` |
| LSP | `bash-language-server` | `shuck` |
| Parser | `tree-sitter-bash` | `tree-sitter-zsh` |

Zsh records the command's source line via `funcfiletrace`; line matching and
some local values are still less exact than in Bash.

---

## Safety

`--trace` and `--tui` **execute the command**. Use them only for read-only
commands, or inside a sandbox or container. Without them, `shflow` does static
analysis and does not run anything.

---

## Limitations

- Shell is dynamic: `eval`, command names built from variables, `xargs` and `find -exec` may stay `[dynamic]` or `[unresolved]`.
- Only assignments written in the script text are shown (not `read`, `eval` or loop variables); repeated assignments at one line show the last value.
- Aliases and functions are captured from the current shell, not from child or remote shells.
- Cross-interpreter tracing is best effort (Bash children via `BASH_ENV`/`SHELLOPTS`, Zsh children via `ZDOTDIR`; `python`/`python3` started by name go through `PATH` shims that record executed lines).
- Python started by absolute path (for example `rucio-tui`'s `$myDir/python3 -I`) cannot be line-traced; it is shown statically, marked `static only`, with all branches. Launchers should call bare `python3` with their own `bin` dir on `PATH` (after any shflow shim) so the `PATH` shim wraps it. Code under skipped prefixes (a venv's `lib/python*/site-packages`) is only traced when listed in `SHFLOW_PYTRACE_INCLUDE`.
- The chart is a workflow tree, not a data-flow or side-effect analysis.
- Very large workflows are truncated by `--depth` and `--max-nodes`.

---

## Development

```bash
.venv/bin/python test_tui.py      # headless TUI tests (Textual Pilot)
.venv/bin/python test_gaudi.py    # Gaudi auditor log parsing tests
./verify.sh                        # runs the verification commands (needs ATLAS setup)
```

[`verify.sh`](verify.sh) runs `showVersions` and `lcgPkg -D ROOT 6.32.06,gcc14`;
saved outputs are in [`verification/`](verification/). Release notes are in
[`Changes-20261201.md`](Changes-20261201.md) and [`Changes-20261130.md`](Changes-20261130.md).

### Project layout

| File | Purpose |
|---|---|
| `shflow.sh` | Shell shim: captures the live environment, runs the trace, checks Python |
| `shflow.py` | Snapshot loader, LSP client, AST extractor, resolver, timing, renderers |
| `shflow_tui.py` | Textual TUI (`--tui`) |
| `shflow_pytrace.py` | Records executed Python lines under `--trace` |
| `shflow_gaudiinject.py` | Enables the Gaudi auditors in traced athena jobs (`--gaudi-auditors`) |
| `Build-env.sh` | Builds `.venv` and `.lsp` (AlmaLinux 9) |
| `setup.sh` | Older, simple dependency installer |
| `requirements.txt` | Python dependencies |
| `test_tui.py` | Headless TUI tests |
| `test_gaudi.py` | Tests for the Gaudi auditor log parsing |
| `verify.sh`, `verification/` | Verification script and captured output |
| `TUI-design.md` | TUI research and design |
| `Changes-20261201.md`, `Changes-20261130.md` | Change notes |
| `shell-workflow-lsp-feasibility.md` | Feasibility study and design rationale |
