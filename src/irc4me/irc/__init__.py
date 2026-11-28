"""Pure IRC protocol helpers: no I/O, no UI. Everything here is unit-testable."""

from .message import Message, ProtocolError, Source, decode_line

__all__ = ["Message", "ProtocolError", "Source", "decode_line"]
