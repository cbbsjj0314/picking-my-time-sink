"""Bounded, one-shot A8 deletion with durable intent and exact targets."""

from __future__ import annotations

import os
import sys
import time
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

from recovery.rotation_collect import _directory, _identity, _names
from recovery.rotation_inventory import (
    child_directory,
    current_remote,
    device_inode,
    hash_files,
    local_row,
    newest_local,
    observe,
    observe_local,
    read_manifests,
    remote_groups,
    validate_inventory,
    verify_copy,
)
from recovery.rotation_once import output_budget
from recovery.rotation_plan import build_from_source, validate_plan
from recovery.rotation_runtime import (
    HEX,
    ID,
    INPUT_BYTES,
    DeadlineExpired,
    canonical,
    check_capacity,
    check_checkout,
    check_lock,
    client_for,
    credentials,
    deadline_at,
    decode,
    digest,
    fields_exact,
    human_reference,
    integer,
    lexical,
    limits_from,
    normalized_pins,
    pattern,
    private_file,
    private_workspace,
    read_stdin,
    remaining,
    require,
    runtime_preflight,
    schedule_window,
    separate,
    supervise,
    timestamp,
    trusted_path,
    validate_bindings,
    validate_runtime,
)
from recovery.scheduled_backup import RecoveryRunLock

STATUSES = {
    0: "plan_completed",
    1: "execution_failed",
    2: "execution_partial",
    3: "execution_unknown_no_retry",
}


class Journal:
    """Only one new journal per attempt. A durable intent without result means unknown."""

    def __init__(self, attempt: Path) -> None:
        self.attempt = attempt
        self.fd = None
        self.changed = False
        self.unknown = False
        self.completed = 0
        self.sequence = 0

    def __enter__(self):
        self.attempt.mkdir(mode=0o700)
        with _directory(self.attempt) as parent:
            fd = os.open(
                "journal.jsonl",
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND | os.O_NOFOLLOW,
                0o600,
                dir_fd=parent,
            )
            try:
                os.fsync(fd)
                os.fsync(parent)
            except BaseException:
                os.close(fd)
                raise
        with _directory(self.attempt.parent) as parent:
            try:
                os.fsync(parent)
            except BaseException:
                os.close(fd)
                raise
        self.fd = fd
        return self

    def __exit__(self, *exc_info):
        os.close(self.fd)

    def record(self, **event) -> None:
        event["utc"] = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        data = memoryview(canonical(event) + b"\n")
        while data:
            count = os.write(self.fd, data)
            if count <= 0:
                raise OSError("journal write failed")
            data = data[count:]
        os.fsync(self.fd)

    def action(
        self,
        operation,
        *,
        deadline: float,
        kind: str,
        generation: str,
        name: str,
        precondition=None,
    ) -> None:
        remaining(deadline)
        self.sequence += 1
        record = {"action": kind, "generation": generation, "name": name, "sequence": self.sequence}
        self.unknown = True
        self.record(event="intent", **record)
        try:
            if precondition is not None:
                precondition()
            remaining(deadline)
        except (Exception, DeadlineExpired, KeyboardInterrupt):
            self.record(event="result", status="not_sent", **record)
            self.unknown = False
            raise
        try:
            operation()
            self.changed = True
            self.record(event="result", status="acknowledged", **record)
        except (Exception, DeadlineExpired, KeyboardInterrupt):
            self.record(event="result", status="unknown", **record)
            raise
        self.unknown = kind == "r2_delete"  # Acknowledgement still needs absence confirmation.


def check_approval(value: dict) -> None:
    fields_exact(
        value,
        "mode",
        "bindings",
        "runtime",
        "pins_file",
        "writer_env",
        "plan_file",
        "plan_sha256",
        "source",
        "approval",
        "attempt_id",
        "max_execution_seconds",
    )
    require(value["mode"] in ("legacy", "normal"))
    validate_bindings(value["bindings"])
    validate_runtime(value["runtime"])
    pattern(value["attempt_id"], ID)
    pattern(value["plan_sha256"], HEX)
    require(isinstance(value["source"], dict))
    integer(value["max_execution_seconds"], 1, 14400)
    for key in ("pins_file", "writer_env", "plan_file"):
        lexical(value[key])
    approval = value["approval"]
    fields_exact(approval, "gate", "reference", "plan_sha256", "execution_input_sha256")
    require(approval["gate"] == ("R" if value["mode"] == "normal" else "L2"))
    human_reference(approval["reference"])
    require(approval["plan_sha256"] == value["plan_sha256"])
    require(
        approval["execution_input_sha256"]
        == digest(canonical({key: field for key, field in value.items() if key != "approval"}))
    )


def current_pins(value: dict, expected: dict) -> dict:
    runtime = value["runtime"]
    pins_path = Path(value["pins_file"])
    require(pins_path.is_relative_to(runtime["private_parent"]))
    pins = normalized_pins(decode(private_file(pins_path, runtime["uid"], INPUT_BYTES)))
    require(pins == expected)
    return pins


def compare_inventory(plan: dict, current: dict, limits) -> set[str]:
    old = plan["state"]
    require(old["root"] == current["root"] and old["completed"] == current["completed"])
    for side in ("local", "remote"):
        require(all(current[side].get(key) == item for key, item in old[side].items()))
    added = set(current["local"]) - set(old["local"])
    require(len(added) <= plan["execution"]["max_new_generations"])
    if plan["mode"] == "legacy":
        # The frozen inventory can include R2-only generations. Require BOTH for the delta.
        additions = {
            **current,
            "local": {name: current["local"][name] for name in added},
            "remote": {
                key: item for key, item in current["remote"].items() if key not in old["remote"]
            },
        }
        validate_inventory(additions, limits, normal=True)
    return added


def check_rpo(observation: dict) -> None:
    now = datetime.now(UTC)
    created = timestamp(observation["created_at_utc"])
    require(created <= timestamp(observation["completed_at_utc"]) <= now)
    require(now - created <= timedelta(hours=6))


def verify_backup(plan, current, manifests, added, root, reader, limits, work):
    newest = newest_local(manifests)
    verification = added | {newest}
    require(not verification.intersection(plan["targets"]))
    check_rpo(manifests[newest])
    remote = remote_groups(current["remote"], limits)
    with _directory(root / "completed") as completed_fd:
        require(device_inode(completed_fd) == current["completed"])
        for name in sorted(verification):
            row = current["local"][name]
            with child_directory(completed_fd, name) as fd:
                require(local_row(fd, limits) == row)
                destination = work / name
                destination.mkdir(mode=0o700)
                hashes = hash_files(fd, row, limits, destination)
                require(hashes["manifest.json"] == manifests[name]["manifest_sha256"])
                if plan["mode"] == "normal" and name in plan["records"]:
                    require(hashes == plan["records"][name]["hashes"])
                verify_copy(destination, reader, row, remote[name])
    return newest


def verify_archive(plan: dict, limits, *, payloads: bool) -> None:
    if plan["mode"] == "normal":
        return
    archive = Path(plan["source"]["archive_root"])
    with _directory(archive) as archive_fd:
        for name in plan["targets"]:
            check_archive_target(archive_fd, name, plan["records"][name], limits, payloads=payloads)


def check_archive_target(archive_fd, name, record, limits, *, payloads=False):
    with child_directory(archive_fd, name) as fd:
        require(local_row(fd, limits) == record["archive"])
        if payloads:
            require(hash_files(fd, record["archive"], limits) == record["hashes"])


def delete_local(root, state, name, expected, limits, journal, deadline):
    retained = {
        "root": state["root"],
        "completed": state["completed"],
        "local": {key: row for key, row in state["local"].items() if key != name},
    }
    with _directory(root) as root_fd:
        require(device_inode(root_fd) == state["root"])
        with child_directory(root_fd, "completed") as completed_fd:
            require(device_inode(completed_fd) == state["completed"])
            with child_directory(completed_fd, name) as fd:
                require(local_row(fd, limits) == expected)
                files = expected["files"].copy()

                def revalidate():
                    require(observe_local(root, limits, removing=name) == retained)
                    check_local_names(root_fd, completed_fd, fd, name, expected, files)

                for filename in sorted(files):
                    journal.action(
                        lambda filename=filename: os.unlink(filename, dir_fd=fd),
                        deadline=deadline,
                        kind="unlink",
                        generation=name,
                        name=filename,
                        precondition=revalidate,
                    )
                    del files[filename]
                journal.action(
                    lambda: os.rmdir(name, dir_fd=completed_fd),
                    deadline=deadline,
                    kind="rmdir",
                    generation=name,
                    name=name,
                    precondition=revalidate,
                )


def check_local_names(root_fd, completed_fd, fd, name, expected, files):
    for parent, child, opened in ((root_fd, "completed", completed_fd), (completed_fd, name, fd)):
        require(
            device_inode(opened)
            == list(_identity(os.stat(child, dir_fd=parent, follow_symlinks=False))[:2])
        )
    require(device_inode(fd) == expected["identity"][:2])
    require(set(_names(fd, 3)) == set(files))
    for filename, fingerprint in files.items():
        info = os.stat(filename, dir_fd=fd, follow_symlinks=False)
        require(list(_identity(info)) == fingerprint and info.st_nlink == 1)


def delete_targets(
    value, plan, observed, newest_manifest, reader, writer, limits, journal, deadline, lock_fd
):
    root = Path(plan["bindings"]["recovery_root"])
    normal = plan["mode"] == "normal"
    state = {
        **observed,
        "local": observed["local"].copy(),
        "remote": observed["remote"].copy(),
    }
    groups = remote_groups(state["remote"], limits)

    def revalidate():
        runtime = value["runtime"]
        trusted_path(root, runtime["uid"])
        # Own remote deletions leave intermediate states that need exact comparison.
        require(observe(root, reader, limits, normal=False) == state)
        check_lock(plan["bindings"], runtime["uid"], lock_fd)
        current_pins(value, plan["pins"])
        schedule_window(runtime["schedule"], remaining(deadline))
        check_rpo(newest_manifest)

    for name in plan["targets"]:
        require(journal.completed < plan["execution"]["max_deletions"])
        if not normal:
            with _directory(Path(plan["source"]["archive_root"])) as archive_fd:
                check_archive_target(archive_fd, name, plan["records"][name], limits)
        keys = sorted(obj["key"] for obj in groups[name].values())
        for key in keys:
            journal.action(
                lambda key=key: writer.delete_object(key),
                deadline=deadline,
                kind="r2_delete",
                generation=name,
                name=key,
                precondition=revalidate,
            )
            confirm_remote_removal(reader, limits, state["remote"], key, name, journal)
        journal.record(event="remote_absence", generation=name, status="confirmed")
        if normal:
            revalidate()
            delete_local(root, state, name, state["local"][name], limits, journal, deadline)
            del state["local"][name]
        journal.completed += 1
        journal.record(event="generation_completed", generation=name)
    require(observe(root, reader, limits, normal=normal) == state)


def confirm_remote_removal(reader, limits, expected, key, generation, journal):
    record = {"event": "remote_object_absence", "generation": generation, "name": key}
    try:
        observed = current_remote(reader, limits)
        require(key not in observed)
    except (Exception, DeadlineExpired, KeyboardInterrupt):
        journal.record(status="unconfirmed", **record)
        raise
    journal.record(status="confirmed", **record)
    journal.unknown = False
    del expected[key]
    require(observed == expected)


@contextmanager
def watched_lock(path: Path, lock_deadline: float, deadline: float, watchdog):
    if watchdog is not None:
        watchdog(lock_deadline)
    try:
        with deadline_at(lock_deadline), RecoveryRunLock(path) as fd:
            yield fd
    finally:
        if watchdog is not None:
            watchdog(deadline)


def execute_locked(
    value,
    plan,
    observed,
    newest_manifest,
    root,
    reader,
    writer,
    limits,
    journal,
    deadline,
    reader_config,
    writer_config,
    watchdog,
):
    runtime = value["runtime"]
    bindings = plan["bindings"]
    schedule_window(runtime["schedule"], remaining(deadline))
    check_lock(bindings, runtime["uid"])
    lock_deadline = min(deadline, time.monotonic() + plan["execution"]["max_lock_seconds"])
    with watched_lock(Path(bindings["lock_path"]), lock_deadline, deadline, watchdog) as lock_fd:
        check_lock(bindings, runtime["uid"], lock_fd)
        check_checkout(Path(runtime["code_root"]), bindings["revision"])
        require(
            credentials(Path(runtime["reader_env"]), runtime["uid"], bindings["target"])
            == reader_config
        )
        require(
            credentials(Path(value["writer_env"]), runtime["uid"], bindings["target"])
            == writer_config
        )
        current_pins(value, plan["pins"])
        verify_archive(plan, limits, payloads=False)
        require(observe(root, reader, limits, normal=plan["mode"] == "normal") == observed)
        check_rpo(newest_manifest)
        schedule_window(runtime["schedule"], remaining(lock_deadline))
        delete_targets(
            value,
            plan,
            observed,
            newest_manifest,
            reader,
            writer,
            limits,
            journal,
            lock_deadline,
            lock_fd,
        )


def preflight_and_delete(
    value,
    plan,
    root,
    reader,
    writer,
    limits,
    journal,
    deadline,
    reader_config,
    writer_config,
    watchdog,
):
    current_pins(value, plan["pins"])
    observed = observe(root, reader, limits, normal=plan["mode"] == "normal")
    added = compare_inventory(plan, observed, limits)
    manifests = read_manifests(root, observed, limits)
    for pin in plan["pins"]["pins"]:
        name = pin["generation_id"]
        if name in manifests:
            actual = manifests[name]["manifest_sha256"]
        else:
            key = f"{plan['bindings']['target']['key_root']}{name}/manifest.json"
            metadata = observed["remote"][key]
            payload = reader.get_bytes(object_key=key, max_bytes=metadata["size"])
            require(len(payload) == metadata["size"] and decode(payload)["generation_id"] == name)
            actual = digest(payload)
        require(actual == pin["manifest_sha256"])
    if plan["mode"] == "normal":
        for name, row in plan["records"].items():
            verification = row["verification"]
            require(manifests[name]["manifest_sha256"] == verification["manifest_sha256"])
            require(manifests[name]["completed_at_utc"] == verification["completed_at_utc"])
    verify_archive(plan, limits, payloads=True)
    work = journal.attempt / "verification"
    work.mkdir(mode=0o700)
    newest = verify_backup(plan, observed, manifests, added, root, reader, limits, work)
    execute_locked(
        value,
        plan,
        observed,
        manifests[newest],
        root,
        reader,
        writer,
        limits,
        journal,
        deadline,
        reader_config,
        writer_config,
        watchdog,
    )


def run_execution(value: dict, *, make_client=None, deadline=None, watchdog=None) -> int:
    journal = None
    try:
        check_approval(value)
        runtime, bindings = value["runtime"], value["bindings"]
        deadline = deadline or time.monotonic() + value["max_execution_seconds"]
        with deadline_at(deadline):
            parent = runtime_preflight(runtime, bindings)
            plan_file = Path(value["plan_file"])
            require(plan_file.is_relative_to(parent))
            limits = limits_from(runtime["limits"])
            payload = private_file(plan_file, runtime["uid"], output_budget(limits))
            require(digest(payload) == value["plan_sha256"])
            plan = decode(payload)
            require(canonical(plan) == payload)
            validate_plan(plan)
            require(plan["mode"] == value["mode"] and plan["bindings"] == bindings)
            require(plan["source"] == value["source"])
            require(plan["limits"] == runtime["limits"])
            require(plan["execution"]["max_execution_seconds"] == value["max_execution_seconds"])
            source = Path(plan["source"]["evidence_ref"])
            reconstructed, _ = build_from_source(
                plan["mode"],
                source.parent if plan["mode"] == "normal" else source,
                runtime["uid"],
                output_budget(limits),
                private_parent=parent,
                expected_source=value["source"],
                bindings=bindings,
                pins=plan["pins"],
                execution=plan["execution"],
                targets=plan["targets"],
            )
            require(reconstructed == payload)
            root = Path(bindings["recovery_root"])
            writer_path = Path(value["writer_env"])
            for path in (root, parent, Path(runtime["code_root"]), Path(runtime["reader_env"])):
                separate(path, writer_path)
            if plan["mode"] == "legacy":
                archive = Path(plan["source"]["archive_root"])
                for path in (
                    parent,
                    Path(runtime["code_root"]),
                    writer_path,
                    Path(runtime["reader_env"]),
                ):
                    separate(path, archive)
            current_pins(value, plan["pins"])
            config = credentials(Path(runtime["reader_env"]), runtime["uid"], bindings["target"])
            writer_config = credentials(writer_path, runtime["uid"], bindings["target"])
            require(config.access_key_id != writer_config.access_key_id)
            check_capacity(parent, limits)
            schedule_window(runtime["schedule"], remaining(deadline))
            reader = (make_client or client_for)(config, runtime, deadline, value["attempt_id"])
            writer = (make_client or client_for)(
                writer_config, runtime, deadline, value["attempt_id"]
            )
            journal = Journal(parent / value["attempt_id"])
            with private_workspace(parent), journal:
                journal.record(
                    event="start",
                    plan_sha256=value["plan_sha256"],
                    gate=value["approval"]["reference"],
                )
                try:
                    preflight_and_delete(
                        value,
                        plan,
                        root,
                        reader,
                        writer,
                        limits,
                        journal,
                        deadline,
                        config,
                        writer_config,
                        watchdog,
                    )
                    journal.record(
                        event="finish", status="completed", generations=journal.completed
                    )
                    return 0
                except (Exception, DeadlineExpired, KeyboardInterrupt):
                    code = failure_code(journal)
                    journal.record(
                        event="finish", status=STATUSES[code], generations=journal.completed
                    )
                    return code
    except (Exception, DeadlineExpired, KeyboardInterrupt):
        return failure_code(journal)


def failure_code(journal: Journal | None) -> int:
    if journal is not None and journal.unknown:
        return 3
    if journal is not None and journal.changed:
        return 2
    return 1


def main(argv=None) -> int:
    try:
        require(not (sys.argv[1:] if argv is None else argv))
        value = read_stdin()
        code = supervise(
            value["max_execution_seconds"],
            lambda deadline, watchdog: run_execution(value, deadline=deadline, watchdog=watchdog),
            unknown=3,
        )
    except (Exception, DeadlineExpired, KeyboardInterrupt):
        code = 1
    print(STATUSES[code])
    return code


if __name__ == "__main__":
    raise SystemExit(main())
