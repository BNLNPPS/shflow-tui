"""Run a traced Python job under a Frida native C hook (shflow --trace, C++ layer).

usage: shflow_frida.py <interp> [flags] shflow_pytrace.py ...
SHFLOW_CPP_TRACE   "libGlob[:regex],..."  modules (and demangled names) to hook
SHFLOW_CPP_TIMING  1 = also time calls (C++ exceptions through them will abort)
SHFLOW_CPP_MAX     most functions to hook (default 3000)
Runs in shflow's venv (needs frida<17), never inside the job's Python.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

C_HOOK = r"""
#include <gum/guminterceptor.h>
#include <glib.h>
#define MAXT 512
#define DEPTH 128
typedef struct { long sec, nsec; } TS;
extern int clock_gettime(int, TS *);
typedef struct { gint parent, child, sibling, fn, marker, pad; guint64 count, ns, first, last; } Node;
typedef struct { gsize sp, ret; gint node; } Frame;
typedef struct { volatile gint tid, claim; gint root, depth; Frame stack[DEPTH]; } Thread;
extern Node nodes[];
extern Thread threads[];
extern volatile gint used;
extern volatile gint marker;
typedef struct { gint node, depth, slot; guint64 start; } Inv;

static guint64 now(void) { TS t; clock_gettime(1, &t); return (guint64) t.sec * 1000000000 + t.nsec; }
static gint alloc(gint parent, gint fn) {
  gint i = g_atomic_int_add(&used, 1);
  if (i >= MAXN) return 0;
  nodes[i].parent = parent; nodes[i].fn = fn;
  nodes[i].child = 0; nodes[i].sibling = 0;
  nodes[i].marker = 0; nodes[i].pad = 0;
  nodes[i].count = 0; nodes[i].ns = 0;
  nodes[i].first = 0; nodes[i].last = 0;
  return i;
}
static Thread * self(gint tid) {
  int k;
  for (k = 0; k != MAXT; k++) {
    Thread * t = &threads[(tid + k) % MAXT];
    if (t->tid == tid) return t;
    if (t->tid == 0 && g_atomic_int_add(&t->claim, 1) == 0) {
      t->tid = tid; t->root = alloc(0, -1); return t;
    }
  }
  return 0;
}
void onEnter(GumInvocationContext * ic) {
  Inv * inv = GUM_IC_GET_INVOCATION_DATA(ic, Inv);
  gint fn = GPOINTER_TO_INT(gum_invocation_context_get_listener_function_data(ic));
  gsize sp = ic->cpu_context->rsp;
  Thread * t = self(gum_invocation_context_get_thread_id(ic));
  gint parent, n, mk = marker;
  guint64 ts = now();
  inv->node = 0;
  if (!t || !t->root) return;
  /* drop frames that already returned or were unwound; with probes only, a live
     frame must still hold its return address */
  while (t->depth && (t->stack[t->depth - 1].sp <= sp ||
         (!TIMING && *(gsize *) t->stack[t->depth - 1].sp != t->stack[t->depth - 1].ret)))
    t->depth--;
  parent = t->depth ? t->stack[t->depth - 1].node : t->root;
  for (n = nodes[parent].child; n && nodes[n].fn != fn; n = nodes[n].sibling) ;
  if (!n) {
    n = alloc(parent, fn);
    if (!n) return;
    nodes[n].sibling = nodes[parent].child; nodes[parent].child = n;
  }
  if (!nodes[n].first) nodes[n].first = ts;
  if (!nodes[n].marker) nodes[n].marker = mk;
  nodes[n].last = ts;
  nodes[n].count++;
  inv->node = n;
  inv->slot = (gint) (t - threads);
  inv->depth = t->depth;
  if (t->depth != DEPTH) {
    Frame * f = &t->stack[t->depth++];
    f->sp = sp; f->ret = *(gsize *) sp; f->node = n;
  }
  if (TIMING) inv->start = now();
}
#if TIMING
void onLeave(GumInvocationContext * ic) {
  Inv * inv = GUM_IC_GET_INVOCATION_DATA(ic, Inv);
  if (!inv->node) return;
  nodes[inv->node].ns += now() - inv->start;
  threads[inv->slot].depth = inv->depth;
}
#endif
"""

JS = r"""
const CFG = %s, MAXN = 200000, NODE = 56;
const find = n => Module.findExportByName(null, n);
const nodes = Memory.alloc(MAXN * NODE), threads = Memory.alloc(512 * (16 + 128 * 24));
const used = Memory.alloc(4); used.writeS32(1);
const marker = CFG.marker ? ptr(CFG.marker) : Memory.alloc(4);
const hook = new CModule('#define TIMING ' + CFG.timing + '\n#define MAXN ' + MAXN + '\n' + CFG.c,
  { nodes, threads, used, marker, clock_gettime: find('clock_gettime') });
const names = [], infos = [], seen = new Set(), done = new Set();
let failed = 0, skipped = 0, demangler = null;
function demangle(s) {
  if (!s.startsWith('_Z')) return s;
  if (!demangler) {
    const p = find('__cxa_demangle');
    if (!p) return s;
    demangler = new NativeFunction(p, 'pointer', ['pointer', 'pointer', 'pointer', 'pointer']);
  }
  const status = Memory.alloc(4), out = demangler(Memory.allocUtf8String(s), NULL, NULL, status);
  return status.readS32() === 0 ? out.readUtf8String() : s;
}
function scan() {
  for (const m of Process.enumerateModules()) {
    if (done.has(m.path)) continue;
    done.add(m.path);
    const specs = CFG.specs.filter(s => new RegExp(s[0]).test(m.name));
    if (!specs.length) continue;
    let syms = m.enumerateSymbols().filter(s => s.type === 'function');
    if (!syms.length) syms = m.enumerateExports().filter(s => s.type === 'function');
    for (const s of syms) {
      if (s.address.isNull() || seen.has(s.address.toString())) continue;
      const name = demangle(s.name).replace(/ \[clone [^\]]*\]/g, '');
      if (/^(\S+ )?(std::|__|_init|_fini|_start|deregister_|register_|frame_dummy)/.test(name)) continue;
      if (!specs.some(x => new RegExp(x[1]).test(name))) continue;
      if (names.length >= CFG.max) { skipped++; continue; }
      seen.add(s.address.toString());
      const rel = s.address.sub(m.base);
      let ds = null;
      try { ds = DebugSymbol.fromAddress(s.address); } catch (e) { ds = null; }
      const info = [m.path, rel.toString(), (ds && ds.fileName) || "", (ds && ds.lineNumber) || 0, m.name];
      // a bare function pointer is a probe: entry only, so returns are never trapped
      try {
        Interceptor.attach(s.address, CFG.timing ? hook : hook.onEnter, ptr(names.length));
        names.push(name);
        infos.push(info);
      }
      catch (e) { failed++; }
    }
    Interceptor.flush();
  }
}
scan();
const open = find('dlopen');
if (open) Interceptor.attach(open, { onLeave() { scan(); } });
rpc.exports = {
  dump() {
    const rows = [], n = Math.min(used.readS32(), MAXN);
    for (let i = 1; i < n; i++) {
      const p = nodes.add(i * NODE);
      rows.push([i, p.readS32(), p.add(12).readS32(),
                 p.add(24).readU64().toNumber(), p.add(32).readU64().toNumber(),
                 p.add(16).readS32(),
                 p.add(40).readU64().toNumber(), p.add(48).readU64().toNumber()]);
    }
    return { names, infos, rows, failed, skipped, full: used.readS32() >= MAXN };
  }
};
"""


def glob_re(pattern):
    import fnmatch
    return "^" + fnmatch.translate(pattern).replace(r"\Z", "").replace("(?s:", "(?:") + "$"


def main(command):
    out = os.environ["SHFLOW_PYTRACE_FILE"]
    sync = tempfile.mkdtemp(prefix="shflow-frida-")
    child = subprocess.Popen(command, env=dict(os.environ, SHFLOW_FRIDA_GO=sync))
    mark = lambda name: os.path.join(sync, name)

    def wait_for(name):
        while child.poll() is None and not os.path.exists(mark(name)):
            time.sleep(0.02)
        return os.path.exists(mark(name))

    script = None
    try:
        if wait_for("ready"):
            try:
                import frida

                specs = []
                for item in os.environ["SHFLOW_CPP_TRACE"].split(","):
                    module, _, regex = item.strip().partition(":")
                    specs.append([glob_re(module), regex or "."])
                marker = None
                try:
                    with open(mark("marker")) as handle:
                        marker = int(handle.read().strip() or "0") or None
                except (OSError, ValueError):
                    marker = None
                cfg = {"specs": specs, "c": C_HOOK,
                       "timing": int(os.environ.get("SHFLOW_CPP_TIMING") == "1"),
                       "max": int(os.environ.get("SHFLOW_CPP_MAX", "3000")),
                       "marker": str(marker) if marker else None}
                script = frida.attach(child.pid).create_script(JS % json.dumps(cfg))
                script.on("message", lambda message, _: print(
                    "shflow: C++ hook: %s" % message.get("description", message), file=sys.stderr))
                script.load()
                script.exports_sync.dump()  # fails here if the script did not start
            except Exception as exc:
                script = None
                print("shflow: C++ hook not installed: %r" % exc, file=sys.stderr)
            open(mark("go"), "w").close()

        def save():
            try:
                data = script.exports_sync.dump()
            except Exception:
                return  # job already gone: keep the last snapshot
            path = "%s.native.%d.json" % (out, child.pid)
            with open(path + ".tmp", "w") as handle:
                json.dump(data, handle)
            os.replace(path + ".tmp", path)

        last = time.time()
        while child.poll() is None:
            if script and os.path.exists(mark("done")):
                save()
                open(mark("dumped"), "w").close()
                break
            if script and time.time() - last > 2:
                save()
                last = time.time()
            time.sleep(0.05)
        code = child.wait()
    finally:
        shutil.rmtree(sync, ignore_errors=True)
    return code if code >= 0 else 128 - code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
