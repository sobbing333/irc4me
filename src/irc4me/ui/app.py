"""The Textual application: layout, key bindings and the session bridge."""

from __future__ import annotations

from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.widgets import ContentSwitcher, OptionList, Static
from textual.widgets.option_list import Option

from ..buffers import Buffer, BufferKind, Line
from ..client import ClientSettings, State
from ..config import Config
from ..irc.formatting import strip
from ..session import Session, SessionListener, split_paste
from .render import LineRenderer, buffer_label, irc_text, member_label
from .widgets import ChatInput, MessageLog, PasteScreen, SideList


class _Bridge(SessionListener):
    """Forwards session callbacks to the app (keeps App's namespace clean)."""

    def __init__(self, app: Irc4meApp) -> None:
        self.app = app

    def buffer_added(self, buf: Buffer) -> None:
        self.app.add_log(buf)
        self.app.schedule("buffers", self.app.refresh_buffer_list)

    def buffer_removed(self, buf: Buffer) -> None:
        self.app.remove_log(buf)
        self.app.schedule("buffers", self.app.refresh_buffer_list)

    def buffer_changed(self, buf: Buffer) -> None:
        self.app.schedule("buffers", self.app.refresh_buffer_list)
        if buf is self.app.session.active:
            self.app.schedule("header", self.app.refresh_header)

    def buffer_cleared(self, buf: Buffer) -> None:
        if (log := self.app.logs.get(buf.id)) is not None:
            log.clear()

    def line_added(self, buf: Buffer, line: Line) -> None:
        if (log := self.app.logs.get(buf.id)) is not None:
            log.add(line)

    def members_changed(self, buf: Buffer) -> None:
        if buf is self.app.session.active:
            self.app.schedule("nicks", self.app.refresh_nicklist)
            self.app.schedule("header", self.app.refresh_header)

    def active_changed(self, buf: Buffer) -> None:
        self.app.show_buffer(buf)

    def status_changed(self) -> None:
        self.app.schedule("header", self.app.refresh_header)

    def highlighted(self, buf: Buffer, line: Line) -> None:
        self.app.on_highlight(buf, line)

    def exit_requested(self) -> None:
        self.app.call_later(self.app.action_quit)


class Irc4meApp(App):
    CSS_PATH = "irc4me.tcss"
    TITLE = "irc4me"
    ENABLE_COMMAND_PALETTE = False
    BINDINGS = [
        Binding("ctrl+q", "quit", "Quit", priority=True, show=False),
        Binding("ctrl+n,alt+right,alt+down", "switch(1)", show=False, priority=True),
        Binding("ctrl+p,alt+left,alt+up", "switch(-1)", show=False, priority=True),
        *[Binding(f"alt+{n}", f"goto({(n - 1) % 10})", show=False, priority=True) for n in range(10)],
        Binding("pageup", "scroll_page(-1)", show=False, priority=True),
        Binding("pagedown", "scroll_page(1)", show=False, priority=True),
        Binding("escape", "focus_input", show=False),
    ]

    def __init__(self, config: Config, settings: ClientSettings | None = None) -> None:
        super().__init__()
        self.config = config
        self.session = Session(config, _Bridge(self), settings)
        self.renderer = LineRenderer(self.session.client.fold, config.ui.timestamp_format,
                                     config.ui.nick_column_width)
        self.logs: dict[int, MessageLog] = {}
        self._scheduled: set[str] = set()
        # Widgets of the main screen, looked up once in on_mount. App.query_one
        # searches the *active* screen, which is the paste dialog while it's
        # open, so session activity during the dialog must not depend on it.
        self._buffer_list: OptionList | None = None
        self._nick_list: OptionList | None = None
        self._topic: Static | None = None
        self._status: Static | None = None
        self._switcher: ContentSwitcher | None = None
        self._input: ChatInput | None = None
        try:
            self.theme = config.ui.theme
        except Exception:
            self.session.error(self.session.server_buffer, f"Unknown theme {config.ui.theme!r}")

    # ---------------------------------------------------------------- layout
    def compose(self) -> ComposeResult:
        with Horizontal(id="main"):
            yield SideList(id="buffers")
            with Vertical(id="center"):
                yield Static(id="topic", markup=False)
                yield ContentSwitcher(id="logs")
            yield SideList(id="nicks")
        yield Static(id="status", markup=False)
        yield ChatInput(self.session, self.confirm_paste, id="input")

    def on_mount(self) -> None:
        self._buffer_list = self.query_one("#buffers", OptionList)
        self._nick_list = self.query_one("#nicks", OptionList)
        self._topic = self.query_one("#topic", Static)
        self._status = self.query_one("#status", Static)
        self._switcher = self.query_one("#logs", ContentSwitcher)
        self._input = self.query_one(ChatInput)
        for buf in self.session.buffer_list:
            self.add_log(buf)
        self.show_buffer(self.session.active)
        self._input.focus()
        self.session.start()
        self.set_interval(1.0, self.refresh_header)

    # ------------------------------------------------------ change batching
    def schedule(self, name: str, callback) -> None:
        """Run ``callback`` once after the next refresh, however often it's requested.

        A netsplit can deliver hundreds of QUITs in a burst; this collapses
        them into one nick-list rebuild instead of hundreds.
        """
        if name in self._scheduled:
            return
        self._scheduled.add(name)

        def run() -> None:
            self._scheduled.discard(name)
            callback()

        self.call_after_refresh(run)

    # ----------------------------------------------------------------- logs
    def add_log(self, buf: Buffer) -> None:
        if buf.id in self.logs or self._switcher is None:
            return  # (not mounted yet: on_mount creates logs for existing buffers)
        log = MessageLog(buf, self.renderer, id=f"log-{buf.id}")
        log.display = False  # the switcher shows it when it becomes current
        self.logs[buf.id] = log
        self._switcher.mount(log)

    def remove_log(self, buf: Buffer) -> None:
        log = self.logs.pop(buf.id, None)
        if log is not None:
            log.remove()

    def show_buffer(self, buf: Buffer) -> None:
        if buf.id not in self.logs:
            self.add_log(buf)
        switcher = self._switcher
        if switcher is None:
            return
        try:
            switcher.current = f"log-{buf.id}"
        except Exception:
            self.call_after_refresh(lambda: setattr(switcher, "current", f"log-{buf.id}"))
        self.refresh_buffer_list()
        self.refresh_nicklist()
        self.refresh_header()

    @property
    def active_log(self) -> MessageLog | None:
        return self.logs.get(self.session.active.id)

    # ---------------------------------------------------------- side lists
    def refresh_buffer_list(self) -> None:
        widget = self._buffer_list
        if widget is None:
            return
        bufs = self.session.buffer_list
        widget.clear_options()
        widget.add_options(Option(buffer_label(i, b), id=f"b{b.id}") for i, b in enumerate(bufs))
        if self.session.active in bufs:
            widget.highlighted = bufs.index(self.session.active)

    def refresh_nicklist(self) -> None:
        widget = self._nick_list
        if widget is None:
            return
        buf = self.session.active
        widget.display = buf.kind is BufferKind.CHANNEL
        if not widget.display:
            return
        fold = self.session.client.fold
        widget.clear_options()
        widget.add_options(Option(member_label(prefix, nick, fold), id=f"n{nick}")
                           for prefix, nick in self.session.members(buf))

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        option_id = event.option.id or ""
        if event.option_list.id == "buffers":
            for buf in self.session.buffer_list:
                if option_id == f"b{buf.id}":
                    self.session.switch_to(buf)
        elif event.option_list.id == "nicks" and self._input is not None:
            self._input.insert_nick(option_id[1:])
        self.action_focus_input()

    # --------------------------------------------------------- topic/status
    def refresh_header(self) -> None:
        if self._topic is None or self._status is None:
            return
        session, client = self.session, self.session.client
        buf = session.active
        name = strip(buf.name)  # names come from the server: no control characters
        if buf.kind is BufferKind.CHANNEL:
            topic = Text(name + "  ", style="bold")
            topic.append_text(irc_text(buf.topic.replace("\n", " ")) if buf.topic else Text("(no topic)", style="dim"))
        elif buf.kind is BufferKind.QUERY:
            topic = Text(f"Private conversation with {name}", style="bold")
        else:
            net = strip(client.isupport.network or "") or self.config.server.host
            topic = Text(f"{net} — {self.config.server.host}:{self.config.server.port}", style="bold")
        topic.no_wrap, topic.overflow = True, "ellipsis"
        self._topic.update(topic)

        status = Text(no_wrap=True, overflow="ellipsis")
        state_style = {State.CONNECTED: "green", State.DISCONNECTED: "bold red"}.get(client.state, "yellow")
        status.append("● ", style=state_style)
        status.append(client.state.value if client.state is not State.CONNECTED else "online", style=state_style)
        status.append("  ")
        status.append(strip(client.nick), style="bold")
        if client.away:
            status.append(" (away)", style="yellow")
        if client.account:
            status.append(f" [{strip(client.account)}]", style="dim")
        status.append(f"  {session.buffer_list.index(buf) + 1}:{name}")
        if buf.kind is BufferKind.CHANNEL:
            if buf.joined:
                status.append(f" ({len(session.members(buf))} users)", style="dim")
            else:
                status.append(" (not joined)", style="red")
        if client.lag is not None and client.registered:
            status.append(f"  lag {client.lag:.2f}s", style="red" if client.lag > 5 else "dim")
        active = [str(i + 1) for i, b in enumerate(session.buffer_list) if b.activity and b is not buf]
        if active:
            status.append("  act: " + ",".join(active), style="magenta")
        if (log := self.active_log) is not None and log.scrolled_back:
            status.append("  -- more below (PgDn) --", style="reverse")
        self._status.update(status)

    # --------------------------------------------------------------- events
    def on_highlight(self, buf: Buffer, line: Line) -> None:
        if self.config.ui.bell_on_highlight:
            self.bell()
        if self.config.ui.notify_highlights and buf is not self.session.active:
            who = f"<{line.nick}> " if line.nick else ""
            self.notify(f"{who}{strip(line.text)[:200]}", title=strip(buf.name), timeout=6, markup=False)

    def confirm_paste(self, text: str) -> None:
        buf = self.session.active
        lines = split_paste(text)  # the same split handle_input will use
        if len(lines) <= 1:
            if self._input is not None:
                self._input.value = lines[0] if lines else ""
            return
        if buf.kind is BufferKind.SERVER:
            self.session.error(buf, "Can't paste multiple lines into the server buffer.")
            return

        def done(send: bool | None) -> None:
            if send:
                if self._input is not None:
                    self._input.value = ""
                self.session.handle_input("\n".join(lines), buf)
            self.action_focus_input()

        self.push_screen(PasteScreen(lines, buf.name), done)

    # -------------------------------------------------------------- actions
    def action_switch(self, step: int) -> None:
        self.session.switch_relative(step)

    def action_goto(self, index: int) -> None:
        self.session.switch_index(index)

    def action_scroll_page(self, direction: int) -> None:
        if (log := self.active_log) is not None:
            (log.scroll_page_down if direction > 0 else log.scroll_page_up)(animate=False)
            self.refresh_header()

    def action_focus_input(self) -> None:
        if self._input is not None:
            self._input.focus()

    async def action_quit(self) -> None:
        if self._status is not None:
            self._status.update(Text("Disconnecting…", style="yellow"))
        await self.session.shutdown(self.session.quit_reason)
        self.exit()
