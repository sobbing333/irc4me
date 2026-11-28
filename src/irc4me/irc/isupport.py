"""RPL_ISUPPORT (005): the server's description of its own dialect.

Things like which characters start a channel name, which nick prefixes exist
(``@`` op, ``+`` voice, ...) and which channel modes take arguments differ
between networks, so we never hard-code them.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable

from .casemap import get_casefolder

_PREFIX_RE = re.compile(r"^\(([^)]*)\)(.*)$")


class ISupport:
    def __init__(self) -> None:
        self.raw: dict[str, str | None] = {}
        self.casemapping = "rfc1459"
        self.fold: Callable[[str], str] = get_casefolder(self.casemapping)
        self.chantypes = "#&"
        self.prefix_modes = "ov"
        self.prefix_symbols = "@+"
        # CHANMODES=A,B,C,D: A = list (always arg), B = always arg,
        # C = arg only when set, D = never an arg.
        self.chanmodes: tuple[str, str, str, str] = ("beI", "k", "l", "imnpst")
        self.statusmsg = ""
        self.network: str | None = None
        self.nicklen: int | None = None
        # MODES: how many mode changes with an argument fit in one MODE line.
        # 3 is the RFC 1459 default; None means the server sets no limit.
        self.max_modes: int | None = 3

    def update(self, tokens: Iterable[str]) -> None:
        for token in tokens:
            if not token:
                continue
            if token.startswith("-"):
                self.raw.pop(token[1:].upper(), None)
                continue
            key, eq, value = token.partition("=")
            key = key.upper()
            self.raw[key] = _unescape(value) if eq else None
            self._apply(key, self.raw[key])

    def _apply(self, key: str, value: str | None) -> None:
        if key == "CASEMAPPING" and value:
            self.casemapping = value.lower()
            self.fold = get_casefolder(self.casemapping)
        elif key == "CHANTYPES":
            self.chantypes = value or ""
        elif key == "PREFIX" and value is not None:
            m = _PREFIX_RE.match(value)
            if m and len(m.group(1)) == len(m.group(2)):
                self.prefix_modes, self.prefix_symbols = m.group(1), m.group(2)
        elif key == "CHANMODES" and value:
            parts = (value.split(",") + ["", "", "", ""])[:4]
            self.chanmodes = (parts[0], parts[1], parts[2], parts[3])
        elif key == "STATUSMSG":
            self.statusmsg = value or ""
        elif key == "NETWORK":
            self.network = value
        elif key == "NICKLEN" and value and value.isdigit():
            self.nicklen = int(value)
        elif key == "MODES":
            self.max_modes = int(value) if value and value.isdigit() and int(value) > 0 else None

    def is_channel(self, name: str) -> bool:
        return bool(name) and name[0] in self.chantypes

    def split_statusmsg(self, target: str) -> tuple[str, str]:
        """``@#chan`` -> (``"@"``, ``"#chan"``): messages sent only to ops etc."""
        prefix = ""
        while target and target[0] in self.statusmsg and len(target) > 1 \
                and not self.is_channel(target):
            prefix += target[0]
            target = target[1:]
        return prefix, target

    def mode_rank(self, mode: str) -> int:
        """Lower is more powerful; unknown modes sort last."""
        i = self.prefix_modes.find(mode)
        return i if i >= 0 else len(self.prefix_modes)

    def symbol_for(self, modes: str) -> str:
        """Highest prefix symbol for a member's modes, e.g. "ov" -> "@"."""
        if not modes:
            return ""
        best = min(modes, key=self.mode_rank)
        i = self.prefix_modes.find(best)
        return self.prefix_symbols[i] if i >= 0 else ""

    def mode_for_symbol(self, symbol: str) -> str | None:
        i = self.prefix_symbols.find(symbol)
        return self.prefix_modes[i] if i >= 0 else None


def _unescape(value: str) -> str:
    # ISUPPORT values escape bytes as \xHH (e.g. NETWORK=My\x20Net).
    return re.sub(r"\\x([0-9A-Fa-f]{2})", lambda m: chr(int(m.group(1), 16)), value)
