"""Turning buffers, lines and members into Rich renderables."""

from __future__ import annotations

import zlib
from collections import OrderedDict
from collections.abc import Callable

from rich.console import Console, ConsoleOptions, RenderResult
from rich.style import Style as RichStyle
from rich.text import Text

from .. import buffers as B
from ..buffers import Activity, Buffer, BufferKind, Line
from ..irc import formatting

# Readable on dark and light backgrounds alike.
NICK_COLORS = (
    "#e06c75", "#98c379", "#d19a66", "#61afef", "#c678dd", "#56b6c2",
    "#e5a50a", "#2ec27e", "#f66151", "#8f8fff", "#dc8add", "#3fb3ad",
)
EVENT_STYLES = {
    B.JOIN: "green", B.PART: "red", B.QUIT: "red", B.KICK: "bold red", B.NICK: "cyan",
    B.MODE: "cyan", B.TOPIC: "cyan", B.INFO: "blue", B.SERVER: "dim", B.ERROR: "bold red",
}
PREFIX_STYLES = {"~": "bold red", "&": "bold magenta", "@": "bold green", "%": "bold yellow", "+": "bold cyan"}


def nick_color(nick: str, fold: Callable[[str], str] = str.lower) -> str:
    return NICK_COLORS[zlib.crc32(fold(nick).encode()) % len(NICK_COLORS)]


def irc_text(text: str, style: str | RichStyle = "") -> Text:
    """Render mIRC formatting codes as Rich styles."""
    out = Text(style=style, no_wrap=False)
    for chunk, st in formatting.parse(text):
        if st.is_plain:
            out.append(chunk)
        else:
            out.append(chunk, RichStyle(
                bold=st.bold or None, italic=st.italic or None, underline=st.underline or None,
                strike=st.strike or None, reverse=st.reverse or None, color=st.fg, bgcolor=st.bg,
            ))
    return out


class ChatRow:
    """``prefix │ body`` with the body wrapped under itself (a hanging indent).

    Equivalent to a two-column Rich Table, but ~5x cheaper, which matters
    because the whole scrollback is re-rendered when the terminal resizes.
    """

    def __init__(self, prefix: Text, body: Text) -> None:
        self.prefix = prefix
        self.body = body

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        indent = self.prefix.cell_len
        width = max(8, options.max_width - indent)
        wrapped = self.body.wrap(console, width, overflow="fold") or [Text()]
        pad = Text(" " * (indent - 2))
        pad.append("│ ", style="dim")
        for i, chunk in enumerate(wrapped):
            row = (self.prefix if i == 0 else pad).copy()
            row.append_text(chunk)
            row.no_wrap = True
            row.end = "\n"
            yield row


class LineRenderer:
    def __init__(self, fold: Callable[[str], str], timestamp_format: str, nick_width: int) -> None:
        self.fold = fold
        self.timestamp_format = timestamp_format
        self.nick_width = max(4, nick_width)
        # Rows don't depend on the width, so a resize only has to re-wrap them.
        self._cache: OrderedDict[int, tuple[Line, ChatRow]] = OrderedDict()
        self.cache_size = 50_000

    def __call__(self, line: Line) -> ChatRow:
        hit = self._cache.get(id(line))
        if hit is not None and hit[0] is line:
            return hit[1]
        row = self._build(line)
        self._cache[id(line)] = (line, row)
        if len(self._cache) > self.cache_size:
            self._cache.popitem(last=False)
        return row

    def _build(self, line: Line) -> ChatRow:
        stamp = Text()  # (a base style here would bleed into the message text)
        stamp.append(line.time.strftime(self.timestamp_format), style="dim")
        if line.kind == B.MESSAGE:
            who = Text(line.prefix, style=PREFIX_STYLES.get(line.prefix, "bold"))
            who.append(line.nick or "?", style="bold" if line.is_self else nick_color(line.nick or "", self.fold))
            body = irc_text(line.text)
        elif line.kind == B.ACTION:
            who = Text("*", style="bold")
            body = Text(line.nick or "?", style=f"bold {nick_color(line.nick or '', self.fold)}")
            body.append(" ")
            body.append_text(irc_text(line.text, "italic"))
        elif line.kind == B.NOTICE:
            who = Text(f"-{line.nick}-", style="magenta")
            body = irc_text(line.text)
        else:
            style = EVENT_STYLES.get(line.kind, "dim")
            who = Text(B.EVENT_MARKERS.get(line.kind, "--"), style=style)
            body = irc_text(line.text, "" if line.kind in (B.ERROR, B.INFO) else "dim")
            if line.kind == B.ERROR:
                body.stylize("red")
        if line.highlight:
            who.stylize("reverse yellow")
            body.stylize("bold")

        if who.cell_len > self.nick_width:
            who.truncate(self.nick_width - 1)
            who.append("…", style="dim")
        prefix = stamp
        prefix.append(" " * (self.nick_width - who.cell_len + 1))
        prefix.append_text(who)
        prefix.append(" │ ", style="dim")
        return ChatRow(prefix, body)


def buffer_label(index: int, buf: Buffer) -> Text:
    label = Text(f"{index + 1:>2} ", style="dim")
    clean = formatting.strip(buf.name)  # channel names come from the network
    name = clean if buf.kind is BufferKind.SERVER else f" {clean}"
    if buf.activity is Activity.HIGHLIGHT:
        style = "bold magenta"
    elif buf.activity is Activity.MESSAGE:
        style = "bold"
    elif buf.activity is Activity.EVENT:
        style = "cyan"
    elif buf.kind is BufferKind.CHANNEL and not buf.joined:
        style = "dim strike"
    elif buf.kind is BufferKind.SERVER:
        style = "bold"
    else:
        style = ""
    label.append(name, style=style)
    if buf.unread and buf.activity >= Activity.MESSAGE:
        label.append(f" {buf.unread}", style="magenta" if buf.activity is Activity.HIGHLIGHT else "dim")
    label.no_wrap = True
    label.overflow = "ellipsis"
    return label


def member_label(prefix: str, nick: str, fold: Callable[[str], str]) -> Text:
    label = Text(prefix or " ", style=PREFIX_STYLES.get(prefix, ""))
    label.append(formatting.strip(nick), style=nick_color(nick, fold))
    label.no_wrap = True
    label.overflow = "ellipsis"
    return label
