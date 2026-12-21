"""Best-effort local telemetry; authentication never waits for a network.

Collection is enabled by default: without the exporter's socket,
all calls return immediately. Only fixed-schema events cross that socket.
"""

import builtins
import json
import math
import os
import re
import socket
import sys
import threading
import time

SOCKET_PATH = "/run/ubuntu-hello-telemetry/events.sock"
MAX_PACKET = 8192
COMPONENTS = {"compare", "cli", "settings", "overlay", "exporter"}
EVENTS = {"app.started", "cli.command", "auth.completed", "exception", "telemetry.probe"}
OUTCOMES = {"success", "no_model", "timeout", "cancelled", "too_dark",
            "liveness_rejected", "camera_unavailable", "error"}
SERVICES = {"sudo", "su", "polkit-1", "gdm-password", "login", "other"}
COMMANDS = {"add", "clear", "config", "disable", "keyring", "list", "remove",
            "set", "snapshot", "test", "version"}
_START = time.monotonic()
_component = "cli"
_service = "other"
_finished = False
_installed = False


def _version():
    """Use the installed single-source version without collecting host data."""
    try:
        import paths
        return _release(paths.version)
    except (ImportError, AttributeError, TypeError):
        return "unknown"


def _release(value):
    """Normalize the installed v-prefixed version to the analytics schema."""
    if not isinstance(value, str):
        return "unknown"
    value = value.removeprefix("v")
    return value if re.fullmatch(r"\d+\.\d+\.\d+(?:-dev)?", value) else "unknown"


def sanitize(event):
    """Rebuild an event from its allowlist, at both collection and export."""
    if not isinstance(event, dict):
        return None
    if event.get("event") not in EVENTS or event.get("component") not in COMPONENTS:
        return None
    clean = {"schema_version": 1, "event": event["event"],
             "component": event["component"], "application": "ubuntu-hello"}
    clean["release"] = _release(event.get("release"))
    for key, allowed in (("outcome", OUTCOMES), ("service", SERVICES),
                         ("command", COMMANDS)):
        value = event.get(key)
        if isinstance(value, str) and value in allowed:
            clean[key] = value
    _numeric_fields(event, clean)
    if event["event"] == "exception":
        clean.update(_exception_fields(event))
    return clean


def _exception_fields(event):
    """Use fixed exception vocabulary and sanitized source locations."""
    kind = event.get("exception_type")
    candidate = getattr(builtins, kind, None) if isinstance(kind, str) else None
    name = kind if isinstance(candidate, type) and issubclass(candidate, Exception) else "Exception"
    return {"exception_type": name, "frames_safe": _safe_frames(event.get("frames_safe", []))}


def _numeric_fields(event, clean):
    """Keep bounded, finite numeric measurements only."""
    for key in ("duration_ms", "frames", "dark_frames"):
        value = event.get(key)
        if type(value) in (int, float) and math.isfinite(value) and 0 <= value <= 86400000:
            clean[key] = round(value, 3)


def _safe_frames(frames):
    """Keep repo-owned source basenames and lines, never local paths."""
    result = []
    if not isinstance(frames, list):
        return result
    for frame in frames[-16:]:
        if not isinstance(frame, dict):
            continue
        filename, line = frame.get("filename"), frame.get("lineno")
        if filename in _source_files() and type(line) is int and 0 < line < 100000:
            result.append({"filename": filename, "lineno": line})
    return result


def _source_files():
    """Fixed filenames with diagnostic value and no user-controlled text."""
    return {"compare.py", "cli.py", "init.py", "window.py", "onboarding.py",
            "notify.py", "enroll_capture.py", "enroll.py", "video_capture.py",
            "ffmpeg_reader.py", "pyv4l2_reader.py", "v4l2.py", "nod.py",
            "authsticky.py", "tab_models.py", "tab_video.py", "tab_security.py",
            "add.py", "clear.py", "config.py", "disable.py", "list.py",
            "remove.py", "set.py", "test.py", "snapshot.py"}


def emit(event, **fields):
    """Send one nonblocking datagram; absence/full queue/failure means drop."""
    try:
        payload = sanitize(dict(fields, event=event, component=_component, release=_version()))
        if payload is None:
            return False
        data = json.dumps(payload, allow_nan=False).encode("utf-8")
        if len(data) > MAX_PACKET:
            return False
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sender:
            sender.setblocking(False)
            sender.sendto(data, SOCKET_PATH)
        return True
    except Exception:
        # Observability must never affect authentication or exception handling.
        return False


def capture_exception(exc, tb=None):
    """Capture class and source locations, never str(exc), source or locals."""
    frames = []
    cursor = tb if tb is not None else exc.__traceback__
    while cursor is not None:
        frames.append({"filename": os.path.basename(cursor.tb_frame.f_code.co_filename),
                       "lineno": cursor.tb_lineno})
        cursor = cursor.tb_next
    return emit("exception", exception_type=type(exc).__name__, frames_safe=frames[-16:])


def finish_auth(code, frames=None, dark_frames=None):
    """Record exactly one terminal result, including rubberstamp SystemExit."""
    global _finished
    if _finished:
        return
    _finished = True
    outcome = {0: "success", 10: "no_model", 11: "timeout", 12: "cancelled",
               13: "too_dark", 14: "camera_unavailable", 15: "liveness_rejected"}.get(code, "error")
    emit("auth.completed", outcome=outcome, service=_service,
         duration_ms=(time.monotonic() - _START) * 1000,
         frames=frames, dark_frames=dark_frames)


def install(component, service="other", command=None, before_terminal=None):
    """Chain Python and thread exception hooks, retaining their normal output."""
    global _component, _service, _installed
    _component = component if component in COMPONENTS else "cli"
    _service = service if service in SERVICES else "other"
    if _installed:
        return
    _installed = True
    old_hook, old_thread_hook = sys.excepthook, threading.excepthook

    def exception_hook(kind, value, tb):
        try:
            if isinstance(value, Exception):
                capture_exception(value, tb)
                if _component == "compare":
                    if before_terminal is not None:
                        before_terminal()
                    finish_auth(1)
        finally:
            old_hook(kind, value, tb)

    def thread_hook(args):
        try:
            if isinstance(args.exc_value, Exception):
                capture_exception(args.exc_value, args.exc_traceback)
        finally:
            old_thread_hook(args)

    sys.excepthook = exception_hook
    threading.excepthook = thread_hook
    emit("app.started", command=command, service=_service)
