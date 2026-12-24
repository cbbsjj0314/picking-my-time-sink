"""Check PMTS collection runs once, keep private state, and alert on verdict changes."""

from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import json
import logging
import math
import os
import re
import sys
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from functools import partial
from itertools import pairwise
from pathlib import Path
from typing import Any, NoReturn

import httpx
import psycopg

from chzzk.normalize.category_lives import KST
from chzzk.observability.audit_collection_window import JsonArtifact, read_json_artifact
from steam.observability.exporter import build_pg_conninfo_from_env

LOGGER = logging.getLogger(__name__)

CHZZK = "chzzk"
STEAM_CCU = "steam-ccu"
STEAM_PRICE = "steam-price"
STEAM_DAILY = "steam-daily"
OBSERVATION = "observation"


@dataclass(frozen=True, slots=True)
class Target:
    """Judgement thresholds for one collection target."""

    name: str
    allowance: dt.timedelta
    deadline: dt.timedelta | None = None
    min_ratio: float | None = None


def _minutes(value: int) -> dt.timedelta:
    return dt.timedelta(minutes=value)


DAILY_ALLOWANCE = _minutes(60)
TARGETS = (
    Target(CHZZK, allowance=_minutes(15), deadline=_minutes(70)),
    Target(STEAM_CCU, allowance=_minutes(25), deadline=_minutes(70), min_ratio=0.90),
    Target(STEAM_PRICE, allowance=_minutes(30), deadline=_minutes(120), min_ratio=0.80),
    # Daily has no elapsed deadline; it is judged per KST date.
    Target(STEAM_DAILY, allowance=DAILY_ALLOWANCE, min_ratio=0.90),
)
SUBJECTS = (*(target.name for target in TARGETS), OBSERVATION)

HOST_IDLE_GAP = _minutes(35)
ACTIVITY_LOOKBACK = dt.timedelta(hours=48)
MAX_CLOSED_IDLE = 200
MAX_OPENED_RUNS = 50
DAILY_DUE = dt.time(4, 45)
STALE_AFTER = _minutes(45)
FAILURE_LIMIT = 2
UNREAD_LIMIT = 2
HISTORY_DAYS = 30
MAX_TRANSITIONS = 1000
DB_TIMEOUT_SECONDS = 5
HTTP_TIMEOUT_SECONDS = 10.0
ALERT_ATTEMPTS = 3
HEARTBEAT_ATTEMPTS = 2
DEFAULT_NTFY_BASE_URL = "https://ntfy.sh"

EXIT_OK = 0
EXIT_NOT_SAVED = 1
EXIT_CONFIG = 2
EXIT_LOCK_BUSY = 75

# Run classes.
LOADED = "loaded"
FAILED = "failed"
IGNORED = "ignored"
IN_PROGRESS = "in_progress"
MISSING = "missing"
UNREADABLE = "unreadable"
RUN_KINDS = frozenset({LOADED, FAILED, IGNORED, IN_PROGRESS, MISSING, UNREADABLE})

# Verdicts. Only NORMAL and ABNORMAL are settled.
NORMAL = "normal"
ABNORMAL = "abnormal"
UNKNOWN = "unknown"
PENDING = "pending"
SETTLED = frozenset({NORMAL, ABNORMAL})
VERDICT_LABELS = {
    NORMAL: "정상",
    ABNORMAL: "이상",
    UNKNOWN: "확인 불가",
    PENDING: "판단 보류",
}

DB_MATCHED = "matched"
DB_MISMATCH = "DB_MISMATCH"
FILE_UNREADABLE = "FILE_UNREADABLE"
BUCKET_UNAVAILABLE = "BUCKET_UNAVAILABLE"
DB_UNAVAILABLE = "DB_UNAVAILABLE"
# Order is the reason precedence of the contract.
REASON_LABELS = {
    "MARKER_MISSING": "실행 허용 표시 없음",
    "AUTH": "인증 실패",
    "RUN_FAILED": "수집 실패",
    "NO_TARGETS": "수집 대상 없음",
    "ZERO_LOADED": "적재 0건",
    "RESULT_MISSING": "결과 없음",
    "NO_RECENT_RUN": "실행 기록 없음",
    "LOW_RATIO": "적재율 낮음",
    DB_MISMATCH: "DB 불일치",
    FILE_UNREADABLE: "결과 파일 읽기 실패",
    BUCKET_UNAVAILABLE: "적재 시간대 확인 불가",
    DB_UNAVAILABLE: "DB 연결 실패",
}

RUN_ID_RE = re.compile(r"\d{8}T\d{6}(?:\d{6})?Z")
DAILY_START_RE = re.compile(r"([01][0-9]|2[0-3]):([0-5][0-9])")
NTFY_TOPIC_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
HISTORY_NAME_RE = re.compile(r"history-(\d{8})\.jsonl")

STATE_VERSION = 1
STATE_FILE = "state.json"
LATEST_FILE = "latest.json"
TRANSITIONS_FILE = "transitions.jsonl"
LOCK_FILE = "monitor.lock"

ROW_EXISTS_SQL = {
    "fact_chzzk_category_30m": (
        "SELECT EXISTS (SELECT 1 FROM fact_chzzk_category_30m WHERE bucket_time = %s)"
    ),
    "fact_chzzk_category_channel_30m": (
        "SELECT EXISTS (SELECT 1 FROM fact_chzzk_category_channel_30m WHERE bucket_time = %s)"
    ),
    "fact_steam_ccu_30m": (
        "SELECT EXISTS (SELECT 1 FROM fact_steam_ccu_30m"
        " WHERE canonical_game_id = %s AND bucket_time = %s)"
    ),
    "fact_steam_price_1h": (
        "SELECT EXISTS (SELECT 1 FROM fact_steam_price_1h"
        " WHERE canonical_game_id = %s AND bucket_time = %s AND region = %s)"
    ),
    "fact_steam_rank_daily": (
        "SELECT EXISTS (SELECT 1 FROM fact_steam_rank_daily"
        " WHERE snapshot_date = %s AND market = %s AND rank_type = %s AND rank_position = %s)"
    ),
    "fact_steam_reviews_daily": (
        "SELECT EXISTS (SELECT 1 FROM fact_steam_reviews_daily"
        " WHERE canonical_game_id = %s AND snapshot_date = %s)"
    ),
}

Interval = tuple[dt.datetime, dt.datetime]
Probe = tuple[str, tuple[Any, ...]]
Connect = Callable[..., Any]


class ConfigError(Exception):
    """Invalid configuration; the message names settings, never their values."""


@dataclass(frozen=True, slots=True)
class Run:
    """One classified run. `db` is only maintained on the newest loaded run."""

    run_id: str
    kind: str
    started_at: dt.datetime
    failure: str | None = None
    http_status: int | None = None
    loaded: dict[str, int] = field(default_factory=dict)
    ratio: float | None = None
    duration_ms: int | None = None
    db: str | None = None


@dataclass(slots=True)
class SubjectState:
    """Persisted verdict and evidence position for one target or `observation`."""

    verdict: str | None = None
    settled: str | None = None
    reason: str | None = None
    http_status: int | None = None
    notified: str | None = None
    unread_count: int = 0
    runs: list[Run] = field(default_factory=list)
    recent_loaded: list[Run] = field(default_factory=list)
    floor: str | None = None
    older_failed: int = 0
    older_unopened: bool = False


@dataclass(slots=True)
class State:
    """All state carried between checks."""

    subjects: dict[str, SubjectState] = field(
        default_factory=lambda: {name: SubjectState() for name in SUBJECTS}
    )
    activity: list[dt.datetime] = field(default_factory=list)
    closed_idle: list[Interval] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class Judgement:
    """Verdict for one subject in one check."""

    verdict: str
    reason: str | None = None
    http_status: int | None = None
    estimated_missing: dt.date | None = None


@dataclass(frozen=True, slots=True)
class Paths:
    """Read-only evidence locations."""

    steam_jobs: Path
    chzzk_orchestration: Path
    chzzk_probe: Path
    authority_marker: Path

    def runs_dir(self, target: str) -> Path:
        if target == CHZZK:
            return self.chzzk_orchestration
        cadence = {STEAM_CCU: "ccu-30m", STEAM_PRICE: "price-1h", STEAM_DAILY: "daily"}
        return self.steam_jobs / cadence[target]


# --- Run evidence -----------------------------------------------------------------------


def parse_run_id(name: str) -> dt.datetime | None:
    """Return the UTC start encoded in a run ID, or None for any other name."""

    if RUN_ID_RE.fullmatch(name) is None:
        return None
    try:
        return dt.datetime.strptime(
            name, "%Y%m%dT%H%M%SZ" if len(name) == 16 else "%Y%m%dT%H%M%S%fZ"
        ).replace(tzinfo=dt.UTC)
    except ValueError:
        return None


def _run_key(run_id: str) -> tuple[dt.datetime, str]:
    # IDs with and without microseconds do not sort chronologically as text.
    started_at = parse_run_id(run_id)
    if started_at is None:
        raise ValueError("invalid run ID")
    return started_at, run_id


def _parse_time(value: object) -> dt.datetime:
    parsed = dt.datetime.fromisoformat(value) if isinstance(value, str) else None
    if parsed is None or parsed.tzinfo is None:
        raise ValueError("timezone-aware timestamp required")
    return parsed.astimezone(dt.UTC)


def _iso(value: dt.datetime) -> str:
    return value.astimezone(dt.UTC).isoformat()


def _read_json(path: Path) -> JsonArtifact:
    try:
        return read_json_artifact(path)
    except (ValueError, RecursionError):
        # Oversized integers and deep nesting are not JSONDecodeError.
        return JsonArtifact("invalid_json")


def _count(payload: Mapping[str, Any], *keys: str) -> int | None:
    value: Any = payload
    for key in keys:
        if not isinstance(value, Mapping):
            return None
        value = value.get(key)
    return value if type(value) is int and value >= 0 else None


def _measure(target: str, payload: Mapping[str, Any]) -> dict[str, Any] | None:
    """Return loaded counts, target count, and ratio, or None when a value is absent."""

    if target == CHZZK:
        loaded = {
            role: _count(payload, "guarded_write", role, "committed_row_count")
            for role in ("category", "channel")
        }
        if None in loaded.values():
            return None
        inputs = [
            _count(payload, "guarded_write", role, "input_row_count")
            for role in ("category", "channel")
        ]
        return {"loaded": loaded, "targets": 0 if inputs == [0, 0] else 1, "ratio": None}

    triage = payload.get("triage")
    if not isinstance(triage, Mapping):
        return None
    if target == STEAM_CCU:
        numerator = _count(triage, "gold_loaded_records")
        skipped = _count(triage, "gold_skipped_records")
        total = None if numerator is None or skipped is None else numerator + skipped
        loaded = {"gold": numerator}
    elif target == STEAM_PRICE:
        numerator = _count(triage, "gold_records")
        total = _count(triage, "bronze_records")
        loaded = {"gold": numerator}
    else:
        numerator = _count(triage, "reviews_loaded_records")
        total = _count(triage, "reviews_gold_records")
        loaded = {"rankings": _count(triage, "ranking_gold_records"), "reviews": numerator}
    if total is None or None in loaded.values():
        return None
    return {"loaded": loaded, "targets": total, "ratio": numerator / total if total else None}


def classify_run(target: Target, run_id: str, artifact: JsonArtifact, now: dt.datetime) -> Run:
    """Classify one run from its result file alone."""

    started_at = _run_key(run_id)[0]
    in_allowance = now - started_at <= target.allowance

    def unusable(kind: str) -> Run:
        # Results are not written atomically, so a young broken file is still being written.
        return Run(run_id, IN_PROGRESS if in_allowance else kind, started_at)

    if artifact.state == "missing":
        return unusable(MISSING)
    payload = artifact.payload
    if payload is None or payload.get("run_id") != run_id:
        return unusable(UNREADABLE)

    duration_ms = _count(payload, "duration_ms")
    status = payload.get("status")
    if status == "lock_busy":
        return Run(run_id, IGNORED, started_at, duration_ms=duration_ms)
    if status == "hard_failure":
        return Run(run_id, FAILED, started_at, failure="RUN_FAILED", duration_ms=duration_ms)
    if status not in ("success", "partial_success"):
        return unusable(UNREADABLE)

    measured = _measure(target.name, payload)
    if measured is None:
        return unusable(UNREADABLE)
    if min(measured["loaded"].values()) < 1:
        return Run(
            run_id,
            FAILED,
            started_at,
            failure="ZERO_LOADED" if measured["targets"] else "NO_TARGETS",
            loaded=measured["loaded"],
            duration_ms=duration_ms,
        )
    try:
        reported_start = _parse_time(payload.get("started_at_utc"))
    except ValueError:
        return unusable(UNREADABLE)
    if reported_start > now:
        # A future baseline would keep the target inside its deadline indefinitely.
        return unusable(UNREADABLE)
    return Run(
        run_id,
        LOADED,
        reported_start,
        loaded=measured["loaded"],
        ratio=measured["ratio"],
        duration_ms=duration_ms,
    )


def read_chzzk_http_status(
    probe_dir: Path, run_id: str, result: Mapping[str, Any] | None
) -> int | None:
    """Return the provider HTTP status only when all three run IDs agree."""

    if result is None or result.get("selected_artifact_run_id") != run_id:
        return None
    summary = _read_json(probe_dir / run_id / "summary.json").payload
    if summary is None or summary.get("run_id") != run_id:
        return None
    code = _count(summary, "failure", "http_status_code")
    return code if code is not None and 100 <= code <= 599 else None


def open_run(target: Target, run_id: str, paths: Paths, now: dt.datetime) -> Run:
    """Read and classify one run."""

    artifact = _read_json(paths.runs_dir(target.name) / run_id / "result.json")
    run = classify_run(target, run_id, artifact, now)
    if target.name == CHZZK and run.failure == "RUN_FAILED":
        code = read_chzzk_http_status(paths.chzzk_probe, run_id, artifact.payload)
        return replace(run, http_status=code)
    return run


def list_run_ids(runs_dir: Path, now: dt.datetime) -> list[str] | None:
    """List run IDs started by `now`, or None when the directory cannot be read."""

    try:
        with os.scandir(runs_dir) as entries:
            names = [
                entry.name
                for entry in entries
                if (started_at := parse_run_id(entry.name)) is not None
                and started_at <= now
                and entry.is_dir()
            ]
    except OSError:
        return None
    return names


def latest_settled(runs: Sequence[Run]) -> Run | None:
    """Return the newest run with an outcome; lock-busy runs say nothing about loading."""

    return next((run for run in runs if run.kind not in (IN_PROGRESS, IGNORED)), None)


def absorb_runs(
    subject: SubjectState, run_ids: Iterable[str], opener: Callable[[str], Run]
) -> list[Run]:
    """Open new and unsettled runs, update the retained window, return newly settled runs."""

    known = {run.run_id: run for run in subject.runs}
    floor = _run_key(subject.floor) if subject.floor else None
    fresh = {
        run_id
        for run_id in run_ids
        if run_id not in known and (floor is None or _run_key(run_id) > floor)
    }
    reopen = {run.run_id for run in subject.runs if run.kind == IN_PROGRESS}
    latest = latest_settled(subject.runs)
    if latest is not None and latest.kind in (MISSING, UNREADABLE):
        # The newest outcome is required evidence and a slow run may still finish.
        reopen.add(latest.run_id)

    candidates = sorted(fresh | reopen, key=_run_key, reverse=True)
    newly_settled = []
    for run_id in candidates[:MAX_OPENED_RUNS]:
        run = opener(run_id)
        previous = known.get(run_id)
        if run.kind != IN_PROGRESS and (previous is None or previous.kind != run.kind):
            newly_settled.append(run)
        known[run_id] = run

    ordered = sorted(known.values(), key=lambda run: _run_key(run.run_id), reverse=True)
    retained, trimmed = ordered[:MAX_OPENED_RUNS], ordered[MAX_OPENED_RUNS:]
    # Existing entries win because they carry the DB comparison result.
    loaded = {run.run_id: run for run in ordered if run.kind == LOADED}
    loaded.update({run.run_id: run for run in subject.recent_loaded})
    subject.recent_loaded = sorted(
        loaded.values(), key=lambda run: _run_key(run.run_id), reverse=True
    )[:2]
    last_loaded = _run_key(subject.recent_loaded[0].run_id) if subject.recent_loaded else None

    unopened = [run_id for run_id in candidates[MAX_OPENED_RUNS:] if run_id not in known]
    if any(run.kind == LOADED for run in retained):
        subject.older_failed = 0
        subject.older_unopened = False
    else:
        subject.older_failed += sum(
            run.kind == FAILED and (last_loaded is None or _run_key(run.run_id) > last_loaded)
            for run in trimmed
        )
        subject.older_unopened |= any(
            last_loaded is None or _run_key(run_id) > last_loaded for run_id in unopened
        )
    closed = [*unopened, *(run.run_id for run in trimmed)]
    if closed:
        newest_closed = max(closed, key=_run_key)
        if floor is None or _run_key(newest_closed) > floor:
            subject.floor = newest_closed
    subject.runs = retained
    return sorted(newly_settled, key=lambda run: _run_key(run.run_id))


def consecutive_failures(subject: SubjectState) -> tuple[list[Run], int]:
    """Return retained failures newest first and the full count since the last load."""

    failures = []
    for run in subject.runs:
        if run.kind == LOADED:
            return failures, len(failures)
        if run.kind == FAILED:
            failures.append(run)
    return failures, len(failures) + subject.older_failed


# --- DB comparison ----------------------------------------------------------------------


def _jsonl_rows(path: Path) -> list[Mapping[str, Any]]:
    with path.open(encoding="utf-8") as handle:
        rows = [json.loads(line) for line in handle if line.strip()]
    if not all(isinstance(row, Mapping) for row in rows):
        raise ValueError("JSON object rows required")
    return rows


def _loaded_rows(path: Path) -> list[Mapping[str, Any]]:
    rows = _jsonl_rows(path)
    if not all(isinstance(row["skipped"], bool) for row in rows):
        raise ValueError("skipped flag required")
    return [row for row in rows if not row["skipped"]]


def _integer(value: object) -> int:
    if type(value) is not int:
        raise ValueError("integer required")
    return value


def _text(value: object) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError("text required")
    return value


def _date(value: object) -> dt.date:
    return dt.date.fromisoformat(_text(value))


def _one_per_bucket(
    table: str, rows: Iterable[tuple[object, tuple[Any, ...]]]
) -> list[Probe]:
    by_bucket: dict[object, tuple[Any, ...]] = {}
    for bucket, params in rows:
        by_bucket.setdefault(bucket, params)
    if not by_bucket:
        raise ValueError("no loaded bucket recorded")
    return [(table, params) for params in by_bucket.values()]


def _build_probes(target: str, run_id: str, run_dir: Path) -> list[Probe]:
    if target == CHZZK:
        guarded_id = f"{run_id}-guarded-write"
        guarded = _read_json(run_dir / "recurring" / guarded_id / "result.json").payload
        if guarded is None or guarded.get("run_id") != guarded_id:
            raise ValueError("guarded-write result unavailable")
        probes = []
        for role, table in (
            ("category", "fact_chzzk_category_30m"),
            ("channel", "fact_chzzk_category_channel_30m"),
        ):
            buckets = [_parse_time(guarded[role][key]) for key in ("bucket_min", "bucket_max")]
            probes += _one_per_bucket(table, ((bucket, (bucket,)) for bucket in buckets))
        return probes
    if target == STEAM_CCU:
        return _one_per_bucket(
            "fact_steam_ccu_30m",
            (
                (bucket := _parse_time(row["bucket_time"]),
                 (_integer(row["canonical_game_id"]), bucket))
                for row in _loaded_rows(run_dir / "ccu.gold-result.jsonl")
            ),
        )
    if target == STEAM_PRICE:
        return _one_per_bucket(
            "fact_steam_price_1h",
            (
                (bucket := _parse_time(row["bucket_time"]),
                 (_integer(row["canonical_game_id"]), bucket, _text(row["region"])))
                for row in _jsonl_rows(run_dir / "price.gold-result.jsonl")
            ),
        )
    return [
        *_one_per_bucket(
            "fact_steam_rank_daily",
            (
                (day := _date(row["snapshot_date"]),
                 (day, _text(row["market"]), _text(row["rank_type"]),
                  _integer(row["rank_position"])))
                for row in _jsonl_rows(run_dir / "rankings.payload-to-gold-result.jsonl")
            ),
        ),
        *_one_per_bucket(
            "fact_steam_reviews_daily",
            (
                (day := _date(row["snapshot_date"]),
                 (_integer(row["canonical_game_id"]), day))
                for row in _loaded_rows(run_dir / "reviews.gold-result.jsonl")
            ),
        ),
    ]


def read_probes(target: str, run_id: str, paths: Paths) -> list[Probe] | None:
    """Return one lookup per bucket the run recorded, or None when it cannot be read."""

    try:
        return _build_probes(target, run_id, paths.runs_dir(target) / run_id)
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return None


def rows_exist(probes: Sequence[Probe], connect: Connect) -> bool:
    """Look every probe up in a bounded read-only session."""

    with connect(
        build_pg_conninfo_from_env(),
        connect_timeout=DB_TIMEOUT_SECONDS,
        options=(
            f"-c statement_timeout={DB_TIMEOUT_SECONDS * 1000}"
            " -c default_transaction_read_only=on"
        ),
    ) as connection:
        connection.read_only = True
        with connection.cursor() as cursor:
            for table, params in probes:
                cursor.execute(ROW_EXISTS_SQL[table], params)
                if cursor.fetchone()[0] is not True:
                    return False
    return True


def compare_with_db(target: str, run: Run, paths: Paths, connect: Connect) -> str:
    """Return the DB comparison outcome for one loaded run."""

    probes = read_probes(target, run.run_id, paths)
    if probes is None:
        return BUCKET_UNAVAILABLE
    try:
        return DB_MATCHED if rows_exist(probes, connect) else DB_MISMATCH
    except Exception as exc:
        LOGGER.warning("DB comparison incomplete: target=%s error=%s", target, type(exc).__name__)
        return DB_UNAVAILABLE


# --- HOST_IDLE estimate -----------------------------------------------------------------


def update_host_idle(
    state: State, run_starts: Iterable[dt.datetime], now: dt.datetime
) -> list[Interval]:
    """Record activity and return estimated idle intervals, oldest first."""

    horizon = now - ACTIVITY_LOOKBACK
    previous = [point for point in state.activity if point <= now]
    lower = previous[0] if previous else horizon
    points = sorted({now, *previous, *(at for at in run_starts if lower <= at <= now)})
    gaps = [(start, end) for start, end in pairwise(points) if end - start > HOST_IDLE_GAP]

    # Runs can appear late, so only gaps before the newest point past the horizon are final.
    anchor = max((point for point in points if point <= horizon), default=None)
    if anchor is None:
        state.activity = points
        return [*state.closed_idle, *gaps]
    state.activity = [point for point in points if point >= anchor]
    closed = [*state.closed_idle, *(gap for gap in gaps if gap[1] <= anchor)]
    state.closed_idle = closed[-MAX_CLOSED_IDLE:]
    return [*state.closed_idle, *(gap for gap in gaps if gap[1] > anchor)]


def idle_overlap(idle: Iterable[Interval], start: dt.datetime, end: dt.datetime) -> dt.timedelta:
    """Return how much of [start, end] is estimated idle."""

    return sum(
        (max(min(b, end) - max(a, start), dt.timedelta()) for a, b in idle), dt.timedelta()
    )


# --- Judgement --------------------------------------------------------------------------


def evidence_gap(subject: SubjectState, directory_ok: bool) -> str | None:
    """Return why required evidence could not be read in this check, if it could not."""

    latest = latest_settled(subject.runs)
    if not directory_ok or (latest is not None and latest.kind == UNREADABLE):
        return FILE_UNREADABLE
    if subject.recent_loaded and subject.recent_loaded[0].db not in (DB_MATCHED, DB_MISMATCH):
        return subject.recent_loaded[0].db or DB_UNAVAILABLE
    return None


def _abnormal_from_run(run: Run) -> Judgement:
    return Judgement(ABNORMAL, run.failure, run.http_status)


def _late_judgement(target: Target, subject: SubjectState, marker_missing: bool) -> Judgement:
    """Explain a missed deadline using the contract's reason precedence."""

    if marker_missing:
        return Judgement(ABNORMAL, "MARKER_MISSING")
    failures, _ = consecutive_failures(subject)
    newest = failures[:FAILURE_LIMIT]
    if (
        target.name == CHZZK
        and len(newest) == FAILURE_LIMIT
        and all(run.http_status in (401, 403) for run in newest)
    ):
        return Judgement(ABNORMAL, "AUTH", newest[0].http_status)
    latest = latest_settled(subject.runs)
    if latest is not None and latest.kind == UNREADABLE and failures:
        latest = failures[0]
    if latest is not None and latest.kind == FAILED:
        return _abnormal_from_run(latest)
    if latest is not None and latest.kind == MISSING:
        return Judgement(ABNORMAL, "RESULT_MISSING")
    return Judgement(ABNORMAL, "NO_RECENT_RUN")


def _held(subject: SubjectState) -> Judgement:
    return Judgement(ABNORMAL, subject.reason, subject.http_status)


def judge_interval(
    target: Target,
    subject: SubjectState,
    *,
    directory_ok: bool,
    marker_missing: bool,
    idle: Sequence[Interval],
    now: dt.datetime,
) -> Judgement:
    """Judge a target that must load within an elapsed deadline."""

    assert target.deadline is not None
    gap = evidence_gap(subject, directory_ok)
    last = subject.recent_loaded[0] if subject.recent_loaded else None
    late = active_late = True
    if last is not None:
        elapsed = now - last.started_at
        late = elapsed > target.deadline
        active_late = elapsed - idle_overlap(idle, last.started_at, now) > target.deadline

    # Confirmed problems come first so neither an idle estimate nor a gap can hide them.
    if late and consecutive_failures(subject)[1] >= FAILURE_LIMIT:
        return _late_judgement(target, subject, marker_missing)
    if (
        target.min_ratio is not None
        and len(subject.recent_loaded) == 2
        and all(
            run.ratio is not None and run.ratio < target.min_ratio
            for run in subject.recent_loaded
        )
    ):
        return Judgement(ABNORMAL, "LOW_RATIO")
    if last is not None and last.db == DB_MISMATCH:
        return Judgement(ABNORMAL, DB_MISMATCH)

    if gap is None and not late:
        return Judgement(NORMAL)
    unloaded = late and active_late and gap != FILE_UNREADABLE
    if subject.settled == ABNORMAL:
        return _late_judgement(target, subject, marker_missing) if unloaded else _held(subject)
    if unloaded:
        return _late_judgement(target, subject, marker_missing)
    if late and gap != FILE_UNREADABLE:
        return Judgement(PENDING)
    return Judgement(UNKNOWN, gap)


def judge_daily(
    target: Target,
    subject: SubjectState,
    *,
    directory_ok: bool,
    marker_missing: bool,
    idle: Sequence[Interval],
    now: dt.datetime,
    daily_start: dt.time,
) -> Judgement:
    """Judge the daily target for one KST date, holding an unresolved abnormal verdict."""

    judged = _judge_daily_date(
        target,
        subject,
        directory_ok=directory_ok,
        marker_missing=marker_missing,
        idle=idle,
        now=now,
        daily_start=daily_start,
    )
    if judged.verdict not in SETTLED and subject.settled == ABNORMAL:
        return replace(_held(subject), estimated_missing=judged.estimated_missing)
    return judged


def _judge_daily_date(
    target: Target,
    subject: SubjectState,
    *,
    directory_ok: bool,
    marker_missing: bool,
    idle: Sequence[Interval],
    now: dt.datetime,
    daily_start: dt.time,
) -> Judgement:
    def runs_on(day: dt.date) -> dict[str, Run]:
        newest: dict[str, Run] = {}
        for run in subject.runs:
            if _run_key(run.run_id)[0].astimezone(KST).date() == day:
                newest.setdefault(run.kind, run)
        return newest

    now_kst = now.astimezone(KST)
    day = now_kst.date()
    runs = runs_on(day)
    if now_kst.time() < DAILY_DUE and LOADED not in runs:
        day -= dt.timedelta(days=1)
        runs = runs_on(day)

    if LOADED in runs:
        # The judged date never precedes a newer load, so this is recent_loaded[0].
        loaded = subject.recent_loaded[0]
        if loaded.ratio is not None and loaded.ratio < (target.min_ratio or 0):
            return Judgement(ABNORMAL, "LOW_RATIO")
        if loaded.db == DB_MISMATCH:
            return Judgement(ABNORMAL, DB_MISMATCH)
        # A broken newer result or unreadable directory must not read as normal either.
        gap = evidence_gap(subject, directory_ok)
        return Judgement(NORMAL) if gap is None else Judgement(UNKNOWN, gap)
    if FAILED in runs:
        return _abnormal_from_run(runs[FAILED])
    if UNREADABLE in runs or not directory_ok:
        return Judgement(UNKNOWN, FILE_UNREADABLE)
    if IN_PROGRESS in runs:
        return Judgement(PENDING)
    if MISSING in runs:
        started_at = runs[MISSING].started_at
        explained = any(
            started_at <= start <= started_at + target.allowance for start, _ in idle
        )
        reason = "RESULT_MISSING"
    else:
        scheduled = dt.datetime.combine(day, daily_start, KST)
        explained = any(start <= scheduled <= end for start, end in idle)
        reason = "NO_RECENT_RUN"
    if explained:
        return Judgement(PENDING, estimated_missing=day)
    return Judgement(ABNORMAL, "MARKER_MISSING" if marker_missing else reason)


def judge_observation(
    subject: SubjectState, gaps: Mapping[str, str | None], counts: Mapping[str, int]
) -> Judgement:
    """Judge whether the checker itself can read what it needs."""

    if not any(counts.values()):
        return Judgement(NORMAL)
    reasons = [gaps[name] for name, count in counts.items() if count >= UNREAD_LIMIT]
    order = list(REASON_LABELS)
    if reasons:
        return Judgement(ABNORMAL, min((r for r in reasons if r), key=order.index))
    if subject.settled == ABNORMAL:
        return _held(subject)
    return Judgement(UNKNOWN, min((r for r in gaps.values() if r), key=order.index))


# --- One check --------------------------------------------------------------------------


@dataclass(slots=True)
class CheckResult:
    """Everything one check decided, before anything is persisted or sent."""

    latest: dict[str, Any]
    history: list[dict[str, Any]]
    transitions: list[dict[str, Any]]


def _marker_missing(path: Path) -> bool:
    try:
        path.stat()
    except (FileNotFoundError, NotADirectoryError):
        return True
    except OSError:
        return False
    return False


def needs_alert(subject: SubjectState) -> bool:
    """Return whether the current verdict still has to be delivered."""

    if subject.verdict not in SETTLED or subject.verdict == subject.notified:
        return False
    return not (subject.verdict == NORMAL and subject.notified is None)


def _apply(name: str, subject: SubjectState, judged: Judgement, now: dt.datetime) -> dict | None:
    """Store a judgement and return a transition line when the verdict or reason changed."""

    before = {"verdict": subject.verdict, "reason": subject.reason}
    unnotified = subject.settled == ABNORMAL and subject.notified != ABNORMAL
    subject.verdict = judged.verdict
    subject.reason = judged.reason
    subject.http_status = judged.http_status
    if judged.verdict in SETTLED:
        subject.settled = judged.verdict
    if judged.verdict == NORMAL and subject.notified is None:
        subject.notified = NORMAL
    after = {"verdict": judged.verdict, "reason": judged.reason}
    if before == after:
        return None
    line = {"at": _iso(now), "target": name, "from": before, "to": after}
    if judged.http_status is not None:
        line["http_status"] = judged.http_status
    if judged.verdict == NORMAL and unnotified:
        line["unnotified_outage"] = True
    return line


def _seconds(value: dt.timedelta) -> int:
    return int(value.total_seconds())


def _target_view(
    subject: SubjectState, judged: Judgement, idle: Sequence[Interval], now: dt.datetime
) -> dict[str, Any]:
    last = subject.recent_loaded[0] if subject.recent_loaded else None
    return {
        "verdict": subject.verdict,
        "reason": subject.reason,
        "http_status": subject.http_status,
        "notify_pending": needs_alert(subject),
        "consecutive_failures": consecutive_failures(subject)[1],
        "consecutive_failures_is_minimum": subject.older_unopened,
        "last_loaded_at": _iso(last.started_at) if last else None,
        "elapsed_seconds": _seconds(now - last.started_at) if last else None,
        "loaded": last.loaded if last else None,
        "ratio": last.ratio if last else None,
        "host_idle_seconds": _seconds(idle_overlap(idle, last.started_at, now)) if last else 0,
        "estimated_missing_date": (
            judged.estimated_missing.isoformat() if judged.estimated_missing else None
        ),
    }


def run_check(
    state: State, paths: Paths, daily_start: dt.time, connect: Connect, now: dt.datetime
) -> CheckResult:
    """Read new evidence, judge every subject at `now`, and update `state` in memory."""

    history: list[dict[str, Any]] = []
    listings = {target.name: list_run_ids(paths.runs_dir(target.name), now) for target in TARGETS}
    for target in TARGETS:
        subject = state.subjects[target.name]
        run_ids = listings[target.name]
        if run_ids is not None:
            settled = absorb_runs(
                subject, run_ids, lambda run_id, target=target: open_run(target, run_id, paths, now)
            )
            history += [
                {
                    "type": "run",
                    "at": _iso(now),
                    "target": target.name,
                    "run_id": run.run_id,
                    "class": run.kind,
                    "loaded": run.loaded,
                    "duration_ms": run.duration_ms,
                }
                for run in settled
            ]
        if subject.recent_loaded and subject.recent_loaded[0].db != DB_MATCHED:
            newest = subject.recent_loaded[0]
            outcome = compare_with_db(target.name, newest, paths, connect)
            subject.recent_loaded[0] = replace(newest, db=outcome)

    starts = [_run_key(run_id)[0] for run_ids in listings.values() for run_id in run_ids or ()]
    idle = update_host_idle(state, starts, now)
    marker_missing = _marker_missing(paths.authority_marker)

    judgements: dict[str, Judgement] = {}
    gaps: dict[str, str | None] = {}
    for target in TARGETS:
        subject = state.subjects[target.name]
        directory_ok = listings[target.name] is not None
        gaps[target.name] = evidence_gap(subject, directory_ok)
        subject.unread_count = subject.unread_count + 1 if gaps[target.name] else 0
        judge = (
            judge_interval
            if target.deadline is not None
            else partial(judge_daily, daily_start=daily_start)
        )
        judgements[target.name] = judge(
            target,
            subject,
            directory_ok=directory_ok,
            marker_missing=marker_missing,
            idle=idle,
            now=now,
        )
    counts = {name: state.subjects[name].unread_count for name in gaps}
    judgements[OBSERVATION] = judge_observation(state.subjects[OBSERVATION], gaps, counts)

    transitions = []
    views: dict[str, Any] = {}
    for name, judged in judgements.items():
        subject = state.subjects[name]
        if (line := _apply(name, subject, judged, now)) is not None:
            transitions.append(line)
        if name == OBSERVATION:
            views[name] = {
                "verdict": subject.verdict,
                "reason": subject.reason,
                "notify_pending": needs_alert(subject),
                "affected": [target for target, count in counts.items() if count],
            }
        else:
            views[name] = _target_view(subject, judged, idle, now)
    history.append(
        {
            "type": "check",
            "at": _iso(now),
            "targets": {
                name: {
                    key: view[key]
                    for key in ("verdict", "reason", "elapsed_seconds", "estimated_missing_date")
                    if view.get(key) is not None
                }
                for name, view in views.items()
            },
        }
    )
    return CheckResult({"observed_at": _iso(now), "targets": views}, history, transitions)


# --- Private storage --------------------------------------------------------------------


def encode_state(state: State) -> dict[str, Any]:
    """Return the JSON form of `state`."""

    subjects = {}
    for name, subject in state.subjects.items():
        encoded = asdict(subject)
        for key in ("runs", "recent_loaded"):
            encoded[key] = [{**run, "started_at": _iso(run["started_at"])} for run in encoded[key]]
        subjects[name] = encoded
    return {
        "version": STATE_VERSION,
        "subjects": subjects,
        "activity": [_iso(point) for point in state.activity],
        "closed_idle": [[_iso(start), _iso(end)] for start, end in state.closed_idle],
    }


def _decode_run(payload: Mapping[str, Any]) -> Run:
    run = Run(**{**payload, "started_at": _parse_time(payload["started_at"])})
    _run_key(run.run_id)
    if run.kind not in RUN_KINDS or not isinstance(run.loaded, dict):
        raise ValueError("invalid run")
    if run.ratio is not None and not isinstance(run.ratio, int | float):
        raise ValueError("invalid ratio")
    return run


def decode_state(payload: Mapping[str, Any]) -> State:
    """Rebuild state, raising on any shape this version did not write."""

    if payload["version"] != STATE_VERSION or set(payload["subjects"]) != set(SUBJECTS):
        raise ValueError("unsupported state")
    subjects = {}
    for name in SUBJECTS:
        raw = payload["subjects"][name]
        subject = SubjectState(
            **{
                **raw,
                "runs": [_decode_run(run) for run in raw["runs"]],
                "recent_loaded": [_decode_run(run) for run in raw["recent_loaded"]],
            }
        )
        if (
            subject.verdict not in {None, *VERDICT_LABELS}
            or not {subject.settled, subject.notified} <= {None, *SETTLED}
            or subject.reason not in {None, *REASON_LABELS}
        ):
            raise ValueError("invalid verdict")
        if subject.floor is not None:
            _run_key(subject.floor)
        _integer(subject.unread_count)
        _integer(subject.older_failed)
        subjects[name] = subject
    return State(
        subjects=subjects,
        activity=sorted(_parse_time(point) for point in payload["activity"]),
        closed_idle=[(_parse_time(a), _parse_time(b)) for a, b in payload["closed_idle"]],
    )


def load_state(state_dir: Path) -> tuple[State, str | None]:
    """Load state, or start over and say why ("missing" or "corrupt")."""

    artifact = _read_json(state_dir / STATE_FILE)
    if artifact.state == "missing":
        return State(), "missing"
    try:
        if artifact.payload is None:
            raise ValueError("state is not a JSON object")
        return decode_state(artifact.payload), None
    except (KeyError, TypeError, ValueError, AttributeError):
        return State(), "corrupt"


def _dump(payload: Mapping[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n"


def _write_private(path: Path, text: str) -> None:
    temporary = path.with_name(f".{path.name}.tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        os.fchmod(handle.fileno(), 0o600)
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def _append_private(path: Path, text: str) -> None:
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(descriptor, "a", encoding="utf-8") as handle:
        os.fchmod(handle.fileno(), 0o600)
        handle.write(text)


def _prune_history(state_dir: Path, today: dt.date) -> None:
    oldest = (today - dt.timedelta(days=HISTORY_DAYS - 1)).strftime("%Y%m%d")
    for path in state_dir.iterdir():
        matched = HISTORY_NAME_RE.fullmatch(path.name)
        if matched and matched[1] < oldest:
            path.unlink()


def save_snapshot(state_dir: Path, state: State, latest: Mapping[str, Any]) -> None:
    """Replace the state and the latest result."""

    _write_private(state_dir / STATE_FILE, _dump(encode_state(state)))
    _write_private(state_dir / LATEST_FILE, _dump(latest))


def save_check(state_dir: Path, state: State, result: CheckResult, now: dt.datetime) -> None:
    """Persist one check; history goes first so an interruption repeats rather than loses it."""

    today = now.astimezone(KST).date()
    _append_private(
        state_dir / f"history-{today:%Y%m%d}.jsonl", "".join(map(_dump, result.history))
    )
    _prune_history(state_dir, today)
    if result.transitions:
        path = state_dir / TRANSITIONS_FILE
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
        except FileNotFoundError:
            lines = []
        lines += map(_dump, result.transitions)
        _write_private(path, "".join(lines[-MAX_TRANSITIONS:]))
    save_snapshot(state_dir, state, result.latest)


# --- Delivery ---------------------------------------------------------------------------


def _format_time(value: str | None) -> str:
    if value is None:
        return "마지막 적재 확인 안 됨"
    return f"마지막 적재 성공 {_parse_time(value).astimezone(KST):%Y-%m-%d %H:%M} KST"


def _format_reason(view: Mapping[str, Any]) -> str:
    if view.get("reason") is None:
        return ""
    code = view.get("http_status")
    return REASON_LABELS[view["reason"]] + (f"({code})" if code is not None else "")


def _format_failures(view: Mapping[str, Any]) -> str:
    count = view.get("consecutive_failures")
    if not count:
        return ""
    return f"연속 실패 {count}회" + (
        " 이상" if view.get("consecutive_failures_is_minimum") else ""
    )


def build_alert(views: Mapping[str, Mapping[str, Any]]) -> tuple[str, str] | None:
    """Return one title and message covering every undelivered change."""

    changed = {name: view for name, view in views.items() if view["notify_pending"]}
    if not changed:
        return None
    lines = []
    for name, view in changed.items():
        parts = [_format_reason(view)]
        if name == OBSERVATION:
            parts.append(", ".join(view["affected"]))
        else:
            parts += [_format_failures(view), _format_time(view["last_loaded_at"])]
        detail = " · ".join(part for part in parts if part)
        verdict = "복구" if view["verdict"] == NORMAL else VERDICT_LABELS[view["verdict"]]
        lines.append(f"{name} {verdict}" + (f": {detail}" if detail else ""))
    verdicts = {view["verdict"] for view in changed.values()}
    kind = {(ABNORMAL,): "이상", (NORMAL,): "복구"}.get(tuple(verdicts), "이상/복구")
    return f"PMTS 수집 {kind}: {', '.join(changed)}", "\n".join(lines)


def _deliver(
    label: str,
    request: Callable[[], httpx.Response],
    *,
    attempts: int,
    retryable: Callable[[int], bool],
    sleep: Callable[[float], None],
) -> bool:
    for attempt in range(attempts):
        if attempt:
            sleep(float(attempt))
        try:
            code = request().status_code
        except httpx.TransportError as exc:
            LOGGER.warning("%s delivery failed: error=%s", label, type(exc).__name__)
            continue
        except Exception as exc:
            LOGGER.warning("%s delivery failed: error=%s", label, type(exc).__name__)
            return False
        if 200 <= code < 300:
            return True
        LOGGER.warning("%s delivery failed: http_status=%s", label, code)
        if not retryable(code):
            return False
    return False


def send_alert(
    client: httpx.Client,
    base_url: str,
    topic: str,
    alert: tuple[str, str],
    sleep: Callable[[float], None],
) -> bool:
    """Publish one ntfy message; JSON publishing is what allows a Korean title."""

    title, message = alert
    body = {"topic": topic, "title": title, "message": message}
    return _deliver(
        "ntfy",
        lambda: client.post(base_url, json=body, timeout=HTTP_TIMEOUT_SECONDS),
        attempts=ALERT_ATTEMPTS,
        retryable=lambda code: code == 429 or code >= 500,
        sleep=sleep,
    )


def send_heartbeat(client: httpx.Client, url: str, sleep: Callable[[float], None]) -> bool:
    """Report that a check finished, whatever it found."""

    return _deliver(
        "heartbeat",
        lambda: client.get(url, timeout=HTTP_TIMEOUT_SECONDS),
        attempts=HEARTBEAT_ATTEMPTS,
        retryable=lambda code: True,
        sleep=sleep,
    )


# --- Presentation -----------------------------------------------------------------------


def _format_duration(seconds: float) -> str:
    minutes = max(int(seconds // 60), 0)
    hours, minutes = divmod(minutes, 60)
    days, hours = divmod(hours, 24)
    parts = ((days, "일"), (hours, "시간"), (minutes, "분"))
    return " ".join(f"{value}{unit}" for value, unit in parts if value) or "1분 미만"


def render(latest: Mapping[str, Any], now: dt.datetime) -> str:
    """Render the latest result, never presenting an outdated one as normal."""

    observed_at = _parse_time(latest["observed_at"])
    age = now - observed_at
    # A result from the future means a clock moved, so its age cannot be trusted either.
    stale = age > STALE_AFTER or age < -_minutes(5)
    lines = [f"관측 시각: {observed_at.astimezone(KST):%Y-%m-%d %H:%M:%S} KST"]
    if stale:
        lines.insert(0, f"오래된 결과: {_format_duration(age.total_seconds())} 전 관측")
    if latest.get("state_reset"):
        lines.append("상태 파일 없음 또는 손상: 첫 실행처럼 복원함")
    for name in SUBJECTS:
        view = latest["targets"][name]
        verdict = view["verdict"]
        label = VERDICT_LABELS[verdict]
        if stale:
            label = f"{VERDICT_LABELS[UNKNOWN] if verdict == NORMAL else label}(오래된 결과)"
        lines += ["", f"[{name}] {label}"]
        if reason := _format_reason(view):
            lines.append(f"  이유: {reason}")
        if failures := _format_failures(view):
            lines.append(f"  {failures}")
        if view["notify_pending"]:
            lines.append("  미전송 알림 있음")
        if name == OBSERVATION:
            if view["affected"]:
                lines.append(f"  읽지 못한 대상: {', '.join(view['affected'])}")
            continue
        lines.append(f"  {_format_time(view['last_loaded_at'])}")
        if view["last_loaded_at"] is not None:
            elapsed = now - _parse_time(view["last_loaded_at"])
            lines.append(f"  실제 경과: {_format_duration(elapsed.total_seconds())}")
            counts = ", ".join(f"{key} {value}" for key, value in view["loaded"].items())
            if view["ratio"] is not None:
                # Round down so a ratio below its threshold never displays as reaching it.
                counts += f" ({math.floor(view['ratio'] * 1000) / 10:.1f}%)"
            lines.append(f"  최근 적재: {counts}")
        if view["host_idle_seconds"]:
            lines.append(
                f"  활동 공백 추정(HOST_IDLE): {_format_duration(view['host_idle_seconds'])}"
            )
        if view["estimated_missing_date"]:
            lines.append(f"  활동 공백에 따른 추정 결측: {view['estimated_missing_date']}")
    return "\n".join(lines)


# --- Commands ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Delivery:
    """Notification settings, which are all treated as secrets."""

    ntfy_base_url: str
    ntfy_topic: str = field(repr=False)
    heartbeat_url: str = field(repr=False)


def _valid_url(value: str) -> bool:
    try:
        url = httpx.URL(value)
    except (httpx.InvalidURL, TypeError):
        return False
    return url.scheme in ("http", "https") and bool(url.host)


def _require_environment(names: Iterable[str]) -> None:
    missing = [name for name in names if not os.environ.get(name)]
    if missing:
        raise ConfigError(f"환경 변수 없음: {', '.join(missing)}")


def read_delivery(ntfy_base_url: str) -> Delivery:
    """Validate notification settings without echoing their values."""

    names = ("PMTS_MONITOR_NTFY_TOPIC", "PMTS_MONITOR_HEARTBEAT_URL")
    _require_environment(names)
    topic, heartbeat_url = (os.environ[name] for name in names)
    if NTFY_TOPIC_RE.fullmatch(topic) is None:
        raise ConfigError(f"형식 오류: {names[0]}")
    if not _valid_url(heartbeat_url):
        raise ConfigError(f"형식 오류: {names[1]}")
    if not _valid_url(ntfy_base_url):
        raise ConfigError("형식 오류: --ntfy-base-url")
    return Delivery(ntfy_base_url, topic, heartbeat_url)


def _evaluate(
    paths: Paths, daily_start: dt.time, state_dir: Path, connect: Connect, now: dt.datetime
) -> tuple[State, CheckResult]:
    state, reset = load_state(state_dir)
    result = run_check(state, paths, daily_start, connect, now)
    if reset is not None:
        result.latest["state_reset"] = reset
        result.transitions.insert(0, {"at": _iso(now), "event": "state_reset", "cause": reset})
    return state, result


def check(
    paths: Paths,
    daily_start: dt.time,
    state_dir: Path,
    delivery: Delivery,
    *,
    client: httpx.Client,
    connect: Connect = psycopg.connect,
    now: dt.datetime,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Run one locked check: judge, persist, alert, then send the heartbeat."""

    try:
        state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(state_dir, 0o700)
        lock = os.open(state_dir / LOCK_FILE, os.O_RDWR | os.O_CREAT, 0o600)
    except OSError as exc:
        print(f"상태 저장 실패: {type(exc).__name__}", file=sys.stderr)
        return EXIT_NOT_SAVED
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("다른 점검이 실행 중", file=sys.stderr)
            return EXIT_LOCK_BUSY

        state, result = _evaluate(paths, daily_start, state_dir, connect, now)
        alert_status = "없음"
        try:
            save_check(state_dir, state, result, now)
            views = result.latest["targets"]
            if (alert := build_alert(views)) is not None:
                alert_status = "실패"
                if send_alert(client, delivery.ntfy_base_url, delivery.ntfy_topic, alert, sleep):
                    alert_status = "전송됨"
                    for name, view in views.items():
                        if view["notify_pending"]:
                            state.subjects[name].notified = view["verdict"]
                            view["notify_pending"] = False
                    save_snapshot(state_dir, state, result.latest)
        except OSError as exc:
            print(f"상태 저장 실패: {type(exc).__name__}", file=sys.stderr)
            return EXIT_NOT_SAVED
        heartbeat_sent = send_heartbeat(client, delivery.heartbeat_url, sleep)
        print(render(result.latest, now))
        print(f"\n알림: {alert_status}\nheartbeat: {'전송됨' if heartbeat_sent else '실패'}")
        return EXIT_OK
    finally:
        os.close(lock)


def show_status(state_dir: Path, now: dt.datetime) -> int:
    """Print the latest stored result without touching anything else."""

    artifact = _read_json(state_dir / LATEST_FILE)
    if artifact.payload is None:
        print("점검 결과 없음" if artifact.state == "missing" else "점검 결과를 읽을 수 없음")
        return EXIT_NOT_SAVED
    try:
        text = render(artifact.payload, now)
    except (KeyError, TypeError, ValueError, AttributeError):
        print("점검 결과를 읽을 수 없음")
        return EXIT_NOT_SAVED
    print(text)
    return EXIT_OK


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        # argparse messages can echo argument values such as private paths.
        self.print_usage(sys.stderr)
        self.exit(EXIT_CONFIG, "설정 오류: 명령 인자를 확인한다\n")


def parse_daily_start(value: str) -> dt.time:
    """Parse a KST HH:MM start whose in-progress allowance ends by the daily due time."""

    matched = DAILY_START_RE.fullmatch(value)
    if matched is None:
        raise ValueError("HH:MM required")
    hour, minute = int(matched[1]), int(matched[2])
    # Durations do not wrap at midnight, so a late-night start cannot pass as an early one.
    allowed_until = dt.timedelta(hours=hour, minutes=minute) + DAILY_ALLOWANCE
    if allowed_until > dt.timedelta(hours=DAILY_DUE.hour, minutes=DAILY_DUE.minute):
        raise ValueError("start is too late for the daily due time")
    return dt.time(hour, minute)


def build_parser() -> argparse.ArgumentParser:
    """Build the `check` / `status` parser. No production value has a default."""

    parser = _Parser(prog="python -m observability.collection_monitor", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    check_parser = commands.add_parser("check", help="run one check and exit")
    for option, description in (
        ("--steam-jobs-dir", "Steam cadence job run root"),
        ("--chzzk-orchestration-dir", "Chzzk orchestration run root"),
        ("--chzzk-probe-dir", "Chzzk probe run root"),
        ("--authority-marker", "file whose presence allows collection to run"),
    ):
        check_parser.add_argument(option, type=Path, required=True, help=description)
    check_parser.add_argument(
        "--daily-start",
        type=parse_daily_start,
        required=True,
        metavar="HH:MM",
        help="KST start time of the daily collection, 03:45 at the latest",
    )
    check_parser.add_argument("--ntfy-base-url", default=DEFAULT_NTFY_BASE_URL)
    check_parser.add_argument(
        "--dry-run", action="store_true", help="read and judge only; store and send nothing"
    )
    status_parser = commands.add_parser("status", help="show the latest stored result")
    for command in (check_parser, status_parser):
        command.add_argument("--state-dir", type=Path, required=True, help="private state")
    return parser


def run_cli(
    argv: Sequence[str] | None = None,
    *,
    now: dt.datetime | None = None,
    connect: Connect = psycopg.connect,
    transport: httpx.BaseTransport | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Run the CLI; every collaborator that leaves the process can be injected."""

    args = build_parser().parse_args(argv)
    # httpx logs full request URLs at INFO and the heartbeat URL is a secret.
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)
    # psycopg warnings can include the connection's host and user.
    logging.getLogger("psycopg").setLevel(logging.CRITICAL)
    now = now or dt.datetime.now(dt.UTC)
    try:
        if args.command == "status":
            return show_status(args.state_dir, now)
        paths = Paths(
            steam_jobs=args.steam_jobs_dir,
            chzzk_orchestration=args.chzzk_orchestration_dir,
            chzzk_probe=args.chzzk_probe_dir,
            authority_marker=args.authority_marker,
        )
        _require_environment(
            ("POSTGRES_HOST", "POSTGRES_DB", "POSTGRES_USER", "POSTGRES_PASSWORD")
        )
        if args.dry_run:
            _, result = _evaluate(paths, args.daily_start, args.state_dir, connect, now)
            print(render(result.latest, now))
            print("\ndry-run: 저장과 전송 없음")
            return EXIT_OK
        delivery = read_delivery(args.ntfy_base_url)
        with httpx.Client(transport=transport) as client:
            return check(
                paths,
                args.daily_start,
                args.state_dir,
                delivery,
                client=client,
                connect=connect,
                now=now,
                sleep=sleep,
            )
    except ConfigError as exc:
        print(f"설정 오류: {exc}", file=sys.stderr)
        return EXIT_CONFIG
    except Exception as exc:
        # Tracebacks and messages can carry paths, URLs, or credentials.
        print(f"점검 실패: {type(exc).__name__}", file=sys.stderr)
        return EXIT_NOT_SAVED


def main() -> None:
    """CLI entrypoint."""

    raise SystemExit(run_cli())


if __name__ == "__main__":
    main()
