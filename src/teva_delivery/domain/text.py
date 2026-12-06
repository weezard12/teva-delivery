"""Text from a provider, made safe to store.

PostgreSQL refuses a text that holds a NUL character, and no database stores half of an
emoji (a lone UTF-16 surrogate, which JSON can carry and Python keeps). One such character in
one order would keep that order out of the warehouse at every import, and keep every import
from finishing. They are dropped or replaced before anything is saved; the rest of the text,
Hebrew and emoji included, is kept as it is.
"""

import re

# C0 control characters other than tab, line feed and carriage return, and DEL.
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_SURROGATE = re.compile(r"[\ud800-\udfff]")


def storable(text: str) -> str:
    """``text`` without control characters, with a broken emoji shown as "�"."""
    return _SURROGATE.sub("�", _CONTROL.sub("", text))
