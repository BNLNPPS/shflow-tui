"""Interactive 5-tab terminal UI for shflow (requires the optional `textual`)."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Any, Optional

import shutil
import subprocess

from rich.segment import Segment
from rich.style import Style
from rich.text import Text
from textual import events
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.coordinate import Coordinate
from textual.screen import ModalScreen
from textual.strip import Strip
from textual.widgets import (
    DataTable,
    Footer,
    Header,
    Input,
    Static,
    TabbedContent,
    TabPane,
    TextArea,
    Tree,
)
from textual.widgets.tree import TreeNode
from textual.widgets.text_area import Selection

from shflow import TAG_INFO, Node, format_seconds

MATCH_STYLE = "black on yellow"
CURRENT_STYLE = "black on bright_green"
MAX_OUTPUT_LINES = 20000

HELP = """\
[b]shflow TUI[/b]

[b]Tabs[/b]      1 workflow · 2 hotspots · 3 output · 4 source · 5 legend · Tab / Shift+Tab · click a tab
[b]Tree[/b]      click or Space/Enter toggle · ← collapse · → expand
           * expand subtree · z collapse all · x expand all
[b]Search[/b]    / searches the active tab (workflow rows, hotspot rows,
           output or source lines) · Enter run · n / N next / previous ·
           Esc clear · plain text, or a regex with the prefix  r:
           (smart case: lowercase pattern ignores case)
           each tab keeps its own search; the bar above the status line
           shows the active tab's pattern and match count (plus the
           filter state in the workflow tab, where f applies)
           f (workflow tab only) hides non-matching branches;
           in the hotspots tab the pattern filters the rows
[b]Hotspots[/b]  click a column header to sort · click a row to open its source
           (a binary location only selects the row) ·
           Enter jumps to the workflow node · o opens the cursor row's location
[b]Source[/b]    o opens the highlighted row's file · on a branch row, click the
           file:line part to open the source without expanding/collapsing,
           the rest to expand/collapse · clicking a leaf row (or a def row)
           opens it too · the header names the open file, the caret sits
           at the start of the marked line, y copies it · read-only, line
           numbers, syntax highlighting
[b]Select[/b]    drag with the left button to select characters (all tabs; double-click a word in Output)
           y or Ctrl+C copy the selection (cursor line/row if none) · Y copy subtree (workflow)
           Esc clears the selection · Shift+drag uses the terminal's own selection
[b]Other[/b]     ? this help · q quit
The bottom line lists the keys that work in the focused tab.
"""


SELECT_STYLE = Style(bgcolor="blue", color="white")
# The background band marking the tracked line in the Source tab.
SOURCE_LINE_STYLE = Style(bgcolor="grey37")


class LineSelectMixin:
    """Mouse selection by character for line-based widgets (Tree, DataTable),
    which have no built-in text selection. Positions are (line, cell column)
    on the rendered lines; a plain click is left to the widget."""

    sel_anchor: Optional[tuple[int, int]] = None
    sel_end: Optional[tuple[int, int]] = None
    sel_dragging = False
    sel_moved = False

    def line_count(self) -> int:
        raise NotImplementedError

    def line_key(self, y: int) -> int:
        return int(self.scroll_offset.y) + y

    def _strips(self) -> dict:
        cache = self.__dict__.get("_strip_cache")
        if cache is None:
            cache = self.__dict__["_strip_cache"] = {}
        return cache

    def selected_range(self) -> Optional[tuple[tuple[int, int], tuple[int, int]]]:
        if self.sel_anchor is None or self.sel_end is None or not self.sel_moved:
            return None
        return min(self.sel_anchor, self.sel_end), max(self.sel_anchor, self.sel_end)

    def _cols(self, key: int, span, width: int) -> Optional[tuple[int, int]]:
        (l0, c0), (l1, c1) = span
        if key < l0 or key > l1:
            return None
        start = c0 if key == l0 else 0
        end = c1 + 1 if key == l1 else width
        return (start, max(start, end)) if end > start else None

    def selected_text(self) -> str:
        span = self.selected_range()
        if span is None:
            return ""
        out = []
        for key in range(span[0][0], span[1][0] + 1):
            strip = self._strips().get(key)
            if strip is None:
                continue
            cols = self._cols(key, span, strip.cell_length)
            if cols is not None:
                out.append(strip.crop(cols[0], cols[1]).text.rstrip())
        return "\n".join(out)

    def clear_selection(self) -> None:
        self.sel_anchor = self.sel_end = None
        self.sel_moved = False
        self.refresh()

    def _pos_at(self, event: events.MouseEvent) -> tuple[int, int]:
        key = max(0, min(self.line_key(event.y), self.line_count() - 1))
        return key, max(0, event.x)

    def on_mouse_down(self, event: events.MouseDown) -> None:
        if event.button != 1 or self.line_count() == 0:
            return
        self._strips().clear()
        self.sel_anchor = self.sel_end = self._pos_at(event)
        self.sel_moved = False
        self.sel_dragging = True

    def on_mouse_move(self, event: events.MouseMove) -> None:
        if not self.sel_dragging:
            return
        if event.y < 0:
            self.scroll_up(animate=False)
        elif event.y >= self.size.height:
            self.scroll_down(animate=False)
        self.sel_end = self._pos_at(event)
        if self.sel_end != self.sel_anchor and not self.sel_moved:
            self.sel_moved = True
            # Capture only once a drag starts, so plain clicks stay clicks.
            self.capture_mouse()
        self.refresh()

    def on_mouse_up(self, event: events.MouseUp) -> None:
        if not self.sel_dragging:
            return
        self.sel_dragging = False
        if self.sel_moved:
            self.release_mouse()
            if hasattr(self.app, "set_status"):
                self.app.set_status("text selected — y copies, Esc clears")
        self.refresh()

    def render_line(self, y: int):  # type: ignore[override]
        strip = super().render_line(y)  # type: ignore[misc]
        key = self.line_key(y)
        self._strips()[key] = strip
        span = self.selected_range()
        if span is not None:
            cols = self._cols(key, span, strip.cell_length)
            if cols is not None:
                mid = Strip(Segment.apply_style(strip.crop(cols[0], cols[1]), post_style=SELECT_STYLE))
                strip = Strip.join([strip.crop(0, cols[0]), mid, strip.crop(cols[1], strip.cell_length)])
        return strip


class SelectableTable(LineSelectMixin, DataTable):
    BINDINGS = [Binding("o", "open_source", "Open source")]

    def action_open_source(self) -> None:
        self.app.action_open_source()

    def line_count(self) -> int:
        return self.row_count + 1

    def line_key(self, y: int) -> int:
        return y if y == 0 else int(self.scroll_offset.y) + y

    def open_source_at(self, y: int) -> bool:
        """Open the source of the hotspot row at widget line `y`.

        Widget line 0 is the header, which sorts on click and has no source.
        """
        if y <= 0:
            return False
        row = self.line_key(y) - 1
        where = self.app.hotspot_source(row)  # type: ignore[attr-defined]
        if where is None:
            return False
        self.move_cursor(row=row, scroll=False)  # the clicked row is visible
        self.app.open_hotspot_source(*where)  # type: ignore[attr-defined]
        return True

    async def _on_click(self, event: events.Click) -> None:
        if self.sel_moved:
            event.prevent_default()
            event.stop()
            return
        if event.button != 1:
            return
        if self.open_source_at(event.y):
            # Keep DataTable from also selecting the row (which would jump to
            # the workflow node); the click only selects it and opens source.
            event.prevent_default()
            event.stop()


class SelectableTree(LineSelectMixin, Tree):
    # Keys that only make sense for the workflow tree; they show in the
    # footer only while this tab is focused.
    BINDINGS = [
        Binding("o", "open_source", "Open source"),
        Binding("f", "toggle_filter", "Filter"),
        Binding("Y,shift+y", "copy_subtree", "Copy subtree", show=False),
    ]

    # Widget bindings dispatch only on the widget itself; forward to the app.
    def action_open_source(self) -> None:
        self.app.action_open_source()

    def action_toggle_filter(self) -> None:
        self.app.action_toggle_filter()

    def action_copy_subtree(self) -> None:
        self.app.action_copy_subtree()

    def line_count(self) -> int:
        return len(self._tree_lines)

    def line_text(self, index: int) -> str:
        node = self._tree_lines[index].node
        entry = node.data
        text = entry.text.plain if isinstance(entry, Entry) else str(node.label)
        depth = 0
        parent = node.parent
        while parent is not None:
            depth += 1
            parent = parent.parent
        return "    " * max(0, depth - 1) + text

    def open_source_at(self, y: int) -> None:
        """Open the source of the row at widget line `y` in the Source tab."""
        app = self.app
        if not hasattr(app, "open_node_source"):
            return
        index = self.line_key(y)
        if 0 <= index < self.line_count():
            entry = self._tree_lines[index].node.data
            if isinstance(entry, Entry):
                app.open_node_source(entry, switch=True)

    def source_col_at(self, y: int) -> Optional[int]:
        """First column of the displayed `file:line` on row `y`, if any.

        A tag's `]` is not a reliable boundary: control-flow rows have no tag
        (`if ... ;  file:line`) and a name may contain its own brackets
        (`if [ "1" = "1" ] || ...`). The location suffix is what distinguishes
        "the node" from "where it came from" on every row that has one.
        """
        index = self.line_key(y)
        if not 0 <= index < self.line_count():
            return None
        entry = self._tree_lines[index].node.data
        if not isinstance(entry, Entry):
            return None
        where = self.app.source_location(entry)
        if where is None or not where[0] or not where[1]:
            return None
        text = self.render_line(y).text
        # The line number is printed last (before timing), so the last
        # occurrence is the displayed location, not a number in the name.
        pos = text.rfind(f":{where[1]}")
        if pos < 0:
            return None
        start = pos
        while start > 0 and text[start - 1] != " ":
            start -= 1
        return start

    async def _on_click(self, event: events.Click) -> None:
        # Textual runs every class's handler in the MRO; skip Tree's own
        # toggle when the click was the end of a drag selection.
        if self.sel_moved:
            event.prevent_default()
            event.stop()
            return
        if event.button == 3:
            # Right-click used to open the source; it is now inert. Textual's
            # Tree toggles on any button, so swallow it explicitly.
            event.prevent_default()
            event.stop()
            return
        if event.button != 1:
            return
        start = self.source_col_at(event.y)
        if start is None or event.x < start:
            # Everything before the location is the node: keep Tree's
            # expand/collapse for branches, and its source opening for leaves.
            return
        # On the location (`file:line`): open the source without auto_expand.
        self.cursor_line = self.line_key(event.y)
        self.open_source_at(event.y)
        event.prevent_default()
        event.stop()


class SourceArea(TextArea):
    """Read-only source view that keeps a band on the tracked line.

    The caret sits at the *start* of the tracked line (TextArea ties the
    caret to the selection end, so a native whole-line selection would put
    it at the line's end); the band is painted in `render_line` instead,
    leaving the user's own cursor movement and selection free.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.tracked_line = -1

    def render_line(self, y: int) -> Strip:  # type: ignore[override]
        strip = super().render_line(y)
        if int(self.scroll_offset.y) + y == self.tracked_line:
            strip = Strip(Segment.apply_style(strip, post_style=SOURCE_LINE_STYLE))
        return strip


def copy_text(app: App, text: str) -> None:
    """OSC 52 through Textual, plus the system clipboard tools when present."""
    app.copy_to_clipboard(text)
    for cmd in (["wl-copy"], ["xclip", "-selection", "clipboard"], ["pbcopy"]):
        if shutil.which(cmd[0]):
            try:
                subprocess.run(cmd, input=text.encode(), timeout=2, check=False)
            except (OSError, subprocess.SubprocessError):
                pass
            break


def is_binary_file(path: str) -> bool:
    """True when `path` has no readable text source.

    A NUL byte in the first block is the classic binary signal (what file(1)
    uses); scripts such as /usr/bin/ldd or the python shims pass, while an
    ELF interpreter or a .so does not.
    """
    try:
        with open(path, "rb") as handle:
            return b"\0" in handle.read(1024)
    except OSError:
        return False


@dataclass
class Entry:
    node: Node
    text: Text
    is_def: bool = False


def compile_pattern(pattern: str) -> "re.Pattern[str]":
    if pattern.startswith("r:"):
        body = pattern[2:]
    else:
        body = re.escape(pattern)
    flags = 0 if any(ch.isupper() for ch in pattern) else re.IGNORECASE
    return re.compile(body, flags)


class HelpScreen(ModalScreen):
    BINDINGS = [Binding("escape,q,question_mark,enter", "dismiss", "Close")]

    def compose(self) -> ComposeResult:
        legend = "\n".join(f"  [{tag}]".ljust(18) + info for tag, info in TAG_INFO.items())
        yield Static(HELP + "\n[b]Tags[/b]\n" + legend.replace("[", "\\["), id="help")

    def action_dismiss(self) -> None:  # type: ignore[override]
        self.dismiss()


class ShflowApp(App):
    TITLE = "shflow"
    TABS = ("flow", "hot", "out", "src", "legend")
    CSS = """
    /* Textual docks every bottom-docked widget at the same edge rows, so the
    bottom area must be ONE docked container that stacks its children. */
    #bottom { dock: bottom; height: auto; }
    #indicators { height: 1; padding: 0 1; background: $panel; }
    #status { height: 1; padding: 0 1; color: $text-muted; }
    #searchbar { height: 3; display: none; }
    #searchbar.open { display: block; }
    Footer { dock: none; }
    #help { width: 100; max-width: 95%; padding: 1 2; margin: 2 4; background: $panel; border: round $accent; }
    HelpScreen { align: center middle; }
    DataTable { height: 1fr; }
    #source-title {
        height: 1;
        overflow: hidden;
        text-overflow: ellipsis;
        padding: 0 1;
        background: $panel;
        text-style: bold;
    }
    #source { height: 1fr; }
    """
    BINDINGS = [
        Binding("1", "tab('flow')", "Workflow"),
        Binding("2", "tab('hot')", "Hotspots"),
        Binding("3", "tab('out')", "Output"),
        Binding("4", "tab('src')", "Source"),
        Binding("5", "tab('legend')", "Legend"),
        Binding("slash", "open_search", "Search"),
        Binding("n", "next_match(1)", "Next", show=False),
        Binding("N,shift+n", "next_match(-1)", "Prev", show=False),
        Binding("escape", "clear_search", "Clear", show=False),
        Binding("question_mark", "help", "Help"),
        Binding("q", "quit", "Quit"),
        Binding("y,ctrl+c", "copy", "Copy", show=True),
    ]

    def __init__(
        self,
        root: Node,
        renderer: Any,
        hotspots: list,
        total_time: Optional[float],
        output: Optional[str],
        title: str = "",
        command: str = "",
        expand_depth: int = 4,
        components: Optional[list] = None,
    ) -> None:
        super().__init__()
        self.root_node = root
        self.renderer = renderer
        self.hotspots = hotspots
        self.total_time = total_time
        self.output_text = output
        self.info = title
        self.command = command
        self.expand_depth = expand_depth
        self.components = components or []
        # Search is per tab: a Workflow search/filter does not carry over.
        self.patterns: dict[str, Optional["re.Pattern[str]"]] = {t: None for t in self.TABS}
        self.pattern_texts: dict[str, str] = {t: "" for t in self.TABS}
        self.match_lists: dict[str, list[Any]] = {t: [] for t in self.TABS}
        self.match_indices: dict[str, int] = {t: -1 for t in self.TABS}
        self.filter_mode = False
        self.output_lines: list[str] = []
        self.legend_lines: list[str] = []
        self.hot_sort: tuple[str, bool] = ("time", True)
        self.source_file: Optional[str] = None
        self.source_line: int = 0

    # ---- layout -------------------------------------------------------

    def compose(self) -> ComposeResult:
        yield Header()
        with TabbedContent(initial="flow", id="tabs"):
            with TabPane("1 Workflow", id="flow"):
                yield SelectableTree("", id="tree")
            with TabPane("2 Hotspots", id="hot"):
                yield SelectableTable(id="table", cursor_type="row", zebra_stripes=True)
            with TabPane("3 Output", id="out"):
                yield TextArea(
                    "", id="log", read_only=True, show_line_numbers=False, soft_wrap=False
                )
            with TabPane("4 Source", id="src"):
                yield Static("", id="source-title")
                yield SourceArea(
                    "", id="source", read_only=True, show_line_numbers=True, soft_wrap=False
                )
            with TabPane("5 Legend / Components" if self.components else "5 Legend", id="legend"):
                yield TextArea("", id="legend-text", read_only=True, soft_wrap=False)
        with Vertical(id="bottom"):
            yield Static("", id="indicators")
            yield Static("", id="status")
            with Horizontal(id="searchbar"):
                yield Input(placeholder="search  (plain text, or r:regex)", id="search")
            yield Footer()

    def on_mount(self) -> None:
        self.title = "shflow  ·  " + self.command
        self.sub_title = self.info
        self.query_one("#tree", Tree).focus()
        self.build_tree()
        self.build_table()
        self.build_output()
        self.build_legend()
        self.set_status("")
        self.update_indicators()
        # Preload the first row's source so the tab is not empty.
        tree = self.query_one("#tree", Tree)
        if tree.root.children:
            entry = tree.root.children[0].data
            if isinstance(entry, Entry):
                self.open_node_source(entry, switch=False)

    # ---- workflow tab -------------------------------------------------

    def node_text(self, node: Node) -> Text:
        r = self.renderer
        label = r.label(node) + r.time_suffix(node)
        return Text.from_ansi(label)

    def def_text(self, node: Node) -> Optional[Text]:
        """The `def file:line` of a resolved function call, as its own row."""
        text = Text.from_ansi(self.renderer.def_line(node))
        return text if text.plain else None

    def keep(self, node: Node) -> bool:
        """With filtering, keep nodes that match or have a matching descendant."""
        pat = self.patterns["flow"]   # not the active tab's pattern
        if pat is None or not self.filter_mode:
            return True
        if pat.search(self.node_text(node).plain):
            return True
        return any(self.keep(edge.target) for edge in node.children if not edge.target.hidden)

    def build_tree(self) -> None:
        tree = self.query_one("#tree", SelectableTree)
        tree.clear_selection()
        tree.clear()
        self.renderer.last_file = ""
        tree.root.data = Entry(self.root_node, self.node_text(self.root_node))
        tree.root.set_label(tree.root.data.text)
        tree.root.allow_expand = bool(self.root_node.children)
        self.add_children(tree.root, self.root_node, 1)
        tree.root.expand()

    def add_children(self, parent: TreeNode, node: Node, depth: int) -> None:
        children = [e.target for e in node.children if not e.target.hidden and self.keep(e.target)]
        for child in children:
            text = self.node_text(child)
            entry = Entry(child, text)
            sub = [e for e in child.children if not e.target.hidden and self.keep(e.target)]
            definition = self.def_text(child)
            if sub and not child.truncated:
                tn = parent.add(text, data=entry, expand=depth < self.expand_depth)
                # Like the CLI, the definition of a resolved call is its own
                # dim line right under the call, before the body.
                if definition is not None:
                    tn.add_leaf(definition, data=Entry(child, definition, is_def=True))
                self.add_children(tn, child, depth + 1)
            else:
                parent.add_leaf(text, data=entry)
                if definition is not None:
                    parent.add_leaf(definition, data=Entry(child, definition, is_def=True))

    def tree_nodes(self) -> list[TreeNode]:
        tree = self.query_one("#tree", Tree)
        out: list[TreeNode] = []

        def walk(tn: TreeNode) -> None:
            out.append(tn)
            for child in tn.children:
                walk(child)

        walk(tree.root)
        return out

    def reveal(self, tn: TreeNode) -> None:
        parent = tn.parent
        while parent is not None:
            parent.expand()
            parent = parent.parent

    def goto(self, tn: TreeNode) -> None:
        """Expand the ancestors, then move the cursor once the tree lines are rebuilt."""
        self.reveal(tn)
        tree = self.query_one("#tree", Tree)

        def move() -> None:
            tree.move_cursor(tn)
            tree.scroll_to_node(tn)

        tree.call_after_refresh(move)

    def on_tree_node_highlighted(self, event: Tree.NodeHighlighted) -> None:
        entry = event.node.data
        if isinstance(entry, Entry):
            n = entry.node
            where = f"{n.file}:{n.line}" if n.file and n.line else ""
            if entry.is_def:
                self.set_status(f"definition  {where}".strip())
            else:
                self.set_status(f"{n.kind}  {where}  {n.args}".strip())
            # Keep the Source tab in sync in the background.
            self.open_node_source(entry, switch=False)

    def on_tree_node_selected(self, event: Tree.NodeSelected) -> None:
        entry = event.node.data
        if not isinstance(entry, Entry):
            return
        # Clicking (or pressing Enter on) a leaf row -- an external command, a
        # script, a `def` row -- opens its source; branch rows keep their
        # expand/collapse meaning, and `o` opens them explicitly.
        if entry.is_def or not event.node.children:
            self.open_node_source(entry, switch=True)

    # ---- hotspots tab -------------------------------------------------

    def build_table(self) -> None:
        table = self.query_one("#table", DataTable)
        table.clear(columns=True)
        if not self.hotspots:
            table.add_column("info")
            table.add_row("no timing data (timing needs --trace and is disabled by --no-timing)")
            return
        table.add_column("#", key="rank")
        table.add_column("time", key="time")
        table.add_column("share", key="share")
        table.add_column("count", key="count")
        table.add_column("location", key="loc")
        table.add_column("command", key="cmd")
        rows = []
        for seconds, count, cmd, file, line in self.hotspots:
            share = 100.0 * seconds / self.total_time if self.total_time else 0.0
            where = f"{self.renderer._short_path(file)}" if file else ""
            if file and line:
                where += f":{line}"
            rows.append((seconds, share, count, where, cmd, file, line))
        key, reverse = self.hot_sort
        index = {"time": 0, "share": 1, "count": 2, "loc": 3, "cmd": 4, "rank": 0}[key]
        rows.sort(key=lambda r: r[index], reverse=reverse)
        pat = self.patterns["hot"]   # a Workflow search must not filter Hotspots
        n = 0
        for seconds, share, count, where, cmd, file, line in rows:
            if pat is not None and not (pat.search(cmd) or pat.search(where)):
                continue
            n += 1
            # Text cells skip Textual's markup parsing: traced commands such as
            # awk -F "[/-]" would otherwise raise MarkupError in the renderer.
            table.add_row(
                str(n), format_seconds(seconds), f"{share:.0f}%", str(count),
                Text(where), Text(cmd[:200]),
                key=f"{file}\0{line}\0{cmd}",
            )

    def on_data_table_header_selected(self, event: DataTable.HeaderSelected) -> None:
        key = str(event.column_key.value)
        if key == self.hot_sort[0]:
            self.hot_sort = (key, not self.hot_sort[1])
        else:
            self.hot_sort = (key, key in ("time", "share", "count"))
        self.build_table()

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        if event.row_key.value is None or "\0" not in str(event.row_key.value):
            return
        file, line, cmd = str(event.row_key.value).split("\0", 2)
        word = cmd.split(None, 1)[0].rsplit("/", 1)[-1] if cmd.split() else ""
        target = None
        for tn in self.tree_nodes():
            entry = tn.data
            if not isinstance(entry, Entry) or entry.is_def:
                continue
            n = entry.node
            if n.file == file and str(n.line) == line and (not word or word in n.name or word in n.args):
                target = tn
                break
        if target is None:
            self.set_status("no matching node in the workflow tree")
            return
        self.action_tab("flow")
        self.goto(target)

    # ---- output tab ---------------------------------------------------

    def build_output(self) -> None:
        # A read-only TextArea gives native selection by character (drag,
        # double-click word, Shift+arrows) and Ctrl+C copy.
        log = self.query_one("#log", TextArea)
        if self.output_text is None:
            log.load_text("no command output captured (use --trace)")
            self.output_lines = []
            return
        lines = self.output_text.splitlines()
        if len(lines) > MAX_OUTPUT_LINES:
            lines = [f"... {len(lines) - MAX_OUTPUT_LINES} earlier lines omitted ..."] + lines[-MAX_OUTPUT_LINES:]
        self.output_lines = lines
        log.load_text("\n".join(lines))

    def render_output(self, current: int = -1) -> None:
        """Select the current match in the output (the TextArea has no per-match styling)."""
        log = self.query_one("#log", TextArea)
        if current < 0 or self.pattern is None or current >= len(self.output_lines):
            return
        match = self.pattern.search(self.output_lines[current])
        if match is None:
            return
        end = max(match.end(), match.start() + 1)
        log.selection = Selection((current, match.start()), (current, end))
        log.scroll_to(y=max(0, current - 3), animate=False)

    # ---- legend tab ----------------------------------------------------

    def build_legend(self) -> None:
        """The path contractions and tag legend, off the status line."""
        lines = ["Directory prefixes (short forms used in the tree and Source header)"]
        if self.renderer.common_prefix:
            lines.append(f"  …  = {self.renderer.common_prefix}")
        for i, path in enumerate(self.renderer.extra_prefixes, start=2):
            lines.append(f"  …{i} = {path}")
        if not self.renderer.common_prefix and not self.renderer.extra_prefixes:
            lines.append("  (none — all paths are shown in full)")
        lines += ["", "Tags (the bracketed labels on tree rows)"]
        lines += [f"  [{tag}]".ljust(18) + info for tag, info in TAG_INFO.items()]
        if self.components:
            lines += [""]
            lines += self.renderer.component_lines(self.components, plain=True)
            while lines and lines[-1] == "":
                lines.pop()
        self.legend_lines = lines
        self.query_one("#legend-text", TextArea).load_text("\n".join(lines))

    # ---- tabs and search ----------------------------------------------

    def active_tab(self) -> str:
        return self.query_one("#tabs", TabbedContent).active

    # Each tab keeps its own search state; the simple names below always
    # refer to the active tab, so the existing search code stays unchanged.
    @property
    def pattern(self) -> Optional["re.Pattern[str]"]:
        return self.patterns.get(self.active_tab())

    @pattern.setter
    def pattern(self, value: Optional["re.Pattern[str]"]) -> None:
        self.patterns[self.active_tab()] = value

    @property
    def pattern_text(self) -> str:
        return self.pattern_texts.get(self.active_tab(), "")

    @pattern_text.setter
    def pattern_text(self, value: str) -> None:
        self.pattern_texts[self.active_tab()] = value

    @property
    def matches(self) -> list[Any]:
        return self.match_lists.setdefault(self.active_tab(), [])

    @matches.setter
    def matches(self, value: list[Any]) -> None:
        self.match_lists[self.active_tab()] = value

    @property
    def match_index(self) -> int:
        return self.match_indices.get(self.active_tab(), -1)

    @match_index.setter
    def match_index(self, value: int) -> None:
        self.match_indices[self.active_tab()] = value

    def update_indicators(self) -> None:
        """Keep the persistent search/filter readout in sync."""
        tab_id = self.active_tab()
        tab = {"flow": "Workflow", "hot": "Hotspots", "out": "Output",
               "src": "Source", "legend": "Legend"}[tab_id]
        if self.pattern is None:
            text = Text.assemble((f"{tab}: ", "dim"), ("no search", "dim"))
        else:
            count = f"  {self.match_index + 1}/{len(self.matches)}" if self.matches else "  0/0"
            parts = [
                (f"{tab}: ", "dim"),
                ("/" + self.pattern_text, "bold cyan"),
            ]
            if tab_id == "flow":   # `f` only exists in the Workflow tab
                parts.append((("  FILTER ON" if self.filter_mode else "  filter off"),
                              "bold yellow" if self.filter_mode else "dim"))
            parts.append((count, "dim"))
            parts.append(("  · Esc clears search", "dim"))
            text = Text.assemble(*parts)
        self.query_one("#indicators", Static).update(text)

    def action_tab(self, name: str) -> None:
        self.query_one("#tabs", TabbedContent).active = name
        # Focus now as well: when the tab is already active there is no
        # TabActivated event, so the sync below would not run (e.g. after a
        # search submitted from the Input).
        focus = {"flow": "#tree", "hot": "#table", "out": "#log",
                 "src": "#source", "legend": "#legend-text"}[name]
        self.query_one(focus).focus()

    def sync_tab_focus(self) -> None:
        """Focus the active pane's widget after any tab activation.

        A mouse click on a tab header only changes `TabbedContent.active`;
        focus stays in the old pane, so the footer keeps showing its bindings.
        Focusing the new widget changes `active_bindings`, which makes Textual
        recompose the footer with the right menu.
        """
        focus = {"flow": "#tree", "hot": "#table", "out": "#log",
                 "src": "#source", "legend": "#legend-text"}[self.active_tab()]
        self.query_one(focus).focus()

    # ---- source tab ---------------------------------------------------

    # Syntax highlighting needs the matching tree-sitter grammar
    # (bash/zsh ship with shflow; python via requirements.txt).
    SOURCE_LANGUAGES = {".py": "python", ".sh": "bash", ".bash": "bash", ".zsh": "zsh"}

    def source_language(self, path: str) -> Optional[str]:
        language = self.SOURCE_LANGUAGES.get(os.path.splitext(path)[1])
        if language:
            return language
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as handle:
                first = handle.readline()
        except OSError:
            return None
        for name in ("zsh", "bash", "python"):
            if name in first:
                return name
        return None

    def source_location(self, entry: Entry) -> Optional[tuple[str, int]]:
        """The (file, line) a tree row names, mirroring what its label shows.

        A function row points at its call site, a `def` row at the
        definition; every other row at its own location.
        """
        n = entry.node
        if entry.is_def or not getattr(n, "call_file", None):
            return (n.file, n.line) if n.file and n.line else None
        if n.call_line:
            return (n.call_file, n.call_line)
        return (n.file, n.line) if n.file and n.line else None

    def open_source(self, file: str, line: int, switch: bool = True) -> None:
        """Show `file` in the Source tab with `line` marked."""
        src = self.query_one("#source", TextArea)
        if file != self.source_file:
            try:
                with open(file, "r", encoding="utf-8", errors="replace") as handle:
                    text = handle.read(2_000_000)
            except OSError:
                if switch:
                    self.set_status(f"cannot read {file}")
                return
            src.load_text(text)
            try:
                src.language = self.source_language(file)
            except Exception:
                src.language = None
            self.source_file = file
        self.source_line = line or 1
        self.query_one("#source-title", Static).update(self.source_title())
        # Positioning scrolls the view; only do it while the tab is (or
        # becomes) visible, not on every background sync.
        if switch or self.active_tab() == "src":
            self.position_source()
        if switch:
            self.action_tab("src")
            self.set_status(f"{file}:{self.source_line}")

    def source_title(self, width: int = 0) -> str:
        """The Source header: contracted like the tree, file name kept.

        The `…`/`…2` prefixes mean the same as everywhere else; if the short
        form still does not fit the header, keep only the last path
        components so the file name stays visible (the full path is shown
        in the status line when the tab opens).
        """
        shown = self.renderer._short_path(self.source_file)
        text = f"{shown}:{self.source_line}"
        if width <= 0:
            try:
                width = self.query_one("#source-title").container_size.width - 2
            except Exception:
                width = 0
        if width > 0 and len(text) > width:
            parts = shown.split("/")
            for keep in (2, 1):
                if len(parts) > keep:
                    candidate = "…/" + "/".join(parts[-keep:]) + f":{self.source_line}"
                    if len(candidate) <= width:
                        return candidate
            return "…" + text[-(width - 1):]
        return text

    def position_source(self) -> None:
        """Caret at the start of the tracked line, and the line banded."""
        if not self.source_file:
            return
        src = self.query_one("#source", SourceArea)
        row = max(0, self.source_line - 1)
        src.tracked_line = row
        src.move_cursor((row, 0), select=False, center=True)
        src.refresh()
        # The header was sized while the tab may have been hidden; refresh it
        # now that its real width is known.
        self.query_one("#source-title", Static).update(self.source_title())

    def open_node_source(self, entry: Entry, switch: bool) -> None:
        where = self.source_location(entry)
        if where is None:
            if switch:
                self.set_status("no source location for this row")
            return
        self.open_source(where[0], where[1], switch=switch)

    def hotspot_source(self, row: int) -> Optional[tuple[str, int]]:
        """The (file, line) encoded in a hotspot row's key, if it has one."""
        table = self.query_one("#table", SelectableTable)
        if not 0 <= row < table.row_count:
            return None
        key = str(table.coordinate_to_cell_key(Coordinate(row, 0)).row_key.value)
        if "\0" not in key:
            return None  # e.g. the "no timing data" placeholder row
        file, line, _cmd = key.split("\0", 2)
        return (file, int(line) if line.isdigit() else 1) if file else None

    def open_hotspot_source(self, file: str, line: int) -> None:
        """Open a hotspot row's location; a binary has no source to show."""
        if is_binary_file(file):
            self.set_status(f"{self.renderer._short_path(file)} — binary, no source to open")
            return
        self.open_source(file, line)

    def action_open_source(self) -> None:
        """`o`: open the highlighted workflow row, or the cursor hotspot row."""
        tab = self.active_tab()
        if tab == "flow":
            tree = self.query_one("#tree", SelectableTree)
            entry = tree.cursor_node.data if tree.cursor_node is not None else None
            if isinstance(entry, Entry):
                self.open_node_source(entry, switch=True)
        elif tab == "hot":
            table = self.query_one("#table", SelectableTable)
            where = self.hotspot_source(table.cursor_row)
            if where is not None:
                self.open_hotspot_source(*where)

    def on_tabbed_content_tab_activated(self, event: TabbedContent.TabActivated) -> None:
        if getattr(event.pane, "id", None) == "src":
            self.position_source()
        if self.pattern is not None:
            self.run_search(keep_position=True)
        self.update_indicators()
        self.call_after_refresh(self.sync_tab_focus)

    def set_status(self, text: str) -> None:
        extra = ""
        if self.pattern is not None:
            mode = " [filter]" if self.filter_mode else ""
            extra = f"  /{self.pattern_text}{mode}  " + (
                f"{self.match_index + 1}/{len(self.matches)} matches" if self.matches else "no matches"
            )
        content = (text + extra) if text or extra else "q quit · ? help · / search"
        # A plain string is parsed as Rich markup by Static; traced shell text
        # (node args, search patterns) may contain "[/...]" and crash, so
        # hand over a Text, which is rendered verbatim.
        self.query_one("#status", Static).update(Text(content))

    def action_help(self) -> None:
        self.push_screen(HelpScreen())

    def action_open_search(self) -> None:
        bar = self.query_one("#searchbar")
        bar.add_class("open")
        box = self.query_one("#search", Input)
        box.value = self.pattern_text
        box.focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.query_one("#searchbar").remove_class("open")
        text = event.value.strip()
        if not text:
            self.action_clear_search()
            return
        try:
            self.pattern = compile_pattern(text)
        except re.error as exc:
            self.pattern = None
            self.set_status(f"bad regex: {exc}")
            self.action_tab(self.active_tab())
            return
        self.pattern_text = text
        self.run_search()
        self.action_tab(self.active_tab())

    def action_copy(self) -> None:
        """Copy the dragged lines, else the cursor line (tree) or row (hotspots)."""
        tab = self.active_tab()
        text = ""
        if tab == "flow":
            tree = self.query_one("#tree", SelectableTree)
            text = tree.selected_text()
            if not text and tree.cursor_line >= 0 and tree.line_count():
                text = tree.line_text(tree.cursor_line).strip()
        elif tab == "out":
            text = self.query_one("#log", TextArea).selected_text
        elif tab in ("src", "legend"):
            area = self.query_one("#source" if tab == "src" else "#legend-text", TextArea)
            text = area.selected_text
            if not text:
                # No selection: copy the line the caret is on.
                row, _column = area.cursor_location
                try:
                    text = str(area.document[row])
                except IndexError:
                    text = ""
        elif tab == "hot":
            table = self.query_one("#table", SelectableTable)
            text = table.selected_text()
            if not text and table.row_count and table.cursor_row >= 0:
                text = "\t".join(str(c) for c in table.get_row_at(table.cursor_row))
        if not text:
            self.set_status("nothing to copy (drag over lines first)")
            return
        copy_text(self, text)
        self.set_status(f"copied {len(text.splitlines())} line(s) to the clipboard")

    def action_copy_subtree(self) -> None:
        if self.active_tab() != "flow":
            return
        tree = self.query_one("#tree", SelectableTree)
        if tree.cursor_node is None:
            return
        lines: list[str] = []

        def walk(tn: TreeNode, depth: int) -> None:
            entry = tn.data
            text = entry.text.plain if isinstance(entry, Entry) else str(tn.label)
            lines.append("    " * depth + text)
            for child in tn.children:
                walk(child, depth + 1)

        walk(tree.cursor_node, 0)
        copy_text(self, "\n".join(lines))
        self.set_status(f"copied subtree ({len(lines)} lines) to the clipboard")

    def action_clear_search(self) -> None:
        self.query_one("#tree", SelectableTree).clear_selection()
        self.query_one("#table", SelectableTable).clear_selection()
        self.query_one("#searchbar").remove_class("open")
        had = self.pattern is not None
        self.pattern = None
        self.pattern_text = ""
        self.matches = []
        self.match_index = -1
        self.filter_mode = False
        if had:
            self.refresh_views()
        self.action_tab(self.active_tab())
        self.set_status("")
        self.update_indicators()

    def action_toggle_filter(self) -> None:
        if self.pattern is None:
            self.set_status("search first with /")
            return
        self.filter_mode = not self.filter_mode
        self.run_search()
        self.update_indicators()

    def refresh_views(self) -> None:
        self.build_tree()
        self.build_table()

    def run_search(self, keep_position: bool = False) -> None:
        assert self.pattern is not None
        tab = self.active_tab()
        self.matches = []
        if tab == "flow":
            self.build_tree()
            for tn in self.tree_nodes():
                entry = tn.data
                if not isinstance(entry, Entry):
                    continue
                hits = list(self.pattern.finditer(entry.text.plain))
                if hits:
                    styled = entry.text.copy()
                    for m in hits:
                        if m.end() > m.start():
                            styled.stylize(MATCH_STYLE, m.start(), m.end())
                    tn.set_label(styled)
                    self.matches.append(tn)
        elif tab == "hot":
            self.build_table()
            table = self.query_one("#table", DataTable)
            self.matches = list(range(table.row_count))
        elif tab == "src":
            src = self.query_one("#source", TextArea)
            self.matches = [
                index for index, line in enumerate(src.text.splitlines())
                if self.pattern.search(line)
            ]
        elif tab == "legend":
            self.matches = [
                i for i, line in enumerate(self.legend_lines) if self.pattern.search(line)
            ]
        else:
            self.matches = [i for i, line in enumerate(self.output_lines) if self.pattern.search(line)]
        self.match_index = -1
        if self.matches:
            self.action_next_match(1)
        else:
            self.set_status("")
        self.update_indicators()

    def action_next_match(self, step: int) -> None:
        if not self.matches:
            return
        self.match_index = (self.match_index + step) % len(self.matches)
        tab = self.active_tab()
        target = self.matches[self.match_index]
        if tab == "flow":
            self.goto(target)
        elif tab == "hot":
            self.query_one("#table", DataTable).move_cursor(row=target)
        elif tab == "src":
            self.query_one("#source", TextArea).move_cursor(
                (target, 0), select=False, center=True
            )
        elif tab == "legend":
            self.query_one("#legend-text", TextArea).move_cursor(
                (target, 0), select=False, center=True
            )
        else:
            self.render_output(current=target)
        self.set_status("")
        self.update_indicators()

    # ---- tree keys ----------------------------------------------------

    def on_key(self, event: Any) -> None:
        if self.active_tab() != "flow" or isinstance(self.focused, Input):
            return
        tree = self.query_one("#tree", Tree)
        node = tree.cursor_node
        if node is None:
            return
        key = event.key
        if key == "right":
            node.expand()
        elif key == "left":
            if node.is_expanded:
                node.collapse()
            elif node.parent is not None:
                tree.move_cursor(node.parent)
        elif key == "asterisk":
            node.expand_all()
        elif key == "x":
            tree.root.expand_all()
        elif key == "z":
            tree.root.collapse_all()
            tree.root.expand()
        else:
            return
        event.stop()
