#!/usr/bin/env python
"""Run a Python script or module while recording which source lines execute.

Used by `shflow --trace`: the shell wrapper runs `python script.py args` as
`python shflow_pytrace.py script.py args` and `python -m mod args` as
`python shflow_pytrace.py -m mod args`. Executed (file, line) pairs are
appended to $SHFLOW_PYTRACE_FILE.  Set SHFLOW_PYTRACE_INCLUDE to a
colon-separated list of files/directories (e.g. a project package inside a
venv's site-packages) to trace them even when they lie under a skipped
interpreter prefix.  Compatible with Python 2.7 and 3.
"""
import os
import runpy
import sys

out = os.environ.get("SHFLOW_PYTRACE_FILE")
module = None
if sys.argv[1] == "-m":
    module = sys.argv[2]
    sys.argv = sys.argv[2:]
    sys.path[0] = os.getcwd()
else:
    script = sys.argv[1]
    sys.argv = sys.argv[1:]
    if not getattr(sys.flags, "isolated", 0):
        sys.path[0] = os.path.dirname(os.path.abspath(script))

_base_prefix = getattr(sys, "base_prefix", sys.prefix)
_base_exec_prefix = getattr(sys, "base_exec_prefix", sys.exec_prefix)
_prefixes = {p for p in (_base_prefix, _base_exec_prefix) if p}
# In a venv, sys.prefix is the venv root.  Skipping the whole root would also
# skip scripts such as venv/bin/rucio-tui, which are exactly the files we want
# to trace.  Skip only the venv's library directories, not its bin/.
for _p in (sys.prefix, sys.exec_prefix):
    if not _p:
        continue
    if _p == _base_prefix or _p == _base_exec_prefix:
        _prefixes.add(_p)
    else:
        _prefixes.add(os.path.join(_p, "lib"))
        _prefixes.add(os.path.join(_p, "lib64"))
skip = tuple(_prefixes)
# The tracer's own hooks (audit/exec/_exit flushing below) run inside the
# traced program; never record this file's lines.
_self = os.path.abspath(__file__)
# Optional opt-in: trace these files/directories even when they lie under a
# skipped prefix (e.g. a project package in a venv's site-packages).
# Colon-separated; a directory covers everything below it, and relative paths
# are taken from the traced command's working directory.  Both the given path
# and its resolved target are kept, so symlinked include entries match the
# file names Python reports.
include = []
for _inc in os.environ.get("SHFLOW_PYTRACE_INCLUDE", "").split(os.pathsep):
    if _inc:
        _p = os.path.abspath(os.path.expanduser(_inc))
        if _p not in include:
            include.append(_p)
        _r = os.path.realpath(_p)
        if _r not in include:
            include.append(_r)
seen = set()
# First-execution order: shflow uses it to tell which file a dynamic call
# such as runpy.run_path(...) started executing right after its call site.
order = []


def _record(name, line):
    key = (name, line)
    if key not in seen:
        seen.add(key)
        order.append(key)


def local_trace(frame, event, arg):
    if event == "line":
        _record(frame.f_code.co_filename, frame.f_lineno)
    return local_trace


def _included(name):
    for prefix in include:
        if name == prefix or name.startswith(prefix + os.sep):
            return True
    return False


def global_trace(frame, event, arg):
    name = frame.f_code.co_filename
    if name.startswith("<") or name == _self:
        return None
    if name.startswith(skip) and not _included(name):
        if not include or not _included(os.path.realpath(name)):
            return None
    _record(name, frame.f_lineno)
    return local_trace


written = 0
dumped = False


def dump():
    global written, dumped
    if not out or (dumped and written >= len(order)):
        return
    with open(out, "a") as handle:
        # Marker for shflow: the entries below are in first-execution order
        # (older logs were a sorted set, which carries no such order).
        handle.write("# order: execution\n")
        for name, line in order[written:]:
            handle.write("%s\t%d\n" % (os.path.abspath(name), line))
        written = len(order)
        dumped = True


def _flush():
    try:
        dump()
    except Exception:
        pass


# A script that replaces itself via os.exec* (e.g. rucio-tui hands its
# arguments over with os.execvp("rucio", ...)) never reaches the finally
# block below, so flush the trace first.  Python 3.8+ reports every os.exec*
# call through the "os.exec" audit event; older versions get wrapped.
if hasattr(sys, "addaudithook"):
    def _audit(event, args):
        if event == "os.exec":
            _flush()

    sys.addaudithook(_audit)
else:
    def _wrap_exec(func):
        def wrapper(*args, **kwargs):
            _flush()
            return func(*args, **kwargs)
        return wrapper

    for _name in ("execl", "execle", "execlp", "execlpe",
                  "execv", "execve", "execvp", "execvpe"):
        if hasattr(os, _name):
            setattr(os, _name, _wrap_exec(getattr(os, _name)))

# os._exit skips the finally block too.
_real_exit = os._exit


def _exit_hook(code):
    _flush()
    _real_exit(code)


os._exit = _exit_hook

try:
    import threading

    threading.settrace(global_trace)
except Exception:
    pass
sys.settrace(global_trace)
try:
    if module is not None:
        runpy.run_module(module, run_name="__main__", alter_sys=True)
    else:
        runpy.run_path(script, run_name="__main__")
finally:
    sys.settrace(None)
    dump()
