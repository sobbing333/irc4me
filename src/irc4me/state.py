"""Channel and member state tracked per connection."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(slots=True)
class Member:
    nick: str
    modes: str = ""  # prefix modes such as "ov", kept sorted by rank


@dataclass(slots=True)
class Channel:
    name: str
    topic: str = ""
    topic_setter: str | None = None
    key: str | None = None  # remembered so we can rejoin +k channels
    # keyed by casefolded nick
    users: dict[str, Member] = field(default_factory=dict)
