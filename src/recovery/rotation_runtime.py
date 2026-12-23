"""Private execution inputs and bounded runtime checks for the A8 one-shot tools."""

from __future__ import annotations

import ctypes
import errno
import hashlib
import json
import os
import re
import select
import signal
import socket
import ssl
import stat
import sys
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, fields
from datetime import UTC, datetime, timedelta
from http.client import IncompleteRead, RemoteDisconnected
from io import BytesIO
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, HTTPSHandler, ProxyHandler, build_opener

from recovery.postgres_artifact import _parse_utc_timestamp
from recovery.r2_activation import _normalize_endpoint, load_recovery_r2_config
from recovery.rotation_collect import (
    PREFIX,
    CollectionLimits,
    _directory,
    _identity,
    _unique_object,
)
from recovery.rotation_dryrun import MilestonePin, PinSnapshot
from recovery.rotation_once import _ancestors, _run, _trusted, capacity_required
from steam.ingest.s3_compat import S3CompatibleObjectStoreClient

RETRY_LOG_BYTES = 1024 * 1024
INPUT_BYTES = 65536
ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
HEX = re.compile(r"[0-9a-f]{64}\Z")
BUCKET = re.compile(r"[a-z0-9][a-z0-9-]{1,61}[a-z0-9]\Z")
CREDENTIAL_KEYS = {
    "PMTS_RECOVERY_R2_" + suffix
    for suffix in ("ENDPOINT_URL", "BUCKET", "REGION", "ACCESS_KEY_ID", "SECRET_ACCESS_KEY")
}
GIT_ENV = {
    "PATH": "/usr/bin:/bin",
    "LANG": "C.UTF-8",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_OPTIONAL_LOCKS": "0",
}


class DeadlineExpired(BaseException):
    """Unwind even verifier and collector handlers that report ordinary request failures."""


def require(condition: bool) -> None:
    if not condition:
        raise ValueError("invalid recovery rotation state")


def fields_exact(value: object, *names: str) -> None:
    require(isinstance(value, dict) and set(value) == set(names))


def decode(payload: str | bytes) -> dict:
    def reject_constant(_value):
        raise ValueError("invalid JSON constant")

    value = json.loads(payload, object_pairs_hook=_unique_object, parse_constant=reject_constant)
    require(isinstance(value, dict))
    return value


def canonical(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def digest(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def pattern(value: object, regex) -> None:
    require(isinstance(value, str) and re.fullmatch(regex, value) is not None)


def integer(value: object, minimum: int, maximum: int | None = None) -> None:
    require(type(value) is int and value >= minimum and (maximum is None or value <= maximum))


def reference(value: object) -> None:
    require(
        isinstance(value, str)
        and 0 < len(value) <= 2048
        and value.isascii()
        and all(33 <= ord(c) <= 126 for c in value)
    )


def human_reference(value: object) -> None:
    pattern(
        value,
        r"https://github\.com/cbbsjj0314/picking-my-time-sink/pull/[1-9][0-9]*"
        r"#(?:issuecomment-|pullrequestreview-)[1-9][0-9]*",
    )


def timestamp(value: object) -> datetime:
    parsed = _parse_utc_timestamp(value)
    require(parsed is not None)
    return parsed


def lexical(value: object) -> Path:
    require(isinstance(value, str) and "\x00" not in value)
    path = Path(value)
    require(path.is_absolute() and str(path) == value and path.anchor == "/")
    require(".." not in path.parts and path != Path("/"))
    return path


def separate(first: Path, second: Path) -> None:
    require(not first.is_relative_to(second) and not second.is_relative_to(first))


def pins_from(value: dict) -> PinSnapshot:
    fields_exact(value, "authority_ref", "confirmed", "pins")
    human_reference(value["authority_ref"])
    require(value["confirmed"] is True and isinstance(value["pins"], list))
    pins = {}
    for row in value["pins"]:
        fields_exact(row, "generation_id", "manifest_sha256")
        pattern(row["generation_id"], ID)
        pattern(row["manifest_sha256"], HEX)
        require(row["generation_id"] not in pins)
        pins[row["generation_id"]] = MilestonePin(**row)
    return PinSnapshot(value["authority_ref"], True, tuple(pins[key] for key in sorted(pins)))


def normalized_pins(value: dict) -> dict:
    return decode(canonical(asdict(pins_from(value))))


def limits_from(value: dict) -> CollectionLimits:
    fields_exact(value, *(field.name for field in fields(CollectionLimits)))
    limits = CollectionLimits(**value)
    limits.validate()
    return limits


def validate_bindings(value: dict) -> None:
    fields_exact(value, "revision", "recovery_root", "lock_path", "lock_identity", "target")
    pattern(value["revision"], r"[0-9a-f]{40}")
    root, lock = lexical(value["recovery_root"]), lexical(value["lock_path"])
    require(not any(lock.is_relative_to(root / name) for name in ("completed", "staging")))
    require(isinstance(value["lock_identity"], list) and len(value["lock_identity"]) == 2)
    for number in value["lock_identity"]:
        integer(number, 0)
    target = value["target"]
    fields_exact(target, "endpoint", "bucket", "key_root")
    require(target["endpoint"] == _normalize_endpoint(target["endpoint"]))
    pattern(target["bucket"], BUCKET)
    require(target["key_root"] == PREFIX)


def validate_runtime(value: dict) -> None:
    fields_exact(
        value,
        "code_root",
        "uid",
        "gid",
        "supplementary_gids",
        "reader_env",
        "private_parent",
        "request_seconds",
        "schedule",
        "limits",
    )
    for key in ("code_root", "reader_env", "private_parent"):
        lexical(value[key])
    integer(value["uid"], 1)
    integer(value["gid"], 1)
    groups = value["supplementary_gids"]
    require(isinstance(groups, list))
    for group in groups:
        integer(group, 1)
    require(groups == sorted(set(groups)))
    integer(value["request_seconds"], 1, 3600)
    limits_from(value["limits"])
    schedule = value["schedule"]
    fields_exact(schedule, "authority_ref", "utc_slots", "valid_until_utc", "guard_seconds")
    reference(schedule["authority_ref"])
    timestamp(schedule["valid_until_utc"])
    integer(schedule["guard_seconds"], 1, 3600)
    slots = schedule["utc_slots"]
    require(isinstance(slots, list) and 1 <= len(slots) <= 24)
    for slot in slots:
        pattern(slot, r"(?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]")
    require(slots == sorted(set(slots)))


def schedule_window(schedule: dict, remaining: float, now: datetime | None = None) -> None:
    now = now or datetime.now(UTC)
    finish = now + timedelta(seconds=remaining + schedule["guard_seconds"])
    require(finish < timestamp(schedule["valid_until_utc"]))
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    guard = timedelta(seconds=schedule["guard_seconds"])
    for day in (-1, 0, 1):
        for slot in schedule["utc_slots"]:
            hour, minute, second = map(int, slot.split(":"))
            occurrence = midnight + timedelta(days=day, hours=hour, minutes=minute, seconds=second)
            require(not (now - guard <= occurrence <= finish))


def trusted_path(path: Path, uid: int, *, file: bool = False) -> os.stat_result:
    for ancestor in reversed(path.parents):
        value = ancestor.lstat()
        require(stat.S_ISDIR(value.st_mode) and value.st_uid in (0, uid))
        require(not value.st_mode & 0o022)
    value = path.lstat()
    require(stat.S_ISREG(value.st_mode) if file else stat.S_ISDIR(value.st_mode))
    require(value.st_uid in (0, uid) and not value.st_mode & 0o022)
    return value


def private_directory(path: Path, uid: int) -> None:
    value = trusted_path(path, uid)
    require(value.st_uid == uid and stat.S_IMODE(value.st_mode) == 0o700)


def private_file(path: Path, uid: int, maximum: int) -> bytes:
    before = trusted_path(path, uid, file=True)
    require(before.st_uid == uid and stat.S_IMODE(before.st_mode) == 0o600 and before.st_nlink == 1)
    with _directory(path.parent) as parent_fd:
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent_fd)
        with os.fdopen(fd, "rb") as source:
            require(_identity(os.fstat(fd)) == _identity(before))
            data = source.read(maximum + 1)
            require(len(data) <= maximum and _identity(os.fstat(fd)) == _identity(before))
            require(
                _identity(os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False))
                == _identity(before)
            )
    return data


def write_private(path: Path, payload: bytes) -> None:
    with _directory(path.parent) as parent_fd:
        fd = os.open(
            path.name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
            dir_fd=parent_fd,
        )
        with os.fdopen(fd, "wb") as output:
            output.write(payload)
            output.flush()
            os.fsync(fd)
        os.fsync(parent_fd)


def credentials(path: Path, uid: int, target: dict):
    values = {}
    for line in private_file(path, uid, INPUT_BYTES).decode().splitlines():
        key, separator, value = line.partition("=")
        require(separator == "=" and key in CREDENTIAL_KEYS and key not in values)
        require(bool(value) and all(33 <= ord(c) <= 126 and c not in "'\"\x60$\\" for c in value))
        values[key] = value
    require(set(values) == CREDENTIAL_KEYS)
    config = load_recovery_r2_config(values)
    require(values["PMTS_RECOVERY_R2_ENDPOINT_URL"] == target["endpoint"])
    require(config.endpoint_url == target["endpoint"] and config.bucket == target["bucket"])
    require(config.region == "auto" and config.key_prefix == "" and config.verify_tls)
    return config


def check_checkout(code: Path, revision: str) -> None:
    _ancestors(code)
    _trusted(code, directory=True)
    for parent, dirs, files in os.walk(code, followlinks=False):
        for name in dirs:
            _trusted(Path(parent) / name, directory=True)
        for name in files:
            _trusted(Path(parent) / name)
    _trusted(code / ".git", directory=True)
    git = [
        "/usr/bin/git",
        "--no-replace-objects",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "safe.directory=" + str(code),
        "-C",
        str(code),
    ]
    require(_run(git + ["rev-parse", "--show-toplevel"], env=GIT_ENV) == str(code))
    require(_run(git + ["rev-parse", "HEAD"], env=GIT_ENV) == revision)
    require(not _run(git + ["status", "--porcelain", "-uall", "--ignored"], env=GIT_ENV))
    require(
        all(
            line.startswith("H ")
            for line in _run(git + ["ls-files", "-v"], env=GIT_ENV).splitlines()
        )
    )
    require(not (code / ".git/objects/info/alternates").exists())
    require(Path(__file__) == code / "src/recovery/rotation_runtime.py")


def check_lock(bindings: dict, uid: int, fd: int | None = None) -> None:
    entry = trusted_path(Path(bindings["lock_path"]), uid, file=True)
    require(entry.st_uid == uid and stat.S_IMODE(entry.st_mode) == 0o600 and entry.st_nlink == 1)
    require([entry.st_dev, entry.st_ino] == bindings["lock_identity"])
    if fd is not None:
        opened = os.fstat(fd)
        require((entry.st_dev, entry.st_ino) == (opened.st_dev, opened.st_ino))


def runtime_preflight(runtime: dict, bindings: dict) -> Path:
    require(
        (os.getuid(), os.geteuid(), os.getgid(), os.getegid())
        == (
            runtime["uid"],
            runtime["uid"],
            runtime["gid"],
            runtime["gid"],
        )
    )
    require(sorted(set(os.getgroups())) == runtime["supplementary_gids"])
    code, parent = Path(runtime["code_root"]), Path(runtime["private_parent"])
    recovery_root = Path(bindings["recovery_root"])
    private_directory(parent, runtime["uid"])
    for first, second in ((code, parent), (code, recovery_root), (parent, recovery_root)):
        separate(first, second)
    for source in (runtime["reader_env"], bindings["lock_path"]):
        separate(parent, Path(source))
        separate(code, Path(source))
    separate(recovery_root, Path(runtime["reader_env"]))
    trusted_path(recovery_root, runtime["uid"])
    check_checkout(code, bindings["revision"])
    check_lock(bindings, runtime["uid"])
    return parent


def check_capacity(parent: Path, limits: CollectionLimits, *, capture_count: int = 0) -> None:
    with _directory(parent) as fd:
        capacity = os.fstatvfs(fd)
    block = capacity.f_frsize
    needed, nodes = capacity_required(limits, block)
    # Reserve the retry log and one concurrent private download directory.
    needed += RETRY_LOG_BYTES + block
    nodes += 2
    # Legacy captures can outnumber local entries. Each extra capture has four nodes.
    extra_nodes = 1 + 4 * max(0, capture_count - limits.max_local_entries)
    require(capacity.f_bavail * block >= needed + extra_nodes * block)
    require(capacity.f_favail >= nodes + extra_nodes)


def remaining(deadline: float) -> float:
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise DeadlineExpired()
    return seconds


def _alarm(_signum, _frame) -> None:
    raise DeadlineExpired()


# ITIMER_REAL and its handler belong to the single-threaded worker.
_active_deadline = float("inf")


@contextmanager
def deadline_at(deadline: float) -> Iterator[None]:
    global _active_deadline
    previous_deadline = _active_deadline
    deadline = min(previous_deadline, deadline)
    previous_handler = signal.signal(signal.SIGALRM, _alarm)
    started = time.monotonic()
    previous_timer = signal.getitimer(signal.ITIMER_REAL)[0]
    restore_at = previous_deadline
    if previous_timer:
        restore_at = min(restore_at, started + previous_timer)

    def restore():
        global _active_deadline
        signal.setitimer(signal.ITIMER_REAL, 0)
        _active_deadline = previous_deadline
        signal.signal(signal.SIGALRM, previous_handler)
        if restore_at != float("inf"):
            signal.setitimer(signal.ITIMER_REAL, max(0, restore_at - time.monotonic()))

    try:
        _active_deadline = deadline
        signal.setitimer(signal.ITIMER_REAL, remaining(min(deadline, restore_at)))
        yield
        remaining(deadline)
    finally:
        try:
            restore()
        except DeadlineExpired:
            # A one-shot alarm can arrive during teardown, even before disarming.
            restore()
            raise


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class _GetResponse:
    def __init__(self, response):
        self.response = response
        self.status = response.status
        self.read_error = None
        self.incomplete = None

    def read(self, size=-1):
        if self.incomplete is not None:
            return b""
        # HTTPResponse.length tracks the remaining framed bytes, including across chunks.
        length = self.response.length
        try:
            data = self.response.read() if size < 0 else self.response.read(size)
            if length is not None:
                expected = length if size < 0 else min(size, length)
                if len(data) < expected:
                    # Let the shared client enforce its byte limit on this chunk first.
                    self.incomplete = IncompleteRead(data, expected - len(data))
            return data
        except DeadlineExpired as alarm:
            self.read_error = alarm.__context__
            raise
        except OSError as exc:
            self.read_error = exc
            raise


class _LocalFailure(Exception):
    """Local failures must never inherit retry eligibility from a network exception."""


def _empty_http_error(exc: HTTPError) -> HTTPError:
    # The shared client reads error bodies after leaving this deadline.
    exc.close()
    return HTTPError(exc.url, exc.code, exc.msg, exc.headers, BytesIO())


def _interrupted_failure(alarm: DeadlineExpired) -> BaseException | None:
    # Only unwrap overlapping alarms. Keep other exceptions intact for classification.
    pending = [alarm]
    seen = set()
    failure = None
    while pending:
        exc = pending.pop()
        if isinstance(exc, DeadlineExpired):
            if id(exc) not in seen:
                seen.add(id(exc))
                pending.extend(e for e in (exc.__context__, exc.__cause__) if e is not None)
        elif not isinstance(exc, Exception):
            return exc
        elif failure is None:
            failure = exc
    return failure


def bounded_transport(request_seconds: int, deadline: float):
    @contextmanager
    def transport(request, *, context):
        enclosing = _active_deadline
        outer = min(deadline, enclosing)
        request_deadline = min(outer, time.monotonic() + request_seconds)
        is_get = request.get_method() == "GET"
        checked = None
        completed = False
        try:
            with deadline_at(request_deadline):
                opener = build_opener(
                    ProxyHandler({}), _NoRedirect(), HTTPSHandler(context=context)
                )
                try:
                    response = opener.open(request, timeout=remaining(request_deadline))
                except HTTPError as exc:
                    if not is_get:
                        raise
                    raise _empty_http_error(exc) from None
                with response:
                    if not is_get:
                        yield response
                        return
                    require(response.status == 200)
                    checked = _GetResponse(response)
                    try:
                        yield checked
                    except OSError as exc:
                        # get_file opens, writes and closes the destination inside this block.
                        if exc is not checked.read_error:
                            raise _LocalFailure() from exc
                        raise
                    if checked.incomplete is not None:
                        raise checked.incomplete
                    completed = True
            return
        except DeadlineExpired as alarm:
            if request_deadline == outer:
                raise
            remaining(outer)
            if not is_get:
                raise TimeoutError("recovery request timed out") from None
            if _active_deadline != enclosing:
                raise
            failure = _interrupted_failure(alarm)
            if failure is None:
                if completed:
                    # LIST still has to validate the received page outside the transport.
                    return
                raise TimeoutError("recovery request timed out") from None

        # Re-raise outside the alarm handler to preserve the original HTTP cause/context.
        if isinstance(failure, HTTPError):
            raise _empty_http_error(failure) from failure
        if (
            checked is not None
            and isinstance(failure, OSError)
            and failure is not checked.read_error
        ):
            raise _LocalFailure() from failure
        raise failure

    return transport


def _classification(error: Exception) -> str | None:
    pending = [error]
    seen = set()
    status = None
    transient = None
    while pending:
        exc = pending.pop()
        if id(exc) in seen:
            continue
        seen.add(id(exc))
        if isinstance(exc, _LocalFailure):
            return None
        if isinstance(exc, HTTPError):
            if status is None:
                status = exc.code
        elif isinstance(exc, URLError):
            if isinstance(exc.reason, BaseException):
                pending.append(exc.reason)
        elif isinstance(
            exc,
            RemoteDisconnected | IncompleteRead | ConnectionError | TimeoutError | ssl.SSLEOFError,
        ):
            transient = "connection"
        elif isinstance(exc, OSError) and exc.errno in (
            socket.EAI_AGAIN,
            errno.ENETUNREACH,
            errno.EHOSTUNREACH,
            errno.ENETDOWN,
        ):
            transient = "network"
        pending.extend(cause for cause in (exc.__context__, exc.__cause__) if cause is not None)
    if status is not None:
        return f"http_{status}" if status in (429, 500, 502, 503, 504) else None
    return transient


def _require_absent(path: Path):
    try:
        path.lstat()
    except FileNotFoundError:
        return
    raise FileExistsError()


class _A8Client(S3CompatibleObjectStoreClient):
    def __init__(self, config, runtime, deadline, log_path):
        super().__init__(config, transport=bounded_transport(runtime["request_seconds"], deadline))
        self.deadline = deadline
        self.log_path = log_path
        self.log_identity = None
        self.failed = False
        with self._local_io():
            _require_absent(log_path)

    def _record(self, operation, classification):
        record = {
            "utc": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "operation": operation,
            "classification": classification,
        }
        line = canonical(record) + b"\n"
        with _directory(self.log_path.parent) as parent:
            flags = os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK
            if self.log_identity is None:
                flags |= os.O_CREAT | os.O_EXCL
            fd = os.open(self.log_path.name, flags, 0o600, dir_fd=parent)
            with os.fdopen(fd, "ab", buffering=0) as output:
                info = os.fstat(fd)
                require(stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o600)
                require(info.st_nlink == 1 and info.st_size + len(line) < RETRY_LOG_BYTES)
                if self.log_identity is not None:
                    require(_identity(info) == self.log_identity)
                require(output.write(line) == len(line))
                os.fsync(fd)
                self.log_identity = _identity(os.fstat(fd))
            os.fsync(parent)

    @contextmanager
    def _local_io(self, *, fatal=False):
        try:
            yield
        except Exception as exc:
            if fatal:
                self.failed = True
            raise _LocalFailure() from exc

    def _retry(self, operation, request):
        deadline = min(self.deadline, _active_deadline)
        if self.failed:
            raise _LocalFailure()
        delays = iter((2, 5))
        while True:
            remaining(deadline)
            try:
                return request()
            except Exception as exc:
                remaining(deadline)
                classification = _classification(exc)
                delay = next(delays, None)
                if classification is None or delay is None:
                    raise

            # Keep the previous exception out of the next attempt's context.
            time.sleep(min(delay, remaining(deadline)))
            remaining(deadline)
            with self._local_io(fatal=True):
                self._record(operation, classification)

    def list_objects_v2_page(self, **kwargs):
        page = super().list_objects_v2_page
        return self._retry("LIST", lambda: page(**kwargs))

    def get_bytes(self, **kwargs):
        get = super().get_bytes
        return self._retry("GET", lambda: get(**kwargs))

    def get_file(self, *, destination_path, **kwargs):
        get = super().get_file

        def download():
            with self._local_io():
                _require_absent(destination_path)
                directory = Path(tempfile.mkdtemp(dir=destination_path.parent))
                partial = directory / "partial"
            try:
                get(destination_path=partial, **kwargs)
                with self._local_io():
                    os.link(partial, destination_path)
            finally:
                with self._local_io(fatal=True):
                    partial.unlink(missing_ok=True)
                    directory.rmdir()
            with self._local_io():
                require(destination_path.lstat().st_nlink == 1)

        self._retry("GET", download)


def client_for(config, runtime: dict, deadline: float, attempt_id: str):
    path = Path(runtime["private_parent"]) / f"{attempt_id}.retries.jsonl"
    return _A8Client(config, runtime, deadline, path)


@contextmanager
def private_workspace(parent: Path):
    previous_tempdir = tempfile.tempdir
    previous_umask = os.umask(0o077)
    tempfile.tempdir = str(parent)
    try:
        yield
    finally:
        tempfile.tempdir = previous_tempdir
        os.umask(previous_umask)


def read_stdin() -> dict:
    with deadline_at(time.monotonic() + 30):
        payload = sys.stdin.buffer.read(INPUT_BYTES + 1)
        require(len(payload) <= INPUT_BYTES)
        return decode(payload.decode("utf-8", errors="strict"))


_STOP_SIGNALS = {signal.SIGTERM, signal.SIGINT, signal.SIGHUP}
_PR_SET_PDEATHSIG = 1


@contextmanager
def supervisor_signals():
    mask = signal.pthread_sigmask(signal.SIG_BLOCK, _STOP_SIGNALS)
    handlers = {sig: signal.getsignal(sig) for sig in _STOP_SIGNALS | {signal.SIGCHLD}}
    reader, writer = os.pipe2(os.O_NONBLOCK | os.O_CLOEXEC)
    previous_wakeup = signal.set_wakeup_fd(writer, warn_on_full_buffer=False)
    try:
        signal.signal(signal.SIGCHLD, signal.SIG_DFL)
        for sig in _STOP_SIGNALS:
            signal.signal(sig, lambda *_: None)
        yield reader, writer, mask
    finally:
        signal.pthread_sigmask(signal.SIG_BLOCK, _STOP_SIGNALS)
        signal.set_wakeup_fd(previous_wakeup)
        os.close(reader)
        os.close(writer)
        for sig, handler in handlers.items():
            signal.signal(sig, handler)
        for sig in signal.sigpending() & _STOP_SIGNALS:
            signal.sigwait({sig})
        signal.pthread_sigmask(signal.SIG_SETMASK, mask)


def run_supervised_worker(parent, reader, writer, stop_reader, stop_writer, mask, deadline, work):
    exit_code = 1
    try:
        # SIGKILL covers loss of the supervisor even while the worker is in a blocking call.
        libc = ctypes.CDLL(None, use_errno=True)
        libc.prctl.argtypes = [ctypes.c_int] + [ctypes.c_ulong] * 4
        require(libc.prctl(_PR_SET_PDEATHSIG, signal.SIGKILL, 0, 0, 0) == 0)
        require(os.getppid() == parent)
        signal.set_wakeup_fd(-1)
        for fd in (reader, stop_reader, stop_writer):
            os.close(fd)
        for sig in _STOP_SIGNALS:
            signal.signal(sig, signal.SIG_DFL)
        signal.pthread_sigmask(signal.SIG_SETMASK, mask - _STOP_SIGNALS)

        def lock_watchdog(lock_deadline: float) -> None:
            os.write(writer, f"L{lock_deadline}\n".encode())

        code = work(deadline, lock_watchdog)
        os.write(writer, f"S{code}\n".encode())
        exit_code = 0
    finally:
        os._exit(exit_code)


def worker_result(reader, stop_reader, deadline, unknown):
    status, lock_deadline = None, deadline
    pending = b""
    while True:
        timeout = remaining(lock_deadline)
        ready, _, _ = select.select([reader, stop_reader], [], [], timeout)
        require(reader in ready and stop_reader not in ready)
        chunk = os.read(reader, 256)
        if not chunk:
            require(not pending and status is not None)
            return status
        pending += chunk
        while b"\n" in pending:
            line, pending = pending.split(b"\n", 1)
            require(status is None)
            if line.startswith(b"L"):
                lock_deadline = float(line[1:])
                require(0 < lock_deadline <= deadline)
            else:
                require(
                    line.startswith(b"S")
                    and line[1:] in {str(i).encode() for i in range(unknown + 1)}
                )
                status = int(line[1:])
        require(len(pending) <= 64)


def reap_worker(pid, deadline, stop_reader=None):
    while True:
        if stop_reader is not None:
            require(not select.select([stop_reader], [], [], 0)[0])
        waited, status = os.waitpid(pid, os.WNOHANG)
        if waited == pid:
            return status
        time.sleep(min(0.01, remaining(deadline)))


def terminate_worker(pid):
    try:
        waited, _ = os.waitpid(pid, os.WNOHANG)
        if waited == pid:
            return
    except ChildProcessError:
        return
    except OSError:
        pass
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    reap_worker(pid, time.monotonic() + 2)


def supervise(seconds: int, work, *, unknown: int) -> int:
    """Return a result only after receiving a valid status and confirming worker exit."""
    integer(seconds, 1, 14400)
    deadline = time.monotonic() + seconds
    pid = None
    forked = False
    try:
        with supervisor_signals() as (stop_reader, stop_writer, mask):
            parent = os.getpid()
            reader, writer = os.pipe()
            try:
                pid = os.fork()
            except BaseException:
                os.close(reader)
                os.close(writer)
                raise
            if pid == 0:
                run_supervised_worker(
                    parent, reader, writer, stop_reader, stop_writer, mask, deadline, work
                )
            forked = True

            try:
                os.close(writer)
                signal.pthread_sigmask(signal.SIG_SETMASK, mask - _STOP_SIGNALS)
                code = worker_result(reader, stop_reader, deadline, unknown)
                status = reap_worker(pid, deadline, stop_reader)
                pid = None
                require(os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0)
                require(not select.select([stop_reader], [], [], 0)[0])
                return code
            finally:
                try:
                    os.close(reader)
                finally:
                    if pid is not None:
                        try:
                            terminate_worker(pid)
                        except (Exception, DeadlineExpired, KeyboardInterrupt):
                            pass
    except (Exception, DeadlineExpired, KeyboardInterrupt):
        if forked:
            return unknown
        raise
