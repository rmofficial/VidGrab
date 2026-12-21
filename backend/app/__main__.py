"""Run the VidGrab API with `python -m app`."""

from __future__ import annotations

import os

import uvicorn


def _env_int(name: str, default: int, minimum: int = 0) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return max(minimum, int(raw))
    except ValueError:
        return default


def main() -> None:
    host = os.getenv("VIDGRAB_HOST", "0.0.0.0")
    port = int(os.getenv("VIDGRAB_PORT", os.getenv("PORT", "8000")))
    # Single process keeps the in-memory job store coherent. Tune the server
    # for long-lived loopback/LAN clients: no access-log I/O, a generous
    # keep-alive window, a larger accept backlog and bounded concurrency so a
    # phone is not overwhelmed by bursts. Override any value via env.
    access_log = os.getenv("VIDGRAB_ACCESS_LOG", "").strip().lower() in {"1", "true", "yes", "on"}
    log_level = os.getenv("VIDGRAB_UVICORN_LOG_LEVEL", "info").strip() or "info"
    uvicorn.run(
        "app.main:app",
        host=host,
        port=port,
        reload=False,
        access_log=access_log,
        log_level=log_level,
        timeout_keep_alive=_env_int("VIDGRAB_KEEPALIVE_SECONDS", 30, 5),
        backlog=_env_int("VIDGRAB_BACKLOG", 512, 16),
        limit_concurrency=_env_int("VIDGRAB_LIMIT_CONCURRENCY", 256, 16),
        timeout_graceful_shutdown=_env_int("VIDGRAB_SHUTDOWN_TIMEOUT", 10, 1),
        server_header=False,
    )


if __name__ == "__main__":
    main()
