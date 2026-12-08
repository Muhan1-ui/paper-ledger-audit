"""Atomic text writes that tolerate a briefly locked destination on Windows."""

import os
import time
from pathlib import Path
from uuid import uuid4


_RETRY_DELAYS = (0.2, 0.5, 1.0)


def _atomic_write_text(path, text):
    """Write text through a unique sibling temp file and an atomic replace."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{uuid4().hex[:8]}.tmp")
    try:
        temporary.write_text(text, encoding="utf-8")
        for delay in (0, *_RETRY_DELAYS):
            if delay:
                time.sleep(delay)
            try:
                os.replace(temporary, path)
                return
            except PermissionError:
                if delay == _RETRY_DELAYS[-1]:
                    raise
    finally:
        # Cleanup must never replace the write/replace exception above.
        try:
            if temporary.exists():
                temporary.unlink()
        except OSError:
            pass