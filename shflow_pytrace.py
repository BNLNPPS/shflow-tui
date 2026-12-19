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

# cppyy boundary tracing; imported before sys.path[0] is replaced below.
cpp = None
if hasattr(sys, "monitoring"):
    import shflow_cpp as cpp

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

# Per-line first/last monotonic timestamps and the currently executing
# (file, line) marker.  The analyzer uses these to place C++ calls at the
# position they really ran in the workflow tree; the marker is also read by
# the Frida native hook from shared memory.
line_times = {}
line_stacks = {}
file_ids = {}
file_list = []
tokens = {}
_marker = None
_last_marker = None
import time

if hasattr(time, "monotonic"):
    _now = time.monotonic
else:
    _now = time.time


def _file_id(name):
    key = name if os.path.isabs(name) else os.path.abspath(name)
    fid = file_ids.get(key)
    if fid is None:
        fid = len(file_list)
        file_ids[key] = fid
        file_list.append(key)
    return fid


def _set_marker(name, line):
    global _last_marker
    if _marker is None:
        return
    key = (name, line)
    token = tokens.get(key)
    if token is None:
        token = (_file_id(name) << 20) | (int(line) & 0xfffff)
        tokens[key] = token
    if token != _last_marker:
        try:
            _marker.value = token
        except Exception:
            return
        _last_marker = token


def _record(name, line, frame=None):
    key = (name, line)
    if key not in seen:
        seen.add(key)
        order.append(key)
        if frame is not None:
            frames = []
            outer = frame.f_back
            while outer is not None and len(frames) < 24:
                code = outer.f_code
                cname = code.co_filename
                if not cname.startswith("<"):
                    frames.append([cname if os.path.isabs(cname) else os.path.abspath(cname),
                                   code.co_firstlineno, code.co_name, outer.f_lineno])
                outer = outer.f_back
            line_stacks[key] = frames
    ts = _now()
    rec = line_times.get(key)
    if rec is None:
        line_times[key] = [ts, ts]
    else:
        rec[1] = ts
    _set_marker(name, line)


def local_trace(frame, event, arg):
    if event == "line":
        _record(frame.f_code.co_filename, frame.f_lineno, frame)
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
    _record(name, frame.f_lineno, frame)
    return local_trace


def _write_lines():
    if not out or not line_times:
        return
    import json

    rows = []
    for (name, line), (first, last) in line_times.items():
        rows.append([name if os.path.isabs(name) else os.path.abspath(name),
                     line, first, last])
    stacks = []
    for (name, line), frames in line_stacks.items():
        stacks.append([name if os.path.isabs(name) else os.path.abspath(name), line, frames])
    path = "%s.pyline.%d.json" % (out, os.getpid())
    tmp = path + ".tmp"
    with open(tmp, "w") as handle:
        json.dump({"files": file_list, "lines": rows, "stacks": stacks}, handle)
    os.rename(tmp, path)


written = 0
dumped = False


def dump():
    global written, dumped
    if not out or (dumped and written >= len(order)):
        return
    _write_lines()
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
# Under shflow_frida.py: wait until the native hook is in place.
sync = os.environ.pop("SHFLOW_FRIDA_GO", None)


def handshake(say, expect):
    import time
    open(os.path.join(sync, say), "w").close()
    until = time.time() + 120
    while not os.path.exists(os.path.join(sync, expect)) and time.time() < until:
        time.sleep(0.02)


if sync:
    globals()["_marker"] = None
    try:
        import ctypes

        _marker_buf = ctypes.c_int(0)
        globals()["_marker_buf"] = _marker_buf
        globals()["_marker"] = _marker_buf
        with open(os.path.join(sync, "marker"), "w") as _handle:
            _handle.write(str(ctypes.addressof(_marker_buf)))
    except Exception:
        globals()["_marker"] = None
    handshake("ready", "go")
sys.settrace(global_trace)
if cpp:
    cpp.start(out, skip)
try:
    if module is not None:
        runpy.run_module(module, run_name="__main__", alter_sys=True)
    else:
        runpy.run_path(script, run_name="__main__")
finally:
    sys.settrace(None)
    if cpp:
        cpp.stop()
    dump()
    if sync:
        handshake("done", "dumped")
