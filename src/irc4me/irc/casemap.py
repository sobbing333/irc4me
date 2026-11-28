"""Case-insensitive comparison of nicks and channel names.

IRC predates Unicode. Its default ("rfc1459") casemapping treats ``[]\\~`` as
the uppercase forms of ``{}|^`` because of the Scandinavian character sets of
the time, so ``Foo[m]`` and ``foo{m}`` are the same nick. The server tells us
which mapping it uses in the ISUPPORT ``CASEMAPPING`` token.
"""

from __future__ import annotations

from collections.abc import Callable

_UPPER = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
_LOWER = "abcdefghijklmnopqrstuvwxyz"

_TABLES = {
    "ascii": str.maketrans(_UPPER, _LOWER),
    "rfc1459": str.maketrans(_UPPER + "[]\\~", _LOWER + "{}|^"),
    "strict-rfc1459": str.maketrans(_UPPER + "[]\\", _LOWER + "{}|"),
}


def get_casefolder(name: str | None) -> Callable[[str], str]:
    """Return a function that folds a string according to the named casemapping."""
    table = _TABLES.get((name or "rfc1459").lower())
    if table is None:
        # Unknown mappings (e.g. "rfc8265"/PRECIS on Unicode-aware servers):
        # Python's full Unicode casefold is the closest safe approximation.
        return str.casefold
    return lambda s: s.translate(table)
