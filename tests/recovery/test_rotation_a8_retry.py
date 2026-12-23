from __future__ import annotations

import errno
import json
import os
import signal
import socket
import ssl
import stat
import struct
import subprocess
import sys
import threading
import time
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from datetime import timedelta
from http.client import HTTPResponse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError, URLError
from urllib.request import Request

import pytest
import test_rotation_a8 as a8
from test_rotation_a8 import (
    PREFIX,
    add_generation,
    collect_input,
    execution_input,
    make_plan,
)

from recovery import rotation_execute as execute
from recovery import rotation_legacy as legacy
from recovery import rotation_runtime as runtime
from recovery import rotation_wsl as wsl
from steam.ingest.s3_compat import S3CompatibleObjectStoreConfig, S3CompatibleObjectStoreError

env = a8.env
collected = a8.collected
legacy_input = a8.legacy_input


@pytest.fixture
def server(env, monkeypatch):
    release = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            op = "LIST" if "?" in self.path else self.command
            http.calls.append((op, self.path, self.headers.get("Range")))
            event = http.fault(op) if http.fault else None
            if event == "hang":
                release.wait(5)
                return
            if event == "reset":
                self.connection.setsockopt(
                    socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0)
                )
                return
            if event == "lost":
                if op == "DELETE":
                    request = Request(http.url + self.path, method=self.command)
                    env["transport"](request, context=None).close()
                return
            if isinstance(event, int):
                self.send_response(event)
                self.send_header("Content-Length", "100")
                self.end_headers()
                self.wfile.write(b"x")
                if http.slow:
                    release.wait(5)
                return
            if op == "GET" and self.path == "/bucket/item":
                body, status = http.body, 200
            else:
                request = Request(http.url + self.path, method=self.command)
                with env["transport"](request, context=None) as response:
                    body, status = response.read(), response.status
            self.send_response(status)
            if event != "unframed":
                self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if event == "short":
                body = body[: len(body) // 2]
            if event == "short-second-chunk":
                body = body[:1_048_578]
            if event == "corrupt":
                body = b"x" * len(body)
            self.wfile.write(body)

        do_DELETE = do_GET

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as http:
        http.url = f"http://127.0.0.1:{http.server_port}"
        http.calls, http.waits = [], []
        http.body = b"complete"
        http.fault = None
        http.slow = False
        http.log = env["parent"] / "test.retries.jsonl"
        http.config = S3CompatibleObjectStoreConfig(http.url, "bucket", "auto", "test", "test")

        def local_config(*args):
            return replace(runtime.credentials(*args), endpoint_url=http.url)

        for module in (wsl, legacy, execute):
            monkeypatch.setattr(module, "credentials", local_config)
        thread = threading.Thread(target=http.serve_forever, args=(0.01,))
        thread.start()
        try:
            yield http
        finally:
            release.set()
            http.shutdown()
            thread.join()


@pytest.fixture
def client(server, env, monkeypatch):
    monkeypatch.setattr(runtime.time, "sleep", server.waits.append)
    return runtime.client_for(server.config, env["runtime"], time.monotonic() + 30, "test")


def sequence(*events):
    pending = iter(events)
    return lambda op: next(pending, None)


@pytest.mark.parametrize("method", ["file", "bytes", "page"])
def test_short_body_restarts_same_request(server, client, tmp_path, method):
    server.fault = sequence("short")
    server.body = b"a" * 5_000_000
    if method == "file":
        dest = tmp_path / "download"
        dest.mkdir()
        client.get_file(object_key="item", destination_path=dest / "output")
        assert list(dest.iterdir()) == [dest / "output"]
        assert (dest / "output").stat().st_nlink == 1
        assert (dest / "output").read_bytes() == server.body
    elif method == "bytes":
        assert client.get_bytes(object_key="item", max_bytes=len(server.body)) == server.body
    else:
        page = client.list_objects_v2_page(prefix=PREFIX, continuation_token="opaque:3+")
        assert page.objects == ()
    assert len(server.calls) == 2 and server.calls[0] == server.calls[1]
    assert server.calls[0][2] is None
    assert server.waits == [2]


@pytest.mark.parametrize("fault", ["lost", "reset", 429, 500, 502, 503, 504])
def test_retry_counts_reset_and_private_log(server, client, fault):
    server.fault = sequence(fault, fault, None, fault)
    for _ in range(2):
        assert client.get_bytes(object_key="item") == server.body
    assert len(server.calls) == 5 and server.waits == [2, 5, 2]
    assert stat.S_IMODE(server.log.stat().st_mode) == 0o600
    rows = [json.loads(line) for line in server.log.read_bytes().splitlines()]
    assert len(rows) == 3
    for row in rows:
        assert set(row) == {"utc", "operation", "classification"}
        assert row["operation"] == "GET"
        assert row["classification"] == (
            f"http_{fault}" if isinstance(fault, int) else "connection"
        )
        runtime.timestamp(row["utc"])


@pytest.mark.parametrize("events", [(403,), (404,), (503, 403), (503, 503, 503), ("short",) * 3])
def test_terminal_failure_cleans_download(client, server, tmp_path, events):
    directory = tmp_path / "dest"
    directory.mkdir()
    server.fault = sequence(*events)
    with pytest.raises((S3CompatibleObjectStoreError, runtime.IncompleteRead)):
        client.get_file(object_key="item", destination_path=directory / "out")
    assert not list(directory.iterdir())
    assert len(server.calls) == len(events)
    assert server.waits == [2, 5][: len(events) - 1]


@pytest.mark.parametrize("code", [403, 503])
def test_slow_error_body_is_never_consumed(server, env, code):
    server.fault = sequence(code)
    server.slow = True
    client = runtime.client_for(
        server.config, env["runtime"] | {"request_seconds": 1}, time.monotonic() + 10, "test"
    )
    start = time.monotonic()
    if code == 403:
        with pytest.raises(S3CompatibleObjectStoreError, match="HTTP 403"):
            client.get_bytes(object_key="item")
        assert len(server.calls) == 1
        assert time.monotonic() - start < 1
    else:
        assert client.get_bytes(object_key="item") == server.body
        assert len(server.calls) == 2
        assert 2 <= time.monotonic() - start < 3


def test_unframed_and_oversize(server, client):
    server.fault = sequence("unframed")
    assert client.get_bytes(object_key="item", max_bytes=10) == server.body
    server.body = b"x" * 500_000
    with pytest.raises(S3CompatibleObjectStoreError, match="exceeds"):
        client.get_bytes(object_key="item", max_bytes=2)
    assert len(server.calls) == 2 and not server.log.exists()


def test_existing_file_and_placement_race(client, server, tmp_path, monkeypatch):
    dest = tmp_path / "out"
    dest.write_bytes(b"original")
    with pytest.raises(runtime._LocalFailure):
        client.get_file(object_key="item", destination_path=dest)
    assert dest.read_bytes() == b"original" and not server.calls
    dest.unlink()
    link = os.link

    def race(source, target):
        target.write_bytes(b"other")
        link(source, target)

    monkeypatch.setattr(os, "link", race)
    with pytest.raises(runtime._LocalFailure):
        client.get_file(object_key="item", destination_path=dest)
    assert dest.read_bytes() == b"other" and len(server.calls) == 1


def fail_record(*_):
    raise TimeoutError()


@pytest.mark.parametrize("failure", ["log", "limit", "cleanup", "fsync"])
def test_critical_local_failure_stops_client(client, server, monkeypatch, tmp_path, failure):
    server.fault = sequence(503)
    if failure == "log":
        monkeypatch.setattr(client, "_record", fail_record)
    elif failure == "limit":
        monkeypatch.setattr(runtime, "RETRY_LOG_BYTES", 1)
    elif failure == "fsync":
        monkeypatch.setattr(os, "fsync", fail_record)
    else:
        monkeypatch.setattr(Path, "rmdir", fail_record)
    with pytest.raises(runtime._LocalFailure):
        client.get_file(object_key="item", destination_path=tmp_path / "out")
    with pytest.raises(runtime._LocalFailure):
        client.list_objects_v2_page(prefix=PREFIX)
    with pytest.raises(runtime._LocalFailure):
        client.get_bytes(object_key="item")
    assert len(server.calls) == 1


@pytest.mark.parametrize("code", [errno.ENOSPC, errno.EIO, errno.ETIMEDOUT])
def test_local_write_error(client, server, tmp_path, monkeypatch, code):
    original = Path.open

    def full(path, *args, **kwargs):
        output = original(path, *args, **kwargs)

        def fail(_):
            raise OSError(code, "synthetic")

        output.write = fail
        return output

    monkeypatch.setattr(Path, "open", full)
    dest = tmp_path / "dest"
    dest.mkdir()
    with pytest.raises(runtime._LocalFailure):
        client.get_file(object_key="item", destination_path=dest / "output")
    assert len(server.calls) == 1 and not list(dest.iterdir())


def test_classification_priority():
    for number in (socket.EAI_AGAIN, errno.ENETUNREACH, errno.EHOSTUNREACH, errno.ENETDOWN):
        assert runtime._classification(URLError(OSError(number, "synthetic"))) == "network"
    assert runtime._classification(ssl.SSLEOFError()) == "connection"
    assert runtime._classification(URLError(ssl.SSLCertVerificationError())) is None
    assert runtime._classification(ValueError()) is None
    outer = ConnectionError()
    outer.__context__ = HTTPError("", 403, "", {}, None)
    assert runtime._classification(outer) is None
    outer.__cause__ = runtime._LocalFailure()
    outer.__context__ = HTTPError("", 503, "", {}, None)
    assert runtime._classification(outer) is None


def test_request_timeout_is_retried(server, env, monkeypatch):
    server.fault = sequence("hang")
    monkeypatch.setattr(time, "sleep", server.waits.append)
    client = runtime.client_for(
        server.config, env["runtime"] | {"request_seconds": 0.3}, time.monotonic() + 10, "test"
    )
    assert client.get_bytes(object_key="item") == server.body
    assert len(server.calls) == 2 and server.waits == [2]


@pytest.mark.parametrize("case", ["response", "backoff", "tie"])
def test_nested_deadline_stops_requests(server, env, case):
    server.fault = sequence(503 if case == "backoff" else "hang")
    execution = time.monotonic() + 10
    settings = env["runtime"] | {"request_seconds": 0.3 if case == "tie" else 2}
    client = runtime.client_for(server.config, settings, execution, "test")
    with pytest.raises(runtime.DeadlineExpired), runtime.deadline_at(execution):
        with runtime.deadline_at(time.monotonic() + 0.3):
            client.get_bytes(object_key="item")
    assert len(server.calls) == 1 and not server.log.exists()


def test_supervised_worker_terminated_during_retry_wait(server, env):
    import select

    server.fault = sequence(503)
    script = """
import os
import sys
import time

from recovery import rotation_runtime as runtime
from steam.ingest.s3_compat import S3CompatibleObjectStoreConfig

def work(deadline, watchdog):
    config = S3CompatibleObjectStoreConfig(sys.argv[1], "bucket", "auto", "test", "test")
    settings = {"private_parent": sys.argv[2], "request_seconds": 1}
    client = runtime.client_for(config, settings, deadline, "test")
    sleep = time.sleep

    def waiting(seconds):
        print(os.getpid(), flush=True)
        sleep(seconds)

    runtime.time.sleep = waiting
    client.get_bytes(object_key="item")
    return 0

raise SystemExit(runtime.supervise(10, work, unknown=3))
"""
    with subprocess.Popen(
        [sys.executable, "-c", script, server.url, str(env["parent"])], stdout=subprocess.PIPE
    ) as process:
        try:
            assert select.select([process.stdout], [], [], 5)[0]
            worker = int(process.stdout.readline())
            process.send_signal(signal.SIGTERM)
            assert process.wait(timeout=5) == 3
            assert not Path(f"/proc/{worker}").exists()
        finally:
            if process.poll() is None:
                process.kill()
    assert len(server.calls) == 1 and not server.log.exists()


@pytest.mark.parametrize("case", [1, 2, 3, "log", "corrupt"])
def test_collection_get_outcome(env, server, monkeypatch, case):
    for idx in range(2):
        add_generation(env, f"sample-{idx}", timedelta(minutes=10 - idx))
    monkeypatch.setattr(time, "sleep", server.waits.append)
    if case == "log":
        monkeypatch.setattr(runtime._A8Client, "_record", fail_record)

    def fault(op):
        if op == "GET":
            path = server.calls[-1][1]
            if case == "corrupt":
                return "corrupt" if path.endswith(".dump") else None
            if case == "log" or sum(call[1] == path for call in server.calls) <= case:
                return 503

    server.fault = fault
    success = case in (1, 2)
    assert wsl.run_collection(collect_input(env)) == (0 if success else 1)
    report = json.loads((env["parent"] / "collection" / "report.json").read_bytes())
    assert report["candidate_set_status"] == ("advisory" if success else "blocked")
    gets = [path for op, path, _ in server.calls if op == "GET"]
    if case == "log":
        assert len(gets) == 1 and server.calls[-1][0] == "GET"
    elif case == "corrupt":
        assert len(gets) == len(set(gets)) == 6 and not server.waits
    else:
        assert len(set(gets)) == (6 if success else 2)
        assert all(gets.count(key) == min(3, case + 1) for key in gets)


@pytest.mark.parametrize("case", ["retry", "log", "lost", 503])
def test_executor_list_recovery_and_delete_boundary(env, collected, server, monkeypatch, case):
    value = execution_input(env, make_plan(env, collected))
    monkeypatch.setattr(time, "sleep", server.waits.append)
    if case == "log":
        monkeypatch.setattr(runtime._A8Client, "_record", fail_record)

    def fault(op):
        if op == "DELETE" and case in ("lost", 503):
            return case
        if op == "LIST" and len(server.calls) > 1 and server.calls[-2][0] == "DELETE":
            return 503

    server.fault = fault
    assert execute.run_execution(value) == (0 if case == "retry" else 3)
    deletes = [path for op, path, _ in server.calls if op == "DELETE"]
    if case == "retry":
        assert len(deletes) == len(set(deletes)) == 6
        assert server.waits == [2] * 6
        assert [row["operation"] for row in log_rows(env, "execution")] == ["LIST"] * 6
    else:
        assert len(deletes) == 1
        assert server.calls[-1][0] == ("LIST" if case == "log" else "DELETE")
        assert server.waits == ([2] if case == "log" else [])
        journal = (env["parent"] / "execution" / "journal.jsonl").read_bytes().splitlines()
        assert json.loads(journal[-1])["status"] == "execution_unknown_no_retry"


def log_rows(env, attempt):
    log = env["parent"] / f"{attempt}.retries.jsonl"
    return [json.loads(line) for line in log.read_bytes().splitlines()]


@pytest.mark.parametrize("existing", [True, False])
def test_legacy_first_list(env, legacy_input, server, monkeypatch, existing):
    value, _ = legacy_input
    attempt = value["attempt_id"]
    path = env["parent"] / f"{attempt}.retries.jsonl"
    if existing:
        path.write_bytes(b"existing")
        with pytest.raises(runtime._LocalFailure):
            legacy.verify_legacy(value)
        assert not server.calls and path.read_bytes() == b"existing"
        return
    monkeypatch.setattr(time, "sleep", server.waits.append)
    server.fault = sequence(503)
    assert legacy.verify_legacy(value) == (1, 0)
    assert server.calls[0] == server.calls[1] and server.calls[0][0] == "LIST"
    assert [row["operation"] for row in log_rows(env, attempt)] == ["LIST"]


def test_invalid_list_xml_and_file_limit_are_terminal(server, client, tmp_path):
    server.fault = sequence("corrupt")
    with pytest.raises(S3CompatibleObjectStoreError):
        client.list_objects_v2_page(prefix=PREFIX)
    dest = tmp_path / "dest"
    dest.mkdir()
    with pytest.raises(S3CompatibleObjectStoreError, match="exceeds"):
        client.get_file(
            object_key="item", destination_path=dest / "output", max_bytes=2, chunk_size=3
        )
    assert not list(dest.iterdir())
    assert len(server.calls) == 2 and not server.waits


def test_retry_log_and_directory_capacity(env, monkeypatch):
    block = 4096
    needed, nodes = runtime.capacity_required(a8.LIMITS, block)
    # Existing receipt plus the retry log and a single concurrent directory.
    blocks = (needed + block - 1) // block + 2 + 1024 * 1024 // block
    capacity = SimpleNamespace(f_frsize=block, f_bavail=blocks, f_favail=nodes + 3)
    monkeypatch.setattr(os, "fstatvfs", lambda fd: capacity)
    runtime.check_capacity(env["parent"], a8.LIMITS)
    capacity.f_bavail -= 1
    with pytest.raises(ValueError):
        runtime.check_capacity(env["parent"], a8.LIMITS)
    capacity.f_bavail += 1
    capacity.f_favail -= 1
    with pytest.raises(ValueError):
        runtime.check_capacity(env["parent"], a8.LIMITS)


@pytest.mark.parametrize("limit", [1_048_577, 5_000_000])
def test_truncated_file_limit(server, client, tmp_path, limit):
    server.body = b"x" * 5_000_000
    directory = tmp_path / "download"
    directory.mkdir()
    dest = directory / "output"
    if limit < len(server.body):
        server.fault = lambda _: "short-second-chunk"
        with pytest.raises((S3CompatibleObjectStoreError, runtime.IncompleteRead)) as failure:
            client.get_file(object_key="item", destination_path=dest, max_bytes=limit)
        assert len(server.calls) == 1 and not server.waits and not server.log.exists()
        assert isinstance(failure.value, S3CompatibleObjectStoreError)
        assert "exceeds" in str(failure.value)
        assert not list(directory.iterdir())
    else:
        server.fault = sequence("short-second-chunk")
        client.get_file(object_key="item", destination_path=dest, max_bytes=limit)
        assert dest.read_bytes() == server.body and list(directory.iterdir()) == [dest]
        assert len(server.calls) == 2 and server.waits == [2]


def wait_for_request_alarm():
    # Let the actual request timer fire while Python is handling the original failure.
    assert signal.getitimer(signal.ITIMER_REAL)[0] > 0
    signal.pause()
    pytest.fail("request alarm did not interrupt the handler")


@pytest.mark.parametrize("case", [errno.ENOSPC, errno.ETIMEDOUT, "limit"])
def test_alarm_during_download_failure(server, env, tmp_path, monkeypatch, case):
    original_open = Path.open

    @contextmanager
    def destination(path, mode):
        with original_open(path, mode) as output:
            if case != "limit":

                def fail(_):
                    raise OSError(case, "synthetic")

                output.write = fail
            try:
                yield output
            except (OSError, S3CompatibleObjectStoreError):
                wait_for_request_alarm()

    monkeypatch.setattr(Path, "open", destination)
    monkeypatch.setattr(time, "sleep", server.waits.append)
    client = runtime.client_for(
        server.config, env["runtime"] | {"request_seconds": 0.3}, time.monotonic() + 10, "test"
    )
    dest = tmp_path / "out"
    expected = S3CompatibleObjectStoreError if case == "limit" else runtime._LocalFailure
    with pytest.raises(expected) as failure:
        client.get_file(
            object_key="item", destination_path=dest, max_bytes=1 if case == "limit" else None
        )
    assert len(server.calls) == 1 and not server.waits and not server.log.exists()
    assert not dest.exists()
    if case == "limit":
        assert "exceeds" in str(failure.value)
    else:
        assert failure.value.__cause__.errno == case


@pytest.mark.parametrize(
    "case",
    ["certificate", "unknown", "connection", "wrapped", 403, 503, KeyboardInterrupt, SystemExit],
)
def test_alarm_during_open_failure(server, env, monkeypatch, case):
    build = runtime.build_opener
    if isinstance(case, int):
        server.fault = sequence(case)

    def opener(*args):
        original = build(*args)

        def interrupted(*args, **kwargs):
            try:
                response = original.open(*args, **kwargs)
                if len(server.calls) > 1:
                    return response
                response.close()
                if case == "certificate":
                    raise URLError(ssl.SSLCertVerificationError())
                if case == "unknown":
                    raise ValueError("unclassified")
                if case == "wrapped":
                    raise TimeoutError() from HTTPError("", 403, "", {}, None)
                if case in (KeyboardInterrupt, SystemExit):
                    raise case()
                raise ConnectionResetError()
            except (Exception, KeyboardInterrupt, SystemExit) as exc:
                if isinstance(exc, HTTPError):
                    exc.close()
                wait_for_request_alarm()

        return SimpleNamespace(open=interrupted)

    monkeypatch.setattr(runtime, "build_opener", opener)
    monkeypatch.setattr(time, "sleep", server.waits.append)
    client = runtime.client_for(
        server.config, env["runtime"] | {"request_seconds": 0.3}, time.monotonic() + 10, "test"
    )
    if case in ("connection", 503):
        assert client.get_bytes(object_key="item") == server.body
        assert len(server.calls) == 2 and server.waits == [2]
    else:
        expected = {
            "certificate": URLError,
            "unknown": ValueError,
            "wrapped": TimeoutError,
            403: S3CompatibleObjectStoreError,
            KeyboardInterrupt: KeyboardInterrupt,
            SystemExit: SystemExit,
        }
        with pytest.raises(expected[case]):
            client.get_bytes(object_key="item")
        assert len(server.calls) == 1 and not server.waits and not server.log.exists()


def inject_teardown_alarm(monkeypatch, server, nested, wait, expire_at=None):
    original_timer = signal.setitimer
    offset = 0

    def monotonic():
        # Expire the request at the first remaining() check after dispatch.
        if nested and server.calls and not offset:
            return time.monotonic() + 3
        return time.monotonic() + offset

    def disarm(which, seconds):
        nonlocal offset
        if seconds == 0 and not offset:
            if nested:
                assert isinstance(sys.exception(), runtime.DeadlineExpired)
            # Advance past the request (or enclosing) deadline exactly at teardown.
            offset = expire_at - time.monotonic() + 1 if expire_at else 3
            signal.raise_signal(signal.SIGALRM)
        return original_timer(which, seconds)

    monkeypatch.setattr(runtime, "time", SimpleNamespace(monotonic=monotonic, sleep=wait))
    monkeypatch.setattr(signal, "setitimer", disarm)


@pytest.mark.parametrize("timing", ["ordinary", "alarm", "nested"])
@pytest.mark.parametrize("kind", ["valid", "oversized", "xml", "bucket", "prefix", "bytes", "file"])
def test_completed_response(server, client, env, monkeypatch, tmp_path, timing, kind):
    if timing != "ordinary":
        inject_teardown_alarm(monkeypatch, server, timing == "nested", server.waits.append)
    if kind == "xml":
        env["transport"].edit_page = lambda xml, token: "<broken"
    elif kind == "bucket":
        env["transport"].edit_page = lambda xml, token: xml.replace("bucket", "other")
    elif kind == "prefix":
        env["transport"].edit_page = lambda xml, token: xml.replace(PREFIX, "other/")

    with runtime.deadline_at(client.deadline):
        if kind == "bytes":
            assert client.get_bytes(object_key="item") == server.body
        elif kind == "file":
            dest = tmp_path / "out"
            client.get_file(object_key="item", destination_path=dest)
            assert dest.read_bytes() == server.body and dest.stat().st_nlink == 1
        elif kind == "valid":
            assert client.list_objects_v2_page(prefix=PREFIX).objects == ()
        else:
            with pytest.raises(S3CompatibleObjectStoreError, match="list_objects_v2_page failed"):
                client.list_objects_v2_page(
                    prefix=PREFIX, max_response_bytes=10 if kind == "oversized" else 4096
                )
        assert runtime._active_deadline == client.deadline
    assert len(server.calls) == 1 and not server.waits and not server.log.exists()


@pytest.mark.parametrize("timing", ["alarm", "nested", "cause"])
@pytest.mark.parametrize("failure", [KeyboardInterrupt, SystemExit, ValueError])
def test_completed_response_teardown_failure(server, client, monkeypatch, failure, timing):
    original_exit = HTTPResponse.__exit__
    error = failure()

    def interrupted_exit(response, *args):
        original_exit(response, *args)
        if timing == "cause":
            # The immediate context is a timeout, but the explicit cause is not.
            try:
                runtime.remaining(runtime._active_deadline)
            except runtime.DeadlineExpired:
                raise runtime.DeadlineExpired() from error
        try:
            raise error
        except failure:
            if timing == "nested":
                runtime.remaining(runtime._active_deadline)
            raise

    monkeypatch.setattr(HTTPResponse, "__exit__", interrupted_exit)
    inject_teardown_alarm(monkeypatch, server, timing != "alarm", server.waits.append)
    with runtime.deadline_at(client.deadline), pytest.raises(failure) as caught:
        client.get_bytes(object_key="item")
    assert caught.value is error
    assert len(server.calls) == 1 and not server.waits and not server.log.exists()


@pytest.mark.parametrize("scope", ["execution", "lock"])
@pytest.mark.parametrize(
    "case", ["retry", "expired", "expired-terminal", "nested-retry", "nested-expired"]
)
def test_alarm_during_timer_restoration(server, env, monkeypatch, scope, case):
    nested = case.startswith("nested-")
    expire = case not in ("retry", "nested-retry")
    if case == "expired-terminal":
        server.fault = sequence(403)
    execution = time.monotonic() + 30
    outer = execution if scope == "execution" else execution - 15
    client = runtime.client_for(server.config, env["runtime"], execution, "test")
    previous_handler = signal.getsignal(signal.SIGALRM)
    snapshots = []
    if case == "retry":
        server.fault = sequence("short")
    elif case == "nested-retry":
        # Interrupt consumption before the GET has completed.
        read = runtime._GetResponse.read

        def interrupted_read(response, *args):
            runtime.remaining(runtime._active_deadline)
            return read(response, *args)

        monkeypatch.setattr(runtime._GetResponse, "read", interrupted_read)

    def snapshot(deadline):
        assert runtime._active_deadline == deadline
        assert signal.getsignal(signal.SIGALRM) is runtime._alarm
        timer = signal.getitimer(signal.ITIMER_REAL)[0]
        assert timer > 0
        assert runtime.time.monotonic() + timer == pytest.approx(deadline, abs=0.05)
        snapshots.append(timer)

    def wait(delay):
        server.waits.append(delay)
        snapshot(outer)

    inject_teardown_alarm(monkeypatch, server, nested, wait, outer if expire else None)
    expected = pytest.raises(runtime.DeadlineExpired) if expire else nullcontext()
    with expected, runtime.deadline_at(execution):
        with runtime.deadline_at(outer) if scope == "lock" else nullcontext():
            if expire:
                with pytest.raises(runtime.DeadlineExpired):
                    client.get_bytes(object_key="item")
                assert runtime._active_deadline == outer
                assert len(server.calls) == 1 and not server.waits and not server.log.exists()
                assert signal.getitimer(signal.ITIMER_REAL)[0] == 0
            else:
                assert client.get_bytes(object_key="item") == server.body
                snapshot(outer)
                assert len(snapshots) == 2 and server.waits == [2] and len(server.calls) == 2
        if scope == "lock":
            snapshot(execution)
    assert signal.getsignal(signal.SIGALRM) == previous_handler
    assert signal.getitimer(signal.ITIMER_REAL)[0] == 0


def test_unlink_after_link_failure_stops_client(server, client, tmp_path, monkeypatch):
    dest = tmp_path / "output"

    def fail(path, **kwargs):
        assert path != dest and dest.samefile(path)
        raise OSError(errno.EIO, "synthetic")

    monkeypatch.setattr(Path, "unlink", fail)
    with pytest.raises(runtime._LocalFailure):
        client.get_file(object_key="item", destination_path=dest)
    assert dest.stat().st_nlink == 2 and dest.read_bytes() == server.body
    with pytest.raises(runtime._LocalFailure):
        client.list_objects_v2_page(prefix=PREFIX)
    with pytest.raises(runtime._LocalFailure):
        client.get_bytes(object_key="item")
    assert len(server.calls) == 1 and not server.waits and not server.log.exists()
