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
        from textual.widgets import Tree

        tree = app.query_one("#tree", Tree)
        labels = [str(tn.label) for tn in app.tree_nodes()]
        defs = [l for l in labels if l.startswith("def ")]
        assert defs and all("a.sh:" in l for l in defs), defs[:3]
        funcs = [l for l in labels if "[function]" in l]
        assert funcs and not any(" def " in l for l in funcs), funcs[0]
        # the def row sits directly under its call row
        index = next(i for i, l in enumerate(labels) if "[function]" in l)
        assert labels[index + 1].startswith("def "), labels[index:index + 2]
        # the status bar explains the contracted prefixes until first used
        assert "… = /tmp" in str(app.query_one("#status").content)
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
        # right-click on a branch row opens its source WITHOUT toggling it
        app.action_tab("flow")
        await pilot.pause()
        before = func_tn.is_expanded
        await pilot.click(Tree, offset=(6, 1), button=3)
        await pilot.pause()
        assert app.active_tab() == "src", app.active_tab()
        assert src.cursor_location == (2, 0), f"call site line 3: {src.cursor_location}"
        assert func_tn.is_expanded == before, "right-click must not toggle the node"
        # while a plain left click on the branch still toggles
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


if __name__ == "__main__":
    try:
        asyncio.run(run())
        asyncio.run(run_markup())
        asyncio.run(run_def_lines())
        print("def-lines test passed")
        asyncio.run(run_source_tab())
        print("source-tab test passed")
    except AssertionError as exc:
        print("FAIL:", exc)
        sys.exit(1)
