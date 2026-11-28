"""Loading ``config.toml`` into typed settings.

Secrets (the server password and the SASL password) can come from three
places, checked in this order: ``*_command`` (run a password manager),
``*_env`` (an environment variable) or a literal ``password``. A literal
password in a file other users can read triggers a warning.
"""

from __future__ import annotations

import os
import re
import shlex
import stat
import subprocess
import sys
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any

import platformdirs

from .client import ClientSettings

APP_NAME = "irc4me"

_NOT_IN_WORD = re.compile(r"[\s\x00-\x1f\x7f]")  # nicks, usernames, channel names, keys
_NOT_IN_LINE = re.compile(r"[\r\n\0]")  # anything sent on the wire


class ConfigError(Exception):
    pass


def _check_word(name: str, value: str) -> None:
    if not value:
        raise ConfigError(f"{name} cannot be empty")
    if _NOT_IN_WORD.search(value):
        raise ConfigError(f"{name} cannot contain spaces or control characters: {value!r}")


def _check_line(name: str, value: str | None) -> None:
    if value and _NOT_IN_LINE.search(value):
        raise ConfigError(f"{name} cannot contain line breaks or NUL characters")


@dataclass
class ServerConfig:
    host: str = ""
    port: int = 6697
    tls: bool = True
    tls_verify: bool = True
    tls_certfile: str = ""
    tls_keyfile: str = ""
    name: str = ""  # label for the server buffer and the log directory
    password: str = ""
    password_env: str = ""
    password_command: str = ""


@dataclass
class IdentityConfig:
    nick: str = ""
    alt_nicks: list[str] = field(default_factory=list)
    username: str = ""
    realname: str = "irc4me user"


@dataclass
class SaslConfig:
    mechanism: str = "none"  # "plain", "external" or "none"
    username: str = ""
    password: str = ""
    password_env: str = ""
    password_command: str = ""
    required: bool = True


@dataclass
class ChannelsConfig:
    autojoin: list[str] = field(default_factory=list)  # "#chan" or "#chan key"


@dataclass
class UIConfig:
    theme: str = "textual-dark"
    timestamp_format: str = "%H:%M"
    nick_column_width: int = 12
    show_join_part: bool = True
    highlight_words: list[str] = field(default_factory=list)
    bell_on_highlight: bool = True
    notify_highlights: bool = True
    mouse: bool = True
    scrollback: int = 2000
    ignore: list[str] = field(default_factory=list)


@dataclass
class LoggingConfig:
    enabled: bool = True
    directory: str = ""
    raw_log: str = ""  # protocol debug log; credentials are redacted


@dataclass
class AdvancedConfig:
    quit_message: str = "irc4me"
    reconnect: bool = True
    reconnect_max_delay: float = 300.0
    flood_burst: int = 5
    flood_interval: float = 2.0
    ping_interval: float = 90.0
    ping_timeout: float = 120.0


@dataclass
class Config:
    server: ServerConfig = field(default_factory=ServerConfig)
    identity: IdentityConfig = field(default_factory=IdentityConfig)
    sasl: SaslConfig = field(default_factory=SaslConfig)
    channels: ChannelsConfig = field(default_factory=ChannelsConfig)
    ui: UIConfig = field(default_factory=UIConfig)
    logging: LoggingConfig = field(default_factory=LoggingConfig)
    advanced: AdvancedConfig = field(default_factory=AdvancedConfig)
    path: Path | None = None
    warnings: list[str] = field(default_factory=list)

    # ------------------------------------------------------------ derived
    @property
    def network_name(self) -> str:
        return self.server.name or self.server.host

    @property
    def log_directory(self) -> Path:
        if self.logging.directory:
            return Path(self.logging.directory).expanduser()
        return platformdirs.user_data_path(APP_NAME) / "logs"

    def autojoin_pairs(self) -> list[tuple[str, str | None]]:
        pairs = []
        for entry in self.channels.autojoin:
            name, _, key = entry.strip().partition(" ")
            if name:
                pairs.append((name, key.strip() or None))
        return pairs

    def validate(self) -> None:
        if not self.server.host:
            raise ConfigError("server.host is required (set it in the config or pass --server)")
        if not self.identity.nick:
            raise ConfigError("identity.nick is required (set it in the config or pass --nick)")
        # Anything here that can't be sent as one IRC parameter would only fail
        # later, inside the connection, so catch it now with the key's name.
        _check_word("identity.nick", self.identity.nick)
        if self.identity.username:
            _check_word("identity.username", self.identity.username)
        for i, alt in enumerate(self.identity.alt_nicks):
            _check_word(f"identity.alt_nicks[{i}]", alt)
        for entry in self.channels.autojoin:
            name, _, key = entry.strip().partition(" ")
            _check_word(f"channels.autojoin entry {entry!r}", name)
            if key.strip():
                _check_word(f"the key in channels.autojoin entry {entry!r}", key.strip())
        for name, value in (("identity.realname", self.identity.realname),
                            ("advanced.quit_message", self.advanced.quit_message),
                            ("server.password", self.server.password),
                            ("sasl.username", self.sasl.username),
                            ("sasl.password", self.sasl.password)):
            _check_line(name, value)
        if not 0 < self.server.port < 65536:
            raise ConfigError(f"server.port {self.server.port} is out of range")
        adv = self.advanced
        for name, value, ok, need in (
            ("advanced.ping_interval", adv.ping_interval, adv.ping_interval > 0, "greater than 0"),
            ("advanced.ping_timeout", adv.ping_timeout, adv.ping_timeout > 0, "greater than 0"),
            ("advanced.reconnect_max_delay", adv.reconnect_max_delay, adv.reconnect_max_delay > 0,
             "greater than 0"),
            ("advanced.flood_interval", adv.flood_interval, adv.flood_interval >= 0, "0 or more"),
            ("advanced.flood_burst", adv.flood_burst, adv.flood_burst >= 1, "at least 1"),
            ("ui.scrollback", self.ui.scrollback, self.ui.scrollback >= 1, "at least 1"),
        ):
            if not ok:
                raise ConfigError(f"{name} must be {need} (it is {value})")
        mech = self.sasl.mechanism.lower()
        if mech not in ("none", "plain", "external"):
            raise ConfigError("sasl.mechanism must be 'plain', 'external' or 'none'")
        if mech == "external" and not self.server.tls_certfile:
            raise ConfigError("sasl.mechanism = 'external' needs server.tls_certfile")
        for name, value in (("server.tls_certfile", self.server.tls_certfile),
                            ("server.tls_keyfile", self.server.tls_keyfile)):
            if value and not Path(value).expanduser().is_file():
                raise ConfigError(f"{name}: no such file: {value}")
        if not self.server.tls and mech == "plain":
            self.warnings.append("SASL PLAIN over an unencrypted connection sends your "
                                 "password in the clear. Set server.tls = true.")
        if not self.server.tls_verify:
            self.warnings.append("TLS certificate verification is disabled (server.tls_verify = false).")

    def client_settings(self) -> ClientSettings:
        """Resolve secrets and build the settings the IRC client runs with."""
        s, ident, sasl, adv = self.server, self.identity, self.sasl, self.advanced
        mech = sasl.mechanism.lower()
        sasl_password = None
        if mech == "plain":
            sasl_password = resolve_secret("sasl", sasl.password, sasl.password_env, sasl.password_command)
            if not sasl_password:
                raise ConfigError("sasl.mechanism is 'plain' but no password was found "
                                  "(set sasl.password_env, sasl.password_command or sasl.password)")
            _check_line("the SASL password", sasl_password)
        server_password = resolve_secret("server", s.password, s.password_env, s.password_command)
        _check_line("the server password", server_password)
        return ClientSettings(
            host=s.host, port=s.port, tls=s.tls, tls_verify=s.tls_verify,
            tls_certfile=_expand(s.tls_certfile), tls_keyfile=_expand(s.tls_keyfile),
            password=server_password,
            nick=ident.nick, alt_nicks=list(ident.alt_nicks),
            username=ident.username or ident.nick, realname=ident.realname,
            sasl_mechanism=None if mech == "none" else mech.upper(),
            sasl_username=sasl.username or ident.nick, sasl_password=sasl_password,
            sasl_required=sasl.required, autojoin=self.autojoin_pairs(),
            reconnect=adv.reconnect, reconnect_max_delay=adv.reconnect_max_delay,
            flood_burst=adv.flood_burst, flood_interval=adv.flood_interval,
            ping_interval=adv.ping_interval, ping_timeout=adv.ping_timeout,
            quit_message=adv.quit_message,
        )


def _expand(path: str) -> str | None:
    return str(Path(path).expanduser()) if path else None


def resolve_secret(section: str, literal: str, env: str, command: str) -> str | None:
    if command:
        try:
            result = subprocess.run(shlex.split(command), capture_output=True, text=True,
                                    timeout=30, check=True)
        except FileNotFoundError as exc:
            raise ConfigError(f"{section}.password_command: {exc.filename} not found") from exc
        except subprocess.CalledProcessError as exc:
            raise ConfigError(f"{section}.password_command failed (exit {exc.returncode}): "
                              f"{exc.stderr.strip()}") from exc
        except subprocess.TimeoutExpired as exc:
            raise ConfigError(f"{section}.password_command timed out") from exc
        lines = result.stdout.splitlines()
        return lines[0].strip() if lines else None
    if env:
        value = os.environ.get(env)
        if value is None:
            raise ConfigError(f"{section}.password_env: environment variable {env} is not set")
        return value
    return literal or None


def default_config_path() -> Path:
    return platformdirs.user_config_path(APP_NAME) / "config.toml"


_SECTIONS = {f.name: f.type for f in fields(Config) if f.name not in ("path", "warnings")}


def load_config(path: Path) -> Config:
    try:
        with path.open("rb") as fh:
            data = tomllib.load(fh)
    except FileNotFoundError as exc:
        raise ConfigError(f"config file not found: {path}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path}: {exc}") from exc
    config = config_from_dict(data)
    config.path = path
    _check_permissions(path, data, config.warnings)
    return config


def config_from_dict(data: dict[str, Any]) -> Config:
    config = Config()
    for section, values in data.items():
        if section not in _SECTIONS:
            config.warnings.append(f"unknown config section [{section}]")
            continue
        if not isinstance(values, dict):
            raise ConfigError(f"[{section}] must be a table")
        target = getattr(config, section)
        known = {f.name: f for f in fields(target)}
        for key, value in values.items():
            if key not in known:
                config.warnings.append(f"unknown setting {section}.{key}")
                continue
            setattr(target, key, _coerce(f"{section}.{key}", getattr(target, key), value))
    return config


def _coerce(name: str, default: Any, value: Any) -> Any:
    if isinstance(default, bool):
        if not isinstance(value, bool):
            raise ConfigError(f"{name} must be true or false")
    elif isinstance(default, int):
        if isinstance(value, bool) or not isinstance(value, int):
            raise ConfigError(f"{name} must be a whole number")
    elif isinstance(default, float):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ConfigError(f"{name} must be a number")
        value = float(value)
    elif isinstance(default, str):
        if not isinstance(value, str):
            raise ConfigError(f"{name} must be a string")
    elif isinstance(default, list):
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise ConfigError(f"{name} must be a list of strings")
    return value


def _check_permissions(path: Path, data: dict[str, Any], warnings: list[str]) -> None:
    has_literal = any(isinstance(data.get(s), dict) and data[s].get("password")
                      for s in ("server", "sasl"))
    if not has_literal or sys.platform == "win32":
        return
    mode = path.stat().st_mode
    if mode & (stat.S_IRWXG | stat.S_IRWXO):
        warnings.append(f"{path} contains a password and is readable by other users. "
                        f"Run: chmod 600 {shlex.quote(str(path))}")


def example_config() -> str:
    return (Path(__file__).parent / "config.example.toml").read_text(encoding="utf-8")


def write_example_config(path: Path) -> None:
    if path.exists():
        raise ConfigError(f"{path} already exists; not overwriting it")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(example_config())
