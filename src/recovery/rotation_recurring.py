"""Human-operated monthly rotation. One exclusive evidence tree per installation."""

from __future__ import annotations

import ctypes
import fcntl
import os
import secrets
import stat
import sys
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

from recovery import rotation_execute as executor
from recovery import rotation_inventory as inventory
from recovery import rotation_plan as builder
from recovery import rotation_runtime as rt
from recovery import rotation_wsl as wsl
from recovery.rotation_collect import _directory, _identity
from recovery.rotation_once import output_budget
from recovery.rotation_runtime import canonical, decode, digest, fields_exact, require

COPY_ROOTS = ("survey/captures", "execution/verification", "post")
OUTCOMES = ("verified", "refused", "partial", "unknown")
EXCEPTIONAL = (*OUTCOMES[1:], "post_failed", "cleanup_incomplete")
EXECUTION_TRACES = {
    "started.json",
    "current.json",
    "execution",
    "refusal.json",
    "post",
    "post.json",
    "cleanup.json",
    "result.json",
}


class Refusal(ValueError):
    def __init__(self, category):
        self.category = category
        super().__init__(category)


def failure_category(error, phase):
    if isinstance(error, Refusal):
        return error.category
    if isinstance(error, rt.DeadlineExpired | TimeoutError):
        return "timeout"
    if isinstance(error, BlockingIOError):
        return "busy"
    if isinstance(error, OSError):
        return "private_io"
    return phase


def now():
    return datetime.now(UTC).replace(microsecond=0)


def stamp(value):
    return value.strftime("%Y-%m-%dT%H:%M:%SZ")


def publish_exclusive(directory, source, target):
    # A link/unlink pair can strand a two-link record that A8 must refuse.
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "linux":
        rename, flag = libc.renameat2, 1  # RENAME_NOREPLACE
    elif sys.platform == "darwin":
        rename, flag = libc.renameatx_np, 4  # RENAME_EXCL
    else:
        raise OSError("exclusive rename unavailable")
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    if rename(directory, os.fsencode(source), directory, os.fsencode(target), flag) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


def publish(path, payload):
    """Stage privately on the same filesystem. Only the destination is a committed record."""
    pending = path.with_name(f".pending-{secrets.token_hex(16)}")
    rt.write_private(pending, payload)
    try:
        require(rt.private_file(pending, os.getuid(), len(payload)) == payload)
        with _directory(path.parent) as fd:
            publish_exclusive(fd, pending.name, path.name)
            os.fsync(fd)
    finally:
        pending.unlink(missing_ok=True)


def save(path, value):
    publish(path, canonical(value))


def load(path, maximum=rt.INPUT_BYTES):
    payload = rt.private_file(path, os.getuid(), maximum)
    value = decode(payload)
    require(canonical(value) == payload)
    return value


def comment(url):
    rt.human_reference(url)
    require("#issuecomment-" in url)
    return url.split("#")[0]


def copies(folder, uid):
    """Only direct, single-link dump copies in tool-created verification trees."""
    device = folder.parent.stat().st_dev
    result = {}
    for location in COPY_ROOTS:
        root = folder / location
        if not os.path.lexists(root):
            continue
        rt.private_directory(root, uid)
        for generation in sorted(root.iterdir()):
            rt.pattern(generation.name, rt.ID)
            rt.private_directory(generation, uid)
            if not any(generation.glob("*.dump")):
                continue
            manifest = decode(rt.private_file(generation / "manifest.json", uid, 65536))
            filename = manifest["dump_filename"]
            rt.pattern(filename, r"[A-Za-z_][A-Za-z0-9_]{0,62}\.dump")
            path = generation / filename
            # A stopped verification may have written only its manifest.
            if not os.path.lexists(path):
                continue
            info = rt.trusted_path(path, uid, file=True)
            require(info.st_uid == uid and info.st_nlink == 1)
            with _directory(generation) as fd:
                entry = os.stat(path.name, dir_fd=fd, follow_symlinks=False)
                require(stat.S_ISREG(entry.st_mode) and entry.st_nlink == 1)
                require(entry.st_dev == device)
                result[str(path.relative_to(folder))] = list(_identity(entry))
    return result


def closed_identities(entries):
    # Only st_dev can change across mounts. Keep the full identity within an approval.
    return {path: identity[1:] for path, identity in entries.items()}


def refusal_evidence(folder, plan=None):
    """A8 can refuse before Journal.__enter__ or at the first delete precondition."""
    attempt = folder / "execution"
    try:
        attempt.lstat()
    except FileNotFoundError:
        return "before_journal"
    rt.private_directory(attempt, os.getuid())
    data = rt.private_file(attempt / "journal.jsonl", os.getuid(), rt.INPUT_BYTES)
    lines = data.splitlines(keepends=True)
    require(len(lines) in (2, 4))
    rows = [decode(line) for line in lines]
    for line, row in zip(lines, rows, strict=True):
        require(line == canonical(row) + b"\n")
        rt.timestamp(row.pop("utc"))
    rt.integer(rows[-1]["generations"], 0, 0)
    started = load(folder / "started.json")
    require(
        rows[0]
        == {
            "event": "start",
            "plan_sha256": started["digests"]["plan_sha256"],
            "gate": started["reference"],
        }
    )
    require(
        rows[-1]
        == {
            "event": "finish",
            "status": executor.STATUSES[1],
            "generations": 0,
        }
    )
    if len(rows) == 4:
        intent = rows[1]
        fields_exact(intent, "event", "action", "generation", "name", "sequence")
        require(intent["event"] == "intent" and intent["action"] == "r2_delete")
        rt.integer(intent["sequence"], 1, 1)
        rt.pattern(intent["generation"], rt.ID)
        rt.reference(intent["name"])
        if plan is not None:
            target = plan["targets"][0]
            require(intent["generation"] == target)
            require(
                intent["name"]
                == min(key for key in plan["state"]["remote"] if key.split("/")[-2] == target)
            )
        rt.integer(rows[2]["sequence"], 1, 1)
        require(rows[2] == {**intent, "event": "result", "status": "not_sent"})
    return digest(data)


def confirmed_refusal(folder):
    result = load(folder / "result.json")
    require(result["status"] == "refused" and result["worker_exited"] is True)
    rt.timestamp(result["at_utc"])
    rt.integer(result["executor_code"], 1, 1)
    names = {entry.name for entry in folder.iterdir()}
    require(names.isdisjoint({"post", "post.json", "cleanup.json"}))
    receipt = load(folder / "refusal.json")
    gate = load(folder / "request.json")["gate_ref"]
    started = consumed_approval(folder, gate, names)
    require(
        receipt
        == {
            "round": folder.name,
            "executor_code": 1,
            "approval_sha256": digest(canonical(started)),
            "journal": refusal_evidence(folder),
        }
    )
    require(result["receipt_sha256"] == digest(canonical(receipt)))
    rt.integer(receipt["executor_code"], 1, 1)
    expected = "preflight" if receipt["journal"] == "before_journal" else "pre_delete"
    require(result["phase"] == "execution" and result["category"] == expected)
    unsigned = load(folder / "execution.json")
    require(digest(canonical(unsigned)) == started["digests"]["execution_input_sha256"])
    require(unsigned["plan_sha256"] == started["digests"]["plan_sha256"])


def consumed_approval(folder, gate, names):
    """Read the one-use request even when execution never reached started.json."""
    if "started.json" in names:
        record = load(folder / "started.json")
        if "invalidated.json" in names:
            barrier = load(folder / "invalidated.json")
            # Before B5 the barrier contained only the confirmation.
            require(barrier == record or barrier == record["confirmation"])
    else:
        require(names.isdisjoint(EXECUTION_TRACES))
        if "invalidated.json" not in names:
            return None
        record = load(folder / "invalidated.json")

    fields_exact(record, "reference", "log_commit", "digests", "confirmation")
    reference = record["reference"]
    require(comment(reference) == comment(gate) and reference != gate)
    rt.pattern(record["log_commit"], r"[0-9a-f]{40}")
    require(record["digests"] == load(folder / "digests.json"))
    recorded_pins(record["confirmation"], folder.name, gate)
    return record


def recorded_comments(folder, current, maximum):
    """Only a survey's Gate 1 may be used for another survey."""
    rt.private_directory(folder, os.getuid())
    names = {entry.name for entry in folder.iterdir()}
    closed = None
    if folder != current:
        closed = load(folder / "closed.json", maximum)
        require(closed["round"] == folder.name and closed["confirmed"] is True)
        require(
            closed["reason"] in ("never_started", "no_delete", "next_backup_pass", "exceptional")
        )
        if "request.json" not in names:
            require(closed["reason"] == "never_started" and not closed["copies"])
            require(all(name == "closed.json" or name.startswith(".pending-") for name in names))
            return
        if closed["reason"] == "exceptional":
            yield closed["reference"], False
        require(("started.json" in names) == (closed["reason"] != "never_started"))

    request = load(folder / "request.json")
    gate = request["gate_ref"]
    recorded_pins(request["confirmation"], folder.name, gate)
    yield gate, True
    consumed = consumed_approval(folder, gate, names)
    if closed and closed["reason"] == "never_started":
        expected = digest(canonical(consumed)) if consumed else None
        require(closed.get("approval_sha256") == expected)
    if consumed:
        yield consumed["reference"], False


def unused_comment(folder, gate, reference, maximum):
    pr = comment(reference)
    if gate is not None:
        require(pr == comment(gate) and reference != gate)
    identifier = reference.split("#")[1]
    try:
        for other in folder.parent.iterdir():
            if other.name == ".failures":
                continue
            for used, renewable in recorded_comments(other, folder, maximum):
                comment(used)
                if used.split("#")[1] == identifier and not (gate is None and renewable):
                    raise Refusal("comment_used")
    except Refusal:
        raise
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise Refusal("approval_history") from error


def check_exception(folder, record):
    require(record["worker_stopped"] is True and record["local_checked"] is True)
    require(record["r2_checked"] is True and record["confirmed"] is True)
    require(record["round"] == folder.name and record["reason"] == "exceptional")
    require(record["status"] in EXCEPTIONAL)
    rt.timestamp(record["at_utc"])
    gate = load(folder / "request.json")["gate_ref"]
    require(comment(record["reference"]) == comment(gate) and record["reference"] != gate)
    require(isinstance(record["preserve"], list))
    for name in record["preserve"]:
        rt.pattern(name, rt.ID)


def eligible(parent, current, uid, maximum):
    result = {}
    held = set()
    for folder in sorted(parent.iterdir()):
        if folder == current or folder.name == ".failures":
            continue
        rt.pattern(folder.name, rt.ID)
        rt.private_directory(folder, uid)
        require((folder / "closed.json").exists())
        closed = load(folder / "closed.json", maximum)
        require(closed["round"] == folder.name and closed["confirmed"] is True)
        if closed["reason"] == "exceptional":
            check_exception(folder, closed)
            held.update(closed["preserve"])
            continue
        has_request = (folder / "request.json").is_file()
        require(has_request or closed["reason"] == "never_started")
        if closed["reason"] == "next_backup_pass":
            require(load(folder / "result.json")["status"] == "verified")
            require((folder / "post.json").is_file() and (folder / "started.json").is_file())
        elif closed["reason"] == "no_delete":
            confirmed_refusal(folder)
        else:
            require(closed["reason"] == "never_started")
            require(not os.path.lexists(folder / "started.json"))
            require(not os.path.lexists(folder / "execution"))
            # Also handle rounds closed by an older tool before request creation.
            if closed["copies"] is None or not has_request:
                continue
        if (folder / "cleaned.json").exists():
            require(load(folder / "cleaned.json")["sha256"] == digest(canonical(closed)))
            continue
        result[folder.name] = closed
    for name in held:
        result.pop(name, None)
    for name, closed in result.items():
        current_copies = copies(parent / name, uid)
        require(closed_identities(current_copies) == closed["copies"])
        result[name] = {"closed_sha256": digest(canonical(closed)), "copies": current_copies}
    return result


def cleanup(parent, approved, uid):
    for name, item in approved.items():
        folder = parent / name
        for relative, expected in item["copies"].items():
            path = folder / relative
            rt.private_directory(path.parent, uid)
            with _directory(path.parent) as fd:
                info = os.stat(path.name, dir_fd=fd, follow_symlinks=False)
                require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
                require(list(_identity(info)) == expected)
                os.unlink(path.name, dir_fd=fd)
                os.fsync(fd)
        save(folder / "cleaned.json", {"sha256": item["closed_sha256"]})


def cleanup_totals(approved):
    entries = [entry for item in approved.values() for entry in item["copies"].values()]
    return {"count": len(entries), "bytes": sum(entry[3] for entry in entries)}


def aggregate(local, names):
    return {
        "count": len(names),
        "bytes": sum(entry[3] for name in names for entry in local[name]["files"].values()),
    }


def recorded_pins(record, name, gate):
    fields_exact(record, "round", "checked_at_utc", "pins")
    require(record["round"] == name)
    checked = rt.timestamp(record["checked_at_utc"])
    pins = rt.normalized_pins(record["pins"])
    require(pins["authority_ref"] == gate)
    return checked, pins


def confirmation(record, name, gate):
    checked, pins = recorded_pins(record, name, gate)
    current = now()
    require(current - timedelta(minutes=15) <= checked <= current)
    return pins


def reader_for(value, deadline, attempt):
    runtime = value["runtime"]
    config = rt.credentials(
        Path(runtime["reader_env"]), runtime["uid"], value["bindings"]["target"]
    )
    return rt.client_for(config, runtime, deadline, attempt)


def survey(folder, config, request, maximum):
    fields_exact(request, "gate_ref", "confirmation", "writer_env", "execution", "expires_utc")
    gate = request["gate_ref"]
    unused_comment(folder, None, gate, maximum)
    try:
        pins = confirmation(request["confirmation"], folder.name, gate)
    except (ValueError, TypeError) as error:
        raise Refusal("pin_confirmation") from error
    execution = request["execution"]
    builder.validate_execution(execution)
    rt.integer(execution["max_new_generations"], 0, 15)
    runtime = config["runtime"]
    expiry = rt.timestamp(request["expires_utc"])
    checked = rt.timestamp(request["confirmation"]["checked_at_utc"])
    if not now() < expiry <= checked + timedelta(days=3):
        raise Refusal("expiry")
    require(expiry <= rt.timestamp(runtime["schedule"]["valid_until_utc"]))
    runtime["schedule"]["valid_until_utc"] = request["expires_utc"]
    seconds = execution["max_execution_seconds"]
    try:
        rt.schedule_window(runtime["schedule"], seconds)
    except ValueError as error:
        raise Refusal("schedule") from error
    writer = rt.lexical(request["writer_env"])
    rt.separate(folder.parent, writer)
    folder.mkdir(mode=0o700)
    with _directory(folder.parent) as fd:
        os.fsync(fd)
    save(folder / "request.json", request)
    value = dict(
        config,
        mode="wsl2-collection",
        gate_ref=gate,
        attempt_id="survey",
        pins=pins,
        max_execution_seconds=seconds,
    )
    code = rt.supervise(seconds, lambda end, _: wsl.run_collection(value, deadline=end), unknown=3)
    if code:
        raise Refusal({1: "collection", 2: "preflight", 3: "worker_unknown"}[code])
    source = folder / "survey"
    uid = runtime["uid"]
    report = decode(rt.private_file(source / "report.json", uid, maximum))
    targets = [row["generation_id"] for row in report["advisory_candidates"]]
    if not targets:
        raise Refusal("no_candidates")
    if len(targets) > execution["max_deletions"]:
        raise Refusal("deletion_limit")
    payload, plan_hash = builder.build_from_source(
        "normal",
        source,
        uid,
        maximum,
        private_parent=folder,
        bindings=config["bindings"],
        pins=pins,
        execution=execution,
        targets=targets,
    )
    plan = decode(payload)
    local = plan["state"]["local"]
    root = Path(config["bindings"]["recovery_root"])
    manifests = inventory.read_manifests(root, plan["state"], rt.limits_from(runtime["limits"]))
    executor.check_rpo(manifests[inventory.newest_local(manifests)])
    rt.schedule_window(runtime["schedule"], 0)
    require(plan["pins"] == pins)
    publish(folder / "plan.json", payload)
    unsigned = dict(
        config,
        mode="normal",
        attempt_id="execution",
        source=plan["source"],
        pins_file=str(folder / "current.json"),
        writer_env=str(writer),
        plan_file=str(folder / "plan.json"),
        plan_sha256=plan_hash,
        max_execution_seconds=seconds,
    )
    save(folder / "execution.json", unsigned)
    previous = eligible(folder.parent, folder, uid, maximum)
    save(folder / "copies.json", previous)
    save(
        folder / "digests.json",
        {
            "plan_sha256": plan_hash,
            "execution_input_sha256": digest(canonical(unsigned)),
            "copies_sha256": digest(canonical(previous)),
        },
    )
    summary = {
        "cleanup": cleanup_totals(previous),
        "total": aggregate(local, local),
        "delete": aggregate(local, targets),
        "retain": aggregate(local, plan["retained"]),
        "added": aggregate(local, []),
        "pins": len(pins["pins"]),
        "expires_utc": request["expires_utc"],
        "matched": True,
    }
    save(folder / "summary.json", summary)
    return summary


def authorize(folder, config, request, maximum):
    fields_exact(request, "reference", "log_commit", "digests", "confirmation")
    original = load(folder / "request.json")
    gate = original["gate_ref"]
    unused_comment(folder, gate, request["reference"], maximum)
    rt.pattern(request["log_commit"], r"[0-9a-f]{40}")
    pins = confirmation(request["confirmation"], folder.name, gate)
    require(original["confirmation"]["round"] == folder.name)
    require(
        rt.timestamp(request["confirmation"]["checked_at_utc"])
        > rt.timestamp(original["confirmation"]["checked_at_utc"])
    )
    approved = request["digests"]
    fields_exact(approved, "plan_sha256", "execution_input_sha256", "copies_sha256")
    if approved != load(folder / "digests.json"):
        raise Refusal("approval_digests")
    value = load(folder / "execution.json")
    require(value["writer_env"] == original["writer_env"])
    schedule = config["runtime"]["schedule"]
    require(rt.timestamp(original["expires_utc"]) <= rt.timestamp(schedule["valid_until_utc"]))
    schedule["valid_until_utc"] = original["expires_utc"]
    require(value["runtime"] == config["runtime"] and value["bindings"] == config["bindings"])
    require(value["attempt_id"] == "execution" and value["mode"] == "normal")
    require(value["plan_file"] == str(folder / "plan.json"))
    require(value["pins_file"] == str(folder / "current.json"))
    uid = config["runtime"]["uid"]
    require(digest(rt.private_file(folder / "plan.json", uid, maximum)) == approved["plan_sha256"])
    plan = load(folder / "plan.json", maximum)
    builder.validate_plan(plan)
    require(plan["execution"] == original["execution"])
    require(plan["pins"] == rt.normalized_pins(original["confirmation"]["pins"]))
    previous = load(folder / "copies.json", maximum)
    require(digest(canonical(previous)) == approved["copies_sha256"])
    require(previous == eligible(folder.parent, folder, uid, maximum))
    value["approval"] = {
        "gate": "R",
        "reference": request["reference"],
        "plan_sha256": approved["plan_sha256"],
        "execution_input_sha256": approved["execution_input_sha256"],
    }
    executor.check_approval(value)
    rt.schedule_window(value["runtime"]["schedule"], value["max_execution_seconds"])
    started = rt.timestamp(original["confirmation"]["checked_at_utc"])
    require(rt.timestamp(original["expires_utc"]) <= started + timedelta(days=3))
    rt.integer(plan["execution"]["max_new_generations"], 0, 15)
    # Execution copies persist while the post-check creates its own copies.
    limits = rt.limits_from(value["runtime"]["limits"])
    rt.check_capacity(
        folder,
        replace(limits, max_local_bytes=2 * limits.max_local_bytes),
        capture_count=2 * limits.max_local_entries,
    )
    # One durable publication consumes both the plan and its Gate 2 comment before comparison.
    save(folder / "invalidated.json", request)
    if pins != plan["pins"]:
        raise Refusal("pins_changed")
    # A8 re-reads the current pin file before destructive requests.
    save(folder / "started.json", request)
    save(folder / "current.json", pins)
    return value, plan, previous


def verify_result(folder, value, plan, deadline):
    runtime = value["runtime"]
    root = Path(value["bindings"]["recovery_root"])
    limits = rt.limits_from(runtime["limits"])
    payload = rt.private_file(
        folder / "execution/journal.jsonl", runtime["uid"], output_budget(limits)
    )
    events = [decode(line) for line in payload.splitlines()]
    require(events[0]["plan_sha256"] == value["plan_sha256"])
    require(events[-1]["event"] == "finish" and events[-1]["status"] == "completed")
    require(events[-1]["generations"] == len(plan["targets"]))
    require(
        [row["generation"] for row in events if row["event"] == "generation_completed"]
        == plan["targets"]
    )
    reader = reader_for(value, deadline, "post")
    rt.schedule_window(runtime["schedule"], rt.remaining(deadline))
    rt.check_capacity(folder, limits)
    current = inventory.observe(root, reader, limits, normal=True)
    deleted = set(plan["targets"])
    require(deleted.isdisjoint(current["local"]))
    retained = plan["state"].copy()
    retained["local"] = {k: retained["local"][k] for k in plan["retained"]}
    retained["remote"] = {
        key: row for key, row in retained["remote"].items() if key.split("/")[-2] not in deleted
    }
    added = executor.compare_inventory({**plan, "state": retained}, current, limits)
    manifests = inventory.read_manifests(root, current, limits)
    work = folder / "post"
    work.mkdir(mode=0o700)
    newest = executor.verify_backup(plan, current, manifests, added, root, reader, limits, work)
    require(inventory.observe(root, reader, limits, normal=True) == current)
    executor.check_rpo(manifests[newest])
    executor.current_pins(value, plan["pins"])
    save(
        folder / "post.json",
        {
            "state": current,
            "newest": newest,
            "added": aggregate(current["local"], added),
        },
    )
    return 0


def execute(folder, config, request, maximum):
    value, plan, previous = authorize(folder, config, request, maximum)
    seconds = value["max_execution_seconds"]
    deadline = time.monotonic() + seconds

    def worker(end, watch):
        try:
            (folder / "execution").lstat()
        except FileNotFoundError:
            pass
        else:
            raise ValueError("existing attempt")
        code = executor.run_execution(value, deadline=min(end, deadline), watchdog=watch)
        if code == 1:
            try:
                save(
                    folder / "refusal.json",
                    {
                        "round": folder.name,
                        "executor_code": code,
                        "approval_sha256": digest(canonical(request)),
                        "journal": refusal_evidence(folder, plan),
                    },
                )
            except (Exception, rt.DeadlineExpired):
                # A failed directory sync can leave a visible but unconfirmed receipt.
                return 4
        return code

    def post_check(end, _):
        # A killed verifier can leave its temporary copies in place.
        with rt.private_workspace(folder):
            return verify_result(folder, value, plan, min(end, deadline))

    # A8 returns 0..3. Keep receipt failure separate from supervisor uncertainty.
    outcome = rt.supervise(seconds, worker, unknown=5)
    code = 1 if outcome == 4 else outcome
    evidence = {"worker_exited": code != 5, "executor_code": code if code != 5 else None}
    if code:
        status = OUTCOMES[code] if code != 5 else "unknown"
        phase = "execution"
        category = {1: "refusal_unverified", 2: "partial", 3: "unknown", 5: "worker_unknown"}[code]
        if outcome == 1:
            try:
                receipt = load(folder / "refusal.json")
                evidence["receipt_sha256"] = digest(canonical(receipt))
                category = "preflight" if receipt["journal"] == "before_journal" else "pre_delete"
            except (Exception, rt.DeadlineExpired):
                pass
    else:
        # Keep the post-check within the same schedule and expiry budget.
        status = "post_failed"
        phase = "post_check"
        try:
            require(
                rt.supervise(
                    int(rt.remaining(deadline)),
                    post_check,
                    unknown=3,
                )
                == 0
            )
            status = "cleanup_incomplete"
            phase = "cleanup"
            save(folder / "cleanup.json", {"rounds": sorted(previous)})
            require(previous == eligible(folder.parent, folder, config["runtime"]["uid"], maximum))
            cleanup(folder.parent, previous, config["runtime"]["uid"])
            status = "verified"
        except (Exception, rt.DeadlineExpired) as error:
            category = failure_category(error, phase)
    if status != "verified":
        evidence.update(phase=phase, category=category)
    save(folder / "result.json", {"status": status, "at_utc": stamp(now()), **evidence})
    return status


def close_round(folder, status, details, uid, maximum):
    require(details["confirmed"] is True)
    reason = details["reason"]
    record = {"round": folder.name, "at_utc": stamp(now()), **details}
    if reason == "exceptional":
        fields_exact(
            details,
            "reason",
            "confirmed",
            "worker_stopped",
            "local_checked",
            "r2_checked",
            "reference",
        )
        require(status in EXCEPTIONAL)
        gate = load(folder / "request.json")["gate_ref"]
        unused_comment(folder, gate, details["reference"], maximum)
        record["status"] = status
        record["preserve"] = []
        # A crash can lose the final status after unlinking just part of the approved list.
        if (
            status == "cleanup_incomplete"
            or os.path.lexists(folder / "cleanup.json")
            or (status == "unknown" and os.path.lexists(folder / "post.json"))
        ):
            record["preserve"] = sorted(
                other.name
                for other in folder.parent.iterdir()
                if other != folder
                and (other / "closed.json").exists()
                and not (other / "cleaned.json").exists()
            )
        check_exception(folder, record)
    else:
        fields_exact(details, "reason", "confirmed")
        if reason == "never_started":
            require(status in ("survey_failed", "expired"))
            names = {entry.name for entry in folder.iterdir()}
            if "invalidated.json" in names:
                try:
                    gate = load(folder / "request.json")["gate_ref"]
                    consumed = consumed_approval(folder, gate, names)
                    record["approval_sha256"] = digest(canonical(consumed))
                except (OSError, ValueError, KeyError, TypeError) as error:
                    raise Refusal("approval_history") from error
            try:
                load(folder / "request.json")
                record["copies"] = closed_identities(copies(folder, uid))
            except (OSError, ValueError, KeyError, TypeError):
                # An incomplete survey cannot authorize cleanup of even a subset.
                record["copies"] = None
        else:
            if reason == "next_backup_pass":
                require(status == "verified")
            else:
                require(reason == "no_delete" and status == "refused")
                confirmed_refusal(folder)
            record["copies"] = closed_identities(copies(folder, uid))
    save(folder / "closed.json", record)


def status_of(folder, maximum):
    try:
        names = {entry.name for entry in folder.iterdir()}
        if "closed.json" in names:
            closed = load(folder / "closed.json", maximum)
            require(closed["round"] == folder.name and closed["confirmed"] is True)
            return "closed"
        if "result.json" in names:
            result = load(folder / "result.json")
            require(result["status"] in ("verified", *EXCEPTIONAL))
            rt.timestamp(result["at_utc"])
            if result["status"] == "verified":
                require(result["worker_exited"] is True)
                rt.integer(result["executor_code"], 0, 0)
            return result["status"]
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise Refusal("invalid_record") from error
    if names & EXECUTION_TRACES:
        return "unknown"
    if "invalidated.json" in names:
        return "expired"
    if "summary.json" in names:
        try:
            summary = load(folder / "summary.json")
            expiry = rt.timestamp(summary["expires_utc"])
        except (OSError, ValueError, KeyError, TypeError):
            return "survey_failed"
        return "expired" if now() >= expiry else "planned"
    return "survey_failed"


def log_failure(folder, uid, phase, category, error):
    evidence = {
        "phase": phase,
        "category": category,
        "at_utc": stamp(now()),
        "round": folder.name,
        "error_type": type(error).__name__,
    }
    if phase in ("survey_input", "planning") and (folder / "request.json").is_file():
        save(folder / "failure.json", evidence)
        return
    failures = folder.parent / ".failures"
    failures.mkdir(mode=0o700, exist_ok=True)
    rt.private_directory(failures, uid)
    save(failures / f"{time.time_ns()}.json", evidence)


def dispatch(value):
    fields_exact(value, "action", "round", "bindings", "runtime", "details")
    name, action, details = value["round"], value["action"], value["details"]
    rt.pattern(name, rt.ID)
    bindings, runtime = value["bindings"], value["runtime"]
    rt.validate_bindings(bindings)
    rt.validate_runtime(runtime)
    try:
        parent = rt.runtime_preflight(runtime, bindings)
    except (ValueError, OSError) as error:
        raise Refusal("runtime_preflight") from error
    uid = runtime["uid"]
    folder = parent / name
    maximum = output_budget(rt.limits_from(runtime["limits"]))
    config = {
        "bindings": bindings,
        "runtime": {
            **runtime,
            "private_parent": str(folder),
            "schedule": runtime["schedule"].copy(),
        },
    }
    with _directory(parent) as fd, rt.private_workspace(parent):
        phase = "busy"
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            phase = "round_state"
            if action == "survey":
                if os.path.lexists(folder):
                    raise Refusal("attempt_exists")
                phase = "previous_round"
                eligible(parent, folder, uid, maximum)
                phase = "survey_input"
                return {"next": "review", **survey(folder, config, details, maximum)}
            rt.private_directory(folder, uid)
            status = status_of(folder, maximum)
            if action == "execute":
                require(status == "planned")
                phase = "approval"
                status = execute(folder, config, details, maximum)
            elif action == "close":
                phase = "closure"
                close_round(folder, status, details, uid, maximum)
                return {"next": "closed"}
            else:
                require(action == "status")
                fields_exact(details)
            result = {"next": status}
            if status in EXCEPTIONAL:
                try:
                    result["failure"] = load(folder / "result.json").get("category", status)
                except (OSError, ValueError):
                    result["failure"] = "worker_unknown"
            elif status == "survey_failed" and (folder / "failure.json").exists():
                result["failure"] = load(folder / "failure.json")["category"]
            if status in ("planned", "verified") and (folder / "summary.json").exists():
                result = {**load(folder / "summary.json"), "next": status}
                if "cleanup" not in result:
                    result["cleanup"] = cleanup_totals(load(folder / "copies.json", maximum))
                if status != "planned" and (folder / "post.json").exists():
                    result["added"] = load(folder / "post.json", maximum)["added"]
            return result
        except (Exception, rt.DeadlineExpired, KeyboardInterrupt) as error:
            if phase == "survey_input" and (folder / "survey").exists():
                phase = "planning"
            category = failure_category(error, phase)
            try:
                log_failure(folder, uid, phase, category, error)
            except (Exception, rt.DeadlineExpired):
                # Diagnostic I/O must not hide the original refusal or trigger a retry.
                pass
            raise Refusal(category) from error


def sanitized(result):
    if "total" in result:
        fields_exact(
            result,
            "next",
            "cleanup",
            "total",
            "delete",
            "retain",
            "added",
            "pins",
            "expires_utc",
            "matched",
        )
        for group in ("cleanup", "total", "delete", "retain", "added"):
            fields_exact(result[group], "count", "bytes")
            for part in result[group].values():
                rt.integer(part, 0)
        rt.integer(result["pins"], 0)
        rt.timestamp(result["expires_utc"])
        require(result["matched"] is True)
    elif "failure" in result:
        fields_exact(result, "next", "failure")
        require(
            result["failure"]
            in (
                *EXCEPTIONAL,
                "preflight",
                "pre_delete",
                "refusal_unverified",
                "worker_unknown",
                "planning",
                "survey_input",
                "collection",
                "no_candidates",
                "deletion_limit",
                "post_check",
                "cleanup",
                "timeout",
                "attempt_exists",
                "busy",
                "private_io",
            )
        )
    else:
        fields_exact(result, "next")
    return result


def main():
    try:
        require(len(sys.argv) == 1)
        result = sanitized(dispatch(rt.read_stdin()))
    except Refusal as error:
        result = {"next": "refused_check_status", "failure": error.category}
    except (Exception, rt.DeadlineExpired, KeyboardInterrupt):
        result = {"next": "refused_check_status", "failure": "input_or_environment"}
    print(canonical(result).decode())
    return 0 if result["next"] in ("review", "planned", "verified", "closed") else 1


if __name__ == "__main__":
    raise SystemExit(main())
