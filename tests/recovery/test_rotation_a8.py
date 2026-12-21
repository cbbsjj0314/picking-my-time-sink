from __future__ import annotations

import copy
import json
import os
import signal
import stat
import subprocess
import sys
import textwrap
import time
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import unquote, urlsplit

import pytest
from test_rotation_collect import Response, Transport, generation

from recovery import rotation_execute as execute
from recovery import rotation_legacy as legacy
from recovery import rotation_plan as plan
from recovery import rotation_runtime as runtime
from recovery import rotation_wsl as wsl
from recovery.rotation_collect import PREFIX, CollectionLimits
from recovery.scheduled_backup import RecoveryRunLock, ScheduledBackupError
from steam.ingest.s3_compat import S3CompatibleObjectStoreClient

APPROVAL = "https://github.com/cbbsjj0314/picking-my-time-sink/pull/1#issuecomment-1"
PINS = {"confirmed": True, "authority_ref": APPROVAL, "pins": []}
LIMITS = CollectionLimits(30, 1024, 100_000, 40, 100, page_size=3, max_page_bytes=4096)
EXECUTION = {
    "max_deletions": 2,
    "max_execution_seconds": 60,
    "max_lock_seconds": 30,
    "max_new_generations": 1,
}


def stamp(value):
    return value.strftime("%Y-%m-%dT%H:%M:%SZ")


class DeleteTransport(Transport):
    def __init__(self, objects):
        super().__init__(objects)
        self.deletes = []
        self.delete_hook = None

    def __call__(self, request, *, context):
        if request.get_method() == "GET":
            return super().__call__(request, context=context)
        assert request.get_method() == "DELETE"
        key = unquote(urlsplit(request.full_url).path).removeprefix("/bucket/")
        self.deletes.append(key)
        if self.delete_hook is not None:
            return self.delete_hook(key)
        return self.remove(key)

    def remove(self, key):
        del self.objects[key]
        response = Response()
        response.status = 204
        return response


def private(path, payload):
    path.write_bytes(payload)
    path.chmod(0o600)
    return path


def credentials(path, endpoint, username):
    values = {
        "ENDPOINT_URL": endpoint,
        "BUCKET": "bucket",
        "REGION": "auto",
        "ACCESS_KEY_ID": username,
        "SECRET_ACCESS_KEY": "test-secret",
    }
    return private(path, "".join(f"PMTS_RECOVERY_R2_{k}={v}\n" for k, v in values.items()).encode())


def add_generation(env, name, age, *, root=None):
    root = root or env["root"]
    directory = generation(root, name)
    manifest_path = directory / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    created = datetime.now(UTC) - age
    manifest.update(
        created_at_utc=stamp(created), completed_at_utc=stamp(created + timedelta(seconds=1))
    )
    manifest_path.write_bytes(runtime.canonical(manifest))
    for entry in directory.iterdir():
        env["transport"].objects[f"{PREFIX}{name}/{entry.name}"] = entry.read_bytes()
    return directory


@pytest.fixture
def env(tmp_path, monkeypatch):
    parent = tmp_path / "private"
    parent.mkdir(mode=0o700)
    root = tmp_path / "root"
    root.mkdir()
    lock = private(tmp_path / "lock", b"")
    info = lock.stat()
    endpoint = "https://synthetic-example.r2.cloudflarestorage.com"
    reader = credentials(tmp_path / "reader", endpoint, "test-reader")
    writer = credentials(tmp_path / "writer", endpoint, "test-writer")
    pins = private(parent / "pins.json", runtime.canonical(PINS))
    code = tmp_path / "synthetic-checkout"
    code.mkdir()

    def checkout(path, revision):
        runtime.require(path == code and revision == "a" * 40)

    # Keep metadata and identity checks while replacing the root-owned checkout and /tmp ancestry.
    def trusted(path, uid, *, file=False):
        info = path.lstat()
        runtime.require(stat.S_ISREG(info.st_mode) if file else stat.S_ISDIR(info.st_mode))
        runtime.require(info.st_uid == uid and not info.st_mode & 0o022)
        return info

    monkeypatch.setattr(runtime, "trusted_path", trusted)
    monkeypatch.setattr(execute, "trusted_path", trusted)
    monkeypatch.setattr(runtime, "check_checkout", checkout)
    monkeypatch.setattr(execute, "check_checkout", checkout)
    transport = DeleteTransport({})
    settings = {
        "code_root": str(code),
        "uid": os.getuid(),
        "gid": os.getgid(),
        "supplementary_gids": sorted(set(os.getgroups())),
        "reader_env": str(reader),
        "private_parent": str(parent),
        "request_seconds": 2,
        "limits": asdict(LIMITS),
        "schedule": {
            "authority_ref": "synthetic-schedule",
            "utc_slots": [(datetime.now(UTC) + timedelta(hours=2)).strftime("%H:%M:%S")],
            "valid_until_utc": stamp(datetime.now(UTC) + timedelta(hours=4)),
            "guard_seconds": 60,
        },
    }
    if os.getuid() == 0 or os.getgid() == 0 or 0 in os.getgroups():
        # Validation still exercises the reviewed non-root UID/GID values on a root test runner.
        settings.update(uid=1234, gid=1234, supplementary_gids=[1234])
        for name in ("getuid", "geteuid", "getgid", "getegid"):
            monkeypatch.setattr(runtime.os, name, lambda: 1234)
        monkeypatch.setattr(runtime.os, "getgroups", lambda: [1234])

        def trusted(path, uid, *, file=False):
            from types import SimpleNamespace

            info = path.lstat()
            runtime.require(stat.S_ISREG(info.st_mode) if file else stat.S_ISDIR(info.st_mode))
            runtime.require(info.st_uid == 0 and not info.st_mode & 0o022)
            return SimpleNamespace(
                st_uid=uid,
                st_mode=info.st_mode,
                st_nlink=info.st_nlink,
                st_dev=info.st_dev,
                st_ino=info.st_ino,
                st_size=info.st_size,
                st_mtime_ns=info.st_mtime_ns,
                st_ctime_ns=info.st_ctime_ns,
            )

        monkeypatch.setattr(runtime, "trusted_path", trusted)
        monkeypatch.setattr(execute, "trusted_path", trusted)
    bindings = {
        "revision": "a" * 40,
        "recovery_root": str(root),
        "lock_path": str(lock),
        "lock_identity": [info.st_dev, info.st_ino],
        "target": {"endpoint": endpoint, "bucket": "bucket", "key_root": PREFIX},
    }
    return {
        "parent": parent,
        "root": root,
        "transport": transport,
        "pins": pins,
        "writer": writer,
        "runtime": settings,
        "bindings": bindings,
        "client": lambda config, *_: S3CompatibleObjectStoreClient(config, transport=transport),
    }


def collect_input(env):
    return {
        "mode": "wsl2-collection",
        "gate_ref": APPROVAL,
        "pins": copy.deepcopy(PINS),
        "attempt_id": "collection",
        "bindings": env["bindings"],
        "runtime": env["runtime"],
        "max_execution_seconds": 60,
    }


def run_collection(env):
    assert wsl.run_collection(collect_input(env), make_client=env["client"]) == 0
    attempt = env["parent"] / "collection"
    return {
        "input_json": (attempt / "input.json").read_bytes(),
        "report_json": (attempt / "report.json").read_bytes(),
        "evidence_json": (attempt / "evidence.json").read_bytes(),
        "receipt_json": (attempt / "receipt.json").read_bytes(),
    }


@pytest.fixture
def collected(env):
    for index in range(12):
        add_generation(env, f"sample-{index:02}", timedelta(minutes=14 - index))
    artifacts = run_collection(env)
    candidates = json.loads(artifacts["report_json"])["advisory_candidates"]
    return artifacts, [row["generation_id"] for row in candidates][:2]


def make_plan(env, collected, *, execution=None, targets=None):
    artifacts, approved = collected
    return plan.build_normal_plan(
        **artifacts,
        bindings=env["bindings"],
        pins=PINS,
        execution=execution or EXECUTION,
        targets=approved if targets is None else targets,
    )


def seal(value):
    value["approval"] = {
        "gate": "R" if value["mode"] == "normal" else "L2",
        "reference": APPROVAL,
        "plan_sha256": value["plan_sha256"],
        "execution_input_sha256": runtime.digest(
            runtime.canonical({key: item for key, item in value.items() if key != "approval"})
        ),
    }
    return value


def execution_input(env, frozen, *, mode="normal"):
    payload, sha256 = frozen
    plan_path = private(env["parent"] / "plan.json", payload)
    return seal(
        {
            "mode": mode,
            "plan_file": str(plan_path),
            "plan_sha256": sha256,
            "source": json.loads(payload)["source"],
            "pins_file": str(env["pins"]),
            "writer_env": str(env["writer"]),
            "attempt_id": "execution",
            "bindings": copy.deepcopy(env["bindings"]),
            "runtime": env["runtime"],
            "max_execution_seconds": EXECUTION["max_execution_seconds"],
        }
    )


def execute_and_journal(env, value):
    status = execute.run_execution(value, make_client=env["client"])
    path = env["parent"] / value["attempt_id"] / "journal.jsonl"
    events = [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
    if events:
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    return status, events


def test_caller_real_collector_one_attempt_and_fixed_status(env, monkeypatch, capsys):
    add_generation(env, "sample-01", timedelta(minutes=5))
    calls = []
    actual = wsl.collect_inventory

    def wrapped(**kwargs):
        calls.append(kwargs)
        return actual(**kwargs)

    monkeypatch.setattr(wsl, "collect_inventory", wrapped)
    monkeypatch.setattr(wsl, "read_stdin", lambda: collect_input(env))
    monkeypatch.setattr(wsl, "client_for", env["client"])
    monkeypatch.setattr(
        wsl, "supervise", lambda seconds, work, **kwargs: work(time.monotonic() + seconds, None)
    )
    assert wsl.main([]) == 0
    assert len(calls) == 1
    assert calls[0]["pins"].authority_ref == APPROVAL
    assert wsl.main([]) == 2
    assert len(calls) == 1
    assert capsys.readouterr().out.splitlines() == [wsl.STATUSES[0], wsl.STATUSES[2]]


@pytest.mark.parametrize(
    "case", ["unknown", "mode", "uid", "revision", "bucket", "mapping", "lock", "pin", "slot"]
)
def test_caller_invalid_input_never_collects(env, case):
    value = collect_input(env)
    if case == "unknown":
        value[case] = "private"
    elif case == "mode":
        value[case] = "writer"
    elif case == "uid":
        value["runtime"][case] += 1
    elif case == "revision":
        value["bindings"][case] = "b" * 40
    elif case == "bucket":
        value["bindings"]["target"][case] = "different"
    elif case == "mapping":
        value["bindings"]["target"]["key_root"] += "unexpected/"
    elif case == "lock":
        value["bindings"]["lock_identity"][1] += 1
    elif case == "pin":
        value["pins"]["confirmed"] = False
    else:
        value["runtime"]["schedule"]["utc_slots"] = [datetime.now(UTC).strftime("%H:%M:%S")]
    assert wsl.run_collection(value, make_client=env["client"]) == 2
    assert not env["transport"].calls


@pytest.mark.parametrize(
    "payload", ['{"mode":"x","mode":"y"}', '{"nested":{"a":1,"a":2}}', '{"a":NaN}', "[]"]
)
def test_strict_stdin_json(payload):
    with pytest.raises(ValueError):
        runtime.decode(payload)


@pytest.mark.parametrize(
    "case", ["mode", "symlink", "directory", "hardlink", "duplicate", "extra", "owner"]
)
def test_reader_file_metadata_and_exact_keys(env, monkeypatch, case):
    source = Path(env["runtime"]["reader_env"])
    if case == "mode":
        source.chmod(0o640)
    elif case == "symlink":
        source.rename(source.with_suffix(".real"))
        source.symlink_to(source.with_suffix(".real"))
    elif case == "directory":
        source.unlink()
        source.mkdir()
    elif case == "hardlink":
        os.link(source, source.with_suffix(".hardlink"))
    elif case in ("extra", "duplicate"):
        with source.open("a") as output:
            output.write("OTHER=value\n" if case == "extra" else "PMTS_RECOVERY_R2_BUCKET=bucket\n")
    else:

        def wrong_owner(*args, **kwargs):
            from types import SimpleNamespace

            return SimpleNamespace(st_uid=-1, st_mode=0o600, st_nlink=1)

        monkeypatch.setattr(runtime, "trusted_path", wrong_owner)
    assert wsl.run_collection(collect_input(env), make_client=env["client"]) == 2
    assert not env["transport"].calls


def test_caller_capacity_and_blocked_status(env, monkeypatch):
    add_generation(env, "sample-01", timedelta(minutes=5))
    real_statvfs = os.fstatvfs

    def small(fd):
        from types import SimpleNamespace

        return SimpleNamespace(f_frsize=4096, f_bavail=0, f_favail=0)

    monkeypatch.setattr(runtime.os, "fstatvfs", small)
    assert wsl.run_collection(collect_input(env), make_client=env["client"]) == 2
    monkeypatch.setattr(runtime.os, "fstatvfs", real_statvfs)
    env["transport"].objects.pop(f"{PREFIX}sample-01/manifest.json")
    assert wsl.run_collection(collect_input(env), make_client=env["client"]) == 1


def test_request_deadline_includes_response_consumption(monkeypatch):
    from urllib.request import Request

    class Opener:
        def open(self, request, *, timeout):
            assert 0 < timeout <= 0.05
            return Response(b"synthetic")

    monkeypatch.setattr(runtime, "build_opener", lambda *args: Opener())
    request = Request("https://example.invalid", method="GET")
    transport = runtime.bounded_transport(0.05, time.monotonic() + 2)
    with (
        pytest.raises(TimeoutError, match="^recovery request timed out$"),
        transport(request, context=None),
    ):
        time.sleep(0.2)


def test_collection_wall_deadline(env):
    def stalled(**kwargs):
        time.sleep(1)
        pytest.fail("collection continued beyond deadline")

    assert (
        wsl.run_collection(
            collect_input(env),
            collector=stalled,
            make_client=env["client"],
            deadline=time.monotonic() + 0.1,
        )
        == 3
    )


def test_watchdog_stops_unresponsive_worker():
    program = textwrap.dedent("""
        import signal
        import time
        from recovery.rotation_runtime import supervise

        def worker(deadline, watchdog):
            signal.signal(signal.SIGALRM, signal.SIG_IGN)
            watchdog(time.monotonic() + 0.03)
            time.sleep(2)
            return 0

        raise SystemExit(supervise(1, worker, unknown=3))
    """)
    result = subprocess.run(
        [sys.executable, "-c", program], cwd=Path(__file__).resolve().parents[2], timeout=3
    )
    assert result.returncode == 3


def test_plan_canonical_binding_and_retained_set(env, collected):
    payload, sha256 = make_plan(env, collected)
    assert (payload, sha256) == make_plan(env, collected, targets=list(reversed(collected[1])))
    frozen = json.loads(payload)
    assert runtime.digest(payload) == sha256
    assert frozen["bindings"] == env["bindings"]
    assert frozen["pins"] == PINS and frozen["execution"] == EXECUTION
    assert set(frozen["retained"]) == set(frozen["records"]) - set(frozen["targets"])
    first = frozen["targets"][0]
    assert frozen["state"]["local"][first]["files"]["manifest.json"][2] & stat.S_IFREG
    assert len(frozen["records"][first]["hashes"]["manifest.json"]) == 64
    assert frozen["state"]["remote"][f"{PREFIX}{first}/manifest.json"]["etag"]


@pytest.mark.parametrize(
    "case",
    [
        "mixed",
        "modified_evidence",
        "replay",
        "blocked",
        "unauthorized",
        "pins",
        "binding",
        "duplicate",
    ],
)
def test_normal_plan_rejects_unbound_or_inconsistent_artifacts(env, collected, case):
    artifacts, targets = copy.deepcopy(collected)
    bindings, pins = copy.deepcopy(env["bindings"]), copy.deepcopy(PINS)
    if case == "mixed":
        artifacts["input_json"] = artifacts["input_json"].replace(
            b'"collection"', b'"another-attempt"'
        )
    elif case == "modified_evidence":
        artifacts["evidence_json"] += b" "
    elif case in ("replay", "blocked"):
        report = json.loads(artifacts["report_json"])
        report["candidate_set_status"] = "blocked" if case == "blocked" else "unknown"
        artifacts["report_json"] = runtime.canonical(report)
        evidence = json.loads(artifacts["evidence_json"])
        evidence["report_sha256"] = runtime.digest(artifacts["report_json"])
        artifacts["evidence_json"] = runtime.canonical(evidence)
        artifacts["receipt_json"] = runtime.canonical(
            {"evidence_sha256": runtime.digest(artifacts["evidence_json"])}
        )
    elif case == "unauthorized":
        targets = ["sample-11"]
    elif case == "pins":
        pins["authority_ref"] = pins["authority_ref"] + "9"
    elif case == "binding":
        bindings["lock_identity"][1] += 1
    else:
        targets = targets[:1] * 2
    with pytest.raises(ValueError):
        plan.build_normal_plan(
            **artifacts, bindings=bindings, pins=pins, execution=EXECUTION, targets=targets
        )


def test_plan_rejects_an_actually_blocked_collection(env):
    add_generation(env, "sample-01", timedelta(minutes=5))
    env["transport"].objects.pop(f"{PREFIX}sample-01/manifest.json")
    assert wsl.run_collection(collect_input(env), make_client=env["client"]) == 1
    attempt = env["parent"] / "collection"
    artifacts = {
        name: (attempt / name.replace("_", ".")).read_bytes()
        for name in ("input_json", "report_json", "evidence_json", "receipt_json")
    }
    with pytest.raises(ValueError):
        plan.build_normal_plan(
            **artifacts,
            bindings=env["bindings"],
            pins=PINS,
            execution=EXECUTION,
            targets=["sample-01"],
        )


@pytest.mark.parametrize(
    "case",
    [
        "approval",
        "digest",
        "binding",
        "pins",
        "rpo",
        "inventory",
        "lock",
        "a2",
        "append_limit",
        "locked_change",
        "locked_new",
        "locked_pins",
        "unsafe_local",
        "unsafe_remote",
        "count",
    ],
)
def test_executor_preconditions_send_zero_destructive_requests(env, collected, monkeypatch, case):
    value = execution_input(env, make_plan(env, collected))
    root, transport = env["root"], env["transport"]
    if case == "approval":
        value["approval"]["gate"] = "L2"
    elif case == "digest":
        value["plan_sha256"] = "c" * 64
        seal(value)
    elif case == "binding":
        value["bindings"]["revision"] = "b" * 40
        seal(value)
    elif case == "pins":
        private(env["pins"], runtime.canonical(PINS | {"authority_ref": APPROVAL + "9"}))
    elif case == "rpo":
        monkeypatch.setattr(execute, "datetime", _LaterClock)
    elif case == "inventory":
        transport.objects.pop(f"{PREFIX}sample-01/manifest.json")
    elif case == "a2":
        add_generation(env, "new-01", timedelta(minutes=1))
        dump = f"{PREFIX}new-01/appdb.dump"
        transport.objects[dump] = b"!" * len(transport.objects[dump])
    elif case == "append_limit":
        for name in ("new-01", "new-02"):
            add_generation(env, name, timedelta(minutes=1))
    elif case.startswith("locked_"):
        actual_acquire = RecoveryRunLock.acquire

        def acquire(lock):
            if case == "locked_change":
                path = root / "completed/sample-11/appdb.dump"
                path.write_bytes(path.read_bytes())
            elif case == "locked_new":
                add_generation(env, "new-01", timedelta(minutes=1))
            else:
                private(env["pins"], runtime.canonical(PINS | {"authority_ref": APPROVAL + "9"}))
            return actual_acquire(lock)

        monkeypatch.setattr(RecoveryRunLock, "acquire", acquire)
    elif case == "unsafe_local":
        target = root / "completed" / collected[1][0]
        target.rename(root / "moved")
        target.symlink_to(root / "moved", target_is_directory=True)
    elif case == "unsafe_remote":
        transport.objects[f"{PREFIX}../manifest.json"] = b"synthetic"
    elif case == "count":
        frozen = json.loads(Path(value["plan_file"]).read_bytes())
        frozen["execution"]["max_deletions"] = 1
        patched = runtime.canonical(frozen)
        private(Path(value["plan_file"]), patched)
        value["plan_sha256"] = runtime.digest(patched)
        seal(value)
    if case == "lock":
        with RecoveryRunLock(Path(env["bindings"]["lock_path"])):
            code, _ = execute_and_journal(env, value)
    else:
        code, _ = execute_and_journal(env, value)
    assert code == 1
    assert transport.deletes == []


class _LaterClock:
    @staticmethod
    def now(tz):
        return datetime.now(tz) + timedelta(hours=7)


def test_executor_checks_actual_newest_and_all_new_additions(env, collected, monkeypatch):
    frozen = make_plan(env, collected)
    value = execution_input(env, frozen)
    add_generation(env, "added-but-older", timedelta(minutes=40))
    verified = []
    real_verify = execute.verify_copy

    def verify(destination, *args):
        verified.append(destination.name)
        return real_verify(destination, *args)

    monkeypatch.setattr(execute, "verify_copy", verify)
    syncs = []
    fsync = os.fsync

    def synced(fd):
        syncs.append(os.readlink(f"/proc/self/fd/{fd}"))
        return fsync(fd)

    monkeypatch.setattr(os, "fsync", synced)

    def before_delete(key):
        assert syncs[-1].endswith("/journal.jsonl")
        records = (env["parent"] / "execution" / "journal.jsonl").read_text().splitlines()
        assert json.loads(records[-1])["event"] == "intent"
        assert json.loads(records[-1])["name"] == key
        return env["transport"].remove(key)

    env["transport"].delete_hook = before_delete
    status, events = execute_and_journal(env, value)
    assert status == 0
    assert verified == ["added-but-older", "sample-11"]
    targets = json.loads(frozen[0])["targets"]
    assert [key.split("/")[-2] for key in env["transport"].deletes] == [
        name for name in targets for _ in range(3)
    ]
    assert all(not (env["root"] / "completed" / name).exists() for name in targets)
    assert {
        (env["root"] / "completed" / name).name for name in json.loads(frozen[0])["retained"]
    } <= {path.name for path in (env["root"] / "completed").iterdir()}
    for name in targets:
        confirmed = next(
            i
            for i, event in enumerate(events)
            if event.get("generation") == name and event["event"] == "remote_absence"
        )
        assert all(
            i > confirmed
            for i, event in enumerate(events)
            if event.get("generation") == name and event.get("action") in {"unlink", "rmdir"}
        )
    assert len([event for event in events if event["event"] == "intent"]) == 14
    assert len([event for event in events if event["event"] == "result"]) == 14
    assert events[-1]["status"] == "completed"


@pytest.mark.parametrize("case", ["http", "timeout", "remaining", "incomplete", "deadline"])
def test_executor_uncertain_remote_outcome_keeps_local_generation(env, collected, case):
    value = execution_input(env, make_plan(env, collected))
    transport = env["transport"]
    first = collected[1][0]

    def stop(key):
        if case == "timeout":
            raise TimeoutError("private payload must not escape")
        if case == "deadline":
            time.sleep(2)
        if case == "incomplete":
            transport.edit_page = lambda xml, token: xml if token is None else "broken page"
            return transport.remove(key)
        response = Response()
        response.status = 500 if case == "http" else 204
        return response

    transport.delete_hook = stop
    if case == "deadline":
        code = execute.run_execution(
            value,
            make_client=env["client"],
            deadline=time.monotonic() + 0.7,
        )
        path = env["parent"] / "execution" / "journal.jsonl"
        events = [json.loads(line) for line in path.read_text().splitlines()]
    else:
        code, events = execute_and_journal(env, value)
    assert code == 3
    assert len(transport.deletes) == 1
    assert (env["root"] / "completed" / first / "manifest.json").exists()
    assert not any(event.get("action") in {"unlink", "rmdir"} for event in events)
    assert events[-1]["status"] == "execution_unknown_no_retry"
    assert any(event.get("status") in {"unknown", "unconfirmed"} for event in events)
    assert "private payload" not in json.dumps(events)
    with RecoveryRunLock(Path(env["bindings"]["lock_path"])):
        pass


def test_known_partial_execution_is_not_success(env, collected, monkeypatch):
    value = execution_input(env, make_plan(env, collected))
    actual = execute.delete_local

    def stop_on_second(root, state, name, *args):
        if name == collected[1][1]:
            raise ValueError("synthetic local mismatch")
        return actual(root, state, name, *args)

    monkeypatch.setattr(execute, "delete_local", stop_on_second)
    status, events = execute_and_journal(env, value)
    assert status == 2
    assert events[-1]["status"] == "execution_partial"
    assert events[-1]["generations"] == 1
    assert (env["root"] / "completed" / collected[1][1]).exists()


def normalized_inventory(archive_paths):
    return runtime.canonical(
        {
            "generations": [
                {
                    "generation_id": path.name,
                    "files": [
                        {"name": entry.name, "size": entry.stat().st_size}
                        for entry in sorted(path.iterdir())
                    ],
                }
                for path in archive_paths
            ]
        }
    )


def test_offline_detects_size_unmatched_and_duplicates(tmp_path):
    archive = generation(tmp_path, "archive")
    other = generation(tmp_path, "other")
    archive_payload = normalized_inventory([archive])
    remote_payload = json.loads(normalized_inventory([archive, other]))
    remote_payload["generations"][0]["files"][0]["size"] += 1
    result = legacy.compare_inventories(runtime.canonical(remote_payload), archive_payload)
    assert result["matched"] == {}
    assert result["mismatched"] == ["archive"] and result["r2_only"] == ["other"]
    remote_payload["generations"] *= 2
    with pytest.raises(ValueError):
        legacy.compare_inventories(runtime.canonical(remote_payload), archive_payload)


@pytest.fixture
def legacy_input(env):
    add_generation(env, "retained", timedelta(minutes=5))
    archive = add_generation(env, "legacy", timedelta(days=2), root=env["root"].parent / "archive")
    payload = normalized_inventory([archive])
    record = legacy.compare_inventories(payload, payload)
    path = private(env["parent"] / "correspondence.json", runtime.canonical(record))
    config = {
        "mode": "l1",
        "gate_ref": APPROVAL,
        "runtime": env["runtime"],
        "bindings": env["bindings"],
        "pins": PINS,
        "archive_root": str(archive.parent),
        "attempt_id": "legacy-check",
        "targets": ["legacy"],
        "max_execution_seconds": 60,
        "correspondence": str(path),
    }
    return config, archive


def build_legacy(env, *, max_new_generations=0):
    evidence = env["parent"] / "legacy-check" / "verification.json"
    return plan.build_legacy_plan(
        evidence_json=evidence.read_bytes(),
        correspondence_json=(env["parent"] / "correspondence.json").read_bytes(),
        bindings=env["bindings"],
        pins=PINS,
        execution=EXECUTION | {"max_new_generations": max_new_generations},
        targets=["legacy"],
    )


@pytest.mark.parametrize("failure", ["a1", "a2", None])
def test_legacy_readback_preserves_archive_and_binds_evidence(env, legacy_input, failure):
    config, archive = legacy_input
    dump = archive / "appdb.dump"
    if failure == "a1":
        dump.write_bytes(b"!" * dump.stat().st_size)
    elif failure == "a2":
        env["transport"].objects[f"{PREFIX}legacy/appdb.dump"] = b"!" * dump.stat().st_size
    original = {
        path.name: (path.read_bytes(), path.stat().st_mtime_ns) for path in archive.iterdir()
    }
    assert legacy.verify_legacy(config, make_client=env["client"]) == (
        (0, 1) if failure else (1, 0)
    )
    assert original == {
        path.name: (path.read_bytes(), path.stat().st_mtime_ns) for path in archive.iterdir()
    }
    if failure:
        with pytest.raises(ValueError):
            build_legacy(env)
    else:
        frozen = json.loads(build_legacy(env)[0])
        assert frozen["mode"] == "legacy" and frozen["targets"] == ["legacy"]
        assert "legacy" not in frozen["state"]["local"]
        assert frozen["retained"] == ["retained"]
        identity = frozen["records"]["legacy"]
        assert identity["remote"]["appdb.dump"]["last_modified"]
        assert runtime.digest(original["appdb.dump"][0]) == identity["hashes"]["appdb.dump"]
        assert frozen["source"]["kind"] == plan.LEGACY


@pytest.mark.parametrize("case", ["archive_mismatch", "not_r2_only", None])
def test_legacy_executor_checks_archive_and_never_unlinks_local(
    env, legacy_input, monkeypatch, case
):
    config, archive = legacy_input
    assert legacy.verify_legacy(config, make_client=env["client"]) == (1, 0)
    frozen = build_legacy(env)
    value = execution_input(env, frozen, mode="legacy")
    if case == "archive_mismatch":
        dump = archive / "appdb.dump"
        dump.write_bytes(b"!" * dump.stat().st_size)
    elif case == "not_r2_only":
        add_generation(env, "legacy", timedelta(days=2))
    monkeypatch.setattr(
        execute, "delete_local", lambda *args: pytest.fail("legacy used local deletion")
    )
    original = normalized_inventory([archive])
    status, events = execute_and_journal(env, value)
    assert status == (1 if case else 0)
    assert normalized_inventory([archive]) == original
    assert (env["root"] / "completed" / "retained").exists()
    assert len(env["transport"].deletes) == (0 if case else 3)
    assert not any(event.get("action") in {"unlink", "rmdir"} for event in events)


def test_legacy_executor_verifies_every_both_addition_and_newest_before_lock(
    env, legacy_input, monkeypatch
):
    config, archive = legacy_input
    assert legacy.verify_legacy(config, make_client=env["client"]) == (1, 0)
    frozen = build_legacy(env, max_new_generations=2)
    value = execution_input(env, frozen, mode="legacy")
    for name in ("added-01", "added-02"):
        add_generation(env, name, timedelta(minutes=15))
    approved = json.loads(frozen[0])
    assert approved["retained"] == ["retained"]
    assert approved["targets"] == ["legacy"]
    assert approved["execution"]["max_new_generations"] == 2

    local_files = [
        *archive.iterdir(),
        *(path for path in (env["root"] / "completed").glob("*/*") if path.is_file()),
    ]
    original = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in local_files}
    remote = {
        key: data
        for key, data in env["transport"].objects.items()
        if not key.startswith(f"{PREFIX}legacy/")
    }
    verified = []
    verify_copy = execute.verify_copy
    acquire = RecoveryRunLock.acquire

    def verify(destination, *args):
        result = verify_copy(destination, *args)
        verified.append(destination.name)
        return result

    def acquire_after_verification(lock):
        assert verified == ["added-01", "added-02", "retained"]
        return acquire(lock)

    monkeypatch.setattr(execute, "verify_copy", verify)
    monkeypatch.setattr(RecoveryRunLock, "acquire", acquire_after_verification)
    status, events = execute_and_journal(env, value)
    assert status == 0
    assert env["transport"].objects == remote
    assert original == {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in local_files}
    assert not any(event.get("action") in {"unlink", "rmdir"} for event in events)


@pytest.mark.parametrize(
    "case",
    [
        "missing_local",
        "missing_remote",
        "changed_local",
        "changed_remote",
        "partial",
        "local_only",
        "r2_only",
        "unexpected",
        "size_mismatch",
        "limit",
        "normalized",
        "pins",
    ],
)
def test_legacy_executor_rejects_unapproved_inventory_before_verification(
    env, legacy_input, monkeypatch, case
):
    config, _ = legacy_input
    objects = env["transport"].objects
    if case == "normalized":
        partial = add_generation(env, "existing-partial", timedelta(minutes=30))
        manifest_key = f"{PREFIX}existing-partial/manifest.json"
        del objects[manifest_key]
    assert legacy.verify_legacy(config, make_client=env["client"]) == (1, 0)
    value = execution_input(env, build_legacy(env, max_new_generations=1), mode="legacy")
    if case == "missing_local":
        (env["root"] / "completed" / "retained").rename(env["root"] / "gone")
    elif case == "missing_remote":
        del objects[f"{PREFIX}legacy/manifest.json"]
    elif case == "changed_local":
        artifact = env["root"] / "completed" / "retained" / "appdb.dump"
        artifact.write_bytes(b"!" * artifact.stat().st_size)
    elif case == "changed_remote":
        dump_key = f"{PREFIX}legacy/appdb.dump"
        objects[dump_key] = b"!" * len(objects[dump_key])
    elif case == "unexpected":
        add_generation(env, "added", timedelta(minutes=2))
        objects[f"{PREFIX}added/extra.dump"] = b"unexpected"
    elif case == "normalized":
        objects[manifest_key] = (partial / "manifest.json").read_bytes()
    elif case == "pins":
        private(env["pins"], runtime.canonical(PINS | {"authority_ref": APPROVAL + "9"}))
    else:
        added = add_generation(env, "added", timedelta(minutes=2))
        if case == "partial":
            del objects[f"{PREFIX}added/manifest.json"]
        elif case == "local_only":
            for path in added.iterdir():
                del objects[f"{PREFIX}added/{path.name}"]
        elif case == "r2_only":
            added.rename(env["root"] / "outside-completed")
        elif case == "size_mismatch":
            objects[f"{PREFIX}added/appdb.dump"] += b"!"
        else:
            add_generation(env, "over-limit", timedelta(minutes=2))
    monkeypatch.setattr(
        execute, "verify_backup", lambda *args: pytest.fail("unapproved inventory verified")
    )
    status, _ = execute_and_journal(env, value)
    assert status == 1
    assert env["transport"].deletes == []


@pytest.mark.parametrize("case", ["added_a1", "added_a2", "newest_a2", "newest_rpo"])
def test_legacy_executor_requires_added_and_newest_backup_health(
    env, legacy_input, monkeypatch, case
):
    config, _ = legacy_input
    transport = env["transport"]
    if case == "newest_a2":
        # Gate L1 verifies the legacy target, so a corrupt retained copy can exist at freeze time.
        key = f"{PREFIX}retained/appdb.dump"
        transport.objects[key] = b"!" * len(transport.objects[key])
    assert legacy.verify_legacy(config, make_client=env["client"]) == (1, 0)
    value = execution_input(env, build_legacy(env, max_new_generations=1), mode="legacy")
    added = add_generation(env, "added-older", timedelta(minutes=20))
    if case == "added_a1":
        dump = added / "appdb.dump"
        dump.write_bytes(b"!" * dump.stat().st_size)
    elif case == "added_a2":
        key = f"{PREFIX}added-older/appdb.dump"
        transport.objects[key] = b"!" * len(transport.objects[key])
    elif case == "newest_rpo":
        monkeypatch.setattr(execute, "datetime", _LaterClock)
    monkeypatch.setattr(
        RecoveryRunLock, "acquire", lambda *args: pytest.fail("lock taken on unhealthy backup")
    )
    status, _ = execute_and_journal(env, value)
    assert status == 1
    assert transport.deletes == []


@pytest.mark.parametrize("case", ["new_at_lock", "changed_at_lock", "new_before_delete"])
def test_legacy_executor_rejects_drift_after_successful_verification(
    env, legacy_input, monkeypatch, case
):
    config, _ = legacy_input
    assert legacy.verify_legacy(config, make_client=env["client"]) == (1, 0)
    value = execution_input(env, build_legacy(env, max_new_generations=2), mode="legacy")
    add_generation(env, "verified-addition", timedelta(minutes=2))
    if case == "new_before_delete":
        delete_targets = execute.delete_targets

        def drift_before_delete(*args):
            add_generation(env, "unverified-addition", timedelta(minutes=1))
            return delete_targets(*args)

        monkeypatch.setattr(execute, "delete_targets", drift_before_delete)
    else:
        acquire = RecoveryRunLock.acquire

        def drift_after_lock(lock):
            fd = acquire(lock)
            if case == "new_at_lock":
                add_generation(env, "unverified-addition", timedelta(minutes=1))
            else:
                artifact = env["root"] / "completed" / "verified-addition" / "appdb.dump"
                artifact.write_bytes(b"!" * artifact.stat().st_size)
            return fd

        monkeypatch.setattr(RecoveryRunLock, "acquire", drift_after_lock)
    status, _ = execute_and_journal(env, value)
    assert status == 1
    assert env["transport"].deletes == []


def test_executor_verifies_only_newest_when_inventory_is_unchanged(env, collected, monkeypatch):
    value = execution_input(env, make_plan(env, collected))
    verified = []
    actual = execute.verify_copy

    def check(destination, *args):
        verified.append(destination.name)
        return actual(destination, *args)

    monkeypatch.setattr(execute, "verify_copy", check)
    status, _ = execute_and_journal(env, value)
    assert status == 0
    assert verified == ["sample-11"]


@pytest.mark.parametrize("case", ["pinned", "retained", "newest"])
def test_plan_schema_rejects_protected_target_overlap(env, collected, case):
    frozen = json.loads(make_plan(env, collected)[0])
    name = frozen["targets"][0]
    if case == "pinned":
        frozen["pins"]["pins"] = [
            {
                "generation_id": name,
                "manifest_sha256": frozen["records"][name]["hashes"]["manifest.json"],
            }
        ]
    elif case == "retained":
        frozen["retained"] = sorted([*frozen["retained"], name])
    else:
        newest = "sample-11"
        frozen["targets"] = [newest]
        frozen["retained"] = sorted(set(frozen["records"]) - {newest})
    with pytest.raises(ValueError):
        plan.validate_plan(frozen)


def test_caller_sanitizes_collector_failure(env, monkeypatch, capsys):
    def fail(**kwargs):
        raise OSError("synthetic private exception")

    monkeypatch.setattr(wsl, "collect_inventory", fail)
    monkeypatch.setattr(wsl, "read_stdin", lambda: collect_input(env))
    monkeypatch.setattr(wsl, "client_for", env["client"])
    monkeypatch.setattr(
        wsl, "supervise", lambda seconds, work, **kwargs: work(time.monotonic() + seconds, None)
    )
    assert wsl.main([]) == 1
    assert capsys.readouterr() == (wsl.STATUSES[1] + "\n", "")


def test_local_file_replacement_after_intent_preserves_unexpected_entry(
    env, collected, monkeypatch
):
    value = execution_input(env, make_plan(env, collected))
    first = collected[1][0]
    generation_path = env["root"] / "completed" / first
    actual = execute.Journal.record

    def record(journal, **event):
        actual(journal, **event)
        if event.get("event") == "intent" and event.get("action") == "unlink":
            file = generation_path / event["name"]
            file.rename(generation_path / "unexpected")
            file.symlink_to(env["pins"])

    monkeypatch.setattr(execute.Journal, "record", record)
    status, events = execute_and_journal(env, value)
    assert status == 2
    assert (generation_path / "unexpected").exists()
    assert env["pins"].exists()
    assert any(
        event.get("action") == "unlink" and event.get("status") == "not_sent" for event in events
    )


@pytest.mark.parametrize("mode", ["normal", "legacy"])
@pytest.mark.parametrize("drift", ["replaced_remote", "new_remote", "retained_local"])
def test_per_request_inventory_revalidation_stops_on_drift(env, monkeypatch, request, mode, drift):
    if mode == "normal":
        collected = request.getfixturevalue("collected")
        frozen = make_plan(env, collected)
        retained = "sample-11"
    else:
        config, _ = request.getfixturevalue("legacy_input")
        assert legacy.verify_legacy(config, make_client=env["client"]) == (1, 0)
        frozen = build_legacy(env)
        retained = "retained"
    value = execution_input(env, frozen, mode=mode)
    first = json.loads(frozen[0])["targets"][0]
    transport = env["transport"]
    keys = sorted(key for key in transport.objects if key.startswith(f"{PREFIX}{first}/"))
    record = execute.Journal.record

    def change_after_confirmation(journal, **event):
        record(journal, **event)
        if event.get("name") != keys[0] or event["event"] != "remote_object_absence":
            return
        if drift == "replaced_remote":
            transport.objects[keys[1]] = b"!" * len(transport.objects[keys[1]])
        elif drift == "new_remote":
            for filename in ("manifest.json", "appdb.dump", "appdb.dump.sha256"):
                transport.objects[f"{PREFIX}intruder/{filename}"] = transport.objects[
                    f"{PREFIX}{retained}/{filename}"
                ]
        else:
            path = env["root"] / "completed" / retained / "appdb.dump"
            path.write_bytes(b"!" * path.stat().st_size)

    monkeypatch.setattr(execute.Journal, "record", change_after_confirmation)
    status, events = execute_and_journal(env, value)
    assert status == 2
    assert transport.deletes == keys[:1]
    assert [(event["event"], event.get("status")) for event in events] == [
        ("start", None),
        ("intent", None),
        ("result", "acknowledged"),
        ("remote_object_absence", "confirmed"),
        ("intent", None),
        ("result", "not_sent"),
        ("finish", "execution_partial"),
    ]
    if mode == "normal":
        assert (env["root"] / "completed" / first / "manifest.json").is_file()


def test_retained_local_drift_after_remote_absence_blocks_local_unlink(env, collected, monkeypatch):
    value = execution_input(env, make_plan(env, collected))
    record = execute.Journal.record

    def change_after_absence(journal, **event):
        record(journal, **event)
        if event["event"] == "remote_absence":
            path = env["root"] / "completed" / "sample-11" / "appdb.dump"
            path.write_bytes(b"!" * path.stat().st_size)

    monkeypatch.setattr(execute.Journal, "record", change_after_absence)
    status, events = execute_and_journal(env, value)
    assert status == 2
    assert len(env["transport"].deletes) == 3
    assert (env["root"] / "completed" / collected[1][0] / "manifest.json").is_file()
    assert not any(event.get("action") in {"unlink", "rmdir"} for event in events)


@pytest.mark.parametrize("mode", ["normal", "legacy"])
def test_confirmed_intermediate_deletions_are_executable(env, request, mode):
    if mode == "normal":
        frozen = make_plan(env, request.getfixturevalue("collected"))
    else:
        config, archive = request.getfixturevalue("legacy_input")
        assert legacy.verify_legacy(config, make_client=env["client"]) == (1, 0)
        frozen = build_legacy(env)
        before = {path: path.read_bytes() for path in archive.iterdir()}
    value = execution_input(env, frozen, mode=mode)
    status, events = execute_and_journal(env, value)
    assert status == 0
    confirmations = [
        event["name"]
        for event in events
        if event["event"] == "remote_object_absence" and event["status"] == "confirmed"
    ]
    assert confirmations == env["transport"].deletes
    assert len(confirmations) == len(json.loads(frozen[0])["targets"]) * 3
    if mode == "legacy":
        assert before == {path: path.read_bytes() for path in archive.iterdir()}
        assert not any(event.get("action") in {"unlink", "rmdir"} for event in events)


def test_executor_reconstructs_advisory_candidates_from_original_evidence(env, collected):
    original, _ = make_plan(env, collected)
    forged = json.loads(original)
    keep = "sample-10"
    report = json.loads(collected[0]["report_json"])
    row = next(row for row in report["generations"] if row["generation_id"] == keep)
    assert "keep_recent" in row["classifications"]
    forged["targets"] = [keep]
    forged["retained"] = sorted(forged["records"].keys() - {keep})
    plan.validate_plan(forged)
    payload = runtime.canonical(forged)
    value = execution_input(env, (payload, runtime.digest(payload)))
    env["transport"].calls.clear()
    status, events = execute_and_journal(env, value)
    assert (status, events) == (1, [])
    assert env["transport"].deletes == [] and env["transport"].calls == []


def test_executor_rejects_replaced_collection_receipt(env, collected):
    value = execution_input(env, make_plan(env, collected))
    receipt = env["parent"] / "collection" / "receipt.json"
    receipt.write_bytes(receipt.read_bytes() + b"\n")
    status, events = execute_and_journal(env, value)
    assert (status, events) == (1, [])
    assert env["transport"].deletes == []


@pytest.mark.parametrize("case", ["replaced", "inconsistent"])
def test_executor_rejects_unbound_legacy_verification_evidence(env, legacy_input, case):
    config, _ = legacy_input
    assert legacy.verify_legacy(config, make_client=env["client"]) == (1, 0)
    frozen = build_legacy(env)
    record_path = env["parent"] / "legacy-check" / "verification.json"
    if case == "replaced":
        record_path.write_bytes(record_path.read_bytes() + b"\n")
    else:
        correspondence_path = Path(config["correspondence"])
        correspondence = json.loads(correspondence_path.read_bytes())
        correspondence["matched"]["legacy"]["appdb.dump"] += 1
        correspondence_payload = runtime.canonical(correspondence)
        correspondence_path.write_bytes(correspondence_payload)
        record = json.loads(record_path.read_bytes())
        record["correspondence_sha256"] = runtime.digest(correspondence_payload)
        record_payload = runtime.canonical(record)
        record_path.write_bytes(record_payload)
        submitted = json.loads(frozen[0])
        submitted["source"]["evidence_sha256"] = runtime.digest(record_payload)
        submitted["source"]["correspondence_sha256"] = runtime.digest(correspondence_payload)
        payload = runtime.canonical(submitted)
        frozen = (payload, runtime.digest(payload))
    value = execution_input(env, frozen, mode="legacy")
    env["transport"].calls.clear()
    status, events = execute_and_journal(env, value)
    assert (status, events) == (1, [])
    assert env["transport"].deletes == [] and env["transport"].calls == []


def test_legacy_capacity_counts_captures_beyond_local_entry_limit(env, legacy_input, monkeypatch):
    from types import SimpleNamespace

    config, archive = legacy_input
    paths = [archive]
    for index in range(3):
        paths.append(
            add_generation(env, f"archived-{index}", timedelta(days=2), root=archive.parent.parent)
        )
    payload = normalized_inventory(paths)
    correspondence = legacy.compare_inventories(payload, payload)
    private(Path(config["correspondence"]), runtime.canonical(correspondence))
    config["targets"] = [path.name for path in paths]
    config["runtime"]["limits"]["max_local_entries"] = 3
    limits = runtime.limits_from(config["runtime"]["limits"])
    _, nodes = runtime.capacity_required(limits, 4096)
    capacity = SimpleNamespace(f_frsize=4096, f_bavail=10**9, f_favail=nodes + 1)
    monkeypatch.setattr(os, "fstatvfs", lambda fd: capacity)
    with pytest.raises(ValueError):
        legacy.verify_legacy(config, make_client=env["client"])
    assert not (env["parent"] / config["attempt_id"]).exists()
    assert not env["transport"].calls
    capacity.f_favail += 4
    assert legacy.verify_legacy(config, make_client=env["client"]) == (4, 0)


@pytest.mark.parametrize(
    "encoding", ["utf-16", "utf-16-le", "utf-16-be", "utf-32", "utf-32-le", "utf-32-be"]
)
def test_read_stdin_rejects_non_utf8_json(encoding, monkeypatch):
    from io import BytesIO
    from types import SimpleNamespace

    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=BytesIO('{"a":1}'.encode(encoding))))
    with pytest.raises(ValueError):
        runtime.read_stdin()


@pytest.mark.parametrize("stop", [signal.SIGTERM, signal.SIGINT, signal.SIGHUP, signal.SIGKILL])
def test_supervisor_termination_stops_lock_held_worker(tmp_path, stop):
    import select

    program = textwrap.dedent("""
        import os
        import sys
        import time
        from pathlib import Path
        from recovery.rotation_execute import Journal, watched_lock
        from recovery.rotation_runtime import supervise

        lock = Path(sys.argv[1])

        def dispatch():
            print(os.getpid(), flush=True)
            time.sleep(20)
            lock.with_name("unexpected-continuation").touch()

        def work(deadline, watchdog):
            with watched_lock(lock, deadline, deadline, watchdog):
                with Journal(lock.parent / "attempt") as j:
                    j.action(dispatch, deadline=deadline, kind="r2_delete",
                             generation="synthetic", name="synthetic-key")
            return 0

        raise SystemExit(supervise(15, work, unknown=3))
    """)
    lock = tmp_path / "lock"
    with subprocess.Popen(
        [sys.executable, "-c", program, str(lock)],
        cwd=Path(__file__).resolve().parents[2],
        stdout=subprocess.PIPE,
    ) as process:
        try:
            assert select.select([process.stdout], [], [], 5)[0]
            worker = int(process.stdout.readline())
            process.send_signal(stop)
            assert process.wait(timeout=5) == (-signal.SIGKILL if stop == signal.SIGKILL else 3)
            end = time.monotonic() + 3
            while True:
                try:
                    with RecoveryRunLock(lock):
                        break
                except ScheduledBackupError:
                    assert time.monotonic() < end
                    time.sleep(0.01)
            if stop != signal.SIGKILL:
                assert not Path(f"/proc/{worker}").exists()
            records = [
                json.loads(line)
                for line in (tmp_path / "attempt" / "journal.jsonl").read_text().splitlines()
            ]
            assert [record["event"] for record in records] == ["intent"]
            assert not (tmp_path / "unexpected-continuation").exists()
        finally:
            if process.poll() is None:
                process.kill()


@pytest.mark.parametrize(
    "case", ["sigchld_ignored", "monitoring_failure", "reaping_failure", "parent_mismatch"]
)
def test_supervisor_reports_unknown_when_status_or_reaping_is_uncertain(tmp_path, case):
    program = textwrap.dedent("""
        import os
        import signal
        import sys
        import time
        from pathlib import Path
        from recovery.rotation_execute import watched_lock
        from recovery import rotation_runtime as runtime

        case, lockfile = sys.argv[1:]
        lock = Path(lockfile)
        marker = lock.with_name("worker-started")
        if case == "sigchld_ignored":
            signal.signal(signal.SIGCHLD, signal.SIG_IGN)
        elif case == "parent_mismatch":
            os.getppid = lambda: 0
        elif case == "monitoring_failure":
            def fail_monitoring(*_):
                deadline = time.monotonic() + 4
                while not marker.exists():
                    time.sleep(min(0.01, runtime.remaining(deadline)))
                raise OSError("synthetic monitoring failure")

            runtime.worker_result = fail_monitoring
        else:
            waitpid = os.waitpid
            def fail_once(pid, options):
                os.waitpid = waitpid
                raise OSError("synthetic reaping failure")

            os.waitpid = fail_once

        def work(deadline, watchdog):
            assert signal.getsignal(signal.SIGCHLD) == signal.SIG_DFL
            with watched_lock(lock, deadline, deadline, watchdog):
                marker.write_text(str(os.getpid()))
                if case == "monitoring_failure":
                    time.sleep(20)
            return 0

        code = runtime.supervise(10, work, unknown=3)
        if case == "parent_mismatch":
            assert not marker.exists()
            raise SystemExit(code)
        worker = int(marker.read_text())
        assert not Path(f"/proc/{worker}").exists()
        from recovery.scheduled_backup import RecoveryRunLock
        with RecoveryRunLock(lock):
            pass
        raise SystemExit(code)
    """)
    result = subprocess.run(
        [sys.executable, "-c", program, case, str(tmp_path / "lock")],
        cwd=Path(__file__).resolve().parents[2],
        timeout=8,
    )
    assert result.returncode == (0 if case == "sigchld_ignored" else 3)
