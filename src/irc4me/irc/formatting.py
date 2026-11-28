"""mIRC-style text formatting: bold, colours and friends.

``parse`` turns a message into ``(text, Style)`` runs that a UI can render;
``strip`` removes all formatting for logs and highlight matching.

Both also neutralise every other control character, C0 (U+0000-U+001F,
U+007F) and C1 (U+0080-U+009F). That matters: a raw ESC (0x1b) in a message,
or its single-character C1 forms such as CSI (U+009B) and OSC (U+009D), which
several UTF-8 terminals honour, could otherwise inject terminal escape
sequences on screen or when someone ``cat``s a log file.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace

BOLD = "\x02"
COLOR = "\x03"
HEX_COLOR = "\x04"
RESET = "\x0f"
MONOSPACE = "\x11"
REVERSE = "\x16"
ITALIC = "\x1d"
STRIKE = "\x1e"
UNDERLINE = "\x1f"

_TOGGLES = {
    BOLD: "bold",
    ITALIC: "italic",
    UNDERLINE: "underline",
    STRIKE: "strike",
    MONOSPACE: "monospace",
    REVERSE: "reverse",
}

# Colours 0-15 are the classic mIRC defaults; 16-98 are fixed by the
# ircdocs spec (https://modern.ircdocs.horse/formatting#colors-16-98).
# 99 means "default colour" and maps to None.
PALETTE: tuple[str, ...] = (
    "#ffffff", "#000000", "#00007f", "#009300", "#ff0000", "#7f0000", "#9c009c", "#fc7f00",
    "#ffff00", "#00fc00", "#009393", "#00ffff", "#0000fc", "#ff00ff", "#7f7f7f", "#d2d2d2",
    "#470000", "#472100", "#474700", "#324700", "#004700", "#00472c", "#004747", "#002747",
    "#000047", "#2e0047", "#470047", "#47002a", "#740000", "#743a00", "#747400", "#517400",
    "#007400", "#007449", "#007474", "#004074", "#000074", "#4b0074", "#740074", "#740045",
    "#b50000", "#b56300", "#b5b500", "#7db500", "#00b500", "#00b571", "#00b5b5", "#0063b5",
    "#0000b5", "#7500b5", "#b500b5", "#b5006b", "#ff0000", "#ff8c00", "#ffff00", "#b2ff00",
    "#00ff00", "#00ffa0", "#00ffff", "#008cff", "#0000ff", "#a500ff", "#ff00ff", "#ff0098",
    "#ff5959", "#ffb459", "#ffff71", "#cfff60", "#6fff6f", "#65ffc9", "#6dffff", "#59b4ff",
    "#5959ff", "#c459ff", "#ff66ff", "#ff59bc", "#ff9c9c", "#ffd39c", "#ffff9c", "#e2ff9c",
    "#9cff9c", "#9cffdb", "#9cffff", "#9cd3ff", "#9c9cff", "#dc9cff", "#ff9cff", "#ff94d3",
    "#000000", "#131313", "#282828", "#363636", "#4d4d4d", "#656565", "#818181", "#9f9f9f",
    "#bcbcbc", "#e2e2e2", "#ffffff",
)
assert len(PALETTE) == 99

_HEXDIGITS = set("0123456789abcdefABCDEF")
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")  # C0, DEL and C1


@dataclass(frozen=True, slots=True)
class Style:
    bold: bool = False
    italic: bool = False
    underline: bool = False
    strike: bool = False
    monospace: bool = False
    reverse: bool = False
    fg: str | None = None  # "#rrggbb" or None for the default colour
    bg: str | None = None

    @property
    def is_plain(self) -> bool:
        return self == PLAIN


PLAIN = Style()


def _clean_char(ch: str) -> str:
    """Map stray control characters to something harmless."""
    if ch == "\t":
        return "    "
    if ord(ch) < 0x20 or 0x7F <= ord(ch) <= 0x9F:
        return ""
    return ch


def _color_index(digits: str) -> str | None:
    n = int(digits)
    return PALETTE[n] if n < len(PALETTE) else None


def _read_digits(text: str, i: int) -> tuple[str, int]:
    j = i
    while j < len(text) and j - i < 2 and text[j].isdigit() and text[j].isascii():
        j += 1
    return text[i:j], j


def _read_hex(text: str, i: int) -> tuple[str, int]:
    chunk = text[i : i + 6]
    if len(chunk) == 6 and all(c in _HEXDIGITS for c in chunk):
        return chunk, i + 6
    return "", i


def parse(text: str) -> list[tuple[str, Style]]:
    """Split ``text`` into runs of uniformly styled text."""
    if not _CONTROL.search(text):  # the common case: nothing to interpret
        return [(text, PLAIN)] if text else []
    runs: list[tuple[str, Style]] = []
    style = PLAIN
    buf: list[str] = []

    def flush() -> None:
        if buf:
            chunk = "".join(buf)
            if runs and runs[-1][1] == style:
                runs[-1] = (runs[-1][0] + chunk, style)
            else:
                runs.append((chunk, style))
            buf.clear()

    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch in _TOGGLES:
            flush()
            attr = _TOGGLES[ch]
            style = replace(style, **{attr: not getattr(style, attr)})
            i += 1
        elif ch == RESET:
            flush()
            style = PLAIN
            i += 1
        elif ch == COLOR or ch == HEX_COLOR:
            flush()
            reader = _read_digits if ch == COLOR else _read_hex
            to_color = _color_index if ch == COLOR else (lambda h: "#" + h.lower())
            fg_raw, j = reader(text, i + 1)
            if not fg_raw:
                style = replace(style, fg=None, bg=None)  # bare code resets colours
                i += 1
                continue
            fg, bg = to_color(fg_raw), style.bg
            if j < n and text[j] == ",":
                bg_raw, k = reader(text, j + 1)
                if bg_raw:  # a comma with no colour after it is literal text
                    bg, j = to_color(bg_raw), k
            style = replace(style, fg=fg, bg=bg)
            i = j
        else:
            buf.append(_clean_char(ch))
            i += 1
    flush()
    return runs


def strip(text: str) -> str:
    """Remove all formatting codes and control characters."""
    return "".join(chunk for chunk, _ in parse(text))
