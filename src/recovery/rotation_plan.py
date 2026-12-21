"""Build a deterministic private A8 plan from bound collection or legacy evidence."""

from __future__ import annotations

import os
import sys
from dataclasses import asdict
from pathlib import Path

from recovery.rotation_collect import CollectionAuthority, replay_frozen_input
from recovery.rotation_dryrun import (
    LOCAL_VERIFIER,
    REMOTE_VERIFIER,
    GenerationSnapshot,
    InventorySnapshot,
    RetentionPolicy,
    VerificationEvidence,
)
from recovery.rotation_inventory import (
    identity,
    validate_hashes,
    validate_inventory,
    validate_local,
)
from recovery.rotation_once import output_budget
from recovery.rotation_runtime import (
    HEX,
    ID,
    DeadlineExpired,
    canonical,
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
    read_stdin,
    require,
    separate,
    timestamp,
    validate_bindings,
    write_private,
)

PLAN = "postgres-recovery-deletion-plan/v1"
LEGACY = "postgres-recovery-legacy-verification/v1"
COLLECTION = "postgres-recovery-rotation-collection/v1"


def validate_execution(execution: dict) -> None:
    fields_exact(
        execution,
        "max_deletions",
        "max_execution_seconds",
        "max_lock_seconds",
        "max_new_generations",
    )
    integer(execution["max_deletions"], 1)
    integer(execution["max_execution_seconds"], 1, 14400)
    integer(execution["max_lock_seconds"], 1, execution["max_execution_seconds"])
    integer(execution["max_new_generations"], 0)


def collection_pages(observation: dict, limits) -> None:
    fields_exact(
        observation, "complete", "objects", "pages", "issues", "started_at_utc", "finished_at_utc"
    )
    require(observation["complete"] is True and observation["issues"] == [])
    require(timestamp(observation["started_at_utc"]) <= timestamp(observation["finished_at_utc"]))
    pages = observation["pages"]
    require(isinstance(pages, list) and 1 <= len(pages) <= limits.max_pages)
    require(len(observation["objects"]) <= len(pages) * limits.page_size)
    token, seen = None, set()
    for index, page in enumerate(pages):
        fields_exact(page, "continuation_token", "next_continuation_token", "is_truncated")
        require(page["continuation_token"] == token)
        truncated = index < len(pages) - 1
        require(page["is_truncated"] is truncated)
        token = page["next_continuation_token"]
        if truncated:
            require(isinstance(token, str) and bool(token))
            require(token not in seen)
            seen.add(token)
        else:
            require(token is None)


def collection_local(observation: dict) -> tuple[dict, dict]:
    fields_exact(
        observation,
        "complete",
        "completed",
        "staging",
        "issues",
        "started_at_utc",
        "finished_at_utc",
        "root_identity",
        "completed_identity",
        "staging_state",
    )
    require(observation["complete"] is True and observation["issues"] == [])
    require(observation["staging"] == [] and observation["staging_state"] in ("observed", "absent"))
    require(timestamp(observation["started_at_utc"]) <= timestamp(observation["finished_at_utc"]))
    identity(observation["completed_identity"], directory=True)
    require(isinstance(observation["completed"], dict))
    local, hashes = {}, {}
    for name, row in observation["completed"].items():
        fields_exact(row, "files", "captured", "children", "identity")
        require(row["captured"] is True and row["children"] == sorted(row["files"]))
        for details in row["files"].values():
            fields_exact(details, "sha256", "identity")
        local[name] = {
            "identity": row["identity"],
            "files": {key: item["identity"] for key, item in row["files"].items()},
        }
        hashes[name] = {key: item["sha256"] for key, item in row["files"].items()}
    return {
        "root": observation["root_identity"],
        "completed": observation["completed_identity"][:2],
        "local": local,
    }, hashes


def collection_evidence(payloads: tuple[bytes, bytes, bytes], bindings: dict, pins: dict):
    frozen_bytes, report_bytes, evidence_bytes = payloads
    frozen, report, evidence = map(decode, payloads)
    fields_exact(frozen, "contract_version", "inventory", "pins", "policy")
    require(
        frozen["contract_version"] == COLLECTION and frozen["policy"] == asdict(RetentionPolicy())
    )
    require(normalized_pins(frozen["pins"]) == pins)
    require(replay_frozen_input(frozen_bytes.decode()).encode() == report_bytes)
    require(report["candidate_set_status"] == "advisory")
    fields_exact(
        evidence,
        "contract_version",
        "authority",
        "limits",
        "max_output_bytes",
        "snapshot_id",
        "evidence_ref",
        "recovery_root",
        "capture_root",
        "sequence",
        "L0",
        "R0",
        "V",
        "R1",
        "L1",
        "issues",
        "limitations",
        "input_sha256",
        "report_sha256",
    )
    require(evidence["contract_version"] == COLLECTION and evidence["issues"] == [])
    require(evidence["sequence"] == ["L0", "R0", "V", "R1", "L1"])
    require(evidence["input_sha256"] == digest(frozen_bytes))
    require(evidence["report_sha256"] == digest(report_bytes))
    require(evidence["recovery_root"] == bindings["recovery_root"])
    authority = CollectionAuthority(**evidence["authority"])
    human_reference(authority.handoff_ref)
    require(authority.target_ref == "sha256:" + digest(canonical(bindings)))
    require(authority.r2_read_only_ref == authority.handoff_ref + "/reader")
    require(authority.local_identity_ref == authority.handoff_ref + "/execution-identity")
    require(authority.local_write_capable is True)
    snapshot = evidence["snapshot_id"]
    pattern(snapshot, ID)
    ref = lexical(evidence["evidence_ref"])
    require(ref.name == "evidence.json" and ref.parent.name == snapshot)
    require(lexical(evidence["capture_root"]) == ref.parent / "captures")
    separate(ref.parent, Path(bindings["recovery_root"]))
    limits = limits_from(evidence["limits"])
    require(evidence["max_output_bytes"] == output_budget(limits))
    require(sum(map(len, payloads)) <= evidence["max_output_bytes"])
    for side in ("R0", "R1"):
        collection_pages(evidence[side], limits)
    require(evidence["R0"]["objects"] == evidence["R1"]["objects"])
    require(evidence["L0"]["completed_identity"] == evidence["L1"]["completed_identity"])
    state, hashes = collection_local(evidence["L0"])
    require((state, hashes) == collection_local(evidence["L1"]))
    state["remote"] = evidence["R0"]["objects"]
    validate_inventory(state, limits, normal=True)
    inventory = frozen["inventory"]
    fields_exact(inventory, *InventorySnapshot.__dataclass_fields__)
    require(
        inventory["snapshot_id"] == snapshot and inventory["authority_ref"] == authority.handoff_ref
    )
    require(all(inventory[field] is True for field in ("local_complete", "r2_complete", "stable")))
    require(inventory["limitations"] == evidence["limitations"])
    require(inventory["completeness_evidence_ref"] == f"{ref}#completeness")
    require(inventory["stability_evidence_ref"] == f"{ref}#stability")
    require(inventory["generations"] == evidence["V"])
    records = {}
    for row in evidence["V"]:
        fields_exact(row, *GenerationSnapshot.__dataclass_fields__)
        name = row["generation_id"]
        pattern(name, ID)
        require(name not in records and name in hashes)
        for side in ("local", "r2"):
            require(row[side]["evidence_ref"] == f"{ref}#V/{name}/{side}")
        records[name] = {"hashes": hashes[name], "verification": row}
    require(set(records) == set(state["local"]))
    return report, evidence, state, records


def build_normal_plan(
    *,
    input_json: bytes,
    report_json: bytes,
    evidence_json: bytes,
    expected_evidence_sha256: str,
    bindings: dict,
    pins: dict,
    execution: dict,
    targets: list,
) -> tuple[bytes, str]:
    validate_bindings(bindings)
    pins = normalized_pins(pins)
    pattern(expected_evidence_sha256, HEX)
    require(digest(evidence_json) == expected_evidence_sha256)
    report, evidence, state, records = collection_evidence(
        (input_json, report_json, evidence_json), bindings, pins
    )
    allowed = {row["generation_id"] for row in report["advisory_candidates"]}
    require(isinstance(targets, list))
    require(all(isinstance(name, str) and name in allowed for name in targets))
    return finish_plan(
        mode="normal",
        bindings=bindings,
        pins=pins,
        execution=execution,
        targets=targets,
        limits=evidence["limits"],
        state=state,
        records=records,
        source={
            "kind": COLLECTION,
            "attempt": evidence["snapshot_id"],
            "evidence_ref": evidence["evidence_ref"],
            "input_sha256": digest(input_json),
            "report_sha256": digest(report_json),
            "evidence_sha256": digest(evidence_json),
        },
    )


def build_legacy_plan(
    *,
    evidence_json: bytes,
    bindings: dict,
    pins: dict,
    execution: dict,
    targets: list,
) -> tuple[bytes, str]:
    evidence = decode(evidence_json)
    fields_exact(
        evidence,
        "kind",
        "gate_ref",
        "bindings",
        "pins",
        "limits",
        "archive_root",
        "state",
        "verified",
        "excluded",
        "correspondence_sha256",
    )
    require(evidence["kind"] == LEGACY and evidence["bindings"] == bindings)
    human_reference(evidence["gate_ref"])
    current_pins = normalized_pins(pins)
    require(evidence["pins"] == current_pins)
    require(isinstance(evidence["verified"], dict) and isinstance(evidence["excluded"], list))
    require(not set(evidence["verified"]) & set(evidence["excluded"]))
    require(isinstance(targets, list))
    require(all(isinstance(name, str) and name in evidence["verified"] for name in targets))
    return finish_plan(
        mode="legacy",
        bindings=bindings,
        pins=current_pins,
        execution=execution,
        targets=targets,
        limits=evidence["limits"],
        state=evidence["state"],
        records={name: evidence["verified"][name] for name in targets},
        source={
            "kind": LEGACY,
            "evidence_sha256": digest(evidence_json),
            "correspondence_sha256": evidence["correspondence_sha256"],
            "archive_root": evidence["archive_root"],
            "gate_ref": evidence["gate_ref"],
        },
    )


def row_binding(name: str, record: dict) -> str:
    return (
        record["verification"]["completed_at_utc"]
        if "verification" in record
        else record["completed_at_utc"]
    )


def finish_plan(*, mode, bindings, pins, execution, targets, limits, state, records, source):
    require(len(set(targets)) == len(targets))
    targets = sorted(targets, key=lambda name: (row_binding(name, records[name]), name))
    names = set(state["local"]) | {obj.split("/")[-2] for obj in state["remote"]}
    plan = {
        "kind": PLAN,
        "mode": mode,
        "bindings": bindings,
        "pins": pins,
        "execution": execution,
        "limits": limits,
        "state": state,
        "records": records,
        "source": source,
        "targets": targets,
        "retained": sorted(names - set(targets)),
    }
    validate_plan(plan)
    payload = canonical(plan)
    return payload, digest(payload)


def validate_plan(plan: dict) -> None:
    fields_exact(
        plan,
        "kind",
        "mode",
        "bindings",
        "pins",
        "execution",
        "limits",
        "state",
        "records",
        "source",
        "targets",
        "retained",
    )
    require(plan["kind"] == PLAN and plan["mode"] in ("normal", "legacy"))
    normal = plan["mode"] == "normal"
    validate_bindings(plan["bindings"])
    require(plan["pins"] == normalized_pins(plan["pins"]))
    limits = limits_from(plan["limits"])
    execution = plan["execution"]
    validate_execution(execution)
    groups = validate_inventory(plan["state"], limits, normal=normal)
    local = plan["state"]["local"]
    records, targets = plan["records"], plan["targets"]
    require(isinstance(targets, list) and 0 < len(targets) <= execution["max_deletions"])
    for name in targets:
        pattern(name, ID)
    require(len(set(targets)) == len(targets) and set(targets) <= set(groups))
    require(plan["retained"] == sorted((set(local) | set(groups)) - set(targets)))
    require(isinstance(records, dict) and set(records) == (set(local) if normal else set(targets)))
    source = plan["source"]
    if normal:
        fields_exact(
            source,
            "kind",
            "attempt",
            "evidence_ref",
            "input_sha256",
            "report_sha256",
            "evidence_sha256",
        )
        require(source["kind"] == COLLECTION)
        pattern(source["attempt"], ID)
        ref = lexical(source["evidence_ref"])
        require(ref.name == "evidence.json" and ref.parent.name == source["attempt"])
        separate(ref.parent, Path(plan["bindings"]["recovery_root"]))
        for key in ("input_sha256", "report_sha256"):
            pattern(source[key], HEX)
        for name, record in records.items():
            fields_exact(record, "hashes", "verification")
            validate_hashes(record["hashes"], local[name]["files"])
            row = record["verification"]
            fields_exact(row, *GenerationSnapshot.__dataclass_fields__)
            require(
                row["generation_id"] == name
                and row["manifest_sha256"] == record["hashes"]["manifest.json"]
            )
            completed = timestamp(row["completed_at_utc"])
            for side, verifier in (("local", LOCAL_VERIFIER), ("r2", REMOTE_VERIFIER)):
                evidence = row[side]
                fields_exact(evidence, *VerificationEvidence.__dataclass_fields__)
                require(evidence["verifier"] == verifier and evidence["status"] == "PASS")
                require(evidence["issues"] == [] and evidence["generation_id"] == name)
                require(evidence["manifest_sha256"] == row["manifest_sha256"])
                require(evidence["completed_at_utc"] == row["completed_at_utc"])
                require(timestamp(evidence["verified_at_utc"]) >= completed)
                require(evidence["evidence_ref"] == f"{ref}#V/{name}/{side}")
        newest = min(
            records,
            key=lambda name: (-timestamp(row_binding(name, records[name])).timestamp(), name),
        )
        require(newest not in targets)
    else:
        fields_exact(
            source, "kind", "archive_root", "gate_ref", "evidence_sha256", "correspondence_sha256"
        )
        require(source["kind"] == LEGACY and execution["max_new_generations"] == 0)
        human_reference(source["gate_ref"])
        pattern(source["correspondence_sha256"], HEX)
        separate(lexical(source["archive_root"]), Path(plan["bindings"]["recovery_root"]))
        require(not set(targets) & set(local))
        for name, row in records.items():
            fields_exact(
                row,
                "local_verification",
                "remote_verification",
                "archive",
                "hashes",
                "manifest_sha256",
                "created_at_utc",
                "completed_at_utc",
                "remote",
            )
            require(row["local_verification"] == {"verifier": LOCAL_VERIFIER, "status": "PASS"})
            require(row["remote_verification"] == {"verifier": REMOTE_VERIFIER, "status": "PASS"})
            require(timestamp(row["created_at_utc"]) <= timestamp(row["completed_at_utc"]))
            validate_local(row["archive"], limits)
            validate_hashes(row["hashes"], row["archive"]["files"])
            require(row["hashes"]["manifest.json"] == row["manifest_sha256"])
            require(row["remote"] == groups[name] and set(row["remote"]) == set(row["hashes"]))
            require(
                all(
                    obj["size"] == row["archive"]["files"][key][3]
                    for key, obj in row["remote"].items()
                )
            )
    pattern(source["evidence_sha256"], HEX)
    require(targets == sorted(targets, key=lambda name: (row_binding(name, records[name]), name)))
    for pin in plan["pins"]["pins"]:
        name = pin["generation_id"]
        require(name in plan["retained"])
        if normal:
            require(pin["manifest_sha256"] == records[name]["hashes"]["manifest.json"])


def main(argv=None) -> int:
    try:
        require(not (sys.argv[1:] if argv is None else argv))
        value = read_stdin()
        fields_exact(
            value,
            "mode",
            "bindings",
            "pins",
            "execution",
            "targets",
            "source",
            "output",
            "max_input_bytes",
        )
        integer(value["max_input_bytes"], 1)
        source, output = lexical(value["source"]), lexical(value["output"])
        uid = os.geteuid()
        private_directory(output.parent, uid)
        root = lexical(value["bindings"]["recovery_root"])
        separate(output.parent, root)
        separate(source, root)
        options = {key: value[key] for key in ("bindings", "pins", "execution", "targets")}
        if value["mode"] == "normal":
            private_directory(source, uid)
            payloads = {
                filename.replace(".", "_"): private_file(
                    source / filename, uid, value["max_input_bytes"]
                )
                for filename in ("input.json", "report.json", "evidence.json")
            }
            require(
                decode(payloads["evidence_json"])["evidence_ref"] == str(source / "evidence.json")
            )
            receipt = decode(private_file(source / "receipt.json", uid, 128))
            fields_exact(receipt, "evidence_sha256")
            payload, sha256 = build_normal_plan(
                **options,
                **payloads,
                expected_evidence_sha256=receipt["evidence_sha256"],
            )
        else:
            require(value["mode"] == "legacy")
            private_directory(source.parent, uid)
            payload, sha256 = build_legacy_plan(
                **options,
                evidence_json=private_file(source, uid, value["max_input_bytes"]),
            )
        write_private(output, payload)
    except (Exception, DeadlineExpired, KeyboardInterrupt):
        print("plan_rejected")
        return 1
    print(f"plan_frozen sha256={sha256}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
