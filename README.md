# irc4me

A terminal IRC client with TLS, SASL login, mIRC colours, highlights, tab
completion, daily logs, and auto-reconnect that puts you back in your channels.

![screenshot](docs/screenshot.png)

## Install

Needs Python 3.11 or newer.

```sh
python -m venv .venv && source .venv/bin/activate
pip install -e .
```

## Run

```sh
irc4me --init-config          # creates ~/.config/irc4me/config.toml
$EDITOR ~/.config/irc4me/config.toml
irc4me
```

Or skip the config: `irc4me --server irc.libera.chat --nick yournick --join '#python'`

`irc4me --check-config` checks your config. Every setting is explained in
[config.example.toml](src/irc4me/config.example.toml).

To log in to your account (SASL), add:

```toml
[sasl]
mechanism = "plain"
username = "youraccount"
password_command = "pass show irc/libera"   # or: password_env = "IRC4ME_SASL_PASSWORD"
```

If the login fails, irc4me disconnects instead of joining without it. Set
`required = false` to allow that.

## Use

| Key | Action |
|---|---|
| `Tab` | Complete a nick, `/command` or `#channel` |
| `↑` / `↓` | Message history |
| `Ctrl+N` / `Ctrl+P` | Next / previous buffer (`Alt+1` … `Alt+0` jumps) |
| `PgUp` / `PgDn` | Scroll |
| `Ctrl+Q` | Quit |

`/help` lists the commands (`/join`, `/msg`, `/me`, `/part`, …). Anything else
goes to the server as typed, so `/motd` and `/ns info` work. Start a line with
`//` to send text that begins with `/`.

You can click buffers and nicks. Set `ui.mouse = false` to get your terminal's
own text selection back.

## Logs

One file per channel or nick per day, under `~/.local/share/irc4me/logs/`
(the platform's data folder on macOS and Windows). Only you can read them,
and passwords you send to services are redacted.

## Development

```sh
pip install -e ".[dev]"
pytest                        # about 145 tests, about 10 s, no network needed
```

See [DESIGN.md](DESIGN.md) for the architecture and design decisions.
