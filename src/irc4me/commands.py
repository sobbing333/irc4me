"""Slash commands.

Each command is a function ``(session, buffer, args) -> None`` registered with
``@command``. Unknown commands are sent to the server as-is (like irssi), so
``/motd``, ``/who #chan`` or ``/ns info`` work without a dedicated handler.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass

from .buffers import Buffer, BufferKind
from .client import NotConnected
from .irc.message import ProtocolError

Handler = Callable[["Session", Buffer, str], None]  # noqa: F821


class CommandError(Exception):
    """Raised by a command to show a usage or validation error."""


@dataclass(frozen=True)
class Command:
    name: str
    handler: Handler
    usage: str
    help: str
    aliases: tuple[str, ...] = ()


COMMANDS: dict[str, Command] = {}
ALIASES: dict[str, str] = {}


def command(name: str, usage: str, help: str, aliases: tuple[str, ...] = ()):
    def register(func: Handler) -> Handler:
        COMMANDS[name] = Command(name, func, usage, help, aliases)
        for alias in aliases:
            ALIASES[alias] = name
        return func
    return register


def all_command_names() -> list[str]:
    return sorted([*COMMANDS, *ALIASES])


def run_command(session, buf: Buffer, line: str) -> None:
    name, _, args = line.partition(" ")
    name = name.lower()
    args = args.strip()
    cmd = COMMANDS.get(ALIASES.get(name, name))
    try:
        if cmd is None:
            if not name:
                raise CommandError("Empty command. Type /help for a list.")
            session.client.send_raw(f"{name.upper()} {args}".strip())
            return
        cmd.handler(session, buf, args)
    except CommandError as exc:
        text = str(exc) or (f"Usage: {cmd.usage}" if cmd else "Invalid command")
        session.error(buf, text)
    except NotConnected:
        session.error(buf, "Not connected to the server. Use /reconnect.")
    except ProtocolError as exc:
        session.error(buf, f"Can't send that: {exc}")


# ------------------------------------------------------------------ helpers
def _need(args: str, usage: str, count: int = 1) -> list[str]:
    parts = args.split(maxsplit=count - 1) if args else []
    if len(parts) < count:
        raise CommandError(f"Usage: {usage}")
    return parts


def _channel_arg(session, buf: Buffer, args: str) -> tuple[str, str]:
    """Split an optional leading channel name off ``args``; default to the current channel."""
    first, _, rest = args.partition(" ")
    if first and session.client.is_channel(first):
        return first, rest.strip()
    if buf.kind is not BufferKind.CHANNEL:
        raise CommandError("Not in a channel buffer; name the channel explicitly")
    return buf.name, args


# ----------------------------------------------------------------- commands
@command("help", "/help [command]", "List commands, or show help for one", aliases=("h",))
def cmd_help(session, buf: Buffer, args: str) -> None:
    if args:
        name = args.lstrip("/").lower()
        cmd = COMMANDS.get(ALIASES.get(name, name))
        if cmd is None:
            raise CommandError(f"No such command: /{name}. Unknown commands are sent to the server.")
        aliases = f" (aliases: {', '.join('/' + a for a in cmd.aliases)})" if cmd.aliases else ""
        session.info(buf, f"{cmd.usage}: {cmd.help}{aliases}")
        return
    session.info(buf, "Commands (/help <command> for details; anything else goes to the server):")
    for cmd in sorted(COMMANDS.values(), key=lambda c: c.name):
        session.info(buf, f"  {cmd.usage:<32} {cmd.help}")
    session.info(buf, "Keys: Ctrl+N/Ctrl+P or Alt+←/→ switch buffers, Alt+1..9 jump, "
                      "PgUp/PgDn scroll, Tab completes, Ctrl+Q quits")


@command("join", "/join #channel [key]", "Join a channel", aliases=("j",))
def cmd_join(session, buf: Buffer, args: str) -> None:
    parts = _need(args, "/join #channel [key]")[0].split()
    channel, key = parts[0], (parts[1] if len(parts) > 1 else None)
    if not session.client.is_channel(channel):
        channel = "#" + channel
    existing = session.find_buffer(channel)
    if existing and existing.joined:
        session.switch_to(existing)
        return
    session.join(channel, key)


@command("part", "/part [#channel] [reason]", "Leave a channel (keeps the buffer)", aliases=("leave",))
def cmd_part(session, buf: Buffer, args: str) -> None:
    channel, reason = _channel_arg(session, buf, args)
    session.client.part(channel, reason or None)


@command("close", "/close [reason]", "Close this buffer (leaving the channel first)", aliases=("wc",))
def cmd_close(session, buf: Buffer, args: str) -> None:
    session.close_buffer(buf, args or None)


@command("msg", "/msg <target> <text>", "Send a message without switching buffers", aliases=("m",))
def cmd_msg(session, buf: Buffer, args: str) -> None:
    target, text = _need(args, "/msg <target> <text>", 2)
    session.say(target, text)


@command("query", "/query <nick> [text]", "Open a private conversation", aliases=("q",))
def cmd_query(session, buf: Buffer, args: str) -> None:
    parts = _need(args, "/query <nick> [text]")[0].split(maxsplit=1)
    nick = parts[0]
    if session.client.is_channel(nick):
        raise CommandError("That's a channel; use /join")
    target = session.buffer_for(nick, BufferKind.QUERY)
    session.switch_to(target)
    if len(parts) > 1:
        session.say(nick, parts[1], buf=target)


@command("me", "/me <action>", "Send an action (* you waves)", aliases=("action",))
def cmd_me(session, buf: Buffer, args: str) -> None:
    if buf.kind is BufferKind.SERVER:
        raise CommandError("/me only works in a channel or query")
    _need(args, "/me <action>")
    session.say(buf.name, args, kind="action", buf=buf)


@command("notice", "/notice <target> <text>", "Send a notice")
def cmd_notice(session, buf: Buffer, args: str) -> None:
    target, text = _need(args, "/notice <target> <text>", 2)
    session.say(target, text, kind="notice", buf=session.find_buffer(target) or buf)


@command("nick", "/nick <newnick>", "Change your nickname")
def cmd_nick(session, buf: Buffer, args: str) -> None:
    session.client.set_nick(_need(args, "/nick <newnick>")[0].split()[0])


@command("topic", "/topic [#channel] [new topic]", "Show or change the topic", aliases=("t",))
def cmd_topic(session, buf: Buffer, args: str) -> None:
    channel, text = _channel_arg(session, buf, args)
    if text:
        session.client.send("TOPIC", channel, text)
    else:
        target = session.find_buffer(channel)
        if target and target.topic:
            session.info(buf, f"Topic for {channel}: {target.topic}")
        else:
            session.client.send("TOPIC", channel)


@command("names", "/names [#channel]", "List the users in a channel")
def cmd_names(session, buf: Buffer, args: str) -> None:
    channel, _ = _channel_arg(session, buf, args)
    if session.client.get_channel(channel):
        session.request_names(channel)
    else:
        session.client.send("NAMES", channel)


@command("whois", "/whois <nick>", "Show information about a user", aliases=("wi",))
def cmd_whois(session, buf: Buffer, args: str) -> None:
    nick = _need(args, "/whois <nick>")[0].split()[0]
    session.client.send("WHOIS", nick)


@command("mode", "/mode [target] <modes> [args]", "Change channel or user modes")
def cmd_mode(session, buf: Buffer, args: str) -> None:
    parts = args.split()
    if not parts or parts[0][0] in "+-":
        if buf.kind is not BufferKind.CHANNEL:
            parts = [session.client.nick, *parts]
        else:
            parts = [buf.name, *parts]
    session.client.send("MODE", *parts)


def _mass_mode(name: str, mode: str):
    def handler(session, buf: Buffer, args: str) -> None:
        if buf.kind is not BufferKind.CHANNEL:
            raise CommandError(f"Use /{name} in a channel buffer")
        nicks = _need(args, f"/{name} <nick> [nick...]")[0].split()
        # Servers ignore mode changes past their ISUPPORT MODES limit, so batch.
        step = session.client.isupport.max_modes or len(nicks)
        for i in range(0, len(nicks), step):
            batch = nicks[i:i + step]
            session.client.send("MODE", buf.name, mode[0] + mode[1] * len(batch), *batch)
    return handler


for _name, _mode, _desc in (("op", "+o", "Give operator status"), ("deop", "-o", "Remove operator status"),
                            ("voice", "+v", "Give voice"), ("devoice", "-v", "Remove voice")):
    command(_name, f"/{_name} <nick> [nick...]", _desc)(_mass_mode(_name, _mode))


@command("kick", "/kick <nick> [reason]", "Remove a user from this channel", aliases=("k",))
def cmd_kick(session, buf: Buffer, args: str) -> None:
    if buf.kind is not BufferKind.CHANNEL:
        raise CommandError("Use /kick in a channel buffer")
    nick, *reason = _need(args, "/kick <nick> [reason]")[0].split(maxsplit=1)
    session.client.send("KICK", buf.name, nick, *reason)


@command("invite", "/invite <nick> [#channel]", "Invite someone to a channel")
def cmd_invite(session, buf: Buffer, args: str) -> None:
    parts = _need(args, "/invite <nick> [#channel]")[0].split()
    if len(parts) > 1:
        channel = parts[1]
    elif buf.kind is BufferKind.CHANNEL:
        channel = buf.name
    else:
        raise CommandError("Usage: /invite <nick> [#channel]")
    session.client.send("INVITE", parts[0], channel)


@command("away", "/away [message]", "Mark yourself away; no message marks you back")
def cmd_away(session, buf: Buffer, args: str) -> None:
    session.client.send("AWAY", *([args] if args else []))


@command("ctcp", "/ctcp <nick> <command> [args]", "Send a CTCP request (e.g. VERSION, PING)")
def cmd_ctcp(session, buf: Buffer, args: str) -> None:
    parts = _need(args, "/ctcp <nick> <command> [args]", 2)
    nick, rest = parts
    ctcp, _, extra = rest.partition(" ")
    if ctcp.upper() == "PING" and not extra:
        extra = f"{time.time():.3f}"
    session.client.ctcp(nick, ctcp, extra)
    session.info(buf, f"CTCP {ctcp.upper()} sent to {nick}")


@command("ignore", "/ignore [mask]", "Ignore a nick or nick!user@host mask; no mask lists ignores")
def cmd_ignore(session, buf: Buffer, args: str) -> None:
    if not args:
        session.info(buf, "Ignoring: " + (", ".join(session.ignores) or "nobody"))
        return
    mask = args.split()[0]
    if mask not in session.ignores:
        session.ignores.append(mask)
    session.info(buf, f"Ignoring {mask} (until restart; add it to ui.ignore to keep it)")


@command("unignore", "/unignore <mask>", "Stop ignoring a mask")
def cmd_unignore(session, buf: Buffer, args: str) -> None:
    mask = _need(args, "/unignore <mask>")[0].split()[0]
    if mask not in session.ignores:
        raise CommandError(f"{mask} is not ignored")
    session.ignores.remove(mask)
    session.info(buf, f"No longer ignoring {mask}")


@command("quote", "/quote <raw line>", "Send a raw line to the server", aliases=("raw",))
def cmd_quote(session, buf: Buffer, args: str) -> None:
    session.client.send_raw(_need(args, "/quote <raw line>")[0])


@command("clear", "/clear", "Clear this buffer's scrollback")
def cmd_clear(session, buf: Buffer, args: str) -> None:
    session.clear(buf)


@command("reconnect", "/reconnect", "Reconnect to the server now")
def cmd_reconnect(session, buf: Buffer, args: str) -> None:
    session.info(session.server_buffer, "Reconnecting…")
    session.reconnect()


@command("quit", "/quit [message]", "Disconnect and exit", aliases=("exit",))
def cmd_quit(session, buf: Buffer, args: str) -> None:
    session.quit_reason = args or None
    session.listener.exit_requested()
