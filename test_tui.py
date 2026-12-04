#!/usr/bin/env python
"""Headless tests for the shflow TUI.  Run: .venv/bin/python test_tui.py"""

import asyncio
import sys

from textual import events
from textual.widgets.text_area import Selection

from shflow import Node, Renderer
from shflow_tui import Entry, ShflowApp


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


if __name__ == "__main__":
    try:
        asyncio.run(run())
        asyncio.run(run_markup())
    except AssertionError as exc:
        print("FAIL:", exc)
        sys.exit(1)
