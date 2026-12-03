"""Crash-safe JSON publication for request receipts and editing state."""

import json
import os
import time
import uuid
from pathlib import Path


def _io_path(path):
    """Use Windows extended paths for filesystem IO, without changing JSON values."""
    path = Path(path)
    if os.name != "nt":
        return path
    absolute = os.path.abspath(path)
    if absolute.startswith("\\\\?\\"):
        return Path(absolute)
    if absolute.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + absolute[2:])
    return Path("\\\\?\\" + absolute)


def write_json(path, value):
    path = _io_path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    # Extend the directory too: a short target can still have a >260-character temp.
    temporary = path.with_name(uuid.uuid4().hex + ".tmp")
    serialized = False
    try:
        with temporary.open("w", encoding="utf-8") as handle:
            json.dump(value, handle, ensure_ascii=False, indent=2, allow_nan=False)
            handle.flush()
            os.fsync(handle.fileno())
        serialized = True
        # Windows readers/antivirus can briefly prevent replacing an otherwise
        # valid ledger. Retry only the filesystem rename, never the paid request.
        for attempt in range(6):
            try:
                os.replace(temporary, path)
                break
            except OSError as error:
                if getattr(error, "winerror", None) not in {5, 32, 33} or attempt == 5:
                    raise
                time.sleep(0.02 * (2**attempt))
    finally:
        # Keep a fully written file if replace ultimately fails, so its exact
        # bytes and the original error remain available for recovery.
        if not serialized and temporary.exists():
            temporary.unlink()
