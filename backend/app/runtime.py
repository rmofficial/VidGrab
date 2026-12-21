"""Small hooks shared between the API package and the Android launcher.

The embedded launcher registers a lazy FFmpeg preparation callback here. Normal
standalone/backend tests never register one, so ``ensure_ffmpeg_ready()`` is a
no-op. Keeping this in its own tiny module avoids importing the Android
``vidgrab_server`` module from the reusable backend package.
"""

from __future__ import annotations

import threading
from collections.abc import Callable

_lock = threading.Lock()
_waiter: Callable[[], None] | None = None
_ready = False


def register_ffmpeg_waiter(waiter: Callable[[], None] | None) -> None:
    global _waiter, _ready
    with _lock:
        _waiter = waiter
        _ready = False


def reset_ffmpeg_waiter() -> None:
    """Test helper: clear the registered callback and readiness cache."""
    register_ffmpeg_waiter(None)


def ensure_ffmpeg_ready() -> None:
    """Block until bundled FFmpeg has been extracted/validated (if needed)."""
    global _ready
    with _lock:
        if _ready:
            return
        waiter = _waiter
    if waiter is None:
        with _lock:
            _ready = True
        return
    # Run without holding the lock so concurrent callers can wait on the
    # launcher's own extraction thread and then succeed together.
    waiter()
    with _lock:
        _ready = True
