"""The session: turns client events into buffers and lines, and user input into commands.

This is the layer a UI talks to. It owns the IRC client, the buffers, the
chat logger and highlight/ignore rules, and reports changes through a
``SessionListener``. It has no Textual imports, so it is tested headlessly.
"""

from __future__ import annotations

import asyncio
import functools
import re
import time
from datetime import datetime
from pathlib import Path

from . import buffers as B
from . import events as ev
from .buffers import Activity, Buffer, BufferKind, Line
from .client import ClientSettings, IRCClient, NotConnected
from .config import Config
from .irc.formatting import strip
from .irc.message import Message, ProtocolError, Source
from .logs import ChatLogger, open_private
from .redact import redact_service_text

SERVER_KEY = ""
# Characters that casemappings fold into one another (rfc1459: []\~ = {}|^).
_CASE_SPECIALS = "[]\\~{}|^"


def split_paste(text: str) -> list[str]:
    """The non-blank lines a multi-line paste will be sent as.

    Only CR and LF end a line. ``str.splitlines()`` would also split on U+2028,
    form feeds and the \\x1c-\\x1e codes, so a paste could send more messages than
    the confirmation dialog showed.
    """
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return [line for line in text.split("\n") if line.strip()]


@functools.lru_cache(maxsize=512)
def _mask_regex(folded_mask: str) -> re.Pattern[str]:
    """An IRC ``nick!user@host`` glob: only ``*`` and ``?`` are special.

    (fnmatch would also treat ``[...]`` as a character class, and ``[]`` are
    ordinary nick characters.)
    """
    regex = "".join(".*" if c == "*" else "." if c == "?" else re.escape(c) for c in folded_mask)
    return re.compile(regex, re.DOTALL)


def _casemapped(word: str, fold) -> str:
    """Regex for ``word`` that also matches its casemapping equivalents (foo[m] = FOO{M})."""
    out = []
    for ch in word:
        alts = sorted({ch, *(x for x in _CASE_SPECIALS if fold(x) == fold(ch))})
        out.append(re.escape(ch) if len(alts) == 1 else "[" + "".join(re.escape(a) for a in alts) + "]")
    return "".join(out)


class SessionListener:
    """Override what you need; every hook defaults to doing nothing."""

    def buffer_added(self, buf: Buffer) -> None: ...
    def buffer_removed(self, buf: Buffer) -> None: ...
    def buffer_changed(self, buf: Buffer) -> None: ...  # name, topic, activity, joined
    def buffer_cleared(self, buf: Buffer) -> None: ...
    def line_added(self, buf: Buffer, line: Line) -> None: ...
    def members_changed(self, buf: Buffer) -> None: ...
    def active_changed(self, buf: Buffer) -> None: ...
    def status_changed(self) -> None: ...
    def highlighted(self, buf: Buffer, line: Line) -> None: ...
    def exit_requested(self) -> None: ...


class Session:
    def __init__(self, config: Config, listener: SessionListener | None = None,
                 settings: ClientSettings | None = None) -> None:
        self.config = config
        self.listener = listener or SessionListener()
        self._raw_file = None
        if config.logging.raw_log:
            raw_path = Path(config.logging.raw_log).expanduser()
            raw_path.parent.mkdir(parents=True, exist_ok=True)
            self._raw_file = open_private(raw_path, buffering=1)  # mode 600: it has private messages
        self.client = IRCClient(settings or config.client_settings(), self._on_event,
                                raw_log=self._write_raw if self._raw_file else None)
        self.client.ignore_check = self.is_ignored  # type: ignore[attr-defined]

        self.server_buffer = Buffer(config.network_name, BufferKind.SERVER, SERVER_KEY,
                                    config.ui.scrollback)
        self.buffers: dict[str, Buffer] = {SERVER_KEY: self.server_buffer}
        self.active = self.server_buffer
        self.logger = ChatLogger(config.log_directory, config.network_name, self.client.fold,
                                 on_error=lambda text: self.error(self.server_buffer, text))
        self.logger.enabled = config.logging.enabled
        self.ignores: list[str] = list(config.ui.ignore)
        self._task: asyncio.Task | None = None
        self.quit_reason: str | None = None  # set by /quit for the UI to pass to shutdown()
        self._switch_on_join: set[str] = set()
        self._close_on_part: set[str] = set()
        self._names_requested: set[str] = set()
        self._hl_cache: tuple[tuple[str, str] | None, re.Pattern[str] | None] = (None, None)

        for warning in config.warnings:
            self.error(self.server_buffer, f"Config: {warning}")

    # ============================================================ lifecycle
    def start(self) -> None:
        """Start (or restart) the connection task. Must run inside the event loop."""
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self.client.run(), name="irc-client")
            self._task.add_done_callback(self._task_done)

    def _task_done(self, task: asyncio.Task) -> None:
        if task.cancelled():
            return
        if (exc := task.exception()) is not None:
            self.error(self.server_buffer, f"Connection task crashed: {exc!r}. Use /reconnect.")

    def reconnect(self) -> None:
        if self._task is None or self._task.done():
            self.start()
        else:
            self.client.reconnect_now()

    async def shutdown(self, reason: str | None = None) -> None:
        try:
            await asyncio.wait_for(self.client.quit(reason), 4)
        except (asyncio.TimeoutError, Exception):
            pass
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
        if self._raw_file:
            self._raw_file.close()
            self._raw_file = None

    def _write_raw(self, direction: str, line: str) -> None:
        if self._raw_file:
            self._raw_file.write(f"{datetime.now():%Y-%m-%d %H:%M:%S.%f} {direction} {line}\n")

    # ============================================================== buffers
    @property
    def buffer_list(self) -> list[Buffer]:
        return list(self.buffers.values())

    def find_buffer(self, name: str) -> Buffer | None:
        return self.buffers.get(self.client.fold(name))

    def buffer_for(self, name: str, kind: BufferKind | None = None) -> Buffer:
        """Find or create the buffer for a channel or nick."""
        key = self.client.fold(name)
        buf = self.buffers.get(key)
        if buf is None:
            if kind is None:
                kind = BufferKind.CHANNEL if self.client.is_channel(name) else BufferKind.QUERY
            buf = Buffer(name, kind, key, self.config.ui.scrollback)
            self.buffers[key] = buf
            self.listener.buffer_added(buf)
        return buf

    def switch_to(self, buf: Buffer) -> None:
        if buf.key not in self.buffers:
            return
        self.active = buf
        if buf.activity or buf.unread:
            buf.activity, buf.unread = Activity.NONE, 0
            self.listener.buffer_changed(buf)
        self.listener.active_changed(buf)

    def switch_relative(self, step: int) -> None:
        bufs = self.buffer_list
        i = bufs.index(self.active) if self.active in bufs else 0
        self.switch_to(bufs[(i + step) % len(bufs)])

    def switch_index(self, index: int) -> None:
        bufs = self.buffer_list
        if 0 <= index < len(bufs):
            self.switch_to(bufs[index])

    def close_buffer(self, buf: Buffer, reason: str | None = None) -> None:
        if buf.kind is BufferKind.SERVER:
            self.error(buf, "The server buffer can't be closed. Use /quit to exit.")
            return
        if buf.kind is BufferKind.CHANNEL:
            if buf.joined and self.client.registered:
                self._close_on_part.add(buf.key)
                self.client.part(buf.name, reason)
                return
            self.client.forget_channel(buf.name)  # closed while offline: don't rejoin it later
        self._remove_buffer(buf)

    def _remove_buffer(self, buf: Buffer) -> None:
        bufs = self.buffer_list
        index = bufs.index(buf)
        del self.buffers[buf.key]
        self.listener.buffer_removed(buf)
        if self.active is buf:
            self.switch_to(self.buffer_list[max(0, index - 1)])

    def _rename_buffer(self, buf: Buffer, new_name: str) -> None:
        new_key = self.client.fold(new_name)
        if new_key in self.buffers and self.buffers[new_key] is not buf:
            return  # a buffer with that name already exists; keep both as they are
        items = [(new_key if k == buf.key else k, v) for k, v in self.buffers.items()]
        self.buffers = dict(items)
        buf.name, buf.key = new_name, new_key
        self.listener.buffer_changed(buf)

    def clear(self, buf: Buffer) -> None:
        buf.lines.clear()
        self.listener.buffer_cleared(buf)

    # ================================================================ lines
    def add_line(self, buf: Buffer, line: Line, activity: Activity = Activity.MESSAGE) -> None:
        buf.lines.append(line)
        self.logger.write(buf, line)
        self.listener.line_added(buf, line)
        if line.highlight:
            activity = Activity.HIGHLIGHT
        if buf is not self.active and activity > Activity.NONE:
            changed = activity > buf.activity
            buf.activity = max(buf.activity, activity)
            if activity >= Activity.MESSAGE:
                buf.unread += 1
                changed = True
            if changed:
                self.listener.buffer_changed(buf)
        if line.highlight:
            self.listener.highlighted(buf, line)

    def _line(self, kind: str, text: str, time: datetime | None = None, **kw) -> Line:
        if kw.get("nick"):
            kw["nick"] = strip(kw["nick"])  # names reach the screen and logs too
        return Line(time or datetime.now().astimezone(), kind, text, **kw)

    def info(self, buf: Buffer, text: str, time: datetime | None = None,
             activity: Activity = Activity.NONE) -> None:
        self.add_line(buf, self._line(B.INFO, text, time), activity)

    def error(self, buf: Buffer, text: str, time: datetime | None = None) -> None:
        self.add_line(buf, self._line(B.ERROR, text, time), Activity.MESSAGE)

    # =========================================================== highlights
    def _highlight_pattern(self) -> re.Pattern[str] | None:
        nick = self.client.nick
        key = (nick, self.client.isupport.casemapping)
        if self._hl_cache[0] != key:
            words = [w for w in [nick, *self.config.ui.highlight_words] if w]
            pattern = None
            if words:
                alt = "|".join(_casemapped(w, self.client.fold) for w in words)
                edge = r"[\w\[\]\\`^{}|-]"
                pattern = re.compile(rf"(?<!{edge})(?:{alt})(?!{edge})", re.IGNORECASE)
            self._hl_cache = (key, pattern)
        return self._hl_cache[1]

    def is_highlight(self, text: str) -> bool:
        pattern = self._highlight_pattern()
        return bool(pattern and pattern.search(strip(text)))

    # =============================================================== ignore
    def is_ignored(self, source: Source | None) -> bool:
        if source is None or source.is_server or not self.ignores:
            return False
        mask = self.client.fold(f"{source.nick}!{source.user or '*'}@{source.host or '*'}")
        for pattern in self.ignores:
            if "!" not in pattern and "@" not in pattern:
                pattern += "!*@*"
            if _mask_regex(self.client.fold(pattern)).fullmatch(mask):
                return True
        return False

    # ================================================================ input
    def handle_input(self, text: str, buf: Buffer | None = None) -> None:
        """Process a line (or a multi-line paste) typed into ``buf``."""
        from .commands import run_command

        buf = buf or self.active
        if "\n" in text or "\r" in text:
            # Pasted text is always sent as text: a pasted "/quit" must not quit.
            for line in split_paste(text):
                self.send_text(buf, line)
            return
        if not text.strip():
            return
        if text.startswith("/") and not text.startswith("//"):
            run_command(self, buf, text[1:])
        else:
            self.send_text(buf, text[1:] if text.startswith("//") else text)

    def send_text(self, buf: Buffer, text: str) -> None:
        if buf.kind is BufferKind.SERVER:
            self.error(buf, "This is the server buffer. Use /join #channel or /msg nick text.")
            return
        if buf.kind is BufferKind.CHANNEL and not buf.joined:
            self.error(buf, f"You're not in {buf.name}. Use /join {buf.name} to rejoin.")
            return
        self.say(buf.name, text, buf=buf)

    def say(self, target: str, text: str, kind: str = "privmsg", buf: Buffer | None = None) -> None:
        try:
            chunks = self.client.say(target, text, kind)
        except NotConnected:
            self.error(buf or self.active, "Not connected to the server.")
            return
        except ProtocolError as exc:
            self.error(buf or self.active, f"Can't send that: {exc}")
            return
        buf = buf or self.buffer_for(target)
        line_kind = {"privmsg": B.MESSAGE, "action": B.ACTION, "notice": B.NOTICE}[kind]
        prefix = self._prefix_of(buf, self.client.nick)
        for chunk in chunks:
            shown = redact_service_text(target, chunk)
            self.add_line(buf, self._line(line_kind, shown, nick=self.client.nick,
                                          prefix=prefix, is_self=True), Activity.NONE)

    def _prefix_of(self, buf: Buffer, nick: str | None) -> str:
        if buf.kind is not BufferKind.CHANNEL or not nick:
            return ""
        ch = self.client.get_channel(buf.name)
        member = ch.users.get(self.client.fold(nick)) if ch else None
        return self.client.isupport.symbol_for(member.modes) if member else ""

    def members(self, buf: Buffer) -> list[tuple[str, str]]:
        """(prefix symbol, nick) for a channel buffer, ops first, then by name."""
        ch = self.client.get_channel(buf.name) if buf.kind is BufferKind.CHANNEL else None
        if ch is None:
            return []
        isup = self.client.isupport
        rank = lambda m: (isup.mode_rank(m.modes[0]) if m.modes else 99, m.nick.casefold())  # noqa: E731
        return [(isup.symbol_for(m.modes), m.nick) for m in sorted(ch.users.values(), key=rank)]

    def completions(self, buf: Buffer) -> list[str]:
        """Nicks for tab completion, most recent speakers first."""
        recent = [nick for nick in reversed(buf.speakers.values())]
        others = [nick for _, nick in self.members(buf)]
        if buf.kind is BufferKind.QUERY:
            others.append(buf.name)
        seen: set[str] = set()
        out = []
        for nick in recent + others:
            folded = self.client.fold(nick)
            if folded not in seen and not self.client.is_me(nick):
                seen.add(folded)
                out.append(nick)
        return out

    def request_names(self, channel: str) -> None:
        self._names_requested.add(self.client.fold(channel))
        self.client.send("NAMES", channel)

    def join(self, channel: str, key: str | None = None, switch: bool = True) -> None:
        if switch:
            self._switch_on_join.add(self.client.fold(channel))
        self.client.join(channel, key)

    # =============================================================== events
    def _on_event(self, event: ev.Event) -> None:
        handler = getattr(self, f"_ev_{type(event).__name__}", None)
        if handler is not None:
            handler(event)

    def _ev_Connecting(self, e: ev.Connecting) -> None:
        mode = "TLS" if e.tls else "plaintext"
        attempt = f", attempt {e.attempt}" if e.attempt > 1 else ""
        self.info(self.server_buffer, f"Connecting to {e.host}:{e.port} ({mode}{attempt})…", e.time)
        self.listener.status_changed()

    def _ev_Connected(self, e: ev.Connected) -> None:
        if e.tls_info:
            self.info(self.server_buffer, f"Connected to {e.host}:{e.port} [{e.tls_info}]", e.time)
        else:
            self.error(self.server_buffer, f"Connected to {e.host}:{e.port} without encryption", e.time)
        self.listener.status_changed()

    def _ev_Registered(self, e: ev.Registered) -> None:
        self.info(self.server_buffer, f"Registered as {e.nick}", e.time)
        self.listener.status_changed()

    def _ev_Disconnected(self, e: ev.Disconnected) -> None:
        if e.reconnect_in is not None:
            text = f"Disconnected: {e.reason}. Reconnecting in {e.reconnect_in:.0f}s (or /reconnect)."
        else:
            text = f"Disconnected: {e.reason}"
        self.error(self.server_buffer, text, e.time)
        for buf in self.buffer_list:
            if buf.kind is BufferKind.CHANNEL and buf.joined:
                buf.joined = False
                self.info(buf, "Disconnected from the server", e.time)
                self.listener.buffer_changed(buf)
                self.listener.members_changed(buf)
        self.listener.status_changed()

    def _ev_SaslResult(self, e: ev.SaslResult) -> None:
        if e.success:
            self.info(self.server_buffer, f"SASL: {e.text}", e.time)
        else:
            self.error(self.server_buffer, f"SASL authentication failed: {e.text}", e.time)

    def _ev_Info(self, e: ev.Info) -> None:
        (self.error if e.error else self.info)(self.server_buffer, e.text, e.time)

    # ----------------------------------------------------------------- chat
    def _ev_ChatMessage(self, e: ev.ChatMessage) -> None:
        if not e.is_self and self.is_ignored(e.source):
            return
        nick = e.source.nick if e.source else self.config.server.host
        from_server = e.source is None or e.source.is_server or not self.client.registered
        if e.private:
            peer = e.target if e.is_self else nick
            if e.kind == "notice" and not e.is_self:
                buf = self.server_buffer if from_server else (self.find_buffer(peer) or self.server_buffer)
                highlight = False
            else:
                buf = self.buffer_for(peer, BufferKind.QUERY)
                highlight = not e.is_self
        else:
            buf = self.buffer_for(e.target, BufferKind.CHANNEL)
            highlight = not e.is_self and self.is_highlight(e.text)
            if e.source and not e.is_self:
                buf.note_speaker(self.client.fold(nick), nick)
        kind = {"privmsg": B.MESSAGE, "action": B.ACTION, "notice": B.NOTICE}[e.kind]
        text = e.text
        if e.status_prefix:
            text = f"[to {e.status_prefix}{e.target}] {text}"
        if e.is_self:
            text = redact_service_text(e.target, text)
        line = self._line(kind, text, e.time, nick=nick, prefix=self._prefix_of(buf, nick),
                          is_self=e.is_self, highlight=highlight)
        self.add_line(buf, line, Activity.NONE if e.is_self else Activity.MESSAGE)

    def _ev_CtcpRequest(self, e: ev.CtcpRequest) -> None:
        if self.is_ignored(e.source):
            return
        who = e.source.nick if e.source else "?"
        where = "" if not self.client.is_channel(e.target) else f" (to {e.target})"
        replied = " — replied" if e.replied else ""
        self.info(self.server_buffer, f"CTCP {e.command} from {who}{where}{replied}", e.time,
                  Activity.EVENT)

    def _ev_CtcpReply(self, e: ev.CtcpReply) -> None:
        who = e.source.nick if e.source else "?"
        text = e.args
        if e.command == "PING":
            try:
                text = f"{time.time() - float(e.args):.3f}s"
            except ValueError:
                pass
        self.info(self.active, f"CTCP {e.command} reply from {who}: {text}", e.time, Activity.EVENT)

    # ----------------------------------------------------------- membership
    def _ev_Join(self, e: ev.Join) -> None:
        buf = self.buffer_for(e.channel, BufferKind.CHANNEL)
        if e.is_self:
            buf.joined = True
            if buf.name != e.channel:
                buf.name = e.channel
            self.info(buf, f"You joined {e.channel}", e.time)
            self.listener.buffer_changed(buf)
            if buf.key in self._switch_on_join:
                self._switch_on_join.discard(buf.key)
                self.switch_to(buf)
        elif self.config.ui.show_join_part:
            host = f" ({e.source.userhost})" if e.source.userhost else ""
            self.add_line(buf, self._line(B.JOIN, f"{e.source.nick}{host} joined {e.channel}", e.time),
                          Activity.EVENT)
        self.listener.members_changed(buf)

    def _ev_Part(self, e: ev.Part) -> None:
        buf = self.find_buffer(e.channel)
        if buf is None:
            return
        reason = f" ({e.reason})" if e.reason else ""
        if e.is_self:
            buf.joined = False
            if buf.key in self._close_on_part:
                self._close_on_part.discard(buf.key)
                self._remove_buffer(buf)
                return
            self.add_line(buf, self._line(B.PART, f"You left {e.channel}{reason}", e.time))
            self.listener.buffer_changed(buf)
        elif self.config.ui.show_join_part:
            self.add_line(buf, self._line(B.PART, f"{e.source.nick} left {e.channel}{reason}", e.time),
                          Activity.EVENT)
        self.listener.members_changed(buf)

    def _ev_Kick(self, e: ev.Kick) -> None:
        buf = self.find_buffer(e.channel)
        if buf is None:
            return
        by = e.source.nick if e.source else "the server"
        reason = f" ({e.reason})" if e.reason else ""
        if e.is_self:
            buf.joined = False
            line = self._line(B.KICK, f"You were kicked from {e.channel} by {by}{reason}", e.time,
                              highlight=True)
            self.add_line(buf, line)
            self.listener.buffer_changed(buf)
        else:
            self.add_line(buf, self._line(B.KICK, f"{e.nick} was kicked by {by}{reason}", e.time),
                          Activity.EVENT)
        self.listener.members_changed(buf)

    def _ev_Quit(self, e: ev.Quit) -> None:
        reason = f" ({e.reason})" if e.reason else ""
        text = f"{e.source.nick} quit{reason}"
        targets = [b for name in e.channels if (b := self.find_buffer(name))]
        if not self.config.ui.show_join_part:
            targets = []
        if (query := self.find_buffer(e.source.nick)) and query.kind is BufferKind.QUERY:
            targets.append(query)
        for buf in targets:
            self.add_line(buf, self._line(B.QUIT, text, e.time), Activity.EVENT)
        for name in e.channels:
            if buf := self.find_buffer(name):
                self.listener.members_changed(buf)

    def _ev_NickChange(self, e: ev.NickChange) -> None:
        text = f"You are now known as {e.new}" if e.is_self else f"{e.old} is now known as {e.new}"
        targets = [b for name in e.channels if (b := self.find_buffer(name))]
        query = self.find_buffer(e.old)
        if query is not None and query.kind is BufferKind.QUERY:
            self._rename_buffer(query, e.new)
            targets.append(query)
        if e.is_self:
            targets.append(self.server_buffer)
            self.listener.status_changed()
        for buf in targets:
            self.add_line(buf, self._line(B.NICK, text, e.time), Activity.EVENT)
            if buf.speakers.pop(self.client.fold(e.old), None) is not None:
                buf.note_speaker(self.client.fold(e.new), e.new)
        for name in e.channels:
            if buf := self.find_buffer(name):
                self.listener.members_changed(buf)

    def _ev_MembersChanged(self, e: ev.MembersChanged) -> None:
        buf = self.find_buffer(e.channel)
        if buf is None:
            return
        self.listener.members_changed(buf)
        if buf.key in self._names_requested:
            self._names_requested.discard(buf.key)
            members = self.members(buf)
            listing = " ".join(f"{p}{n}" for p, n in members)
            self.info(buf, f"{len(members)} users in {buf.name}: {listing}", e.time)

    def _ev_Topic(self, e: ev.Topic) -> None:
        buf = self.find_buffer(e.channel)
        if buf is None:
            if not e.changed:  # the reply to "/topic #chan" for a channel we're not in
                text = f"Topic for {e.channel}: {e.topic}" if e.topic else f"{e.channel} has no topic"
                self.add_line(self.active, self._line(B.TOPIC, text, e.time), Activity.NONE)
            return
        buf.topic = e.topic
        if e.changed:
            text = f"{e.setter} changed the topic to: {e.topic}" if e.topic else f"{e.setter} cleared the topic"
        else:
            text = f"Topic: {e.topic}"
        self.add_line(buf, self._line(B.TOPIC, text, e.time), Activity.EVENT)
        self.listener.buffer_changed(buf)

    def _ev_ModeChange(self, e: ev.ModeChange) -> None:
        who = e.source.nick if e.source else "server"
        modes = " ".join(e.modes)
        if e.is_channel and (buf := self.find_buffer(e.target)):
            self.add_line(buf, self._line(B.MODE, f"{who} sets mode {modes}", e.time), Activity.EVENT)
            self.listener.members_changed(buf)
        else:
            self.info(self.server_buffer, f"Mode {modes} for {e.target}", e.time)
            self.listener.status_changed()

    def _ev_Invite(self, e: ev.Invite) -> None:
        if self.is_ignored(e.source):
            return
        who = e.source.nick if e.source else "Someone"
        self.add_line(self.active, self._line(
            B.INFO, f"{who} invites you to {e.channel} (type /join {e.channel})", e.time, highlight=True))

    # ------------------------------------------------------- server replies
    def _ev_ServerMessage(self, e: ev.ServerMessage) -> None:
        msg = e.msg
        if not msg.is_numeric:
            src = f"{msg.nick}: " if msg.nick else ""
            self.info(self.server_buffer, f"{src}{msg.command} {' '.join(msg.params)}".strip(), e.time)
            return
        routed = format_numeric(msg, self)
        if routed is None:
            return
        buf, text = routed
        kind = B.ERROR if msg.command[0] in "45" else B.SERVER
        activity = Activity.MESSAGE if kind == B.ERROR else Activity.NONE
        self.add_line(buf, self._line(kind, text, e.time), activity)


# ============================================================= numerics
_WHOIS = {"301", "307", "311", "312", "313", "317", "318", "319", "320", "330", "338", "378",
          "671", "276", "379"}
_CHANNEL_REPLIES = {"324", "329", "331", "333", "341", "346", "347", "348", "349", "367", "368"}
_CHANNEL_ERRORS = {"403", "404", "405", "442", "467", "471", "473", "474", "475", "476", "477",
                   "482", "489"}
_SILENT = {"005", "366"}


def _fmt_time(ts: str) -> str:
    try:
        return datetime.fromtimestamp(int(ts)).strftime("%Y-%m-%d %H:%M")
    except (ValueError, OverflowError, OSError):
        return ts


def _fmt_duration(seconds: str) -> str:
    try:
        s = int(seconds)
    except ValueError:
        return seconds
    days, s = divmod(s, 86400)
    hours, s = divmod(s, 3600)
    minutes, s = divmod(s, 60)
    parts = [f"{v}{u}" for v, u in ((days, "d"), (hours, "h"), (minutes, "m")) if v]
    return " ".join(parts + [f"{s}s"]) if parts or s else "0s"


def format_numeric(msg: Message, session: Session) -> tuple[Buffer, str] | None:
    """Decide where a numeric reply goes and how it reads. None means hide it."""
    code = msg.command
    p = msg.params[1:]  # the first parameter is always our own nick
    p0 = p[0] if p else ""
    last = p[-1] if p else ""
    server, active = session.server_buffer, session.active

    if code in _SILENT:
        return None
    if code == "353":  # NAMES for a channel we're not in
        return active, f"Names in {p[1] if len(p) > 1 else '?'}: {last}"
    if code in ("372", "375"):
        return server, last[2:] if last.startswith("- ") else last
    if code in _WHOIS:
        text = {
            "311": lambda: f"{p0} is {p[1]}@{p[2]} ({last})" if len(p) >= 4 else " ".join(p),
            "312": lambda: f"{p0} is on {p[1]} ({last})" if len(p) >= 3 else " ".join(p),
            "317": lambda: f"{p0} has been idle {_fmt_duration(p[1])}"
                           + (f", online since {_fmt_time(p[2])}" if len(p) > 3 else ""),
            "318": lambda: f"End of WHOIS for {p0}",
            "319": lambda: f"{p0} is in {last}",
            "330": lambda: f"{p0} is logged in as {p[1]}" if len(p) >= 3 else " ".join(p),
            "301": lambda: f"{p0} is away: {last}",
        }.get(code, lambda: " ".join(p))()
        return active, text
    if code in _CHANNEL_REPLIES or code in _CHANNEL_ERRORS:
        channel = p[1] if code == "341" and len(p) > 1 else p0
        buf = session.find_buffer(channel) or active
        text = {
            "324": lambda: f"Channel modes: {' '.join(p[1:])}",
            "329": lambda: f"Channel created {_fmt_time(p[1])}" if len(p) > 1 else " ".join(p),
            "333": lambda: f"Topic set by {p[1].split('!')[0]} on {_fmt_time(p[2])}"
                           if len(p) > 2 else " ".join(p),
            "331": lambda: "No topic is set",
            "341": lambda: f"Inviting {p0} to {channel}",
        }.get(code, lambda: f"{p0}: {last}" if code in _CHANNEL_ERRORS else " ".join(p[1:]))()
        return buf, text
    if code == "401":
        buf = session.find_buffer(p0) or active
        return buf, f"{p0}: {last}"
    if code[0] in "45":
        return active, " ".join(p[:-1] + [last]) if len(p) > 1 else last
    return server, " ".join(p)
