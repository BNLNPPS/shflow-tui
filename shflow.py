#!/usr/bin/env python3
"""shflow -- print a friendly workflow chart for a shell command.

The shell shim (shflow.sh) captures the live shell environment. This program
combines three sources of information:

1. Runtime introspection: functions, aliases, variables, builtins.
2. A shell LSP: symbol ranges and, when supported, call hierarchy.
3. Tree-sitter ASTs and an optional shell trace: control flow and exact paths.

The output is a terminal-friendly ASCII/Unicode tree by default. Mermaid and
JSON output are also available.
"""

from __future__ import annotations

import argparse
import ast
import dataclasses
import fnmatch
import glob
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Optional


# ---------------------------------------------------------------------------
# Tree-sitter
# ---------------------------------------------------------------------------

TS_AVAILABLE = True
TS_ERROR = ""
try:
    from tree_sitter import Language, Parser

    import tree_sitter_bash
    import tree_sitter_zsh

    BASH_LANG = Language(tree_sitter_bash.language())
    ZSH_LANG = Language(tree_sitter_zsh.language())
except Exception as exc:  # pragma: no cover - depends on the installation
    TS_AVAILABLE = False
    TS_ERROR = str(exc)
    BASH_LANG = None
    ZSH_LANG = None


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

ANSI = {
    "reset": "\033[0m",
    "bold": "\033[1m",
    "dim": "\033[2m",
    "cyan": "\033[36m",
    "blue": "\033[34m",
    "green": "\033[32m",
    "yellow": "\033[33m",
    "magenta": "\033[35m",
    "red": "\033[31m",
    "white": "\033[37m",
}

HIDDEN_BUILTINS = {
    "[",
    "[[",
    "test",
    ":",
    "true",
    "false",
    "return",
    "shift",
    "local",
    "declare",
    "typeset",
    "export",
    "readonly",
    "unset",
    "set",
    "shopt",
    "trap",
    "read",
    "cd",
    "pwd",
    "break",
    "continue",
    "exit",
    "echo",
    "printf",
}

CONTROL_WORDS = {
    "if",
    "then",
    "else",
    "elif",
    "fi",
    "for",
    "while",
    "until",
    "do",
    "done",
    "case",
    "esac",
    "in",
    "function",
    "{",
    "}",
    "!",
}

WRAPPER_COMMANDS = {"command", "builtin", "exec", "nohup", "sudo", "time"}

SHELL_NAMES = {"bash", "sh", "zsh", "dash", "ksh", "mksh"}

ASSIGNMENT_NAMES = {
    "packageName",
    "version",
    "compiler",
    "os",
    "platform",
    "opt",
    "matched_package",
    "fullpath",
    "sft_top",
    "LCG_DIR",
    "mode",
    "show_deps",
    "show_deps_list",
    "tags",
    "main_deps",
    "all_deps",
    "lcg_release",
    "ext_path_atlas",
    "deps_line",
    "buildinfo",
    "dep_pkg",
    "dep_version",
    "dep_buildinfo",
    "arch",
    "alrb_ListPackages",
    "alrb_secondaryPackages",
    "alrb_tool",
    "alrb_toolDir",
    "alrb_requestedTool",
    "alrb_opts",
}

ASSIGNMENT_PRIORITY = [
    "packageName",
    "version",
    "compiler",
    "os",
    "platform",
    "opt",
    "matched_package",
    "fullpath",
    "sft_top",
    "LCG_DIR",
    "mode",
    "show_deps",
    "show_deps_list",
    "tags",
    "main_deps",
    "all_deps",
    "lcg_release",
    "ext_path_atlas",
    "deps_line",
    "buildinfo",
    "dep_pkg",
    "dep_version",
    "dep_buildinfo",
    "arch",
    "alrb_ListPackages",
    "alrb_secondaryPackages",
    "alrb_tool",
    "alrb_toolDir",
    "alrb_requestedTool",
    "alrb_opts",
]

SKIP_ASSIGNMENT_NAMES = {
    "i",
    "j",
    "k",
    "parts",
    "dep",
    "opt_source",
    "os_source",
    "compiler_source",
    "version_or_release",
    "tmp",
    "tmpenv",
    "envfile",
    "pyscript",
    "cmd",
    "line",
    "f",
    "w",
    "e",
}


def read_text(path: Path, default: str = "") -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return default


def read_nul_argv(path: Path) -> list[str]:
    try:
        raw = path.read_bytes()
    except OSError:
        return []
    return [part.decode("utf-8", errors="replace") for part in raw.split(b"\0") if part]


def display_path(path: Optional[str], root: Optional[str] = None) -> str:
    if not path:
        return ""
    p = os.path.abspath(path)
    for base in (root, os.environ.get("ATLAS_LOCAL_ROOT_BASE")):
        if base:
            try:
                rel = os.path.relpath(p, os.path.abspath(base))
            except ValueError:
                continue
            if not rel.startswith(".."):
                return rel
    return p


def truncate(text: str, limit: int) -> str:
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)] + "…"


def normalize_command_name(name: str) -> str:
    name = name.strip()
    while name.startswith("\\"):
        name = name[1:]
    if name.startswith("!"):
        name = name[1:].strip()
    return name


def _read_head(path: str, lines: int = 60) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            return "".join(handle.readline() for _ in range(lines))
    except OSError:
        return ""


def is_polyglot_shell_python(path: str) -> bool:
    head = _read_head(path, 80)
    if not head:
        return False
    # Files such as wrapper_getopt_parser.sh and run-containerRelease.sh start
    # as shell and embed/re-exec Python. Do not parse their Python body as shell.
    if "from __future__ import" in head and ("python -u" in head or "python3" in head):
        return True
    if '"true" ' in head and "'''" in head:
        return True
    return False


_POLYGLOT_CACHE: dict[str, Optional[str]] = {}


def polyglot_shell_header(path: str) -> Optional[str]:
    """Shell part of a polyglot file that is also valid Python.

    Such files (rucio-tui, athena.py) start with a shell shebang and open a
    Python string whose body is the shell code, so the header is the first
    Python statement. Returns its text (closing delimiter line dropped, line
    numbers preserved), or None.
    """
    if path in _POLYGLOT_CACHE:
        return _POLYGLOT_CACHE[path]
    result: Optional[str] = None
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            text = handle.read()
        first = text.split("\n", 1)[0]
        if first.startswith("#!") and re.search(r"bash|zsh|ksh|dash|/sh\b|env sh", first):
            tree = ast.parse(text)
            stmt = tree.body[0] if tree.body else None
            if (
                isinstance(stmt, ast.Expr)
                and isinstance(stmt.value, (ast.Constant, ast.BinOp))
                and stmt.end_lineno is not None
                and stmt.end_lineno > 3
            ):
                lines = text.split("\n")[: stmt.end_lineno]
                if lines and lines[-1].strip() in ("'''", '"""'):
                    lines.pop()
                # `"""date"` is the shell command `date` followed by a Python docstring opener
                first_line = stmt.lineno - 1
                lines[first_line] = re.sub(r'^("""|\'\'\')(\w+)["\']\s*$', r"\2", lines[first_line])
                result = "\n".join(lines) + "\n"
    except (OSError, SyntaxError, ValueError):
        result = None
    _POLYGLOT_CACHE[path] = result
    return result


def is_probably_shell_script(path: str) -> bool:
    if not os.path.isfile(path):
        return False
    if is_polyglot_shell_python(path) or polyglot_shell_header(path) is not None:
        return polyglot_shell_header(path) is not None
    head = _read_head(path, 80)
    lower = path.lower()
    if lower.endswith((".sh", ".bash", ".zsh", ".ksh", ".dash")):
        return True
    first = head.splitlines()[0] if head else ""
    if not first.startswith("#!"):
        return False
    shebang = first.lower()
    return any(shell in shebang for shell in ("bash", "zsh", "ksh", "dash", "/sh", " env sh"))


def is_python_script(path: str) -> bool:
    if not os.path.isfile(path) or is_polyglot_shell_python(path):
        return False
    first = _read_head(path, 1).strip().lower()
    if first.startswith("#!"):
        return "python" in first
    return False


# ---------------------------------------------------------------------------
# Snapshot
# ---------------------------------------------------------------------------


@dataclass
class FunctionInfo:
    name: str
    body: str
    file: Optional[str] = None
    line: Optional[int] = None
    shell: str = "bash"
    node: Any = None
    parsed_file: Any = None
    imported: bool = False


@dataclass
class ParsedFile:
    path: str
    shell: str
    text: str
    tree: Any
    functions: dict[str, FunctionInfo] = field(default_factory=dict)


def detect_shell(path: str, default: str) -> str:
    lower = path.lower()
    if lower.endswith(".zsh"):
        return "zsh"
    if lower.endswith((".bash", ".sh", ".ksh", ".dash")):
        if lower.endswith((".bash", ".sh")):
            try:
                with open(path, "rb") as handle:
                    first = handle.readline(256).decode("utf-8", errors="replace")
                if "zsh" in first:
                    return "zsh"
            except OSError:
                pass
            return "bash"
    try:
        with open(path, "rb") as handle:
            first = handle.readline(256).decode("utf-8", errors="replace")
        if first.startswith("#!"):
            if "zsh" in first:
                return "zsh"
            if any(shell in first for shell in ("bash", "ksh", "dash", "/sh")):
                return "bash"
    except OSError:
        pass
    return default


def grammar_for(shell: str) -> Any:
    if shell == "zsh" and ZSH_LANG is not None:
        return ZSH_LANG
    return BASH_LANG


def parse_source(text: str, shell: str, path: str = "<memory>") -> Optional[ParsedFile]:
    if not TS_AVAILABLE:
        return None
    language = grammar_for(shell)
    if language is None:
        return None
    try:
        parser = Parser(language)
        tree = parser.parse(text.encode("utf-8"))
    except Exception:
        return None
    parsed = ParsedFile(path=path, shell=shell, text=text, tree=tree)
    _collect_functions(parsed, tree.root_node)
    return parsed


def _collect_functions(parsed: ParsedFile, node: Any) -> None:
    if node.type == "function_definition":
        name_node = node.child_by_field_name("name")
        body_node = node.child_by_field_name("body")
        if name_node is not None:
            name = name_node.text.decode("utf-8", errors="replace").strip()
            body = node.text.decode("utf-8", errors="replace")
            line = node.start_point[0] + 1
            info = FunctionInfo(
                name=name,
                body=body,
                file=parsed.path,
                line=line,
                shell=parsed.shell,
                node=node,
                parsed_file=parsed,
            )
            parsed.functions[name] = info
    for child in node.named_children:
        _collect_functions(parsed, child)


class Snapshot:
    def __init__(self, directory: str):
        self.dir = Path(directory)
        self.shell = read_text(self.dir / "shell", "bash").strip() or "bash"
        self.shell_version = read_text(self.dir / "shell_version").strip()
        self.cwd = read_text(self.dir / "cwd", os.getcwd()).strip() or os.getcwd()
        self.argv = read_nul_argv(self.dir / "argv")
        self.command = read_text(self.dir / "command.txt").strip()
        if not self.command and self.argv:
            self.command = shlex.join(self.argv)
        self.entry_name = read_text(self.dir / "entry_name").strip()
        self.entry_text = read_text(self.dir / "entry.txt")
        self.command_path = read_text(self.dir / "command_path.txt").strip()
        self.command_tail = read_text(self.dir / "command.tail").strip()
        rc_text = read_text(self.dir / "rc").strip()
        try:
            self.rc: Optional[int] = int(rc_text)
        except ValueError:
            self.rc = None
        self.env_vars: dict[str, str] = {}
        self.variables: dict[str, str] = {}
        self.aliases: dict[str, str] = {}
        self.functions: dict[str, FunctionInfo] = {}
        self.builtins: set[str] = set()
        self.keywords: set[str] = set()
        self.options = read_text(self.dir / "shopt.txt") + read_text(self.dir / "set.txt")

        self._load_env()
        self._load_variables()
        self._load_aliases()
        self._load_builtins()
        self._load_functions()

    # -- loading ------------------------------------------------------------

    def _load_env(self) -> None:
        for line in read_text(self.dir / "env.txt").splitlines():
            if "=" not in line:
                continue
            key, value = line.split("=", 1)
            if re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", key):
                self.env_vars[key] = value
                self.variables.setdefault(key, value)

    @staticmethod
    def _unquote(value: str) -> str:
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            body = value[1:-1]
            if value[0] == "'":
                return body.replace("'\\''", "'")
            return body.replace('\\"', '"').replace("\\\\", "\\")
        return value

    def _load_variables(self) -> None:
        text = read_text(self.dir / "variables.txt")
        for raw in text.splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            # Bash: declare -x NAME="value"
            match = re.match(r"^(?:declare|typeset)\s+(?:-[A-Za-z-]+\s+)?([A-Za-z_][A-Za-z0-9_]*)=(.*)$", line)
            if not match:
                # Zsh: export NAME=value
                match = re.match(r"^(?:export\s+)?(?:typeset\s+)?(?:-[A-Za-z-]+\s+)?([A-Za-z_][A-Za-z0-9_]*)=(.*)$", line)
            if not match:
                continue
            name, value = match.groups()
            if name in ("PATH", "path"):
                continue
            parsed_value = self._unquote(value)
            if parsed_value or name not in self.variables:
                self.variables[name] = parsed_value
        if "PATH" in self.env_vars:
            self.variables["PATH"] = self.env_vars["PATH"]

    def _load_aliases(self) -> None:
        for raw in read_text(self.dir / "aliases.txt").splitlines():
            line = raw.strip()
            if not line or "=" not in line:
                continue
            if line.startswith("alias "):
                line = line[6:].strip()
            name, value = line.split("=", 1)
            name = name.strip()
            if name:
                self.aliases[name] = self._unquote(value)

    def _load_builtins(self) -> None:
        for line in read_text(self.dir / "builtins.txt").splitlines():
            name = line.strip()
            if name:
                self.builtins.add(name)
        for line in read_text(self.dir / "keywords.txt").splitlines():
            name = line.strip()
            if name:
                self.keywords.add(name)
        # Common builtins that may not be listed by every shell.
        self.builtins.update(HIDDEN_BUILTINS)
        self.builtins.update(WRAPPER_COMMANDS)

    def _load_functions(self) -> None:
        if self.shell == "zsh":
            self._load_zsh_functions()
        else:
            self._load_bash_functions()

    def _load_bash_functions(self) -> None:
        text = read_text(self.dir / "functions.txt")
        blocks = text.split("#@@SHFLOW_FUNCTION@@ ")
        for block in blocks[1:]:
            name, _, body = block.partition("\n")
            name = name.strip()
            if name:
                self.functions[name] = FunctionInfo(name=name, body=body, shell="bash")
        for line in read_text(self.dir / "function_locations.txt").splitlines():
            parts = line.split(" ", 2)
            if len(parts) < 3:
                continue
            name, line_no, file_path = parts
            info = self.functions.get(name)
            if info is None:
                info = FunctionInfo(name=name, body="", shell="bash")
                self.functions[name] = info
            try:
                info.line = int(line_no)
            except ValueError:
                info.line = None
            info.file = file_path
            if info.line is not None and info.line <= 0:
                info.line = None
            if info.file == "environment" or info.line is None:
                info.file = None
                info.line = None
                info.imported = True

    def _load_zsh_functions(self) -> None:
        text = read_text(self.dir / "functions.txt")
        current: Optional[str] = None
        body: list[str] = []
        for line in text.splitlines():
            match = re.match(r"^(.+?) \(\) \{$", line)
            if match and current is None:
                current = match.group(1).strip()
                body = []
                continue
            if current is not None:
                if line == "}":
                    self.functions[current] = FunctionInfo(
                        name=current, body="\n".join(body), shell="zsh"
                    )
                    current = None
                    body = []
                else:
                    body.append(line)
        for line in read_text(self.dir / "function_sources.txt").splitlines():
            if "\t" not in line:
                continue
            name, file_path = line.split("\t", 1)
            info = self.functions.get(name)
            if info is None:
                info = FunctionInfo(name=name, body="", shell="zsh")
                self.functions[name] = info
            info.file = file_path.strip() or None

    # -- lookup -------------------------------------------------------------

    def path(self) -> list[str]:
        return [p for p in self.variables.get("PATH", self.env_vars.get("PATH", "")).split(":") if p]

    def find_command(self, name: str) -> Optional[str]:
        if "/" in name:
            expanded = os.path.expanduser(name)
            if os.path.isfile(expanded):
                return os.path.abspath(expanded)
            return None
        for directory in self.path():
            candidate = os.path.join(directory, name)
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return candidate
        return None


# ---------------------------------------------------------------------------
# Trace
# ---------------------------------------------------------------------------


@dataclass
class TraceRecord:
    file: Optional[str]
    line: Optional[int]
    func: str
    cmd: str
    rel_line: int = 0
    depth: int = 0
    vars: dict[str, str] = field(default_factory=dict)
    ts: Optional[float] = None
    pid: int = 0
    stack_len: int = 0
    incl: Optional[float] = None


@dataclass
class Assignment:
    name: str
    value: str
    func: str
    file: Optional[str]
    line: Optional[int]
    deferred: bool = False


class TraceData:
    def __init__(self, records: list[TraceRecord], snapshot: Snapshot):
        self.records = records
        self.snapshot = snapshot
        self.start_ts: Optional[float] = None
        self.end_ts: Optional[float] = None
        self.by_file_line: dict[tuple[str, int], list[TraceRecord]] = {}
        self.funcs: set[str] = set()
        for record in records:
            if record.func:
                self.funcs.add(record.func)
        self.assignments: list[Assignment] = []
        # Records folded out of the hotspot ranking (no source file); set by hotspots().
        self.hotspot_folded: int = 0
        self._collect_assignments()
        self._rebuild_index()

    def _rebuild_index(self) -> None:
        self.by_file_line = {}
        for record in self.records:
            if record.file and record.line:
                self.by_file_line.setdefault((record.file, record.line), []).append(record)

    def _collect_assignments(self) -> None:
        prefix_re = re.compile(
            r"^(?:local|typeset|declare|export|readonly)\s+(?:-[A-Za-z-]+\s+)?(.*)$"
        )
        scalar_re = re.compile(
            r"([A-Za-z_][A-Za-z0-9_]*)=((?:'[^']*'|\"[^\"]*\"|[^\s;|&]+))"
        )
        array_re = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)=\((.*?)\)")
        for index, record in enumerate(self.records):
            cmd = record.cmd.strip()
            if not cmd:
                continue
            match = prefix_re.match(cmd)
            if match:
                cmd = match.group(1)
            if cmd.startswith(("case ", "for ", "while ", "if ", "[[", "[ ")):
                continue
            found: list[tuple[str, str, bool]] = []
            array_spans: list[tuple[int, int]] = []
            for match in array_re.finditer(cmd):
                body = match.group(2).strip()
                try:
                    parts = shlex.split(body)
                except ValueError:
                    parts = body.split()
                found.append((match.group(1), "( " + " ".join(parts) + " )", False))
                array_spans.append(match.span())
            for start, end in reversed(array_spans):
                cmd = cmd[:start] + " " * (end - start) + cmd[end:]
            for match in scalar_re.finditer(cmd):
                name, value = match.group(1), match.group(2)
                if name in SKIP_ASSIGNMENT_NAMES:
                    continue
                if value[:1] in ("'", '"') and value[-1:] == value[:1]:
                    value = value[1:-1]
                deferred = value.startswith(("$(", "`"))
                if deferred:
                    # Zsh logs the unexpanded command; recover the result from
                    # the variable snapshot of a later record in the same scope.
                    value = self._later_value(index, name) or ""
                if not value or value in ("''", '""') or value.startswith("("):
                    continue
                found.append((name, value, deferred))
            for name, value, deferred in found:
                self.assignments.append(
                    Assignment(
                        name=name,
                        value=value,
                        func=record.func,
                        file=record.file,
                        line=record.line,
                        deferred=deferred,
                    )
                )

    def deferred_value(self, name: str, func: str) -> Optional[str]:
        """Zsh only knows call-site lines, so match recovered values by scope."""
        found: Optional[str] = None
        for assignment in self.assignments:
            if assignment.deferred and assignment.name == name and assignment.func == func:
                found = assignment.value
        return found

    def _later_value(self, index: int, name: str) -> Optional[str]:
        record = self.records[index]
        for later in self.records[index + 1 : index + 400]:
            if later.pid != record.pid or later.func != record.func:
                continue
            if later.file != record.file:
                continue
            value = later.vars.get(name, "").strip()
            if not value or value.startswith("$(") or "`" in value:
                return None
            return value
        return None

    def value_for(
        self, name: str, file: Optional[str], first: int, last: int
    ) -> Optional[str]:
        """Last traced value assigned to `name` on source lines first..last."""
        if not file:
            return None
        target = os.path.abspath(file)
        found: Optional[str] = None
        for assignment in self.assignments:
            if assignment.name != name or not assignment.file or assignment.line is None:
                continue
            if os.path.abspath(assignment.file) != target:
                continue
            if not first <= assignment.line <= max(first, last):
                continue
            value = assignment.value.strip()
            if not value or value in ("''", '""', "( )") or value.startswith(("$(", "Error:", "FATAL", "++", "+/")):
                continue
            if "`" in value or "$(" in value:
                continue
            found = value
        return found

    def assignments_for(self, func: str, file: Optional[str]) -> list[tuple[str, str]]:
        target = os.path.abspath(file) if file else None
        selected: dict[str, tuple[int, str]] = {}
        for assignment in self.assignments:
            if assignment.func != func:
                continue
            if target and assignment.file and os.path.abspath(assignment.file) != target:
                continue
            value = assignment.value.strip()
            if not value or value in ("''", '""', "( )") or value.startswith(("$(", "Error:", "FATAL", "++", "+/")):
                continue
            if "`" in value or "$(" in value:
                continue
            if assignment.name not in ASSIGNMENT_NAMES and not value.startswith(("/", "/cvmfs/")):
                continue
            score = 3 if value.startswith(("/", "/cvmfs/", "(")) else 1
            previous = selected.get(assignment.name)
            if previous is None or score >= previous[0]:
                selected[assignment.name] = (score, value)
        priority = {name: index for index, name in enumerate(ASSIGNMENT_PRIORITY)}
        ordered = sorted(
            selected.items(),
            key=lambda item: (priority.get(item[0], 999), item[0]),
        )
        return [(name, value) for name, (_score, value) in ordered[:24]]

    @staticmethod
    def _has_placeholder(value: str) -> bool:
        return bool(re.search(r"\$\{?[A-Za-z_(]", value))

    def values_map(self) -> dict[str, str]:
        """All usable trace values, for display-time shell expansion."""
        selected: dict[str, str] = {}
        for assignment in self.assignments:
            value = assignment.value.strip()
            if not value or value in ("''", '""', "( )") or value.startswith(("$(", "Error:", "FATAL", "++", "+/")):
                continue
            if "`" in value or "$(" in value or self._has_placeholder(value):
                continue
            # Function-relative positional references are not global values.
            if re.search(r"\$\{?[0-9@*#]", value):
                continue
            selected[assignment.name] = value
        for record in self.records:
            for name, value in record.vars.items():
                value = value.strip()
                if not value and name not in ("ext_path_atlas", "lcg_release"):
                    continue
                if "`" in value or "$(" in value:
                    continue
                selected[name] = value
        # A for-loop variable is not itself traced, but a single-package
        # showVersions invocation gives us its effective value.
        if "alrb_requestedTool" not in selected and "alrb_ListPackages" in selected:
            selected["alrb_requestedTool"] = selected["alrb_ListPackages"]
        if "alrb_listPackagesAr" not in selected and "alrb_ListPackages" in selected:
            selected["alrb_listPackagesAr"] = selected["alrb_ListPackages"]
        return selected

    def positionals_for(self, func: str) -> list[str]:
        if not func:
            return []
        mapping: dict[int, str] = {}
        for record in self.records:
            if record.func != func:
                continue
            for match in re.finditer(
                r"([A-Za-z_][A-Za-z0-9_]*)=\$([1-9])", record.cmd
            ):
                mapping[int(match.group(2))] = match.group(1)
        if not mapping:
            return []
        values = self.values_map()
        highest = max(mapping)
        return [values.get(mapping.get(index, ""), "") for index in range(1, highest + 1)]

    def reindex(self, functions: dict[str, FunctionInfo]) -> None:
        """Resolve Zsh function-relative trace lines once function locations are known."""
        changed = False
        for record in self.records:
            if record.line is not None or not record.func or record.file is not None:
                continue
            info = functions.get(record.func)
            if info is None or not info.file or info.line is None:
                continue
            record.file = os.path.abspath(info.file)
            record.line = info.line + record.rel_line
            changed = True
        if changed:
            self._rebuild_index()

    @classmethod
    def load(cls, path: Path, snapshot: Snapshot) -> Optional["TraceData"]:
        text = read_text(path)
        if not text.strip():
            return None
        # `--trace` puts python shims first in PATH.  A shim followed by :LINE
        # is the *location* of a python invocation: the shim script is real
        # code (the interpreter binary has no lines), so it is kept as-is.
        # Inside a *command*, the shim path only names the interpreter to run,
        # so it is rewritten to the real binary found in the snapshot's PATH.

        def real_interpreter(match: re.Match[str]) -> str:
            if match.group(2) is not None:   # a file:line site -- keep the shim
                return match.group(0)
            return snapshot.find_command(match.group(1)) or match.group(0)

        text = re.sub(
            r"/[^\s=:'\";]*?/shflow\.[^/\s]+/shims/(python[\d.]*)(:\d+)?",
            real_interpreter,
            text,
        )
        records: list[TraceRecord] = []
        if snapshot.shell == "zsh":
            records = cls._parse_zsh(text, snapshot)
        else:
            records = cls._parse_bash(text, snapshot)
        data = cls(records, snapshot)
        data.compute_times(path.parent)
        return data

    def compute_times(self, directory: Path) -> None:
        """Give every record an inclusive wall-clock time.

        A record's time runs until the next record of the same process whose
        call stack is no deeper (so function calls and sourced files include
        their callee), or until the next record of any process when it was the
        last one of its process (subshells, pipeline members, external
        commands).  Times of concurrent processes can overlap.
        """
        timed = [r for r in self.records if r.ts is not None]
        if not timed:
            return
        try:
            end_ts = float(read_text(directory / "end_ts").strip())
        except ValueError:
            end_ts = timed[-1].ts
        end_ts = max(end_ts, timed[-1].ts)
        try:
            self.start_ts = float(read_text(directory / "start_ts").strip())
        except ValueError:
            self.start_ts = timed[0].ts
        self.end_ts = end_ts
        stacks: dict[int, list[tuple[int, int]]] = {}
        for index in range(len(timed) - 1, -1, -1):
            record = timed[index]
            stack = stacks.setdefault(record.pid, [])
            while stack and stack[-1][1] > record.stack_len:
                stack.pop()
            if stack:
                finish = timed[stack[-1][0]].ts
            elif index + 1 < len(timed):
                finish = timed[index + 1].ts
            else:
                finish = end_ts
            record.incl = max(0.0, finish - record.ts)
            stack.append((index, record.stack_len))

    def total_time(self) -> Optional[float]:
        if self.end_ts is None or self.start_ts is None:
            return None
        return max(0.0, self.end_ts - self.start_ts)

    def hotspots(self, limit: int, min_time: float) -> list[tuple[float, int, str, Optional[str], int]]:
        """Rank commands by exclusive time: the gap until the next ranked command.

        Unlike the tree times, nothing is counted twice, so the figures sum to
        the total run time.  Repeated executions of one source line are merged.

        Two kinds of records are not ranked, and the wall-clock gap that follows
        them folds into the previous ranked command -- the command that was
        actually still running:

        - Records from shflow itself (shflow.sh and the trace environment),
          which is bookkeeping, not workflow.  The PATH shims under
          $snapshot/shims are the exception: they are the code location of
          python invocations (the interpreter itself is a binary), so their
          records stay ranked.
        - Records without a source file, i.e. commands run by a child
          `/bin/sh -c` from inside a program (BASH_SOURCE is empty).  Such a
          record cannot be located, and the gap after it is usually the
          program's own in-process work: a ROOT/Cling startup probe like
          `LD_DEBUG=libs LD_PRELOAD=DOESNOTEXIST ls` would otherwise be
          credited with the minutes of Athena work that follow it.  When no
          record has a source file at all, they are ranked after all so the
          list is not empty.
        """
        internal = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "shflow.sh"))
        snapshot_dir = os.path.abspath(str(self.snapshot.dir)) if str(self.snapshot.dir) else ""
        shims_dir = os.path.join(snapshot_dir, "shims") if snapshot_dir else ""

        def is_internal(record: TraceRecord) -> bool:
            if not record.file:
                return False
            path = os.path.abspath(record.file)
            if path == internal:
                return True
            if not snapshot_dir:
                return False
            if shims_dir and (path == shims_dir or path.startswith(shims_dir + os.sep)):
                return False  # the python shims are traced workflow, not bookkeeping
            return path == snapshot_dir or path.startswith(snapshot_dir + os.sep)

        ranked_records = [r for r in self.records if r.ts is not None and not is_internal(r)]
        located = [r for r in ranked_records if r.file]
        self.hotspot_folded = 0
        if located:
            self.hotspot_folded = len(ranked_records) - len(located)
            ranked_records = located
        groups: dict[tuple, list[Any]] = {}
        for pos, record in enumerate(ranked_records):
            nxt = ranked_records[pos + 1].ts if pos + 1 < len(ranked_records) else self.end_ts
            gap = max(0.0, (nxt or record.ts) - record.ts)
            parts = record.cmd.split(None, 1)
            first = os.path.basename(normalize_command_name(parts[0])) if parts else ""
            if self.snapshot.shell != "zsh":
                key = (record.file, record.line, first)
            else:
                # Zsh records the command the shell is about to run, so the
                # call site line is the useful location (the executed line may
                # differ inside a function).
                key = (record.file, record.line or 0, record.cmd[:80])
            entry = groups.setdefault(key, [0.0, 0, record.cmd])
            entry[0] += gap
            entry[1] += 1
        ranked = sorted(groups.items(), key=lambda item: item[1][0], reverse=True)
        return [
            (v[0], v[1], v[2], k[0], k[1] or 0)
            for k, v in ranked[:limit]
            if v[0] >= min_time
        ]

    def time_at(
        self, file: Optional[str], line: Optional[int], name: str, args: str = ""
    ) -> Optional[tuple[float, int]]:
        """Return (inclusive seconds, executions) for a command at a source line."""
        if self.snapshot.shell == "zsh":
            # Zsh records the call site rather than the executed line, so
            # match on the command words instead.
            base = os.path.basename(normalize_command_name(name))
            want = args.split()
            total, count = 0.0, 0
            for record in self.records:
                if record.incl is None:
                    continue
                parts = record.cmd.split()
                if not parts or os.path.basename(normalize_command_name(parts[0])) != base:
                    continue
                if want and parts[1:len(want) + 1] != want:
                    continue
                total += record.incl
                count += 1
            return (total, count) if count else None
        if not file or not line:
            return None
        records = self.by_file_line.get((os.path.abspath(file), line), [])
        base = os.path.basename(normalize_command_name(name))
        total, count = 0.0, 0
        for record in records:
            if record.incl is None:
                continue
            parts = record.cmd.split(None, 1)
            first = normalize_command_name(parts[0]) if parts else ""
            if first == name or os.path.basename(first) == base:
                total += record.incl
                count += 1
        return (total, count) if count else None

    @staticmethod
    def _norm_file(value: str, cwd: str) -> Optional[str]:
        if not value or value in ("zsh", "bash", "sh", "environment"):
            return None
        if not os.path.isabs(value):
            candidate = os.path.join(cwd, value)
            if os.path.exists(candidate):
                return os.path.abspath(candidate)
        return os.path.abspath(value)

    @classmethod
    def _parse_bash(cls, text: str, snapshot: Snapshot) -> list[TraceRecord]:
        records: list[TraceRecord] = []
        pattern = re.compile(r"^(\++)(?:(\d+(?:\.\d+)?)@(\d+)@)?(.*?):(\d+):([^:]*): (.*)$")
        for raw in text.splitlines():
            match = pattern.match(raw)
            if not match:
                continue
            _plus, ts_value, pid_value, file_value, line_value, stack, cmd = match.groups()
            if cmd.strip() in ("set +x", "set -x"):
                continue
            func = stack.strip().split()[0] if stack.strip() else ""
            if func.startswith("_shflow_") or file_value.endswith(("shflow.sh", "bash_env.sh")):
                continue
            records.append(
                TraceRecord(
                    file=cls._norm_file(file_value, snapshot.cwd),
                    line=int(line_value),
                    func=func,
                    cmd=cmd.strip(),
                    depth=len(_plus),
                    ts=float(ts_value) if ts_value else None,
                    pid=int(pid_value) if pid_value else 0,
                    stack_len=len(stack.split()),
                )
            )
        return records

    @classmethod
    def _parse_zsh(cls, text: str, snapshot: Snapshot) -> list[TraceRecord]:
        records: list[TraceRecord] = []
        zsh_pattern = re.compile(r"^(\++)(.+?):(\d+): (.*)$")
        bash_pattern = re.compile(r"^(\++)(?:(\d+(?:\.\d+)?)@(\d+)@)?(.*?):(\d+):([^:]*): (.*)$")
        for raw in text.splitlines():
            # Zsh TRAPDEBUG records have an unambiguous prefix.
            if raw.startswith("#SHFLOW:"):
                payload = raw[len("#SHFLOW:") :]
                payload, _, vars_text = payload.partition("#VARS#")
                site_match = re.match(r"^(.*?):([^:]*?):(\d+):(.*)$", payload)
                if not site_match:
                    continue
                stack_str, site, line_text, cmd = site_match.groups()
                record_vars: dict[str, str] = {}
                for item in vars_text.split(";"):
                    if "=" in item:
                        key, value = item.split("=", 1)
                        if key:
                            record_vars[key] = value
                raw_funcs = stack_str.split(">")
                file_from_stack = next(
                    (
                        item
                        for item in raw_funcs
                        if "/" in item or item.endswith((".sh", ".zsh"))
                    ),
                    None,
                )
                funcs = [
                    item
                    for item in raw_funcs
                    if item
                    and item != file_from_stack
                    and item
                    not in (
                        "TRAPDEBUG",
                        "(eval)",
                        "_shflow_zsh_trap",
                        "_shflow_trace_zsh",
                        "shflow",
                    )
                ]
                func = funcs[0] if funcs else ""
                ts_text = record_vars.pop("__ts", "")
                pid_text = record_vars.pop("__pid", "")
                if cmd.startswith("_shflow_") or "SHFLOW_TRACE_FILE" in cmd or '$out/command.' in cmd or 'command.out"' in cmd or '"$out/' in cmd:
                    continue
                # Shim/pytrace bookkeeping, not part of the traced workflow.
                if cmd.strip() in ("unset TRAPDEBUG",):
                    continue
                if re.match(r"^[^\s]+ \(\) \{", cmd) or cmd.strip() in ("{", "}"):
                    continue
                file_value: Optional[str] = None
                line: Optional[int] = None
                try:
                    line = int(line_text)
                except ValueError:
                    line = None
                file_value = cls._norm_file(site, snapshot.cwd)
                if file_value is None and file_from_stack:
                    file_value = cls._norm_file(file_from_stack, snapshot.cwd)
                records.append(
                    TraceRecord(
                        file=file_value,
                        line=line,
                        func=func,
                        cmd=cmd.strip(),
                        depth=len(funcs),
                        vars=record_vars,
                        ts=float(ts_text) if re.fullmatch(r"\d+(\.\d+)?", ts_text) else None,
                        pid=int(pid_text) if pid_text.isdigit() else 0,
                        stack_len=len(funcs),
                    )
                )
                continue
            # A Bash child script instrumented via BASH_ENV writes the Bash
            # PS4 format. Parse it before the Zsh format.
            bash_match = bash_pattern.match(raw)
            if bash_match:
                _plus, b_ts, b_pid, file_value, line_value, stack, cmd = bash_match.groups()
                func = stack.strip().split()[0] if stack.strip() else ""
                if func.startswith("_shflow_") or file_value.endswith(("shflow.sh", "bash_env.sh")):
                    continue
                records.append(
                    TraceRecord(
                        file=cls._norm_file(file_value, snapshot.cwd),
                        line=int(line_value),
                        func=func,
                        cmd=cmd.strip(),
                        depth=len(_plus),
                        ts=float(b_ts) if b_ts else None,
                        pid=int(b_pid) if b_pid else 0,
                        stack_len=len(stack.split()),
                    )
                )
                continue
            match = zsh_pattern.match(raw)
            if not match:
                continue
            _plus, name, line_value, cmd = match.groups()
            name = name.strip()
            if name.startswith("_shflow_"):
                continue
            rel_line = int(line_value)
            if "/" in name or name.endswith((".sh", ".zsh")):
                file_value = cls._norm_file(name, snapshot.cwd)
                line = rel_line
                func = ""
            else:
                func = name
                info = snapshot.functions.get(name)
                if info is not None and info.line is None and info.file:
                    parsed = parse_source(read_text(Path(info.file)), detect_shell(info.file, "zsh"), info.file)
                    if parsed is not None:
                        found = parsed.functions.get(name)
                        if found is not None:
                            info.line = found.line
                file_value = cls._norm_file(info.file, snapshot.cwd) if info and info.file else None
                line = (info.line + rel_line) if info and info.line else None
            if cmd.strip() in ("unsetopt xtrace", "setopt xtrace"):
                continue
            records.append(
                TraceRecord(
                    file=file_value,
                    line=line,
                    func=func,
                    cmd=cmd.strip(),
                    rel_line=rel_line if line is None else 0,
                    depth=len(_plus),
                )
            )
        return records

    def has_file(self, path: Optional[str]) -> Optional[bool]:
        if not path:
            return None
        target = os.path.abspath(path)
        return any(record.file == target for record in self.records)

    def has_call_at(self, file: Optional[str], line: Optional[int]) -> Optional[bool]:
        if not file or not line:
            return None
        target = os.path.abspath(file)
        return bool(self.by_file_line.get((target, line)))

    def records_for_command(
        self, file: Optional[str], line: Optional[int], name: str
    ) -> list["TraceRecord"]:
        """Records at file:line whose command word is `name`.

        Used to tell same-line alternatives (`a || b`, `a; b`, a one-line
        `case`) apart: an occurrence beyond the runs the trace saw at that
        line did not execute.  Bash traces every list element expanded, so
        the count is exact; zsh records `a || b` and pipelines as one
        whole-line command, so a single record can stand for several
        occurrences (see `Analyzer._alternative_ran`).
        """
        if not file or not line:
            return []
        base = os.path.basename(normalize_command_name(name).strip("\"'"))
        if not base or "$" in base or "`" in base:
            return []
        out: list[TraceRecord] = []
        for record in self.by_file_line.get((os.path.abspath(file), line), []):
            parts = record.cmd.split(None, 1)
            first = normalize_command_name(parts[0]).strip("\"'") if parts else ""
            if not first or "$" in first or "`" in first:
                continue
            if first == name or os.path.basename(first) == base:
                out.append(record)
        return out

    def command_at(self, file: Optional[str], line: Optional[int]) -> Optional[str]:
        if not file or not line:
            return None
        target = os.path.abspath(file)
        records = self.by_file_line.get((target, line), [])
        if not records:
            return None
        outer = min(records, key=lambda record: record.depth)
        return outer.cmd.strip() or None

    def source_target_at(self, file: Optional[str], line: Optional[int], source_word: str) -> Optional[str]:
        """The expanded `source <target>` argument at file:line, from the trace.

        Bash's xtrace records commands after expansion, so a target the
        static analysis cannot evaluate (`source `which x``, `source $(cmd)`,
        `source $var`) can be recovered from the trace.  Zsh records the
        command as typed, so nothing is returned there.
        """
        if not file or line is None:
            return None
        for record in self.by_file_line.get((os.path.abspath(file), line), []):
            try:
                words = shlex.split(record.cmd)
            except ValueError:
                words = record.cmd.split()
            if (
                len(words) >= 2
                and words[0] == source_word
                and "$" not in words[1]
                and "`" not in words[1]
            ):
                return words[1]
        return None

    def vars_at(self, file: Optional[str], line: Optional[int]) -> dict[str, str]:
        """Return non-empty captured variables at the first outer record for (file, line)."""
        if not file or not line:
            return {}
        target = os.path.abspath(file)
        records = self.by_file_line.get((target, line), [])
        if not records:
            return {}
        outer = min(records, key=lambda record: record.depth)
        return {k: v for k, v in outer.vars.items() if v}

    def command_seen(self, name: str, args: str = "") -> bool:
        target_base = os.path.basename(normalize_command_name(name))
        try:
            tokens = [
                token
                for token in shlex.split(args)
                if token and not token.startswith(("$", "-"))
            ][:2]
        except ValueError:
            tokens = []
        for record in self.records:
            parts = record.cmd.split(None, 1)
            first = normalize_command_name(parts[0]) if parts else ""
            if os.path.basename(first) != target_base:
                continue
            if not tokens or all(token in record.cmd for token in tokens):
                return True
        return False

    def case_seen(
        self,
        pattern: str,
        func: str = "",
        file: Optional[str] = None,
        raw_pattern: str = "",
    ) -> bool:
        if not pattern or pattern.startswith(("$", "${")):
            return True
        if raw_pattern.startswith(("$", "${")):
            return True
        target = os.path.abspath(file) if file else None
        for record in self.records:
            if func and record.func and record.func != func:
                continue
            if target and record.file and os.path.abspath(record.file) != target:
                continue
            cmd = record.cmd.strip()
            if cmd.startswith("case ") and pattern in cmd:
                return True
        return False

    def command_for(
        self,
        name: str,
        file: Optional[str],
        line: Optional[int],
    ) -> Optional[str]:
        if not file or not line:
            return None
        target = os.path.abspath(file)
        records = self.by_file_line.get((target, line), [])
        target_base = os.path.basename(name)
        matching = []
        for record in records:
            parts = record.cmd.split(None, 1)
            first = normalize_command_name(parts[0]) if parts else ""
            if first == name or os.path.basename(first) == target_base:
                matching.append(record)
        if not matching:
            return None
        record = min(matching, key=lambda item: item.depth)
        self.last_command_vars = record.vars
        return record.cmd.strip() or None

    def command_matching(
        self,
        file: Optional[str],
        tokens: list[str],
        name: Optional[str] = None,
        allow_dynamic: bool = False,
    ) -> Optional[str]:
        target = os.path.abspath(file) if file else None
        hints = []
        for token in tokens:
            token = token.strip()
            if not token or token.startswith("$("):
                continue
            match = re.match(r"^\$\{?[A-Za-z_][A-Za-z0-9_]*\}?(.*)$", token)
            if match:
                token = match.group(1).strip()
            if not token or token.startswith("-"):
                continue
            if len(token) < 5:
                continue
            hints.append(token)
        if not hints:
            return None
        hints.sort(key=len, reverse=True)
        expected_base = os.path.basename(normalize_command_name(name)) if name else None
        for record in self.records:
            if target and record.file and os.path.abspath(record.file) != target:
                continue
            if not any(hint in record.cmd for hint in hints):
                continue
            parts = record.cmd.split(None, 1)
            first = normalize_command_name(parts[0]) if parts else ""
            if not first:
                continue
            if expected_base:
                if os.path.basename(first) != expected_base:
                    dynamic_candidate = parts[0].strip("\"'")
                    is_dynamic_command = bool(
                        re.fullmatch(
                            r"\$\{?[A-Za-z_][A-Za-z0-9_:\.\-\[\]@]*\}?",
                            dynamic_candidate,
                        )
                    )
                    if not (allow_dynamic and is_dynamic_command):
                        continue
            else:
                if (
                    first in CONTROL_WORDS
                    or first in ("[", "[[", "test")
                    or "$" in first
                    or re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", first)
                ):
                    continue
            return record.cmd.strip()
        return None

    def resolved_command(self, name: str, tokens: list[str]) -> Optional[str]:
        target_base = os.path.basename(normalize_command_name(name))
        hints = []
        for token in tokens:
            token = token.strip()
            if not token or token.startswith(("$", "-", "(")):
                continue
            if len(token) < 5:
                continue
            hints.append(token)
        if not hints:
            return None
        best: Optional[str] = None
        for record in self.records:
            if not any(hint in record.cmd for hint in hints):
                continue
            try:
                parts = shlex.split(record.cmd)
            except ValueError:
                parts = record.cmd.split()
            for index, part in enumerate(parts):
                if os.path.basename(normalize_command_name(part)) != target_base:
                    continue
                candidate = " ".join(parts[index:])
                if re.search(r"\$\{?[A-Za-z_(]", candidate):
                    continue
                if best is None or len(candidate) > len(best):
                    best = candidate
                break
        return best

    def is_executed_func(self, name: str) -> Optional[bool]:
        return name in self.funcs

    def dynamic_call(self, name_raw: str, file: Optional[str], line: Optional[int]) -> Optional[str]:
        if not file or not line:
            return None
        outer = self.command_at(file, line)
        if outer:
            first = normalize_command_name(outer.split()[0])
            if first and "$" not in first:
                return first
        return None


# ---------------------------------------------------------------------------
# LSP
# ---------------------------------------------------------------------------


class LSPClient:
    def __init__(self, cmd: list[str], root: str, env: Optional[dict[str, str]] = None):
        self.proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
            env=env,
        )
        self.root = root
        self.next_id = 1
        self.responses: dict[int, dict[str, Any]] = {}
        self.lock = threading.Lock()
        self.stderr_lines: list[str] = []
        self._stop = False
        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()
        self._stderr_reader = threading.Thread(target=self._read_stderr, daemon=True)
        self._stderr_reader.start()
        self.server_info: dict[str, Any] = {}
        self.capabilities: dict[str, Any] = {}

    def _read_stderr(self) -> None:
        try:
            for line in self.proc.stderr:
                self.stderr_lines.append(line.decode("utf-8", errors="replace").rstrip())
        except Exception:
            pass

    def _read_message(self) -> Optional[dict[str, Any]]:
        headers: dict[str, str] = {}
        while True:
            line = self.proc.stdout.readline()
            if not line:
                return None
            line = line.decode("utf-8", errors="replace").strip()
            if not line:
                break
            if ":" in line:
                key, value = line.split(":", 1)
                headers[key.lower()] = value.strip()
        length = int(headers.get("content-length", "0"))
        body = self.proc.stdout.read(length)
        if not body:
            return None
        return json.loads(body.decode("utf-8", errors="replace"))

    def _read_loop(self) -> None:
        while not self._stop:
            try:
                message = self._read_message()
            except Exception:
                return
            if message is None:
                return
            if "id" in message and ("result" in message or "error" in message):
                with self.lock:
                    self.responses[message["id"]] = message
            elif "id" in message and "method" in message:
                self._send({"jsonrpc": "2.0", "id": message["id"], "result": None})

    def _send(self, message: dict[str, Any]) -> None:
        data = json.dumps(message).encode("utf-8")
        self.proc.stdin.write(f"Content-Length: {len(data)}\r\n\r\n".encode("ascii") + data)
        self.proc.stdin.flush()

    def request(self, method: str, params: Any, timeout: float = 10.0) -> dict[str, Any]:
        with self.lock:
            request_id = self.next_id
            self.next_id += 1
        self._send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
        deadline = time.time() + timeout
        while time.time() < deadline:
            with self.lock:
                if request_id in self.responses:
                    return self.responses.pop(request_id)
            time.sleep(0.02)
        return {"error": {"message": f"timeout waiting for {method}"}}

    def notify(self, method: str, params: Any) -> None:
        self._send({"jsonrpc": "2.0", "method": method, "params": params})

    def initialize(self) -> bool:
        root_uri = "file://" + os.path.abspath(self.root)
        response = self.request(
            "initialize",
            {
                "processId": os.getpid(),
                "rootUri": root_uri,
                "rootPath": os.path.abspath(self.root),
                "workspaceFolders": [
                    {"uri": root_uri, "name": os.path.basename(self.root) or "root"}
                ],
                "capabilities": {
                    "textDocument": {
                        "documentSymbol": {"hierarchicalDocumentSymbolSupport": True},
                        "definition": {},
                        "hover": {},
                        "callHierarchy": {},
                    },
                    "workspace": {"symbol": {}},
                },
                "initializationOptions": {},
            },
            timeout=20.0,
        )
        if "error" in response:
            return False
        result = response.get("result", {})
        self.capabilities = result.get("capabilities", {})
        self.server_info = result.get("serverInfo", {})
        self.notify("initialized", {})
        return True

    def did_open(self, path: str) -> str:
        text = read_text(Path(path))
        uri = "file://" + os.path.abspath(path)
        language_id = "zsh" if path.endswith(".zsh") else "shellscript"
        self.notify(
            "textDocument/didOpen",
            {
                "textDocument": {
                    "uri": uri,
                    "languageId": language_id,
                    "version": 1,
                    "text": text,
                }
            },
        )
        return uri

    def close(self) -> None:
        self._stop = True
        try:
            self.request("shutdown", None, timeout=2.0)
            self.notify("exit", None)
        except Exception:
            pass
        try:
            self.proc.terminate()
            self.proc.wait(timeout=2)
        except Exception:
            try:
                self.proc.kill()
            except Exception:
                pass


@dataclass
class LSPSymbol:
    name: str
    kind: int
    line: int
    end_line: int
    uri: str


class LSPManager:
    def __init__(
        self,
        snapshot: Snapshot,
        root: Optional[str] = None,
        server_override: Optional[str] = None,
        no_lsp: bool = False,
        verbose: bool = False,
    ):
        self.snapshot = snapshot
        self.verbose = verbose
        self.disabled = no_lsp or not TS_AVAILABLE
        self.client: Optional[LSPClient] = None
        self.backend = "none"
        self.root = root or snapshot.variables.get("ATLAS_LOCAL_ROOT_BASE") or snapshot.cwd
        self.server_cmd = self._find_server(server_override)
        self.symbol_cache: dict[str, list[LSPSymbol]] = {}
        self.started = False
        self.symbols_used = 0
        self.call_hierarchy_used = False
        if self.server_cmd is None:
            self.disabled = True

    def _find_server(self, override: Optional[str]) -> Optional[list[str]]:
        override = override or os.environ.get("SHFLOW_LSP_SERVER")
        if override:
            name = os.path.basename(override)
            args = os.environ.get("SHFLOW_LSP_ARGS")
            if args is None:
                args = "server" if "shuck" in name else "start"
            return [override, *shlex.split(args)]
        if os.environ.get("SHFLOW_NO_LSP") == "1":
            return None
        if self.snapshot.shell == "zsh":
            candidates = [
                os.environ.get("SHFLOW_ZSH_LSP"),
                shutil.which("shuck"),
                str(Path(os.environ.get("SHFLOW_HOME", ".")) / ".venv" / "bin" / "shuck"),
            ]
            default_args = "server"
        else:
            candidates = [
                os.environ.get("SHFLOW_BASH_LSP"),
                shutil.which("bash-language-server"),
                str(Path(os.environ.get("SHFLOW_HOME", ".")) / ".lsp" / "node_modules" / ".bin" / "bash-language-server"),
            ]
            default_args = "start"
        for candidate in candidates:
            if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                args = os.environ.get("SHFLOW_LSP_ARGS")
                if args is None:
                    args = default_args
                return [candidate, *shlex.split(args)]
        return None

    def start(self) -> bool:
        if self.disabled:
            return False
        if self.started:
            return self.client is not None
        self.started = True
        env = dict(os.environ)
        if self.snapshot.shell == "zsh" and "shuck" in self.server_cmd[0]:
            # Support a --target installation such as /tmp/.../bin/shuck.
            lib_dir = os.path.dirname(os.path.dirname(self.server_cmd[0]))
            if lib_dir:
                env["PYTHONPATH"] = lib_dir + (":" + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
        try:
            self.client = LSPClient(self.server_cmd, self.root, env=env)
            if not self.client.initialize():
                self._warn("LSP initialize failed")
                self.client.close()
                self.client = None
                return False
        except Exception as exc:
            self._warn(f"LSP start failed: {exc}")
            self.client = None
            return False
        self.backend = os.path.basename(self.server_cmd[0])
        if self.client.server_info.get("version"):
            self.backend += " " + str(self.client.server_info["version"])
        return True

    def _warn(self, message: str) -> None:
        if self.verbose:
            print(f"shflow: {message}", file=sys.stderr)

    def supports_call_hierarchy(self) -> bool:
        return bool(self.client and self.client.capabilities.get("callHierarchyProvider"))

    def symbols(self, path: str) -> list[LSPSymbol]:
        if not path or self.disabled:
            return []
        if path in self.symbol_cache:
            return self.symbol_cache[path]
        if not self.start():
            return []
        assert self.client is not None
        try:
            uri = self.client.did_open(path)
            response = self.client.request(
                "textDocument/documentSymbol",
                {"textDocument": {"uri": uri}},
                timeout=15.0,
            )
        except Exception as exc:
            self._warn(f"LSP documentSymbol failed for {path}: {exc}")
            return []
        result: list[LSPSymbol] = []
        self._flatten_symbols(response.get("result") or [], result)
        self.symbol_cache[path] = result
        self.symbols_used += len(result)
        return result

    def _flatten_symbols(self, items: Any, out: list[LSPSymbol]) -> None:
        if not isinstance(items, list):
            return
        for item in items:
            if not isinstance(item, dict):
                continue
            location = item.get("location") if isinstance(item.get("location"), dict) else None
            range_ = item.get("range") or (location or {}).get("range") or {}
            start = range_.get("start") or {}
            end = range_.get("end") or {}
            name = item.get("name")
            if name:
                out.append(
                    LSPSymbol(
                        name=str(name),
                        kind=int(item.get("kind") or 0),
                        line=int(start.get("line", -1)) + 1,
                        end_line=int(end.get("line", -1)) + 1,
                        uri=str(item.get("uri") or (location or {}).get("uri") or ""),
                    )
                )
            self._flatten_symbols(item.get("children"), out)

    def call_hierarchy(self, path: str, line: int, character: int = 0) -> list[LSPSymbol]:
        if not path or self.disabled or not self.supports_call_hierarchy():
            return []
        if not self.start():
            return []
        assert self.client is not None
        uri = "file://" + os.path.abspath(path)
        response = self.client.request(
            "textDocument/prepareCallHierarchy",
            {
                "textDocument": {"uri": uri},
                "position": {"line": max(0, line - 1), "character": character},
            },
            timeout=10.0,
        )
        items = response.get("result") or []
        if not isinstance(items, list) or not items:
            return []
        item = items[0]
        calls: list[LSPSymbol] = []
        outgoing = self.client.request(
            "callHierarchy/outgoingCalls", {"item": item}, timeout=10.0
        )
        for edge in outgoing.get("result") or []:
            target = edge.get("to") or {}
            range_ = target.get("range") or {}
            start = range_.get("start") or {}
            name = target.get("name")
            if name:
                calls.append(
                    LSPSymbol(
                        name=str(name),
                        kind=int(target.get("kind") or 0),
                        line=int(start.get("line", -1)) + 1,
                        end_line=int((range_.get("end") or {}).get("line", -1)) + 1,
                        uri=str(target.get("uri") or ""),
                    )
                )
        if calls:
            self.call_hierarchy_used = True
        return calls

    def close(self) -> None:
        if self.client:
            self.client.close()
            self.client = None


# ---------------------------------------------------------------------------
# Graph
# ---------------------------------------------------------------------------


@dataclass
class Edge:
    target: "Node"
    kind: str = "call"
    executed: Optional[bool] = None


@dataclass
class Node:
    kind: str
    name: str
    detail: str = ""
    file: Optional[str] = None
    line: Optional[int] = None
    args: str = ""
    source_expr: str = ""
    call_file: Optional[str] = None
    call_line: Optional[int] = None
    executed: Optional[bool] = None
    truncated: bool = False
    hidden: bool = False
    children: list[Edge] = field(default_factory=list)
    site_file: Optional[str] = None
    site_line: Optional[int] = None
    time: Optional[float] = None
    self_time: Optional[float] = None
    count: int = 0

    def add(self, target: "Node", kind: str = "call") -> None:
        self.children.append(Edge(target=target, kind=kind, executed=target.executed))


@dataclass
class CallInfo:
    name: str
    args: list[str]
    raw: str
    line: int
    context: tuple[str, ...] = ()
    kind: str = "call"
    file: Optional[str] = None
    end_line: int = 0


# ---------------------------------------------------------------------------
# AST call extraction
# ---------------------------------------------------------------------------


def _node_text(node: Any) -> str:
    try:
        return node.text.decode("utf-8", errors="replace")
    except Exception:
        return ""


def _condition_text(node: Any) -> str:
    parts: list[str] = []
    for index, child in enumerate(node.children):
        if node.field_name_for_child(index) == "condition":
            parts.append(_node_text(child))
    return " ".join(parts)


class Label(str):
    """Context label that remembers the source line where it appears."""

    line: Optional[int] = None

    def __eq__(self, other: object) -> bool:
        if isinstance(other, Label):
            return str.__eq__(self, other) and self.line == other.line
        return str.__eq__(self, other)

    def __hash__(self) -> int:
        return hash((str(self), self.line))


def _lab(text: str, node: Any) -> Label:
    label = Label(text)
    label.line = node.start_point[0] + 1
    return label


def extract_calls(parsed: ParsedFile, root: Any) -> list[CallInfo]:
    calls: list[CallInfo] = []

    def walk(node: Any, context: tuple[str, ...], kind: str) -> None:
        ntype = node.type

        if ntype == "function_definition":
            return

        if ntype in ("if_statement", "elif_clause", "else_clause"):
            if ntype == "else_clause":
                label = "else"
            else:
                condition = _condition_text(node)
                prefix = "elif" if ntype == "elif_clause" else "if"
                label = f"{prefix} {truncate(condition, 100)}".strip()
            label = _lab(label, node)
            conditions = {
                child
                for index, child in enumerate(node.children)
                if node.field_name_for_child(index) == "condition"
            }
            for child in node.named_children:
                if child in conditions:
                    continue
                if ntype == "if_statement" and child.type in ("elif_clause", "else_clause"):
                    # if/elif/else are mutually exclusive: keep them as siblings.
                    walk(child, context, kind)
                else:
                    walk(child, context + (label,), kind)
            return

        if ntype in ("for_statement", "while_statement", "until_statement"):
            variable = node.child_by_field_name("variable")
            values = [
                child
                for index, child in enumerate(node.children)
                if node.field_name_for_child(index) == "value"
            ]
            if ntype == "for_statement":
                label = "for "
                if variable is not None:
                    label += _node_text(variable)
                if values:
                    label += " in " + " ".join(_node_text(value) for value in values)
            else:
                label = ntype.replace("_statement", "") + " " + truncate(_condition_text(node), 100)
            label = _lab(label.strip(), node)
            body = node.child_by_field_name("body")
            if body is not None:
                walk(body, context + (label,), kind)
            return

        if ntype == "case_statement":
            value = node.child_by_field_name("value")
            label = _lab("case " + (_node_text(value) if value is not None else ""), node)
            for child in node.named_children:
                if child is value:
                    continue
                if child.type == "case_item":
                    pattern = child.child_by_field_name("value")
                    pattern_text = _node_text(pattern) if pattern is not None else "?"
                    walk(child, context + (label, _lab(f"case {pattern_text.strip()}", child)), kind)
                else:
                    walk(child, context + (label,), kind)
            return

        if ntype == "pipeline":
            for child in node.named_children:
                walk(child, context, "pipeline")
            return

        if ntype in ("command_substitution", "process_substitution"):
            label = _lab("$()", node)
            for child in node.named_children:
                walk(child, context + (label,), kind)
            return

        if ntype in ("heredoc_body", "heredoc_content", "heredoc_start", "heredoc_end"):
            return

        if ntype == "variable_assignment":
            name_node = node.child_by_field_name("name")
            value_node = node.child_by_field_name("value")
            for child in node.named_children:
                walk(child, context, kind)
            if name_node is not None:
                value_text = _node_text(value_node) if value_node is not None else ""
                is_arg = bool(re.match(r"""^["']?\$(?:\{[0-9@*#]|[0-9@*#])""", value_text))
                calls.append(
                    CallInfo(
                        name=_node_text(name_node).strip(),
                        args=[],
                        raw=_node_text(node),
                        line=node.start_point[0] + 1,
                        context=context,
                        kind="arg" if is_arg else "assign",
                        file=parsed.path,
                        end_line=node.end_point[0] + 1,
                    )
                )
            return

        if ntype == "command":
            name_node = node.child_by_field_name("name")
            # The shell expands the whole command line before running the
            # command, so a $(...)/<(...) in an argument runs first: walk the
            # substitutions before the command itself.  The
            # command_substitution branch adds the single '$()' label.
            for child in node.named_children:
                if child.type in ("command_substitution", "process_substitution"):
                    walk(child, context, kind)
            if name_node is not None:
                args = [
                    _node_text(child)
                    for index, child in enumerate(node.children)
                    if node.field_name_for_child(index) == "argument"
                ]
                calls.append(
                    CallInfo(
                        name=_node_text(name_node).strip(),
                        args=args,
                        raw=_node_text(node),
                        line=node.start_point[0] + 1,
                        context=context,
                        kind=kind,
                        file=parsed.path,
                    )
                )
            return

        for child in node.named_children:
            walk(child, context, kind)

    walk(root, (), "call")
    return calls


# ---------------------------------------------------------------------------
# Analyzer
# ---------------------------------------------------------------------------


class Analyzer:
    def __init__(
        self,
        snapshot: Snapshot,
        trace: Optional[TraceData] = None,
        lsp: Optional[LSPManager] = None,
        max_depth: int = 8,
        max_nodes: int = 250,
        show_builtins: bool = False,
        use_lsp_calls: bool = True,
        executed_only: bool = False,
        show_assignments: bool = True,
        follow_python: bool = True,
    ):
        self.snapshot = snapshot
        self.follow_python = follow_python
        self.trace = trace
        self.lsp = lsp
        self.max_depth = max_depth
        self.max_nodes = max_nodes
        self.show_builtins = show_builtins
        self.use_lsp_calls = use_lsp_calls
        self.executed_only = executed_only
        self.show_assignments = show_assignments
        self.functions: dict[str, FunctionInfo] = dict(snapshot.functions)
        self.parsed_files: dict[str, ParsedFile] = {}
        self.calls_cache: dict[tuple[str, str], list[CallInfo]] = {}
        self.node_count = 0
        self.dynamic_count = 0
        self.unresolved_count = 0
        self.truncated = False
        self.root = Node(kind="command", name=snapshot.command or "command")
        self.value_cache: Optional[dict[str, str]] = None
        self.entry_file: Optional[str] = None
        self.entry_line: Optional[int] = None
        if self.lsp:
            self.lsp.root = self._lsp_root()

    def _lsp_root(self) -> str:
        if self.snapshot.argv:
            name = self.snapshot.argv[0]
            info = self.functions.get(name)
            if info and info.file:
                return os.path.dirname(info.file)
        return self.snapshot.variables.get("ATLAS_LOCAL_ROOT_BASE") or self.snapshot.cwd

    # -- nodes --------------------------------------------------------------

    def new_node(self, kind: str, name: str, **kwargs: Any) -> Node:
        self.node_count += 1
        if self.node_count > self.max_nodes:
            self.truncated = True
        return Node(kind=kind, name=name, **kwargs)

    def _first_leaf_command(self, node: Node) -> Optional[Node]:
        for edge in node.children:
            child = edge.target
            if child.kind in ("external", "builtin", "dynamic", "unresolved"):
                return child
            if child.kind in ("branch", "function", "script"):
                found = self._first_leaf_command(child)
                if found is not None:
                    return found
        return None

    def _positionals_for_name(self, name: str) -> list[str]:
        if not name:
            return []
        if name in ("lcgPkg", "main"):
            return self.snapshot.argv[1:]
        if self.trace:
            positionals = self.trace.positionals_for(name)
            if positionals:
                return positionals
        return []

    def _positionals_for(self, node: Node) -> list[str]:
        if node.kind == "function":
            return self._positionals_for_name(node.name)
        return []

    @staticmethod
    def _has_shell_placeholder(text: str) -> bool:
        return bool(re.search(r"\$\{?[A-Za-z_(]", text))

    def _format_function_args(
        self,
        name: str,
        args: list[str],
        origin_file: Optional[str],
        origin_line: Optional[int],
        caller_positionals: list[str],
        caller_func: str = "",
    ) -> str:
        if self.trace:
            self.trace.last_command_vars = {}
        actual = (
            self.trace.command_for(name, origin_file, origin_line)
            if self.trace
            else None
        )
        if actual is None and self.trace:
            target_base = os.path.basename(name)
            for record in reversed(self.trace.records):
                parts = record.cmd.split(None, 1)
                first = normalize_command_name(parts[0]) if parts else ""
                if os.path.basename(first) != target_base:
                    continue
                if caller_func and record.func and record.func != caller_func:
                    continue
                actual = record.cmd
                break
        candidates: list[str] = []
        if actual:
            try:
                parts = shlex.split(actual)
            except ValueError:
                parts = actual.split()
            if parts and os.path.basename(
                normalize_command_name(parts[0])
            ) == os.path.basename(name):
                candidates = parts[1:]
            else:
                candidates = parts
            # Drop pipelines, lists and redirections that follow the call.
            for index, part in enumerate(candidates):
                if part in ("|", "||", "&&", ";", "&", "|&") or re.match(r"^\d*[<>]", part):
                    candidates = candidates[:index]
                    break
        if not candidates:
            candidates = []
            for arg in args:
                try:
                    parts = shlex.split(arg)
                except ValueError:
                    parts = []
                candidates.append(parts[0] if len(parts) == 1 else arg.strip("\"'"))
        positionals = caller_positionals
        if not positionals and name in ("main", "lcgPkg"):
            positionals = self.snapshot.argv[1:]
        expanded = []
        call_vars = {
            k: v for k, v in (getattr(self.trace, "last_command_vars", None) or {}).items() if v
        }
        for arg in candidates:
            value = self._expand_impl(arg, arrays=True, positionals=positionals, overlay=call_vars)
            if self._has_shell_placeholder(value):
                value = "<dynamic>"
            expanded.append(value)
        return ", ".join(json.dumps(arg, ensure_ascii=False) for arg in expanded)

    def _assign_node(self, call: CallInfo, owner: Node) -> Optional[Node]:
        """A value node for an assignment, placed where it executed."""
        if not (self.trace and self.show_assignments):
            return None
        value = self.trace.value_for(call.name, call.file, call.line, call.end_line)
        if value is None and self.snapshot.shell == "zsh":
            value = self.trace.deferred_value(call.name, owner.name)
        if value is None:
            return None
        if call.kind != "arg" and call.name not in ASSIGNMENT_NAMES and not value.startswith(("/", "/cvmfs/")):
            return None
        value = self.expand(value, positionals=self._positionals_for(owner))
        if self._has_shell_placeholder(value):
            return None
        return self.new_node("assign", call.name, detail=value, file=call.file, line=call.line, executed=True)

    def _attach_args(self, node: Node, arg_nodes: list[Node]) -> None:
        if not arg_nodes:
            return
        branch = self.new_node("branch", "arguments", executed=True)
        for leaf in arg_nodes:
            branch.add(leaf, "assign")
        node.add(branch, "branch")

    def _executed_for(
        self,
        kind: str,
        name: str,
        file: Optional[str],
        line: Optional[int],
        occurrence: int = 0,
        args: Optional[list[str]] = None,
    ) -> Optional[bool]:
        if not self.trace:
            return None
        if kind == "function":
            return self.trace.is_executed_func(name)
        if kind == "script":
            return self.trace.has_file(file)
        if kind in ("external", "builtin", "alias", "dynamic", "unresolved"):
            result = self.trace.has_call_at(file, line)
            if result and occurrence:
                # A later alternative on the same source line (`a || b`,
                # `a; b`, a one-line `case`): the line ran, but this
                # occurrence only if the trace saw it (see
                # _alternative_ran).  Name-matched records are positive
                # evidence, so the answer also holds for zsh.
                if not self._alternative_ran(name, file, line, occurrence, args or []):
                    return False
            if result is False and self.snapshot.shell == "zsh":
                # Zsh TRAPDEBUG records the call site, not the executed line,
                # so line matching is unreliable there. Keep the static node
                # instead of incorrectly pruning it.  (A False from
                # _alternative_ran is name-matched evidence and stands.)
                return None
            return result
        return None

    def _alternative_ran(
        self,
        name: str,
        file: Optional[str],
        line: Optional[int],
        occurrence: int,
        args: list[str],
    ) -> bool:
        """Did occurrence #`occurrence` of `name` at file:line run?

        The first occurrence keeps the line-based answer; later ones share
        the line with it, so they are confirmed by the records of this very
        command at the line.  Bash traces each list element, so `occurrence
        < records` is exact.  Zsh records `a || b` and pipelines as one
        whole-line command, so a record can also confirm an occurrence
        through its argument words; without distinguishing words a surplus
        occurrence did not run.
        """
        records = self.trace.records_for_command(file, line, name)
        if not records:
            # No record names this command here (wrapper word, dynamic name):
            # the line-based answer is all the trace can say.
            return True
        if occurrence < len(records):
            return True
        words = self._alternative_words(args, file, line)
        if words:
            return any(
                all(any(form in record.cmd for form in forms) for forms in words)
                for record in records
            )
        return False

    def _alternative_words(
        self, args: list[str], file: Optional[str], line: Optional[int]
    ) -> list[set[str]]:
        """Argument words of a command occurrence, as written and expanded.

        A word matches a traced command when either form appears in it:
        bash records commands expanded, zsh records them as typed.
        """
        call_vars = self.trace.vars_at(file, line) if self.trace else {}
        words: list[set[str]] = []
        for arg in args:
            text = arg.strip()
            if not text or text.startswith("$("):
                continue
            for quote in ('"', "'"):
                if len(text) >= 2 and text.startswith(quote) and text.endswith(quote):
                    text = text[1:-1]
                    break
            if not text:
                continue
            forms = {text}
            if "$" in text:
                expanded = self._expand_impl(text, arrays=True, overlay=call_vars or None)
                if expanded and "$" not in expanded and expanded != text:
                    forms.add(expanded)
            words.append(forms)
        return words

    # -- environment --------------------------------------------------------

    def _values(self) -> dict[str, str]:
        if self.value_cache is None:
            values = dict(self.snapshot.variables)
            if self.trace:
                values.update(self.trace.values_map())
            args = self.snapshot.argv[1:]
            if (
                self.snapshot.argv
                and self.snapshot.argv[0] == "lcgPkg"
                and args
                and all(not arg.startswith("-") for arg in args)
                and "tags" not in values
            ):
                parts: list[str] = []
                for arg in args:
                    parts.extend(arg.split(","))
                values["tags"] = "( " + " ".join(parts) + " )"
                if len(parts) == 1:
                    values["i"] = parts[0]
            self.value_cache = values
        return self.value_cache

    def _expand_impl(
        self,
        text: str,
        arrays: bool,
        positionals: Optional[list[str]] = None,
        overlay: Optional[dict[str, str]] = None,
    ) -> str:
        if not text:
            return text
        values = self._values()
        if overlay:
            values = {**values, **overlay}
        def default_repl(match: re.Match[str]) -> str:
            name, default = match.group(1), match.group(2)
            value = values.get(name)
            return value if value else default

        text = re.sub(r"\$\{([A-Za-z_][A-Za-z0-9_]*):-([^}]*)\}", default_repl, text)
        text = re.sub(r"\$\{([A-Za-z_][A-Za-z0-9_]*)-([^}]*)\}", default_repl, text)

        if arrays:
            def array_repl(match: re.Match[str]) -> str:
                name = match.group(1)
                value = values.get(name)
                if value is None:
                    return match.group(0)
                return value.strip().strip("()").strip()

            text = re.sub(
                r"\$\{([A-Za-z_][A-Za-z0-9_]*)\[@\]\}",
                array_repl,
                text,
            )

        def value_repl(match: re.Match[str]) -> str:
            name = match.group(1) or match.group(2)
            value = values.get(name)
            if value is None:
                return match.group(0)
            if value == "" and name in ("ext_path_atlas", "lcg_release"):
                return '""'
            return value

        text = re.sub(
            r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)",
            value_repl,
            text,
        )
        if positionals:
            def positional_repl(match: re.Match[str]) -> str:
                index = int(match.group(1) or match.group(3))
                if index <= len(positionals):
                    return positionals[index - 1]
                default = match.group(2)
                if default is not None:
                    return default
                return match.group(0)

            text = re.sub(r"\$\{([1-9])(?::?-([^}]*))?\}|\$([1-9])", positional_repl, text)
            text = text.replace("$@", " ".join(positionals)).replace("$*", " ".join(positionals))
        return os.path.expanduser(text)

    def expand(self, text: str, positionals: Optional[list[str]] = None) -> str:
        return self._expand_impl(text, arrays=True, positionals=positionals)

    def expand_scalar(self, text: str) -> str:
        return self._expand_impl(text, arrays=False)

    def parse_file(self, path: str) -> Optional[ParsedFile]:
        path = os.path.abspath(path)
        if path in self.parsed_files:
            return self.parsed_files[path]
        if not os.path.isfile(path):
            return None
        shell = detect_shell(path, self.snapshot.shell)
        text = polyglot_shell_header(path) or read_text(Path(path))
        parsed = parse_source(text, shell, path)
        if parsed is None:
            return None
        self.parsed_files[path] = parsed
        for name, info in parsed.functions.items():
            existing = self.functions.get(name)
            if existing is None or existing.file in (None, path):
                self.functions[name] = info
        if self.trace:
            self.trace.reindex(self.functions)
        return parsed

    # -- call collection ----------------------------------------------------

    def calls_for_function(self, info: FunctionInfo) -> list[CallInfo]:
        key = (info.name, info.file or "")
        if key in self.calls_cache:
            return self.calls_cache[key]
        parsed: Optional[ParsedFile] = None
        node = info.node
        if info.file:
            parsed = self.parse_file(info.file)
            if parsed is not None:
                found = parsed.functions.get(info.name)
                if found is not None:
                    info = found
                    node = found.node
                    if info.line is None:
                        info.line = found.line
        if node is None and info.body:
            wrapped = info.body
            if "function_definition" not in wrapped:
                wrapped = f"shflow_fn() {{\n{info.body}\n}}\n"
            parsed = parse_source(wrapped, info.shell, info.file or "<snapshot>")
            if parsed is not None:
                found = parsed.functions.get(info.name)
                if found is None and parsed.functions:
                    found = next(iter(parsed.functions.values()))
                if found is not None:
                    node = found.node
        if node is None:
            self.calls_cache[key] = []
            return []
        body = node.child_by_field_name("body") or node
        calls = extract_calls(parsed or ParsedFile("<memory>", info.shell, "", None), body)
        self.calls_cache[key] = calls
        return calls

    def calls_for_script(self, parsed: ParsedFile) -> list[CallInfo]:
        return extract_calls(parsed, parsed.tree.root_node)

    # -- resolution ---------------------------------------------------------

    def analyze(self) -> Node:
        if not self.snapshot.argv:
            self.root.add(
                self.new_node("unresolved", "empty command", detail="no argv captured"),
                "error",
            )
            return self.root
        name = self.snapshot.argv[0]
        args = self.snapshot.argv[1:]
        # Start the LSP and use it for the entry file. This gives us an
        # independent symbol table and proves the LSP path is live.
        if self.lsp:
            entry = self.snapshot.functions.get(name)
            entry_file = entry.file if entry else self.snapshot.command_path
            if entry_file:
                symbols = self.lsp.symbols(entry_file)
                if symbols and entry and entry.line is None:
                    for symbol in symbols:
                        if symbol.name == name:
                            entry.line = symbol.line
                            break
            if entry and entry.file == entry_file:
                self.entry_file = entry_file
                self.entry_line = entry.line
        resolved = self.resolve_command(name, args, depth=0, stack=[], context=())
        if resolved is not None:
            self.root.add(resolved)
        if self.snapshot.rc not in (None, 0):
            lines = [line.strip() for line in self.snapshot.command_tail.splitlines() if line.strip()]
            detail = " | ".join(lines[-2:])[:240]
            self.root.add(
                self.new_node(
                    "result",
                    f"exit status {self.snapshot.rc}",
                    detail=detail,
                    executed=True,
                ),
                "result",
            )
        return self.root

    def resolve_command(
        self,
        name_raw: str,
        args: list[str],
        depth: int,
        stack: list[tuple[str, str]],
        context: tuple[str, ...],
        origin_file: Optional[str] = None,
        origin_line: Optional[int] = None,
        occurrence: int = 0,
    ) -> Optional[Node]:
        name = normalize_command_name(name_raw)
        if not name or name in CONTROL_WORDS:
            return None

        if name in ("[", "[[", "test") and not self.show_builtins:
            return None

        # Wrapper commands: resolve the wrapped command instead of the wrapper.
        if name in ("env", "command", "builtin", "exec", "nohup", "sudo", "time"):
            index = 0
            while index < len(args):
                candidate = args[index]
                if candidate.startswith("-"):
                    if candidate in ("-u", "--unset", "-C", "--chdir"):
                        index += 2
                    else:
                        index += 1
                    continue
                if "=" in candidate and not candidate.startswith("="):
                    index += 1
                    continue
                return self.resolve_command(
                    candidate,
                    args[index + 1 :],
                    depth,
                    stack,
                    context,
                    origin_file,
                    origin_line,
                    occurrence,
                )
            return self.new_node("external", name, args=" ".join(args))

        eff_file = origin_file or self._current_file(stack)
        eff_line = origin_line or self._current_line(stack)
        call_vars = self.trace.vars_at(eff_file, eff_line) if self.trace else {}
        expanded = self._expand_impl(name, arrays=True, overlay=call_vars or None)
        if len(expanded) >= 2 and expanded[0] == expanded[-1] and expanded[0] in ("'", '"'):
            expanded = expanded[1:-1]
        original_name = normalize_command_name(name_raw)
        actual_command = self.trace.command_at(eff_file, eff_line) if self.trace else None

        if "$" in expanded and self.trace:
            dynamic = self.trace.dynamic_call(name_raw, eff_file, eff_line)
            if dynamic is None:
                hint_tokens = list(args) + [
                    self._expand_impl(arg, arrays=True, overlay=call_vars or None)
                    for arg in args
                ]
                matched = self.trace.command_matching(eff_file, hint_tokens)
                if matched:
                    candidate = normalize_command_name(matched.split()[0])
                    if candidate and "$" not in candidate:
                        dynamic = candidate
            if dynamic:
                expanded = dynamic
                name = dynamic
        raw_expanded = expanded
        expanded_split = False
        if "$" not in expanded and original_name != expanded:
            if any(ch.isspace() for ch in expanded) and not os.path.exists(expanded):
                try:
                    expanded_parts = shlex.split(expanded)
                except ValueError:
                    expanded_parts = expanded.split()
                if expanded_parts:
                    expanded = expanded_parts[0]
                    args = expanded_parts[1:] + list(args)
                    expanded_split = True
            name = normalize_command_name(expanded)
        source_expr = (
            self._expand_impl(name_raw.strip(), arrays=False, overlay=call_vars or None)
            if original_name != name
            else ""
        )
        if expanded_split and source_expr == raw_expanded:
            source_expr = ""

        if name in ("source", "."):
            if args:
                target = self.expand(args[0].strip('"'))
                node = self.resolve_source(
                    target,
                    depth,
                    stack,
                    context,
                    name,
                    origin_file or self._current_file(stack),
                    origin_line or self._current_line(stack),
                )
                if node is not None:
                    node.source_expr = source_expr
                return node
            return self.new_node("dynamic", f"{name} <dynamic>", source_expr=source_expr)

        if name in self.snapshot.aliases:
            value = self.snapshot.aliases[name]
            executed = self._executed_for("alias", name, origin_file, origin_line, occurrence, args)
            if self.executed_only and executed is False:
                return None
            node = self.new_node("alias", name, detail=value, source_expr=source_expr, executed=executed)
            self._expand_alias(node, name, value, args, depth, stack)
            return node

        if name in self.functions:
            caller_pos = (
                self._positionals_for_name(stack[-1][0])
                if stack
                else (self.snapshot.argv[1:] if name in ("main", "lcgPkg") else [])
            )
            node = self.resolve_function(
                name,
                depth,
                stack,
                context,
                origin_file,
                origin_line,
                call_args=args,
                caller_positionals=caller_pos,
                caller_func=stack[-1][0] if stack else "",
            )
            if node is not None:
                node.source_expr = source_expr
            return node

        if name in self.snapshot.builtins:
            if name in HIDDEN_BUILTINS and not self.show_builtins:
                return None
            executed = self._executed_for("builtin", name, origin_file, origin_line, occurrence, args)
            if self.executed_only and executed is False:
                return None
            return self.new_node(
                "builtin",
                name,
                args=self._actual_args(name, args, origin_file, origin_line),
                source_expr=source_expr,
                file=origin_file,
                line=origin_line,
                executed=executed,
            )

        if "$" in expanded or "`" in expanded or expanded.startswith("$("):
            self.dynamic_count += 1
            executed = self._executed_for("dynamic", name_raw, origin_file, origin_line, occurrence, args)
            if self.executed_only and executed is False:
                return None
            node = self.new_node(
                "dynamic",
                name_raw,
                detail=actual_command or (expanded if expanded != name_raw else "runtime value"),
                source_expr=name_raw,
                file=origin_file,
                line=origin_line,
                executed=executed,
            )
            return node

        path = self.snapshot.find_command(expanded)
        if path:
            if is_probably_shell_script(path) and os.path.basename(path) not in {
                "python",
                "python2",
                "python3",
                "perl",
                "ruby",
                "node",
                "java",
            }:
                node = self.resolve_script(path, depth, stack, context)
                if node is not None:
                    node.source_expr = source_expr
                return node
            executed = self._executed_for("external", expanded, origin_file, origin_line, occurrence, args)
            if self.executed_only and executed is False:
                return None
            if not self.follow_python:
                pass
            elif self.python_interpreter(path):
                actual_args = self._actual_args(name, args, origin_file, origin_line)
                node = self.resolve_python_command(
                    expanded, args, actual_args, depth, stack, origin_file, origin_line, executed
                )
                if node is not None:
                    # `python -c` stays a single node at the call site, shown
                    # with its raw source expression.  `python script.py` and
                    # `-m` come back as the interpreter call with the script
                    # as its child: the call node already shows the expanded
                    # command at the call site, so the raw form is not needed.
                    if node.kind != "external":
                        node.source_expr = source_expr
                    return node
            elif is_python_script(path):
                actual_args = self._actual_args(name, args, origin_file, origin_line)
                node = self.resolve_python_file(
                    path, actual_args, depth, stack, origin_file, origin_line, executed
                )
                if node is not None:
                    node.source_expr = source_expr
                    return node
            return self.new_node(
                "external",
                expanded,
                args=self._actual_args(name, args, origin_file, origin_line),
                detail=os.path.basename(path) if path else "",
                source_expr=source_expr,
                file=origin_file,
                line=origin_line,
                executed=executed,
            )

        executed = self._executed_for("unresolved", expanded, origin_file, origin_line, occurrence, args)
        if executed is False:
            return None
        if self.executed_only and executed is None:
            return None
        self.unresolved_count += 1
        return self.new_node(
            "unresolved",
            expanded,
            detail="command not found",
            source_expr=source_expr,
            file=origin_file,
            line=origin_line,
            executed=executed,
        )

    # -- Python support -----------------------------------------------------

    PY_PROCESS_CALLS = {
        "subprocess.run", "subprocess.call", "subprocess.check_call",
        "subprocess.check_output", "subprocess.Popen", "subprocess.getoutput",
        "subprocess.getstatusoutput", "os.system", "os.popen",
        "os.execv", "os.execvp", "os.execl", "os.execlp", "os.execve",
        "os.execvpe", "os.spawnv", "os.spawnvp", "os.spawnl", "os.spawnlp",
        "commands.getstatusoutput", "commands.getoutput",
    }
    PY_SHELL_META = re.compile(r"[|&;<>`$()]")

    def _py_trace_lines(self) -> Optional[dict[str, list[int]]]:
        if "_py_trace" not in self.__dict__:
            data: Optional[dict[str, list[int]]] = None
            log = Path(self.snapshot.dir) / "pytrace.log" if self.trace else None
            if log is not None and log.is_file():
                data = {}
                for row in read_text(log).splitlines():
                    name, _, line = row.rpartition("\t")
                    if name and line.isdigit():
                        data.setdefault(name, []).append(int(line))
                for lines in data.values():
                    lines.sort()
            self._py_trace = data
        return self._py_trace

    def _py_trace_sequence(self) -> Optional[list[tuple[str, int]]]:
        """pytrace entries in first-execution order, or None for old logs.

        shflow_pytrace.py used to dump a sorted set of (file, line) pairs,
        which carries no execution order.  Newer logs start each dump with a
        "# order: execution" marker; only those support order-based lookups.
        """
        if "_py_trace_seq" not in self.__dict__:
            seq: Optional[list[tuple[str, int]]] = None
            log = Path(self.snapshot.dir) / "pytrace.log" if self.trace else None
            if log is not None and log.is_file():
                ordered = False
                seq = []
                for row in read_text(log).splitlines():
                    if row.strip() == "# order: execution":
                        ordered = True
                        continue
                    name, _, line = row.rpartition("\t")
                    if name and line.isdigit():
                        seq.append((name, int(line)))
                if not ordered:
                    seq = None
            self._py_trace_seq = seq
        return self._py_trace_seq

    def _py_trace_run_target(self, caller_file: str, caller_line: int) -> Optional[str]:
        """The file a dynamic call at caller_file:caller_line executed.

        The line trace records (file, line) pairs in first-execution order, so
        the first entry after the call site in a different file is the file the
        call started running (the standard-library frames in between, such as
        runpy's own, are not traced).
        """
        seq = self._py_trace_sequence()
        if not seq:
            return None
        caller = os.path.abspath(caller_file)
        start = None
        for index, (name, line) in enumerate(seq):
            if os.path.abspath(name) == caller and line == caller_line:
                start = index
                break
        if start is None:
            return None
        for name, _line in seq[start + 1:]:
            path = os.path.abspath(name)
            if path == caller:
                continue
            if os.path.basename(path) in ("shflow_pytrace.py", "shflow_gaudiinject.py"):
                # shflow's own wrappers (a double wrap would trace them); never
                # attach them as a workflow target.
                continue
            return path if os.path.isfile(path) else None
        return None

    def _py_executed(self, path: str, first: int, last: int) -> Optional[bool]:
        """Whether any line in [first, last] ran, per the Python line trace."""
        import bisect

        data = self._py_trace_lines()
        if data is None or path not in data:
            return None
        lines = data[path]
        index = bisect.bisect_left(lines, first)
        return index < len(lines) and lines[index] <= last

    def _python_not_traced(self, path: str, executed: Optional[bool] = None) -> bool:
        """True when --trace is on, the script ran, but no Python lines were recorded."""
        return (
            self.trace is not None
            and executed is not False
            and self._py_executed(path, 1, 1 << 30) is None
        )

    @staticmethod
    def _py_span(nodes: list[Any]) -> tuple[int, int]:
        return nodes[0].lineno, max(getattr(n, "end_lineno", None) or n.lineno for n in nodes)

    def _py_search_dirs(self, base: str) -> list[str]:
        dirs = [base, self.snapshot.cwd]
        dirs += [p for p in self.snapshot.variables.get("PYTHONPATH", "").split(":") if p]
        # a script in <prefix>/bin (venv, install area) imports from <prefix>/lib/python*/site-packages
        parent = os.path.dirname(os.path.abspath(base))
        if os.path.basename(base) == "bin":
            for pattern in ("lib/python*/site-packages", "lib64/python*/site-packages"):
                dirs += sorted(glob.glob(os.path.join(parent, pattern)))
        return dirs

    def _py_find_module(self, dotted: str, base: str, level: int = 0) -> Optional[str]:
        parts = [p for p in dotted.split(".") if p]
        if level:
            dirs = [base]
            for _ in range(level - 1):
                dirs = [os.path.dirname(dirs[0])]
        else:
            dirs = self._py_search_dirs(base)
        for directory in dirs:
            rel = os.path.join(directory, *parts) if parts else directory
            for candidate in (rel + ".py", os.path.join(rel, "__init__.py")):
                if os.path.isfile(candidate):
                    return os.path.abspath(candidate)
        return None

    def py_module(self, path: str) -> Optional[dict[str, Any]]:
        import ast

        path = os.path.abspath(path)
        cache = self.__dict__.setdefault("_py_modules", {})
        if path in cache:
            return cache[path]
        cache[path] = None
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as handle:
                tree = ast.parse(handle.read(), filename=path)
        except (OSError, SyntaxError, ValueError):
            return None
        return self._py_index(tree, path)

    def _py_index(self, tree: Any, path: str) -> dict[str, Any]:
        import ast

        base = os.path.dirname(path)
        module: dict[str, Any] = {
            "path": path, "tree": tree, "funcs": {}, "classes": {}, "imports": {},
        }
        self.__dict__.setdefault("_py_modules", {})[path] = module
        for stmt in tree.body:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                module["funcs"][stmt.name] = (stmt, "")
            elif isinstance(stmt, ast.ClassDef):
                methods = {}
                for sub in stmt.body:
                    if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        methods[sub.name] = (sub, stmt.name)
                module["classes"][stmt.name] = methods
        self._py_collect_imports(tree.body, module)
        return module

    def _py_collect_imports(self, stmts: list[Any], module: dict[str, Any]) -> None:
        """Register imports found in `stmts` (not entering function/class bodies)."""
        import ast

        base = os.path.dirname(module["path"])
        imports = module["imports"]
        for node in stmts:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    found = self._py_find_module(alias.name, base)
                    if found:
                        key = alias.asname or alias.name.split(".")[0]
                        target = found
                        if not alias.asname and "." in alias.name:
                            target = self._py_find_module(alias.name.split(".")[0], base) or found
                        imports[key] = (target, None)
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                found = self._py_find_module(mod, base, node.level)
                for alias in node.names:
                    key = alias.asname or alias.name
                    sub = self._py_find_module(
                        (mod + "." if mod else "") + alias.name, base, node.level
                    )
                    if sub:
                        imports[key] = (sub, None)
                    elif found:
                        imports[key] = (found, alias.name)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            else:
                for field_name in ("body", "orelse", "finalbody"):
                    self._py_collect_imports(getattr(node, field_name, None) or [], module)
                for handler in getattr(node, "handlers", None) or []:
                    self._py_collect_imports(handler.body, module)

    @staticmethod
    def _py_scope(module: dict[str, Any]) -> dict[str, Any]:
        """Copy of a module record with its own import/variable scope."""
        scoped = dict(module)
        scoped["imports"] = dict(module["imports"])
        scoped["vars"] = dict(module.get("vars", {}))
        return scoped

    def _py_class_of(self, func: Any, module: dict[str, Any]):
        """(module, class name) if `func` names a known class, else None."""
        dotted = self._py_dotted(func)
        parts = dotted.split(".") if dotted else []
        if len(parts) == 1:
            if parts[0] in module["classes"]:
                return module, parts[0]
            imp = module["imports"].get(parts[0])
            if imp and imp[1]:
                other = self.py_module(imp[0])
                if other and imp[1] in other["classes"]:
                    return other, imp[1]
        elif len(parts) == 2:
            imp = module["imports"].get(parts[0])
            if imp and imp[1] is None:
                other = self.py_module(imp[0])
                if other and parts[1] in other["classes"]:
                    return other, parts[1]
        return None

    @staticmethod
    def _py_dotted(node: Any) -> str:
        import ast

        parts: list[str] = []
        while isinstance(node, ast.Attribute):
            parts.append(node.attr)
            node = node.value
        if isinstance(node, ast.Name):
            parts.append(node.id)
            return ".".join(reversed(parts))
        return ""

    @staticmethod
    def _py_unparse(node: Any, limit: int = 100) -> str:
        import ast

        try:
            return truncate(ast.unparse(node).replace("\n", " "), limit)
        except Exception:
            return "<expr>"

    def python_interpreter(self, name: str) -> bool:
        return re.fullmatch(r"python(\d+(\.\d+)*)?", os.path.basename(name)) is not None

    def resolve_python_command(
        self,
        name: str,
        args: list[str],
        interp_args: str,
        depth: int,
        stack: list[tuple[str, str]],
        origin_file: Optional[str],
        origin_line: Optional[int],
        executed: Optional[bool],
    ) -> Optional[Node]:
        """Expand `python script.py ...`, `python -m mod`, `python -c code`."""
        import ast

        try:
            tokens = shlex.split(interp_args)
        except ValueError:
            tokens = interp_args.split()
        call_vars = self.trace.vars_at(origin_file, origin_line) if self.trace else {}
        tokens = [
            self._expand_impl(t, arrays=True, overlay=call_vars or None) if "$" in t else t
            for t in tokens
        ]
        # The trace wrapper runs scripts through shflow_pytrace.py (and,
        # with --gaudi-auditors, shflow_gaudiinject.py); look past both.
        tokens = [
            t for t in tokens
            if os.path.basename(t) not in ("shflow_pytrace.py", "shflow_gaudiinject.py")
        ]
        index = 0
        target: Optional[str] = None
        mode = ""
        while index < len(tokens):
            tok = tokens[index]
            if tok == "-c" and index + 1 < len(tokens):
                mode, target = "c", tokens[index + 1]
                break
            if tok == "-m" and index + 1 < len(tokens):
                mode, target = "m", tokens[index + 1]
                break
            if tok in ("-W", "-X", "-Q"):
                index += 2
                continue
            if tok.startswith("-") and tok != "-":
                index += 1
                continue
            mode, target = "f", tok
            break
        if target is None:
            return None
        # In every mode `index` now points at the target itself (mode "f") or
        # at the option introducing it ("-c", "-m"), so the argument text is
        # what follows the target; the script's own path is its node location,
        # not part of its arguments.
        rest = " ".join(tokens[index + 1 :])
        if mode == "c":
            try:
                tree = ast.parse(target)
            except SyntaxError:
                return None
            node = self.new_node(
                "script", "python -c", detail="python inline", args=truncate(target, 120),
                file=origin_file, line=origin_line, executed=executed,
            )
            module = self._py_index(tree, os.path.join(self.snapshot.cwd, "<string>"))
            self._py_populate(node, module, depth, stack)
            return node
        if mode == "m":
            path = self._py_find_module(target, self.snapshot.cwd)
            if path and path.endswith("__init__.py"):
                main = os.path.join(os.path.dirname(path), "__main__.py")
                path = main if os.path.isfile(main) else path
        else:
            path = target if os.path.isabs(target) else os.path.join(self.snapshot.cwd, target)
            if not os.path.isfile(path):
                path = self.snapshot.find_command(target) if "/" not in target else None
        if not path or not os.path.isfile(path):
            return None
        child = self.resolve_python_file(
            path, rest, depth + 1, stack, origin_file, origin_line, executed, via=name
        )
        if child is None:
            return None
        # The interpreter call and the script it runs belong to two source
        # files (the caller's line vs. the script's line 1): show the command
        # as its own node at the call site, with the script under it.
        node = self.new_node(
            "external",
            name,
            args=" ".join(tokens),
            file=origin_file,
            line=origin_line,
            executed=executed,
        )
        node.add(child, "call")
        return node

    def resolve_python_file(
        self,
        path: str,
        arg_text: str,
        depth: int,
        stack: list[tuple[str, str]],
        origin_file: Optional[str] = None,
        origin_line: Optional[int] = None,
        executed: Optional[bool] = None,
        via: str = "python",
    ) -> Optional[Node]:
        path = os.path.abspath(path)
        node = self.new_node(
            "script", os.path.basename(path), detail="python", args=arg_text,
            file=path, line=1, executed=executed,
        )
        if self._python_not_traced(path, executed):
            node.detail = "python, static only, all branches shown (Python not traced)"
        key = ("<pyscript>", path)
        if depth >= self.max_depth:
            node.truncated = True
            self.truncated = True
            return node
        if key in stack:
            node.detail = "recursion"
            return node
        module = self.py_module(path)
        if module is None:
            node.detail = "python parse failed"
            return node
        if not any(k[0] == "<pyscript>" for k in stack):
            self._py_expanded = set()
        self._py_populate(node, module, depth, stack + [key])
        return node

    def _py_populate(
        self, node: Node, module: dict[str, Any], depth: int, stack: list[tuple[str, str]]
    ) -> None:
        scoped = self._py_scope(module)
        for child in self._py_block(module["tree"].body, scoped, "", depth + 1, stack):
            node.add(child)

    def _py_block(
        self,
        stmts: list[Any],
        module: dict[str, Any],
        cls: str,
        depth: int,
        stack: list[tuple[str, str]],
    ) -> list[Node]:
        import ast

        out: list[Node] = []
        for position, stmt in enumerate(stmts):
            if isinstance(stmt, (ast.Import, ast.ImportFrom)):
                self._py_collect_imports([stmt], module)
                continue
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            if isinstance(stmt, ast.If):
                out.extend(self._py_calls(stmt.test, module, cls, depth, stack))
                label = "if " + self._py_unparse(stmt.test)
                current: Any = stmt
                shown = False
                while True:
                    shown |= self._py_branch(out, label, current.body, module, cls, depth, stack, current.lineno)
                    orelse = current.orelse
                    if len(orelse) == 1 and isinstance(orelse[0], ast.If):
                        current = orelse[0]
                        out.extend(self._py_calls(current.test, module, cls, depth, stack))
                        label = "elif " + self._py_unparse(current.test)
                        continue
                    if orelse:
                        shown |= self._py_branch(out, "else", orelse, module, cls, depth, stack)
                    break
                rest = stmts[position + 1 :]
                if shown and not stmt.orelse and rest and self._py_terminates(stmt.body):
                    # Code after an `if` that always returns only runs when the
                    # condition is false.
                    self._py_branch(out, "else", rest, module, cls, depth, stack)
                    break
            elif isinstance(stmt, (ast.For, ast.AsyncFor)):
                out.extend(self._py_calls(stmt.iter, module, cls, depth, stack))
                label = f"for {self._py_unparse(stmt.target, 40)} in {self._py_unparse(stmt.iter, 60)}"
                self._py_branch(out, label, stmt.body, module, cls, depth, stack, stmt.lineno)
                if stmt.orelse:
                    self._py_branch(out, "else", stmt.orelse, module, cls, depth, stack)
            elif isinstance(stmt, ast.While):
                out.extend(self._py_calls(stmt.test, module, cls, depth, stack))
                self._py_branch(out, "while " + self._py_unparse(stmt.test), stmt.body, module, cls, depth, stack, stmt.lineno)
            elif isinstance(stmt, (ast.With, ast.AsyncWith)):
                items = ", ".join(self._py_unparse(i.context_expr, 50) for i in stmt.items)
                for item in stmt.items:
                    out.extend(self._py_calls(item.context_expr, module, cls, depth, stack))
                inner = self._py_block(stmt.body, module, cls, depth, stack)
                out.extend(inner)
            elif isinstance(stmt, ast.Try) or stmt.__class__.__name__ == "TryStar":
                self._py_branch(out, "try", stmt.body, module, cls, depth, stack, stmt.lineno)
                for handler in stmt.handlers:
                    label = "except" + (" " + self._py_unparse(handler.type, 50) if handler.type else "")
                    self._py_branch(out, label, handler.body, module, cls, depth, stack, handler.lineno)
                if stmt.orelse:
                    self._py_branch(out, "else", stmt.orelse, module, cls, depth, stack)
                if stmt.finalbody:
                    self._py_branch(out, "finally", stmt.finalbody, module, cls, depth, stack)
            elif stmt.__class__.__name__ == "Match":
                out.extend(self._py_calls(stmt.subject, module, cls, depth, stack))
                for case in stmt.cases:
                    self._py_branch(out, "case " + self._py_unparse(case.pattern, 60), case.body, module, cls, depth, stack, case.pattern.lineno)
            else:
                out.extend(self._py_calls(stmt, module, cls, depth, stack))
                if isinstance(stmt, ast.Assign) and isinstance(stmt.value, ast.Call):
                    klass = self._py_class_of(stmt.value.func, module) or self._py_return_class(
                        stmt.value.func, module, cls
                    )
                    for target in stmt.targets:
                        name = self._py_dotted(target)
                        if name and klass:
                            module["vars"][name] = klass
                        elif name:
                            module["vars"].pop(name, None)
        # Collapse repeated calls to a function already shown in this block.
        unique: list[Node] = []
        shown: set[tuple[Any, ...]] = set()
        for node in out:
            ident = (node.kind, node.name.split("(")[0], node.file, node.line)
            if node.kind == "function":
                if node.detail.endswith("expanded above") and ident in shown:
                    continue
                shown.add(ident)
            unique.append(node)
        return unique

    @staticmethod
    def _py_terminates(body: list[Any]) -> bool:
        import ast

        last = body[-1] if body else None
        if isinstance(last, (ast.Return, ast.Raise)):
            return True
        if isinstance(last, ast.Expr) and isinstance(last.value, ast.Call):
            return Analyzer._py_dotted(last.value.func) in ("sys.exit", "exit", "quit", "os._exit")
        return False

    def _py_branch(self, out, label, body, module, cls, depth, stack, line=None) -> bool:
        executed = self._py_executed(module["path"], *self._py_span(body))
        if executed is False and self.executed_only:
            return False
        children = self._py_block(body, self._py_scope(module), cls, depth, stack)
        if not children:
            return False
        branch = self.new_node("branch", label, executed=executed)
        if not module["path"].endswith("<string>"):
            branch.file = module["path"]
            # `else`/`finally` have no AST position of their own, so fall back
            # to the first statement of their body.
            branch.line = line or body[0].lineno
        for child in children:
            branch.add(child)
        out.append(branch)
        return True

    def _py_calls(self, root: Any, module, cls, depth, stack) -> list[Node]:
        import ast

        found: list[Any] = []

        def visit(node: Any) -> None:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)):
                return
            for child in ast.iter_child_nodes(node):
                visit(child)
            if isinstance(node, ast.Call):
                found.append(node)

        visit(root)
        nodes: list[Node] = []
        for call in found:
            end = getattr(call, "end_lineno", None) or call.lineno
            executed = self._py_executed(module["path"], call.lineno, end)
            if executed is False and self.executed_only:
                continue
            resolved = self._py_resolve_call(call, module, cls, depth, stack, executed)
            if resolved is not None:
                if executed is not None:
                    resolved.executed = executed
                nodes.append(resolved)
        return nodes

    def _py_lookup(self, dotted: str, module: dict[str, Any], cls: str):
        """Return (module, FunctionDef, class_name) for a local call, else None."""
        parts = dotted.split(".")
        if len(parts) == 1:
            if parts[0] in module["funcs"]:
                return module, *module["funcs"][parts[0]]
            if parts[0] in module["classes"]:
                init = module["classes"][parts[0]].get("__init__")
                return (module, *init) if init else None
            imp = module["imports"].get(parts[0])
            if imp and imp[1]:
                other = self.py_module(imp[0])
                if other:
                    if imp[1] in other["funcs"]:
                        return other, *other["funcs"][imp[1]]
                    if imp[1] in other["classes"] and "__init__" in other["classes"][imp[1]]:
                        return other, *other["classes"][imp[1]]["__init__"]
            return None
        head, tail = parts[0], parts[-1]
        typed = module.get("vars", {}).get(".".join(parts[:-1]))
        if typed:
            method = typed[0]["classes"].get(typed[1], {}).get(tail)
            if method:
                return (typed[0], *method)
        if head in ("self", "cls") and cls and len(parts) == 2:
            method = module["classes"].get(cls, {}).get(tail)
            return (module, *method) if method else None
        if head in module["classes"] and len(parts) == 2:
            method = module["classes"][head].get(tail)
            return (module, *method) if method else None
        imp = module["imports"].get(head)
        if imp and len(parts) >= 2:
            other = self.py_module(imp[0])
            if other and imp[1] is None:
                if len(parts) == 2 and tail in other["funcs"]:
                    return other, *other["funcs"][tail]
                if len(parts) == 3 and tail in other["classes"].get(parts[1], {}):
                    return other, *other["classes"][parts[1]][tail]
            elif other and imp[1] and imp[1] in other["classes"] and len(parts) == 2:
                method = other["classes"][imp[1]].get(tail)
                if method:
                    return other, *method
        return None

    PY_NOISE_ROOTS = frozenset({
        "os", "sys", "re", "logging", "json", "time", "math", "shlex", "subprocess",
        "itertools", "functools", "collections", "copy", "pprint", "traceback",
    })
    PY_NOISE_METHODS = frozenset({
        "info", "debug", "warning", "error", "critical", "append", "extend", "insert",
        "get", "items", "keys", "values", "join", "format", "startswith", "endswith",
        "split", "rsplit", "strip", "lstrip", "rstrip", "replace", "update", "add",
        "pop", "remove", "setdefault", "copy", "sort", "lower", "upper", "write",
        "flush", "read", "close", "index", "count", "encode", "decode", "isFailure",
        "isSuccess", "getFullName", "name",
    })

    # Standard-library calls that change process state or output ordering are
    # shown even though their module is otherwise filtered as noise.
    PY_EFFECT_CALLS = frozenset({
        "sys.stdout.flush", "sys.stderr.flush", "sys.exit", "os._exit", "os.system",
        "os.putenv", "os.unsetenv", "os.chdir", "os.fork", "os.kill", "os.nice",
        "os.setsid", "os.dup2", "os.execv", "os.execve", "os.execvp", "os.execl",
        "os.environ.update", "os.environ.setdefault", "os.environ.pop",
        "environ.update", "environ.setdefault", "environ.pop",
        "os.makedirs", "os.mkdir", "os.remove", "os.unlink", "os.rename",
        "os.replace", "shutil.rmtree", "shutil.copy", "shutil.copytree", "shutil.move",
        "signal.signal", "signal.alarm", "atexit.register", "time.sleep",
        "gc.collect", "faulthandler.enable", "resource.setrlimit",
    })

    def _py_return_class(self, func: Any, module, cls: str, level: int = 0):
        """(module, class) of the object a called Python function returns, if evident."""
        import ast

        dotted = self._py_dotted(func)
        if not dotted or level > 3:
            return None
        hit = self._py_lookup(dotted, module, cls)
        if hit is None:
            return None
        other, fn, owner = hit
        cache = self.__dict__.setdefault("_py_ret_cache", {})
        key = (other["path"], fn.lineno)
        if key in cache:
            return cache[key]
        cache[key] = None
        scoped = self._py_scope(other)
        local: dict[str, Any] = {}

        def infer(value: Any):
            if not isinstance(value, ast.Call):
                return None
            klass = self._py_class_of(value.func, scoped)
            return klass or self._py_return_class(value.func, scoped, owner, level + 1)

        result = None
        for node in ast.walk(fn):
            if isinstance(node, ast.Assign):
                klass = infer(node.value)
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        if klass:
                            local[target.id] = klass
                        else:
                            local.pop(target.id, None)
            elif isinstance(node, ast.Return) and node.value is not None:
                found = infer(node.value)
                if found is None and isinstance(node.value, ast.Name):
                    found = local.get(node.value.id)
                if found is not None:
                    result = found
        cache[key] = result
        return result

    # Calls that execute a Python file (or module) as a program.  Their
    # argument is usually a runtime value, so the target is resolved from the
    # line trace when it is not a literal.
    PY_RUN_CALLS = frozenset({"runpy.run_path", "runpy.run_module"})

    def _py_run_target(
        self, call, dotted: str, module: dict[str, Any], depth: int,
        stack: list[tuple[str, str]], executed: Optional[bool]
    ) -> Optional[Node]:
        """Follow runpy.run_path / runpy.run_module to the script it runs.

        Wrappers such as athena.py run the real script through
        `runpy.run_path(opts.scripts[0], run_name='__main__')`: the target is
        a runtime value (argparse result, often re-resolved against a search
        path), so no static analysis can name it.  Resolve a literal argument
        directly; otherwise take the file the line trace saw starting right
        after the call site.
        """
        import ast

        base = os.path.dirname(module["path"])
        first = call.args[0] if call.args else None
        arg_text = self._py_unparse(first, 60) if first is not None else ""
        target: Optional[str] = None
        literal = isinstance(first, ast.Constant) and isinstance(first.value, str)
        if literal:
            text = first.value
            if dotted == "runpy.run_module":
                target = self._py_find_module(text, base)
            else:
                for start in (base, self.snapshot.cwd):
                    candidate = text if os.path.isabs(text) else os.path.join(start, text)
                    if os.path.isfile(candidate):
                        target = os.path.abspath(candidate)
                        break
                if target is None:
                    target = self._py_find_module(text, base)
        if target is None and self.trace is not None and executed is not False:
            target = self._py_trace_run_target(module["path"], call.lineno)
        if target is None or not target.endswith(".py"):
            return None
        node = self.resolve_python_file(
            target, arg_text, depth, stack, module["path"], call.lineno, executed
        )
        if node is not None:
            node.call_file, node.call_line = module["path"], call.lineno
            if node.detail == "python":
                node.detail = f"python, {dotted}" + ("" if literal else " (trace)")
        return node

    def _py_resolve_call(self, call, module, cls, depth, stack, executed=None) -> Optional[Node]:
        import ast

        dotted = self._py_dotted(call.func)
        path = module["path"]
        if dotted in self.PY_PROCESS_CALLS or dotted.endswith(("subprocess.Popen",)):
            return self._py_process(call, dotted, module, depth, stack)
        if not dotted:
            return None
        if dotted in self.PY_RUN_CALLS:
            node = self._py_run_target(call, dotted, module, depth, stack, executed)
            if node is not None:
                return node
        hit = self._py_lookup(dotted, module, cls)
        if hit is not None:
            other, func, owner = hit
            qual = f"{owner}.{func.name}" if owner else func.name
            seen = self.__dict__.setdefault("_py_expanded", set())
            ident = (qual, other["path"])
            repeat = ident in seen
            node = self.new_node(
                "function", qual, args=self._py_unparse(
                    ast.Tuple(elts=list(call.args), ctx=ast.Load()), 80
                ).strip("()").rstrip(",") if call.args else "",
                file=other["path"], line=func.lineno, detail="python",
            )
            node.call_file, node.call_line = module["path"], call.lineno
            key = (f"py:{qual}", other["path"])
            if depth >= self.max_depth:
                node.truncated = True
                self.truncated = True
            elif key in stack:
                node.detail = "python, recursion"
            elif repeat:
                node.detail = "python, expanded above"
            else:
                seen.add(ident)
                scoped = self._py_scope(other)
                for child in self._py_block(func.body, scoped, owner, depth + 1, stack + [key]):
                    node.add(child)
            if (
                node.detail == "python"
                and executed is True
                and self._python_not_traced(other["path"], executed)
            ):
                node.detail = "python, static only, Python not traced"
            return node
        if "." in dotted and executed and not self.show_builtins:
            # A call on an object whose class is not known statically (often a
            # native binding) that the line trace saw running.
            parts = dotted.split(".")
            if dotted in self.PY_EFFECT_CALLS or (
                parts[0] not in self.PY_NOISE_ROOTS
                and parts[0] not in ("self", "cls")
                and parts[-1] not in self.PY_NOISE_METHODS
                and not parts[-1].startswith("_")
                and parts[0] not in module["imports"]
            ):
                return self.new_node(
                    "builtin", dotted, args=self._py_unparse(
                        ast.Tuple(elts=list(call.args), ctx=ast.Load()), 80
                    ).strip("()").rstrip(","), file=path, line=call.lineno,
                    detail="python, unresolved target",
                )
        if self.show_builtins and "." in dotted:
            return self.new_node(
                "builtin", dotted, args=self._py_unparse(
                    ast.Tuple(elts=list(call.args), ctx=ast.Load()), 80
                ).strip("()").rstrip(","), file=path, line=call.lineno, detail="python",
            )
        return None

    def _py_process(self, call, dotted, module, depth, stack) -> Optional[Node]:
        import ast

        path, line = module["path"], call.lineno
        if path.endswith("<string>"):
            path = None
        if not call.args:
            return None
        arg = call.args[0]
        shell = any(
            kw.arg == "shell" and isinstance(kw.value, ast.Constant) and kw.value.value
            for kw in call.keywords
        ) or dotted in ("os.system", "os.popen", "subprocess.getoutput",
                        "subprocess.getstatusoutput", "commands.getoutput",
                        "commands.getstatusoutput")
        if dotted.startswith("os.exec") or dotted.startswith("os.spawn"):
            lits = [a for a in call.args if isinstance(a, (ast.List, ast.Tuple))]
            strs = [a for a in call.args if isinstance(a, ast.Constant) and isinstance(a.value, str)]
            if lits:
                arg = lits[0]
            elif strs:
                arg = strs[0]
        tokens: Optional[list[str]] = None
        if isinstance(arg, (ast.List, ast.Tuple)):
            tokens = [
                a.value if isinstance(a, ast.Constant) and isinstance(a.value, str)
                else "{" + self._py_unparse(a, 30) + "}"
                for a in arg.elts
            ]
        elif isinstance(arg, ast.Constant) and isinstance(arg.value, str):
            text = arg.value
            if shell and self.PY_SHELL_META.search(text):
                return self.new_node(
                    "external", truncate(text, 120), detail=f"python {dotted} shell",
                    file=path, line=line,
                )
            try:
                tokens = shlex.split(text)
            except ValueError:
                tokens = text.split()
        if not tokens:
            return self.new_node(
                "dynamic", self._py_unparse(arg, 80), detail=f"python {dotted}",
                file=path, line=line,
            )
        if "{" in tokens[0]:
            return self.new_node(
                "dynamic", " ".join(tokens)[:120], detail=f"python {dotted}",
                file=path, line=line,
            )
        # The shell trace knows nothing about Python call sites.
        saved_trace, self.trace = self.trace, None
        try:
            child = self.resolve_command(
                tokens[0], tokens[1:], depth + 1, stack, (), path, line
            )
        finally:
            self.trace = saved_trace
        if child is not None and child.file is None:
            child.file, child.line = path, line
        return child

    def _actual_args(
        self,
        name: str,
        args: list[str],
        origin_file: Optional[str],
        origin_line: Optional[int],
    ) -> str:
        call_vars = self.trace.vars_at(origin_file, origin_line) if self.trace else {}
        if self.trace:
            actual = self.trace.command_for(name, origin_file, origin_line)
            expanded_args = [
                self._expand_impl(arg, arrays=True, overlay=call_vars or None)
                for arg in args
            ]
            if actual is None:
                hint_tokens = list(args) + expanded_args
                actual = self.trace.command_matching(
                    origin_file, hint_tokens, name=name, allow_dynamic=True
                )
            if actual and self._has_shell_placeholder(actual):
                resolved = self.trace.resolved_command(name, expanded_args)
                if resolved:
                    actual = resolved
            if actual:
                actual = actual.split("|", 1)[0].strip()
                parts = actual.split(None, 1)
                return parts[1][:300] if len(parts) > 1 else ""
        return self._expand_impl(" ".join(args), arrays=True, overlay=call_vars or None)[:300]

    def _current_file(self, stack: list[tuple[str, str]]) -> Optional[str]:
        return stack[-1][1] if stack else None

    def _current_line(self, stack: list[tuple[str, str]]) -> Optional[int]:
        info = self.functions.get(stack[-1][0]) if stack else None
        return info.line if info else None

    def resolve_source(
        self,
        target: str,
        depth: int,
        stack: list[tuple[str, str]],
        context: tuple[str, ...],
        source_word: str,
        origin_file: Optional[str] = None,
        origin_line: Optional[int] = None,
    ) -> Optional[Node]:
        # A target the static analysis cannot evaluate -- `source `which x``,
        # `source $(cmd)`, `source $var` -- was recorded expanded by the bash
        # trace; resolve the file that was actually sourced from there.
        if target and self.trace and ("$" in target or "`" in target):
            traced = self.trace.source_target_at(origin_file, origin_line, source_word)
            if traced and traced != target:
                return self.resolve_source(
                    traced, depth, stack, context, source_word, origin_file, origin_line
                )
        if not target or "$" in target or "`" in target:
            executed = self._executed_for("dynamic", f"{source_word} {target}", origin_file, origin_line)
            if executed is False:
                return None
            if self.executed_only and executed is None:
                return None
            self.dynamic_count += 1
            return self.new_node(
                "dynamic",
                f"{source_word} {target}".strip(),
                detail="dynamic source",
                file=origin_file,
                line=origin_line,
                executed=executed,
            )
        candidates = [target]
        if not os.path.isabs(target):
            base = os.path.dirname(origin_file or self._current_file(stack) or self.snapshot.cwd)
            candidates.insert(0, os.path.join(base, target))
            candidates.append(os.path.join(self.snapshot.cwd, target))
            for directory in self.snapshot.path():
                candidates.append(os.path.join(directory, target))
        for candidate in candidates:
            if os.path.isfile(candidate):
                return self.resolve_script(os.path.abspath(candidate), depth, stack, context)
        executed = self._executed_for("unresolved", f"{source_word} {target}", origin_file, origin_line)
        if executed is False:
            return None
        if self.executed_only and executed is None:
            return None
        self.unresolved_count += 1
        return self.new_node(
            "unresolved",
            f"{source_word} {target}",
            detail="source not found",
            file=origin_file,
            line=origin_line,
            executed=executed,
        )

    @staticmethod
    def _self_python_args(call: CallInfo, header: str) -> Optional[str]:
        """Argument text when `call` re-runs the current file with Python
        (`python3 -I "$myScript"`, `exec "$python_path" -tt "$0"`), else None."""
        selfvars = {"0"}
        for m in re.finditer(r"^\s*(?:local\s+)?(\w+)=.*(?:BASH_SOURCE|\$0)", header, re.M):
            selfvars.add(m.group(1))
        ref = re.compile(r"^\$\{?(%s|BASH_SOURCE)\b.*$" % "|".join(map(re.escape, selfvars)))
        tokens = [re.sub(r"^([\"'])(.*)\1$", r"\2", t) for t in [call.name] + list(call.args)]
        while tokens and tokens[0] in ("exec", "command", "env", "builtin"):
            tokens.pop(0)
        if not tokens or "python" not in tokens[0].lower():
            return None
        for index, tok in enumerate(tokens[1:], 1):
            if ref.match(tok):
                return " ".join(tokens[index + 1 :])
        return None

    def _self_exec_words(self, call: CallInfo, actual: Optional[str]) -> list[str]:
        """Words of the command that re-runs a polyglot file with Python
        (`exec "$python_path" -tt "$0" "$@"`): the traced command -- expanded,
        and with the PATH shim naming the real interpreter -- or the words as
        written when there is no trace."""
        if actual:
            text = actual.split("|", 1)[0].strip().rstrip(";").strip()
            try:
                words = shlex.split(text)
            except ValueError:
                words = text.split()
            if words:
                return words
        return [
            re.sub(r"^([\"'])(.*)\1$", r"\2", token)
            for token in [call.name] + list(call.args)
        ]

    def _self_exec_script_args(self, words: list[str], path: str) -> str:
        """Arguments the re-executed script itself received, from the traced
        words (`exec <python> -tt <script> args...`): the words after the
        script path."""
        base = os.path.basename(path)
        for index, word in enumerate(words[1:], 1):
            if word == path or os.path.basename(word) == base:
                return " ".join(words[index + 1 :])
        return ""

    def resolve_script(
        self,
        path: str,
        depth: int,
        stack: list[tuple[str, str]],
        context: tuple[str, ...],
    ) -> Optional[Node]:
        path = os.path.abspath(path)
        name = os.path.basename(path)
        executed = self._executed_for("script", name, path, 1)
        if self.executed_only and executed is False:
            return None
        if is_polyglot_shell_python(path) and polyglot_shell_header(path) is None:
            return self.new_node(
                "external",
                name,
                detail="non-shell polyglot",
                executed=executed,
            )
        node = self.new_node(
            "script",
            name,
            file=path,
            line=1,
            executed=executed,
        )
        key = ("<script>", path)
        if depth >= self.max_depth:
            node.truncated = True
            self.truncated = True
            return node
        if key in stack:
            node.detail = "recursion"
            return node
        parsed = self.parse_file(path)
        if parsed is None:
            node.detail = "parse failed"
            return node
        items: list[tuple[CallInfo, Optional[Node]]] = []
        arg_nodes: list[Node] = []
        polyglot = polyglot_shell_header(path) is not None
        seen: dict[tuple[str, int, str], int] = {}
        for call in self.calls_for_script(parsed):
            if call.kind in ("assign", "arg"):
                leaf = self._assign_node(call, node)
                if leaf is not None:
                    if call.kind == "arg":
                        arg_nodes.append(leaf)
                    elif not self._assign_duplicate(items, leaf):
                        items.append((call, leaf))
                continue
            rest = self._self_python_args(call, parsed.text) if polyglot else None
            if rest is not None:
                executed = self._executed_for("external", call.name, call.file, call.line)
                if self.executed_only and executed is False:
                    continue
                # The re-execution command belongs to the header's line, the
                # Python body to the file it re-runs: two nodes, like a
                # `python script.py` invocation -- the command at its call
                # site (expanded by the trace), the script under it.
                actual = self.trace.command_at(call.file, call.line) if self.trace else None
                words = self._self_exec_words(call, actual)
                child = self.resolve_python_file(
                    path,
                    self._self_exec_script_args(words, path) or rest,
                    depth + 2,
                    stack + [key],
                    call.file,
                    call.line,
                    executed,
                )
                if child is not None:
                    child.detail = "python, re-executed by the shell header"
                    if self._python_not_traced(path, child.executed):
                        child.detail += "; static only, all branches shown (Python not traced)"
                    site = self.new_node(
                        "external",
                        words[0],
                        args=" ".join(words[1:]),
                        file=call.file,
                        line=call.line,
                        executed=executed,
                    )
                    site.site_file, site.site_line = call.file, call.line
                    site.add(child, "call")
                    items.append((call, site))
                    continue
            child = self.resolve_command(
                call.name,
                call.args,
                depth + 1,
                stack + [key],
                call.context,
                call.file,
                call.line,
                self._occurrence_of(seen, call),
            )
            if child is not None:
                child.site_file, child.site_line = call.file, call.line
                items.append((call, child))
        self._attach_args(node, arg_nodes)
        self._attach_items(node, items)
        return node

    def _occurrence_of(self, seen: dict[tuple[str, int, str], int], call: CallInfo) -> int:
        """Index of `call` among the static calls of the same command at the
        same source line (0 for the first).  Later alternatives of one line
        (`a || b`) are confirmed against the trace one by one."""
        if not call.file or not call.line:
            return 0
        key = (
            call.file,
            call.line,
            os.path.basename(normalize_command_name(call.name).strip("\"'")),
        )
        index = seen.get(key, 0)
        seen[key] = index + 1
        return index

    def _assign_duplicate(
        self, items: list[tuple[CallInfo, Optional[Node]]], leaf: Node
    ) -> bool:
        """An identical value node is already collected: two assignments to
        the same variable on one line (`x=$(a) || x=$(b)`) show the last
        traced value, so the rows would be exact duplicates."""
        for _call, child in items:
            if child is None or child.kind != "assign":
                continue
            if (
                child.name == leaf.name
                and child.detail == leaf.detail
                and child.file == leaf.file
                and child.line == leaf.line
            ):
                return True
        return False

    def _expand_alias(
        self,
        node: Node,
        name: str,
        value: str,
        args: list[str],
        depth: int,
        stack: list[tuple[str, str]],
    ) -> None:
        """Resolve an alias body the way the shell expands it: the body text
        followed by the invocation's arguments.  An entry such as
        `asetup='source $AtlasSetup/scripts/asetup.sh'` called as
        `asetup --version` then traces into the sourced script, the same way
        a function call would."""
        key = (name, f"<alias {name}>")
        if depth >= self.max_depth:
            node.truncated = True
            self.truncated = True
            return
        if key in stack:
            node.detail = "recursion"
            return
        text = value
        if args:
            text = value.rstrip() + " " + " ".join(shlex.quote(arg) for arg in args)
        parsed = parse_source(text, self.snapshot.shell, key[1])
        if parsed is None:
            return
        items: list[tuple[CallInfo, Optional[Node]]] = []
        for call in extract_calls(parsed, parsed.tree.root_node):
            if call.kind in ("assign", "arg"):
                continue
            child = self.resolve_command(
                call.name,
                call.args,
                depth + 1,
                stack + [key],
                call.context,
            )
            if child is not None:
                items.append((call, child))
        self._attach_items(node, items)

    def resolve_function(
        self,
        name: str,
        depth: int,
        stack: list[tuple[str, str]],
        context: tuple[str, ...],
        origin_file: Optional[str] = None,
        origin_line: Optional[int] = None,
        call_args: Optional[list[str]] = None,
        caller_positionals: Optional[list[str]] = None,
        caller_func: str = "",
    ) -> Optional[Node]:
        info = self.functions.get(name)
        if info is None:
            self.unresolved_count += 1
            return self.new_node("unresolved", name, detail="function not found")
        # Ask the LSP for the symbol line if the snapshot did not provide one.
        if info.line is None and info.file and self.lsp:
            for symbol in self.lsp.symbols(info.file):
                if symbol.name == name:
                    info.line = symbol.line
                    break
        executed = self._executed_for("function", name, info.file, info.line)
        if self.trace and origin_file and origin_line:
            at_call = self.trace.has_call_at(origin_file, origin_line)
            if at_call is True:
                executed = True
            elif at_call is False and self.snapshot.shell != "zsh":
                executed = False
        if self.executed_only and executed is False:
            return None
        display_args = self._format_function_args(
            name,
            call_args or [],
            origin_file,
            origin_line,
            caller_positionals or [],
            caller_func,
        )
        node = self.new_node(
            "function",
            name,
            args=display_args,
            file=info.file,
            line=info.line,
            detail="imported" if info.imported else "",
            executed=executed,
        )
        if origin_file and origin_line:
            node.call_file, node.call_line = origin_file, origin_line
        key = (name, info.file or "")
        if depth >= self.max_depth:
            node.truncated = True
            self.truncated = True
            return node
        if key in stack:
            node.detail = "recursion"
            return node
        if "# undefined" in info.body and "autoload" in info.body:
            node.detail = "autoload"
            return node

        items: list[tuple[CallInfo, Optional[Node]]] = []
        arg_nodes: list[Node] = []
        seen: dict[tuple[str, int, str], int] = {}
        for call in self.calls_for_function(info):
            if call.kind in ("assign", "arg"):
                leaf = self._assign_node(call, node)
                if leaf is not None:
                    if call.kind == "arg":
                        arg_nodes.append(leaf)
                    elif not self._assign_duplicate(items, leaf):
                        items.append((call, leaf))
                continue
            child = self.resolve_command(
                call.name,
                call.args,
                depth + 1,
                stack + [key],
                call.context,
                call.file,
                call.line,
                self._occurrence_of(seen, call),
            )
            if child is not None:
                child.site_file, child.site_line = call.file, call.line
                items.append((call, child))

        # Shuck can provide cross-file call edges for Zsh.
        if self.use_lsp_calls and self.lsp and info.file and info.line:
            existing = {child.name for child in (item[1] for item in items if item[1])}
            for symbol in self.lsp.call_hierarchy(info.file, info.line):
                if symbol.name in existing or symbol.name not in self.functions:
                    continue
                child = self.resolve_function(
                    symbol.name,
                    depth + 1,
                    stack + [key],
                    (),
                )
                if child is None:
                    continue
                items.append(
                    (
                        CallInfo(
                            name=symbol.name,
                            args=[],
                            raw=symbol.name,
                            line=symbol.line,
                            context=(),
                            kind="lsp",
                        ),
                        child,
                    )
                )
                existing.add(symbol.name)

        self._attach_args(node, arg_nodes)
        self._attach_items(node, items)
        return node

    def _attach_items(self, parent: Node, items: list[tuple[CallInfo, Optional[Node]]]) -> None:
        visible = [(call, child) for call, child in items if child is not None]
        if not visible:
            return
        def new_level() -> dict[str, Any]:
            return {"entries": [], "children": OrderedDict(), "order": []}

        tree = new_level()
        for call, child in visible:
            current = tree
            for label in call.context:
                if label not in current["children"]:
                    current["children"][label] = new_level()
                    current["order"].append(("c", label))
                current = current["children"][label]
            current["entries"].append((call, child))
            current["order"].append(("e", (call, child)))

        def has_content(current: dict[str, Any]) -> bool:
            if current["entries"]:
                return True
            return any(has_content(child) for child in current["children"].values())

        def has_assign(current: dict[str, Any]) -> bool:
            if any(child.kind == "assign" for _call, child in current["entries"]):
                return True
            return any(has_assign(child) for child in current["children"].values())

        def render(current: dict[str, Any], target: Node) -> None:
            for tag, payload in current["order"]:
                if tag == "e":
                    target.add(payload[1], payload[0].kind)
                    continue
                label = payload
                subtree = current["children"][label]
                if not has_content(subtree):
                    continue
                display_label = self.expand(
                    label, positionals=self._positionals_for(parent)
                )
                if self.executed_only and display_label.startswith("case ") and not has_assign(subtree):
                    case_func = parent.name if parent.kind == "function" else ""
                    raw_pattern = label[5:].strip() if label.startswith("case ") else ""
                    if not self.trace.case_seen(
                        display_label[5:].strip(),
                        case_func,
                        parent.file,
                        raw_pattern,
                    ):
                        continue
                branch = self.new_node("branch", display_label, executed=None)
                branch.line = getattr(label, "line", None)
                if branch.line:
                    branch.file = parent.file
                render(subtree, branch)
                executed_values = [edge.target.executed for edge in branch.children]
                known = [value for value in executed_values if value is not None]
                branch.executed = any(known) if known else None
                if (
                    self.executed_only
                    and self.snapshot.shell == "zsh"
                    and self.trace is not None
                    and display_label.startswith(("if ", "elif", "else"))
                    and branch.executed is not True
                ):
                    leaf = self._first_leaf_command(branch)
                    if leaf is not None and self.trace.command_seen(leaf.name, leaf.args):
                        branch.executed = True
                    else:
                        continue
                target.add(branch, "branch")

        render(tree, parent)


# ---------------------------------------------------------------------------
# Gaudi/Athena auditors: the C++ component workflow, without recompiling
# ---------------------------------------------------------------------------

# Phases Gaudi auditors report, in framework order.
GAUDI_PHASES = ("Initialize", "ReInitialize", "Start", "Execute", "Stop", "ReStart", "Finalize")

# NameAuditor                                          INFO About to Enter HelloWorld with auditor trigger Execute
GAUDI_AUDITOR_STEP = re.compile(
    r"^NameAuditor\s+(?:INFO|DEBUG|WARNING)\s+"
    r"(?P<enter>About to Enter|Just Exited)\s+(?P<component>\S+)"
    r"\s+with auditor trigger\s+(?P<phase>\S+)\s*$"
)

# HelloWorld:Execute                                   INFO Time User   : Tot= 0.56 [ms] Ave/Min/Max=   0.056(+-   0.148)/       0/   0.497 [ms] #= 10
# HelloWorld:Start                                     INFO TimeElapsed: Tot=    4 [us]  #=  1
GAUDI_CHRONO_ROW = re.compile(
    r"^(?P<name>\S+)\s+(?:INFO|DEBUG|WARNING)\s+"
    r"(?P<kind>TimeElapsed|Time User)\s*:\s*Tot=\s*(?P<total>\d+(?:\.\d+)?)\s*\[(?P<unit>us|ms|s)\]"
    r"(?:\s+Ave/Min/Max=[^#]*)?\s*#=\s*(?P<count>\d+)\s*$"
)

GAUDI_UNIT_SECONDS = {"us": 1e-6, "ms": 1e-3, "s": 1.0}

# A creation call in a configuration file: the CamelCase factory takes the
# instance name as its first argument -- CompFactory.HelloAlg("HelloWorld", …),
# AthSequencer('AthMasterSeq', …).  Lowercase helpers do not qualify.
GAUDI_CREATION_CALL = re.compile(r"(?P<factory>[A-Z][\w.]*)\(\s*['\"](?P<name>[\w.]+)['\"]\s*[,)]")

# Any Gaudi application prints this, auditors or not.
GAUDI_RAN = re.compile(r"Welcome to ApplicationMgr|Application Manager \w+ successfully")


@dataclass
class GaudiStep:
    """One NameAuditor message: a component entering or leaving a phase."""

    component: str
    phase: str
    enter: bool  # True: "About to Enter", False: "Just Exited"


@dataclass
class GaudiChrono:
    """One chrono of the ChronoStatSvc exit report: a component's time in a phase."""

    component: str
    phase: str
    seconds: Optional[float] = None  # wall clock, when TimeElapsed was printed
    user_seconds: Optional[float] = None
    count: int = 0


@dataclass
class GaudiRun:
    steps: list[GaudiStep] = field(default_factory=list)
    chronos: dict[tuple[str, str], GaudiChrono] = field(default_factory=dict)
    events: int = 0  # execute rounds, i.e. events processed


def _gaudi_steps_from_log(text: str) -> list[GaudiStep]:
    steps: list[GaudiStep] = []
    for line in text.splitlines():
        match = GAUDI_AUDITOR_STEP.match(line)
        if match:
            steps.append(
                GaudiStep(
                    component=match.group("component"),
                    phase=match.group("phase"),
                    enter=match.group("enter") == "About to Enter",
                )
            )
    return steps


def _gaudi_chronos_from_log(text: str) -> dict[tuple[str, str], GaudiChrono]:
    chronos: dict[tuple[str, str], GaudiChrono] = {}
    for line in text.splitlines():
        match = GAUDI_CHRONO_ROW.match(line)
        if not match:
            continue
        component, _, phase = match.group("name").rpartition(":")
        if not component or not phase:  # whole-run chronos carry no :phase
            continue
        seconds = float(match.group("total")) * GAUDI_UNIT_SECONDS[match.group("unit")]
        chrono = chronos.setdefault(
            (component, phase),
            GaudiChrono(component, phase, count=int(match.group("count"))),
        )
        if match.group("kind") == "TimeElapsed":
            chrono.seconds = seconds
        else:
            chrono.user_seconds = seconds
    return chronos


def parse_gaudi_output(text: str) -> Optional[GaudiRun]:
    """The Gaudi runtime from auditor messages in the captured output.

    NameAuditor's `About to Enter` / `Just Exited` lines give the component
    workflow with its nesting; ChronoAuditor's ChronoStatSvc report gives the
    times.  None when no auditor reported anything.
    """
    run = GaudiRun()
    run.steps = _gaudi_steps_from_log(text)
    run.chronos = _gaudi_chronos_from_log(text)
    if not run.steps and not run.chronos:
        return None
    depth = 0
    for step in run.steps:
        if step.phase != "Execute":
            continue
        if step.enter:
            if depth == 0:
                run.events += 1
            depth += 1
        elif depth:
            depth -= 1
    return run


def _gaudi_phase_forest(steps: list[GaudiStep]) -> list[tuple[GaudiStep, list]]:
    """Nest a phase's steps: one (step, children) tree per top-level entry.

    Exits without a matching enter (the first component's `before` hook fired
    before NameAuditor existed) are dropped; an exit also closes anything
    still open above it.
    """
    forest: list[tuple[GaudiStep, list]] = []
    stack: list[tuple[GaudiStep, list]] = []
    for step in steps:
        if step.enter:
            children: list[tuple[GaudiStep, list]] = []
            node = (step, children)
            if stack:
                stack[-1][1].append(node)
            else:
                forest.append(node)
            stack.append(node)
        else:
            for index in range(len(stack) - 1, -1, -1):
                if stack[index][0].component == step.component:
                    del stack[index:]
                    break
    return forest


def _gaudi_merge(trees: list[tuple[GaudiStep, list]]) -> dict[tuple[str, str], dict[str, Any]]:
    """Fold the rounds of a phase (one per event) into counted nodes.

    At every level, occurrences of the same component become one node holding
    the number of occurrences and the recursively merged children, ordered by
    first appearance.
    """
    merged: dict[tuple[str, str], dict[str, Any]] = {}
    for step, subtree in trees:
        key = (step.component, step.phase)
        node = merged.get(key)
        if node is None:
            node = merged[key] = {
                "component": step.component,
                "phase": step.phase,
                "count": 0,
                "children": {},
            }
        node["count"] += 1
        _gaudi_combine(node["children"], _gaudi_merge(subtree))
    return merged


def _gaudi_combine(
    target: dict[tuple[str, str], dict[str, Any]], more: dict[tuple[str, str], dict[str, Any]]
) -> None:
    for key, node in more.items():
        if key in target:
            existing = target[key]
            existing["count"] += node["count"]
            _gaudi_combine(existing["children"], node["children"])
        else:
            target[key] = node


def _gaudi_node_from(component: str, phase: str, item: dict[str, Any], run: GaudiRun) -> Node:
    node = Node(
        kind="component",
        name=f"{component}.{phase.lower()}",
        executed=True,
        count=item["count"],
    )
    chrono = run.chronos.get((component, phase))
    if chrono is not None:
        node.time = chrono.seconds if chrono.seconds is not None else chrono.user_seconds
        node.count = chrono.count  # #= of the chrono: the calls the time covers
    for child in item["children"].values():
        node.add(_gaudi_node_from(child["component"], child["phase"], child, run))
    return node


def build_gaudi_nodes(run: GaudiRun) -> Node:
    """The Gaudi runtime as a node tree: phase blocks in the order the
    auditors saw them, each holding the audited components nested as the
    auditor saw them."""
    by_phase: dict[str, list[GaudiStep]] = {}
    for step in run.steps:
        by_phase.setdefault(step.phase, []).append(step)
    # Preserve the log's actual order rather than a hard-coded framework order:
    # a job that re-enters a phase must show it where it really ran.
    phases = list(by_phase)
    group = Node(kind="branch", name="gaudi runtime (auditors)", executed=True)
    if run.steps:
        for phase in phases:
            merged = _gaudi_merge(_gaudi_phase_forest(by_phase[phase]))
            label = phase.lower()
            if phase == "Execute" and run.events > 1:
                label = f"execute ({run.events} events)"
            block = Node(kind="branch", name=label, executed=True)
            for item in merged.values():
                block.add(_gaudi_node_from(item["component"], item["phase"], item, run))
            group.add(block, "branch")
    else:
        # No NameAuditor lines (not enabled or silent): the ChronoStatSvc
        # report alone still names every component and phase, with times.
        ranked = sorted(run.chronos.items(), key=lambda kv: (-kv[1].count, kv[0]))
        for (component, phase), chrono in ranked:
            group.add(_gaudi_node_from(component, phase, {"count": chrono.count, "children": {}}, run))
    return group


def find_gaudi_host(root: Node) -> Node:
    """Fallback host when no ordered Python trace can place the runtime: the
    athena (or other Gaudi application) python script if it was followed, else
    the command root."""
    fallback: Optional[Node] = None
    for node in iter_nodes(root):
        if node.kind == "script" and node.detail.startswith("python"):
            base = os.path.basename(node.file or node.name).lower()
            if "athena" in base or "gaudirun" in base:
                return node
            if fallback is None:
                fallback = node
    return fallback if fallback is not None else root


# The Gaudi python driver methods (Gaudi/Main.py) that drive each audited
# phase.  The placement below does not assume a host by node name: it reads
# the ordered Python line trace, finds the executed source line whose next
# traced frame enters one of these driver methods, and uses the tree node at
# that exact call site.  This is why a phase ends up inside the real call
# (`app.initialize`, `app.start`, `app.run`, ...) rather than appended to the
# script after `sys.exit`.
GAUDI_DRIVER_PHASES = {
    "initialize": "Initialize",
    "reinitialize": "ReInitialize",
    "start": "Start",
    "restart": "ReStart",
    "run": "Execute",
    "stop": "Stop",
    "finalize": "Finalize",
}

_gaudi_driver_cache: dict[str, tuple[tuple[int, int], list[tuple[int, int, str]]]] = {}


def _gaudi_driver_method_at(path: str, line: int) -> Optional[str]:
    """The Gaudi/Main.py method containing `path:line`, or None."""
    try:
        pure = Path(path).resolve()
        if pure.name != "Main.py" or "Gaudi" not in pure.parts:
            return None
        stat = os.stat(path)
    except OSError:
        return None
    stamp = (stat.st_mtime_ns, stat.st_size)
    cached = _gaudi_driver_cache.get(path)
    if cached is None or cached[0] != stamp:
        methods: list[tuple[int, int, str]] = []
        try:
            tree = ast.parse(read_text(Path(path)), filename=path)
        except (OSError, SyntaxError, ValueError):
            methods = []
        else:
            def visit(node: Any) -> None:
                for child in ast.iter_child_nodes(node):
                    if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        methods.append(
                            (child.lineno, getattr(child, "end_lineno", child.lineno), child.name)
                        )
                    visit(child)
            visit(tree)
        _gaudi_driver_cache[path] = (stamp, methods)
        cached = _gaudi_driver_cache[path]
    best: Optional[tuple[int, str]] = None
    for start, end, name in cached[1]:
        if start <= line <= end:
            span = end - start
            if best is None or span < best[0]:
                best = (span, name)
    return best[1] if best is not None else None


def _gaudi_trace_call_site(node: Node) -> Optional[tuple[str, int]]:
    if node.kind == "function" and node.call_file and node.call_line:
        return os.path.abspath(node.call_file), node.call_line
    if node.file and node.line is not None:
        return os.path.abspath(node.file), node.line
    return None


def _gaudi_runtime_calls(root: Node, sequence: list[tuple[str, int]]) -> dict[str, Node]:
    """Find the executed tree nodes that invoked Gaudi's runtime driver.

    `sequence` is the ordered Python line trace (first-execution order).  For
    each call node whose source line occurs in it, the next traced line in a
    different file must be inside the matching Gaudi/Main.py driver method.
    The node at that call line is therefore real execution evidence, not a
    name search.
    """
    if not sequence:
        return {}
    first: dict[tuple[str, int], int] = {}
    for index, (name, line) in enumerate(sequence):
        first.setdefault((os.path.abspath(name), line), index)
    matches: dict[str, Node] = {}
    for node in iter_nodes(root):
        if node.kind not in ("builtin", "function") or node.executed is False:
            continue
        site = _gaudi_trace_call_site(node)
        if site is None:
            continue
        index = first.get(site)
        if index is None:
            continue
        target: Optional[tuple[str, int]] = None
        for name, line in sequence[index + 1 : index + 30]:
            path = os.path.abspath(name)
            if os.path.basename(path) in ("shflow_pytrace.py", "shflow_gaudiinject.py"):
                continue
            if path == site[0]:
                # The next new line is in the same file: this line returned
                # without entering a newly traced callee.
                break
            target = (path, line)
            break
        if target is None:
            continue
        method = _gaudi_driver_method_at(*target)
        phase = GAUDI_DRIVER_PHASES.get(method or "")
        if phase is None or phase in matches:
            continue
        leaf = node.name.rsplit(".", 1)[-1]
        if leaf != method and not (
            node.kind == "function"
            and os.path.abspath(node.file or "") == target[0]
            and node.line == target[1]
        ):
            continue
        matches[phase] = node
    return matches


def _gaudi_parent_map(root: Node) -> dict[int, Node]:
    parent: dict[int, Node] = {}
    for node in iter_nodes(root):
        for edge in node.children:
            parent[id(edge.target)] = node
    return parent


def _gaudi_common_ancestor(nodes: list[Node], parent: dict[int, Node]) -> Optional[Node]:
    if not nodes:
        return None
    chains: list[list[Node]] = []
    for node in nodes:
        chain: list[Node] = []
        current: Optional[Node] = node
        while current is not None:
            chain.append(current)
            current = parent.get(id(current))
        chains.append(chain)
    common: Optional[Node] = None
    for group in zip(*(reversed(chain) for chain in chains)):
        if all(item is group[0] for item in group):
            common = group[0]
        else:
            break
    return common


def _gaudi_host_ancestor(nodes: list[Node], parent: dict[int, Node]) -> Optional[Node]:
    """The function/script that encloses the traced runtime calls."""
    host = _gaudi_common_ancestor(nodes, parent)
    while host is not None and host.kind not in ("function", "script"):
        host = parent.get(id(host))
    return host


def _gaudi_block_phase(node: Node) -> Optional[str]:
    if node.kind != "branch":
        return None
    label = node.name.split(" ", 1)[0].lower()
    for phase in GAUDI_PHASES:
        if phase.lower() == label:
            return phase
    return None


def place_gaudi_nodes(
    root: Node, group: Node, sequence: list[tuple[str, int]]
) -> bool:
    """Move audited phases under the actual executed runtime calls.

    The ordered line trace identifies the real driver call nodes (for Athena
    configuration jobs: the `app.initialize` / `app.start` / `app.run` /
    `app.stop` / `app.finalize` statements inside the executed `run()` body).
    Each phase block is attached under its exact call.  Any phase without a
    traced call, or a chrono-only flat group, stays under the common executed
    runtime function.  Returns False when the trace has no usable runtime
    call evidence, so the caller can keep its fallback.
    """
    matches = _gaudi_runtime_calls(root, sequence)
    if not matches:
        return False
    parent = _gaudi_parent_map(root)
    phase_edges = [
        (edge, _gaudi_block_phase(edge.target))
        for edge in list(group.children)
    ]
    phase_edges = [(edge, phase) for edge, phase in phase_edges if phase]
    matched = [matches[phase] for _edge, phase in phase_edges if phase in matches]
    if phase_edges and not matched:
        return False
    host = _gaudi_host_ancestor(matched or list(matches.values()), parent)
    if host is None:
        return False
    for edge, phase in phase_edges:
        call = matches.get(phase)
        if call is None:
            continue
        group.children.remove(edge)
        call.add(edge.target, "branch")
    if group.children:
        host.add(group, "branch")
    return True


def place_gaudi_hint(
    root: Node, sequence: list[tuple[str, int]]
) -> Node:
    """Attach the auditors-not-enabled placeholder at the traced runtime host
    (or the existing script fallback when no ordered trace is available)."""
    hint = build_gaudi_hint()
    matches = _gaudi_runtime_calls(root, sequence)
    host = _gaudi_host_ancestor(list(matches.values()), _gaudi_parent_map(root)) if matches else None
    (host or find_gaudi_host(root)).add(hint, "branch")
    return hint


# -- C++ definitions from the release debug info ---------------------------

_gaudi_cpp_cache: dict[str, Any] = {}


def _gaudi_component_types(lib_dirs: list[str]) -> dict[str, str]:
    """Component type -> library file, from the release's ``*.components``
    registries (``v2::libAthExHelloWorld.so:HelloAlg``).

    Athena installs ``lib/Athena.components`` directly under a library path;
    Gaudi core components live in ``lib/gaudi-plugins/Gaudi.components``.  Scan
    both the library directory itself and its ``gaudi-plugins`` subdirectory.
    """
    if "types" not in _gaudi_cpp_cache:
        index: dict[str, str] = {}
        patterns = ("*.components", os.path.join("gaudi-plugins", "*.components"))
        for directory in lib_dirs:
            for pattern in patterns:
                try:
                    names = sorted(glob.glob(os.path.join(directory, pattern)))
                except OSError:
                    continue
                for name in names:
                    try:
                        rows = read_text(Path(name)).splitlines()
                    except OSError:
                        continue
                    for row in rows:
                        library, _, ctype = row.rpartition(":")
                        if library and ctype:
                            index.setdefault(ctype.strip(), library.rpartition("::")[2].strip())
        _gaudi_cpp_cache["types"] = index
    return _gaudi_cpp_cache["types"]


def _gaudi_find_library(basename: str, lib_dirs: list[str]) -> Optional[str]:
    key = f"lib:{basename}"
    if key not in _gaudi_cpp_cache:
        found: Optional[str] = None
        for directory in lib_dirs:
            for candidate_dir in (directory, os.path.join(directory, "gaudi-plugins")):
                candidate = os.path.join(candidate_dir, basename)
                if os.path.isfile(candidate):
                    found = candidate
                    break
            if found:
                break
        _gaudi_cpp_cache[key] = found
    return _gaudi_cpp_cache[key]


def _gaudi_lib_symbols(library_path: str) -> list[tuple[str, str]]:
    """(demangled name, address) of the library's exported text symbols."""
    cache = _gaudi_cpp_cache.setdefault("symbols", {})
    if library_path not in cache:
        try:
            out = subprocess.run(
                ["nm", "-D", "-C", "--defined-only", library_path],
                capture_output=True, text=True, timeout=120, check=True,
            ).stdout
        except Exception:
            out = ""
        pairs: list[tuple[str, str]] = []
        for row in out.splitlines():
            parts = row.split(None, 2)
            if len(parts) == 3 and parts[1] in ("T", "W"):
                pairs.append((parts[2], parts[0]))
        cache[library_path] = pairs
    return cache[library_path]


def gaudi_cpp_def(library_path: str, ctype: str, method: str) -> Optional[tuple[str, int, str]]:
    """The (file, line, function) where `ctype::method` is defined, from the
    debug info of a `dbg` build.  None when the symbol or its line is not
    there (opt builds, stripped or externals libraries)."""
    prefix = f"{ctype}::{method}("
    for name, address in _gaudi_lib_symbols(library_path):
        if name.startswith(prefix) and "thunk" not in name:
            return gaudi_addr2line(library_path, address)
    return None


def gaudi_addr2line(library_path: str, address: str) -> Optional[tuple[str, int, str]]:
    try:
        lines = subprocess.run(
            ["addr2line", "-e", library_path, "-C", "-f", address],
            capture_output=True, text=True, timeout=120, check=True,
        ).stdout.splitlines()
    except Exception:
        return None
    if len(lines) < 2:
        return None
    path, _, line = lines[1].rpartition(":")
    if path and line.isdigit() and int(line) > 0:
        return (path, int(line), lines[0])
    return None


def gaudi_cpp_path(build_path: str, roots: list[str]) -> str:
    """The definition path to show and open: relative to the project source
    when recognizable, resolved against a local checkout (SHFLOW_CPP_SRC)
    when one has the file."""
    relative = build_path
    for marker in ("/athena/", "/Gaudi/"):
        if marker in build_path:
            relative = build_path.split(marker, 1)[1]
            break
    for root in roots:
        candidate = os.path.join(root, relative)
        if os.path.isfile(candidate):
            return candidate
    return relative


def link_gaudi_sources(
    host: Node,
    group: Node,
    lib_dirs: list[str] = (),
    cpp_roots: list[str] = (),
) -> int:
    """Point [component] nodes at the Python line that created them and at the
    C++ method the step runs.

    The Python link (`cfg file:line`, the node's call site) comes from the
    configuration: a creation call found in the traced python files
    (`CompFactory.HelloAlg("HelloWorld", …)`, `AthSequencer('AthMasterSeq', …)`)
    — which also gives the component *type* — or, failing that, the tree
    matches: a creation-context literal in a node's call text, then the
    enclosing `<Name>Cfg(flags)` function at a CamelCase boundary.  A mention
    alone does not qualify: `findSubSequence(self._sequence, 'AthAlgSeq')`
    names `AthAlgSeq` but consumes it.

    The C++ definition (the node's `def` location, rendered like a function
    `def` row) comes from the release debug info when the type resolves —
    through the creation call, or because the instance *is* a known component
    type (`CoreDumpSvc`): the `*.components` registries (including
    `lib/gaudi-plugins/Gaudi.components`) name the library, and `nm` +
    `addr2line` read `Type::method`'s file:line from the `dbg` DWARF.
    `cpp_roots` (SHFLOW_CPP_SRC) resolves it against a local checkout.

    Returns how many component nodes got a Python location; misses stay
    unlocated (the release ships no C++ sources to open without a checkout).
    """
    candidates = [node for node in iter_nodes(host) if node.file or node.call_file]

    def text_of(node: Node) -> str:
        # function nodes keep their call arguments in `args`; the label shows
        # name(args), and the creation literals live in the arguments.
        if node.kind == "function" and node.args:
            return f"{node.name}({node.args})"
        if node.kind == "assign" and node.detail:
            return f"{node.name} = {node.detail}"
        return node.name

    candidates = [(node, text_of(node)) for node in candidates]

    def location_of(node: Node) -> tuple[str, int]:
        return (node.call_file or node.file, node.call_line or node.line)

    # creation calls in the traced configuration files: instance -> (type, file, line)
    created_by: dict[str, tuple[str, str, int]] = {}
    seen_files: set[str] = set()
    for node, _text in candidates:
        for path in (node.file, node.call_file):
            if path and path not in seen_files and os.path.isfile(path):
                seen_files.add(path)
    for path in seen_files:
        for ctype, instance, line in _gaudi_scan_creations(path):
            created_by.setdefault(instance, (ctype, path, line))

    # A registration call on the accumulator: creation context.
    registration = re.compile(r"ComponentAccumulator\.(add|setPrivateTools|getPrimaryAndMerge|popToolsAndMerge)")

    def find(key: str) -> Optional[tuple[tuple[str, int], Optional[str]]]:
        """(location, component type or None) for a tree match."""
        escaped = re.escape(key)
        # 1. the creation site: the name as a string literal in a factory or
        #    registration call, or as the first argument of any call
        first_arg = re.compile(rf"\(\s*['\"]{escaped}['\"]\s*[,)]")
        for node, text in candidates:
            if f'"{key}"' not in text and f"'{key}'" not in text:
                continue
            if "CompFactory." in text or registration.match(node.name) or first_arg.search(text):
                factory = re.search(r"CompFactory\.(\w+)\(", text)
                return location_of(node), (factory.group(1) if factory else None)
        # 2. the <Key>Cfg config function, then a CompFactory.<Key>( call
        #    (when the type equals the instance name); CamelCase names carry
        #    no word boundaries, so \b matching cannot find HelloWorldCfg.
        cfg_of = re.compile(rf"(?<![A-Za-z0-9]){escaped}Cfg\b")
        factory_of = re.compile(rf"CompFactory\.{escaped}\(")
        best: Optional[tuple[int, tuple[str, int], Optional[str]]] = None
        for node, text in candidates:
            score = 3 if cfg_of.search(text) else (2 if factory_of.search(text) else 0)
            if score and (best is None or score > best[0]):
                best = (score, location_of(node), key if score == 2 else None)
        return (best[1], best[2]) if best is not None else None

    component_types = _gaudi_component_types(lib_dirs) if lib_dirs else {}
    linked = 0

    def link(node: Node) -> None:
        nonlocal linked
        if node.kind == "component":
            component = node.name.rsplit(".", 1)[0]
            method = node.name.rsplit(".", 1)[1]
            keys = [component]
            short = component.rsplit(".", 1)[-1]
            if short != component:
                keys.append(short)
            # the Python configuration line (and the type, when the creation
            # call names the factory)
            ctype: Optional[str] = None
            for key in keys:
                pair = created_by.get(key)
                if pair is not None:
                    node.call_file, node.call_line = pair[1], pair[2]
                    ctype = pair[0]
                    linked += 1
                    break
                found = find(key)
                if found is not None:
                    node.call_file, node.call_line = found[0]
                    ctype = found[1]
                    linked += 1
                    break
            if ctype is None:
                for key in keys:
                    if key in component_types:
                        ctype = key  # instance name is its type (Gaudi default)
                        break
            # the C++ definition from the debug info
            if ctype and component_types:
                library_name = component_types.get(ctype)
                library = _gaudi_find_library(library_name, lib_dirs) if library_name else None
                if library:
                    definition = gaudi_cpp_def(library, ctype, method)
                    if definition is not None:
                        node.file = gaudi_cpp_path(definition[0], cpp_roots)
                        node.line = definition[1]
        for edge in node.children:
            link(edge.target)

    link(group)
    return linked


def _gaudi_scan_creations(path: str) -> list[tuple[str, str, int]]:
    """(type, instance, line) creation pairs in a python file: a call whose
    CamelCase factory takes the instance name as its first argument —
    `CompFactory.HelloAlg("HelloWorld", …)`, `AthSequencer('AthMasterSeq', …)`.
    Plain lowercase helpers (print, join, …) do not qualify."""
    try:
        rows = read_text(Path(path)).splitlines()
    except OSError:
        return []
    out: list[tuple[str, str, int]] = []
    for number, row in enumerate(rows, start=1):
        for match in GAUDI_CREATION_CALL.finditer(row):
            factory = match.group("factory").rsplit(".", 1)[-1]
            out.append((factory, match.group("name"), number))
    return out


def gaudi_ran_in_output(text: str) -> bool:
    """Whether the captured output shows a Gaudi application ran, regardless
    of auditors."""
    return GAUDI_RAN.search(text) is not None


def build_gaudi_hint() -> Node:
    """Placeholder row shown when a Gaudi application ran without auditors:
    the C++ workflow is invisible until the job options enable them."""
    return Node(
        kind="branch",
        name="gaudi runtime (auditors not enabled; add NameAuditor and ChronoAuditor to the job options)",
    )


# ---------------------------------------------------------------------------
# Renderers
# ---------------------------------------------------------------------------


def _is_main_flow_node(node: Node) -> bool:
    if node.kind in ("command", "function", "script", "component"):
        return True
    return node.kind == "unresolved" and node.name.split(" ", 1)[0] in ("source", ".")


def hide_functions(node: Node, patterns: list[str]) -> None:
    """Drop function and Gaudi component nodes (and their subtrees) matching
    a name, a class prefix ("InputArgs" matches "InputArgs.parse") or a glob
    pattern."""

    def matches(name: str) -> bool:
        return any(
            fnmatch.fnmatchcase(name, pat) or fnmatch.fnmatchcase(name, pat + ".*")
            for pat in patterns
        )

    def prune(current: Node) -> None:
        current.children = [
            edge
            for edge in current.children
            if not (
                edge.target.kind in ("function", "component")
                and matches(edge.target.name)
            )
        ]
        for edge in current.children:
            prune(edge.target)

    prune(node)


def main_flow(node: Node) -> list[Node]:
    """Keep only function calls and script sourcing/execution; hoist their
    children past the dropped nodes (branches, externals, values, ...)."""
    children: list[Node] = []
    for edge in node.children:
        if not edge.target.hidden:
            children.extend(main_flow(edge.target))
    if not _is_main_flow_node(node):
        return children
    kept = dataclasses.replace(node, children=[])
    for child in children:
        kept.add(child)
    return [kept]


def iter_nodes(node: Node):
    yield node
    for edge in node.children:
        yield from iter_nodes(edge.target)


TAG_INFO = {
    "function": "shell/Python function call (call site, then definition)",
    "script": "script that was sourced or executed",
    "external": "external program",
    "builtin": "shell builtin",
    "alias": "shell alias",
    "component": "Gaudi/Athena C++ component step (algorithm, tool or service), from auditor messages; `cfg` marks the Python line that created it",
    "dynamic": "target only known at run time",
    "unresolved": "could not be resolved",
    "failed": "command exit status",
    "value": "variable assignment (name = value) at the line it ran",
    "args": "function arguments taken from $1, $2, ...",
    "if": "if branch (condition shown)",
    "elif": "elif branch",
    "else": "else branch",
    "case": "case statement / pattern",
    "loop": "for/while/until loop body",
    "try": "Python try block",
    "except": "Python except block",
    "finally": "Python finally block",
    "substitution": "command substitution $( ... )",
    "block": "other grouped commands",
}


def tag_of(node: "Node") -> str:
    if node.kind == "assign":
        return "value"
    if node.kind == "result":
        return "failed"
    if node.kind != "branch":
        return node.kind
    if node.name == "arguments":
        return "args"
    if node.name.startswith("$("):
        return "substitution"
    word = node.name.split(None, 1)[0] if node.name else ""
    if word in ("for", "while", "until"):
        return "loop"
    if word in ("if", "elif", "else", "case", "try", "except", "finally"):
        return word
    return "block"


_TIMED_LEAF_KINDS = ("external", "builtin", "alias", "dynamic", "unresolved")


def annotate_times(node: Node, trace: "TraceData") -> None:
    """Attach inclusive wall-clock time and execution count from the trace."""
    for edge in node.children:
        annotate_times(edge.target, trace)
    if node.kind == "branch":
        known = [e.target.time for e in node.children if e.target.time is not None]
        node.time = sum(known) if known else None
        node.self_time = 0.0 if known else None
        return
    if node.kind in ("function", "script"):
        file = node.site_file or node.call_file
        line = node.site_line or node.call_line
    elif node.kind in _TIMED_LEAF_KINDS:
        file = node.site_file or node.file
        line = node.site_line or node.line
    else:
        return
    found = trace.time_at(file, line, node.name, node.args if node.kind != "function" else "")
    if found is None:
        return
    node.time, node.count = found
    inner = sum(e.target.time or 0.0 for e in node.children)
    node.self_time = max(0.0, node.time - inner)


def format_seconds(value: float) -> str:
    if value >= 60:
        return f"{int(value // 60)}m{value % 60:04.1f}s"
    if value >= 1:
        return f"{value:.2f}s"
    return f"{value * 1000:.0f}ms" if value >= 0.001 else f"{value * 1e6:.0f}us"


def count_nodes(node: Node) -> int:
    return 1 + sum(count_nodes(edge.target) for edge in node.children)


class Renderer:
    def __init__(
        self,
        color: bool = True,
        ascii_only: bool = False,
        max_depth: int = 8,
        max_nodes: int = 250,
        root: str = "",
    ):
        self.color = color and sys.stdout.isatty() and os.environ.get("NO_COLOR") is None
        self.ascii = ascii_only
        self.max_depth = max_depth
        self.max_nodes = max_nodes
        self.cap: Optional[int] = None
        self.root = root
        self.emitted = 0
        self.common_prefix = ""
        self.extra_prefixes: list[str] = []
        self.last_file = ""
        self.tags_seen: set[str] = set()
        self.total_time: Optional[float] = None
        self.min_time = 0.001
        self.elide_files = True

    def _c(self, text: str, color: str) -> str:
        if not self.color:
            return text
        return ANSI.get(color, "") + text + ANSI["reset"]

    def _kind_color(self, kind: str) -> str:
        return {
            "command": "bold",
            "function": "cyan",
            "script": "blue",
            "component": "cyan",
            "external": "yellow",
            "builtin": "green",
            "alias": "magenta",
            "assign": "green",
            "branch": "dim",
            "dynamic": "magenta",
            "unresolved": "red",
            "result": "red",
            "error": "red",
        }.get(kind, "white")

    def _short_path(self, path: str) -> str:
        for marker, prefix in (
            ("/swConfig/", "swConfig/"),
            ("/AtlasSetup/", "AtlasSetup/"),
            ("/utilities/", "utilities/"),
        ):
            if marker in path:
                return prefix + path.rsplit(marker, 1)[1]
        if path.startswith("/etc/"):
            return path
        return self._short_path_of(display_path(path, self.root))

    @staticmethod
    def _pick_prefix(counts: dict[str, int], min_covered: int, min_len: int) -> str:
        """The directory prefix that saves the most characters overall."""
        candidates: dict[str, int] = {}
        for directory, count in counts.items():
            parts = directory.split("/")
            for depth in range(4, len(parts) + 1):
                prefix = "/".join(parts[:depth])
                candidates[prefix] = candidates.get(prefix, 0) + count
        best, best_score = "", 0
        for prefix, count in candidates.items():
            covered = sum(1 for d in counts if d == prefix or d.startswith(prefix + "/"))
            score = count * len(prefix)
            if covered >= min_covered and len(prefix) >= min_len and score > best_score:
                best, best_score = prefix, score
        return best

    def set_common_prefix(self, root_node: Node, extra_paths: Iterable[str] = ()) -> None:
        """Contract the directories shared by the file paths shown.

        The primary prefix `…` is the shared directory that saves the most
        characters across the workflow tree (and the hotspot locations, given
        as `extra_paths`).  Paths that would still be shown in full -- for
        example an LCG release directory next to the Athena install area --
        get secondary prefixes `…2`, `…3` in the header.
        """
        paths: list[str] = []
        for node in iter_nodes(root_node):
            for path in (node.file, node.call_file):
                if path:
                    paths.append(path)
        paths.extend(p for p in extra_paths if p)

        def dir_counts(shown_paths: list[str]) -> dict[str, int]:
            counts: dict[str, int] = {}
            for shown in shown_paths:
                if shown.startswith("/") and not shown.startswith("/etc/"):
                    directory = os.path.dirname(shown)
                    counts[directory] = counts.get(directory, 0) + 1
            return counts

        shown_all = [display_path(p, self.root) for p in paths]
        counts = dir_counts(shown_all)
        self.common_prefix = self._pick_prefix(counts, 2, 0) if len(counts) >= 2 else ""
        self.extra_prefixes = []
        # Give the paths the primary prefix does not cover a prefix of their
        # own, so no location is repeated at full length.
        for _ in range(2):
            rest = [
                shown for raw, shown in zip(paths, shown_all)
                if shown.startswith("/") and shown == self._short_path(raw)
            ]
            prefix = self._pick_prefix(dir_counts(rest), 1, 30)
            if not prefix or prefix == self.common_prefix or prefix in self.extra_prefixes:
                break
            self.extra_prefixes.append(prefix)

    def _short_path_of(self, shown: str) -> str:
        """_short_path for an already display_path'd string."""
        if self.common_prefix and shown.startswith(self.common_prefix + "/"):
            return "…" + shown[len(self.common_prefix):]
        for index, prefix in enumerate(self.extra_prefixes, start=2):
            if shown.startswith(prefix + "/"):
                return f"…{index}" + shown[len(prefix):]
        return shown

    def _loc(self, path: str, line: Optional[int]) -> str:
        """path:line, dropping the path when it equals the previous printed one."""
        shown = self._short_path(path)
        same = self.elide_files and shown == self.last_file
        self.last_file = shown
        if same:
            return f":{line}" if line else ""
        return f"{shown}:{line}" if line else shown

    def _file_suffix(self, node: Node) -> str:
        if node.kind == "function" and node.call_file and node.call_line:
            return f"  call {self._loc(node.call_file, node.call_line)}"
        if not node.file:
            return ""
        return f"  {self._loc(node.file, node.line)}"

    def def_line(self, node: Node) -> str:
        if node.kind == "function" and node.call_file and node.call_line and node.file and node.line:
            return self._c(f"def {self._loc(node.file, node.line)}", "dim")
        if node.kind == "component" and node.file and node.line:
            return self._c(f"def {self._loc(node.file, node.line)}", "dim")
        return ""

    def _mark(self, node: Node) -> str:
        if node.executed is True:
            return self._c(" ✔", "green")
        if node.executed is False:
            return self._c(" ·", "dim")
        return ""

    def _source_prefix(self, node: Node) -> str:
        if node.source_expr and node.source_expr != node.name:
            return self._c(node.source_expr + " -> ", "dim")
        return ""

    def label(self, node: Node) -> str:
        if node.kind == "command":
            return self._c(node.name, "bold")
        if node.kind == "function":
            name = f"{node.name}({node.args})" if node.args else f"{node.name}()"
            detail = f"  [{node.detail}]" if node.detail else ""
            return self._source_prefix(node) + self._c(name, "cyan") + self._c(" [function]", "dim") + self._file_suffix(node) + detail + self._mark(node)
        if node.kind == "script":
            detail = f"  [{node.detail}]" if node.detail else ""
            args = f" {truncate(node.args, 200)}" if node.args and node.detail.startswith("python") else ""
            return self._source_prefix(node) + self._c(node.name + args, "blue") + self._c(" [script]", "dim") + self._file_suffix(node) + detail + self._mark(node)
        if node.kind == "component":
            # `cfg` marks the location as the Python line that created the
            # component; the C++ definition, when the debug info gave one, is
            # the node's `def` row.
            call = ""
            if node.call_file:
                call = self._c(f"  cfg {self._loc(node.call_file, node.call_line)}", "dim")
            return self._c(node.name, "cyan") + self._c(" [component]", "dim") + call + self._mark(node)
        if node.kind == "branch":
            return self._c(node.name, "dim") + self._c(self.tag_text(node), "dim") + self._file_suffix(node) + self._mark(node)
        if node.kind == "assign":
            return self._c(f"{node.name} = {truncate(node.detail, 120)}", "green") + self._c(f" [{tag_of(node)}]", "dim") + self._file_suffix(node) + self._mark(node)
        if node.kind == "alias":
            return self._source_prefix(node) + self._c(node.name, "magenta") + self._c(" [alias]", "dim") + f" -> {truncate(node.detail, 80)}" + self._file_suffix(node) + self._mark(node)
        if node.kind == "builtin":
            args = f" {truncate(node.args, 80)}" if node.args else ""
            return self._source_prefix(node) + self._c(node.name + args, "green") + self._c(" [builtin]", "dim") + self._file_suffix(node) + self._mark(node)
        if node.kind == "external":
            args = f" {truncate(node.args, 260)}" if node.args else ""
            detail = f"  [{node.detail}]" if node.detail and node.detail != node.name else ""
            return self._source_prefix(node) + self._c(node.name + args, "yellow") + self._c(" [external]", "dim") + detail + self._file_suffix(node) + self._mark(node)
        if node.kind == "dynamic":
            return self._c(node.name, "magenta") + self._c(" [dynamic]", "dim") + (
                f"  {truncate(node.detail, 120)}" if node.detail else ""
            ) + self._file_suffix(node) + self._mark(node)
        if node.kind == "unresolved":
            return self._source_prefix(node) + self._c(node.name, "red") + self._c(" [unresolved]", "dim") + (
                f"  {node.detail}" if node.detail else ""
            ) + self._file_suffix(node) + self._mark(node)
        if node.kind == "result":
            return self._c(node.name, "red") + self._c(" [failed]", "dim") + (
                f"  {truncate(node.detail, 180)}" if node.detail else ""
            )
        return self._c(node.name, self._kind_color(node.kind))

    def time_suffix(self, node: Node) -> str:
        if node.time is None or node.time < self.min_time:
            return ""
        text = f"  {'t=' if self.ascii else '⏱ '}{format_seconds(node.time)}"
        share = 0.0
        if self.total_time:
            share = 100.0 * node.time / self.total_time
            if share >= 1:
                text += f" {share:.0f}%"
        if node.count > 1:
            text += f" ×{node.count}"
        return self._c(text, "red" if share >= 30 else "yellow" if share >= 10 else "dim")

    def hotspot_lines(self, trace: "TraceData", limit: int) -> list[str]:
        lines = []
        for seconds, count, cmd, file, line in trace.hotspots(limit, self.min_time):
            share = f"{100.0 * seconds / self.total_time:>4.0f}%" if self.total_time else ""
            times = f" ×{count}" if count > 1 else ""
            where = f"  {self._short_path(file)}" if file else ""
            if file and line:
                where += f":{line}"
            lines.append(f"  {format_seconds(seconds):>8} {share}{times}  {truncate(cmd, 90)}{where}")
        return lines

    @staticmethod
    def shown_tag(node: Node) -> str:
        """Control-flow keywords already name the node, so only tag the others."""
        tag = tag_of(node)
        if node.kind == "branch" and tag not in ("substitution", "block"):
            return ""
        return tag

    def tag_text(self, node: Node) -> str:
        tag = self.shown_tag(node)
        return f" [{tag}]" if tag else ""

    def legend_lines(self) -> list[str]:
        tags = [t for t in TAG_INFO if t in self.tags_seen]
        return [f"  [{t}]".ljust(18) + TAG_INFO[t] for t in tags]

    def render_ascii(self, node: Node) -> None:
        print()
        self._render_node(node, "", True, 0)

    def _render_node(self, node: Node, prefix: str, last: bool, depth: int) -> None:
        cap = self.cap if self.cap is not None else self.max_nodes
        if self.emitted >= cap:
            if self.emitted == cap:
                print(prefix + ("`-- " if self.ascii else "└─ ") + self._c("... output truncated ...", "dim"))
                self.emitted += 1
            return
        if self.shown_tag(node):
            self.tags_seen.add(self.shown_tag(node))
        if depth == 0:
            print(self.label(node) + self.time_suffix(node))
        else:
            connector = "`-- " if self.ascii else ("└─ " if last else "├─ ")
            print(prefix + connector + self.label(node) + self.time_suffix(node))
        self.emitted += 1
        definition = self.def_line(node)
        if definition:
            pad = prefix + ("    " if last else ("|   " if self.ascii else "│   "))
            print(pad + "  " + definition)
        if node.truncated and depth > 0:
            return
        children = [edge for edge in node.children if not edge.target.hidden]
        if depth >= self.max_depth and children:
            child_prefix = prefix + ("    " if last else "|   ") if self.ascii else prefix + ("    " if last else "│   ")
            print(child_prefix + self._c("... max depth ...", "dim"))
            return
        child_prefix = prefix + ("    " if last else ("|   " if self.ascii else "│   "))
        for index, edge in enumerate(children):
            # Give each later sibling a fair share of the remaining node
            # budget so one huge subtree cannot hide the rest of the workflow.
            saved = self.cap
            share = max(12, (cap - self.emitted) // (len(children) - index))
            self.cap = min(cap, self.emitted + share)
            self._render_node(
                edge.target,
                child_prefix,
                index == len(children) - 1,
                depth + 1,
            )
            self.cap = saved

    def render_mermaid(self, node: Node) -> None:
        lines = ["flowchart TD"]
        counter = [0]

        def esc(text: str) -> str:
            return text.replace('"', "'").replace("\n", " ")

        def emit(current: Node) -> str:
            node_id = f"n{counter[0]}"
            counter[0] += 1
            if current.kind == "command":
                label = current.name
            else:
                label = self.label(current)
                # Strip ANSI if present.
                label = re.sub(r"\033\[[0-9;]*m", "", label)
            lines.append(f'    {node_id}["{esc(label)}"]')
            for edge in current.children:
                child_id = emit(edge.target)
                lines.append(f"    {node_id} --> {child_id}")
            return node_id

        emit(node)
        print("\n".join(lines))

    def to_json(self, node: Node) -> dict[str, Any]:
        return {
            "kind": node.kind,
            "name": node.name,
            "detail": node.detail,
            "file": node.file,
            "line": node.line,
            "args": node.args,
            "executed": node.executed,
            "truncated": node.truncated,
            "time": node.time,
            "self_time": node.self_time,
            "count": node.count,
            "children": [self.to_json(edge.target) for edge in node.children],
        }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def shflow_version() -> str:
    """Return the version declared in shflow.sh, the single source of truth."""
    candidates = [Path(__file__).resolve().with_name("shflow.sh")]
    home = os.environ.get("SHFLOW_HOME")
    if home:
        candidates.append(Path(home) / "shflow.sh")
    for path in candidates:
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        match = re.search(r"^\s*SHFLOW_VERSION=(\S+)", text, re.MULTILINE)
        if match:
            return match.group(1).strip("'\"")
    return os.environ.get("SHFLOW_VERSION", "unknown")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="shflow")
    parser.add_argument("--version", action="version", version=f"shflow {shflow_version()}")
    sub = parser.add_subparsers(dest="command", required=True)
    analyze = sub.add_parser("analyze", help="analyze a captured snapshot")
    analyze.add_argument("--snapshot", required=True)
    analyze.add_argument("--format", choices=("ascii", "mermaid", "json"), default="ascii")
    analyze.add_argument("--depth", type=int, default=8)
    analyze.add_argument("--max-nodes", type=int, default=250)
    analyze.add_argument("--no-color", action="store_true")
    analyze.add_argument("--ascii", action="store_true")
    analyze.add_argument("--trace", action="store_true")
    analyze.add_argument("--verbose", action="store_true")
    analyze.add_argument("--show-builtins", action="store_true")
    analyze.add_argument("--executed-only", action="store_true", help="show only paths confirmed by the trace")
    analyze.add_argument("--all", dest="show_all", action="store_true", help="with --trace, include unexecuted static branches")
    analyze.add_argument("--hide-functions", action="append", default=[], metavar="NAMES", help="comma-separated function or Gaudi component names/classes/globs to hide with their subtrees (repeatable), e.g. InputArgs,WriteShell,Ath*Seq")
    analyze.add_argument("--main-flow", action="store_true", help="show only function calls, script sourcing and script execution")
    analyze.add_argument("--no-python", action="store_true", help="do not follow Python commands/scripts")
    analyze.add_argument(
        "--no-gaudi",
        action="store_true",
        help="do not add the Gaudi/Athena C++ component workflow parsed from auditor messages",
    )
    analyze.add_argument(
        "--no-cpp",
        action="store_true",
        help="do not look up C++ definition locations from the release debug info (component `def` rows)",
    )
    analyze.add_argument("--no-assignments", action="store_true", help="hide captured argument values")
    analyze.add_argument("--no-timing", action="store_true", help="hide per-node wall-clock times and the hotspot summary")
    analyze.add_argument("--min-time", type=float, default=0.001, metavar="SEC", help="hide node times below SEC seconds")
    analyze.add_argument("--hotspots", type=int, default=8, metavar="N", help="list the N slowest commands by exclusive time (0 disables)")
    analyze.add_argument("--output", metavar="FILE", help="save command stdout+stderr to FILE (requires --trace)")
    analyze.add_argument("--show-output", type=int, default=0, metavar="N", help="show the last N lines of command output")
    analyze.add_argument("--tui", action="store_true", help="show the result in an interactive 5-tab terminal UI instead of text")
    analyze.add_argument("--no-lsp", action="store_true")
    analyze.add_argument("--lsp-server")
    analyze.add_argument("--lsp-calls", dest="lsp_calls", action="store_true", default=None)
    analyze.add_argument("--no-lsp-calls", dest="lsp_calls", action="store_false")
    return parser


def load_command_output(snapshot_dir: str) -> Optional[str]:
    combined_path = Path(snapshot_dir) / "command.combined"
    if not combined_path.exists():
        return None
    text = read_text(combined_path)
    # Belt-and-braces: never let xtrace/TRAPDEBUG records leak into the
    # command-output file, even if a shell instrumentation path misbehaves.
    filtered = [
        line
        for line in text.splitlines()
        if not re.match(r"^(?:\+.*:\d+:|#SHFLOW:)", line)
    ]
    if len(filtered) != len(text.splitlines()):
        text = "\n".join(filtered) + ("\n" if text.endswith("\n") else "")
    return text


def emit_command_output(
    args: argparse.Namespace,
    snapshot: Snapshot,
    allow_stdout: bool = True,
    screen: bool = True,
) -> None:
    """Save or print the captured output.

    ``screen=False`` is used after the TUI closes: the Output tab already
    showed the text, so ``--output -`` and ``--show-output`` must not dump it
    to the terminal again.  A file destination (``--output FILE``) still
    applies.
    """
    combined_path = Path(args.snapshot) / "command.combined"
    if not combined_path.exists():
        if args.output or args.show_output:
            print("shflow: no command output captured (use --trace)", file=sys.stderr)
        return
    text = load_command_output(args.snapshot) or ""
    if args.output:
        if args.output == "-":
            if not allow_stdout:
                print("shflow: --output - is only supported for ASCII output", file=sys.stderr)
            elif screen:
                print(text, end="" if text.endswith("\n") else "\n")
        else:
            try:
                Path(args.output).write_text(text, encoding="utf-8")
                print(f"shflow: command output saved to {args.output}", file=sys.stderr)
            except OSError as exc:
                print(f"shflow: could not write {args.output}: {exc}", file=sys.stderr)
    if args.show_output > 0:
        lines = text.splitlines()
        if not allow_stdout:
            print("shflow: --show-output is only supported for ASCII output", file=sys.stderr)
        elif screen:
            print()
            count = min(args.show_output, len(lines))
            print(f"--- command output (last {count} lines) ---")
            for line in lines[-count:]:
                print(line)
            print("--- end command output ---")


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command != "analyze":
        parser.error("unknown command")
    if not TS_AVAILABLE:
        print(
            "shflow: Tree-sitter is not available. Install requirements.txt.\n"
            f"  {TS_ERROR}",
            file=sys.stderr,
        )
        return 2

    snapshot = Snapshot(args.snapshot)
    trace = None
    if args.trace:
        trace_path = Path(args.snapshot) / "trace.log"
        trace = TraceData.load(trace_path, snapshot)

    lsp = LSPManager(
        snapshot,
        server_override=args.lsp_server,
        no_lsp=args.no_lsp,
        verbose=args.verbose,
    )
    use_lsp_calls = args.lsp_calls
    if use_lsp_calls is None:
        use_lsp_calls = snapshot.shell == "zsh"
    analyzer = Analyzer(
        snapshot,
        trace=trace,
        lsp=lsp,
        max_depth=args.depth,
        max_nodes=args.max_nodes,
        show_builtins=args.show_builtins,
        use_lsp_calls=use_lsp_calls,
        executed_only=args.executed_only or (trace is not None and not args.show_all),
        show_assignments=not args.no_assignments,
        follow_python=not args.no_python,
    )
    root = analyzer.analyze()
    # The Gaudi runtime (Athena C++ components) is reported by auditors in the
    # command output; append it under the script that ran the framework.
    if (
        trace is not None
        and not args.no_gaudi
        and os.environ.get("SHFLOW_NO_GAUDI") != "1"
    ):
        output_text = load_command_output(args.snapshot)
        if output_text:
            gaudi_run = parse_gaudi_output(output_text)
            if gaudi_run is not None:
                host = find_gaudi_host(root)
                group = build_gaudi_nodes(gaudi_run)
                # Before attaching: link components to their Python
                # configuration lines and C++ definitions, matching against
                # the host tree only.  The C++ lookup reads the release
                # debug info (dbg builds); SHFLOW_CPP_SRC resolves the file
                # against a local checkout.
                lib_dirs: list[str] = []
                if not args.no_cpp and os.environ.get("SHFLOW_NO_CPP") != "1":
                    lib_dirs = [
                        d for d in (snapshot.variables.get("LD_LIBRARY_PATH") or "").split(":") if d
                    ]
                cpp_roots = [
                    os.path.expanduser(p)
                    for p in os.environ.get("SHFLOW_CPP_SRC", "").split(":")
                    if p
                ]
                link_gaudi_sources(host, group, lib_dirs, cpp_roots)
                sequence = analyzer._py_trace_sequence() or []
                if not place_gaudi_nodes(root, group, sequence):
                    host.add(group, "branch")
                analyzer.node_count = count_nodes(root)
            elif gaudi_ran_in_output(output_text):
                # Gaudi ran but reported nothing: the job options did not
                # enable the auditors that carry the C++ workflow.
                place_gaudi_hint(root, analyzer._py_trace_sequence() or [])
                analyzer.node_count = count_nodes(root)
    hidden_patterns = [
        item.strip() for value in args.hide_functions for item in value.split(",") if item.strip()
    ]
    if hidden_patterns:
        hide_functions(root, hidden_patterns)
        analyzer.node_count = count_nodes(root)
    if args.main_flow:
        root = main_flow(root)[0]
        analyzer.node_count = count_nodes(root)
        analyzer.dynamic_count = 0
        analyzer.unresolved_count = sum(
            1 for _ in iter_nodes(root) if _.kind == "unresolved"
        )

    total_time = None
    if trace is not None and not args.no_timing:
        total_time = trace.total_time()
        if total_time is not None:
            annotate_times(root, trace)
            root.time = total_time

    root_path = snapshot.variables.get("ATLAS_LOCAL_ROOT_BASE") or snapshot.cwd
    renderer = Renderer(
        color=not args.no_color,
        ascii_only=args.ascii,
        max_depth=args.depth,
        max_nodes=args.max_nodes,
        root=root_path,
    )

    if args.tui:
        if args.format != "ascii":
            print("shflow: --tui cannot be combined with --format json/mermaid", file=sys.stderr)
            lsp.close()
            return 2
        if not (sys.stdout.isatty() and sys.stdin.isatty()):
            print("shflow: --tui needs a terminal; falling back to text output", file=sys.stderr)
            args.tui = False

    if args.tui:
        try:
            from shflow_tui import ShflowApp
        except ImportError as exc:
            print(f"shflow: --tui needs the 'textual' package (run Build-env.sh): {exc}", file=sys.stderr)
            lsp.close()
            return 2
        renderer.total_time = total_time
        renderer.min_time = args.min_time
        renderer.elide_files = False
        rows = trace.hotspots(500, 0.0) if trace is not None and total_time is not None else []
        renderer.set_common_prefix(root, [row[3] for row in rows if row[3]])
        ShflowApp(
            root=root,
            renderer=renderer,
            hotspots=rows,
            total_time=total_time,
            output=load_command_output(args.snapshot),
            title=f"{snapshot.shell} {snapshot.shell_version}  ·  LSP {lsp.backend if lsp.started and not lsp.disabled else 'unavailable'}  ·  trace {'on' if trace is not None else 'off'}",
            command=read_text(Path(args.snapshot) / "command.txt").strip(),
            expand_depth=min(args.depth, 4),
        ).run()
        lsp.close()
        # The Output tab already displayed the text; do not reprint it to the
        # terminal after quitting.  --output FILE still saves it.
        emit_command_output(args, snapshot, allow_stdout=True, screen=False)
        return 0

    if args.format == "json":
        print(json.dumps(renderer.to_json(root), indent=2))
        emit_command_output(args, snapshot, allow_stdout=False)
        lsp.close()
        return 0

    if args.format == "mermaid":
        renderer.render_mermaid(root)
        emit_command_output(args, snapshot, allow_stdout=False)
        lsp.close()
        return 0

    trace_label = "on" if trace is not None else "off"
    lsp_label = lsp.backend if lsp.started and not lsp.disabled else "unavailable"
    print(
        renderer._c("shflow", "bold")
        + renderer._c(
            f"  ·  {snapshot.shell} {snapshot.shell_version}  ·  LSP {lsp_label}  ·  trace {trace_label}",
            "dim",
        )
    )
    renderer.total_time = total_time
    renderer.min_time = args.min_time
    hotspot_files = (
        [row[3] for row in trace.hotspots(args.hotspots, args.min_time) if row[3]]
        if trace is not None and total_time is not None and args.hotspots > 0 else []
    )
    renderer.set_common_prefix(root, hotspot_files)
    if renderer.common_prefix:
        print(renderer._c(f"…  =  {renderer.common_prefix}", "dim"))
    for index, prefix in enumerate(renderer.extra_prefixes, start=2):
        print(renderer._c(f"…{index}  =  {prefix}", "dim"))
    renderer.render_ascii(root)
    print()
    print(
        renderer._c(
            f"{analyzer.node_count} nodes  ·  {analyzer.dynamic_count} dynamic  ·  "
            f"{analyzer.unresolved_count} unresolved"
            + ("  ·  truncated" if analyzer.truncated else ""),
            "dim",
        )
    )
    if renderer.tags_seen:
        print(renderer._c("legend", "bold"))
        for row in renderer.legend_lines():
            print(renderer._c(row, "dim"))
        print()
    if total_time is not None and args.hotspots > 0:
        rows = renderer.hotspot_lines(trace, args.hotspots)
        if rows:
            print(renderer._c(f"hotspots (exclusive time per command)  ·  total {format_seconds(total_time)}", "bold"))
            for row in rows:
                print(row)
            if trace.hotspot_folded:
                print(renderer._c(
                    f"  {trace.hotspot_folded} traced command(s) without a source file (child shells) "
                    "are folded into the previous command", "dim"))
            print()
    emit_command_output(args, snapshot, allow_stdout=True)
    lsp.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
