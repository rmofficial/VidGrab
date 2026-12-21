"""Shared pytest configuration.

Keep the module-level default app from touching the real backend/data folder
while tests run.
"""

from __future__ import annotations

import os
import tempfile

os.environ.setdefault("VIDGRAB_DATA_DIR", tempfile.mkdtemp(prefix="vidgrab-test-default-"))
