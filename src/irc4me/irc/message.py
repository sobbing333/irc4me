"""Parsing and serialising IRC lines.

Covers the RFC 1459/2812 line format plus IRCv3 message tags:

    [@tag=value;tag2 ][:source ]COMMAND[ param ...][ :trailing param]

Parsing is lenient (servers in the wild are messy); serialising is strict,
because anything we send that contains CR, LF or NUL would let a single
user-supplied string smuggle extra commands onto the wire.
"""

from __future__ import annotations

from dataclasses import dataclass, field

_TAG_UNESCAPE = {":": ";", "s": " ", "\\": "\\", "r": "\r", "n": "\n"}
_TAG_ESCAPE = str.maketrans({";": "\\:", " ": "\\s", "\\": "\\\\", "\r": "\\r", "\n": "\\n"})
_FORBIDDEN = ("\r", "\n", "\0")


class ProtocolError(ValueError):
    """A line could not be parsed, or a message could not be safely serialised."""


@dataclass(frozen=True, slots=True)
class Source:
    """The origin of a message: ``nick!user@host``, a bare nick, or a server name."""

    nick: str
    user: str | None = None
    host: str | None = None

    @classmethod
    def parse(cls, prefix: str) -> Source:
        if "!" in prefix:
            nick, rest = prefix.split("!", 1)
            user, _, host = rest.partition("@")
            return cls(nick, user or None, host or None)
        if "@" in prefix:
            nick, host = prefix.split("@", 1)
            return cls(nick, None, host or None)
        return cls(prefix)

    @property
    def is_server(self) -> bool:
        """True for server names (they contain a dot and have no user/host part)."""
        return self.user is None and self.host is None and "." in self.nick

    @property
    def userhost(self) -> str:
        if self.user and self.host:
            return f"{self.user}@{self.host}"
        return self.host or ""

    def __str__(self) -> str:
        out = self.nick
        if self.user:
            out += f"!{self.user}"
        if self.host:
            out += f"@{self.host}"
        return out


def _unescape_tag(value: str) -> str:
    out: list[str] = []
    i = 0
    while i < len(value):
        ch = value[i]
        if ch == "\\":
            i += 1
            if i < len(value):  # a lone trailing backslash is dropped
                out.append(_TAG_UNESCAPE.get(value[i], value[i]))
        else:
            out.append(ch)
        i += 1
    return "".join(out)


def _parse_tags(raw: str) -> dict[str, str]:
    tags: dict[str, str] = {}
    for item in raw.split(";"):
        if not item:
            continue
        key, _, value = item.partition("=")
        tags[key] = _unescape_tag(value)
    return tags


@dataclass(slots=True)
class Message:
    command: str
    params: list[str] = field(default_factory=list)
    source: Source | None = None
    tags: dict[str, str] = field(default_factory=dict)

    # ------------------------------------------------------------------ parse
    @classmethod
    def parse(cls, line: str) -> Message:
        line = line.rstrip("\r\n").lstrip(" ")
        tags: dict[str, str] = {}
        source: Source | None = None

        if line.startswith("@"):
            raw_tags, sep, line = line[1:].partition(" ")
            if not sep:
                raise ProtocolError("message has tags but no command")
            tags = _parse_tags(raw_tags)
            line = line.lstrip(" ")

        if line.startswith(":"):
            prefix, sep, line = line[1:].partition(" ")
            if not sep or not prefix:
                raise ProtocolError("message has a source but no command")
            source = Source.parse(prefix)
            line = line.lstrip(" ")

        command, _, rest = line.partition(" ")
        if not command:
            raise ProtocolError("empty command")

        params: list[str] = []
        while rest:
            rest = rest.lstrip(" ")
            if not rest:
                break
            if rest.startswith(":"):
                params.append(rest[1:])
                break
            param, _, rest = rest.partition(" ")
            params.append(param)

        return cls(command.upper(), params, source, tags)

    # -------------------------------------------------------------- serialise
    def serialize(self) -> str:
        """Return the wire form of this message, without the trailing CRLF."""
        parts: list[str] = []
        if self.tags:
            items = []
            for key, value in self.tags.items():
                _check_safe(key, "tag key")
                items.append(key if value == "" else f"{key}={value.translate(_TAG_ESCAPE)}")
            parts.append("@" + ";".join(items))
        if self.source:
            parts.append(f":{self.source}")

        _check_safe(self.command, "command")
        if not self.command or " " in self.command:
            raise ProtocolError(f"invalid command {self.command!r}")
        parts.append(self.command)

        last = len(self.params) - 1
        for i, param in enumerate(self.params):
            _check_safe(param, "parameter")
            needs_colon = param == "" or " " in param or param.startswith(":")
            if needs_colon:
                if i != last:
                    raise ProtocolError(f"only the last parameter may contain spaces: {param!r}")
                parts.append(":" + param)
            else:
                parts.append(param)
        return " ".join(parts)

    # ---------------------------------------------------------------- helpers
    def param(self, index: int, default: str = "") -> str:
        return self.params[index] if -len(self.params) <= index < len(self.params) else default

    @property
    def nick(self) -> str:
        """Nick (or server name) of the sender, or "" if there is no source."""
        return self.source.nick if self.source else ""

    @property
    def is_numeric(self) -> bool:
        return len(self.command) == 3 and self.command.isdigit()

    def __str__(self) -> str:  # handy in logs and test failures
        try:
            return self.serialize()
        except ProtocolError:
            return f"Message({self.command!r}, {self.params!r})"


def _check_safe(value: str, what: str) -> None:
    for ch in _FORBIDDEN:
        if ch in value:
            raise ProtocolError(f"{what} contains a forbidden character ({ch!r})")


def decode_line(data: bytes) -> str:
    """Decode one raw line. UTF-8 first; legacy clients often send CP1252."""
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("cp1252", errors="replace")
