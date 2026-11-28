"""Plain-text chat logs: ``<logdir>/<network>/<buffer>/<YYYY-MM-DD>.log``.

Names come from the network (a malicious server can send anything), so every
path component is sanitised: no separators, no leading dots, no Windows
device names. The server buffer uses ``@server``, which no sanitised nick or
channel can produce because ``@`` is always escaped.

Files are created with mode 600 and folders with mode 700.
"""

from __future__ import annotations

import os
import string
from collections.abc import Callable
from pathlib import Path

from .buffers import Buffer, BufferKind, Line

_SAFE = set(string.ascii_letters + string.digits + "#&+!._-")
_WINDOWS_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)),
                     *(f"LPT{i}" for i in range(1, 10))}


PRIVATE_FILE = 0o600
PRIVATE_DIR = 0o700


def open_private(path: Path, *, buffering: int = -1):
    """Open ``path`` for appending; create it readable by its owner only.

    Logs hold private conversations, so on a shared machine other users must
    not be able to read them. Existing files keep the mode they already have.
    """
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, PRIVATE_FILE)
    return os.fdopen(fd, "a", encoding="utf-8", buffering=buffering)


def make_private_dirs(path: Path, root: Path) -> None:
    """Create ``path`` and any missing directories down from ``root`` with mode 700.

    ``root``'s own parents (e.g. ~/.local/share) are created with default
    permissions; they are general-purpose folders, not ours.
    """
    root.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIR)
    current = root
    for part in path.relative_to(root).parts:
        current = current / part
        current.mkdir(exist_ok=True, mode=PRIVATE_DIR)


def safe_component(name: str) -> str:
    out = "".join(ch if ch in _SAFE else "".join(f"%{b:02X}" for b in ch.encode()) for ch in name)
    if not out:
        return "%00"
    if out.startswith("."):
        out = "%2E" + out[1:]
    if out.split(".")[0].upper() in _WINDOWS_RESERVED:
        out = "%" + out
    return out


class ChatLogger:
    def __init__(self, directory: Path, network: str, fold: Callable[[str], str],
                 on_error: Callable[[str], None] | None = None) -> None:
        self.directory = directory
        self.network = network
        self.fold = fold
        self.on_error = on_error
        self.enabled = True
        self._made: set[Path] = set()

    def path_for(self, buf: Buffer, line: Line) -> Path:
        name = "@server" if buf.kind is BufferKind.SERVER else safe_component(self.fold(buf.name))
        folder = self.directory / safe_component(self.network) / name
        return folder / f"{line.time:%Y-%m-%d}.log"

    def write(self, buf: Buffer, line: Line) -> None:
        if not self.enabled:
            return
        path = self.path_for(buf, line)
        try:
            if path.parent not in self._made:
                make_private_dirs(path.parent, self.directory)
                self._made.add(path.parent)
            # Opened per line: no handles to leak, rotation at midnight for free,
            # and nothing is lost if the app crashes.
            with open_private(path) as fh:
                fh.write(f"[{line.time:%Y-%m-%d %H:%M:%S}] {line.plain()}\n")
        except OSError as exc:
            self.enabled = False
            if self.on_error:
                self.on_error(f"Chat logging disabled: {exc}")
