#!/usr/bin/env python
"""Tests for the Gaudi auditor log parsing.  Run: .venv/bin/python test_gaudi.py

The formats are the ones a `dbg` Athena nightly prints when NameAuditor and
ChronoAuditor are enabled (captured from main,Athena,latest,gcc15,dbg running
AthExHelloWorld; see verification/athena-helloworld-auditors.txt).
"""

import os
import subprocess
import sys

from shflow import (
    Node,
    Renderer,
    _gaudi_component_types,
    _gaudi_cpp_cache,
    _gaudi_scan_creations,
    build_gaudi_hint,
    build_gaudi_nodes,
    find_gaudi_host,
    gaudi_cpp_def,
    gaudi_ran_in_output,
    link_gaudi_sources,
    parse_gaudi_output,
    place_gaudi_hint,
    place_gaudi_nodes,
)

# Trimmed but format-true: an unmatched first exit (AuditorSvc initialized
# before NameAuditor existed), nested initialize, two execute rounds, and the
# ChronoStatSvc exit report with both Time User and TimeElapsed rows.
LOG = """
ApplicationMgr        INFO Application Manager Configured successfully
NameAuditor                                          INFO Just Exited AuditorSvc with auditor trigger Initialize
NameAuditor                                          INFO About to Enter CoreDumpSvc with auditor trigger Initialize
CoreDumpSvc                                          INFO Handling signals: 11
NameAuditor                                          INFO Just Exited CoreDumpSvc with auditor trigger Initialize
NameAuditor                                          INFO About to Enter AthenaEventLoopMgr with auditor trigger Initialize
AthenaEventLoopMgr                                   INFO Initializing AthenaEventLoopMgr
NameAuditor                                          INFO About to Enter AthMasterSeq with auditor trigger Initialize
NameAuditor                                          INFO Just Exited AthMasterSeq with auditor trigger Initialize
NameAuditor                                          INFO Just Exited AthenaEventLoopMgr with auditor trigger Initialize
NameAuditor                                          INFO About to Enter ToolSvc with auditor trigger Initialize
NameAuditor                                          INFO About to Enter ToolSvc.PublicHello with auditor trigger Initialize
NameAuditor                                          INFO Just Exited ToolSvc.PublicHello with auditor trigger Initialize
NameAuditor                                          INFO Just Exited ToolSvc with auditor trigger Initialize
AthenaEventLoopMgr                                   INFO   ===>>>  start processing event #1, run #1 0 events processed so far  <<<===
NameAuditor                                          INFO About to Enter AthMasterSeq with auditor trigger Execute
NameAuditor                                          INFO About to Enter AthAlgSeq with auditor trigger Execute
NameAuditor                                          INFO About to Enter HelloWorld with auditor trigger Execute
HelloWorld                                           INFO An INFO message
NameAuditor                                          INFO Just Exited HelloWorld with auditor trigger Execute
NameAuditor                                          INFO Just Exited AthAlgSeq with auditor trigger Execute
NameAuditor                                          INFO Just Exited AthMasterSeq with auditor trigger Execute
AthenaEventLoopMgr                                   INFO   ===>>>  done processing event #1, run #1 1 events processed so far  <<<===
AthenaEventLoopMgr                                   INFO   ===>>>  start processing event #2, run #1 1 events processed so far  <<<===
NameAuditor                                          INFO About to Enter AthMasterSeq with auditor trigger Execute
NameAuditor                                          INFO About to Enter AthAlgSeq with auditor trigger Execute
NameAuditor                                          INFO About to Enter HelloWorld with auditor trigger Execute
NameAuditor                                          INFO Just Exited HelloWorld with auditor trigger Execute
NameAuditor                                          INFO Just Exited AthAlgSeq with auditor trigger Execute
NameAuditor                                          INFO Just Exited AthMasterSeq with auditor trigger Execute
NameAuditor                                          INFO About to Enter AthMasterSeq with auditor trigger Finalize
NameAuditor                                          INFO Just Exited AthMasterSeq with auditor trigger Finalize
*****Chrono*****                                     INFO  The Final CPU consumption ( Chrono ) Table (ordered)
Athena::ConditionsCleanerSvc:Stop                    INFO Time User   : Tot=    4 [us]  #=  1
HelloWorld:Initialize                                INFO Time User   : Tot=0.724 [ms]  #=  1
HelloWorld:Execute                                   INFO Time User   : Tot= 0.56 [ms] Ave/Min/Max=   0.056(+-   0.148)/       0/   0.497 [ms] #= 2
HelloWorld:Execute                                   INFO TimeElapsed: Tot=  1.2 [ms] Ave/Min/Max=   0.12/       0/   0.9 [ms] #= 2
AthMasterSeq:Execute                                 INFO Time User   : Tot= 2.48 [ms] Ave/Min/Max=   0.248(+-   0.525)/       0/   1.77 [ms] #= 2
ToolSvc.PublicHello:Initialize                       INFO Time User   : Tot=    3 [us]  #=  1
ChronoStatSvc                                        INFO Time User   : Tot= 94.5 [ms]  #=  1
ChronoStatSvc                                        INFO TimeElapsed: Tot= 13.6  [s]  #=  1
Py:Athena            INFO leaving with code 0: "successful run"
"""

CHRONOS_ONLY_LOG = """
*****Chrono*****                                     INFO  The Final CPU consumption ( Chrono ) Table (ordered)
HelloWorld:Execute                                   INFO TimeElapsed: Tot=  1.2 [ms]  #=  3
AthMasterSeq:Execute                                 INFO Time User   : Tot= 2.48 [ms]  #=  3
"""


def close(a, b, tol=1e-9):
    return abs(a - b) <= tol


def test_parse():
    run = parse_gaudi_output(LOG)
    assert run is not None
    # 12 enters; 13 exits because the unmatched AuditorSvc exit (its `before`
    # hook fired before NameAuditor existed) is a step the tree drops later
    assert sum(1 for s in run.steps if s.enter) == 12
    assert sum(1 for s in run.steps if not s.enter) == 13
    assert run.events == 2
    # chronos: TimeElapsed wins over Time User; whole-run ChronoStatSvc skipped
    hello = run.chronos[("HelloWorld", "Execute")]
    assert close(hello.seconds, 0.0012) and close(hello.user_seconds, 0.00056)
    assert hello.count == 2
    master = run.chronos[("AthMasterSeq", "Execute")]
    assert master.seconds is None and close(master.user_seconds, 0.00248)
    assert ("ChronoStatSvc", "") not in run.chronos
    assert run.chronos[("Athena::ConditionsCleanerSvc", "Stop")].count == 1
    # units
    assert close(run.chronos[("ToolSvc.PublicHello", "Initialize")].user_seconds, 3e-6)
    assert close(run.chronos[("HelloWorld", "Initialize")].user_seconds, 0.000724)


def test_place_runtime_calls():
    import os
    import tempfile

    base = tempfile.mkdtemp(prefix="shflow_gaudi_place_")
    main_py = os.path.join(base, "Gaudi", "Main.py")
    os.makedirs(os.path.dirname(main_py), exist_ok=True)
    with open(main_py, "w") as handle:
        handle.write(
            "class AppMgr:\n"
            "    def initialize(self):\n"
            "        return 1\n"
            "    def start(self):\n"
            "        return 1\n"
            "    def run(self):\n"
            "        return 1\n"
            "    def stop(self):\n"
            "        return 1\n"
            "    def finalize(self):\n"
            "        return 1\n"
        )
    caller = os.path.join(base, "ComponentAccumulator.py")
    root = Node(kind="command", name="athena demo")
    script = Node(kind="script", name="athena.py", file=os.path.join(base, "athena.py"), detail="python")
    root.add(script)
    host = Node(kind="function", name="ComponentAccumulator.run", file=caller, line=1)
    script.add(host)
    calls = {}
    for phase, name, line in (
        ("Initialize", "app.initialize", 10),
        ("Start", "app.start", 20),
        ("Execute", "app.run", 30),
        ("Stop", "app.stop", 40),
        ("Finalize", "app.finalize", 50),
    ):
        call = Node(kind="builtin", name=name, file=caller, line=line, executed=True)
        host.add(call)
        calls[phase] = call
    # The ordered line trace: each call line is followed by the first line of
    # the matching Gaudi/Main.py driver body, then returns to the next caller
    # line.  This is the same relation observed in pytrace.log.
    sequence = [(caller, 1)]
    for phase, call_line, driver_line in (
        ("Initialize", 10, 3),
        ("Start", 20, 5),
        ("Execute", 30, 7),
        ("Stop", 40, 9),
        ("Finalize", 50, 11),
    ):
        sequence.extend([(caller, call_line), (main_py, driver_line)])
    group = build_gaudi_nodes(parse_gaudi_output(LOG))
    old_children = list(group.children)
    assert place_gaudi_nodes(root, group, sequence)
    assert group.children == [], group.children
    assert [edge.target.name for edge in calls["Initialize"].children] == ["initialize"]
    assert [edge.target.name for edge in calls["Execute"].children] == ["execute (2 events)"]
    assert [edge.target.name for edge in calls["Finalize"].children] == ["finalize"]
    # the original phase blocks moved intact
    assert old_children[0].target is calls["Initialize"].children[0].target
    # without an ordered trace no real placement is claimed
    group2 = build_gaudi_nodes(parse_gaudi_output(LOG))
    assert not place_gaudi_nodes(root, group2, [])


def test_place_hint():
    import os
    import tempfile

    base = tempfile.mkdtemp(prefix="shflow_gaudi_hint_")
    main_py = os.path.join(base, "Gaudi", "Main.py")
    os.makedirs(os.path.dirname(main_py), exist_ok=True)
    with open(main_py, "w") as handle:
        handle.write(
            "class AppMgr:\n"
            "    def initialize(self):\n"
            "        return 1\n"
        )
    caller = os.path.join(base, "ComponentAccumulator.py")
    root = Node(kind="command", name="athena demo")
    script = Node(kind="script", name="athena.py", file=os.path.join(base, "athena.py"), detail="python")
    root.add(script)
    host = Node(kind="function", name="ComponentAccumulator.run", file=caller, line=1)
    script.add(host)
    call = Node(kind="builtin", name="app.initialize", file=caller, line=10, executed=True)
    host.add(call)
    sequence = [(caller, 1), (caller, 10), (main_py, 3)]
    hint = place_gaudi_hint(root, sequence)
    assert hint in [edge.target for edge in host.children], [edge.target.name for edge in host.children]
    assert hint not in [edge.target for edge in script.children]


def test_not_gaudi():
    assert parse_gaudi_output("Hello, world!\nls -l\n") is None
    assert parse_gaudi_output("") is None


def test_build():
    run = parse_gaudi_output(LOG)
    group = build_gaudi_nodes(run)
    assert group.name == "gaudi runtime (auditors)"
    phases = [edge.target.name for edge in group.children]
    assert phases == ["initialize", "execute (2 events)", "finalize"], phases

    initialize = group.children[0].target
    init_names = [edge.target.name for edge in initialize.children]
    # unmatched exit dropped, nesting kept: ToolSvc.PublicHello under ToolSvc
    assert init_names == [
        "CoreDumpSvc.initialize",
        "AthenaEventLoopMgr.initialize",
        "ToolSvc.initialize",
    ], init_names
    loop = initialize.children[1].target
    assert [e.target.name for e in loop.children] == ["AthMasterSeq.initialize"]
    toolsvc = initialize.children[2].target
    assert [e.target.name for e in toolsvc.children] == ["ToolSvc.PublicHello.initialize"]
    assert close(toolsvc.children[0].target.time or 0.0, 3e-6)

    # the two event rounds merged into one counted subtree
    execute = group.children[1].target
    master = execute.children[0].target
    assert master.name == "AthMasterSeq.execute"
    assert master.count == 2 and close(master.time or 0.0, 0.00248)
    algseq = master.children[0].target
    assert algseq.name == "AthAlgSeq.execute" and algseq.count == 2
    hello = algseq.children[0].target
    assert hello.name == "HelloWorld.execute"
    assert hello.count == 2 and close(hello.time or 0.0, 0.0012)

    finalize = group.children[2].target
    assert [e.target.name for e in finalize.children] == ["AthMasterSeq.finalize"]


def test_build_chronos_only():
    run = parse_gaudi_output(CHRONOS_ONLY_LOG)
    assert run is not None and not run.steps
    group = build_gaudi_nodes(run)
    names = [edge.target.name for edge in group.children]
    # equal counts fall back to name order
    assert names == ["AthMasterSeq.execute", "HelloWorld.execute"], names
    master, hello = (edge.target for edge in group.children)
    assert master.count == 3 and close(master.time or 0.0, 0.00248)  # Time User only
    assert hello.count == 3 and close(hello.time or 0.0, 0.0012)


def test_find_host():
    root = Node(kind="command", name="athena AuditorDemoConfig.py")
    script = Node(
        kind="script",
        name="athena.py",
        file="/cvmfs/nightly/bin/athena.py",
        detail="python",
    )
    root.add(script)
    assert find_gaudi_host(root) is script
    # any other python script is the fallback; without one, the command root
    other = Node(kind="script", name="driver.py", file="/tmp/driver.py", detail="python")
    root2 = Node(kind="command", name="python driver.py")
    root2.add(other)
    assert find_gaudi_host(root2) is other
    bare = Node(kind="command", name="gaudirun.py x.yaml")
    assert find_gaudi_host(bare) is bare


def test_hint():
    # the fixture and any Gaudi banner count; plain shell output does not
    assert gaudi_ran_in_output(LOG)
    assert gaudi_ran_in_output(
        "ApplicationMgr     SUCCESS \nWelcome to ApplicationMgr (GaudiCoreSvc v41r0)\n"
    )
    assert not gaudi_ran_in_output("Hello, world!\nls -l\n")
    assert parse_gaudi_output("Welcome to ApplicationMgr (GaudiCoreSvc v41r0)\n") is None
    hint = build_gaudi_hint()
    assert hint.kind == "branch" and "auditors not enabled" in hint.name


def test_link_sources():
    # a Python configuration tree as the analyzer builds it: factory calls
    # with literal names, and a config function whose *name* carries the
    # component name
    host = Node(kind="script", name="athena.py", file="/opt/athena.py", detail="python")
    jo = Node(kind="script", name="HelloWorldConfig.py", file="/opt/HelloWorldConfig.py", detail="python")
    host.add(jo)
    seq = Node(
        kind="function", name="ComponentAccumulator.addSequence",
        args="AthSequencer('AthMasterSeq', Sequential=True)",
        file="/opt/MainServicesConfig.py", line=100, call_file="/opt/MainServicesConfig.py", call_line=304,
    )
    alg = Node(
        kind="function", name="CompFactory.HelloAlg", args='"HelloWorld", MyBool=True',
        file="/opt/HelloWorldConfig.py", line=40, call_file="/opt/HelloWorldConfig.py", call_line=42,
    )
    tool = Node(
        kind="function", name="CompFactory.HelloTool", args='"PublicHello", MyMessage="A public Message!"',
        file="/opt/HelloWorldConfig.py", line=8, call_file="/opt/HelloWorldConfig.py", call_line=13,
    )
    cfg = Node(
        kind="function", name="HelloWorldCfg", args="flags",
        file="/opt/HelloWorldConfig.py", line=28, call_file="/opt/HelloWorldConfig.py", call_line=72,
    )
    # a consumer that names AthAlgSeq without creating it
    lookup = Node(
        kind="function", name="findSubSequence", args="self._sequence, 'AthAlgSeq'",
        file="/opt/ComponentAccumulator.py", line=472, call_file="/opt/ComponentAccumulator.py", call_line=473,
    )
    for node in (seq, alg, tool, cfg, lookup):
        jo.add(node)

    run = parse_gaudi_output(LOG)
    group = build_gaudi_nodes(run)
    # AthMasterSeq (x3 phases), ToolSvc.PublicHello and HelloWorld match
    assert link_gaudi_sources(host, group) == 5

    def by_name(name):
        found = None

        def walk(node):
            nonlocal found
            if node.name == name:
                found = node
            for edge in node.children:
                walk(edge.target)

        walk(group)
        return found

    # the creation site wins, also through the last dot-segment of
    # ToolSvc.PublicHello; the Python link is the node's call location
    alg_exec = by_name("HelloWorld.execute")
    assert (alg_exec.call_file, alg_exec.call_line) == ("/opt/HelloWorldConfig.py", 42), \
        (alg_exec.call_file, alg_exec.call_line)
    master = by_name("AthMasterSeq.initialize")
    assert (master.call_file, master.call_line) == ("/opt/MainServicesConfig.py", 304), \
        (master.call_file, master.call_line)
    public = by_name("ToolSvc.PublicHello.initialize")
    assert (public.call_file, public.call_line) == ("/opt/HelloWorldConfig.py", 13), \
        (public.call_file, public.call_line)
    # word boundaries: no configuration node names CoreDumpSvc -> no location
    coredump = by_name("CoreDumpSvc.initialize")
    assert coredump.call_file is None and coredump.call_line is None
    # a consumer mention (findSubSequence(self._sequence, 'AthAlgSeq')) is
    # not a creation site: AthAlgSeq stays unlocated
    algseq = by_name("AthAlgSeq.execute")
    assert algseq.call_file is None and algseq.call_line is None, (algseq.call_file, algseq.call_line)
    # and the label marks the location as a configuration line
    renderer = Renderer(color=False)
    assert "cfg /opt/HelloWorldConfig.py:42" in renderer.label(alg_exec), renderer.label(alg_exec)

    # tier 2: without the factory call, the enclosing config function matches
    host2 = Node(kind="script", name="athena.py", file="/opt/athena.py", detail="python")
    jo2 = Node(kind="script", name="HelloWorldConfig.py", file="/opt/HelloWorldConfig.py", detail="python")
    host2.add(jo2)
    jo2.add(cfg)
    group2 = build_gaudi_nodes(parse_gaudi_output(LOG))
    assert link_gaudi_sources(host2, group2) > 0
    found = None

    def walk2(node):
        nonlocal found
        if node.name == "HelloWorld.execute":
            found = node
        for edge in node.children:
            walk2(edge.target)

    walk2(group2)
    assert (found.call_file, found.call_line) == ("/opt/HelloWorldConfig.py", 72), \
        (found.call_file, found.call_line)


FIXTURE_DIR = "/tmp/shflow_gaudi_fixture"
FIXTURE_CXX = os.path.join(FIXTURE_DIR, "fixture.cxx")
FIXTURE_LIB = os.path.join(FIXTURE_DIR, "libCoreDumpSvcFixture.so")
FIXTURE_SRC = """class CoreDumpSvc {
public:
    CoreDumpSvc();
    int initialize();
    int execute();
};
CoreDumpSvc::CoreDumpSvc() {}
int CoreDumpSvc::initialize() { return 1; }
int CoreDumpSvc::execute() { return 2; }
class AthSequencer {
public:
    int execute();
};
int AthSequencer::execute() { return 4; }
"""
FIXTURE_PLUGIN_DIR = os.path.join(FIXTURE_DIR, "gaudi-plugins")
FIXTURE_PLUGIN_CXX = os.path.join(FIXTURE_PLUGIN_DIR, "plugin_fixture.cxx")
FIXTURE_PLUGIN_LIB = os.path.join(FIXTURE_PLUGIN_DIR, "libPluginFixture.so")
FIXTURE_PLUGIN_SRC = """class IncidentProcAlg {
public:
    int execute();
};
int IncidentProcAlg::execute() { return 3; }
"""


def build_fixture() -> None:
    os.makedirs(FIXTURE_PLUGIN_DIR, exist_ok=True)
    with open(FIXTURE_CXX, "w") as handle:
        handle.write(FIXTURE_SRC)
    subprocess.run(
        ["g++", "-g", "-shared", "-fPIC", FIXTURE_CXX, "-o", FIXTURE_LIB],
        check=True, capture_output=True,
    )
    with open(FIXTURE_PLUGIN_CXX, "w") as handle:
        handle.write(FIXTURE_PLUGIN_SRC)
    subprocess.run(
        ["g++", "-g", "-shared", "-fPIC", FIXTURE_PLUGIN_CXX, "-o", FIXTURE_PLUGIN_LIB],
        check=True, capture_output=True,
    )
    with open(os.path.join(FIXTURE_DIR, "Test.components"), "w") as handle:
        handle.write(
            "v2::libCoreDumpSvcFixture.so:CoreDumpSvc\n"
            "v2::libCoreDumpSvcFixture.so:AthSequencer\n"
        )
    with open(os.path.join(FIXTURE_PLUGIN_DIR, "Gaudi.components"), "w") as handle:
        handle.write("v2::libPluginFixture.so:IncidentProcAlg\n")


def test_cpp_definitions():
    if not os.path.exists("/usr/bin/g++"):
        print("skip  test_cpp_definitions (no g++)")
        return
    build_fixture()
    _gaudi_cpp_cache.clear()
    # the components registries map each type to its library, including
    # Gaudi's nested lib/gaudi-plugins/Gaudi.components
    index = _gaudi_component_types([FIXTURE_DIR])
    assert index.get("CoreDumpSvc") == "libCoreDumpSvcFixture.so", index
    assert index.get("AthSequencer") == "libCoreDumpSvcFixture.so", index
    assert index.get("IncidentProcAlg") == "libPluginFixture.so", index
    # the DWARF gives the definition of each phase method
    initialize = gaudi_cpp_def(FIXTURE_LIB, "CoreDumpSvc", "initialize")
    assert initialize is not None and initialize[0].endswith("fixture.cxx"), initialize
    assert initialize[1] == 8, initialize
    execute = gaudi_cpp_def(FIXTURE_LIB, "CoreDumpSvc", "execute")
    assert execute is not None and execute[1] == 9, execute
    # a method the class does not have stays unresolved
    assert gaudi_cpp_def(FIXTURE_LIB, "CoreDumpSvc", "start") is None
    seq_execute = gaudi_cpp_def(FIXTURE_LIB, "AthSequencer", "execute")
    assert seq_execute is not None and seq_execute[0].endswith("fixture.cxx"), seq_execute
    assert seq_execute[1] == 14, seq_execute
    plugin_execute = gaudi_cpp_def(FIXTURE_PLUGIN_LIB, "IncidentProcAlg", "execute")
    assert plugin_execute is not None and plugin_execute[0].endswith("plugin_fixture.cxx"), plugin_execute
    assert plugin_execute[1] == 5, plugin_execute

    # end to end: the fixture CoreDumpSvc gets its `def` row while its Python
    # link stays empty (no configuration node names it)
    host = Node(kind="script", name="athena.py", file="/opt/athena.py", detail="python")
    group = build_gaudi_nodes(parse_gaudi_output(LOG))
    assert link_gaudi_sources(host, group, [FIXTURE_DIR], []) == 0
    core = None

    def walk(node):
        nonlocal core
        if node.name == "CoreDumpSvc.initialize":
            core = node
        for edge in node.children:
            walk(edge.target)

    walk(group)
    assert core is not None
    assert core.call_file is None
    assert core.file == FIXTURE_CXX and core.line == 8, (core.file, core.line)
    renderer = Renderer(color=False)
    def_row = renderer.def_line(core)
    assert def_row.startswith("def ") and "fixture.cxx:8" in def_row, def_row
    # a type the registry does not know gets no definition
    loop = None

    def walk_loop(node):
        nonlocal loop
        if node.name == "AthenaEventLoopMgr.initialize":
            loop = node
        for edge in node.children:
            walk_loop(edge.target)

    walk_loop(group)
    assert loop is not None and loop.file is None

    # a creation call whose type resolves to a library but whose phase method
    # the library does not export links the configuration and leaves the C++
    # location empty (fixture AthSequencer has no initialize())
    scan_path = "/tmp/shflow_gaudi_scan_creations.py"
    with open(scan_path, "w") as handle:
        handle.write("seq = AthSequencer('AthMasterSeq')\n")
    scan_host = Node(kind="script", name="athena.py", file=scan_path, detail="python")
    group3 = build_gaudi_nodes(parse_gaudi_output(LOG))
    link_gaudi_sources(scan_host, group3, [FIXTURE_DIR], [])
    master3 = None

    def walk3(node):
        nonlocal master3
        if node.name == "AthMasterSeq.initialize":
            master3 = node
        for edge in node.children:
            walk3(edge.target)

    walk3(group3)
    assert master3 is not None
    assert (master3.call_file, master3.call_line) == (scan_path, 1), \
        (master3.call_file, master3.call_line)
    assert master3.file is None

    # a sequence instance resolves to its C++ type AthSequencer (no alias)
    with open(scan_path, "w") as handle:
        handle.write("seq = AthSequencer('AthCondSeq')\n")
    seq_group = Node(kind="branch", name="group")
    seq_comp = Node(kind="component", name="AthCondSeq.execute")
    seq_group.add(seq_comp)
    assert link_gaudi_sources(scan_host, seq_group, [FIXTURE_DIR], []) == 1
    assert (seq_comp.call_file, seq_comp.call_line) == (scan_path, 1)
    assert seq_comp.file == FIXTURE_CXX and seq_comp.line == 14, \
        (seq_comp.file, seq_comp.line)

    # a component in lib/gaudi-plugins/Gaudi.components resolves to the
    # library inside gaudi-plugins and gets its debug-info definition
    with open(scan_path, "w") as handle:
        handle.write("alg = IncidentProcAlg('IncidentProcAlg1')\n")
    plugin_group = Node(kind="branch", name="group")
    plugin_comp = Node(kind="component", name="IncidentProcAlg1.execute")
    plugin_group.add(plugin_comp)
    assert link_gaudi_sources(scan_host, plugin_group, [FIXTURE_DIR], []) == 1
    assert (plugin_comp.call_file, plugin_comp.call_line) == (scan_path, 1)
    assert plugin_comp.file == FIXTURE_PLUGIN_CXX and plugin_comp.line == 5, \
        (plugin_comp.file, plugin_comp.line)


def test_scan_creations():
    path = "/tmp/shflow_gaudi_scan_creations.py"
    with open(path, "w") as handle:
        handle.write(
            "alg = CompFactory.HelloAlg('HelloWorld', MyBool=True)\n"
            "seq = AthSequencer('AthMasterSeq')\n"
            "print('HelloWorld')\n"
            "found = findSubSequence(self._sequence, 'AthAlgSeq')\n"
        )
    pairs = _gaudi_scan_creations(path)
    assert ("HelloAlg", "HelloWorld", 1) in pairs, pairs
    # the AthSequencer factory keeps its C++ type name
    assert ("AthSequencer", "AthMasterSeq", 2) in pairs, pairs
    # lowercase helpers and later arguments are not creation calls
    assert not any(name == "HelloWorld" and ctype == "print" for ctype, name, _ in pairs)
    assert not any(name == "AthAlgSeq" for _ctype, name, _l in pairs), pairs


def test_render():
    renderer = Renderer(color=False)
    run = parse_gaudi_output(LOG)
    group = build_gaudi_nodes(run)
    hello = group.children[1].target.children[0].target.children[0].target.children[0].target
    label = renderer.label(hello)
    assert "HelloWorld.execute" in label and "[component]" in label
    renderer.total_time = 10.0
    suffix = renderer.time_suffix(hello)
    assert "×2" in suffix, suffix


def main() -> None:
    failures = 0
    for name, func in sorted(globals().items()):
        if name.startswith("test_") and callable(func):
            try:
                func()
                print(f"ok   {name}")
            except AssertionError as exc:
                failures += 1
                print(f"FAIL {name}: {exc}")
    if failures:
        sys.exit(1)
    print("all gaudi tests passed")


if __name__ == "__main__":
    main()
