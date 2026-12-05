#!/usr/bin/env python
"""Run a Python script or module while recording which source lines execute.

Used by `shflow --trace`: the shell wrapper runs `python script.py args` as
`python shflow_pytrace.py script.py args` and `python -m mod args` as
`python shflow_pytrace.py -m mod args`. Executed (file, line) pairs are
appended to $SHFLOW_PYTRACE_FILE. Compatible with Python 2.7 and 3.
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


def global_trace(frame, event, arg):
    name = frame.f_code.co_filename
    if name.startswith("<") or name.startswith(skip):
        return None
    _record(name, frame.f_lineno)
    return local_trace


def dump():
    if not out:
        return
    with open(out, "a") as handle:
        # Marker for shflow: the entries below are in first-execution order
        # (older logs were a sorted set, which carries no such order).
        handle.write("# order: execution\n")
        for name, line in order:
            handle.write("%s\t%d\n" % (os.path.abspath(name), line))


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
