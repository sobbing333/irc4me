"""Buffers: the server window, channel windows and private-message windows."""

from __future__ import annotations

import itertools
from collections import OrderedDict, deque
from dataclasses import dataclass
from datetime import datetime
from enum import Enum, IntEnum

from .irc.formatting import strip


class BufferKind(Enum):
    SERVER = "server"
    CHANNEL = "channel"
    QUERY = "query"


class Activity(IntEnum):
    NONE = 0
    EVENT = 1  # joins, parts, mode changes
    MESSAGE = 2  # someone said something
    HIGHLIGHT = 3  # someone said *your* nick, or messaged you privately


# Line kinds
MESSAGE = "message"
ACTION = "action"
NOTICE = "notice"
JOIN = "join"
PART = "part"
QUIT = "quit"
KICK = "kick"
NICK = "nick"
MODE = "mode"
TOPIC = "topic"
INFO = "info"
ERROR = "error"
SERVER = "server"

CHAT_KINDS = {MESSAGE, ACTION, NOTICE}
EVENT_MARKERS = {
    JOIN: "-->", PART: "<--", QUIT: "<--", KICK: "<--", NICK: "--", MODE: "--",
    TOPIC: "--", INFO: "--", SERVER: "--", ERROR: "!!",
}


@dataclass(slots=True)
class Line:
    time: datetime
    kind: str
    text: str
    nick: str | None = None
    prefix: str = ""  # the sender's channel prefix (@, +) when they spoke
    is_self: bool = False
    highlight: bool = False

    def plain(self) -> str:
        """Unformatted rendering used by logs and tests."""
        text = strip(self.text)
        if self.kind == MESSAGE:
            return f"<{self.prefix}{self.nick}> {text}"
        if self.kind == ACTION:
            return f"* {self.nick} {text}"
        if self.kind == NOTICE:
            return f"-{self.nick}- {text}"
        return f"{EVENT_MARKERS.get(self.kind, '--')} {text}"


_ids = itertools.count(1)


class Buffer:
    def __init__(self, name: str, kind: BufferKind, key: str, scrollback: int = 2000) -> None:
        self.id = next(_ids)  # stable identity for UI widgets
        self.name = name
        self.kind = kind
        self.key = key  # casefolded name ("" for the server buffer)
        self.lines: deque[Line] = deque(maxlen=scrollback)
        self.activity = Activity.NONE
        self.unread = 0
        self.topic = ""
        self.joined = False
        # Recently active nicks, most recent last: drives tab completion.
        self.speakers: OrderedDict[str, str] = OrderedDict()

    def note_speaker(self, folded: str, nick: str) -> None:
        self.speakers.pop(folded, None)
        self.speakers[folded] = nick
        while len(self.speakers) > 200:
            self.speakers.popitem(last=False)

    def __repr__(self) -> str:
        return f"<Buffer {self.kind.value} {self.name!r}>"
