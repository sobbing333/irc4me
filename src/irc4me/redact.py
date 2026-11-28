"""Keep passwords out of the screen, the chat logs and the raw debug log."""

from __future__ import annotations

import re

REDACTED = "[redacted]"

# Services commands whose arguments include a password.
_SERVICE_SECRET = re.compile(
    r"^(\s*(?:identify|id|register|ghost|regain|recover|release|group|drop|"
    r"set\s+password|setpass|login|auth))\b.*$",
    re.IGNORECASE | re.DOTALL,
)
# Server-side aliases such as "/ns identify pw" or "/nickserv identify pw":
# irc4me sends unknown commands as typed, so they arrive here as "NS IDENTIFY pw".
_SERVICE_ALIASES = {"ns", "cs", "hs", "ms", "os", "bs"}


def is_service(target: str) -> bool:
    """NickServ, ChanServ, HostServ... plus Q/X style bots on some networks."""
    low = target.lower().split("@")[0]
    return low.endswith("serv") or low in {"q", "x", "authserv"}


def redact_service_text(target: str, text: str) -> str:
    if not is_service(target):
        return text
    m = _SERVICE_SECRET.match(text)
    return f"{m.group(1)} {REDACTED}" if m else text


def redact_raw(line: str) -> str:
    """Redact credentials in a raw protocol line, sent or received.

    Leading ``@tags`` and ``:source`` are kept as they are, so a bouncer
    replaying our own ``PRIVMSG NickServ :IDENTIFY ...`` is caught too.
    """
    head, rest = "", line
    for marker in ("@", ":"):
        if rest.startswith(marker):
            part, sep, rest = rest.partition(" ")
            head += part + sep
    return head + _redact_command(rest)


def _redact_command(line: str) -> str:
    command, _, args = line.partition(" ")
    upper = command.upper()
    if upper == "PASS":
        return f"PASS {REDACTED}"
    if upper == "AUTHENTICATE" and args.strip().upper() not in {"PLAIN", "EXTERNAL", "+", "*"}:
        return f"AUTHENTICATE {REDACTED}"
    if upper == "OPER":
        return f"OPER {REDACTED}"
    m = re.match(r"^(PRIVMSG|NOTICE) (\S+) :?(.*)$", line, re.IGNORECASE | re.DOTALL)
    if m:
        cmd, target, text = m.groups()
        redacted = redact_service_text(target, text)
        if redacted != text:
            return f"{cmd} {target} :{redacted}"
        return line
    # "NS IDENTIFY pw", "NICKSERV IDENTIFY pw", "CHANSERV :IDENTIFY #c pw"
    if args and (is_service(command) or command.lower() in _SERVICE_ALIASES):
        text = args[1:] if args.startswith(":") else args
        m = _SERVICE_SECRET.match(text)
        if m:
            return f"{command} {m.group(1).strip()} {REDACTED}"
        return line
    # Server-side shortcuts ("/identify pw") and IRCv3 "REGISTER <account> <email> <password>".
    if args and _SERVICE_SECRET.match(line):
        return f"{command} {REDACTED}"
    return line
