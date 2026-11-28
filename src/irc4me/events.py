"""Typed events emitted by the IRC client.

The client updates its own state (channels, members, our nick) *before*
emitting, so listeners can always read a consistent picture from it.
Nothing in here knows about buffers or the UI.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from .irc.message import Message, Source


def _now() -> datetime:
    return datetime.now().astimezone()


@dataclass(kw_only=True, slots=True)
class Event:
    time: datetime = field(default_factory=_now)


# ------------------------------------------------------------- connection
@dataclass(kw_only=True, slots=True)
class Connecting(Event):
    host: str
    port: int
    tls: bool
    attempt: int


@dataclass(kw_only=True, slots=True)
class Connected(Event):
    host: str
    port: int
    tls_info: str | None = None


@dataclass(kw_only=True, slots=True)
class Registered(Event):
    nick: str


@dataclass(kw_only=True, slots=True)
class Disconnected(Event):
    reason: str
    reconnect_in: float | None  # None: not going to reconnect


@dataclass(kw_only=True, slots=True)
class SaslResult(Event):
    success: bool
    text: str


@dataclass(kw_only=True, slots=True)
class Info(Event):
    """Status text produced by the client itself rather than the server."""

    text: str
    error: bool = False


# ------------------------------------------------------------------ chat
@dataclass(kw_only=True, slots=True)
class ChatMessage(Event):
    source: Source | None
    target: str  # channel, or our own nick for private messages
    text: str
    kind: str  # "privmsg" | "notice" | "action"
    is_self: bool = False  # sent by us (e.g. replayed by a bouncer)
    private: bool = False  # target is a nick rather than a channel
    status_prefix: str = ""  # "@" for messages sent to channel ops only


@dataclass(kw_only=True, slots=True)
class CtcpRequest(Event):
    source: Source | None
    target: str
    command: str
    args: str
    replied: bool


@dataclass(kw_only=True, slots=True)
class CtcpReply(Event):
    source: Source | None
    command: str
    args: str


# ------------------------------------------------------------ membership
@dataclass(kw_only=True, slots=True)
class Join(Event):
    source: Source
    channel: str
    is_self: bool


@dataclass(kw_only=True, slots=True)
class Part(Event):
    source: Source
    channel: str
    reason: str | None
    is_self: bool


@dataclass(kw_only=True, slots=True)
class Kick(Event):
    source: Source | None
    channel: str
    nick: str
    reason: str | None
    is_self: bool  # we were the one kicked


@dataclass(kw_only=True, slots=True)
class Quit(Event):
    source: Source
    reason: str | None
    channels: list[str]  # channels we shared with them


@dataclass(kw_only=True, slots=True)
class NickChange(Event):
    old: str
    new: str
    channels: list[str]
    is_self: bool


@dataclass(kw_only=True, slots=True)
class MembersChanged(Event):
    """A NAMES listing finished; the full member list was replaced."""

    channel: str


@dataclass(kw_only=True, slots=True)
class Topic(Event):
    channel: str
    topic: str
    setter: str | None = None
    changed: bool = False  # True for a live TOPIC change, False on join (332)


@dataclass(kw_only=True, slots=True)
class ModeChange(Event):
    source: Source | None
    target: str
    modes: list[str]  # mode string followed by its arguments
    is_channel: bool


@dataclass(kw_only=True, slots=True)
class Invite(Event):
    source: Source | None
    channel: str


@dataclass(kw_only=True, slots=True)
class ServerMessage(Event):
    """Anything the client has no special handling for (most numerics)."""

    msg: Message
