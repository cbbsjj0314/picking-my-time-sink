import multiprocessing
import sys
import time
from datetime import timedelta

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


def test_two_rounds(cycle):
    first = cycle["parent"] / "first"
    assert prepare(cycle)["delete"]["count"] > 0
    with pytest.raises(ValueError):
        prepare(cycle, "other")
    add_generation(cycle, "recent", timedelta(minutes=2))
    assert call(cycle, "execute", **approval(cycle))["added"]["count"] == 1
    close(cycle, "first")
    assert monthly.copies(first, cycle["runtime"]["uid"])
    extra = next(first.rglob("*.dump")).parent / "other.dump"
    extra.write_bytes(b"outside")
    records = list(first.rglob("manifest.json")) + [first / "execution/journal.jsonl"]
    for i in range(10):
        add_generation(cycle, f"next-{i}", timedelta(seconds=100 - i))
    summary = prepare(cycle, "second")
    expected = monthly.copies(first, cycle["runtime"]["uid"])
    assert summary["cleanup"] == {
        "count": len(expected),
        "bytes": sum(row[3] for row in expected.values()),
    }
    assert call(cycle, "execute", "second", **approval(cycle, "second"))["next"] == "verified"
    close(cycle, "second")
    assert list(first.rglob("*.dump")) == [extra]
    assert all(path.is_file() for path in records)
    assert monthly.copies(cycle["parent"] / "second", cycle["runtime"]["uid"])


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
        request["confirmation"]["pins"] = dict(
            PINS, pins=[{"generation_id": "new-pin", "manifest_sha256": "a" * 64}]
        )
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


@pytest.mark.parametrize("case", ["open", "changed", "post"])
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
        with pytest.raises(ValueError):
            call(cycle, "execute", "second", **request)
        assert not cycle["transport"].deletes
    else:
        monkeypatch.setattr(monthly, "verify_result", lambda *_: 1)
        assert call(cycle, "execute", "second", **request)["next"] == "post_failed"
        with pytest.raises(ValueError):
            prepare(cycle, "third")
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
