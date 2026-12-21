"""Private execution inputs and bounded runtime checks for the A8 one-shot tools."""

from __future__ import annotations

import hashlib
import json
import os
import re
import select
import signal
import stat
import sys
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, fields
from datetime import UTC, datetime, timedelta
from pathlib import Path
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


def check_capacity(parent: Path, limits: CollectionLimits) -> None:
    with _directory(parent) as fd:
        capacity = os.fstatvfs(fd)
    block = capacity.f_frsize
    needed, nodes = capacity_required(limits, block)
    # The A7 budget covers the payload copies. Leave another block and inode for the receipt.
    require(capacity.f_bavail * block >= needed + block and capacity.f_favail >= nodes + 1)


def remaining(deadline: float) -> float:
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise DeadlineExpired()
    return seconds


def _alarm(_signum, _frame) -> None:
    raise DeadlineExpired()


@contextmanager
def deadline_at(deadline: float) -> Iterator[None]:
    previous_handler = signal.signal(signal.SIGALRM, _alarm)
    previous_timer = signal.getitimer(signal.ITIMER_REAL)[0]
    started = time.monotonic()
    try:
        seconds = remaining(deadline)
        signal.setitimer(
            signal.ITIMER_REAL, min(previous_timer, seconds) if previous_timer else seconds
        )
        yield
        remaining(deadline)
    finally:
        elapsed = time.monotonic() - started
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous_handler)
        if previous_timer:
            signal.setitimer(signal.ITIMER_REAL, max(0.000001, previous_timer - elapsed))


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def bounded_transport(request_seconds: int, deadline: float):
    @contextmanager
    def transport(request, *, context):
        request_deadline = min(deadline, time.monotonic() + request_seconds)
        try:
            with deadline_at(request_deadline):
                opener = build_opener(
                    ProxyHandler({}), _NoRedirect(), HTTPSHandler(context=context)
                )
                with opener.open(request, timeout=remaining(request_deadline)) as response:
                    if request.get_method() == "GET":
                        require(response.status == 200)
                    yield response
        except DeadlineExpired:
            remaining(deadline)
            raise TimeoutError("recovery request timed out") from None

    return transport


def client_for(config, runtime: dict, deadline: float):
    return S3CompatibleObjectStoreClient(
        config, transport=bounded_transport(runtime["request_seconds"], deadline)
    )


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
        return decode(payload)


def supervise(seconds: int, work, *, unknown: int) -> int:
    """Stop the one-shot worker even if a blocking syscall delays Python's alarm."""
    integer(seconds, 1, 14400)
    deadline = time.monotonic() + seconds
    reader, writer = os.pipe()
    try:
        pid = os.fork()
    except OSError:
        os.close(reader)
        os.close(writer)
        raise
    if pid == 0:
        os.close(reader)

        def lock_watchdog(lock_deadline: float) -> None:
            os.write(writer, f"L{lock_deadline}\n".encode())

        try:
            code = work(deadline, lock_watchdog)
            os.write(writer, f"S{code}\n".encode())
        except (Exception, DeadlineExpired, KeyboardInterrupt):
            pass
        finally:
            os._exit(0)
    os.close(writer)
    status, lock_deadline = None, deadline
    pending = b""
    try:
        while True:
            timeout = remaining(min(deadline, lock_deadline))
            if not select.select([reader], [], [], timeout)[0]:
                break
            chunk = os.read(reader, 256)
            if not chunk:
                break
            pending += chunk
            while b"\n" in pending:
                line, pending = pending.split(b"\n", 1)
                if line.startswith(b"L"):
                    lock_deadline = float(line[1:])
                elif line.startswith(b"S"):
                    status = int(line[1:])
        if status is not None:
            os.waitpid(pid, 0)
            return status
    except (DeadlineExpired, KeyboardInterrupt):
        pass
    finally:
        os.close(reader)
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    os.waitpid(pid, os.WNOHANG)
    return unknown
