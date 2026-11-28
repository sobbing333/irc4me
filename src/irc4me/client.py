"""The IRC connection: transport, registration, state tracking and keepalive.

``IRCClient.run()`` owns one network connection for the lifetime of the app:
it connects, registers (CAP -> SASL -> NICK/USER), keeps the link alive with
PINGs, tracks channels and members, and reconnects with exponential backoff.
Everything it learns is reported through a single ``on_event`` callback.

The client is deliberately UI-agnostic; see ``session.py`` for how events
become lines on screen.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import random
import ssl
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from email.utils import formatdate
from enum import Enum

from . import __version__
from . import events as ev
from .irc.isupport import ISupport
from .irc.message import Message, ProtocolError, Source, decode_line
from .irc.split import split_message, text_budget
from .redact import redact_raw
from .state import Channel, Member

log = logging.getLogger(__name__)

MAX_INCOMING_LINE = 16 * 1024  # 8191 bytes of tags + 512 of message, with slack
# Capabilities we ask for whenever the server offers them. Both only change
# message formats in ways the parser already handles.
WANTED_CAPS = ("server-time", "multi-prefix")
CTCP_SUPPORTED = ("ACTION", "CLIENTINFO", "PING", "TIME", "VERSION")
_NICK_ERRORS = {"431", "432", "433", "436", "437"}
_SASL_FAIL = {"902", "904", "905", "906"}


class State(Enum):
    DISCONNECTED = "disconnected"
    CONNECTING = "connecting"
    REGISTERING = "registering"
    CONNECTED = "connected"


class NotConnected(RuntimeError):
    pass


class ConnectAborted(Exception):
    """A connection attempt was abandoned by /reconnect or /quit."""


@dataclass
class ClientSettings:
    host: str
    port: int = 6697
    tls: bool = True
    tls_verify: bool = True
    tls_certfile: str | None = None
    tls_keyfile: str | None = None
    password: str | None = None  # server password (PASS), e.g. for bouncers
    nick: str = "irc4me"
    alt_nicks: list[str] = field(default_factory=list)
    username: str = "irc4me"
    realname: str = "irc4me user"
    sasl_mechanism: str | None = None  # "PLAIN", "EXTERNAL" or None
    sasl_username: str | None = None
    sasl_password: str | None = None
    sasl_required: bool = True  # abort instead of connecting unauthenticated
    autojoin: list[tuple[str, str | None]] = field(default_factory=list)
    reconnect: bool = True
    reconnect_min_delay: float = 2.0
    reconnect_max_delay: float = 300.0
    # The backoff only resets once a registered connection has lasted this long,
    # so a server that kills us right after 001 isn't hammered every 2 seconds.
    stable_connection: float = 60.0
    connect_timeout: float = 20.0
    registration_timeout: float = 60.0
    ping_interval: float = 90.0  # send a PING this often
    ping_timeout: float = 120.0  # give up if nothing arrives this long after a PING
    motd_wait: float = 15.0  # autojoin anyway if the server never ends its MOTD
    flood_burst: int = 5
    flood_interval: float = 2.0  # seconds per message once the burst is spent
    quit_message: str = "irc4me"
    version_reply: str = f"irc4me {__version__}"


class TokenBucket:
    """Outgoing flood control: ``burst`` messages at once, then one per ``interval``."""

    def __init__(self, burst: int, interval: float) -> None:
        self.capacity = max(1, burst)
        self.interval = max(0.0, interval)
        self.tokens = float(self.capacity)
        self._last = asyncio.get_running_loop().time()

    def _refill(self) -> None:
        now = asyncio.get_running_loop().time()
        if self.interval == 0:
            self.tokens = float(self.capacity)
        else:
            self.tokens = min(self.capacity, self.tokens + (now - self._last) / self.interval)
        self._last = now

    async def acquire(self) -> None:
        while True:
            self._refill()
            if self.tokens >= 1:
                self.tokens -= 1
                return
            await asyncio.sleep((1 - self.tokens) * self.interval)


def _message_time(msg: Message) -> datetime | None:
    stamp = msg.tags.get("time")
    if not stamp:
        return None
    try:
        return datetime.fromisoformat(stamp).astimezone()
    except ValueError:
        return None


class IRCClient:
    def __init__(
        self,
        settings: ClientSettings,
        on_event: Callable[[ev.Event], None],
        *,
        raw_log: Callable[[str, str], None] | None = None,
    ) -> None:
        self.settings = settings
        self._on_event = on_event
        self.raw_log = raw_log  # called with ("<<" | ">>", line), secrets redacted
        # Optional filter: messages, CTCPs and invites from ignored sources are
        # dropped before anything else happens (in particular, no CTCP replies).
        self.ignore_check: Callable[[Source | None], bool] | None = None

        self.state = State.DISCONNECTED
        self.nick = settings.nick
        self.user: str | None = None  # our own user@host, learned from JOIN echoes
        self.host: str | None = None
        self.isupport = ISupport()
        self.channels: dict[str, Channel] = {}
        self.caps: set[str] = set()
        self.lag: float | None = None
        self.away = False
        self.account: str | None = None

        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._queue: asyncio.Queue[str] = asyncio.Queue()
        self._bucket: TokenBucket | None = None
        self._wake = asyncio.Event()
        self._abort_connect = asyncio.Event()
        self._conn_closed = asyncio.Event()
        self._stopping = False
        self._skip_backoff = False
        self._fatal: str | None = None
        self._disconnect_reason: str | None = None
        # The channels we want to be in, with their keys: the autojoin list to
        # start with, then updated by our own JOINs, PARTs and KICKs. Every
        # (re)connect joins exactly these. It is never rebuilt from a snapshot
        # of a connection, so a link that drops before the JOINs come back
        # can't wipe it.
        self._wanted: dict[str, str | None] = {}
        for name, key in settings.autojoin:
            self._want(name, key)
        self._join_keys: dict[str, str] = {}
        self._ctcp_times: deque[float] = deque()
        self._msg_time: datetime | None = None
        self._reset_connection_state()

        self._handlers: dict[str, Callable[[Message], bool]] = {
            "PING": self._on_ping, "PONG": self._on_pong, "ERROR": self._on_error,
            "CAP": self._on_cap, "AUTHENTICATE": self._on_authenticate,
            "001": self._on_welcome, "005": self._on_isupport,
            "376": self._on_motd_end, "422": self._on_motd_end,
            "JOIN": self._on_join, "PART": self._on_part, "KICK": self._on_kick,
            "QUIT": self._on_quit, "NICK": self._on_nick, "MODE": self._on_mode,
            "TOPIC": self._on_topic, "332": self._on_rpl_topic, "331": self._on_rpl_notopic,
            "333": self._on_rpl_topicwhotime, "353": self._on_names, "366": self._on_end_of_names,
            "PRIVMSG": self._on_privmsg, "NOTICE": self._on_notice, "INVITE": self._on_invite,
            "305": self._on_unaway, "306": self._on_nowaway, "396": self._on_hosthidden,
            "900": self._on_loggedin, "901": self._on_loggedout, "903": self._on_sasl_success,
            "907": self._on_sasl_already, "908": lambda m: True,
        }
        for numeric in _NICK_ERRORS:
            self._handlers[numeric] = self._on_nick_error
        for numeric in _SASL_FAIL:
            self._handlers[numeric] = self._on_sasl_fail

    # =============================================================== helpers
    def fold(self, name: str) -> str:
        return self.isupport.fold(name)

    def is_me(self, nick: str | None) -> bool:
        return bool(nick) and self.fold(nick) == self.fold(self.nick)

    def is_channel(self, name: str) -> bool:
        return self.isupport.is_channel(name)

    def get_channel(self, name: str) -> Channel | None:
        return self.channels.get(self.fold(name))

    @property
    def registered(self) -> bool:
        return self.state is State.CONNECTED

    @property
    def wanted_channels(self) -> dict[str, str | None]:
        """Channels (and keys) that every reconnect joins."""
        return dict(self._wanted)

    def forget_channel(self, name: str) -> None:
        """Don't rejoin ``name`` on the next connect (e.g. its buffer was closed offline)."""
        for channel in name.split(","):
            self._unwant(channel)

    def _wanted_name(self, name: str) -> str | None:
        folded = self.fold(name)
        return next((n for n in self._wanted if self.fold(n) == folded), None)

    def _want(self, name: str, key: str | None) -> None:
        existing = self._wanted_name(name)
        if existing is None:
            self._wanted[name] = key
        else:  # keep the position, take the server's spelling and the newest key
            self._wanted = {(name if n == existing else n): (key if n == existing else k)
                            for n, k in self._wanted.items()}

    def _unwant(self, name: str) -> None:
        existing = self._wanted_name(name)
        if existing is not None:
            del self._wanted[existing]

    def _emit(self, event: ev.Event) -> None:
        if self._msg_time is not None:
            event.time = self._msg_time
        try:
            self._on_event(event)
        except Exception:  # a broken listener must never kill the connection
            log.exception("event listener failed on %r", event)

    def _info(self, text: str, error: bool = False) -> None:
        self._emit(ev.Info(text=text, error=error))

    def _loop_time(self) -> float:
        return asyncio.get_running_loop().time()

    # ============================================================ lifecycle
    async def run(self) -> None:
        """Connect and stay connected until ``quit()`` or a fatal error."""
        self._stopping = False
        self._fatal = None
        attempt = 0
        while True:
            reason = "Connection closed"
            self._abort_connect.clear()
            try:
                await self._connect_and_serve(attempt)
                reason = self._disconnect_reason or "Connection closed by server"
            except asyncio.CancelledError:
                self._close_transport()
                raise
            except ConnectAborted:
                reason = "Quit" if self._stopping else "Reconnecting at user request"
            except ssl.SSLCertVerificationError as exc:
                reason = f"TLS certificate verification failed: {exc.verify_message}"
            except (OSError, asyncio.TimeoutError, ConnectionError, ssl.SSLError) as exc:
                reason = self._disconnect_reason or _describe_error(exc)
            stable = (self._was_registered and
                      self._loop_time() - self._registered_at >= self.settings.stable_connection)
            self.state = State.DISCONNECTED

            if self._stopping or self._fatal or not self.settings.reconnect:
                self._emit(ev.Disconnected(reason=self._fatal or reason, reconnect_in=None))
                return
            if stable or self._skip_backoff:
                attempt = 0
            delay = 0.0 if self._skip_backoff else self._backoff(attempt)
            self._skip_backoff = False
            attempt += 1
            self._emit(ev.Disconnected(reason=reason, reconnect_in=delay))
            self._wake.clear()
            try:
                await asyncio.wait_for(self._wake.wait(), delay)
            except asyncio.TimeoutError:
                pass
            if self._stopping:
                self._emit(ev.Disconnected(reason="Quit", reconnect_in=None))
                return

    def _backoff(self, attempt: int) -> float:
        s = self.settings
        base = min(s.reconnect_max_delay, s.reconnect_min_delay * (2 ** attempt))
        return base * random.uniform(0.85, 1.15)  # jitter so clients don't stampede

    async def quit(self, reason: str | None = None, timeout: float = 3.0) -> None:
        """Send QUIT, wait briefly for the server to close, then stop for good."""
        self._stopping = True
        self._wake.set()
        self._abort_connect.set()  # don't finish a connection attempt that's in progress
        if self._writer is None or self._writer.is_closing():
            return
        try:
            self._write(Message("QUIT", [reason or self.settings.quit_message]).serialize())
            await asyncio.wait_for(self._writer.drain(), timeout)
            await asyncio.wait_for(self._conn_closed.wait(), timeout)
        except (asyncio.TimeoutError, OSError, ProtocolError, NotConnected):
            pass
        self._drop("Quit")

    def reconnect_now(self) -> None:
        """Skip the backoff timer, or drop the current link and reconnect."""
        self._skip_backoff = True
        if self.state is State.DISCONNECTED:
            self._wake.set()
        elif self.state is State.CONNECTING:
            self._abort_connect.set()  # abandon a slow or stuck TCP/TLS handshake
        else:
            self._drop("Reconnecting at user request")

    # ========================================================== connection
    def _ssl_context(self) -> ssl.SSLContext:
        s = self.settings
        ctx = ssl.create_default_context()
        if not s.tls_verify:
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        if s.tls_certfile:
            ctx.load_cert_chain(s.tls_certfile, s.tls_keyfile or None)
        return ctx

    async def _connect_and_serve(self, attempt: int) -> None:
        s = self.settings
        self._was_registered = False
        self._disconnect_reason = None
        self.state = State.CONNECTING
        self._emit(ev.Connecting(host=s.host, port=s.port, tls=s.tls, attempt=attempt + 1))
        try:
            ctx = self._ssl_context() if s.tls else None
        except (OSError, ssl.SSLError) as exc:
            # A missing or unreadable client certificate won't fix itself: stop.
            self._fatal = f"Could not load the TLS client certificate: {exc}"
            raise
        reader, writer = await self._open_connection(ctx)
        self._reader, self._writer = reader, writer
        self._conn_closed.clear()
        self._reset_connection_state()
        self.state = State.REGISTERING

        tls_info = None
        ssl_obj = writer.get_extra_info("ssl_object")
        if ssl_obj is not None:
            cipher = ssl_obj.cipher()
            tls_info = f"{ssl_obj.version()}, {cipher[0]}" if cipher else ssl_obj.version()
        self._emit(ev.Connected(host=s.host, port=s.port, tls_info=tls_info))

        tasks = [asyncio.create_task(self._writer_loop()), asyncio.create_task(self._watchdog())]
        try:
            self._register()
            await self._read_loop(reader)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            unsent = self._queue.qsize() + (self._pending_line is not None)
            self._close_transport()
            self.channels = {}
            if unsent and not self._stopping:
                self._info(f"{unsent} queued outgoing line{'s were' if unsent > 1 else ' was'} "
                           "not sent because the connection closed", error=True)
            self._conn_closed.set()

    async def _open_connection(self, ctx: ssl.SSLContext | None):
        """TCP (+TLS) connect that ``reconnect_now()`` and ``quit()`` can abandon."""
        s = self.settings
        if self._stopping:
            raise ConnectAborted
        connect = asyncio.ensure_future(asyncio.open_connection(
            s.host, s.port, ssl=ctx, server_hostname=s.host if ctx else None,
            limit=MAX_INCOMING_LINE,
        ))
        abort = asyncio.ensure_future(self._abort_connect.wait())
        try:
            done, _ = await asyncio.wait({connect, abort}, timeout=s.connect_timeout,
                                         return_when=asyncio.FIRST_COMPLETED)
        except BaseException:
            abort.cancel()
            _abandon(connect)
            raise
        abort.cancel()
        if connect in done:
            return connect.result()  # raises the connection error, if any
        _abandon(connect)
        if abort in done:
            raise ConnectAborted
        raise asyncio.TimeoutError

    def _reset_connection_state(self) -> None:
        s = self.settings
        self.nick = s.nick
        self.isupport = ISupport()
        self.channels = {}
        self.caps = set()
        self.lag = None
        self.away = False
        self.account = None
        self.user = self.host = None
        self._cap_available: dict[str, str] = {}
        self._cap_requested: set[str] = set()
        self._cap_negotiating = True
        self._closing = False  # _drop() was called: ignore anything still buffered
        self._pending_line: str | None = None  # dequeued by the writer, not yet sent
        self._sasl_state: str | None = None
        self._nick_candidates = iter(self._nick_fallbacks())
        self._was_registered = False
        self._joined_after_motd = False
        self._names_pending: dict[str, dict[str, Member]] = {}
        self._join_keys = {}
        self._queue = asyncio.Queue()
        try:
            loop_now = self._loop_time()
        except RuntimeError:  # constructed outside a running loop
            loop_now = 0.0
        else:
            self._bucket = TokenBucket(s.flood_burst, s.flood_interval)
        self._connected_at = self._last_rx = self._last_ping_sent = loop_now
        self._registered_at = 0.0
        self._ping_token: str | None = None
        self._ping_outstanding_since: float | None = None

    def _close_transport(self) -> None:
        if self._writer is not None:
            try:
                self._writer.transport.abort()
            except Exception:  # pragma: no cover - best effort
                pass
        self._writer = None
        self._reader = None

    def _drop(self, reason: str) -> None:
        """Tear the connection down now; ``run()`` decides what happens next."""
        if self._writer is None:
            return  # nothing to tear down (and no stale reason left for the next link)
        self._closing = True
        if self._disconnect_reason is None:
            self._disconnect_reason = reason
        self._writer.transport.abort()

    async def _read_loop(self, reader: asyncio.StreamReader) -> None:
        while not self._closing:
            try:
                data = await reader.readline()
            except ValueError:
                self._info("Dropped an over-long line from the server", error=True)
                continue
            if not data or self._closing:
                return  # EOF, or we hung up: lines still in the buffer are not acted on
            self._last_rx = self._loop_time()
            line = decode_line(data.rstrip(b"\r\n"))
            if not line.strip():
                continue
            if self.raw_log:
                self.raw_log("<<", redact_raw(line))
            try:
                msg = Message.parse(line)
            except ProtocolError:
                self._info(f"Ignoring malformed line from server: {line!r}", error=True)
                continue
            self._dispatch(msg)

    def _dispatch(self, msg: Message) -> None:
        self._msg_time = _message_time(msg)
        try:
            handler = self._handlers.get(msg.command)
            consumed = handler(msg) if handler else False
            if not consumed:
                self._emit(ev.ServerMessage(msg=msg))
        except Exception as exc:  # one bad message must not kill the connection
            log.exception("error handling %s", msg)
            self._info(f"Internal error while handling {msg.command}: {exc!r}", error=True)
        finally:
            self._msg_time = None

    async def _watchdog(self) -> None:
        s = self.settings
        step = max(0.02, min(5.0, s.ping_interval / 4, s.ping_timeout / 4))
        while True:
            await asyncio.sleep(step)
            now = self._loop_time()
            if self.state is not State.CONNECTED:
                if now - self._connected_at > s.registration_timeout:
                    self._drop(f"Registration timed out after {s.registration_timeout:.0f}s")
                    return
                continue
            if not self._joined_after_motd and now - self._registered_at > s.motd_wait:
                self._autojoin()
            outstanding = self._ping_outstanding_since
            if outstanding is None:
                if now - self._last_ping_sent >= s.ping_interval:
                    self._ping_token = f"irc4me-{int(now * 1000)}"
                    self._last_ping_sent = self._ping_outstanding_since = now
                    self._write(f"PING :{self._ping_token}")
            elif self._last_rx < outstanding and now - outstanding >= s.ping_timeout:
                self._drop(f"Ping timeout ({now - self._last_rx:.0f} seconds)")
                return
            elif self._last_rx >= outstanding and now - outstanding >= s.ping_timeout:
                self._ping_outstanding_since = None  # data flowed but no PONG; try again

    # ============================================================== sending
    def _write(self, line: str) -> None:
        if self._writer is None or self._writer.is_closing():
            raise NotConnected("not connected")
        if self.raw_log:
            self.raw_log(">>", redact_raw(line))
        self._writer.write(line.encode("utf-8") + b"\r\n")

    async def _writer_loop(self) -> None:
        while True:
            line = await self._queue.get()
            self._pending_line = line
            if self._bucket is not None:
                await self._bucket.acquire()
            if self._writer is None or self._writer.is_closing():
                return
            self._write(line)
            self._pending_line = None
            await self._writer.drain()

    def _enqueue(self, line: str) -> None:
        if self._writer is None or self._writer.is_closing():
            raise NotConnected("not connected")
        if self.state is State.CONNECTED:
            self._queue.put_nowait(line)  # flood-controlled
        else:
            self._write(line)  # registration traffic goes straight out

    def send(self, command: str, *params: str) -> None:
        """Send a command. Raises ProtocolError if a parameter is unsafe."""
        self._enqueue(Message(command, list(params)).serialize())

    def send_raw(self, line: str) -> None:
        """Send a line typed by the user (e.g. /quote). It must parse as IRC."""
        if any(ch in line for ch in "\r\n\0"):
            raise ProtocolError("raw line contains CR, LF or NUL")
        Message.parse(line)
        self._enqueue(line)

    def say(self, target: str, text: str, kind: str = "privmsg") -> list[str]:
        """Send a PRIVMSG/NOTICE/ACTION, split to fit. Returns the chunks sent."""
        if not self.registered:
            raise NotConnected("not connected")
        command = "NOTICE" if kind == "notice" else "PRIVMSG"
        extra = len("\x01ACTION \x01") if kind == "action" else 0
        budget = text_budget(command, target, self.nick, self.user, self.host, extra)
        chunks = split_message(text, budget)
        for chunk in chunks:
            payload = f"\x01ACTION {chunk}\x01" if kind == "action" else chunk
            self.send(command, target, payload)
        return chunks

    def ctcp(self, target: str, command: str, args: str = "") -> None:
        body = f"{command.upper()} {args}".strip()
        self.send("PRIVMSG", target, f"\x01{body}\x01")

    def join(self, channel: str, key: str | None = None) -> None:
        if key:
            self.send("JOIN", channel, key)
            # "JOIN #a,#b k1,k2": remember each key for its own channel.
            for name, k in zip(channel.split(","), key.split(",")):
                if k:
                    self._join_keys[self.fold(name)] = k
        else:
            self.send("JOIN", channel)

    def part(self, channel: str, reason: str | None = None) -> None:
        self.send("PART", channel, *([reason] if reason else []))
        self.forget_channel(channel)  # even if we turn out not to be in it

    def set_nick(self, nick: str) -> None:
        self.send("NICK", nick)

    def _join_many(self, channels: dict[str, str | None]) -> None:
        """JOIN many channels in as few lines as possible (keyed ones first)."""
        items = sorted(channels.items(), key=lambda kv: kv[1] is None)
        names: list[str] = []
        keys: list[str] = []

        def flush() -> None:
            if names:
                self.send("JOIN", ",".join(names), *([",".join(keys)] if keys else []))
                names.clear()
                keys.clear()

        for name, key in items:
            if len(",".join(names + [name])) + len(",".join(keys)) + len(key or "") > 400:
                flush()
            names.append(name)
            if key:
                keys.append(key)
                self._join_keys[self.fold(name)] = key
        flush()

    def _autojoin(self) -> None:
        if self._joined_after_motd or self.state is not State.CONNECTED:
            return
        self._joined_after_motd = True
        if self._wanted:
            self._join_many(dict(self._wanted))

    # ========================================================= registration
    def _register(self) -> None:
        s = self.settings
        self._write("CAP LS 302")
        if s.password:
            self._write(Message("PASS", [s.password]).serialize())
        self._write(Message("NICK", [self.nick]).serialize())
        self._write(Message("USER", [s.username, "0", "*", s.realname]).serialize())

    def _nick_fallbacks(self):
        s = self.settings
        yield from s.alt_nicks
        for i in range(1, 4):
            yield s.nick + "_" * i
        for _ in range(5):
            yield f"{s.nick[:6]}{random.randint(100, 999)}"

    def _cap_end(self) -> None:
        if self._cap_negotiating:
            self._cap_negotiating = False
            self._write("CAP END")

    @property
    def _sasl_wanted(self) -> bool:
        return bool(self.settings.sasl_mechanism)

    def _on_cap(self, msg: Message) -> bool:
        sub = msg.param(1).upper()
        args = msg.params[2:]
        caps = args[-1].split() if args else []
        if sub in ("LS", "NEW"):
            for token in caps:
                name, _, value = token.partition("=")
                self._cap_available[name] = value
            more = len(args) >= 2 and args[0] == "*"
            if sub == "LS" and not more and self._cap_negotiating:
                self._cap_ls_done()
        elif sub == "ACK":
            for token in caps:
                if token.startswith("-"):
                    self.caps.discard(token[1:])
                else:
                    self.caps.add(token)
            if "sasl" in caps and self._sasl_wanted and self._sasl_state is None:
                self._sasl_state = "started"
                self._write(f"AUTHENTICATE {self.settings.sasl_mechanism.upper()}")
            elif self._sasl_state not in ("started", "sent"):
                self._cap_end()
        elif sub == "NAK":
            if self._sasl_wanted and "sasl" in caps and self._sasl_state is None:
                if self._sasl_failed("the server refused the SASL capability"):
                    return True
                # CAP REQ is all-or-nothing: ask again for the other caps on their own.
                self._request_caps(self._cap_requested - {"sasl"})
            else:
                self._cap_end()
        elif sub == "DEL":
            for token in caps:
                self.caps.discard(token)
                self._cap_available.pop(token, None)
        return True

    def _cap_ls_done(self) -> None:
        want = {cap for cap in WANTED_CAPS if cap in self._cap_available}
        if self._sasl_wanted:
            mech = self.settings.sasl_mechanism.upper()
            offered = self._cap_available.get("sasl")
            problem = None
            if offered is None:
                problem = "the server does not support SASL"
            elif offered and mech not in offered.upper().split(","):
                problem = f"the server does not offer SASL {mech} (it offers {offered})"
            if problem is None:
                want.add("sasl")
            elif self._sasl_failed(problem):
                return  # fatal: we're disconnecting
        self._request_caps(want)  # optional SASL failing must not cost us the other caps

    def _request_caps(self, caps: set[str]) -> None:
        self._cap_requested = set(caps)
        if caps:
            self._write(f"CAP REQ :{' '.join(sorted(caps))}")
        else:
            self._cap_end()

    def _on_authenticate(self, msg: Message) -> bool:
        if msg.param(0) != "+" or self._sasl_state != "started":
            return True
        self._sasl_state = "sent"
        s = self.settings
        if s.sasl_mechanism.upper() == "EXTERNAL":
            payload = b""
        else:
            user = s.sasl_username or s.nick
            payload = f"{user}\0{user}\0{s.sasl_password or ''}".encode()
        encoded = base64.b64encode(payload).decode()
        if not encoded:
            self._write("AUTHENTICATE +")
            return True
        for i in range(0, len(encoded), 400):
            self._write(f"AUTHENTICATE {encoded[i:i + 400]}")
        if len(encoded) % 400 == 0:
            self._write("AUTHENTICATE +")
        return True

    def _on_sasl_success(self, msg: Message) -> bool:
        self._sasl_state = "done"
        self._emit(ev.SaslResult(success=True, text=msg.param(-1)))
        self._cap_end()
        return True

    def _on_sasl_already(self, msg: Message) -> bool:
        self._cap_end()
        return False

    def _on_sasl_fail(self, msg: Message) -> bool:
        if self._sasl_state in ("failed", "done"):
            return False
        if not self._sasl_failed(msg.param(-1)):
            self._cap_end()
        return True

    def _sasl_failed(self, text: str) -> bool:
        """Record a SASL failure. Returns True if it is fatal (we're disconnecting)."""
        self._sasl_state = "failed"
        self._emit(ev.SaslResult(success=False, text=text))
        if self.settings.sasl_required:
            # Don't fall back to an unauthenticated connection, and don't
            # retry in a loop with bad credentials (networks throttle that).
            self._fatal = f"SASL authentication failed: {text}"
            self._drop(self._fatal)
            return True
        self._info("Continuing without SASL (sasl.required = false)")
        return False

    def _on_loggedin(self, msg: Message) -> bool:
        self.account = msg.param(2) or None
        return False

    def _on_loggedout(self, msg: Message) -> bool:
        self.account = None
        return False

    def _on_nick_error(self, msg: Message) -> bool:
        if self._was_registered:
            return False  # a failed /nick: just show the server's error
        candidate = next(self._nick_candidates, None)
        if candidate is None:
            self._fatal = "No usable nickname (all alternatives were rejected)"
            self._drop(self._fatal)
            return True
        rejected = msg.param(1) if len(msg.params) > 2 else self.nick
        self._info(f"Nickname {rejected} is unavailable ({msg.param(-1)}); trying {candidate}")
        self.nick = candidate
        self._write(Message("NICK", [candidate]).serialize())
        return True

    def _on_welcome(self, msg: Message) -> bool:
        if self._sasl_wanted and self._sasl_state not in ("done", "failed"):
            # The server registered us without SASL ever completing: it ignored
            # or rejected CAP (old ircds answer 421), or skipped authentication.
            # Report it like any other SASL failure (fatal if required).
            self._sasl_failed("the server registered us without SASL "
                              "(it may not support CAP or SASL)")
        if self._sasl_wanted and self.settings.sasl_required and self._sasl_state != "done":
            # Being on the network unidentified is exactly what required = true
            # exists to prevent: we're disconnecting, so no Registered, no autojoin.
            return True
        self.nick = msg.param(0) or self.nick
        self._was_registered = True
        self._cap_negotiating = False
        self._registered_at = self._loop_time()
        self.state = State.CONNECTED
        self._emit(ev.Registered(nick=self.nick))
        return False  # also show the welcome text

    def _on_isupport(self, msg: Message) -> bool:
        self.isupport.update(msg.params[1:-1])
        return True

    def _on_motd_end(self, msg: Message) -> bool:
        self._autojoin()
        return False

    # ============================================================ keepalive
    def _on_ping(self, msg: Message) -> bool:
        self._write(Message("PONG", msg.params or [""]).serialize())
        return True

    def _on_pong(self, msg: Message) -> bool:
        if self._ping_token and msg.param(-1) == self._ping_token:
            self.lag = self._loop_time() - self._last_ping_sent
            self._ping_outstanding_since = None
        return True

    def _on_error(self, msg: Message) -> bool:
        self._disconnect_reason = msg.param(0) or "Server closed the connection"
        return True

    # ====================================================== channel state
    def _on_join(self, msg: Message) -> bool:
        if msg.source is None:
            return False
        channel = msg.param(0)
        folded = self.fold(channel)
        is_self = self.is_me(msg.nick)
        if is_self:
            if msg.source.user:
                self.user, self.host = msg.source.user, msg.source.host
            known = self._wanted_name(channel)
            key = self._join_keys.pop(folded, None) or (self._wanted[known] if known else None)
            self.channels[folded] = Channel(channel, key=key)
            self._want(channel, key)
        elif (ch := self.channels.get(folded)) is not None:
            ch.users[self.fold(msg.nick)] = Member(msg.nick)
        self._emit(ev.Join(source=msg.source, channel=channel, is_self=is_self))
        return True

    def _on_part(self, msg: Message) -> bool:
        if msg.source is None:
            return False
        channel = msg.param(0)
        is_self = self.is_me(msg.nick)
        if is_self:
            self.channels.pop(self.fold(channel), None)
            self._unwant(channel)
        elif (ch := self.get_channel(channel)) is not None:
            ch.users.pop(self.fold(msg.nick), None)
        self._emit(ev.Part(source=msg.source, channel=channel,
                           reason=msg.param(1) or None, is_self=is_self))
        return True

    def _on_kick(self, msg: Message) -> bool:
        channel, victim = msg.param(0), msg.param(1)
        is_self = self.is_me(victim)
        if is_self:
            self.channels.pop(self.fold(channel), None)
            self._unwant(channel)  # being kicked is not a reason to rejoin on reconnect
        elif (ch := self.get_channel(channel)) is not None:
            ch.users.pop(self.fold(victim), None)
        self._emit(ev.Kick(source=msg.source, channel=channel, nick=victim,
                           reason=msg.param(2) or None, is_self=is_self))
        return True

    def _on_quit(self, msg: Message) -> bool:
        if msg.source is None:
            return False
        folded = self.fold(msg.nick)
        shared = []
        for ch in self.channels.values():
            if ch.users.pop(folded, None) is not None:
                shared.append(ch.name)
        self._emit(ev.Quit(source=msg.source, reason=msg.param(0) or None, channels=shared))
        return True

    def _on_nick(self, msg: Message) -> bool:
        old, new = msg.nick, msg.param(0)
        if not old or not new:
            return False
        is_self = self.is_me(old)
        shared = []
        for ch in self.channels.values():
            member = ch.users.pop(self.fold(old), None)
            if member is not None:
                member.nick = new
                ch.users[self.fold(new)] = member
                shared.append(ch.name)
        if is_self:
            self.nick = new
        self._emit(ev.NickChange(old=old, new=new, channels=shared, is_self=is_self))
        return True

    def _on_mode(self, msg: Message) -> bool:
        target = msg.param(0)
        is_channel = self.is_channel(target)
        if is_channel and (ch := self.get_channel(target)) is not None:
            self._apply_channel_modes(ch, msg.param(1), msg.params[2:])
            if "k" in msg.param(1) and self._wanted_name(ch.name) is not None:
                self._want(ch.name, ch.key)  # rejoin with the channel's current key
        self._emit(ev.ModeChange(source=msg.source, target=target,
                                 modes=msg.params[1:], is_channel=is_channel))
        return True

    def _apply_channel_modes(self, ch: Channel, modestr: str, args: list[str]) -> None:
        isup = self.isupport
        list_modes, always_arg, set_arg, _ = isup.chanmodes
        adding = True
        argi = 0

        def next_arg() -> str | None:
            nonlocal argi
            if argi < len(args):
                argi += 1
                return args[argi - 1]
            return None

        for mode in modestr:
            if mode in "+-":
                adding = mode == "+"
            elif mode in isup.prefix_modes:
                nick = next_arg()
                member = ch.users.get(self.fold(nick)) if nick else None
                if member is not None:
                    modes = set(member.modes)
                    modes.add(mode) if adding else modes.discard(mode)
                    member.modes = "".join(sorted(modes, key=isup.mode_rank))
            elif mode in list_modes or mode in always_arg:
                arg = next_arg()
                if mode == "k":
                    ch.key = arg if adding else None
            elif mode in set_arg:
                if adding:
                    next_arg()

    def _on_topic(self, msg: Message) -> bool:
        channel, topic = msg.param(0), msg.param(1)
        if (ch := self.get_channel(channel)) is not None:
            ch.topic, ch.topic_setter = topic, msg.nick
        self._emit(ev.Topic(channel=channel, topic=topic, setter=msg.nick or None, changed=True))
        return True

    def _on_rpl_topic(self, msg: Message) -> bool:
        channel, topic = msg.param(1), msg.param(2)
        if (ch := self.get_channel(channel)) is not None:
            ch.topic = topic
        self._emit(ev.Topic(channel=channel, topic=topic))
        return True

    def _on_rpl_notopic(self, msg: Message) -> bool:
        if (ch := self.get_channel(msg.param(1))) is not None:
            ch.topic = ""
        return False

    def _on_rpl_topicwhotime(self, msg: Message) -> bool:
        if (ch := self.get_channel(msg.param(1))) is not None:
            ch.topic_setter = msg.param(2).split("!")[0]
        return False

    def _on_names(self, msg: Message) -> bool:
        ch = self.get_channel(msg.param(2))
        if ch is None:
            return False  # /names for a channel we're not in: just display it
        pending = self._names_pending.setdefault(self.fold(ch.name), {})
        symbols = self.isupport.prefix_symbols
        for entry in msg.param(3).split():
            modes = ""
            while entry and entry[0] in symbols:
                modes += self.isupport.mode_for_symbol(entry[0]) or ""
                entry = entry[1:]
            nick = entry.split("!")[0]
            if nick:
                pending[self.fold(nick)] = Member(nick, "".join(sorted(modes, key=self.isupport.mode_rank)))
        return True

    def _on_end_of_names(self, msg: Message) -> bool:
        ch = self.get_channel(msg.param(1))
        if ch is None:
            return False
        pending = self._names_pending.pop(self.fold(ch.name), None)
        if pending is not None:
            ch.users = pending
        self._emit(ev.MembersChanged(channel=ch.name))
        return True

    # ================================================================= chat
    def _on_privmsg(self, msg: Message) -> bool:
        return self._on_chat(msg, notice=False)

    def _on_notice(self, msg: Message) -> bool:
        return self._on_chat(msg, notice=True)

    def _on_chat(self, msg: Message, notice: bool) -> bool:
        status, target = self.isupport.split_statusmsg(msg.param(0))
        text = msg.param(1)
        source = msg.source
        is_self = source is not None and self.is_me(source.nick)
        private = not self.is_channel(target)
        if not is_self and self.ignore_check is not None and self.ignore_check(source):
            return True

        if text.startswith("\x01"):
            body = text[1:-1] if text.endswith("\x01") and len(text) > 1 else text[1:]
            command, _, args = body.partition(" ")
            command = command.upper()
            if command == "ACTION" and not notice:
                self._emit(ev.ChatMessage(source=source, target=target, text=args, kind="action",
                                          is_self=is_self, private=private, status_prefix=status))
            elif notice:
                self._emit(ev.CtcpReply(source=source, command=command, args=args))
            else:
                replied = False if is_self else self._reply_ctcp(source, command, args)
                self._emit(ev.CtcpRequest(source=source, target=target, command=command,
                                          args=args, replied=replied))
            return True

        self._emit(ev.ChatMessage(source=source, target=target, text=text,
                                  kind="notice" if notice else "privmsg",
                                  is_self=is_self, private=private, status_prefix=status))
        return True

    def _reply_ctcp(self, source: Source | None, command: str, args: str) -> bool:
        if source is None or source.is_server or not self.registered:
            return False
        now = self._loop_time()
        while self._ctcp_times and now - self._ctcp_times[0] > 10:
            self._ctcp_times.popleft()
        if len(self._ctcp_times) >= 3:  # CTCP flood: stay quiet
            return False
        replies = {
            "VERSION": self.settings.version_reply,
            "PING": args,
            "TIME": formatdate(localtime=True),
            "CLIENTINFO": " ".join(CTCP_SUPPORTED),
        }
        if command not in replies:
            return False
        self._ctcp_times.append(now)
        body = f"{command} {replies[command]}".strip()
        try:
            self.send("NOTICE", source.nick, f"\x01{body}\x01")
        except ProtocolError:
            return False
        return True

    def _on_invite(self, msg: Message) -> bool:
        if self.ignore_check is not None and self.ignore_check(msg.source):
            return True
        self._emit(ev.Invite(source=msg.source, channel=msg.param(1)))
        return True

    def _on_unaway(self, msg: Message) -> bool:
        self.away = False
        return False

    def _on_nowaway(self, msg: Message) -> bool:
        self.away = True
        return False

    def _on_hosthidden(self, msg: Message) -> bool:
        self.host = msg.param(1) or self.host
        return False


def _abandon(task: asyncio.Future) -> None:
    """Cancel a connection attempt we no longer want, closing it if it slipped through."""
    def close_if_connected(t: asyncio.Future) -> None:
        if not t.cancelled() and t.exception() is None:
            t.result()[1].transport.abort()

    if not task.done():
        task.cancel()
    task.add_done_callback(close_if_connected)


def _describe_error(exc: BaseException) -> str:
    if isinstance(exc, asyncio.TimeoutError):
        return "Connection timed out"
    if isinstance(exc, ConnectionRefusedError):
        return "Connection refused"
    text = str(exc) or exc.__class__.__name__
    return text
