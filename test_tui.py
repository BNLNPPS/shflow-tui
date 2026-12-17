#!/usr/bin/env python
"""Headless tests for the shflow TUI.  Run: .venv/bin/python test_tui.py"""

import asyncio
import sys

from textual import events
from textual.widgets.text_area import Selection

from shflow import Node, Renderer
from shflow_tui import Entry, SelectableTable, ShflowApp


def make_tree() -> Node:
    root = Node(kind="command", name="demo run")
    main = Node(kind="function", name="main", file="/tmp/a.sh", line=10, call_file="/tmp/a.sh", call_line=50)
    root.add(main)
    for i in range(40):
        func = Node(kind="function", name=f"step{i}", file="/tmp/a.sh", line=100 + i, call_file="/tmp/a.sh", call_line=60 + i)
        func.time = 0.01 * i
        main.add(func)
        func.add(Node(kind="external", name="needle" if i == 7 else "grep", args="x", file="/tmp/a.sh", line=200 + i))
    return root


def make_app() -> ShflowApp:
    renderer = Renderer(color=True, root="/tmp")
    renderer.color = True
    renderer.elide_files = False
    hotspots = [(0.5, 2, "needle x", "/tmp/a.sh", 207), (0.2, 1, "grep x", "/tmp/a.sh", 201)]
    out = "\n".join(f"line {i}" + (" ERROR here" if i == 30 else "") for i in range(100))
    return ShflowApp(root=make_tree(), renderer=renderer, hotspots=hotspots, total_time=1.0,
                     output=out, title="bash test", command="demo run", expand_depth=1)


async def run() -> None:
    app = make_app()
    async with app.run_test(size=(120, 30)) as pilot:
        from textual.widgets import DataTable, TabbedContent, TextArea, Tree

        tree = app.query_one("#tree", Tree)
        main = tree.root.children[0]
        assert not main.is_expanded, "depth-1 expansion expected"

        # click opens a node, and clicking again closes it
        await pilot.click(Tree, offset=(6, 1))
        await pilot.pause()
        assert main.is_expanded, "click should open the node"
        await pilot.click(Tree, offset=(6, 1))
        await pilot.pause()
        assert not main.is_expanded, "second click should close the node"

        # keyboard expand all, then wheel scroll
        await pilot.press("x")
        await pilot.pause()
        before = tree.scroll_y
        for _ in range(5):
            tree.post_message(events.MouseScrollDown(
                tree, 5, 5, 0, 1, 0, False, False, False, screen_x=5, screen_y=5))
            await pilot.pause()
        await pilot.pause()
        assert tree.scroll_y > before, "scrolling down should move the view"

        # search finds the node and reveals it
        await pilot.press("z")
        await pilot.press("slash")
        for ch in "needle":
            await pilot.press(ch)
        await pilot.press("enter")
        await pilot.pause()
        assert len(app.matches) == 1, app.matches
        cur = tree.cursor_node
        assert isinstance(cur.data, Entry) and cur.data.node.name == "needle"
        # filter mode keeps only matching branches
        await pilot.press("f")
        await pilot.pause()
        names = [t.data.node.name for t in app.tree_nodes() if isinstance(t.data, Entry)]
        assert "needle" in names and "grep" not in names, names
        await pilot.press("escape")
        await pilot.pause()
        assert app.pattern is None
        assert "grep" in [t.data.node.name for t in app.tree_nodes() if isinstance(t.data, Entry)]

        # regex search + n/N
        await pilot.press("slash")
        for ch in "r:step1[0-2]":
            await pilot.press(ch)
        await pilot.press("enter")
        await pilot.pause()
        assert len(app.matches) == 3, len(app.matches)
        first = app.match_index
        await pilot.press("n")
        assert app.match_index == (first + 1) % 3
        await pilot.press("N")
        assert app.match_index == first
        await pilot.press("escape")

        # hotspots tab and jump
        await pilot.press("2")
        await pilot.pause()
        assert app.query_one("#tabs", TabbedContent).active == "hot"
        table = app.query_one("#table", DataTable)
        assert table.row_count == 2
        await pilot.press("enter")
        await pilot.pause()
        assert app.query_one("#tabs", TabbedContent).active == "flow"
        assert tree.cursor_node.data.node.name == "needle"

        # output tab search
        await pilot.press("3")
        await pilot.press("slash")
        for ch in "ERROR":
            await pilot.press(ch)
        await pilot.press("enter")
        await pilot.pause()
        assert app.matches == [30], app.matches
        log = app.query_one("#log", TextArea)
        assert log.selected_text == "ERROR", log.selected_text

        # dragging in the output selects characters; Ctrl+C / y copy them
        await pilot.press("3")
        await pilot.pause()
        log = app.query_one("#log", TextArea)
        log.selection = Selection((0, 0), (0, 0))
        await pilot.mouse_down("#log", offset=(2, 3))
        await pilot.hover("#log", offset=(7, 3))
        await pilot.mouse_up("#log", offset=(7, 3))
        await pilot.pause()
        assert 0 < len(log.selected_text) <= 6, repr(log.selected_text)
        copied = []
        app.copy_to_clipboard = lambda text: copied.append(text)
        await pilot.press("y")
        await pilot.pause()
        assert copied and copied[0] == log.selected_text, copied

        await pilot.press("1")
        await pilot.pause()
        tree = app.query_one("#tree")
        await pilot.press("x")
        await pilot.pause()
        await pilot.mouse_down("#tree", offset=(10, 1))
        await pilot.hover("#tree", offset=(10, 3))
        await pilot.mouse_up("#tree", offset=(10, 3))
        await pilot.pause()
        assert len(tree.selected_text().splitlines()) == 3, tree.selected_text()
        await pilot.press("escape")
        assert tree.selected_text() == ""

        # character-level selection within one line (tree and hotspots)
        await pilot.mouse_down("#tree", offset=(4, 2))
        await pilot.hover("#tree", offset=(11, 2))
        await pilot.mouse_up("#tree", offset=(11, 2))
        await pilot.pause()
        one = tree.selected_text()
        assert 0 < len(one) <= 8 and "\n" not in one, repr(one)
        await pilot.press("escape")
        await pilot.press("2")
        await pilot.pause()
        table = app.query_one("#table")
        await pilot.mouse_down("#table", offset=(1, 1))
        await pilot.hover("#table", offset=(6, 1))
        await pilot.mouse_up("#table", offset=(6, 1))
        await pilot.pause()
        got = table.selected_text()
        assert 0 < len(got) <= 6 and "\n" not in got, repr(got)
        await pilot.press("escape")
        await pilot.press("1")
        await pilot.pause()

        # help screen opens and closes
        await pilot.press("question_mark")
        await pilot.pause()
        assert app.screen.__class__.__name__ == "HelpScreen"
        await pilot.press("escape")
        await pilot.pause()
        assert app.screen.__class__.__name__ != "HelpScreen"
    print("all TUI tests passed")


async def run_markup() -> None:
    """Regression: traced commands like awk -F "[/-]" must not be parsed as markup."""
    from textual.widgets import DataTable, Tree

    bad = 'readlink /proc/$$/exe | awk -F "[/-]" \'{print $NF}\''
    root = Node(kind="command", name="demo")
    root.add(Node(kind="external", name="readlink", args=bad, file="/tmp/a.sh", line=9))
    renderer = Renderer(color=True, root="/tmp")
    renderer.elide_files = False
    app = ShflowApp(root=root, renderer=renderer, hotspots=[(0.4, 1, bad, "/tmp/a.sh", 9)],
                    total_time=1.0, output=None)
    async with app.run_test(size=(120, 30)) as pilot:
        await pilot.press("2")
        await pilot.pause()
        table = app.query_one("#table", DataTable)
        assert table.row_count == 1
        assert str(table.get_row_at(0)[-1]) == bad
        # the status line shows the highlighted node's args verbatim
        tree = app.query_one("#tree", Tree)
        tree.move_cursor(tree.root.children[0])
        await pilot.pause()
        assert bad in str(app.query_one("#status").content)
    print("markup-safety test passed")


async def run_def_lines() -> None:
    """Function definitions are their own dim line, as in the CLI output."""
    app = make_app()
    app.renderer.common_prefix = "/tmp"
    async with app.run_test(size=(120, 30)) as pilot:
        from textual.widgets import TextArea, Tree

        tree = app.query_one("#tree", Tree)
        labels = [str(tn.label) for tn in app.tree_nodes()]
        defs = [l for l in labels if l.startswith("def ")]
        assert defs and all("a.sh:" in l for l in defs), defs[:3]
        funcs = [l for l in labels if "[function]" in l]
        assert funcs and not any(" def " in l for l in funcs), funcs[0]
        # the def row sits directly under its call row
        index = next(i for i, l in enumerate(labels) if "[function]" in l)
        assert labels[index + 1].startswith("def "), labels[index:index + 2]
        # the prefix note lives in the Legend tab, not the status line
        assert "… = /tmp" not in str(app.query_one("#status").content)
        assert "…  = /tmp" in app.query_one("#legend-text", TextArea).text
        # hovering a def row reports the definition location
        main_tn = tree.root.children[0]
        main_tn.expand()
        await pilot.pause()
        tree.move_cursor(main_tn.children[0])
        await pilot.pause()
        assert "definition" in str(app.query_one("#status").content)


async def run_source_tab() -> None:
    """The SourceCode tab opens a row's file at the line the row names."""
    path = "/tmp/shflow_tui_source_demo.sh"
    with open(path, "w") as handle:
        handle.write("#!/usr/bin/env bash\necho two\necho three\necho four\n"
                     "myfunc() {\n  echo six\n}\n")
    root = Node(kind="command", name="demo")
    func = Node(kind="function", name="myfunc", file=path, line=5, call_file=path, call_line=3)
    func.add(Node(kind="external", name="grep", args="x", file=path, line=4))
    root.add(func)
    renderer = Renderer(color=True, root="/tmp")
    app = ShflowApp(root=root, renderer=renderer, hotspots=[], total_time=None, output=None)
    async with app.run_test(size=(120, 30)) as pilot:
        from textual.widgets import TextArea, Tree

        tree = app.query_one("#tree", Tree)
        # on_mount preloads the first row's source in the background
        src = app.query_one("#source", TextArea)
        assert "echo three" in src.text, "call site file preloaded"
        assert src.show_line_numbers is True
        assert app.active_tab() == "flow", "preload must not switch tabs"
        # 'o' opens the highlighted function row at its call site
        tree.move_cursor(tree.root.children[0])
        await pilot.pause()
        await pilot.press("o")
        await pilot.pause()
        assert app.active_tab() == "src", app.active_tab()
        assert src.cursor_location == (2, 0), f"caret at line start: {src.cursor_location}"
        assert src.tracked_line == 2, "marked line is the call site"
        assert "echo three" in src.text.splitlines()[2]
        title = str(app.query_one("#source-title").content)
        assert title.endswith(":3"), f"header names file and line: {title}"
        assert "shflow_tui_source_demo.sh" in title, title
        # the full path is only a glance away, in the status line
        assert "/tmp/shflow_tui_source_demo.sh:3" in str(app.query_one("#status").content)
        # the header stays fixed while the text scrolls
        assert app.query_one("#source-title").region.height == 1
        # y copies the marked line when nothing is selected
        copied = []
        app.copy_to_clipboard = lambda text: copied.append(text)
        app.action_copy()
        assert copied and "echo three" in copied[0], copied
        # Enter on the def row opens the definition line
        app.action_tab("flow")
        func_tn = tree.root.children[0]
        func_tn.expand()
        await pilot.pause()
        tree.move_cursor(func_tn.children[0])
        await pilot.pause()
        assert func_tn.children[0].data.is_def
        await pilot.press("enter")
        await pilot.pause()
        assert app.active_tab() == "src", app.active_tab()
        assert src.cursor_location == (4, 0), f"definition line 5: {src.cursor_location}"
        assert src.tracked_line == 4
        # key 4 switches to the source tab directly
        app.action_tab("flow")
        await pilot.press("4")
        await pilot.pause()
        assert app.active_tab() == "src", app.active_tab()
        # right-click no longer opens source; use 'o' or a left click on file:line
        app.action_tab("flow")
        await pilot.pause()
        before = func_tn.is_expanded
        await pilot.click(Tree, offset=(6, 1), button=3)
        await pilot.pause()
        assert app.active_tab() == "flow", "right-click must not open the source"
        assert func_tn.is_expanded == before, "right-click must not toggle the node"
        # a plain left click on the branch still toggles
        app.action_tab("flow")
        await pilot.pause()
        await pilot.click(Tree, offset=(6, 1))
        await pilot.pause()
        assert func_tn.is_expanded != before, "left-click should toggle the node"
        assert app.active_tab() == "flow", "left-click on a branch must not switch tabs"
        # hotspots rows open their location with 'o'
        app.hotspots = [(0.4, 1, "grep x", path, 4)]
        app.action_tab("hot")
        app.build_table()
        await pilot.pause()
        table = app.query_one("#table", SelectableTable)
        table.move_cursor(row=0)
        await pilot.pause()
        await pilot.press("o")
        await pilot.pause()
        assert app.active_tab() == "src", app.active_tab()
        assert src.cursor_location == (3, 0), f"hotspot line 4: {src.cursor_location}"
        assert src.tracked_line == 3
        # a left click on a hotspot row opens its source at the same line
        app.action_tab("hot")
        await pilot.pause()
        await pilot.click("#table", offset=(2, 1))  # row 1 (y=0 is the header)
        await pilot.pause()
        assert app.active_tab() == "src", app.active_tab()
        assert src.cursor_location == (3, 0), src.cursor_location
        assert src.tracked_line == 3
        assert table.cursor_row == 0, "clicked hotspot row becomes the cursor"
        # a click on a column header still sorts instead of opening source
        app.action_tab("hot")
        await pilot.pause()
        await pilot.click("#table", offset=(2, 0))
        await pilot.pause()
        assert app.active_tab() == "hot", app.active_tab()
        app.action_tab("src")
        await pilot.pause()

        # ---- '/' searches the source lines; n/N walks the matches ----
        await pilot.press("slash")
        for ch in "echo":
            await pilot.press(ch)
        await pilot.press("enter")
        await pilot.pause()
        assert app.active_tab() == "src", "search stays in the source tab"
        assert app.matches == [1, 2, 3, 5], app.matches
        assert src.cursor_location == (1, 0), src.cursor_location
        await pilot.press("n")
        await pilot.pause()
        assert src.cursor_location == (2, 0), src.cursor_location
        await pilot.press("escape")
        await pilot.pause()
        assert app.pattern is None

        # ---- per-tab footer: o/f live on the tabs where they apply ----
        app.action_tab("flow")
        await pilot.pause()
        keys = set(app.screen.active_bindings)
        assert {"o", "f", "y", "slash"} <= keys, sorted(keys)
        app.action_tab("hot")
        await pilot.pause()
        keys = set(app.screen.active_bindings)
        assert "o" in keys and "f" not in keys, sorted(keys)
        app.action_tab("src")
        await pilot.pause()
        keys = set(app.screen.active_bindings)
        assert "o" not in keys and "f" not in keys, sorted(keys)
        assert {"1", "2", "3", "4", "slash", "y"} <= keys, sorted(keys)
        # and the keys really are inert outside their tabs
        assert app.filter_mode is False
        await pilot.press("f")
        await pilot.pause()
        assert app.filter_mode is False, "f must not filter in the source tab"
        await pilot.press("o")
        await pilot.pause()
        assert app.active_tab() == "src", "o must not switch tabs from the source tab"

        # ---- the header contracts long paths, keeping the file name ----
        app.renderer.root = "/nonexistent"   # display absolute paths
        app.renderer.common_prefix = "/tmp"
        app.action_tab("flow")
        await pilot.pause()
        await pilot.press("o")
        await pilot.pause()
        title = str(app.query_one("#source-title").content)
        assert title.startswith("…/"), title
        assert title.endswith("shflow_tui_source_demo.sh:3"), title
        # and when even the short form is too wide, the tail survives
        app.source_file = "/very/" + "long/" * 20 + "demo.sh"
        app.source_line = 7
        assert app.source_title(width=40) == "…/long/demo.sh:7", app.source_title(width=40)
        assert app.source_title(width=14) == "…/demo.sh:7", app.source_title(width=14)


async def run_click_zones() -> None:
    """Branch rows split at file:line, even with brackets in the name."""
    path = "/tmp/shflow_tui_click_demo.sh"
    with open(path, "w") as handle:
        handle.write("#!/usr/bin/env bash\necho one\necho two\necho three\n")

    cases = (("$()", 2), ('if [ "1" = "1" ] || [ "1" = "true" ] ;', 3))
    for name, line in cases:
        root = Node(kind="command", name="demo")
        sub = Node(kind="branch", name=name, file=path, line=line)
        sub.add(Node(kind="external", name="echo", args="one", file=path, line=4))
        root.add(sub)
        app = ShflowApp(root=root, renderer=Renderer(color=True, root="/tmp"),
                        hotspots=[], total_time=None, output=None)
        async with app.run_test(size=(120, 30)) as pilot:
            from textual.widgets import TextArea, Tree

            tree = app.query_one("#tree", Tree)
            node = tree.root.children[0]
            node.collapse()
            await pilot.pause()
            text = tree.render_line(1).text
            start = tree.source_col_at(1)
            assert start is not None and start > 0, (name, text)
            assert f":{line}" in text[start:], (name, text, start)

            # Click on the file:line: source opens, node stays closed.
            src = app.query_one("#source", TextArea)
            await pilot.click(Tree, offset=(start + 2, 1))
            await pilot.pause()
            assert app.active_tab() == "src", app.active_tab()
            assert src.cursor_location == (line - 1, 0), src.cursor_location
            assert not node.is_expanded, "location click must not toggle"

            # Click on the command/tag part: toggle, staying in Workflow.
            app.action_tab("flow")
            await pilot.pause()
            await pilot.click(Tree, offset=(start - 2, 1))
            await pilot.pause()
            assert app.active_tab() == "flow", app.active_tab()
            assert node.is_expanded, "command-side click must toggle"


async def run_footer_sync() -> None:
    """Every tab switch leaves the footer showing that tab's bindings."""
    from textual.widgets import Footer, TabbedContent

    app = make_app()
    async with app.run_test(size=(120, 30)) as pilot:
        footer = app.query_one(Footer)
        tabs = app.query_one("#tabs", TabbedContent)

        def keys() -> list[str]:
            return [c.key_display for c in footer.children
                    if getattr(c, "key_display", None)]

        await pilot.pause()
        assert "o" in keys() and "f" in keys(), keys()  # Workflow
        # A mouse click on a tab header changes `active` without calling
        # action_tab(), so focus (and the footer) must be synced by the event.
        tabs.active = "hot"
        await pilot.pause()
        assert app.focused is not None
        assert "o" in keys() and "f" not in keys(), keys()  # Hotspots
        tabs.active = "out"
        await pilot.pause()
        assert "o" not in keys() and "f" not in keys(), keys()  # Output
        # Rapid switches must end on the last tab's menu too.
        await pilot.press("1")
        await pilot.press("2")
        await pilot.press("3")
        await pilot.pause()
        assert app.active_tab() == "out"
        assert "o" not in keys() and "f" not in keys(), keys()


async def run_search_indicators() -> None:
    """Indicators show per-tab search state; searches do not leak between tabs."""
    from textual.widgets import Static

    app = make_app()
    async with app.run_test(size=(120, 30)) as pilot:
        bar = app.query_one("#indicators", Static)

        def shown() -> str:
            return str(bar.content)

        await pilot.pause()   # let on_mount settle before sending keys
        assert "no search" in shown(), shown()
        # The bottom rows must stack, not overlap: Textual docks every
        # bottom-docked widget at the same edge rows, so they live in one
        # docked container now.
        from textual.widgets import Footer

        rows = [bar.region, app.query_one("#status").region, app.query_one(Footer).region]
        assert all(r.height == 1 for r in rows), rows
        assert rows[0].y + 1 == rows[1].y and rows[1].y + 1 == rows[2].y, rows
        await pilot.press("slash")
        for ch in "needle":
            await pilot.press(ch)
        await pilot.press("enter")
        await pilot.pause()
        assert "Workflow" in shown() and "/needle" in shown(), shown()
        assert "1/1" in shown(), shown()
        assert "Esc clears search" in shown(), shown()
        await pilot.press("f")
        await pilot.pause()
        assert "FILTER ON" in shown(), shown()

        # Switching tabs: Hotspots has its own (empty) search, so the
        # Workflow filter does not hide its rows.
        await pilot.press("2")
        await pilot.pause()
        assert "Hotspots" in shown() and "no search" in shown(), shown()
        assert app.query_one("#table", SelectableTable).row_count == 2
        await pilot.press("slash")
        for ch in "grep":
            await pilot.press(ch)
        await pilot.press("enter")
        await pilot.pause()
        assert "/grep" in shown(), shown()
        assert "filter" not in shown().lower(), shown()  # f is workflow-only

        # Back to Workflow: its pattern and filter survived.
        await pilot.press("1")
        await pilot.pause()
        assert "Workflow" in shown() and "/needle" in shown(), shown()
        assert "FILTER ON" in shown(), shown()
        names = [t.data.node.name for t in app.tree_nodes() if isinstance(t.data, Entry)]
        assert "needle" in names and "grep" not in names, names
        await pilot.press("escape")
        await pilot.pause()
        assert "no search" in shown(), shown()
        assert "Esc clears" not in shown(), shown()


async def run_shim_lines() -> None:
    """The shim script is the code location of python invocations."""
    import tempfile
    from pathlib import Path

    from shflow import Renderer, Snapshot, TraceData

    # The real interpreter must live outside the snapshot dir: other records
    # inside it are shflow bookkeeping and are filtered out of the ranking.
    # The snapshot dir is named shflow.* (like mktemp /tmp/shflow.XXXX) and
    # the shims live at <snapshot>/shims.
    with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as realtmp:
        base = Path(tmp) / "shflow.TEST"
        base.mkdir()
        real = Path(realtmp) / "bin"
        real.mkdir()
        (real / "python").write_text("#!/bin/sh\n")
        (real / "python").chmod(0o755)
        shims = base / "shims"
        shims.mkdir(parents=True)
        (shims / "python").write_text("#!/bin/sh\nexit 0\n")
        (base / "env.txt").write_text(f"PATH={real}\n")
        (base / "shell").write_text("bash\n")
        (base / "cwd").write_text(str(base) + "\n")
        trace = base / "trace.log"
        trace.write_text(
            f"+1.0@1@{shims}/python:43:: exec env -u PYTHONHOME {real}/python -V\n"
            f"+1.2@1@{shims}/python:7:: '[' -x {real}/python ']'\n"
            f"+1.4@1@{base}/other.sh:2:: exec {shims}/python -tt script.py\n"
        )
        snap = Snapshot(str(base))
        data = TraceData.load(trace, snap)
        assert data is not None and len(data.records) == 3, data.records
        # The shim script (with its line) is the location; the binary has none.
        assert [(r.file, r.line) for r in data.records[:2]] == [
            (f"{shims}/python", 43), (f"{shims}/python", 7),
        ], data.records
        # A shim path inside a command still names the real interpreter.
        assert data.records[2].cmd == f"exec {real}/python -tt script.py", data.records[2].cmd
        # Shim records are workflow, not bookkeeping: they stay ranked.
        renderer = Renderer(color=False, root="/nonexistent")
        renderer.total_time = 1.4
        lines = renderer.hotspot_lines(data, 10)
        assert any(f"{shims}/python:43" in line for line in lines), lines
        assert any(f"{shims}/python:7" in line for line in lines), lines
        assert data.hotspot_folded == 0, data.hotspot_folded
    print("shim-lines test passed")


async def run_legend_tab() -> None:
    """The Legend tab holds both the prefix note and the tag legend."""
    from textual.widgets import Static, TabPane, TextArea, TabbedContent

    app = make_app()
    app.renderer.common_prefix = "/tmp"
    app.renderer.extra_prefixes = ["/var"]
    async with app.run_test(size=(120, 30)) as pilot:
        tabs = app.query_one("#tabs", TabbedContent)
        assert [str(p._title) for p in tabs.query(TabPane)] == [
            "1 Workflow", "2 Hotspots", "3 Output", "4 Source", "5 Legend",
        ]
        area = app.query_one("#legend-text", TextArea)
        text = area.text
        assert "Directory prefixes" in text and "Tags" in text, text[:200]
        assert "…  = /tmp" in text and "…2 = /var" in text, text[:200]
        assert "[function]" in text and "[substitution]" in text
        # The status line is no longer the home of the prefix note.
        assert "… = /tmp" not in str(app.query_one("#status", Static).content)
        # `5` switches to the tab and focuses its read-only text area.
        await pilot.press("5")
        await pilot.pause()
        assert app.query_one("#tabs", TabbedContent).active == "legend"
        assert app.focused is area, app.focused
        # Search works in the Legend tab, like in Output and Source.
        await pilot.press("slash")
        for ch in "shell builtin":
            await pilot.press(ch)
        await pilot.press("enter")
        await pilot.pause()
        assert app.active_tab() == "legend"
        assert app.matches == [next(i for i, l in enumerate(app.legend_lines) if "shell builtin" in l)], app.matches
        assert area.selection.end[0] > 0, area.selection
        await pilot.press("escape")
        await pilot.pause()
        # Copying without a selection takes the focused/selected line.
        copied: list[str] = []
        app.copy_to_clipboard = lambda value: copied.append(value)
        await pilot.press("y")
        await pilot.pause()
        assert copied and "[builtin]" in copied[0], copied
    print("legend-tab test passed")


async def run_binary_hotspot() -> None:
    """A hotspot row that names a binary must not open it as source."""
    from textual.widgets import Static

    script = "/tmp/shflow_tui_hot_text.sh"
    binary = "/tmp/shflow_tui_hot_binary"
    with open(script, "w") as handle:
        handle.write("#!/usr/bin/env bash\necho one\necho two\n")
    with open(binary, "wb") as handle:
        handle.write(b"\x7fELF\x02\x01\x01\x00" + b"\x00" * 16 + b"garbage")
    root = Node(kind="command", name="demo")
    root.add(Node(kind="external", name="grep", args="x", file=script, line=2))
    renderer = Renderer(color=True, root="/tmp")
    app = ShflowApp(root=root, renderer=renderer,
                    hotspots=[(0.9, 1, "python -V", binary, 0),
                              (0.4, 1, "grep x", script, 2)],
                    total_time=1.0, output=None)
    async with app.run_test(size=(120, 30)) as pilot:
        app.action_tab("hot")
        await pilot.pause()
        table = app.query_one("#table", SelectableTable)
        assert table.row_count == 2
        # Row 0 (slowest) is the binary: clicking selects it but opens nothing.
        await pilot.click("#table", offset=(2, 1))
        await pilot.pause()
        assert app.active_tab() == "hot", "binary hotspot must not switch tabs"
        assert table.cursor_row == 0, "click still selects the binary row"
        assert "binary" in str(app.query_one("#status", Static).content)
        # 'o' on the binary row behaves the same.
        await pilot.press("o")
        await pilot.pause()
        assert app.active_tab() == "hot", app.active_tab()
        assert app.source_file != binary, "the binary must not be loaded into the Source tab"
        # A text row still opens its source at the right line.
        table.move_cursor(row=1)
        await pilot.pause()
        await pilot.press("o")
        await pilot.pause()
        assert app.active_tab() == "src", app.active_tab()
        assert app.source_file == script and app.source_line == 2, (app.source_file, app.source_line)
    print("binary-hotspot test passed")


async def run_gaudi_tree() -> None:
    """[component] rows from the Gaudi auditors render, search and follow."""
    from textual.widgets import Static, Tree

    root = Node(kind="command", name="athena demo")
    host = Node(kind="script", name="athena.py", file="/tmp/athena.py", detail="python")
    root.add(host)
    group = Node(kind="branch", name="gaudi runtime (auditors)")
    host.add(group)
    execute = Node(kind="branch", name="execute (10 events)")
    group.add(execute)
    master = Node(kind="component", name="AthMasterSeq.execute", count=10, executed=True)
    master.time = 0.003
    execute.add(master)
    hello = Node(kind="component", name="HelloWorld.execute", count=10, executed=True)
    hello.time = 0.0012
    # linked to its Python configuration line (call site) and to the C++
    # definition from the debug info (def row)
    hello.call_file, hello.call_line = "/tmp/shflow_tui_cfg.py", 42
    hello.file, hello.line = "/tmp/shflow_tui_cxx.cxx", 75
    master.add(hello)
    with open("/tmp/shflow_tui_cfg.py", "w") as handle:
        handle.write("x = 0\n" * 50)
    with open("/tmp/shflow_tui_cxx.cxx", "w") as handle:
        handle.write("// c++\n" * 80)

    renderer = Renderer(color=True, root="/tmp")
    renderer.color = True
    renderer.elide_files = False
    renderer.total_time = 9.0
    app = ShflowApp(root=root, renderer=renderer, hotspots=[], total_time=9.0,
                    output=None, title="bash test", command="athena demo", expand_depth=4)
    async with app.run_test(size=(120, 30)) as pilot:
        tree = app.query_one("#tree", Tree)

        def rows():
            return [
                (t.data.node, t.data.text.plain)
                for t in app.tree_nodes()
                if isinstance(t.data, Entry)
            ]

        labels = [plain for _node, plain in rows()]
        assert any("HelloWorld.execute [component]" in plain for plain in labels), labels
        assert any("×10" in plain for _node, plain in rows() if _node.name == "HelloWorld.execute")

        # expand everything, then walk the cursor onto the component row:
        # highlighting it must not crash the Source-tab follow
        await pilot.press("x")
        await pilot.pause()
        hello_row = next(t for t in app.tree_nodes()
                         if isinstance(t.data, Entry) and t.data.node.name == "HelloWorld.execute")
        tree.move_cursor(hello_row)
        await pilot.pause()
        assert "component" in str(app.query_one("#status", Static).content)
        # `o` opens the Python configuration line the component is linked to
        await pilot.press("o")
        await pilot.pause()
        assert app.active_tab() == "src", app.active_tab()
        assert app.source_file == "/tmp/shflow_tui_cfg.py" and app.source_line == 42, \
            (app.source_file, app.source_line)
        # the C++ definition has its own `def` row, and opens the source file
        app.action_tab("flow")
        await pilot.pause()
        def_row = next(t for t in app.tree_nodes()
                       if isinstance(t.data, Entry) and t.data.is_def
                       and t.data.node.name == "HelloWorld.execute")
        tree.move_cursor(def_row)
        await pilot.press("o")
        await pilot.pause()
        assert app.active_tab() == "src", app.active_tab()
        assert app.source_file == "/tmp/shflow_tui_cxx.cxx" and app.source_line == 75, \
            (app.source_file, app.source_line)
        # a component without a location (framework sequence): stays put
        app.action_tab("flow")
        await pilot.pause()
        master_row = next(t for t in app.tree_nodes()
                          if isinstance(t.data, Entry) and t.data.node.name == "AthMasterSeq.execute")
        tree.move_cursor(master_row)
        await pilot.press("o")
        await pilot.pause()
        assert app.active_tab() == "flow", app.active_tab()
        assert "no source location" in str(app.query_one("#status", Static).content)
        # search reaches component rows too
        await pilot.press("escape")
        await pilot.press("slash")
        for ch in "HelloWorld":
            await pilot.press(ch)
        await pilot.press("enter")
        await pilot.pause()
        assert len(app.matches) >= 1, app.matches
    print("gaudi-tree test passed")


if __name__ == "__main__":
    try:
        asyncio.run(run())
        asyncio.run(run_markup())
        asyncio.run(run_def_lines())
        print("def-lines test passed")
        asyncio.run(run_source_tab())
        print("source-tab test passed")
        asyncio.run(run_click_zones())
        print("click-zones test passed")
        asyncio.run(run_footer_sync())
        print("footer-sync test passed")
        asyncio.run(run_search_indicators())
        print("search-indicators test passed")
        asyncio.run(run_legend_tab())
        asyncio.run(run_shim_lines())
        asyncio.run(run_binary_hotspot())
        asyncio.run(run_gaudi_tree())
    except AssertionError as exc:
        print("FAIL:", exc)
        sys.exit(1)
