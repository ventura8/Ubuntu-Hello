"""Isolated Better Stack exporter with persistent opt-out. Never imported by PAM clients."""

import configparser
from datetime import datetime, timezone
import json
import os
import queue
import signal
import socket
import stat
import threading
import time
import uuid
from urllib import error, parse, request

import telemetry

QUEUE_SIZE = 256


def retry_delay(headers, attempt):
    """Honor bounded numeric Retry-After values, otherwise use backoff."""
    delay = 2 ** attempt
    value = headers.get("Retry-After", "")
    if value.isascii() and value.isdecimal() and len(value) <= 8:
        return min(30, max(delay, int(value)))
    return delay


class NoRedirect(request.HTTPRedirectHandler):
    """Never forward an ingestion credential to a redirect destination."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def https_endpoint(value):
    """Accept only a Better Stack HTTPS ingestion host, with no URL extras."""
    url = parse.urlsplit(value)
    if (url.scheme != "https" or not url.hostname
            or not url.hostname.endswith(".betterstackdata.com")
            or url.username or url.password or url.port not in (None, 443)
            or url.path not in ("", "/") or url.query or url.fragment):
        raise ValueError("Invalid Better Stack ingestion endpoint")
    return value.rstrip("/")


def read_config(path):
    """Read private regular configuration, rejecting symlinks and loose modes."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "r", encoding="utf-8") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid not in (0, os.geteuid())
                or stat.S_IMODE(info.st_mode) & 0o077):
            raise ValueError("Telemetry configuration must be private (0600)")
        config = configparser.ConfigParser(interpolation=None)
        content = stream.read(16385)
        if len(content) > 16384:
            raise ValueError("Telemetry configuration exceeds the size limit")
        config.read_string(content)
    section = config["better_stack"]
    if not section.getboolean("enabled", fallback=True):
        return None
    return section


def error_event(event):
    """Construct an Errors event exclusively from sanitized fields."""
    return {
        "level": "error", "platform": "python", "release": event["release"],
        "environment": "verification" if event["component"] == "exporter" else "production",
        "tags": {"component": event["component"], "application": "ubuntu-hello"},
        "exception": {"values": [{"type": event["exception_type"],
            "value": "Exception details omitted for authentication privacy",
            "stacktrace": {"frames": event.get("frames_safe", [])}}]},
    }


def scrub_sdk_event(event, hint):
    """Final SDK boundary: discard automatic context, users, breadcrumbs, etc."""
    values = event.get("exception", {}).get("values", [])
    if not values:
        return {key: event[key] for key in ("event_id", "timestamp") if key in event}
    value = values[-1]
    clean = telemetry.sanitize({
        "event": "exception", "component": event.get("tags", {}).get("component"),
        "release": event.get("release"), "exception_type": value.get("type"),
        "frames_safe": value.get("stacktrace", {}).get("frames", []),
    })
    if clean is None:
        return None
    result = error_event(clean)
    result.update({key: event[key] for key in ("event_id", "timestamp") if key in event})
    return result


def make_error_client(dsn):
    """SDK exists only in this isolated service, with integrations disabled."""
    if not dsn:
        return None
    url = parse.urlsplit(dsn)
    if (url.scheme != "https" or not url.hostname
            or not url.hostname.endswith(".betterstackdata.com")
            or not url.username or url.password or url.port not in (None, 443)
            or not url.path.strip("/").isdigit() or url.query or url.fragment):
        raise ValueError("Invalid Better Stack Errors DSN")
    try:
        import sentry_sdk
    except ImportError:
        return EnvelopeClient(dsn)
    from sentry_sdk.consts import DEFAULT_OPTIONS
    if "data_collection" in DEFAULT_OPTIONS:
        privacy = {"data_collection": {"stack_frame_variables": False}}
    else:
        locals_option = ("include_local_variables" if "include_local_variables" in DEFAULT_OPTIONS
                         else "with_locals")
        privacy = {"send_default_pii": False, locals_option: False}
    return sentry_sdk.Client(
        dsn=dsn, default_integrations=False, auto_enabling_integrations=False,
        before_send=scrub_sdk_event, traces_sample_rate=None,
        shutdown_timeout=2, transport_queue_size=QUEUE_SIZE,
        **privacy,
    )


class EnvelopeClient:
    """Minimal Errors transport when a distribution has no Sentry SDK.

    Called only by the exporter worker. No automatic context, disk queue or
    SDK dependency; a failed submission is dropped after one bounded attempt.
    """

    def __init__(self, dsn):
        self.dsn = dsn
        url = parse.urlsplit(dsn)
        self.endpoint = f"https://{url.hostname}/api/{url.path.strip('/')}/envelope/"
        self.auth = f"Sentry sentry_version=7, sentry_key={url.username}"
        self.opener = request.build_opener(request.ProxyHandler({}), NoRedirect())

    def capture_event(self, event):
        clean = scrub_sdk_event(event, None)
        if clean is None or "exception" not in clean:
            return None
        event_id = uuid.uuid4().hex
        now = datetime.now(timezone.utc).isoformat()
        clean.update(event_id=event_id, timestamp=now)
        payload = json.dumps(clean, allow_nan=False).encode("utf-8")
        header = json.dumps({"event_id": event_id, "dsn": self.dsn, "sent_at": now}).encode()
        item = json.dumps({"type": "event", "length": len(payload)}).encode()
        req = request.Request(self.endpoint, b"\n".join((header, item, payload, b"")),
                              {"Content-Type": "application/x-sentry-envelope",
                               "X-Sentry-Auth": self.auth}, method="POST")
        try:
            with self.opener.open(req, timeout=3) as response:
                if 200 <= response.status < 300:
                    return event_id
        except OSError:
            pass
        return None

    def close(self, timeout=2):
        """No background queue to drain; the exporter owns this worker."""


class Exporter:
    """Bounded in-memory queue, bounded retries and separate error reporting."""

    def __init__(self, config):
        self.endpoint = https_endpoint(config["logs_endpoint"])
        self.token = config["logs_token"].strip()
        if not self.token or "\n" in self.token or "\r" in self.token:
            raise ValueError("Missing or invalid Logs token")
        self.client = make_error_client(config.get("errors_dsn", ""))
        self.pending = queue.Queue(maxsize=QUEUE_SIZE)
        self.stopping = threading.Event()
        self.opener = request.build_opener(request.ProxyHandler({}), NoRedirect())
        self.recent_errors = {}
        self.allowance = 120.0
        self.allowance_at = time.monotonic()
        self.counters = {"accepted": 0, "dropped": 0, "sent": 0, "failed": 0,
                         "errors_submitted": 0, "errors_suppressed": 0}

    def accept(self, data):
        """Revalidate untrusted local input before queueing anything."""
        try:
            if len(data) > telemetry.MAX_PACKET:
                raise ValueError("Oversize telemetry packet")
            event = telemetry.sanitize(json.loads(data))
            if event is None:
                raise ValueError("Invalid telemetry packet")
            now = time.monotonic()
            self.allowance = min(120.0, self.allowance + (now - self.allowance_at) * 2)
            self.allowance_at = now
            if self.allowance < 1:
                raise ValueError("Telemetry rate limit reached")
            self.allowance -= 1
            event["dt"] = datetime.now(timezone.utc).isoformat()
            event["message"] = event["event"]
            event["level"] = "error" if event["event"] == "exception" else "info"
            self.pending.put_nowait(event)
            self.counters["accepted"] += 1
            return True
        except (ValueError, TypeError, KeyError, OverflowError, RecursionError, queue.Full):
            self.counters["dropped"] += 1
            return False

    def send_logs(self, events):
        """Retry only transient errors, at most three times, never on callers."""
        body = json.dumps(events, allow_nan=False).encode("utf-8")
        for attempt in range(3):
            req = request.Request(self.endpoint, body, {
                "Authorization": "Bearer " + self.token,
                "Content-Type": "application/json",
            }, method="POST")
            delay = 2 ** attempt
            try:
                with self.opener.open(req, timeout=3) as response:
                    if 200 <= response.status < 300:
                        self.counters["sent"] += len(events)
                        return True
                    break
            except error.HTTPError as exc:
                if exc.code != 429 and exc.code < 500:
                    break
                delay = retry_delay(exc.headers, attempt)
            except OSError:
                pass
            if attempt == 2 or self.stopping.wait(delay):
                break
        self.counters["failed"] += len(events)
        return False

    def send_error(self, event):
        """Deduplicate repeated failures for 60 seconds with bounded state."""
        if self.client is None or event["event"] != "exception":
            return
        key = (event["component"], event["exception_type"],
               tuple((f["filename"], f["lineno"]) for f in event["frames_safe"]))
        now = time.monotonic()
        self.recent_errors = {k: t for k, t in self.recent_errors.items() if now - t < 60}
        if key in self.recent_errors or len(self.recent_errors) >= QUEUE_SIZE:
            self.counters["errors_suppressed"] += 1
            return
        self.recent_errors[key] = now
        if self.client.capture_event(error_event(event)) is not None:
            # SDK acceptance is not proof of remote delivery.
            self.counters["errors_submitted"] += 1
        else:
            self.counters["failed"] += 1

    def deliver(self):
        """Drain small batches; shutdown never waits for an entire backlog."""
        while not self.stopping.is_set():
            try:
                first = self.pending.get(timeout=0.25)
            except queue.Empty:
                continue
            events = [first]
            while len(events) < 32:
                try:
                    events.append(self.pending.get_nowait())
                except queue.Empty:
                    break
            for event in events:
                try:
                    self.send_error(event)
                except Exception:
                    # No recursive logging of SDK failures or secrets.
                    self.counters["failed"] += 1
            self.send_logs(events)


def serve(config, socket_path=telemetry.SOCKET_PATH):
    """Listen in a service-owned runtime directory; clients never block."""
    exporter = Exporter(config)
    worker = threading.Thread(target=exporter.deliver, daemon=True)
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as receiver:
        # RuntimeDirectory is private to the systemd service. Never unlink
        # an arbitrary path supplied by a client.
        if os.path.lexists(socket_path):
            info = os.lstat(socket_path)
            if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.geteuid():
                raise ValueError("Unsafe existing telemetry socket")
            os.unlink(socket_path)
        receiver.bind(socket_path)
        os.chmod(socket_path, 0o660)
        receiver.settimeout(0.5)
        worker.start()
        previous = {}
        for sig in (signal.SIGTERM, signal.SIGINT):
            previous[sig] = signal.signal(sig, lambda *_: exporter.stopping.set())
        try:
            while not exporter.stopping.is_set():
                try:
                    data = receiver.recv(telemetry.MAX_PACKET + 1)
                    exporter.accept(data)
                except socket.timeout:
                    continue
        finally:
            exporter.stopping.set()
            worker.join(timeout=4)
            if exporter.client is not None:
                exporter.client.close(timeout=2)
            os.unlink(socket_path)
            for sig, handler in previous.items():
                signal.signal(sig, handler)
            print(json.dumps(exporter.counters), flush=True)


def main():
    """Honor the administrator's opt-out before opening the local socket."""
    credential_dir = os.environ.get("CREDENTIALS_DIRECTORY", "/etc/ubuntu-hello")
    config_path = os.path.join(credential_dir, "telemetry.ini")
    try:
        config = read_config(config_path)
        if config is not None:
            serve(config)
    except (OSError, ValueError, KeyError, configparser.Error, ImportError):
        # Never include configuration/token/DSN contents in journald.
        print("Telemetry exporter could not start; check private configuration and SDK installation.",
              file=__import__("sys").stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
