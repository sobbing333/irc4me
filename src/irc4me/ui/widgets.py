"""Custom Textual widgets: the message log, the input line and the paste prompt."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from textual import events
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Input, OptionList, RichLog, Static

from ..buffers import Buffer, BufferKind, Line
from ..commands import all_command_names


class MessageLog(RichLog):
    """Scrollback for one buffer.

    RichLog renders each line once, at the width it had at the time. A chat
    client must re-wrap on resize, so this re-renders from the buffer's model
    whenever the width changes, and only follows new lines when the user is
    already at the bottom (scrolling up to read history isn't interrupted).
    """

    def __init__(self, buf: Buffer, render: Callable[[Line], object], **kwargs) -> None:
        max_strips = (buf.lines.maxlen or 2000) * 4
        super().__init__(wrap=True, markup=False, highlight=False, auto_scroll=False,
                         max_lines=max_strips, **kwargs)
        self.buf = buf
        self._line_renderer = render
        self._width: int | None = None
        self._resize_timer = None

    def on_resize(self, event: events.Resize) -> None:
        event.prevent_default()  # skip RichLog's deferred-write replay; we rebuild instead
        width = self.scrollable_content_region.width
        if width <= 0:
            return
        self._size_known = True
        if width == self._width:
            return
        if self._width is None:
            self._width = width
            self.rebuild(follow=True)
            return
        # Wait for the terminal to stop resizing before re-wrapping everything.
        follow = self.is_vertical_scroll_end
        if self._resize_timer is not None:
            self._resize_timer.stop()
        self._resize_timer = self.set_timer(0.15, lambda: self._apply_width(width, follow))

    def _apply_width(self, width: int, follow: bool) -> None:
        self._resize_timer = None
        if width != self._width:
            self._width = width
            self.rebuild(follow)

    def rebuild(self, follow: bool = True) -> None:
        if self._width is None:
            return
        self.clear()
        for line in self.buf.lines:
            self.write(self._line_renderer(line), width=self._width, scroll_end=False)
        if follow:
            self.scroll_end(animate=False, immediate=True)

    def add(self, line: Line) -> None:
        if self._width is None:
            return  # not laid out yet; the first resize renders from the model
        follow = self.is_vertical_scroll_end
        self.write(self._line_renderer(line), width=self._width, scroll_end=follow, animate=False)

    @property
    def scrolled_back(self) -> bool:
        return self._width is not None and not self.is_vertical_scroll_end


class SideList(OptionList, can_focus=False):
    """An OptionList that never steals focus from the input line."""


@dataclass
class _Completion:
    start: int
    matches: list[str]
    suffix: str
    index: int = -1
    end: int = 0
    value: str = ""


class ChatInput(Input):
    BINDINGS = [
        Binding("tab", "complete(1)", show=False),
        Binding("shift+tab", "complete(-1)", show=False),
        Binding("up", "history(-1)", show=False),
        Binding("down", "history(1)", show=False),
    ]

    def __init__(self, session, on_multiline_paste: Callable[[str], None], **kwargs) -> None:
        super().__init__(placeholder="Message, or /help", **kwargs)
        self.session = session
        self.on_multiline_paste = on_multiline_paste
        self.history: list[str] = []
        self._history_pos: int | None = None
        self._draft = ""
        self._completion: _Completion | None = None

    # --------------------------------------------------------------- submit
    async def action_submit(self) -> None:
        text = self.value
        if not text:
            return
        if not self.history or self.history[-1] != text:
            self.history.append(text)
            del self.history[:-500]
        self._history_pos = None
        self.value = ""
        self.session.handle_input(text, self.session.active)

    # -------------------------------------------------------------- history
    def action_history(self, step: int) -> None:
        if not self.history:
            return
        if self._history_pos is None:
            if step > 0:
                return
            self._draft = self.value
            self._history_pos = len(self.history)
        pos = max(0, self._history_pos + step)
        if pos >= len(self.history):
            self._history_pos = None
            self.value = self._draft
        else:
            self._history_pos = pos
            self.value = self.history[pos]
        self.cursor_position = len(self.value)

    # ----------------------------------------------------------- completion
    def _candidates(self, word: str, at_start: bool) -> tuple[list[str], str]:
        session = self.session
        fold = session.client.fold
        if at_start and word.startswith("/"):
            pool = ["/" + name for name in all_command_names()]
            suffix = " "
        elif session.client.is_channel(word):
            pool = [b.name for b in session.buffer_list if b.kind is BufferKind.CHANNEL]
            suffix = " "
        else:
            pool = session.completions(session.active)
            suffix = ": " if at_start else " "
        prefix = fold(word)
        return [c for c in pool if fold(c).startswith(prefix)], suffix

    def action_complete(self, step: int) -> None:
        value, cursor = self.value, self.cursor_position
        comp = self._completion
        if comp is None or comp.value != value or comp.end != cursor:
            start = value.rfind(" ", 0, cursor) + 1
            word = value[start:cursor]
            if not word:
                return
            matches, suffix = self._candidates(word, at_start=start == 0)
            if not matches:
                self.app.bell()
                return
            comp = self._completion = _Completion(start, matches, suffix, end=cursor)
        comp.index = (comp.index + step) % len(comp.matches)
        choice = comp.matches[comp.index] + comp.suffix
        new_value = value[:comp.start] + choice + value[comp.end:]
        comp.end = comp.start + len(choice)
        comp.value = new_value
        self.value = new_value
        self.cursor_position = comp.end

    def insert_nick(self, nick: str) -> None:
        if not self.value:
            self.value = f"{nick}: "
            self.cursor_position = len(self.value)
        else:
            self.insert_text_at_cursor(nick + " ")
        self.focus()

    # ---------------------------------------------------------------- paste
    def _on_paste(self, event: events.Paste) -> None:
        text = event.text.replace("\r\n", "\n").replace("\r", "\n").strip("\n")
        if "\n" in text:
            event.prevent_default()
            event.stop()
            self.on_multiline_paste(self.value + text)
            return
        # single line: let Input handle it normally


class PasteScreen(ModalScreen[bool]):
    """Confirm before sending a multi-line paste: one stray paste can flood a channel."""

    BINDINGS = [Binding("escape", "dismiss(False)", show=False),
                Binding("y", "dismiss(True)", show=False),
                Binding("n", "dismiss(False)", show=False)]

    def __init__(self, lines: list[str], target: str) -> None:
        super().__init__()
        self.lines = lines
        self.target = target

    def compose(self) -> ComposeResult:
        preview = "\n".join(line[:120] for line in self.lines[:6])
        if len(self.lines) > 6:
            preview += f"\n… and {len(self.lines) - 6} more"
        with Vertical(id="paste-dialog"):
            yield Static(f"Send {len(self.lines)} lines to {self.target}?", id="paste-title")
            yield Static(preview, id="paste-preview", markup=False)
            with Horizontal(id="paste-buttons"):
                yield Button("Send (y)", variant="primary", id="send")
                yield Button("Cancel (n)", id="cancel")

    def on_mount(self) -> None:
        self.query_one("#send", Button).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(event.button.id == "send")
