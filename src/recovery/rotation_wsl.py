"""Gate D one-shot WSL2 caller for the unmodified A7 collector."""

from __future__ import annotations

import sys
import time
from pathlib import Path

from recovery.rotation_collect import CollectionAuthority, collect_inventory
from recovery.rotation_once import output_budget
from recovery.rotation_runtime import (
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
    limits_from,
    pattern,
    pins_from,
    private_workspace,
    read_stdin,
    remaining,
    require,
    runtime_preflight,
    schedule_window,
    supervise,
    validate_bindings,
    validate_runtime,
    write_private,
)

STATUSES = {
    0: "attempt_finished_advisory",
    1: "attempt_started_blocked_or_failed",
    2: "preflight_failed_attempt_not_started",
    3: "attempt_state_unknown_no_retry",
}


def run_collection(value: dict, *, collector=None, make_client=None, deadline=None) -> int:
    started = False
    try:
        fields_exact(
            value,
            "mode",
            "gate_ref",
            "bindings",
            "runtime",
            "pins",
            "attempt_id",
            "max_execution_seconds",
        )
        require(value["mode"] == "wsl2-collection")
        human_reference(value["gate_ref"])
        pattern(value["attempt_id"], ID)
        integer(value["max_execution_seconds"], 1, 14400)
        bindings, runtime = value["bindings"], value["runtime"]
        validate_bindings(bindings)
        validate_runtime(runtime)
        pins = pins_from(value["pins"])
        deadline = deadline or time.monotonic() + value["max_execution_seconds"]
        with deadline_at(deadline):
            parent = runtime_preflight(runtime, bindings)
            attempt = parent / value["attempt_id"]
            require(not attempt.exists() and not attempt.is_symlink())
            config = credentials(Path(runtime["reader_env"]), runtime["uid"], bindings["target"])
            limits = limits_from(runtime["limits"])
            check_capacity(parent, limits)
            schedule_window(runtime["schedule"], remaining(deadline))
            client = (make_client or client_for)(config, runtime, deadline, value["attempt_id"])
            authority = CollectionAuthority(
                handoff_ref=value["gate_ref"],
                target_ref="sha256:" + digest(canonical(bindings)),
                r2_read_only_ref=value["gate_ref"] + "/reader",
                local_identity_ref=value["gate_ref"] + "/execution-identity",
                local_write_capable=True,
            )
            with private_workspace(parent):
                started = True
                result = (collector or collect_inventory)(
                    recovery_root=Path(bindings["recovery_root"]),
                    attempt_dir=attempt,
                    client=client,
                    authority=authority,
                    limits=limits,
                    pins=pins,
                    snapshot_id=value["attempt_id"],
                    evidence_ref=str(attempt / "evidence.json"),
                    max_output_bytes=output_budget(limits),
                )
                write_private(
                    attempt / "receipt.json",
                    canonical({"evidence_sha256": digest(result.evidence_json.encode())}),
                )
                return 0 if decode(result.report_json)["candidate_set_status"] == "advisory" else 1
    except (DeadlineExpired, KeyboardInterrupt):
        return 3 if started else 2
    except Exception:
        return 1 if started else 2


def main(argv=None) -> int:
    try:
        require(not (sys.argv[1:] if argv is None else argv))
        value = read_stdin()
        code = supervise(
            value["max_execution_seconds"],
            lambda deadline, _watchdog: run_collection(value, deadline=deadline),
            unknown=3,
        )
    except (Exception, DeadlineExpired, KeyboardInterrupt):
        code = 2
    print(STATUSES[code])
    return code


if __name__ == "__main__":
    raise SystemExit(main())
