"""Small shared helpers."""
from __future__ import annotations

import sys


def print0(*args, **kw) -> None:
    """print, flushed: the steps run as subprocesses whose output is read line by line."""
    f = kw.pop("file", sys.stdout)
    print(*args, **kw, file=f, flush=True)
