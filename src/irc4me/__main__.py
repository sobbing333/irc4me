"""Command-line entry point: ``irc4me`` or ``python -m irc4me``."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import __version__
from .config import (Config, ConfigError, SaslConfig, ServerConfig, default_config_path,
                     load_config, write_example_config)


def parse_hostport(value: str) -> tuple[str, int | None]:
    """``host``, ``host:port``, ``[::1]:6697`` or a bare IPv6 address."""
    port: str | None = None
    if value.startswith("["):
        host, _, rest = value[1:].partition("]")
        port = rest[1:] if rest.startswith(":") else None
    elif value.count(":") == 1:
        host, port = value.split(":")
    else:
        host = value
    if not host:
        raise ConfigError(f"--server: missing host in {value!r}")
    if port is None:
        return host, None
    if not port.isdigit() or not 0 < int(port) < 65536:
        raise ConfigError(f"--server: invalid port {port!r}")
    return host, int(port)


def _host_key(host: str) -> str:
    return host.lower().rstrip(".")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="irc4me", description="A terminal IRC client.")
    p.add_argument("-c", "--config", type=Path, help=f"config file (default: {default_config_path()})")
    p.add_argument("--server", metavar="HOST[:PORT]",
                   help="connect to this server instead (for a different host, nothing from the "
                        "config's [server] and [sasl] sections or autojoin list is used: default "
                        "TLS settings, no credentials)")
    p.add_argument("--nick", help="nickname to use")
    p.add_argument("--join", metavar="#A,#B", help="channels to join on connect")
    p.add_argument("--no-tls", action="store_true", help="connect without TLS (port 6667 by default)")
    p.add_argument("--insecure", action="store_true", help="don't verify the server's TLS certificate")
    p.add_argument("--init-config", action="store_true", help="write an example config file and exit")
    p.add_argument("--check-config", action="store_true", help="validate the config and exit")
    p.add_argument("--version", action="version", version=f"irc4me {__version__}")
    return p


def load(args: argparse.Namespace) -> Config:
    path = (args.config or default_config_path()).expanduser()
    if path.exists():
        config = load_config(path)
    elif args.server:
        config = Config()
    else:
        raise ConfigError(
            f"No config file at {path}.\n"
            f"Create one with:  irc4me --init-config\n"
            f"Or connect directly:  irc4me --server irc.libera.chat --nick yournick"
        )

    if args.server:
        host, port = parse_hostport(args.server)
        if _host_key(host) != _host_key(config.server.host):
            # The [server] section describes the configured network. Another
            # host gets none of it: no credentials (never send them elsewhere)
            # and none of its transport settings either, so a config made for
            # a plaintext local bouncer can't downgrade a public network to
            # plaintext or to unverified TLS. --no-tls / --insecure still apply.
            config.server = ServerConfig(host=host)
            config.sasl = SaslConfig()
            config.channels.autojoin = []
        config.server.host = host
        config.server.name = ""
        if port:
            config.server.port = port
        elif args.no_tls:
            config.server.port = 6667
    if args.no_tls:
        config.server.tls = False
        if not args.server and config.server.port == 6697:
            config.server.port = 6667
    if args.insecure:
        config.server.tls_verify = False
    if args.nick and args.nick != config.identity.nick:
        config.identity.nick = args.nick
        config.identity.alt_nicks = []  # the configured fallbacks belong to the other nick
    if args.join:
        config.channels.autojoin = [c.strip() for c in args.join.split(",") if c.strip()]
    config.validate()
    return config


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.init_config:
        path = (args.config or default_config_path()).expanduser()
        try:
            write_example_config(path)
        except ConfigError as exc:
            print(f"irc4me: {exc}", file=sys.stderr)
            return 1
        print(f"Wrote {path}\nEdit the [server], [identity] and [sasl] sections, then run: irc4me")
        return 0
    try:
        config = load(args)
        settings = config.client_settings()
    except ConfigError as exc:
        print(f"irc4me: {exc}", file=sys.stderr)
        return 2

    if args.check_config:
        print(f"Config OK ({config.path or 'command line only'})")
        print(f"  server   {settings.host}:{settings.port} {'TLS' if settings.tls else 'plaintext'}"
              f"{'' if settings.tls_verify else ' (certificate NOT verified)'}")
        print(f"  nick     {settings.nick}  (fallbacks: {', '.join(settings.alt_nicks) or 'automatic'})")
        print(f"  sasl     {settings.sasl_mechanism or 'none'}"
              + (f" as {settings.sasl_username}" if settings.sasl_mechanism else ""))
        print(f"  autojoin {', '.join(c for c, _ in settings.autojoin) or '(none)'}")
        print(f"  logs     {config.log_directory if config.logging.enabled else 'disabled'}")
        for warning in config.warnings:
            print(f"  warning: {warning}")
        return 0

    from .ui.app import Irc4meApp  # imported late so --help and --check-config stay fast

    Irc4meApp(config, settings).run(mouse=config.ui.mouse)
    return 0


if __name__ == "__main__":
    sys.exit(main())
