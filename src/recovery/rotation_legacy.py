"""Offline correspondence and gated read-back of legacy R2-only generations."""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

from recovery.rotation_collect import _directory
from recovery.rotation_dryrun import LOCAL_VERIFIER, REMOTE_VERIFIER
from recovery.rotation_inventory import (
    child_directory,
    file_set,
    hash_files,
    local_row,
    manifest_identity,
    observe,
    remote_groups,
    verify_copy,
)
from recovery.rotation_once import output_budget
from recovery.rotation_plan import LEGACY
from recovery.rotation_runtime import (
    HEX,
    ID,
    DeadlineExpired,
    canonical,
    check_capacity,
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
    private_directory,
    private_file,
    private_workspace,
    read_stdin,
    remaining,
    require,
    runtime_preflight,
    schedule_window,
    separate,
    supervise,
    validate_bindings,
    validate_runtime,
    write_private,
)

CORRESPONDENCE = "postgres-recovery-legacy-correspondence/v1"


def inventory_rows(payload: bytes) -> dict:
    value = decode(payload)
    fields_exact(value, "generations")
    require(isinstance(value["generations"], list))
    rows = {}
    for row in value["generations"]:
        fields_exact(row, "generation_id", "files")
        name = row["generation_id"]
        pattern(name, ID)
        require(name not in rows and isinstance(row["files"], list))
        files = {}
        for artifact in row["files"]:
            fields_exact(artifact, "name", "size")
            filename = artifact["name"]
            require(isinstance(filename, str) and filename not in files)
            integer(artifact["size"], 1)
            files[filename] = artifact["size"]
        file_set(files)
        rows[name] = files
    return rows


def compare_inventories(r2_inventory: bytes, archive_inventory: bytes) -> dict:
    remote = inventory_rows(r2_inventory)
    archive = inventory_rows(archive_inventory)
    common = remote.keys() & archive.keys()
    return {
        "kind": CORRESPONDENCE,
        "r2_inventory_sha256": digest(r2_inventory),
        "archive_inventory_sha256": digest(archive_inventory),
        "matched": {name: remote[name] for name in sorted(common) if remote[name] == archive[name]},
        "mismatched": sorted(name for name in common if remote[name] != archive[name]),
        "r2_only": sorted(remote.keys() - archive.keys()),
        "archive_only": sorted(archive.keys() - remote.keys()),
    }


def validate_correspondence(record: dict) -> None:
    fields_exact(
        record,
        "kind",
        "r2_inventory_sha256",
        "archive_inventory_sha256",
        "matched",
        "mismatched",
        "r2_only",
        "archive_only",
    )
    require(record["kind"] == CORRESPONDENCE and isinstance(record["matched"], dict))
    for field in ("r2_inventory_sha256", "archive_inventory_sha256"):
        pattern(record[field], HEX)
    seen = set()
    for names in (
        record["matched"],
        record["mismatched"],
        record["r2_only"],
        record["archive_only"],
    ):
        require(isinstance(names, dict | list))
        for name in names:
            pattern(name, ID)
            require(name not in seen)
            seen.add(name)
    for files in record["matched"].values():
        require(isinstance(files, dict))
        file_set(files)
        for value in files.values():
            integer(value, 1)


def verify_legacy(value: dict, *, make_client=None, deadline=None) -> tuple[int, int]:
    fields_exact(
        value,
        "mode",
        "gate_ref",
        "bindings",
        "runtime",
        "pins",
        "archive_root",
        "attempt_id",
        "max_execution_seconds",
        "correspondence",
        "targets",
    )
    require(value["mode"] == "l1")
    human_reference(value["gate_ref"])
    pattern(value["attempt_id"], ID)
    integer(value["max_execution_seconds"], 1, 14400)
    bindings, runtime = value["bindings"], value["runtime"]
    validate_bindings(bindings)
    validate_runtime(runtime)
    pins = normalized_pins(value["pins"])
    deadline = deadline or time.monotonic() + value["max_execution_seconds"]
    with deadline_at(deadline):
        parent = runtime_preflight(runtime, bindings)
        archive = lexical(value["archive_root"])
        root = Path(bindings["recovery_root"])
        for anchor in (parent, root, Path(runtime["code_root"])):
            separate(archive, anchor)
        limits = limits_from(runtime["limits"])
        corr_path = lexical(value["correspondence"])
        require(corr_path.is_relative_to(parent))
        payload = private_file(corr_path, runtime["uid"], output_budget(limits))
        correspondence = decode(payload)
        validate_correspondence(correspondence)
        targets = value["targets"]
        require(isinstance(targets, list) and bool(targets))
        for name in targets:
            pattern(name, ID)
            require(name in correspondence["matched"])
        require(len(targets) == len(set(targets)))
        require(len(targets) <= limits.max_objects // 3)
        require(
            sum(sum(correspondence["matched"][name].values()) for name in targets)
            <= limits.max_local_bytes
        )
        config = credentials(Path(runtime["reader_env"]), runtime["uid"], bindings["target"])
        check_capacity(parent, limits)
        schedule_window(runtime["schedule"], remaining(deadline))
        reader = (make_client or client_for)(config, runtime, deadline)
        state = observe(root, reader, limits, normal=False)
        remote = remote_groups(state["remote"], limits)
        accepted, excluded = {}, []
        attempt = parent / value["attempt_id"]
        attempt.mkdir(mode=0o700)
        with private_workspace(parent), _directory(archive) as archive_fd:
            for name in sorted(targets):
                try:
                    row = verify_one(
                        name, archive_fd, attempt, state, remote, correspondence, reader, limits
                    )
                    accepted[name] = row
                except Exception:
                    excluded.append(name)
            for name, record in accepted.items():
                with child_directory(archive_fd, name) as fd:
                    require(local_row(fd, limits) == record["archive"])
            require(state == observe(root, reader, limits, normal=False))
        record = {
            "kind": LEGACY,
            "gate_ref": value["gate_ref"],
            "bindings": bindings,
            "pins": pins,
            "limits": runtime["limits"],
            "archive_root": str(archive),
            "state": state,
            "verified": accepted,
            "excluded": excluded,
            "correspondence_sha256": digest(payload),
        }
        output = canonical(record)
        require(len(output) <= output_budget(limits))
        write_private(attempt / "verification.json", output)
        return len(accepted), len(excluded)


def verify_one(name, archive_fd, attempt, state, remote, correspondence, reader, limits):
    require(name not in state["local"] and name in remote)
    objects = remote[name]
    sizes = correspondence["matched"][name]
    require(sizes == {key: row["size"] for key, row in objects.items()})
    destination = attempt / name
    destination.mkdir(mode=0o700)
    with child_directory(archive_fd, name) as fd:
        archive = local_row(fd, limits)
        require(sizes == {key: row[3] for key, row in archive["files"].items()})
        manifest = manifest_identity(fd, name, archive)
        hashes = hash_files(fd, archive, limits, destination)
        require(manifest["manifest_sha256"] == hashes["manifest.json"])
        verify_copy(destination, reader, archive, objects)
        require(local_row(fd, limits) == archive)
    return {
        **manifest,
        "local_verification": {"verifier": LOCAL_VERIFIER, "status": "PASS"},
        "remote_verification": {"verifier": REMOTE_VERIFIER, "status": "PASS"},
        "archive": archive,
        "hashes": hashes,
        "remote": objects,
    }


def offline(value: dict) -> tuple[int, int]:
    fields_exact(value, "mode", "r2_inventory", "archive_inventory", "output", "max_input_bytes")
    integer(value["max_input_bytes"], 1)
    uid = os.geteuid()
    remote, archive, output = (
        lexical(value[key]) for key in ("r2_inventory", "archive_inventory", "output")
    )
    for path in (remote, archive, output):
        private_directory(path.parent, uid)
    record = compare_inventories(
        private_file(remote, uid, value["max_input_bytes"]),
        private_file(archive, uid, value["max_input_bytes"]),
    )
    write_private(output, canonical(record))
    return len(record["matched"]), sum(
        len(record[key]) for key in ("mismatched", "archive_only", "r2_only")
    )


def main(argv=None) -> int:
    try:
        require(not (sys.argv[1:] if argv is None else argv))
        value = read_stdin()
        if value.get("mode") == "offline":
            matched, excluded = offline(value)
            print(f"correspondence_recorded matched={matched} excluded={excluded}")
        else:

            def work(deadline, _watchdog):
                verified, excluded = verify_legacy(value, deadline=deadline)
                print(
                    f"legacy_verification_recorded verified={verified} excluded={excluded}",
                    flush=True,
                )
                return int(excluded != 0)

            code = supervise(value["max_execution_seconds"], work, unknown=2)
            if code == 2:
                print("legacy_attempt_failed_or_unknown_no_retry")
            return code
    except (Exception, DeadlineExpired, KeyboardInterrupt):
        print("legacy_attempt_failed_or_unknown_no_retry")
        return 2
    return 0 if excluded == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
