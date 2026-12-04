"""Interactive 3-tab terminal UI for shflow (requires the optional `textual`)."""

from __future__ import annotations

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
from textual.containers import Horizontal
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

[b]Tabs[/b]      1 workflow · 2 hotspots · 3 output · Tab / Shift+Tab · click a tab
[b]Tree[/b]      click or Space/Enter toggle · ← collapse · → expand
           * expand subtree · z collapse all · x expand all
[b]Search[/b]    / open · Enter run · n / N next / previous · Esc clear
           plain text, or a regex with the prefix  r:
           (smart case: lowercase pattern ignores case)
           f toggles filter mode (workflow tab): hide non-matching branches
[b]Hotspots[/b]  click a column header to sort · Enter jumps to the workflow node
[b]Select[/b]    drag with the left button to select characters (all tabs; double-click a word in Output)
           y or Ctrl+C copy the selection (cursor line/row if none) · Y copy subtree
           Esc clears the selection · Shift+drag uses the terminal's own selection
[b]Other[/b]     ? this help · q quit
"""


SELECT_STYLE = Style(bgcolor="blue", color="white")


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
    def line_count(self) -> int:
        return self.row_count + 1

    def line_key(self, y: int) -> int:
        return y if y == 0 else int(self.scroll_offset.y) + y

    async def _on_click(self, event: events.Click) -> None:
        if self.sel_moved:
            event.prevent_default()
            event.stop()


class SelectableTree(LineSelectMixin, Tree):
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

    async def _on_click(self, event: events.Click) -> None:
        # Textual runs every class's handler in the MRO; skip Tree's own
        # toggle when the click was the end of a drag selection.
        if self.sel_moved:
            event.prevent_default()
            event.stop()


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


@dataclass
class Entry:
    node: Node
    text: Text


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
    CSS = """
    #searchbar { dock: bottom; height: 3; display: none; }
    #searchbar.open { display: block; }
    #status { dock: bottom; height: 1; padding: 0 1; color: $text-muted; }
    #help { width: 100; max-width: 95%; padding: 1 2; margin: 2 4; background: $panel; border: round $accent; }
    HelpScreen { align: center middle; }
    DataTable { height: 1fr; }
    """
    BINDINGS = [
        Binding("1", "tab('flow')", "Workflow"),
        Binding("2", "tab('hot')", "Hotspots"),
        Binding("3", "tab('out')", "Output"),
        Binding("slash", "open_search", "Search"),
        Binding("n", "next_match(1)", "Next", show=False),
        Binding("N,shift+n", "next_match(-1)", "Prev", show=False),
        Binding("f", "toggle_filter", "Filter"),
        Binding("escape", "clear_search", "Clear", show=False),
        Binding("question_mark", "help", "Help"),
        Binding("q", "quit", "Quit"),
        Binding("y,ctrl+c", "copy", "Copy", show=True),
        Binding("Y,shift+y", "copy_subtree", "Copy subtree", show=False),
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
        self.pattern: Optional["re.Pattern[str]"] = None
        self.pattern_text = ""
        self.filter_mode = False
        self.matches: list[Any] = []
        self.match_index = -1
        self.output_lines: list[str] = []
        self.hot_sort: tuple[str, bool] = ("time", True)

    # ---- layout -------------------------------------------------------

    def compose(self) -> ComposeResult:
        yield Header()
        with TabbedContent(initial="flow", id="tabs"):
            with TabPane("Workflow", id="flow"):
                yield SelectableTree("", id="tree")
            with TabPane("Hotspots", id="hot"):
                yield SelectableTable(id="table", cursor_type="row", zebra_stripes=True)
            with TabPane("Output", id="out"):
                yield TextArea(
                    "", id="log", read_only=True, show_line_numbers=False, soft_wrap=False
                )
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
        self.set_status("")

    # ---- workflow tab -------------------------------------------------

    def node_text(self, node: Node) -> Text:
        r = self.renderer
        label = r.label(node) + r.time_suffix(node)
        text = Text.from_ansi(label)
        definition = r.def_line(node)
        if definition:
            text.append("  ")
            text.append_text(Text.from_ansi(definition))
        return text

    def keep(self, node: Node) -> bool:
        """With filtering, keep nodes that match or have a matching descendant."""
        if self.pattern is None or not self.filter_mode:
            return True
        if self.pattern.search(self.node_text(node).plain):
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
            if sub and not child.truncated:
                tn = parent.add(text, data=entry, expand=depth < self.expand_depth)
                self.add_children(tn, child, depth + 1)
            else:
                parent.add_leaf(text, data=entry)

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
            self.set_status(f"{n.kind}  {where}  {n.args}".strip())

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
            where = f"{self.renderer._short_path(file)}:{line}" if file and line else ""
            rows.append((seconds, share, count, where, cmd, file, line))
        key, reverse = self.hot_sort
        index = {"time": 0, "share": 1, "count": 2, "loc": 3, "cmd": 4, "rank": 0}[key]
        rows.sort(key=lambda r: r[index], reverse=reverse)
        pat = self.pattern if self.pattern is not None else None
        n = 0
        for seconds, share, count, where, cmd, file, line in rows:
            if pat is not None and self.filter_mode is not None and not (pat.search(cmd) or pat.search(where)):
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
            if not isinstance(entry, Entry):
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

    # ---- tabs and search ----------------------------------------------

    def active_tab(self) -> str:
        return self.query_one("#tabs", TabbedContent).active

    def action_tab(self, name: str) -> None:
        self.query_one("#tabs", TabbedContent).active = name
        focus = {"flow": "#tree", "hot": "#table", "out": "#log"}[name]
        self.query_one(focus).focus()

    def on_tabbed_content_tab_activated(self, event: TabbedContent.TabActivated) -> None:
        if self.pattern is not None:
            self.run_search(keep_position=True)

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

    def action_toggle_filter(self) -> None:
        if self.pattern is None:
            self.set_status("search first with /")
            return
        self.filter_mode = not self.filter_mode
        self.run_search()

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
        else:
            self.matches = [i for i, line in enumerate(self.output_lines) if self.pattern.search(line)]
        self.match_index = -1
        if self.matches:
            self.action_next_match(1)
        else:
            self.set_status("")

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
        else:
            self.render_output(current=target)
        self.set_status("")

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
