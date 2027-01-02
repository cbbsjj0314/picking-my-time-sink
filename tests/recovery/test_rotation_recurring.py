import multiprocessing
import os
import signal
import stat
import sys
import tempfile
import time
from datetime import timedelta
from pathlib import Path

import pytest
import test_rotation_a8 as a8
from test_rotation_a8 import APPROVAL, EXECUTION, PINS, add_generation

from recovery import rotation_recurring as monthly
from recovery import rotation_runtime as rt

env = a8.env
supervisor = rt.supervise


@pytest.fixture
def cycle(env, monkeypatch):
    data = env
    data["parent"] = data["parent"] / "monthly"
    data["parent"].mkdir(mode=0o700)
    data["runtime"]["private_parent"] = str(data["parent"])
    for i in range(12):
        add_generation(data, f"example-{i}", timedelta(minutes=17 - i))
    monkeypatch.setattr(monthly.wsl, "client_for", data["client"])
    monkeypatch.setattr(monthly.executor, "client_for", data["client"])
    monkeypatch.setattr(rt, "client_for", data["client"])
    monkeypatch.setattr(
        rt, "supervise", lambda seconds, work, **kwargs: work(time.monotonic() + seconds, None)
    )
    return data


def call(data, action, name="first", **details):
    return monthly.dispatch(
        {
            "action": action,
            "round": name,
            "details": details,
            "bindings": data["bindings"],
            "runtime": data["runtime"],
        }
    )


def confirm(name, offset):
    return {
        "round": name,
        "pins": PINS,
        "checked_at_utc": monthly.stamp(monthly.now() - timedelta(seconds=offset)),
    }


def prepare(data, name="first", **changes):
    request = {
        "gate_ref": APPROVAL,
        "writer_env": str(data["writer"]),
        "confirmation": confirm(name, 30),
        "execution": dict(EXECUTION, max_deletions=30),
        "expires_utc": monthly.stamp(monthly.now() + timedelta(hours=2)),
    }
    return call(data, "survey", name, **{**request, **changes})


def approval(data, name="first"):
    return {
        "reference": APPROVAL.rsplit("-", 1)[0] + ("-2" if name == "first" else "-3"),
        "log_commit": "b" * 40,
        "confirmation": confirm(name, 1),
        "digests": monthly.load(data["parent"] / name / "digests.json"),
    }


def close(data, name):
    assert call(data, "close", name, reason="next_backup_pass", confirmed=True)["next"] == "closed"


@pytest.mark.parametrize("fragment", [b"", b'{"dump_filename":'])
def test_interrupted_capture_preserves_entire_round(cycle, fragment):
    with pytest.raises(ValueError):
        prepare(cycle, execution=dict(EXECUTION, max_deletions=1))
    folder = cycle["parent"] / "first"
    captures = folder / "survey/captures"
    dumps = list(captures.rglob("*.dump"))
    assert len(dumps) > 1
    manifest = dumps[0].parent / "manifest.json"
    manifest.write_bytes(fragment)
    assert call(cycle, "status")["next"] == "survey_failed"
    with pytest.raises(ValueError):
        call(cycle, "close", reason="never_started", confirmed=False)
    with pytest.raises(ValueError):
        prepare(cycle, "second")
    assert call(cycle, "close", reason="never_started", confirmed=True)["next"] == "closed"
    assert prepare(cycle, "second")["cleanup"] == {"count": 0, "bytes": 0}
    assert monthly.load(cycle["parent"] / "second/copies.json") == {}
    assert call(cycle, "execute", "second", **approval(cycle, "second"))["next"] == "verified"
    assert manifest.read_bytes() == fragment
    assert all(path.is_file() for path in dumps)


def test_interruption_before_request_does_not_block_new_survey(cycle):
    folder = cycle["parent"] / "first"
    folder.mkdir(mode=0o700)
    assert call(cycle, "status")["next"] == "survey_failed"
    with pytest.raises(ValueError):
        call(cycle, "close", reason="never_started", confirmed=False)
    with pytest.raises(ValueError):
        prepare(cycle, "second")
    assert call(cycle, "close", reason="never_started", confirmed=True)["next"] == "closed"
    assert prepare(cycle, "second")["cleanup"] == {"count": 0, "bytes": 0}
    assert monthly.load(cycle["parent"] / "second/copies.json") == {}
    assert not (folder / "request.json").exists()
    assert not cycle["transport"].deletes


def change_copy_device(monkeypatch, parent, *, foreign=False):
    """Simulate a remount or a foreign dump without touching a real mount."""
    original = os.stat
    inodes = {path.stat().st_ino for path in (parent / "first").rglob("*.dump")}

    def observed(path, *args, **kwargs):
        info = original(path, *args, **kwargs)
        if (path == parent and not foreign) or info.st_ino in inodes:
            fields = list(info)
            fields[stat.ST_DEV] += 1
            times = {"st_mtime_ns": info.st_mtime_ns, "st_ctime_ns": info.st_ctime_ns}
            return os.stat_result(fields, times)
        return info

    monkeypatch.setattr(os, "stat", observed)


@pytest.mark.parametrize("remounted", [False, True])
def test_two_rounds(cycle, monkeypatch, remounted):
    first = cycle["parent"] / "first"
    assert prepare(cycle)["delete"]["count"] > 0
    with pytest.raises(ValueError):
        prepare(cycle, "other")
    add_generation(cycle, "recent", timedelta(minutes=2))
    assert call(cycle, "execute", **approval(cycle))["added"]["count"] == 1
    with monkeypatch.context() as mount:
        if remounted:
            change_copy_device(mount, cycle["parent"])
        close(cycle, "first")
        before = monthly.copies(first, cycle["runtime"]["uid"])
    closed = (first / "closed.json").read_bytes()
    extra = next(first.rglob("*.dump")).parent / "other.dump"
    extra.write_bytes(b"outside")
    records = list(first.rglob("manifest.json")) + [first / "execution/journal.jsonl"]
    for i in range(10):
        add_generation(cycle, f"next-{i}", timedelta(seconds=100 - i))
    summary = prepare(cycle, "second")
    expected = monthly.copies(first, cycle["runtime"]["uid"])
    assert expected and expected == {
        path: [row[0] - int(remounted), *row[1:]] for path, row in before.items()
    }
    approved = monthly.load(cycle["parent"] / "second/copies.json")
    assert approved["first"] == {"closed_sha256": rt.digest(closed), "copies": expected}
    assert summary["cleanup"] == {
        "count": len(expected),
        "bytes": sum(row[3] for row in expected.values()),
    }
    assert call(cycle, "execute", "second", **approval(cycle, "second"))["next"] == "verified"
    close(cycle, "second")
    assert (first / "closed.json").read_bytes() == closed
    assert monthly.load(first / "cleaned.json") == {"sha256": rt.digest(closed)}
    assert list(first.rglob("*.dump")) == [extra]
    assert all(path.is_file() for path in records)
    assert monthly.copies(cycle["parent"] / "second", cycle["runtime"]["uid"])
    if remounted:
        parent = cycle["parent"]
        assert set(
            monthly.eligible(parent, parent / "third", cycle["runtime"]["uid"], rt.INPUT_BYTES)
        ) == {"second"}
        (first / "cleaned.json").write_bytes(rt.canonical({"sha256": "0" * 64}))
        with pytest.raises(monthly.Refusal, match="previous_round"):
            prepare(cycle, "third")


@pytest.mark.parametrize("case", ["absent", "other_round", "expired", "limit"])
def test_no_survey_without_authority(cycle, case):
    changes = {
        "absent": {"confirmation": None},
        "other_round": {"confirmation": confirm("old", 1)},
        "expired": {"expires_utc": monthly.stamp(monthly.now() - timedelta(seconds=3))},
        "limit": {"execution": dict(EXECUTION, max_new_generations=16)},
    }
    with pytest.raises(ValueError):
        prepare(cycle, **changes[case])
    assert not (cycle["parent"] / "first").exists()


def pin_candidate(cycle, request):
    plan = monthly.load(cycle["parent"] / "first/plan.json")
    target = plan["targets"][0]
    manifest = cycle["root"] / "completed" / target / "manifest.json"
    pin = {"generation_id": target, "manifest_sha256": rt.digest(manifest.read_bytes())}
    assert pin["manifest_sha256"] == plan["records"][target]["hashes"]["manifest.json"]
    request["confirmation"]["pins"] = dict(PINS, pins=[pin])
    return target


@pytest.mark.parametrize(
    "case",
    [
        "missing",
        "gate",
        "plan",
        "execution",
        "pins",
        "copies",
        "expired",
        "log",
    ],
)
def test_gate_before_executor(cycle, case, monkeypatch):
    prepare(cycle)
    folder = cycle["parent"] / "first"
    request = approval(cycle)
    if case == "missing":
        request = {}
    elif case == "gate":
        request["reference"] = APPROVAL
    elif case in ("plan", "execution", "copies"):
        path = folder / f"{case}.json"
        path.write_bytes(path.read_bytes() + b" ")
    elif case == "pins":
        pin_candidate(cycle, request)
    elif case == "expired":
        later = monthly.now() + timedelta(hours=3)
        monkeypatch.setattr(monthly, "now", lambda: later)
        request["confirmation"] = confirm("first", 1)
    elif case == "log":
        request["log_commit"] = ""
    with pytest.raises(ValueError):
        call(cycle, "execute", **request)
    if case == "pins":
        assert call(cycle, "status") == {"next": "expired"}
        with pytest.raises(ValueError):
            call(cycle, "execute", **approval(cycle))
    assert not (folder / "started.json").exists()
    assert not cycle["transport"].deletes


def observe_pin_comparison(patch, *, interrupt=False):
    confirm_pins = monthly.confirmation
    compared = []

    class ObservedPins(dict):
        def __ne__(self, expected):
            changed = super().__ne__(expected)
            compared.append(changed)
            if changed and interrupt:
                raise KeyboardInterrupt
            return changed

    patch.setattr(monthly, "confirmation", lambda *args: ObservedPins(confirm_pins(*args)))
    return compared


@pytest.mark.parametrize("stop", ["published", "mismatch"])
def test_interrupted_pin_check_blocks_stale_approval(cycle, monkeypatch, stop):
    prepare(cycle)
    folder = cycle["parent"] / "first"
    stale = approval(cycle)
    request = approval(cycle)
    target = pin_candidate(cycle, request)
    objects = cycle["transport"].objects.copy()
    publish = monthly.save

    def stop_after_publish(path, record):
        publish(path, record)
        if path.name == "invalidated.json" and stop == "published":
            raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(monthly, "save", stop_after_publish)
        compared = observe_pin_comparison(patch, interrupt=stop == "mismatch")
        with pytest.raises(monthly.Refusal):
            call(cycle, "execute", **request)

    with pytest.raises(monthly.Refusal):
        call(cycle, "execute", **stale)
    assert compared == ([True] if stop == "mismatch" else [])
    assert monthly.load(folder / "invalidated.json") == request
    assert call(cycle, "status") == {"next": "expired"}
    assert not (folder / "started.json").exists()
    assert not cycle["transport"].deletes and cycle["transport"].objects == objects
    assert (cycle["root"] / "completed" / target / "manifest.json").is_file()
    with pytest.raises(monthly.Refusal):
        call(cycle, "close", reason="never_started", confirmed=False)
    call(cycle, "close", reason="never_started", confirmed=True)
    fresh = confirm("second", 30)
    fresh["pins"] = request["confirmation"]["pins"]
    assert prepare(cycle, "second", confirmation=fresh)["next"] == "review"
    revised = monthly.load(cycle["parent"] / "second/plan.json")
    assert target in revised["retained"] and target not in revised["targets"]
    replay = approval(cycle, "second")
    replay["confirmation"] = dict(confirm("second", 1), pins=fresh["pins"])
    replay["reference"] = stale["reference"]
    with pytest.raises(monthly.Refusal, match="comment_used"):
        call(cycle, "execute", "second", **replay)
    assert not cycle["transport"].deletes
    replay["reference"] = approval(cycle, "second")["reference"]
    assert call(cycle, "execute", "second", **replay)["next"] == "verified"
    assert (cycle["root"] / "completed" / target / "manifest.json").is_file()


def test_legacy_confirmation_needs_matching_start_evidence(cycle, monkeypatch):
    prepare(cycle)
    folder = cycle["parent"] / "first"
    request = approval(cycle)
    with monkeypatch.context() as patch:
        patch.setattr(rt, "supervise", lambda *_, **options: options["unknown"])
        assert call(cycle, "execute", **request)["next"] == "unknown"
    barrier = folder / "invalidated.json"
    barrier.write_bytes(rt.canonical(request["confirmation"]))
    with pytest.raises(monthly.Refusal, match="comment_used"):
        exceptional(cycle, reference=request["reference"])
    assert exceptional(cycle)["next"] == "closed"
    assert prepare(cycle, "second")["next"] == "review"
    with pytest.raises(monthly.Refusal, match="comment_used"):
        call(
            cycle,
            "execute",
            "second",
            **{**approval(cycle, "second"), "reference": request["reference"]},
        )
    assert not cycle["transport"].deletes


@pytest.mark.parametrize("damage", ["missing", "legacy", "changed", "unreadable"])
def test_uncertain_pre_start_approval_blocks_reuse(cycle, damage):
    prepare(cycle)
    request = approval(cycle)
    pin_candidate(cycle, request)
    with pytest.raises(monthly.Refusal, match="pins_changed"):
        call(cycle, "execute", **request)
    call(cycle, "close", reason="never_started", confirmed=True)
    path = cycle["parent"] / "first/invalidated.json"
    if damage == "missing":
        path.unlink()
    elif damage == "legacy":
        path.write_bytes(rt.canonical(request["confirmation"]))
    elif damage == "changed":
        path.write_bytes(rt.canonical({**request, "reference": request["reference"] + "9"}))
    else:
        path.chmod(0o644)
    with pytest.raises(monthly.Refusal, match="approval_history"):
        prepare(cycle, "second")
    assert not cycle["transport"].deletes


@pytest.mark.parametrize("stop", ["pins_changed", "start_write", "start_rename", "directory_sync"])
def test_consumed_comment_cannot_authorize_another_round(cycle, monkeypatch, stop):
    prepare(cycle)
    folder = cycle["parent"] / "first"
    request = approval(cycle)
    publish, sync = monthly.publish_exclusive, os.fsync

    def fail_write(*_):
        raise OSError("start write failed")

    def interrupt(directory, source, target):
        if target == "started.json" and stop == "start_rename":
            raise KeyboardInterrupt
        publish(directory, source, target)
        if target == "invalidated.json" and stop == "start_write":
            patch.setattr(rt, "write_private", fail_write)

    def fail_sync(fd):
        if (folder / "invalidated.json").exists() and stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError("directory sync failed")
        sync(fd)

    with monkeypatch.context() as patch:
        if stop == "pins_changed":
            pin_candidate(cycle, request)
        elif stop == "directory_sync":
            patch.setattr(os, "fsync", fail_sync)
        else:
            patch.setattr(monthly, "publish_exclusive", interrupt)
        with pytest.raises(monthly.Refusal):
            call(cycle, "execute", **request)
    assert call(cycle, "status")["next"] == "expired"
    assert not (folder / "started.json").exists()
    assert monthly.load(folder / "invalidated.json") == request
    call(cycle, "close", reason="never_started", confirmed=True)
    ref = request["reference"]
    pins = dict(PINS, authority_ref=ref)
    with pytest.raises(monthly.Refusal, match="comment_used"):
        prepare(cycle, "second", gate_ref=ref, confirmation=dict(confirm("second", 30), pins=pins))
    assert prepare(cycle, "second")["next"] == "review"
    fresh = approval(cycle, "second")
    with pytest.raises(monthly.Refusal, match="comment_used"):
        call(cycle, "execute", "second", **{**fresh, "reference": request["reference"]})
    assert not cycle["transport"].deletes
    assert not (cycle["parent"] / "second/invalidated.json").exists()
    with monkeypatch.context() as patch:
        patch.setattr(rt, "supervise", lambda *_, **options: options["unknown"])
        assert call(cycle, "execute", "second", **fresh)["next"] == "unknown"
    with pytest.raises(monthly.Refusal, match="comment_used"):
        exceptional(cycle, "second", reference=request["reference"])
    assert exceptional(cycle, "second")["next"] == "closed"
    assert not cycle["transport"].deletes


@pytest.mark.parametrize("fault", ["write", "rename", "directory_sync"])
def test_pin_comparison_requires_durable_barrier(cycle, monkeypatch, fault):
    prepare(cycle)
    folder = cycle["parent"] / "first"
    request = approval(cycle)
    request["confirmation"] = confirm("first", 10)
    pin_candidate(cycle, request)
    publish, sync = monthly.publish_exclusive, os.fsync
    invoked = []

    def fail_write(*_):
        raise OSError("synthetic write failure")

    def fail_rename(directory, source, target):
        if target == "invalidated.json":
            raise KeyboardInterrupt
        publish(directory, source, target)

    def fail_sync(fd):
        if (folder / "invalidated.json").exists() and stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError("directory sync failed")
        sync(fd)

    with monkeypatch.context() as patch:
        compared = observe_pin_comparison(patch)
        patch.setattr(monthly.executor, "run_execution", lambda *_a, **_kw: invoked.append(1))
        if fault == "write":
            patch.setattr(rt, "write_private", fail_write)
        elif fault == "rename":
            patch.setattr(monthly, "publish_exclusive", fail_rename)
        else:
            patch.setattr(os, "fsync", fail_sync)
        with pytest.raises(monthly.Refusal):
            call(cycle, "execute", **request)
    assert not compared and not invoked and not cycle["transport"].deletes
    assert not (folder / "started.json").exists()
    if fault == "directory_sync":
        assert call(cycle, "status")["next"] == "expired"
    else:
        assert call(cycle, "status")["next"] == "planned"
        fresh = approval(cycle)
        pin_candidate(cycle, fresh)
        with pytest.raises(monthly.Refusal, match="pins_changed"):
            call(cycle, "execute", **fresh)
        assert monthly.load(folder / "invalidated.json") == fresh
        assert not cycle["transport"].deletes


@pytest.mark.parametrize("case", ["digest", "eligible", "approval", "schedule", "capacity"])
def test_pre_boundary_refusal_keeps_the_plan(cycle, case, monkeypatch):
    prepare(cycle)
    request = approval(cycle)
    pin_candidate(cycle, request)
    folder = cycle["parent"] / "first"

    def refuse(*_args, **_kwargs):
        raise ValueError("synthetic precondition")

    with monkeypatch.context() as patch:
        if case == "digest":
            request["digests"]["execution_input_sha256"] = "0" * 64
        elif case == "eligible":
            patch.setattr(monthly, "eligible", lambda *_: {"changed": {}})
        elif case == "approval":
            patch.setattr(monthly.executor, "check_approval", refuse)
        elif case == "schedule":
            patch.setattr(rt, "schedule_window", refuse)
        else:
            patch.setattr(rt, "check_capacity", refuse)
        with pytest.raises(ValueError):
            call(cycle, "execute", **request)
    assert call(cycle, "status")["next"] == "planned"
    assert not (folder / "invalidated.json").exists()
    assert not (folder / "started.json").exists()
    fresh = approval(cycle)
    pin_candidate(cycle, fresh)
    with pytest.raises(monthly.Refusal, match="pins_changed"):
        call(cycle, "execute", **fresh)
    assert not cycle["transport"].deletes


@pytest.mark.parametrize(
    "case",
    [
        "mismatch",
        "partial",
        "verification",
        "rpo",
        "schedule",
        "capacity",
        "lock",
        "too_many",
    ],
)
def test_execution_stop_conditions(cycle, case, monkeypatch):
    prepare(cycle)
    transport = cycle["transport"]
    if case == "mismatch":
        transport.objects.pop(next(iter(transport.objects)))
    elif case == "partial":
        (cycle["root"] / "completed" / "incomplete").mkdir()
    elif case == "verification":
        add_generation(cycle, "unverified", timedelta(minutes=1))
        key = next(
            key for key in transport.objects if "/unverified/" in key and key.endswith(".dump")
        )
        transport.objects[key] = b"!" * len(transport.objects[key])
    elif case == "rpo":
        monkeypatch.setattr(monthly.executor, "check_rpo", lambda *_: rt.require(False))
    elif case == "schedule":
        monkeypatch.setattr(rt, "schedule_window", lambda *_: rt.require(False))
    elif case == "lock":
        with monthly.executor.RecoveryRunLock(cycle["bindings"]["lock_path"]):
            assert call(cycle, "execute", **approval(cycle))["next"] == "refused"
        assert not transport.deletes
        return
    elif case == "capacity":
        monkeypatch.setattr(monthly.executor, "check_capacity", lambda *_: rt.require(False))
    else:
        for i in range(2):
            add_generation(cycle, f"extra-{i}", timedelta(seconds=30 + i))
    if case == "schedule":
        with pytest.raises(ValueError):
            call(cycle, "execute", **approval(cycle))
    else:
        assert call(cycle, "execute", **approval(cycle))["next"] == "refused"
    assert not transport.deletes


@pytest.mark.parametrize("case", ["partial", "unknown"])
def test_interrupted_round_blocks_progress(cycle, monkeypatch, case):
    prepare(cycle)
    if case == "partial":
        monkeypatch.setattr(monthly.executor, "delete_local", lambda *_: rt.require(False))
    else:

        def interrupt(key):
            raise TimeoutError("synthetic")

        cycle["transport"].delete_hook = interrupt
    request = approval(cycle)
    assert call(cycle, "execute", **request)["next"] == case
    assert call(cycle, "status")["next"] == case
    with pytest.raises(ValueError):
        call(cycle, "execute", **request)
    with pytest.raises(ValueError):
        prepare(cycle, "other")
    with pytest.raises(ValueError):
        close(cycle, "first")


@pytest.mark.parametrize(
    "change", ["foreign", "path", "inode", "mode", "size", "mtime", "ctime", "links"]
)
def test_closed_copy_mismatch_blocks_survey(cycle, monkeypatch, change):
    with pytest.raises(ValueError):
        prepare(cycle, execution=dict(EXECUTION, max_deletions=1))
    call(cycle, "close", reason="never_started", confirmed=True)
    folder = cycle["parent"] / "first"
    path = next(folder.rglob("*.dump"))
    if change == "foreign":
        change_copy_device(monkeypatch, cycle["parent"], foreign=True)
    elif change == "links":
        os.link(path, path.with_suffix(".link"))
    elif change == "path":
        path.parent.rename(path.parent.with_name("moved"))
    else:
        identity = monthly._identity
        index = ["device", "inode", "mode", "size", "mtime", "ctime"].index(change)

        def modified(info):
            row = list(identity(info))
            row[index] += 1
            return tuple(row)

        monkeypatch.setattr(monthly, "_identity", modified)
    with pytest.raises(monthly.Refusal, match="previous_round"):
        prepare(cycle, "second")
    assert not cycle["transport"].deletes
    assert not (folder / "cleaned.json").exists()


@pytest.mark.parametrize("case", ["open", "changed", "device", "closed", "copies", "post"])
def test_only_approved_closed_copies_after_verified_execution(cycle, case, monkeypatch):
    first = cycle["parent"] / "first"
    with pytest.raises(ValueError):
        prepare(cycle, execution=dict(EXECUTION, max_deletions=1))
    assert monthly.copies(first, cycle["runtime"]["uid"])
    if case == "open":
        with pytest.raises(ValueError):
            prepare(cycle, "second")
        return
    call(cycle, "close", reason="never_started", confirmed=True)
    prepare(cycle, "second")
    request = approval(cycle, "second")
    if case == "changed":
        path = next(first.rglob("*.dump"))
        path.write_bytes(path.read_bytes())
    elif case == "device":
        change_copy_device(monkeypatch, cycle["parent"])
    elif case == "closed":
        path = first / "closed.json"
        earlier = monthly.stamp(monthly.now() - timedelta(minutes=1))
        path.write_bytes(rt.canonical(dict(monthly.load(path), at_utc=earlier)))
    elif case == "copies":
        (cycle["parent"] / "second/copies.json").write_bytes(b"{}")
    if case == "post":
        monkeypatch.setattr(monthly, "verify_result", lambda *_: 1)
        assert call(cycle, "execute", "second", **request)["next"] == "post_failed"
        with pytest.raises(ValueError):
            prepare(cycle, "third")
    else:
        with pytest.raises(ValueError):
            call(cycle, "execute", "second", **request)
        assert not cycle["transport"].deletes
    assert monthly.copies(first, cycle["runtime"]["uid"])


@pytest.mark.skipif(sys.platform != "linux", reason="A8 supervisor requires Linux prctl")
def test_linux_worker_cycle(cycle, monkeypatch):
    # The executor and post-check run in separate forked workers.
    with multiprocessing.get_context("fork").Manager() as manager:
        transport = cycle["transport"]
        transport.objects = manager.dict(transport.objects)
        monkeypatch.setattr(rt, "supervise", supervisor)
        prepare(cycle)
        assert call(cycle, "execute", **approval(cycle))["next"] == "verified"
        close(cycle, "first")


def test_status_sanitized(cycle, monkeypatch, capsys):
    prepare(cycle)
    summary = cycle["parent"] / "first" / "summary.json"
    value = monthly.load(summary)
    value["pins"] = "sensitive"
    summary.write_bytes(rt.canonical(value))
    monkeypatch.setattr(sys, "argv", ["monthly"])
    monkeypatch.setattr(rt, "read_stdin", lambda: None)
    monkeypatch.setattr(monthly, "dispatch", lambda _: call(cycle, "status"))
    assert monthly.main() == 1
    output = capsys.readouterr()
    assert rt.decode(output.out) == {
        "next": "refused_check_status",
        "failure": "input_or_environment",
    }
    assert not output.err


def exceptional(data, name="first", **changes):
    details = {
        "reason": "exceptional",
        "confirmed": True,
        "worker_stopped": True,
        "local_checked": True,
        "r2_checked": True,
        "reference": APPROVAL.rsplit("-", 1)[0] + "-9",
    }
    return call(data, "close", name, **{**details, **changes})


def ordinary(data, **changes):
    return call(data, "close", **{"reason": "no_delete", "confirmed": True, **changes})


@pytest.mark.parametrize("case", ["before_journal", "preflight", "not_sent"])
def test_refusal_can_release_copies_without_replaying(cycle, monkeypatch, case):
    prepare(cycle)
    folder = cycle["parent"] / "first"
    if case == "before_journal":
        cycle["writer"].chmod(0o644)
    elif case == "preflight":
        objects = cycle["transport"].objects
        key = next(iter(objects))
        previous = objects.pop(key)
    else:
        schedule = monthly.executor.schedule_window

        def stop_before_delete(*args):
            journal = folder / "execution/journal.jsonl"
            if journal.is_file() and b'"intent"' in journal.read_bytes():
                raise ValueError("synthetic")
            schedule(*args)

        monkeypatch.setattr(monthly.executor, "schedule_window", stop_before_delete)
    request = approval(cycle)
    result = call(cycle, "execute", **request)
    assert result["next"] == "refused"
    assert result["failure"] == ("preflight" if case == "before_journal" else "pre_delete")
    if case == "not_sent":
        assert b'"not_sent"' in (folder / "execution/journal.jsonl").read_bytes()
    with pytest.raises(ValueError):
        ordinary(cycle, confirmed=False)
    with pytest.raises(ValueError):
        prepare(cycle, "other")
    if case == "preflight":
        cycle["transport"].objects[key] = previous
    assert ordinary(cycle)["next"] == "closed"
    with pytest.raises(ValueError):
        call(cycle, "execute", **request)
    assert prepare(cycle, "second")["cleanup"]["count"] > 0
    assert not cycle["transport"].deletes
    if case == "preflight":
        assert call(cycle, "execute", "second", **approval(cycle, "second"))["next"] == "verified"
        assert not list(folder.rglob("*.dump"))
        assert (folder / "execution/journal.jsonl").is_file()


@pytest.mark.parametrize(
    "case",
    [
        "deleted_journal",
        "torn",
        "worker",
        "code",
        "receipt",
        "sent",
        "unreadable",
        "missing_result",
    ],
)
def test_inconclusive_refusal_needs_separate_authority(cycle, case):
    prepare(cycle)
    folder = cycle["parent"] / "first"
    cycle["transport"].objects.pop(next(iter(cycle["transport"].objects)))
    assert call(cycle, "execute", **approval(cycle))["next"] == "refused"
    journal = folder / "execution/journal.jsonl"
    result = folder / "result.json"
    if case == "deleted_journal":
        journal.unlink()
    elif case == "torn":
        journal.write_bytes(journal.read_bytes()[:-1])
    elif case == "worker":
        result.write_bytes(rt.canonical({**monthly.load(result), "worker_exited": False}))
    elif case == "code":
        result.write_bytes(rt.canonical({**monthly.load(result), "executor_code": 2}))
    elif case == "receipt":
        (folder / "refusal.json").unlink()
    elif case == "sent":
        journal.write_bytes(journal.read_bytes() + b'{"status":"acknowledged"}\n')
    elif case == "unreadable":
        journal.chmod(0o644)
    else:
        result.unlink()
    with pytest.raises(ValueError):
        ordinary(cycle)
    with pytest.raises(ValueError):
        prepare(cycle, "second")
    assert exceptional(cycle)["next"] == "closed"
    assert not cycle["transport"].deletes


@pytest.mark.parametrize("case", ["partial", "unknown", "post_failed"])
def test_exceptional_closure_preserves_copies_and_consumes_comment(cycle, monkeypatch, case):
    prepare(cycle)
    if case == "partial":
        monkeypatch.setattr(monthly.executor, "delete_local", lambda *_: rt.require(False))
    elif case == "unknown":
        monkeypatch.setattr(rt, "supervise", lambda *_, **options: options["unknown"])
    else:
        monkeypatch.setattr(monthly, "verify_result", lambda *_: 1)
    request = approval(cycle)
    assert call(cycle, "execute", **request)["next"] == case
    deletes = list(cycle["transport"].deletes)
    for key in ("worker_stopped", "confirmed", "local_checked", "r2_checked"):
        with pytest.raises(ValueError):
            exceptional(cycle, **{key: False})
    for ref in (APPROVAL, request["reference"], "", APPROVAL.replace("/pull/1#", "/pull/8#")):
        with pytest.raises(ValueError):
            exceptional(cycle, reference=ref)
    with pytest.raises(ValueError):
        prepare(cycle, "second")
    assert exceptional(cycle)["next"] == "closed"
    assert cycle["transport"].deletes == deletes
    with pytest.raises(ValueError):
        call(cycle, "execute", **request)
    monkeypatch.setattr(
        rt, "supervise", lambda seconds, work, **kwargs: work(time.monotonic() + seconds, None)
    )
    for i in range(10):
        add_generation(cycle, f"later-{i}", timedelta(seconds=100 - i))
    if case == "partial":
        # The synthetic first remote generation is gone. Keep the inconsistent source blocked.
        with pytest.raises(ValueError):
            prepare(cycle, "second")
        assert (cycle["parent"] / "second/request.json").is_file()
        return
    assert prepare(cycle, "second")["cleanup"] == {"count": 0, "bytes": 0}
    second = approval(cycle, "second")
    second["reference"] = monthly.load(cycle["parent"] / "first/closed.json")["reference"]
    with pytest.raises(ValueError):
        call(cycle, "execute", "second", **second)
    assert cycle["transport"].deletes == deletes


def test_hold_interrupted_cleanup_across_future_rounds(cycle, monkeypatch):
    prepare(cycle)
    call(cycle, "execute", **approval(cycle))
    close(cycle, "first")
    for i in range(10):
        add_generation(cycle, f"next-{i}", timedelta(seconds=120 - i))
    assert prepare(cycle, "second")["cleanup"]["count"] > 1
    first = cycle["parent"] / "first"
    second = cycle["parent"] / "second"
    with monkeypatch.context() as patch:

        def stop_after_one(parent, approved, uid):
            only = approved["first"]["copies"]
            path = first / next(iter(only))
            path.unlink()
            raise OSError("synthetic sensitive path")

        patch.setattr(monthly, "cleanup", stop_after_one)
        result = call(cycle, "execute", "second", **approval(cycle, "second"))
        assert result == {"next": "cleanup_incomplete", "failure": "private_io"}
        assert monthly.load(second / "result.json")["phase"] == "cleanup"
    retained = {file for root in (first, second) for file in root.rglob("*.dump")}
    assert any(file.is_relative_to(first) for file in retained)
    assert any(file.is_relative_to(second) for file in retained)
    with pytest.raises(ValueError):
        prepare(cycle, "third")
    assert exceptional(cycle, "second")["next"] == "closed"
    for i in range(10):
        add_generation(cycle, f"last-{i}", timedelta(seconds=80 - i))
    assert prepare(cycle, "third")["cleanup"] == {"count": 0, "bytes": 0}
    request = approval(cycle, "third")
    request["reference"] = APPROVAL.rsplit("-", 1)[0] + "-5"
    assert call(cycle, "execute", "third", **request)["next"] == "verified"
    assert all(path.is_file() for path in retained)


def test_private_diagnostics_before_and_after_creation(cycle, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["monthly"])
    monkeypatch.setattr(
        rt,
        "read_stdin",
        lambda: {
            "round": "first",
            "action": "survey",
            "bindings": cycle["bindings"],
            "runtime": cycle["runtime"],
            "details": {
                "confirmation": None,
                "gate_ref": APPROVAL,
                "writer_env": str(cycle["writer"]),
                "execution": EXECUTION,
                "expires_utc": "invalid",
            },
        },
    )
    assert monthly.main() == 1
    output = capsys.readouterr()
    assert rt.decode(output.out)["failure"] == "pin_confirmation"
    assert not output.err
    assert not (cycle["parent"] / "first").exists()
    evidence = monthly.load(next((cycle["parent"] / ".failures").iterdir()))
    assert evidence["phase"] == "survey_input" and evidence["category"] == "pin_confirmation"
    with pytest.raises(ValueError):
        prepare(cycle, execution=dict(EXECUTION, max_deletions=1))
    failed = monthly.load(cycle["parent"] / "first/failure.json")
    assert failed["phase"] == "planning" and failed["category"] == "deletion_limit"
    assert call(cycle, "status")["failure"] == "deletion_limit"


def test_unsynced_refusal_receipt_cannot_release_copies(cycle, monkeypatch):
    prepare(cycle)
    folder = cycle["parent"] / "first"
    sync = os.fsync

    def fail_sync(fd):
        if (folder / "refusal.json").exists() and stat.S_ISDIR(os.fstat(fd).st_mode):
            patch.setattr(os, "fsync", sync)
            raise OSError("receipt directory sync failed")
        sync(fd)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", fail_sync)
        patch.setattr(monthly.executor, "run_execution", lambda *_a, **_kw: 1)
        result = call(cycle, "execute", **approval(cycle))
    assert result == {"next": "refused", "failure": "refusal_unverified"}
    assert (folder / "refusal.json").is_file()
    with pytest.raises(ValueError):
        ordinary(cycle)
    assert exceptional(cycle)["next"] == "closed"
    retained = list(folder.rglob("*.dump"))
    assert retained
    assert prepare(cycle, "second")["cleanup"]["count"] == 0
    assert not cycle["transport"].deletes
    assert call(cycle, "execute", "second", **approval(cycle, "second"))["next"] == "verified"
    assert all(path.is_file() for path in retained)


@pytest.mark.parametrize("case", ["no_worker", "lost_exit", "contradictory_finish"])
def test_refusal_requires_independent_evidence(cycle, monkeypatch, case):
    prepare(cycle)
    folder = cycle["parent"] / "first"
    cycle["transport"].objects.pop(next(iter(cycle["transport"].objects)))
    if case == "contradictory_finish":
        record = monthly.executor.Journal.record

        def inconsistent(journal, **event):
            if event["event"] == "finish":
                event["status"] = "completed"
            record(journal, **event)

        monkeypatch.setattr(monthly.executor.Journal, "record", inconsistent)
    else:

        def supervise(seconds, work, **options):
            if case == "no_worker":
                return 1
            assert work(time.monotonic() + seconds, None) == 1
            return options["unknown"]

        monkeypatch.setattr(rt, "supervise", supervise)
    result = call(cycle, "execute", **approval(cycle))
    if case == "lost_exit":
        assert (folder / "refusal.json").is_file()
        assert result == {"next": "unknown", "failure": "worker_unknown"}
    else:
        assert result == {"next": "refused", "failure": "refusal_unverified"}
    with pytest.raises(ValueError):
        ordinary(cycle)
    assert not cycle["transport"].deletes
    assert exceptional(cycle)["next"] == "closed"


@pytest.mark.skipif(sys.platform != "linux", reason="A8 supervisor requires Linux prctl")
def test_forked_pre_journal_refusal(cycle, monkeypatch):
    monkeypatch.setattr(rt, "supervise", supervisor)
    prepare(cycle)
    cycle["writer"].chmod(0o644)
    assert call(cycle, "execute", **approval(cycle))["next"] == "refused"
    assert ordinary(cycle)["next"] == "closed"
    assert prepare(cycle, "second")["cleanup"]["count"] > 0


@pytest.mark.parametrize(
    "filename",
    [
        "request.json",
        "plan.json",
        "execution.json",
        "copies.json",
        "digests.json",
        "summary.json",
        "started.json",
        "current.json",
        "invalidated.json",
        "refusal.json",
        "post.json",
        "cleanup.json",
        "cleaned.json",
        "result.json",
        "closed.json",
        "failure.json",
    ],
)
@pytest.mark.parametrize("published", [False, True], ids=["before", "after"])
def test_interrupted_publication(cycle, filename, monkeypatch, published):
    folder = cycle["parent"] / "first"
    folder.mkdir(mode=0o700)
    final = folder / filename
    payload = rt.canonical({"synthetic": 42})
    publish = monthly.publish_exclusive

    def interrupt(directory, source, target):
        assert target == filename and not os.path.lexists(final)
        assert rt.private_file(folder / source, os.getuid(), len(payload)) == payload
        if published:
            publish(directory, source, target)
        os.kill(os.getpid(), signal.SIGKILL)

    def child():
        monthly.publish_exclusive = interrupt
        monthly.publish(final, payload)

    process = multiprocessing.get_context("fork").Process(target=child)
    process.start()
    process.join(timeout=5)
    assert process.exitcode == -signal.SIGKILL
    if not published:
        assert not os.path.lexists(final)
        monthly.publish(final, payload)
    else:
        assert list(folder.iterdir()) == [final]
    assert monthly.load(final) == {"synthetic": 42}
    assert stat.S_IMODE(final.stat().st_mode) == 0o600 and final.stat().st_nlink == 1

    def compete(directory, source, target):
        rt.write_private(folder / target, b"existing")
        publish(directory, source, target)

    monkeypatch.setattr(monthly, "publish_exclusive", compete)
    with pytest.raises(FileExistsError):
        monthly.save(folder / "other.json", {"changed": True})
    assert (folder / "other.json").read_bytes() == b"existing"
    assert (folder / "other.json").stat().st_nlink == 1


@pytest.mark.parametrize("filename", ["request.json", "plan.json", "summary.json", "closed.json"])
def test_interrupted_survey_record_does_not_block_closure(cycle, monkeypatch, filename):
    folder = cycle["parent"] / "first"
    if filename == "closed.json":
        with pytest.raises(ValueError):
            prepare(cycle, execution=dict(EXECUTION, max_deletions=1))
    publish = monthly.publish_exclusive

    def partial_write(path, data):
        with path.open("xb") as output:
            output.write(data[:3])
        raise OSError("interrupted staging")

    def stop(directory, source, target):
        if target == filename:
            raise KeyboardInterrupt
        publish(directory, source, target)

    with monkeypatch.context() as patch:
        if filename == "request.json":
            patch.setattr(rt, "write_private", partial_write)
        else:
            patch.setattr(monthly, "publish_exclusive", stop)
        with pytest.raises(ValueError):
            if filename == "closed.json":
                call(cycle, "close", reason="never_started", confirmed=True)
            else:
                prepare(cycle)
    assert not (folder / filename).exists()
    assert call(cycle, "status")["next"] == "survey_failed"
    call(cycle, "close", reason="never_started", confirmed=True)
    assert prepare(cycle, "second")["next"] == "review"
    if filename == "request.json":
        assert list(folder.glob(".pending-*"))
        cycle["writer"].chmod(0o644)
        assert call(cycle, "execute", "second", **approval(cycle, "second"))["next"] == "refused"
    assert not cycle["transport"].deletes


@pytest.mark.parametrize("filename", ["started.json", "current.json"])
@pytest.mark.parametrize("boundary", ["rename", "directory_sync"])
def test_execution_requires_durable_approval(cycle, monkeypatch, filename, boundary):
    prepare(cycle)
    folder = cycle["parent"] / "first"
    publish, sync = monthly.publish_exclusive, os.fsync
    published = False
    invoked = []

    def hook(directory, source, target):
        nonlocal published
        if target == filename and boundary == "rename":
            raise OSError("interrupted")
        publish(directory, source, target)
        published = target == filename

    def sync_hook(fd):
        if published and stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError("not durable")
        sync(fd)

    with monkeypatch.context() as patch:
        patch.setattr(monthly, "publish_exclusive", hook)
        patch.setattr(os, "fsync", sync_hook)
        patch.setattr(monthly.executor, "run_execution", lambda *_a, **_kw: invoked.append(1))
        with pytest.raises(ValueError):
            call(cycle, "execute", **approval(cycle))
    assert not invoked and not cycle["transport"].deletes
    if boundary == "directory_sync":
        assert monthly.load(folder / filename)
        assert (folder / filename).stat().st_nlink == 1
    else:
        assert not (folder / filename).exists()
    if filename == "started.json" and boundary == "rename":
        assert call(cycle, "status")["next"] == "expired"
        with pytest.raises(ValueError):
            call(cycle, "execute", **approval(cycle))
        call(cycle, "close", reason="never_started", confirmed=True)
        assert prepare(cycle, "second")["next"] == "review"
    else:
        assert call(cycle, "status")["next"] == "unknown"
        with pytest.raises(ValueError):
            call(cycle, "execute", **approval(cycle))
        assert exceptional(cycle)["next"] == "closed"
        assert prepare(cycle, "second")["next"] == "review"


@pytest.mark.parametrize("filename", ["result.json", "post.json", "cleanup.json"])
def test_interrupted_completion_never_replays(cycle, monkeypatch, filename):
    prepare(cycle)
    folder = cycle["parent"] / "first"
    publish = monthly.publish_exclusive

    def stop(directory, source, target):
        if target == filename:
            raise OSError("interrupted")
        publish(directory, source, target)

    with monkeypatch.context() as patch:
        patch.setattr(monthly, "publish_exclusive", stop)
        if filename == "result.json":
            with pytest.raises(ValueError):
                call(cycle, "execute", **approval(cycle))
        else:
            call(cycle, "execute", **approval(cycle))
    assert not (folder / filename).exists()
    assert call(cycle, "status")["next"] in ("unknown", "post_failed", "cleanup_incomplete")
    sent = list(cycle["transport"].deletes)
    assert sent
    with pytest.raises(ValueError):
        call(cycle, "execute", **approval(cycle))
    assert exceptional(cycle)["next"] == "closed"
    for i in range(10):
        add_generation(cycle, f"later-{i}", timedelta(seconds=100 - i))
    assert prepare(cycle, "second")["cleanup"]["count"] == 0
    assert cycle["transport"].deletes == sent


def test_post_worker_killed_inside_verification_preserves_evidence(cycle, monkeypatch):
    prepare(cycle)
    folder = cycle["parent"] / "first"
    original = tempfile.mkdtemp
    parent_pid = os.getpid()
    outcomes = []

    def interrupt(*args, **kwargs):
        root = Path(original(*args, **kwargs))
        if (folder / "post").is_dir() and "-verify-" in root.name:
            assert os.getpid() != parent_pid
            (root / "evidence").write_bytes(b"synthetic")
            os.kill(os.getpid(), signal.SIGKILL)
        return str(root)

    def supervise(seconds, work, *, unknown):
        end = time.monotonic() + seconds
        if not (folder / "execution").exists():
            return work(end, None)
        child = multiprocessing.get_context("fork").Process(target=work, args=(end, None))
        child.start()
        child.join(timeout=10)
        outcomes.append(child.exitcode)
        return unknown

    with monkeypatch.context() as patch:
        patch.setattr(tempfile, "mkdtemp", interrupt)
        patch.setattr(rt, "supervise", supervise)
        assert call(cycle, "execute", **approval(cycle))["next"] == "post_failed"
    assert outcomes == [-signal.SIGKILL]
    evidence = next(folder.rglob("evidence"))
    assert evidence.parent.parent == folder
    assert set(cycle["parent"].iterdir()) == {folder}
    dumps = list(folder.rglob("*.dump"))
    journal = folder / "execution/journal.jsonl"
    assert dumps and journal.exists()
    with pytest.raises(ValueError):
        prepare(cycle, "second")
    assert exceptional(cycle)["next"] == "closed"
    for i in range(10):
        add_generation(cycle, f"later-{i}", timedelta(seconds=90 - i))
    assert prepare(cycle, "second")["cleanup"] == {"count": 0, "bytes": 0}
    assert evidence.read_bytes() == b"synthetic"
    assert all(path.is_file() for path in [*dumps, journal])


def test_renewal_does_not_release_old_gate_for_other_roles(cycle, monkeypatch):
    prepare(cycle)
    # No destructive approval was ever submitted in the first round.
    later = monthly.now() + timedelta(hours=3)
    with monkeypatch.context() as clock:
        clock.setattr(monthly, "now", lambda: later)
        call(cycle, "close", reason="never_started", confirmed=True)
    renewed = APPROVAL.rsplit("-", 1)[0] + "-8"
    pins = dict(PINS, authority_ref=renewed)
    prepare(cycle, "second", gate_ref=renewed, confirmation=dict(confirm("second", 30), pins=pins))
    request = approval(cycle, "second")
    request["confirmation"]["pins"] = pins
    with pytest.raises(monthly.Refusal, match="comment_used"):
        call(cycle, "execute", "second", **{**request, "reference": APPROVAL})
    assert not (cycle["parent"] / "second/started.json").exists()
    assert not cycle["transport"].deletes
    with monkeypatch.context() as patch:
        patch.setattr(rt, "supervise", lambda *_, **options: options["unknown"])
        assert call(cycle, "execute", "second", **request)["next"] == "unknown"
    with pytest.raises(monthly.Refusal, match="comment_used"):
        exceptional(cycle, "second", reference=APPROVAL)
    assert exceptional(cycle, "second")["next"] == "closed"
    assert not cycle["transport"].deletes
    assert (
        prepare(
            cycle, "third", gate_ref=renewed, confirmation=dict(confirm("third", 30), pins=pins)
        )["next"]
        == "review"
    )


@pytest.mark.parametrize("case", ["truncated", "missing", "invalid", "unreadable"])
def test_unverifiable_gate_history_refuses_approval(cycle, case):
    with pytest.raises(ValueError):
        prepare(cycle, execution=dict(EXECUTION, max_deletions=1))
    call(cycle, "close", reason="never_started", confirmed=True)
    prepare(cycle, "second")
    path = cycle["parent"] / "first/request.json"
    if case == "truncated":
        path.write_bytes(b"{")
    elif case == "missing":
        path.unlink()
    elif case == "invalid":
        path.write_bytes(rt.canonical({**monthly.load(path), "gate_ref": "not-a-comment"}))
    else:
        path.chmod(0o644)
    with pytest.raises(monthly.Refusal, match="approval_history"):
        call(cycle, "execute", "second", **approval(cycle, "second"))
    assert not cycle["transport"].deletes


@pytest.mark.parametrize("filename", ["result.json", "started.json", "closed.json"])
def test_corrupt_committed_authority_is_not_an_interruption(cycle, monkeypatch, filename):
    prepare(cycle)
    folder = cycle["parent"] / "first"
    with monkeypatch.context() as patch:
        patch.setattr(rt, "supervise", lambda *_, **options: options["unknown"])
        assert call(cycle, "execute", **approval(cycle))["next"] == "unknown"
    if filename == "closed.json":
        exceptional(cycle)
    path = folder / filename
    path.write_bytes(b'{"fragment":')
    category = "approval_history" if filename == "started.json" else "invalid_record"
    with pytest.raises(monthly.Refusal, match=category):
        exceptional(cycle)
    with pytest.raises(ValueError):
        prepare(cycle, "other")
    assert path.read_bytes() == b'{"fragment":'
    assert not cycle["transport"].deletes
