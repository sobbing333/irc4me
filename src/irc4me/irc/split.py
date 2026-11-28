"""Splitting long messages so they survive the 512-byte line limit.

The limit applies to the line the *recipient* gets, which includes the
``:nick!user@host`` prefix the server adds. So the budget for our text is::

    512 - len(b"\\r\\n") - len(b":nick!user@host PRIVMSG #target :")

We split on spaces where possible and never inside a UTF-8 code point.
"""

from __future__ import annotations

LINE_LIMIT = 512
# Worst-case sizes used when we don't yet know our own user@host.
_FALLBACK_USER = 10
_FALLBACK_HOST = 63


def text_budget(command: str, target: str, nick: str, user: str | None, host: str | None,
                extra: int = 0) -> int:
    """Bytes available for the text of one PRIVMSG/NOTICE."""
    user_len = len(user.encode()) if user else _FALLBACK_USER
    host_len = len(host.encode()) if host else _FALLBACK_HOST
    overhead = (
        2  # CRLF
        + 1 + len(nick.encode()) + 1 + user_len + 1 + host_len  # ":nick!user@host"
        + 1 + len(command) + 1 + len(target.encode()) + 2  # " PRIVMSG target :"
        + extra
    )
    return max(LINE_LIMIT - overhead, 32)


def split_message(text: str, max_bytes: int) -> list[str]:
    """Split ``text`` into chunks of at most ``max_bytes`` UTF-8 bytes."""
    if max_bytes < 4:
        raise ValueError("max_bytes must allow at least one code point")
    chunks: list[str] = []
    while text:
        if len(text.encode()) <= max_bytes:
            chunks.append(text)
            break
        # Longest prefix (in code points) that fits in the byte budget.
        size = cut = 0
        for i, ch in enumerate(text):
            width = len(ch.encode())
            if size + width > max_bytes:
                break
            size += width
            cut = i + 1
        space = text.rfind(" ", 0, cut + 1)
        if space > 0:
            chunks.append(text[:space])
            text = text[space + 1 :]
        else:  # one enormous word (a URL, say): hard cut
            chunks.append(text[:cut])
            text = text[cut:]
    return chunks
