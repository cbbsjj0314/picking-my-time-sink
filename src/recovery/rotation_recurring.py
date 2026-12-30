"""Human-operated monthly rotation. One exclusive evidence tree per installation."""

from __future__ import annotations

import fcntl
import os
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


def now():
    return datetime.now(UTC).replace(microsecond=0)


def stamp(value):
    return value.strftime("%Y-%m-%dT%H:%M:%SZ")


def save(path, value):
    rt.write_private(path, canonical(value))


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
                result[str(path.relative_to(folder))] = list(_identity(entry))
    return result


def eligible(parent, current, uid, maximum):
    result = {}
    for folder in sorted(parent.iterdir()):
        if folder == current:
            continue
        rt.pattern(folder.name, rt.ID)
        rt.private_directory(folder, uid)
        require((folder / "closed.json").exists())
        closed = load(folder / "closed.json", maximum)
        require(closed["round"] == folder.name)
        require((folder / "request.json").is_file())
        require(closed["reason"] in ("next_backup_pass", "never_started"))
        require(closed["confirmed"] is True)
        if closed["reason"] == "next_backup_pass":
            require(load(folder / "result.json")["status"] == "verified")
            require((folder / "post.json").is_file() and (folder / "started.json").is_file())
        else:
            require(not os.path.lexists(folder / "started.json"))
            require(not os.path.lexists(folder / "execution"))
        if (folder / "cleaned.json").exists():
            require(load(folder / "cleaned.json")["sha256"] == digest(canonical(closed)))
            continue
        require(copies(folder, uid) == closed["copies"])
        result[folder.name] = closed
    return result


def cleanup(parent, approved, uid):
    for name, closed in approved.items():
        folder = parent / name
        for relative, expected in closed["copies"].items():
            path = folder / relative
            rt.private_directory(path.parent, uid)
            with _directory(path.parent) as fd:
                info = os.stat(path.name, dir_fd=fd, follow_symlinks=False)
                require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
                require(list(_identity(info)) == expected)
                os.unlink(path.name, dir_fd=fd)
                os.fsync(fd)
        save(folder / "cleaned.json", {"sha256": digest(canonical(closed))})


def aggregate(local, names):
    return {
        "count": len(names),
        "bytes": sum(entry[3] for name in names for entry in local[name]["files"].values()),
    }


def confirmation(record, name, gate):
    fields_exact(record, "round", "checked_at_utc", "pins")
    require(record["round"] == name)
    checked = rt.timestamp(record["checked_at_utc"])
    current = now()
    require(current - timedelta(minutes=15) <= checked <= current)
    pins = rt.normalized_pins(record["pins"])
    require(pins["authority_ref"] == gate)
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
    comment(gate)
    pins = confirmation(request["confirmation"], folder.name, gate)
    execution = request["execution"]
    builder.validate_execution(execution)
    rt.integer(execution["max_new_generations"], 0, 15)
    runtime = config["runtime"]
    expiry = rt.timestamp(request["expires_utc"])
    checked = rt.timestamp(request["confirmation"]["checked_at_utc"])
    require(now() < expiry <= checked + timedelta(days=3))
    require(expiry <= rt.timestamp(runtime["schedule"]["valid_until_utc"]))
    runtime["schedule"]["valid_until_utc"] = request["expires_utc"]
    seconds = execution["max_execution_seconds"]
    rt.schedule_window(runtime["schedule"], seconds)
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
    require(
        rt.supervise(seconds, lambda end, _: wsl.run_collection(value, deadline=end), unknown=3)
        == 0
    )
    source = folder / "survey"
    uid = runtime["uid"]
    report = decode(rt.private_file(source / "report.json", uid, maximum))
    targets = [row["generation_id"] for row in report["advisory_candidates"]]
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
    rt.write_private(folder / "plan.json", payload)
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
    require(comment(request["reference"]) == comment(gate) and request["reference"] != gate)
    rt.pattern(request["log_commit"], r"[0-9a-f]{40}")
    pins = confirmation(request["confirmation"], folder.name, gate)
    require(original["confirmation"]["round"] == folder.name)
    require(
        rt.timestamp(request["confirmation"]["checked_at_utc"])
        > rt.timestamp(original["confirmation"]["checked_at_utc"])
    )
    approved = request["digests"]
    fields_exact(approved, "plan_sha256", "execution_input_sha256", "copies_sha256")
    require(approved == load(folder / "digests.json"))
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
    if pins != plan["pins"]:
        save(folder / "invalidated.json", request["confirmation"])
        raise ValueError("pins changed")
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
    for other in folder.parent.iterdir():
        if other != folder and (other / "started.json").exists():
            require(load(other / "started.json")["reference"] != request["reference"])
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
        return executor.run_execution(value, deadline=min(end, deadline), watchdog=watch)

    code = rt.supervise(seconds, worker, unknown=3)
    if code:
        status = OUTCOMES[code]
    else:
        # Keep the post-check within the same schedule and expiry budget.
        status = "post_failed"
        try:
            require(
                rt.supervise(
                    int(rt.remaining(deadline)),
                    lambda end, _: verify_result(folder, value, plan, min(end, deadline)),
                    unknown=3,
                )
                == 0
            )
            status = "cleanup_incomplete"
            require(previous == eligible(folder.parent, folder, config["runtime"]["uid"], maximum))
            cleanup(folder.parent, previous, config["runtime"]["uid"])
            status = "verified"
        except (Exception, rt.DeadlineExpired):
            pass
    save(folder / "result.json", {"status": status, "at_utc": stamp(now())})
    return status


def status_of(folder, maximum):
    if os.path.lexists(folder / "closed.json"):
        require(load(folder / "closed.json", maximum)["round"] == folder.name)
        return "closed"
    if os.path.lexists(folder / "result.json"):
        result = load(folder / "result.json")["status"]
        require(result in (*OUTCOMES, "post_failed", "cleanup_incomplete"))
        return result
    if os.path.lexists(folder / "started.json") or os.path.lexists(folder / "execution"):
        return "unknown"
    if os.path.lexists(folder / "invalidated.json"):
        return "expired"
    if (folder / "summary.json").exists():
        summary = load(folder / "summary.json")
        return "expired" if now() >= rt.timestamp(summary["expires_utc"]) else "planned"
    return "survey_failed"


def dispatch(value):
    fields_exact(value, "action", "round", "bindings", "runtime", "details")
    name, action, details = value["round"], value["action"], value["details"]
    rt.pattern(name, rt.ID)
    bindings, runtime = value["bindings"], value["runtime"]
    rt.validate_bindings(bindings)
    rt.validate_runtime(runtime)
    parent = rt.runtime_preflight(runtime, bindings)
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
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if action == "survey":
            eligible(parent, folder, uid, maximum)
            return {"next": "review", **survey(folder, config, details, maximum)}
        rt.private_directory(folder, uid)
        status = status_of(folder, maximum)
        if action == "execute":
            require(status == "planned")
            status = execute(folder, config, details, maximum)
        elif action == "close":
            fields_exact(details, "reason", "confirmed")
            require(details["confirmed"] is True)
            reason = details["reason"]
            if reason == "next_backup_pass":
                require(status == "verified")
            else:
                require(reason == "never_started" and status in ("survey_failed", "expired"))
            save(
                folder / "closed.json",
                {
                    "round": name,
                    "reason": reason,
                    "confirmed": True,
                    "at_utc": stamp(now()),
                    "copies": copies(folder, uid),
                },
            )
            status = "closed"
        else:
            require(action == "status")
            fields_exact(details)
        result = {"next": status}
        if status in ("planned", "verified", "closed") and (folder / "summary.json").exists():
            result = {**load(folder / "summary.json"), "next": status}
            if status != "planned" and (folder / "post.json").exists():
                result["added"] = load(folder / "post.json", maximum)["added"]
        return result


def sanitized(result):
    if "total" in result:
        fields_exact(
            result, "next", "total", "delete", "retain", "added", "pins", "expires_utc", "matched"
        )
        for group in ("total", "delete", "retain", "added"):
            fields_exact(result[group], "count", "bytes")
            for part in result[group].values():
                rt.integer(part, 0)
        rt.integer(result["pins"], 0)
        rt.timestamp(result["expires_utc"])
        require(result["matched"] is True)
    else:
        fields_exact(result, "next")
    return result


def main():
    try:
        require(len(sys.argv) == 1)
        result = sanitized(dispatch(rt.read_stdin()))
    except (Exception, rt.DeadlineExpired, KeyboardInterrupt):
        result = {"next": "refused_check_status"}
    print(canonical(result).decode())
    return 0 if result["next"] in ("review", "planned", "verified", "closed") else 1


if __name__ == "__main__":
    raise SystemExit(main())
