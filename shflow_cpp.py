"""C++ layers for shflow --trace (Athena / cppyy).

start()/stop() run inside the traced job (needs Python 3.12+, sys.monitoring)
and record cppyy calls. attach() runs in shflow's analyzer and grafts those
calls, plus Frida native C++ calls and PerfMonMT per-component CPU costs, onto
the workflow tree at the position where they really executed.
"""
import glob
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tarfile
import threading
import time

_EVENTS_PER_FLUSH = 5.0  # seconds; keeps data if the job crashes or a fork _exits
_stats, _stack, _lock = {}, threading.local(), threading.Lock()
_out, _skip, _tool, _last = None, (), None, 0.0
_known = {}  # call site -> (name, signatures, line); building these is slow


def _is_cpp(fn):
    kind = type(fn).__name__
    if kind in ("CPPOverload", "TemplateProxy"):
        return True
    # constructing a bound C++ class (not a Python subclass of one)
    # cppyy names its metaclasses per class, so test the class, not its type
    return (isinstance(fn, type) and hasattr(fn, "__cpp_name__")
            and str(getattr(fn, "__module__", "")).startswith("cppyy"))


def _describe(fn):
    """(qualified C++ name, signatures)."""
    if isinstance(fn, type):
        name = getattr(fn, "__cpp_name__", fn.__name__)
        return "%s::%s" % (name, name.split("::")[-1]), []
    sigs = [s for s in (getattr(fn, "__doc__", None) or "").splitlines() if s.strip()]
    found = re.search(r"((?:\w+(?:<[^()]*>)?::)*~?\w+)\(", sigs[0]) if sigs else None
    return (found.group(1) if found else getattr(fn, "__name__", "?")), sigs[:6]


def _line(code, offset):
    for start, end, line in code.co_lines():
        if start <= offset < end:
            return line or code.co_firstlineno
    return code.co_firstlineno


def _call_stack():
    """Python call stack at a cppyy call (innermost frame first)."""
    frames = []
    try:
        frame = sys._getframe(2)
    except ValueError:
        return frames
    while frame is not None and len(frames) < 64:
        code = frame.f_code
        name = code.co_filename
        if not name.startswith("<"):
            frames.append([name if os.path.isabs(name) else os.path.abspath(name),
                           code.co_firstlineno, code.co_name, frame.f_lineno])
        frame = frame.f_back
    return frames


def _on_call(code, offset, fn, arg0):
    name = code.co_filename
    if name.startswith("<") or name.startswith(_skip) or "/cppyy/" in name:
        return sys.monitoring.DISABLE  # fixed per code object, so safe
    if _is_cpp(fn):
        if not hasattr(_stack, "calls"):
            _stack.calls = []
        _stack.calls.append((code, offset, fn, time.monotonic(), _call_stack()))


def _on_return(code, offset, fn, arg0):
    global _last
    calls = getattr(_stack, "calls", None)
    if not calls or calls[-1][0] is not code or calls[-1][1] != offset:
        return
    _, _, target, began, stack = calls.pop()
    now = time.monotonic()
    site = (code, offset, getattr(target, "__name__", None),
            type(getattr(target, "__self__", None)))
    if site not in _known:
        _known[site] = _describe(target) + (_line(code, offset),)
    cpp, sigs, line = _known[site]
    thread = threading.current_thread()
    key = (os.path.abspath(code.co_filename), code.co_firstlineno,
           code.co_name, line, cpp)
    with _lock:
        rec = _stats.get(key)
        if rec is None:
            rec = {"count": 0, "time": 0.0, "sigs": sigs, "threads": [],
                   "first": began, "last": now, "stack": stack}
            _stats[key] = rec
        else:
            if "first" not in rec or began < rec["first"]:
                rec["first"] = began
            if not rec.get("stack") and stack:
                rec["stack"] = stack
        rec["count"] += 1
        rec["time"] += now - began
        rec["last"] = now
        if thread is not threading.main_thread() and thread.name not in rec["threads"]:
            rec["threads"].append(thread.name)
        if now - _last > _EVENTS_PER_FLUSH:
            _last = now
            _write()


def _write():
    if not _out:
        return
    path = "%s.cpp.%d.json" % (_out, os.getpid())
    with open(path + ".tmp", "w") as handle:
        json.dump([list(k) + [v] for k, v in _stats.items()], handle)
    os.replace(path + ".tmp", path)


def _after_fork():
    global _lock
    _lock = threading.Lock()
    _stats.clear()  # the parent reports its own calls


def start(out, skip):
    global _out, _skip, _tool, _last
    mon = sys.monitoring
    _tool = next((i for i in (3, 4, 2, 5) if mon.get_tool(i) is None), None)
    if not out or _tool is None:
        return
    _out, _skip, _last = out, tuple(skip) + (__file__,), time.monotonic()
    os.register_at_fork(after_in_child=_after_fork)
    mon.use_tool_id(_tool, "shflow")
    mon.register_callback(_tool, mon.events.CALL, _on_call)
    mon.register_callback(_tool, mon.events.C_RETURN, _on_return)
    mon.register_callback(_tool, mon.events.C_RAISE, _on_return)
    mon.set_events(_tool, mon.events.CALL)


def stop():
    if _out:
        sys.monitoring.set_events(_tool, 0)
        with _lock:
            _write()


# ---- analyzer side ----------------------------------------------------------

def _load_calls(snapshot_dir):
    merged = {}
    for path in glob.glob(os.path.join(glob.escape(snapshot_dir), "pytrace.log.cpp.*.json")):
        try:
            with open(path) as handle:
                rows = json.load(handle)
        except (OSError, ValueError):
            continue
        for row in rows:
            key, rec = tuple(row[:5]), dict(row[5])
            old = merged.get(key)
            if old:
                old["count"] += rec.get("count", 0)
                old["time"] += rec.get("time", 0.0)
                old["threads"] = sorted(set(old.get("threads", [])) | set(rec.get("threads", [])))
                for field, pick in (("first", min), ("last", max)):
                    if rec.get(field) is not None:
                        old[field] = pick(old[field], rec[field]) if old.get(field) is not None else rec[field]
                if not old.get("stack") and rec.get("stack"):
                    old["stack"] = rec["stack"]
                if not old.get("sigs") and rec.get("sigs"):
                    old["sigs"] = rec["sigs"]
            else:
                rec.setdefault("threads", [])
                merged[key] = rec
    return merged


def _load_pylines(snapshot_dir):
    """Per-line monotonic timestamps and per-pid marker file tables."""
    times = {}
    file_first = {}
    pid_files = {}
    stacks = {}
    for path in glob.glob(os.path.join(glob.escape(snapshot_dir), "pytrace.log.pyline.*.json")):
        match = re.search(r"\.pyline\.(\d+)\.json$", path)
        pid = match.group(1) if match else "0"
        try:
            with open(path) as handle:
                data = json.load(handle)
        except (OSError, ValueError):
            continue
        fl = [os.path.abspath(p) for p in data.get("files", [])]
        pid_files[pid] = fl
        for row in data.get("lines", []):
            if len(row) < 4:
                continue
            f, line, first, last = row[0], int(row[1]), float(row[2]), float(row[3])
            key = (os.path.abspath(f), line)
            rec = times.get(key)
            if rec is None:
                times[key] = [first, last]
            else:
                if first < rec[0]:
                    rec[0] = first
                if last > rec[1]:
                    rec[1] = last
        for row in data.get("stacks", []):
            if len(row) < 3:
                continue
            key = (os.path.abspath(row[0]), int(row[1]))
            stacks.setdefault(key, row[2])
    for (f, _line), (first, _last) in times.items():
        if f not in file_first or first < file_first[f]:
            file_first[f] = first
    return times, file_first, pid_files, stacks


def _load_py_order(snapshot_dir):
    """Fallback execution order from pytrace.log for older snapshots."""
    order = {}
    index = 0
    log = os.path.join(snapshot_dir, "pytrace.log")
    try:
        with open(log, errors="replace") as handle:
            rows = handle.read().splitlines()
    except OSError:
        return order
    for row in rows:
        row = row.rstrip("\n")
        if not row or row.startswith("#"):
            continue
        name, _, line = row.rpartition("\t")
        if name and line.isdigit():
            key = (os.path.abspath(name), int(line))
            if key not in order:
                order[key] = index
            index += 1
    return order


def _perfmon_files(snapshot_dir, cwd):
    explicit = os.environ.get("SHFLOW_PERFMON")
    if explicit:
        return sorted(glob.glob(os.path.join(cwd, explicit)))
    try:  # only files written by this run
        began = os.path.getmtime(os.path.join(snapshot_dir, "command.txt"))
    except OSError:
        return []
    found = glob.glob(os.path.join(glob.escape(cwd), "perfmonmt*.json*"))
    return sorted(p for p in found if os.path.getmtime(p) >= began)


def _read_perfmon(path):
    if path.endswith((".tar.gz", ".tgz")):
        with tarfile.open(path) as tar:
            member = next(m for m in tar.getmembers() if m.name.endswith(".json"))
            return json.load(tar.extractfile(member))
    with open(path) as handle:
        return json.load(handle)


def _walk(node):
    yield node
    for edge in node.children:
        yield from _walk(edge.target)


def _load_native(snapshot_dir):
    """Merge every thread's and process's Frida call tree: name -> record."""
    tree = {}
    for path in glob.glob(os.path.join(glob.escape(snapshot_dir), "pytrace.log.native.*.json")):
        match = re.search(r"\.native\.(\d+)\.json$", path)
        pid = match.group(1) if match else "0"
        try:
            with open(path) as handle:
                data = json.load(handle)
        except (OSError, ValueError):
            continue
        if data.get("failed") or data.get("skipped") or data.get("full"):
            print("shflow: C++ hook: %d functions not hookable, %d over SHFLOW_CPP_MAX%s"
                  % (data.get("failed", 0), data.get("skipped", 0),
                     ", call tree full" if data.get("full") else ""),
                  file=sys.stderr)
        names = data.get("names", [])
        infos = data.get("infos", [])
        where, thread = {}, {}
        for row in data.get("rows", []):
            if len(row) < 5:
                continue
            index, parent, fn, count, ns = row[:5]
            marker = row[5] if len(row) > 5 else 0
            first_ns = row[6] if len(row) > 6 else 0
            last_ns = row[7] if len(row) > 7 else 0
            if fn < 0:  # per-thread root
                where[index], thread[index] = tree, index
                continue
            if parent not in where:
                continue
            thread[index] = thread[parent]
            name = names[fn] if 0 <= fn < len(names) else "?"
            info = infos[fn] if 0 <= fn < len(infos) else None
            rec = where[parent].get(name)
            if rec is None:
                rec = {"count": 0, "ns": 0, "threads": set(), "kids": {},
                       "first_ns": None, "last_ns": None, "marker": 0,
                       "pid": pid, "info": info}
                where[parent][name] = rec
            rec["count"] += count
            rec["ns"] += ns
            rec["threads"].add((path, thread[index]))
            if first_ns:
                if rec["first_ns"] is None or first_ns < rec["first_ns"]:
                    rec["first_ns"] = first_ns
                    rec["marker"] = marker
                    rec["pid"] = pid
                    if info is not None:
                        rec["info"] = info
            if last_ns and (rec["last_ns"] is None or last_ns > rec["last_ns"]):
                rec["last_ns"] = last_ns
            if rec["info"] is None and info is not None:
                rec["info"] = info
            where[index] = rec["kids"]
    return tree


# ---- native source location ------------------------------------------------

def _elf_load_vaddr(path):
    """First PT_LOAD virtual address, to turn a Frida module offset into a VMA."""
    try:
        with open(path, "rb") as handle:
            ident = handle.read(16)
            if ident[:4] != b"\x7fELF":
                return 0
            bits = ident[4]
            little = ident[5] != 2
            endian = "<" if little else ">"
            if bits == 2:
                handle.seek(0x20)
                phoff = struct.unpack(endian + "Q", handle.read(8))[0]
                handle.seek(0x36)
                phentsize, phnum = struct.unpack(endian + "HH", handle.read(4))
                fmt = endian + "IIQQQQQQ"
                vaddr_at = 2
                read_size = 56
                hdr = struct.calcsize(fmt)
            elif bits == 1:
                handle.seek(0x1c)
                phoff = struct.unpack(endian + "I", handle.read(4))[0]
                handle.seek(0x2a)
                phentsize, phnum = struct.unpack(endian + "HH", handle.read(4))
                fmt = endian + "IIIIIIII"
                vaddr_at = 2
                read_size = 32
                hdr = struct.calcsize(fmt)
            else:
                return 0
            for index in range(phnum):
                handle.seek(phoff + index * phentsize)
                raw = handle.read(read_size)
                if len(raw) < hdr:
                    break
                values = struct.unpack(fmt, raw[:hdr])
                if values[0] == 1:  # PT_LOAD
                    return values[vaddr_at]
    except (OSError, struct.error):
        return 0
    return 0


def _find_source_file(path, variables):
    if not path or path.startswith("??"):
        return path
    if os.path.isfile(path):
        return os.path.abspath(path)
    roots = []
    for key in ("Athena_DIR",):
        value = (variables or {}).get(key) or os.environ.get(key)
        if value:
            roots.append(os.path.join(value, "src"))
    parts = [part for part in path.split("/") if part]
    for root in roots:
        for start in range(len(parts)):
            candidate = os.path.join(root, *parts[start:])
            if os.path.isfile(candidate):
                return os.path.abspath(candidate)
    return path


def _resolve_source(info, variables, cache):
    """(file, line) of a hooked C++ symbol from its debug information."""
    if not info:
        return None, None
    key = tuple(info[:2])
    if key in cache:
        return cache[key]
    cache[key] = (None, None)
    module, rel = info[0], int(str(info[1]), 0)
    debug_file, debug_line = "", 0
    if len(info) > 3:
        debug_file, debug_line = info[2] or "", int(info[3] or 0)
    file, line = "", 0
    addrs = []
    vma = rel + _elf_load_vaddr(module)
    addrs.append(hex(vma))
    if vma != rel:
        addrs.append(hex(rel))
    exe = shutil.which("addr2line") or shutil.which("eu-addr2line")
    if exe:
        for addr in addrs:
            try:
                raw = subprocess.check_output(
                    [exe, "-f", "-C", "-e", module, addr],
                    stderr=subprocess.DEVNULL, timeout=15,
                ).decode("utf-8", "replace").splitlines()
            except Exception:
                continue
            if len(raw) >= 2:
                candidate, _, number = raw[-1].rpartition(":")
                if candidate and candidate != "??" and number.isdigit() and int(number) > 0:
                    file, line = candidate, int(number)
                    break
    if not file and debug_file and debug_line > 0:
        file, line = debug_file, debug_line
    if file:
        file = _find_source_file(file, variables)
    result = (file or None, line or None)
    cache[key] = result
    return result


# ---- workflow tree placement ----------------------------------------------

class _TreeIndex:
    """Lookup tables for the static workflow tree before C++ nodes are added."""

    def __init__(self, root):
        self.depth = {}
        self.by_file_line = {}
        self.by_call_line = {}
        self.funcs = {}
        self.scripts = {}
        self.static_ids = set()
        self._all_nodes = []
        self._visit(root, 0)

    def _add(self, table, key, node):
        table.setdefault(key, []).append(node)

    def _visit(self, node, depth):
        self.static_ids.add(id(node))
        self._all_nodes.append(node)
        self.depth[id(node)] = depth
        if node.file and node.line:
            self._add(self.by_file_line, (os.path.abspath(node.file), int(node.line)), node)
        if node.call_file and node.call_line:
            self._add(self.by_call_line, (os.path.abspath(node.call_file), int(node.call_line)), node)
        if node.site_file and node.site_line:
            self._add(self.by_call_line, (os.path.abspath(node.site_file), int(node.site_line)), node)
        if node.kind == "function" and node.file:
            short = node.name.split("(")[0].split(".")[-1]
            self._add(self.funcs, (os.path.abspath(node.file), short), node)
        if node.kind == "script" and node.file:
            self._add(self.scripts, os.path.abspath(node.file), node)
        for edge in node.children:
            self._visit(edge.target, depth + 1)

    def find_func(self, path, first, func):
        candidates = self.funcs.get((os.path.abspath(path), func), [])
        best = None
        best_delta = None
        for node in candidates:
            if node.line is None:
                continue
            delta = abs(node.line - int(first))
            if delta <= 10 and (best is None or delta < best_delta):
                best, best_delta = node, delta
        return best

    def find_script(self, path):
        candidates = self.scripts.get(os.path.abspath(path), [])
        if not candidates:
            return None
        return max(candidates, key=lambda n: self.depth.get(id(n), 0))

    def find_enclosing(self, path, line):
        """Deepest static branch/script of `path` starting at or before `line`."""
        target = os.path.abspath(path)
        best = None
        for node in self.static_ids_nodes():
            if node.kind not in ("branch", "script") or not node.file or not node.line:
                continue
            if os.path.abspath(node.file) != target or node.line > line:
                continue
            if best is None or (self.depth.get(id(node), 0), node.line) > (
                    self.depth.get(id(best), 0), best.line):
                best = node
        return best

    def static_ids_nodes(self):
        return getattr(self, "_all_nodes", [])

    def find_stack(self, stack):
        for frame in stack or []:
            if len(frame) < 3:
                continue
            path, first, func = frame[0], frame[1], frame[2]
            line = frame[3] if len(frame) > 3 else None
            if line:
                node = self.find_location(path, line)
                if node is not None:
                    return node
            if func in ("<module>", "<string>"):
                if line:
                    node = self.find_enclosing(path, line)
                    if node is not None:
                        return node
                node = self.find_script(path)
                if node is not None:
                    return node
            node = self.find_func(path, first, func)
            if node is not None:
                return node
            if line and func in ("<module>", "<string>"):
                node = self.find_enclosing(path, line)
                if node is not None:
                    return node
        return None

    def find_location(self, path, line):
        key = (os.path.abspath(path), int(line))
        candidates = self.by_file_line.get(key, [])
        if not candidates:
            candidates = self.by_call_line.get(key, [])
        if not candidates:
            return None
        rank = {"builtin": 5, "external": 5, "assign": 4, "dynamic": 4,
                "unresolved": 4, "branch": 3, "function": 2, "script": 1}
        return max(candidates, key=lambda n: (
            self.depth.get(id(n), 0), rank.get(n.kind, 0)))


def _node_time_getter(index, times, file_first, order, new_times):
    cache = {}
    use_order = not times

    def get(node):
        nid = id(node)
        if nid in new_times:
            return new_times[nid]
        if nid in cache:
            return cache[nid]
        cache[nid] = None
        values = []
        sources = (
            (node.file, node.line),
            (node.site_file, node.site_line),
            (node.call_file, node.call_line),
        )
        for file, line in sources:
            if not file or not line:
                continue
            key = (os.path.abspath(file), int(line))
            if key in times:
                values.append(times[key][0])
            elif use_order and key in order:
                values.append(float(order[key]))
        if node.kind == "script" and node.file:
            value = file_first.get(os.path.abspath(node.file))
            if value is not None:
                values.append(value)
        if not values:
            for edge in node.children:
                if id(edge.target) in index.static_ids:
                    value = get(edge.target)
                    if value is not None:
                        values.append(value)
        result = min(values) if values else None
        cache[nid] = result
        return result

    return get


def _insert_ordered(parent, node, ts, node_time, new_times):
    parent.add(node)
    edge = parent.children.pop()
    if ts is not None:
        new_times[id(node)] = ts
        index = len(parent.children)
        for position, existing in enumerate(parent.children):
            when = node_time(existing.target)
            if when is not None and when > ts:
                index = position
                break
        parent.children.insert(index, edge)
    else:
        parent.children.append(edge)


def _native_detail(rec):
    info = ["%.3g ms" % (rec["ns"] / 1e6)] if rec["ns"] else []
    if len(rec["threads"]) > 1:
        info.append("%d threads" % len(rec["threads"]))
    return "; ".join(info)


def _decode_marker(marker, pid, pid_files):
    if not marker:
        return None
    files = pid_files.get(str(pid))
    if not files:
        return None
    file_id = int(marker) >> 20
    line = int(marker) & 0xfffff
    if 0 <= file_id < len(files):
        return files[file_id], line
    return None


def _native_short_names(tree):
    names = set()

    def walk(branch):
        for name, rec in branch.items():
            names.add(name.split("(")[0])
            walk(rec.get("kids", {}))

    walk(tree)
    return names


def _boundary_enabled(native):
    raw = os.environ.get("SHFLOW_CPP_BOUNDARY")
    if raw is None:
        return not native  # fallback only when Frida produced no native calls
    return raw.strip().lower() not in ("", "0", "false", "no", "off")


def load_perfmon(snapshot_dir, cwd):
    """PerfMonMT component CPU costs as a separate report (not a call tree)."""
    reports = []
    try:
        top = max(0, int(os.environ.get("SHFLOW_PERFMON_TOP", "10")))
    except ValueError:
        top = 10
    order_steps = ["Initialize", "FirstEvent", "Execute", "Finalize"]
    for path in _perfmon_files(snapshot_dir, cwd):
        try:
            levels = _read_perfmon(path)["componentLevel"]
        except Exception as exc:
            print("shflow: no component data in %s: %r (use fullmonmt)" % (path, exc), file=sys.stderr)
            continue
        steps = []
        for step in sorted(levels, key=lambda s: (order_steps.index(s) if s in order_steps else 9, s)):
            comps = sorted(levels[step].items(), key=lambda kv: -kv[1].get("cpuTime", 0))
            rows = []
            for name, metrics in comps[:top]:
                rows.append({
                    "name": str(name),
                    "count": metrics.get("count", "?"),
                    "cpu_ms": float(metrics.get("cpuTime", 0) or 0),
                })
            steps.append({
                "name": str(step),
                "total": len(comps),
                "rows": rows,
                "more": max(0, len(comps) - top),
            })
        reports.append({"name": os.path.basename(path), "path": path, "steps": steps})
    return reports


def attach(root, snapshot_dir, cwd, node_class, variables=None):
    variables = variables or {}
    index = _TreeIndex(root)
    times, file_first, pid_files, stacks = _load_pylines(snapshot_dir)
    order = _load_py_order(snapshot_dir)
    new_times = {}
    node_time = _node_time_getter(index, times, file_first, order, new_times)
    source_cache = {}

    def ordered_add(parent, node, ts):
        _insert_ordered(parent, node, ts, node_time, new_times)

    def fallback_group(name, detail, kind="cpp"):
        parent_node = node_class(kind, name, detail=detail, executed=True)
        ordered_add(root, parent_node, None)
        return parent_node

    def resolve_active(marker, pid, ts):
        if marker:
            location = _decode_marker(marker, pid, pid_files)
            if location:
                node = index.find_location(location[0], location[1])
                if node is not None:
                    return node
                caller_stack = stacks.get((os.path.abspath(location[0]), location[1]))
                if caller_stack:
                    node = index.find_stack(caller_stack)
                    if node is not None:
                        return node
        if ts is not None and times:
            # Without a marker, use the last Python line that had started.
            best, best_when = None, None
            for (file, line), (first, _last) in times.items():
                if first <= ts and (best_when is None or first > best_when):
                    node = index.find_location(file, line)
                    if node is not None:
                        best, best_when = node, first
            if best is not None:
                return best
        return None

    # ---- Frida native calls (primary C++ layer) ---------------------------
    native = _load_native(snapshot_dir)
    native_names = _native_short_names(native)

    # ---- cppyy boundary calls (fallback / opt-in) -------------------------
    calls = _load_calls(snapshot_dir) if _boundary_enabled(native) else {}
    outside = {}

    def call_order(key):
        first = calls[key].get("first")
        return (first if first is not None else float("inf"), key[0], key[3], key[4])

    for key in sorted(calls, key=call_order):
        path, first, func, line, cpp = key
        if native_names and cpp.split("(")[0] in native_names:
            continue  # Frida already reports this C++ function
        rec = calls[key]
        ts = rec.get("first")
        parent = index.find_func(path, first, func)
        if parent is None and func == "<module>":
            parent = index.find_script(path) or index.find_location(path, line)
        if parent is None:
            group_key = (os.path.abspath(path), int(first), func)
            parent = outside.get(group_key)
            if parent is None:
                parent = node_class("cpp", func, detail="Python code outside the static tree",
                                    file=path, line=first, executed=True)
                outside[group_key] = parent
                target = index.find_stack(rec.get("stack"))
                if target is None:
                    target = resolve_active(0, 0, ts) or root
                ordered_add(target, parent, ts)
        info = ["%.3g ms" % (rec["time"] * 1000)]
        if len(rec.get("sigs", [])) > 1:
            info.append("%d overloads, chosen one not recorded" % len(rec["sigs"]))
        elif rec.get("sigs"):
            info.append(rec["sigs"][0])
        if rec.get("threads"):
            info.append("threads: " + ", ".join(rec["threads"][:3]))
        node = node_class("cpp", cpp, args="×%d" % rec["count"], detail="; ".join(info),
                          file=path, line=line, call_file=path, call_line=line,
                          executed=True)
        ordered_add(parent, node, ts)

    # ---- place Frida native calls in the workflow -------------------------
    def add_native(parent, name, rec):
        ts = rec["first_ns"] / 1e9 if rec.get("first_ns") else None
        source_file, source_line = _resolve_source(rec.get("info"), variables, source_cache)
        node = node_class("native", name, args="×%d" % rec["count"],
                          detail=_native_detail(rec), file=source_file, line=source_line,
                          executed=True)
        ordered_add(parent, node, ts)
        add_kids(node, rec)
        return node

    def add_kids(parent, rec):
        kids = list(rec.get("kids", {}).items())
        if any(child.get("first_ns") for _name, child in kids):
            kids.sort(key=lambda item: item[1].get("first_ns") or 0)
        for kid_name, child in kids:
            add_native(parent, kid_name, child)

    fallback_native = None
    for name, rec in sorted(native.items(), key=lambda item: item[1].get("first_ns") or 0):
        ts = rec["first_ns"] / 1e9 if rec.get("first_ns") else None
        target = resolve_active(rec.get("marker"), rec.get("pid"), ts)
        if target is None:
            if fallback_native is None:
                fallback_native = fallback_group(
                    "C++ calls seen by Frida", "entered from code not shown above", "native"
                )
            target = fallback_native
        add_native(target, name, rec)
