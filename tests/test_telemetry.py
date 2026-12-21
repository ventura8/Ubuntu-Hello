"""Privacy, nonblocking delivery and failure isolation for optional telemetry."""

import json
import socket
import sys
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import telemetry
import telemetry_exporter as exporter


@pytest.fixture(autouse=True)
def reset_hooks(monkeypatch):
    monkeypatch.setattr(telemetry, "_installed", False)
    monkeypatch.setattr(telemetry, "_finished", False)
    monkeypatch.setattr(telemetry, "_component", "cli")
    monkeypatch.setattr(sys, "excepthook", Mock())
    monkeypatch.setattr(threading, "excepthook", Mock())


def event(**extra):
    return dict(event="app.started", component="settings", release="1.3.0", **extra)


def test_privacy_allowlist():
    result = telemetry.sanitize(event(username="alice", password="secret", argv=["secret"],
                                     score=0.1, duration_ms=12.34, frames=5))
    assert result["duration_ms"] == 12.34
    assert result["frames"] == 5
    assert not {"username", "password", "argv", "score"} & result.keys()
    assert telemetry.sanitize(event(duration_ms=float("nan"), frames=True)).get("frames") is None
    assert "duration_ms" not in telemetry.sanitize(event(duration_ms=float("inf")))
    assert telemetry.sanitize({"event": "arbitrary text", "component": "cli"}) is None
    assert telemetry.sanitize([]) is None


def test_exception_drops_messages_paths_and_locals():
    data = dict(event="exception", component="compare", release="1.3.0",
                exception_type="ValueError", message="password", locals={"password": "secret"},
                frames_safe=[{"filename": "/home/alice/compare.py", "lineno": 2},
                             {"filename": "compare.py", "lineno": 10, "vars": {"secret": "x"}}])
    result = telemetry.sanitize(data)
    assert result["frames_safe"] == [{"filename": "compare.py", "lineno": 10}]
    assert result["exception_type"] == "ValueError"
    assert "secret" not in json.dumps(result)
    data["exception_type"] = "UserControlledSecret"
    assert telemetry.sanitize(data)["exception_type"] == "Exception"


def test_missing_or_full_socket_never_raises(monkeypatch, tmp_path):
    monkeypatch.setattr(telemetry, "SOCKET_PATH", str(tmp_path / "absent"))
    assert telemetry.emit("app.started") is False
    sender = Mock()
    sender.__enter__ = Mock(return_value=sender)
    sender.__exit__ = Mock(return_value=False)
    sender.sendto.side_effect = BlockingIOError()
    monkeypatch.setattr(socket, "socket", Mock(return_value=sender))
    assert telemetry.emit("app.started") is False
    sender.setblocking.assert_called_once_with(False)


def test_local_datagram(monkeypatch, tmp_path):
    path = str(tmp_path / "events.sock")
    monkeypatch.setattr(telemetry, "SOCKET_PATH", path)
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as receiver:
        receiver.bind(path)
        receiver.settimeout(1)
        assert telemetry.emit("app.started", password="secret", command="add")
        data = json.loads(receiver.recv(8192))
    assert data["command"] == "add"
    assert "password" not in data


def test_hooks_chain_and_do_not_report_control_exits(monkeypatch):
    original, thread_original = sys.excepthook, threading.excepthook
    capture, emit = Mock(), Mock()
    monkeypatch.setattr(telemetry, "capture_exception", capture)
    monkeypatch.setattr(telemetry, "emit", emit)
    telemetry.install("compare", "sudo")
    error = ValueError("private")
    sys.excepthook(ValueError, error, None)
    original.assert_called_once_with(ValueError, error, None)
    capture.assert_called_once_with(error, None)
    sys.excepthook(KeyboardInterrupt, KeyboardInterrupt(), None)
    assert capture.call_count == 1
    args = SimpleNamespace(exc_value=error, exc_traceback=None)
    threading.excepthook(args)
    thread_original.assert_called_once_with(args)
    assert capture.call_count == 2
    telemetry.install("compare")
    assert len([c for c in emit.call_args_list if c.args[0] == "app.started"]) == 1


@pytest.mark.parametrize("code,outcome", [(0, "success"), (10, "no_model"), (11, "timeout"),
    (12, "cancelled"), (13, "too_dark"), (15, "liveness_rejected"), (99, "error")])
def test_terminal_result_once(monkeypatch, code, outcome):
    emit = Mock()
    monkeypatch.setattr(telemetry, "emit", emit)
    telemetry.finish_auth(code, 12, 3)
    telemetry.finish_auth(0)
    emit.assert_called_once()
    assert emit.call_args.kwargs["outcome"] == outcome
    assert emit.call_args.kwargs["frames"] == 12


@pytest.fixture
def delivery(monkeypatch):
    monkeypatch.setattr(exporter, "make_error_client", lambda _: Mock())
    return exporter.Exporter({"logs_endpoint": "https://s1.eu.betterstackdata.com",
                              "logs_token": "test-token", "errors_dsn": "test"})


def test_receiver_bounds_and_revalidates(delivery):
    assert delivery.accept(json.dumps(event(secret="hidden")).encode())
    item = delivery.pending.get_nowait()
    assert "secret" not in item
    assert item["level"] == "info"
    for value in (b"invalid", b"[]", b"x" * 8193, b'{"event":[],"component":"cli"}'):
        assert not delivery.accept(value)
    delivery.allowance = exporter.QUEUE_SIZE
    for _ in range(exporter.QUEUE_SIZE):
        delivery.allowance = 120
        assert delivery.accept(json.dumps(event()).encode())
    assert not delivery.accept(json.dumps(event()).encode())


def test_errors_only_and_deduplication(delivery):
    delivery.send_error(telemetry.sanitize(event()))
    delivery.client.capture_event.assert_not_called()
    failure = telemetry.sanitize(dict(event="exception", component="cli", exception_type="OSError"))
    delivery.send_error(failure)
    delivery.send_error(failure)
    delivery.client.capture_event.assert_called_once()
    payload = delivery.client.capture_event.call_args.args[0]
    assert payload["exception"]["values"][0]["type"] == "OSError"
    assert delivery.counters["errors_suppressed"] == 1


def test_rejected_error_submission_counts_failure(delivery):
    delivery.client.capture_event.return_value = None
    failure = telemetry.sanitize(dict(event="exception", component="cli", exception_type="OSError"))
    delivery.send_error(failure)
    assert delivery.counters["failed"] == 1
    assert delivery.counters["errors_submitted"] == 0


def test_http_retry_and_permanent_failure(delivery):
    from urllib.error import HTTPError
    response = Mock(status=202)
    response.__enter__ = Mock(return_value=response)
    response.__exit__ = Mock(return_value=False)
    delivery.stopping = Mock()
    delivery.stopping.wait.return_value = False
    delivery.opener.open = Mock(side_effect=[HTTPError("url", 429, "rate", {"Retry-After": "3"}, None), response])
    assert delivery.send_logs([event()])
    delivery.stopping.wait.assert_called_once_with(3)
    delivery.opener.open = Mock(side_effect=HTTPError("url", 403, "denied", {}, None))
    assert not delivery.send_logs([event()])
    assert delivery.opener.open.call_count == 1
    delivery.opener.open = Mock(side_effect=OSError())
    assert not delivery.send_logs([event()])
    assert delivery.opener.open.call_count == 3


@pytest.mark.parametrize("url", ["http://s1.betterstackdata.com", "https://evil.example",
    "https://s1.betterstackdata.com.evil.example", "https://user@s1.betterstackdata.com",
    "https://s1.betterstackdata.com/?token=x", "https://s1.betterstackdata.com:444"])
def test_endpoint_rejects_unsafe_urls(url):
    with pytest.raises(ValueError):
        exporter.https_endpoint(url)


def test_private_config(tmp_path):
    path = tmp_path / "telemetry.ini"
    path.write_text("[better_stack]\nenabled=true\nlogs_token=secret\n")
    path.chmod(0o600)
    assert exporter.read_config(path)["enabled"] == "true"
    path.chmod(0o644)
    with pytest.raises(ValueError):
        exporter.read_config(path)
    link = tmp_path / "link"
    link.symlink_to(path)
    with pytest.raises(OSError):
        exporter.read_config(link)


def test_oversized_config_never_truncates_opt_out(tmp_path):
    path = tmp_path / "telemetry.ini"
    path.write_text("[better_stack]\nlogs_token=test\n#" + "x" * 16384 + "\nenabled=false\n")
    path.chmod(0o600)
    with pytest.raises(ValueError, match="size limit"):
        exporter.read_config(path)


def test_sdk_final_scrub():
    assert exporter.scrub_sdk_event({"event_id": "id", "user": {"id": "alice"},
                                    "breadcrumbs": ["secret"], "request": {}}, {}) == {"event_id": "id"}


def test_admission_rate_limit(delivery, monkeypatch):
    monkeypatch.setattr(exporter.time, 'monotonic', lambda: delivery.allowance_at)
    delivery.allowance = 0
    assert not delivery.accept(json.dumps(event()).encode())
    assert delivery.pending.empty()


def test_sdk_client_configuration(monkeypatch):
    import types
    sdk, consts = types.ModuleType('sentry_sdk'), types.ModuleType('sentry_sdk.consts')
    sdk.Client = Mock()
    consts.DEFAULT_OPTIONS = {'include_local_variables': True}
    monkeypatch.setitem(sys.modules, 'sentry_sdk', sdk)
    monkeypatch.setitem(sys.modules, 'sentry_sdk.consts', consts)
    dsn = 'https://test@s1.betterstackdata.com/1'
    exporter.make_error_client(dsn)
    options = sdk.Client.call_args.kwargs
    assert options['send_default_pii'] is False
    assert options['include_local_variables'] is False
    assert options['default_integrations'] is False
    consts.DEFAULT_OPTIONS = {'with_locals': True}
    exporter.make_error_client(dsn)
    assert sdk.Client.call_args.kwargs['with_locals'] is False
    assert 'include_local_variables' not in sdk.Client.call_args.kwargs
    consts.DEFAULT_OPTIONS = {'data_collection': {}}
    exporter.make_error_client(dsn)
    assert sdk.Client.call_args.kwargs['data_collection']['stack_frame_variables'] is False
    assert exporter.make_error_client('') is None
    with pytest.raises(ValueError):
        exporter.make_error_client('https://secret@evil.example/1')


@pytest.mark.parametrize('version,expected', [
    ('v1.2.9', '1.2.9'), ('v1.2.9-dev', '1.2.9-dev'),
    ('1.2.9', '1.2.9'), ('private-value', 'unknown'), (None, 'unknown'),
])
def test_installed_release_is_normalized(monkeypatch, version, expected):
    monkeypatch.setitem(sys.modules, 'paths', SimpleNamespace(version=version))
    assert telemetry._version() == expected
    payload = event()
    payload['release'] = version
    assert telemetry.sanitize(payload)['release'] == expected


def test_sdk_cannot_add_sensitive_nested_fields():
    failure = telemetry.sanitize(dict(event='exception', component='cli', exception_type='OSError'))
    payload = exporter.error_event(failure)
    payload['exception']['values'][0]['value'] = 'password'
    payload['exception']['values'][0]['stacktrace']['frames'] = [
        {'filename': 'compare.py', 'lineno': 12, 'vars': {'secret': 'password'},
         'context_line': 'secret'}]
    payload['tags']['username'] = 'alice'
    payload['user'] = {'email': 'private'}
    result = exporter.scrub_sdk_event(payload, {})
    serialized = json.dumps(result)
    assert 'password' not in serialized
    assert 'alice' not in serialized
    assert result['exception']['values'][0]['stacktrace']['frames'] == [
        {'filename': 'compare.py', 'lineno': 12}]


def test_worker_drains_queue_and_isolates_sdk_failure(delivery):
    delivery.accept(json.dumps(event()).encode())
    delivery.send_error = Mock(side_effect=RuntimeError('SDK failure'))
    def sent(events):
        assert len(events) == 1
        delivery.stopping.set()
    delivery.send_logs = sent
    delivery.deliver()
    assert delivery.pending.empty()
    assert delivery.counters['failed'] == 1


def test_capture_exception_never_formats_message(monkeypatch):
    class PrivateError(Exception):
        def __str__(self):
            raise AssertionError('Do not inspect exception messages')
    emit = Mock()
    monkeypatch.setattr(telemetry, 'emit', emit)
    try:
        raise PrivateError()
    except PrivateError as exc:
        telemetry.capture_exception(exc)
    assert emit.call_args.args == ('exception',)


def test_redirects_refused():
    assert exporter.NoRedirect().redirect_request(None, None, 302, '', {}, 'https://evil.example') is None


def test_exporter_process_lifecycle(tmp_path):
    """Real socket, receiving process, HTTP worker and graceful SIGTERM."""
    import os
    from pathlib import Path
    import subprocess
    import tempfile
    import time

    source = str(Path(telemetry.__file__).parent)
    code = '''
import sys
from types import SimpleNamespace
import telemetry_exporter as module
class Response:
    status = 202
    def __enter__(self): return self
    def __exit__(self, *args): return False
original = module.Exporter
class OfflineExporter(original):
    def __init__(self, config):
        super().__init__(config)
        self.opener = SimpleNamespace(open=lambda *args, **kwargs: Response())
module.Exporter = OfflineExporter
module.serve({'logs_endpoint': 'https://s1.betterstackdata.com', 'logs_token': 'test'}, sys.argv[1])
'''
    with tempfile.TemporaryDirectory(prefix='uh-telemetry-') as directory:
        path = str(Path(directory) / 'events.sock')
        process = subprocess.Popen([sys.executable, '-c', code, path],
            env=dict(os.environ, PYTHONPATH=source), stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True)
        try:
            deadline = time.monotonic() + 10
            import stat
            while time.monotonic() < deadline:
                if os.path.exists(path) and stat.S_IMODE(os.stat(path).st_mode) == 0o660:
                    break
                time.sleep(0.02)
            assert os.path.exists(path)
            assert stat.S_IMODE(os.stat(path).st_mode) == 0o660
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sender:
                sender.sendto(json.dumps(event()).encode(), path)
                sender.sendto(b'invalid', path)
            time.sleep(0.4)
            process.terminate()
            output, errors = process.communicate(timeout=8)
            assert process.returncode == 0, errors
            counters = json.loads(output)
            assert counters['accepted'] == 1
            assert counters['sent'] == 1
            assert counters['dropped'] == 1
            assert not os.path.exists(path)
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=5)


def test_pathological_local_packets_are_dropped(delivery):
    assert not delivery.accept(b'[' * 1200 + b'0' + b']' * 1200)
    payload = event(duration_ms=10 ** 1000)
    assert not delivery.accept(json.dumps(payload).encode())
    assert delivery.pending.empty()


def test_serve_stops_and_cleans_socket(delivery, monkeypatch):
    receiver = Mock()
    receiver.__enter__ = Mock(return_value=receiver)
    receiver.__exit__ = Mock(return_value=False)
    values = iter([json.dumps(event()).encode()])
    def receive(_size):
        try:
            return next(values)
        except StopIteration:
            delivery.stopping.set()
            raise socket.timeout() from None
    receiver.recv.side_effect = receive
    monkeypatch.setattr(exporter, 'Exporter', lambda _: delivery)
    monkeypatch.setattr(exporter.socket, 'socket', Mock(return_value=receiver))
    worker = Mock()
    monkeypatch.setattr(exporter.threading, 'Thread', Mock(return_value=worker))
    monkeypatch.setattr(exporter.os.path, 'lexists', lambda _: True)
    import stat
    monkeypatch.setattr(exporter.os, 'lstat', lambda _: SimpleNamespace(
        st_mode=stat.S_IFSOCK, st_uid=exporter.os.geteuid()))
    unlink = Mock()
    monkeypatch.setattr(exporter.os, 'unlink', unlink)
    monkeypatch.setattr(exporter.os, 'chmod', Mock())
    monkeypatch.setattr(exporter.signal, 'signal', Mock(return_value=Mock()))
    exporter.serve({}, '/run/example/events.sock')
    assert unlink.call_count == 2
    worker.start.assert_called_once()
    worker.join.assert_called_once_with(timeout=4)
    delivery.client.close.assert_called_once_with(timeout=2)
    assert delivery.counters['accepted'] == 1


def test_serve_refuses_existing_regular_file(delivery, monkeypatch, tmp_path):
    path = tmp_path / 'keep'
    path.write_text('must stay')
    monkeypatch.setattr(exporter, 'Exporter', lambda _: delivery)
    with pytest.raises(ValueError):
        exporter.serve({}, str(path))
    assert path.read_text() == 'must stay'


def test_main_configuration_failure_is_sanitized(monkeypatch, capsys):
    monkeypatch.setattr(sys, 'argv', ['exporter'])
    monkeypatch.setattr(exporter, 'read_config', Mock(side_effect=ValueError('secret token')))
    assert exporter.main() == 1
    assert 'secret token' not in capsys.readouterr().err
    monkeypatch.setattr(exporter, 'read_config', lambda _: {})
    serve = Mock()
    monkeypatch.setattr(exporter, 'serve', serve)
    assert exporter.main() == 0
    serve.assert_called_once_with({})


def test_main_uses_fixed_systemd_credential_name(monkeypatch):
    read_config = Mock(return_value={})
    monkeypatch.setattr(exporter, 'read_config', read_config)
    monkeypatch.setattr(exporter, 'serve', Mock())
    monkeypatch.setenv('CREDENTIALS_DIRECTORY', '/run/credentials/test.service')
    assert exporter.main() == 0
    read_config.assert_called_once_with('/run/credentials/test.service/telemetry.ini')
    read_config.reset_mock()
    monkeypatch.delenv('CREDENTIALS_DIRECTORY')
    assert exporter.main() == 0
    read_config.assert_called_once_with('/etc/ubuntu-hello/telemetry.ini')


def test_retry_delay_rejects_unbounded_or_nonnumeric_headers():
    assert exporter.retry_delay({'Retry-After': '9' * 5000}, 1) == 2
    assert exporter.retry_delay({'Retry-After': 'tomorrow'}, 2) == 4
    assert exporter.retry_delay({'Retry-After': '\u00b2'}, 1) == 2
    assert exporter.retry_delay({'Retry-After': '99999999'}, 0) == 30


def test_empty_token_and_disabled_config(monkeypatch, tmp_path):
    monkeypatch.setattr(exporter, 'make_error_client', Mock())
    with pytest.raises(ValueError):
        exporter.Exporter({'logs_endpoint': 'https://s1.betterstackdata.com', 'logs_token': ''})
    path = tmp_path / 'disabled.ini'
    path.write_text('[better_stack]\nenabled=false\n')
    path.chmod(0o600)
    assert exporter.read_config(path) is None


def test_disabled_main_never_starts_delivery(monkeypatch):
    monkeypatch.setattr(exporter, 'read_config', lambda _: None)
    serve = Mock()
    monkeypatch.setattr(exporter, 'serve', serve)
    assert exporter.main() == 0
    serve.assert_not_called()


def test_no_sdk_envelope_is_sanitized_and_bounded(monkeypatch):
    monkeypatch.setitem(sys.modules, 'sentry_sdk', None)
    client = exporter.make_error_client('https://test@s1.betterstackdata.com/1')
    assert isinstance(client, exporter.EnvelopeClient)
    response = Mock(status=202)
    response.__enter__ = Mock(return_value=response)
    response.__exit__ = Mock(return_value=False)
    client.opener.open = Mock(return_value=response)
    payload = exporter.error_event(telemetry.sanitize(dict(
        event='exception', component='cli', exception_type='ValueError')))
    payload['user'] = {'username': 'private'}
    result = client.capture_event(payload)
    assert len(result) == 32
    req = client.opener.open.call_args.args[0]
    header, item, body, _ = req.data.split(b'\n')
    assert json.loads(item)['length'] == len(body)
    assert json.loads(header)['event_id'] == result
    assert 'private' not in body.decode()
    assert req.full_url == 'https://s1.betterstackdata.com/api/1/envelope/'
    assert client.opener.open.call_args.kwargs['timeout'] == 3
    client.opener.open.side_effect = OSError('private')
    assert client.capture_event(payload) is None
    assert client.capture_event({}) is None
    client.close()


def test_invalid_and_oversize_emissions(monkeypatch):
    assert not telemetry.emit('unknown')
    monkeypatch.setattr(telemetry, 'MAX_PACKET', 1)
    assert not telemetry.emit('app.started')


def test_empty_delivery_can_be_stopped(delivery):
    delivery.pending.get = Mock(side_effect=queue_stop(delivery))
    delivery.deliver()


def queue_stop(delivery):
    """Stop an idle worker at its next queue timeout."""
    import queue
    def stop(**_kwargs):
        delivery.stopping.set()
        raise queue.Empty()
    return stop
