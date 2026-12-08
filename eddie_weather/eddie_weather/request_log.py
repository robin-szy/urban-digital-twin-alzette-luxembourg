"""A log of every backend request, to find what freezes the twin (Lagloire, 2026-12-08).

The backend runs one gunicorn worker: while one request computes, every other one waits, and a
request still running after 600 s is killed with the worker ("WORKER TIMEOUT"), without any
line in gunicorn's own access log (it writes a line when a request ends). So this log writes
one line when a request STARTS and one when it ENDS:

    REQ> 3f9a1c pid=24 GET /buildings-3d.czml?date=2021-07-14&aoi=alzette_035000_050000
    REQ< 3f9a1c pid=24 200 412.73s 12.36MB GET /buildings-3d.czml?date=2021-07-14&aoi=...

A start with no end is a request that never finished: killed, or still running. Read the
lines with analyze_requests.ps1 (docker logs backend_digital_twin).

It only observes: nothing about a request changes, and any error in it is swallowed. It is
hooked on the eddie_weather blueprint with before_app_request / after_app_request, so it sees
every request of the app, of every module. WEATHER_REQUEST_LOG=0 switches it off.
"""

from __future__ import annotations

import logging
import os
import sys
import time
import uuid

from flask import Blueprint, g, request

ENABLED = os.environ.get("WEATHER_REQUEST_LOG", "1").strip().lower() not in ("0", "false", "no", "off")
MAX_PATH = 300   # characters of the path and query written

log = logging.getLogger("eddie.requests")
if not log.handlers:
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(asctime)s %(message)s", "%Y-%m-%d %H:%M:%S"))
    log.addHandler(handler)
    log.setLevel(logging.INFO)
    log.propagate = False


def _target() -> str:
    path = request.full_path if request.query_string else request.path
    return path if len(path) <= MAX_PATH else path[:MAX_PATH] + "..."


def _started() -> None:
    try:
        g.request_log_id = uuid.uuid4().hex[:8]
        g.request_log_start = time.perf_counter()
        log.info("REQ> %s pid=%d %s %s", g.request_log_id, os.getpid(), request.method, _target())
    except Exception:  # pylint: disable=broad-except  # the log must never break a request
        pass


def _ended(response):
    try:
        start = getattr(g, "request_log_start", None)
        if start is not None:
            size = response.calculate_content_length() if not response.is_streamed else None
            log.info("REQ< %s pid=%d %d %.2fs %s %s %s", g.request_log_id, os.getpid(), response.status_code,
                     time.perf_counter() - start, f"{size / 1e6:.2f}MB" if size is not None else "-",
                     request.method, _target())
    except Exception:  # pylint: disable=broad-except
        pass
    return response


def install(blueprint: Blueprint) -> None:
    """Hook the log on every request of the app the blueprint is registered on."""
    if ENABLED:
        blueprint.before_app_request(_started)
        blueprint.after_app_request(_ended)
