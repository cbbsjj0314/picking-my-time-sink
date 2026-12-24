from __future__ import annotations

import datetime as dt
import fcntl
import json
import logging
import os
import stat
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import psycopg
import pytest

from observability import collection_monitor as monitor
from observability.collection_monitor import (
    ABNORMAL,
    CHZZK,
    NORMAL,
    OBSERVATION,
    PENDING,
    STEAM_CCU,
    STEAM_DAILY,
    STEAM_PRICE,
    UNKNOWN,
)

KST = dt.timezone(dt.timedelta(hours=9))
SECRET_TOPIC = "SECRET-TOPIC-MARK"
SECRET_HEARTBEAT = "https://heartbeat.invalid/SECRET-HEARTBEAT-MARK"
SECRET_PASSWORD = "SECRET-PASSWORD-MARK"
SECRET_ERROR = "SECRET-ERROR-MARK"
SECRET_PATH = "SECRET-PATH-MARK"
MINUTE = dt.timedelta(minutes=1)
# Arbitrary synthetic value, like every date and time below.
DAILY_START = dt.time(2, 0)


def kst(day: int, hour: int, minute: int = 0) -> dt.datetime:
    return dt.datetime(2001, 5, day, hour, minute, tzinfo=KST)


def run_id_for(at: dt.datetime) -> str:
    return at.astimezone(dt.UTC).strftime("%Y%m%dT%H%M%S%fZ")


def iso(at: dt.datetime) -> str:
    return at.astimezone(dt.UTC).isoformat().replace("+00:00", "Z")


def write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


class FakeDb:
    """Records every lookup; `down` fails the connection, `absent` tables have no rows."""

    def __init__(self) -> None:
        self.down = False
        self.absent: set[str] = set()
        self.queries: list[tuple[str, tuple[Any, ...]]] = []
        self.connect_options: list[dict[str, Any]] = []
        self.sessions: list[FakeSession] = []

    def connect(self, conninfo: str, **options: Any) -> FakeSession:
        self.connect_options.append(options)
        if self.down:
            raise psycopg.OperationalError(f"{SECRET_ERROR} {conninfo}")
        session = FakeSession(self)
        self.sessions.append(session)
        return session


class FakeSession:
    def __init__(self, db: FakeDb) -> None:
        self.db = db
        self.read_only: bool | None = None
        self.row: tuple[bool] | None = None

    def __enter__(self) -> FakeSession:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def cursor(self) -> FakeSession:
        return self

    def execute(self, sql: str, params: tuple[Any, ...]) -> None:
        assert self.read_only is True
        table = next(name for name, text in monitor.ROW_EXISTS_SQL.items() if text == sql)
        self.db.queries.append((table, params))
        self.row = (table not in self.db.absent,)

    def fetchone(self) -> tuple[bool] | None:
        return self.row


class World:
    """Synthetic evidence plus the real CLI with fake DB and HTTP."""

    def __init__(self, root: Path, capsys: pytest.CaptureFixture[str]) -> None:
        self.root = root / SECRET_PATH
        self.state_dir = root / "state"
        self.capsys = capsys
        self.db = FakeDb()
        self.alerts: list[dict[str, str]] = []
        self.heartbeats = 0
        self.requests: list[httpx.Request] = []
        self.ntfy: Callable[[], httpx.Response] = lambda: httpx.Response(200)
        self.heartbeat: Callable[[], httpx.Response] = lambda: httpx.Response(200)
        self.output = ""
        self.daily_start: str | None = f"{DAILY_START:%H:%M}"
        for name in ("jobs/ccu-30m", "jobs/price-1h", "jobs/daily", "orchestration", "probe"):
            (self.root / name).mkdir(parents=True)
        self.marker = self.root / "authority"
        self.marker.touch()

    # Evidence -------------------------------------------------------------------------

    def _steam(
        self,
        cadence: str,
        at: dt.datetime,
        status: str,
        triage: dict[str, Any],
        overrides: dict[str, Any] | None = None,
    ) -> Path:
        run_id = run_id_for(at)
        run_dir = self.root / "jobs" / cadence / run_id
        write_json(
            run_dir / "result.json",
            {
                "run_id": run_id,
                "status": status,
                "started_at_utc": iso(at),
                "duration_ms": 60_000,
                "error_message": SECRET_ERROR,
                "triage": triage,
                **(overrides or {}),
            },
        )
        return run_dir

    def ccu(
        self,
        at: dt.datetime,
        *,
        loaded: int = 98,
        skipped: int = 2,
        status: str = "partial_success",
        **overrides: Any,
    ) -> Path:
        run_dir = self._steam(
            "ccu-30m",
            at,
            status,
            {"gold_loaded_records": loaded, "gold_skipped_records": skipped},
            overrides,
        )
        bucket = at.replace(minute=at.minute // 30 * 30)
        rows = [
            {"canonical_game_id": 1, "bucket_time": bucket.isoformat(), "skipped": True},
            {"canonical_game_id": 2, "bucket_time": bucket.isoformat(), "skipped": False},
            {"canonical_game_id": 3, "bucket_time": bucket.isoformat(), "skipped": False},
        ]
        write_jsonl(run_dir / "ccu.gold-result.jsonl", rows)
        return run_dir

    def price(self, at: dt.datetime, *, gold: int = 91, status: str = "success") -> Path:
        run_dir = self._steam(
            "price-1h", at, status, {"gold_records": gold, "bronze_records": 100}
        )
        bucket = at.replace(minute=0).isoformat()
        write_jsonl(
            run_dir / "price.gold-result.jsonl",
            [{"canonical_game_id": 7, "bucket_time": bucket, "region": "KR"}],
        )
        return run_dir

    def daily(
        self,
        at: dt.datetime,
        *,
        rankings: int = 400,
        reviews: int = 98,
        targets: int = 100,
        status: str = "partial_success",
    ) -> Path:
        run_dir = self._steam(
            "daily",
            at,
            status,
            {
                "ranking_gold_records": rankings,
                "reviews_loaded_records": reviews,
                "reviews_gold_records": targets,
            },
        )
        day = at.date().isoformat()
        write_jsonl(
            run_dir / "rankings.payload-to-gold-result.jsonl",
            [
                {
                    "snapshot_date": day,
                    "market": "kr",
                    "rank_type": "top_selling",
                    "rank_position": 1,
                }
            ],
        )
        write_jsonl(
            run_dir / "reviews.gold-result.jsonl",
            [{"canonical_game_id": 5, "snapshot_date": day, "skipped": False}],
        )
        return run_dir

    def chzzk(
        self,
        at: dt.datetime,
        *,
        status: str = "success",
        category: int = 20,
        channel: int = 60,
        inputs: tuple[int, int] = (20, 60),
    ) -> Path:
        run_id = run_id_for(at)
        run_dir = self.root / "orchestration" / run_id
        write_json(
            run_dir / "result.json",
            {
                "run_id": run_id,
                "selected_artifact_run_id": "prior-run",
                "status": status,
                "started_at_utc": iso(at),
                "duration_ms": 30_000,
                "guarded_write": {
                    "category": {"committed_row_count": category, "input_row_count": inputs[0]},
                    "channel": {"committed_row_count": channel, "input_row_count": inputs[1]},
                },
            },
        )
        bucket = at.replace(minute=at.minute // 30 * 30).isoformat()
        guarded_id = f"{run_id}-guarded-write"
        write_json(
            run_dir / "recurring" / guarded_id / "result.json",
            {
                "run_id": guarded_id,
                "category": {"bucket_min": bucket, "bucket_max": bucket},
                "channel": {"bucket_min": bucket, "bucket_max": bucket},
            },
        )
        return run_dir

    def chzzk_no_write(self, at: dt.datetime) -> None:
        run_id = run_id_for(at)
        write_json(
            self.root / "orchestration" / run_id / "result.json",
            {
                "run_id": run_id,
                "selected_artifact_run_id": run_id,
                "status": "success",
                "started_at_utc": iso(at),
                "duration_ms": 30_000,
                "guarded_write": {"enabled": False, "status": "not_requested"},
            },
        )

    def chzzk_failed(
        self, at: dt.datetime, code: int | None = 401, *, summary_run_id: str | None = None
    ) -> None:
        run_id = run_id_for(at)
        write_json(
            self.root / "orchestration" / run_id / "result.json",
            {
                "run_id": run_id,
                "selected_artifact_run_id": run_id,
                "status": "hard_failure",
                "started_at_utc": iso(at),
                "duration_ms": 2_000,
                "guarded_write": {"enabled": False, "status": "not_started"},
            },
        )
        write_json(
            self.root / "probe" / run_id / "summary.json",
            {
                "run_id": summary_run_id or run_id,
                "failure": {"http_status_code": code, "message": SECRET_ERROR},
            },
        )

    def healthy(self, now: dt.datetime, *, skip: tuple[str, ...] = ()) -> None:
        """Give every target except `skip` one fresh load plus today's daily run."""

        at = now - 5 * MINUTE
        if CHZZK not in skip:
            self.chzzk(at)
        if STEAM_CCU not in skip:
            self.ccu(at)
        if STEAM_PRICE not in skip:
            self.price(at)
        if STEAM_DAILY not in skip:
            day = now.astimezone(KST)
            daily_at = dt.datetime.combine(day, DAILY_START, KST)
            if daily_at > now:
                daily_at -= dt.timedelta(days=1)
            self.daily(daily_at)

    # Execution ------------------------------------------------------------------------

    def _respond(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.host == "heartbeat.invalid":
            response = self.heartbeat()
            self.heartbeats += response.is_success
            return response
        response = self.ntfy()
        if response.is_success:
            self.alerts.append(json.loads(request.content))
        return response

    def cli(self, *argv: str, now: dt.datetime) -> int:
        code = monitor.run_cli(
            argv,
            now=now,
            connect=self.db.connect,
            transport=httpx.MockTransport(self._respond),
            sleep=lambda _: None,
        )
        captured = self.capsys.readouterr()
        self.output = captured.out + captured.err
        return code

    def check(self, now: dt.datetime, *extra: str) -> int:
        return self.cli(
            "check",
            *("--steam-jobs-dir", str(self.root / "jobs")),
            *("--chzzk-orchestration-dir", str(self.root / "orchestration")),
            *("--chzzk-probe-dir", str(self.root / "probe")),
            *("--authority-marker", str(self.marker)),
            *("--state-dir", str(self.state_dir)),
            *(("--daily-start", self.daily_start) if self.daily_start is not None else ()),
            *extra,
            now=now,
        )

    def status(self, now: dt.datetime) -> str:
        self.cli("status", "--state-dir", str(self.state_dir), now=now)
        return self.output

    def view(self, name: str) -> dict[str, Any]:
        latest = json.loads((self.state_dir / "latest.json").read_text(encoding="utf-8"))
        return latest["targets"][name]

    def verdict(self, name: str) -> str:
        return self.view(name)["verdict"]

    def lines(self, pattern: str) -> list[dict[str, Any]]:
        return [
            json.loads(line)
            for path in sorted(self.state_dir.glob(pattern))
            for line in path.read_text(encoding="utf-8").splitlines()
        ]

    def messages(self, name: str) -> list[str]:
        return [
            line
            for alert in self.alerts
            for line in alert["message"].splitlines()
            if line.startswith(f"{name} ")
        ]


@pytest.fixture
def world(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> World:
    monkeypatch.setenv("POSTGRES_HOST", "db.invalid")
    monkeypatch.setenv("POSTGRES_DB", "synthetic")
    monkeypatch.setenv("POSTGRES_USER", "synthetic")
    monkeypatch.setenv("POSTGRES_PASSWORD", SECRET_PASSWORD)
    monkeypatch.setenv("PMTS_MONITOR_NTFY_TOPIC", SECRET_TOPIC)
    monkeypatch.setenv("PMTS_MONITOR_HEARTBEAT_URL", SECRET_HEARTBEAT)
    return World(tmp_path, capsys)


def keep_others_healthy(world: World, now: dt.datetime, target: str) -> None:
    world.healthy(now, skip=(target,))


# AC-1 -------------------------------------------------------------------------------------


def test_chzzk_auth_failures_alert_once_and_recover_once(world: World) -> None:
    """One load, repeated 401 failures, a recovery, and a second failure period."""

    world.chzzk(kst(21, 10))
    world.healthy(kst(21, 10, 15), skip=(CHZZK,))
    world.check(kst(21, 10, 15))
    assert world.alerts == []

    at, alerted_at = kst(21, 10, 30), None
    while at < kst(21, 14, 30):
        world.chzzk_failed(at)
        now = at + 15 * MINUTE
        keep_others_healthy(world, now, CHZZK)
        world.check(now)
        if world.alerts and alerted_at is None:
            alerted_at = now
        at += 30 * MINUTE

    # 10:45 is inside the 70-minute deadline, 11:15 is the first check past it.
    assert alerted_at == kst(21, 11, 15)
    assert len(world.alerts) == 1
    assert world.messages(CHZZK) == [
        "chzzk 이상: 인증 실패(401) · 연속 실패 2회 · 마지막 적재 성공 2001-05-21 10:00 KST"
    ]
    assert world.alerts[0]["topic"] == SECRET_TOPIC
    assert world.alerts[0]["title"] == "PMTS 수집 이상: chzzk"

    world.chzzk(kst(21, 14, 30))
    keep_others_healthy(world, kst(21, 14, 40), CHZZK)
    world.check(kst(21, 14, 40))
    assert len(world.alerts) == 2
    assert world.alerts[1]["title"] == "PMTS 수집 복구: chzzk"

    for minute in (30, 60, 90):
        world.chzzk_failed(kst(21, 14, 30) + minute * MINUTE, 403)
    keep_others_healthy(world, kst(21, 16, 15), CHZZK)
    world.check(kst(21, 16, 15))
    world.check(kst(21, 16, 25))
    assert len(world.alerts) == 3
    assert "인증 실패(403)" in world.messages(CHZZK)[-1]


def test_first_run_with_many_failures_reports_a_minimum(world: World) -> None:
    now = kst(21, 12)
    for index in range(60):
        world.chzzk_failed(now - (5 + 30 * index) * MINUTE)
    world.healthy(now, skip=(CHZZK,))
    world.check(now)
    assert world.messages(CHZZK) == [
        "chzzk 이상: 인증 실패(401) · 연속 실패 50회 이상 · 마지막 적재 확인 안 됨"
    ]


@pytest.mark.parametrize("mismatch", ["selected", "summary"])
def test_http_status_requires_matching_run_ids(world: World, mismatch: str) -> None:
    now = kst(21, 14)
    for at in (kst(21, 13), kst(21, 13, 30)):
        world.chzzk_failed(at, summary_run_id="other" if mismatch == "summary" else None)
        if mismatch == "selected":
            path = world.root / "orchestration" / run_id_for(at) / "result.json"
            payload = json.loads(path.read_text()) | {"selected_artifact_run_id": "other"}
            write_json(path, payload)
    world.healthy(now, skip=(CHZZK,))
    world.check(now)
    assert world.view(CHZZK)["reason"] == "RUN_FAILED"
    assert world.view(CHZZK)["http_status"] is None


def test_chzzk_two_step_interval_is_normal_and_not_a_failure(world: World) -> None:
    """A successful no-write fetch run precedes each guarded-write run."""

    for step in range(4):
        at = kst(21, 12) + step * 30 * MINUTE
        world.chzzk_no_write(at)
        world.chzzk(at + MINUTE)
        world.healthy(at + 16 * MINUTE, skip=(CHZZK,))
        world.check(at + 16 * MINUTE)
        assert world.verdict(CHZZK) == NORMAL
        assert world.verdict(OBSERVATION) == NORMAL
        assert world.view(CHZZK)["consecutive_failures"] == 0
    assert world.alerts == []


# AC-2 -------------------------------------------------------------------------------------


def test_single_missed_ccu_run_is_not_alerted(world: World) -> None:
    """One CCU run leaves a directory without a result between two loads."""

    world.ccu(kst(21, 8))
    (world.root / "jobs/ccu-30m" / run_id_for(kst(21, 8, 30))).mkdir()
    for now in (kst(21, 8, 58), kst(21, 9, 1)):
        world.healthy(now, skip=(STEAM_CCU,))
        world.check(now)
        assert world.verdict(STEAM_CCU) == NORMAL
    world.ccu(kst(21, 9))
    world.healthy(kst(21, 9, 28), skip=(STEAM_CCU,))
    world.check(kst(21, 9, 28))
    assert world.verdict(STEAM_CCU) == NORMAL
    assert world.alerts == []
    assert {"loaded", "missing"} == {
        line["class"]
        for line in world.lines("history-*.jsonl")
        if line["type"] == "run" and line["target"] == STEAM_CCU
    }


def test_same_failed_run_is_counted_once(world: World) -> None:
    world.ccu(kst(21, 12))
    world.ccu(kst(21, 12, 30), status="hard_failure")
    for minute in (35, 45, 55, 70):
        now = kst(21, 12) + minute * MINUTE
        world.healthy(now, skip=(STEAM_CCU,))
        world.check(now)
        assert world.view(STEAM_CCU)["consecutive_failures"] == 1
    assert world.verdict(STEAM_CCU) == NORMAL
    assert world.alerts == []


def test_missing_results_are_not_confirmed_failures(world: World) -> None:
    world.healthy(kst(21, 12))
    world.check(kst(21, 12))
    for at in (kst(21, 12, 10), kst(21, 14, 30)):
        (world.root / "jobs/ccu-30m" / run_id_for(at)).mkdir()
    # Two missing results past the deadline, but the active time is still short.
    world.healthy(kst(21, 15), skip=(STEAM_CCU,))
    world.check(kst(21, 15))
    assert world.view(STEAM_CCU)["consecutive_failures"] == 0
    assert world.verdict(STEAM_CCU) == PENDING


# AC-3 -------------------------------------------------------------------------------------


def classify(world: World, name: str, run_dir: Path, now: dt.datetime) -> monitor.Run:
    target = next(target for target in monitor.TARGETS if target.name == name)
    artifact = monitor.read_json_artifact(run_dir / "result.json")
    return monitor.classify_run(target, run_dir.name, artifact, now)


def test_high_ratio_partial_success_is_loaded(world: World) -> None:
    at = kst(21, 12, 5)
    run = classify(world, STEAM_CCU, world.ccu(at), at + 5 * MINUTE)
    assert (run.kind, run.ratio) == ("loaded", 0.98)


@pytest.mark.parametrize(
    ("write", "name", "failure"),
    [
        (lambda w, at: w.ccu(at, status="hard_failure"), STEAM_CCU, "RUN_FAILED"),
        (lambda w, at: w.ccu(at, loaded=0, skipped=0), STEAM_CCU, "NO_TARGETS"),
        (lambda w, at: w.ccu(at, loaded=0, status="success"), STEAM_CCU, "ZERO_LOADED"),
        (lambda w, at: w.price(at, gold=0), STEAM_PRICE, "ZERO_LOADED"),
        (lambda w, at: w.daily(at, rankings=0), STEAM_DAILY, "ZERO_LOADED"),
        (lambda w, at: w.daily(at, reviews=0, targets=0), STEAM_DAILY, "NO_TARGETS"),
        (lambda w, at: w.chzzk(at, channel=0), CHZZK, "ZERO_LOADED"),
        (
            lambda w, at: w.chzzk(at, category=0, channel=0, inputs=(0, 0)),
            CHZZK,
            "NO_TARGETS",
        ),
    ],
)
def test_runs_that_loaded_nothing_are_failed(
    world: World, write: Callable[..., Path], name: str, failure: str
) -> None:
    at = kst(21, 12, 5)
    run = classify(world, name, write(world, at), at + 5 * MINUTE)
    assert (run.kind, run.failure) == ("failed", failure)


@pytest.mark.parametrize(
    "overrides",
    [
        {"run_id": "20010101T000000000000Z"},
        {"status": "completed"},
        {"status": None},
        {"triage": {"gold_loaded_records": 5}},
        {"triage": {"gold_loaded_records": True, "gold_skipped_records": 0}},
        {"triage": None},
        {"started_at_utc": None},
        {"started_at_utc": "2002-01-01T00:00:00Z"},
    ],
)
def test_unusable_results_are_in_progress_then_unreadable(
    world: World, overrides: dict[str, Any]
) -> None:
    at = kst(21, 12, 5)
    run_dir = world.ccu(at, **overrides)
    assert classify(world, STEAM_CCU, run_dir, at + 25 * MINUTE).kind == "in_progress"
    assert classify(world, STEAM_CCU, run_dir, at + 26 * MINUTE).kind == "unreadable"


def test_lock_busy_is_ignored_and_does_not_hide_a_broken_result(world: World) -> None:
    world.ccu(kst(21, 11, 35))
    (world.ccu(kst(21, 12, 5)) / "result.json").write_text("{", encoding="utf-8")
    world.ccu(kst(21, 12, 20), status="lock_busy")
    now = kst(21, 12, 35)
    world.healthy(now, skip=(STEAM_CCU,))
    world.check(now)
    assert world.view(STEAM_CCU)["verdict"] == UNKNOWN
    assert world.view(STEAM_CCU)["reason"] == "FILE_UNREADABLE"


def test_run_ids_without_microseconds_sort_chronologically() -> None:
    older, newer = "20010521T030000Z", "20010521T030000000001Z"
    assert sorted([newer, older], key=monitor._run_key) == [older, newer]
    assert monitor.parse_run_id("locks") is None
    assert monitor.parse_run_id("20011321T030000Z") is None


# AC-4 -------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "write", "step"),
    [
        (STEAM_CCU, lambda w, at, low: w.ccu(at, loaded=90 - low, skipped=10 + low), 30),
        (STEAM_PRICE, lambda w, at, low: w.price(at, gold=79 if low else 80), 60),
    ],
)
def test_low_ratio_needs_two_distinct_loads(
    world: World, name: str, write: Callable[..., Path], step: int
) -> None:
    def tick(index: int, *, low: bool) -> str:
        at = kst(21, 12, 5) + index * step * MINUTE
        write(world, at, low)
        for minutes in (10, 20):
            now = at + minutes * MINUTE
            world.healthy(now, skip=(name,))
            world.check(now)
        return world.verdict(name)

    assert tick(0, low=True) == NORMAL
    assert tick(1, low=False) == NORMAL
    assert tick(2, low=True) == NORMAL
    assert world.alerts == []
    assert tick(3, low=True) == ABNORMAL
    assert world.view(name)["reason"] == "LOW_RATIO"
    assert len(world.alerts) == 1
    assert tick(4, low=False) == NORMAL
    assert len(world.alerts) == 2


def test_daily_low_ratio_is_judged_from_one_run(world: World) -> None:
    world.daily(kst(21, 2), reviews=89)
    world.healthy(kst(21, 5), skip=(STEAM_DAILY,))
    world.check(kst(21, 5))
    assert world.view(STEAM_DAILY)["reason"] == "LOW_RATIO"
    assert len(world.messages(STEAM_DAILY)) == 1


# AC-5 -------------------------------------------------------------------------------------


def test_daily_absence_is_only_abnormal_after_due_time(world: World) -> None:
    world.daily(kst(20, 2))
    # Checks every 30 minutes rule out an idle estimate across the daily start.
    now = kst(21, 1)
    while now <= kst(21, 4, 30):
        world.healthy(now, skip=(STEAM_DAILY,))
        world.check(now)
        assert world.verdict(STEAM_DAILY) == NORMAL
        now += 30 * MINUTE
    world.healthy(kst(21, 4, 45), skip=(STEAM_DAILY,))
    world.check(kst(21, 4, 45))
    assert world.view(STEAM_DAILY)["reason"] == "NO_RECENT_RUN"
    assert len(world.messages(STEAM_DAILY)) == 1


def daily_judgement(
    world: World, now: dt.datetime, idle: list[monitor.Interval] | None = None
) -> monitor.Judgement:
    target = next(target for target in monitor.TARGETS if target.name == STEAM_DAILY)
    paths = monitor.Paths(world.root / "jobs", world.root, world.root, world.marker)
    subject = monitor.SubjectState()
    run_ids = monitor.list_run_ids(paths.runs_dir(STEAM_DAILY), now)
    assert run_ids is not None
    monitor.absorb_runs(subject, run_ids, lambda name: monitor.open_run(target, name, paths, now))
    subject.recent_loaded = [
        monitor.replace(run, db=monitor.compare_with_db(STEAM_DAILY, run, paths, world.db.connect))
        for run in subject.recent_loaded
    ]
    return monitor.judge_daily(
        target,
        subject,
        directory_ok=True,
        marker_missing=False,
        idle=idle or [],
        now=now,
        daily_start=DAILY_START,
    )


def test_daily_failure_is_not_suppressed_by_idle(world: World) -> None:
    world.daily(kst(21, 2), status="hard_failure")
    judged = daily_judgement(world, kst(21, 9), [(kst(21, 2), kst(21, 9))])
    assert (judged.verdict, judged.reason) == (ABNORMAL, "RUN_FAILED")


def test_daily_retry_after_failure_is_normal(world: World) -> None:
    world.daily(kst(21, 2), status="hard_failure")
    world.daily(kst(21, 6))
    assert daily_judgement(world, kst(21, 9)).verdict == NORMAL


def test_daily_load_today_is_judged_before_due_time(world: World) -> None:
    world.daily(kst(20, 2))
    world.daily(kst(21, 2), reviews=50)
    assert daily_judgement(world, kst(21, 2, 10)).reason == "LOW_RATIO"


def test_daily_db_outcomes(world: World) -> None:
    world.daily(kst(21, 2))
    world.db.absent = {"fact_steam_reviews_daily"}
    assert daily_judgement(world, kst(21, 5)).reason == "DB_MISMATCH"
    world.db.down = True
    judged = daily_judgement(world, kst(21, 5))
    assert (judged.verdict, judged.reason) == (UNKNOWN, "DB_UNAVAILABLE")


def test_daily_unreadable_and_in_progress(world: World) -> None:
    run_dir = world.daily(kst(21, 3, 50))
    (run_dir / "result.json").write_text('{"status":', encoding="utf-8")
    assert daily_judgement(world, kst(21, 4, 50)).verdict == PENDING
    judged = daily_judgement(world, kst(21, 4, 51))
    assert (judged.verdict, judged.reason) == (UNKNOWN, "FILE_UNREADABLE")


@pytest.mark.parametrize(
    ("idle_start", "verdict"),
    [(None, ABNORMAL), (kst(21, 3), PENDING), (kst(21, 3, 1), ABNORMAL)],
)
def test_daily_missing_result_needs_idle_soon_after_start(
    world: World, idle_start: dt.datetime | None, verdict: str
) -> None:
    (world.root / "jobs/daily" / run_id_for(kst(21, 2))).mkdir()
    idle = [(idle_start, kst(21, 8))] if idle_start else []
    judged = daily_judgement(world, kst(21, 9), idle)
    assert judged.verdict == verdict
    assert judged.estimated_missing == (kst(21, 0).date() if verdict == PENDING else None)


@pytest.mark.parametrize(
    ("idle", "verdict"),
    [
        ((kst(21, 1), kst(21, 9)), PENDING),
        ((kst(21, 1), kst(21, 1, 59)), ABNORMAL),
        ((kst(21, 2, 1), kst(21, 9)), ABNORMAL),
    ],
)
def test_daily_absence_needs_idle_across_schedule(
    world: World, idle: monitor.Interval, verdict: str
) -> None:
    assert daily_judgement(world, kst(21, 9), [idle]).verdict == verdict


def test_daily_abnormal_is_held_until_a_normal_load(world: World) -> None:
    world.daily(kst(21, 2), status="hard_failure")
    world.healthy(kst(21, 5), skip=(STEAM_DAILY,))
    world.check(kst(21, 5))
    # The host is then idle across the next schedule, which alone would only be pending.
    world.healthy(kst(22, 9), skip=(STEAM_DAILY,))
    world.check(kst(22, 9))
    assert world.verdict(STEAM_DAILY) == ABNORMAL
    assert world.view(STEAM_DAILY)["estimated_missing_date"] == "2001-05-22"
    world.daily(kst(22, 9, 5))
    world.check(kst(22, 9, 30))
    assert world.verdict(STEAM_DAILY) == NORMAL
    assert len(world.messages(STEAM_DAILY)) == 2


def test_estimated_daily_gap_is_recorded_in_history(world: World) -> None:
    world.healthy(kst(20, 23))
    world.check(kst(20, 23))
    world.healthy(kst(21, 9), skip=(STEAM_DAILY,))
    world.check(kst(21, 9))
    assert world.verdict(STEAM_DAILY) == PENDING
    checks = [line for line in world.lines("history-*.jsonl") if line["type"] == "check"]
    assert checks[-1]["targets"][STEAM_DAILY]["estimated_missing_date"] == "2001-05-21"
    assert world.alerts == []


@pytest.mark.parametrize(("daily_start", "verdict"), [("00:30", PENDING), ("02:00", ABNORMAL)])
def test_daily_start_decides_whether_idle_explains_an_absence(
    world: World, daily_start: str, verdict: str
) -> None:
    world.daily_start = daily_start
    world.healthy(kst(20, 23))
    world.check(kst(20, 23))
    # Idle from 23:00 to 01:00, then checked every 30 minutes past the due time.
    for step in range(9):
        now = kst(21, 1) + step * 30 * MINUTE
        world.check(now)
    assert now == kst(21, 5)
    assert world.verdict(STEAM_DAILY) == verdict


@pytest.mark.parametrize("daily_start", ["00:00", "03:45"])
@pytest.mark.parametrize("mode", [(), ("--dry-run",)])
def test_daily_start_accepts_the_permitted_range(
    world: World, daily_start: str, mode: tuple[str, ...]
) -> None:
    world.daily_start = daily_start
    world.healthy(kst(21, 12))
    assert world.check(kst(21, 12), *mode) == 0


@pytest.mark.parametrize("mode", [(), ("--dry-run",)])
@pytest.mark.parametrize(
    "daily_start",
    [
        None,
        "",
        *("03:46", "04:45", "12:00"),
        # Adding the allowance to these would wrap to an early time of day.
        *("23:00", "23:30", "23:59"),
        *("24:00", "03:60", "3:45", "0345", "03:45:00", " 03:45", "03:45\n", "-1:00"),
        *("\uff10\uff13:00", "SECRET-START"),
    ],
)
def test_invalid_daily_start_exits_2_without_effects(
    world: World, daily_start: str | None, mode: tuple[str, ...]
) -> None:
    world.daily_start = daily_start
    world.healthy(kst(21, 12))
    with pytest.raises(SystemExit) as raised:
        world.check(kst(21, 12), *mode)
    captured = world.capsys.readouterr()
    assert raised.value.code == 2
    assert not daily_start or daily_start not in captured.out + captured.err
    assert not world.state_dir.exists()
    assert world.requests == []
    assert world.db.connect_options == []


# AC-6 -------------------------------------------------------------------------------------


@pytest.mark.parametrize("content", ["", "{", "[]", '{"a": ' + "9" * 5000 + "}", "[" * 100_000])
def test_broken_latest_result_becomes_an_observation_alert(world: World, content: str) -> None:
    world.ccu(kst(21, 12))
    (world.ccu(kst(21, 12, 30)) / "result.json").write_text(content, encoding="utf-8")

    world.healthy(kst(21, 12, 40), skip=(STEAM_CCU,))
    world.check(kst(21, 12, 40))
    assert world.verdict(STEAM_CCU) == NORMAL
    assert world.verdict(OBSERVATION) == NORMAL

    world.healthy(kst(21, 13), skip=(STEAM_CCU,))
    world.check(kst(21, 13))
    assert world.verdict(STEAM_CCU) == UNKNOWN
    assert world.verdict(OBSERVATION) == UNKNOWN
    assert world.alerts == []

    world.check(kst(21, 13, 5))
    assert world.verdict(STEAM_CCU) == UNKNOWN
    assert world.verdict(OBSERVATION) == ABNORMAL
    assert world.view(STEAM_CCU)["consecutive_failures"] == 0
    assert world.messages(OBSERVATION) == [
        "observation 이상: 결과 파일 읽기 실패 · steam-ccu"
    ]
    assert world.messages(STEAM_CCU) == []

    world.ccu(kst(21, 13, 6))
    world.check(kst(21, 13, 10))
    assert world.verdict(STEAM_CCU) == NORMAL
    assert world.messages(OBSERVATION)[-1] == "observation 복구"


def test_broken_newer_daily_result_is_not_normal(world: World) -> None:
    world.daily(kst(21, 2))
    (world.daily(kst(21, 6)) / "result.json").write_text("{", encoding="utf-8")
    judged = daily_judgement(world, kst(21, 9))
    assert (judged.verdict, judged.reason) == (UNKNOWN, "FILE_UNREADABLE")


@pytest.mark.parametrize("name", [CHZZK, STEAM_CCU, STEAM_PRICE, STEAM_DAILY])
def test_unreadable_directory_is_never_normal(world: World, name: str) -> None:
    now = kst(21, 12)
    world.healthy(now)
    world.check(now)
    assert world.verdict(name) == NORMAL
    paths = monitor.Paths(world.root / "jobs", world.root / "orchestration", world.root, world.root)
    runs_dir = paths.runs_dir(name)
    runs_dir.rename(runs_dir.with_name("moved"))
    world.check(now + 5 * MINUTE)
    assert world.verdict(name) == UNKNOWN
    assert world.verdict(OBSERVATION) == UNKNOWN
    world.check(now + 10 * MINUTE)
    assert world.verdict(OBSERVATION) == ABNORMAL
    assert world.view(OBSERVATION)["affected"] == [name]


def test_unread_counts_are_per_target_and_clear_together(world: World) -> None:
    now = kst(21, 12)
    world.healthy(now)
    world.check(now)
    ccu, price = world.root / "jobs/ccu-30m", world.root / "jobs/price-1h"
    ccu.rename(ccu.with_name("ccu-moved"))
    world.check(now + 5 * MINUTE)
    ccu.with_name("ccu-moved").rename(ccu)
    price.rename(price.with_name("price-moved"))
    world.check(now + 10 * MINUTE)
    assert world.verdict(OBSERVATION) == UNKNOWN
    world.check(now + 15 * MINUTE)
    assert world.verdict(OBSERVATION) == ABNORMAL
    price.with_name("price-moved").rename(price)
    world.check(now + 20 * MINUTE)
    assert world.verdict(OBSERVATION) == NORMAL
    assert len(world.alerts) == 2


def test_slow_run_that_finishes_after_its_allowance_is_recognized(world: World) -> None:
    now = kst(21, 13)
    run_dir = world.root / "jobs/ccu-30m" / run_id_for(kst(21, 12, 30))
    run_dir.mkdir()
    world.healthy(now, skip=(STEAM_CCU,))
    world.check(now)
    assert world.view(STEAM_CCU)["reason"] == "RESULT_MISSING"
    world.ccu(kst(21, 12, 30))
    world.check(now + 5 * MINUTE)
    assert world.verdict(STEAM_CCU) == NORMAL


# AC-7 -------------------------------------------------------------------------------------


def test_db_lookup_uses_recorded_buckets_only(world: World) -> None:
    now = kst(21, 12)
    world.healthy(now)
    # The recorded bucket deliberately differs from the one the run time would suggest.
    recorded = kst(21, 9, 30)
    write_jsonl(
        world.root / "jobs/ccu-30m" / run_id_for(now - 5 * MINUTE) / "ccu.gold-result.jsonl",
        [
            {"canonical_game_id": 1, "bucket_time": "2001-05-21T11:30:00+09:00", "skipped": True},
            {"canonical_game_id": 2, "bucket_time": recorded.isoformat(), "skipped": False},
            {"canonical_game_id": 3, "bucket_time": recorded.isoformat(), "skipped": False},
            {"canonical_game_id": 4, "bucket_time": kst(21, 10).isoformat(), "skipped": False},
        ],
    )
    world.check(now)
    queries = {
        table: [params for name, params in world.db.queries if name == table]
        for table in monitor.ROW_EXISTS_SQL
    }
    day = kst(21, 0).date()
    assert queries == {
        "fact_chzzk_category_30m": [(kst(21, 11, 30),)],
        "fact_chzzk_category_channel_30m": [(kst(21, 11, 30),)],
        "fact_steam_ccu_30m": [(2, recorded), (4, kst(21, 10))],
        "fact_steam_price_1h": [(7, kst(21, 11), "KR")],
        "fact_steam_rank_daily": [(day, "kr", "top_selling", 1)],
        "fact_steam_reviews_daily": [(5, day)],
    }
    for options in world.db.connect_options:
        assert options["connect_timeout"] == 5
        assert "statement_timeout=5000" in options["options"]
        assert "default_transaction_read_only=on" in options["options"]

    before = len(world.db.queries)
    world.check(now + 5 * MINUTE)
    assert len(world.db.queries) == before


@pytest.mark.parametrize("name", [CHZZK, STEAM_CCU, STEAM_PRICE, STEAM_DAILY])
@pytest.mark.parametrize("problem", ["absent", "broken", "empty"])
def test_unavailable_bucket_is_not_normal(world: World, name: str, problem: str) -> None:
    now = kst(21, 12)
    world.healthy(now)
    runs = world.root / ("orchestration" if name == CHZZK else "jobs")
    pattern = {
        CHZZK: "*/recurring/*/result.json",
        STEAM_CCU: "ccu-30m/*/ccu.gold-result.jsonl",
        STEAM_PRICE: "price-1h/*/price.gold-result.jsonl",
        STEAM_DAILY: "daily/*/reviews.gold-result.jsonl",
    }[name]
    (evidence,) = runs.glob(pattern)
    if problem == "absent":
        evidence.unlink()
    else:
        evidence.write_text("{" if problem == "broken" else "", encoding="utf-8")
    world.check(now)
    assert world.view(name)["verdict"] == UNKNOWN
    assert world.view(name)["reason"] == "BUCKET_UNAVAILABLE"


def test_db_outage_is_an_observation_problem(world: World) -> None:
    now = kst(21, 12)
    world.healthy(now)
    world.db.down = True
    world.check(now)
    assert {world.verdict(name) for name in monitor.SUBJECTS} == {UNKNOWN}
    assert world.alerts == []
    world.check(now + 5 * MINUTE)
    assert len(world.alerts) == 1
    assert "DB 연결 실패" in world.messages(OBSERVATION)[0]
    world.db.down = False
    world.check(now + 10 * MINUTE)
    assert {world.verdict(name) for name in monitor.SUBJECTS} == {NORMAL}


def test_settled_abnormal_survives_unreadable_evidence(world: World) -> None:
    now = kst(21, 12)
    world.healthy(now)
    world.db.absent = {"fact_steam_ccu_30m"}
    world.check(now)
    assert world.view(STEAM_CCU)["reason"] == "DB_MISMATCH"
    world.db.down = True
    world.check(now + 5 * MINUTE)
    assert world.view(STEAM_CCU)["verdict"] == ABNORMAL
    assert world.view(STEAM_CCU)["reason"] == "DB_MISMATCH"
    world.db.down, world.db.absent = False, set()
    world.check(now + 10 * MINUTE)
    assert world.verdict(STEAM_CCU) == NORMAL
    assert len(world.messages(STEAM_CCU)) == 2


def break_newest_ccu(world: World, at: dt.datetime) -> None:
    """Make the newest settled CCU result unreadable."""

    (world.ccu(at) / "result.json").write_text("{", encoding="utf-8")


def assert_abnormal_without_history(world: World, now: dt.datetime, reason: str) -> None:
    """Judge once from empty state, so no earlier abnormal verdict can be held."""

    world.healthy(now, skip=(STEAM_CCU,))
    assert not world.state_dir.exists()
    world.check(now)
    assert world.view(OBSERVATION)["affected"] == [STEAM_CCU]
    assert world.view(OBSERVATION)["reason"] == "FILE_UNREADABLE"
    assert (world.verdict(STEAM_CCU), world.view(STEAM_CCU)["reason"]) == (ABNORMAL, reason)
    assert len(world.messages(STEAM_CCU)) == 1


def test_overdue_failures_are_abnormal_despite_unreadable_evidence(world: World) -> None:
    """R-5 (a)."""

    world.ccu(kst(21, 10))
    for at in (kst(21, 10, 30), kst(21, 11)):
        world.ccu(at, status="hard_failure")
    break_newest_ccu(world, kst(21, 11, 30))
    assert_abnormal_without_history(world, kst(21, 12), "RUN_FAILED")


def test_low_ratios_are_abnormal_despite_unreadable_evidence(world: World) -> None:
    """R-5 (b)."""

    for at in (kst(21, 10, 50), kst(21, 11, 10)):
        world.ccu(at, loaded=50, skipped=50)
    break_newest_ccu(world, kst(21, 11, 30))
    assert_abnormal_without_history(world, kst(21, 12), "LOW_RATIO")


def test_db_mismatch_is_abnormal_despite_unreadable_evidence(world: World) -> None:
    """R-5 (c)."""

    world.ccu(kst(21, 11))
    world.db.absent = {"fact_steam_ccu_30m"}
    break_newest_ccu(world, kst(21, 11, 30))
    assert_abnormal_without_history(world, kst(21, 12), "DB_MISMATCH")


# AC-8, AC-9 -------------------------------------------------------------------------------


def test_activity_gap_is_pending_until_the_next_load(world: World) -> None:
    world.healthy(kst(21, 12))
    world.check(kst(21, 12))
    resumed = kst(21, 15)
    world.check(resumed)
    for name in (CHZZK, STEAM_CCU, STEAM_PRICE):
        view = world.view(name)
        assert view["verdict"] == PENDING
        assert view["elapsed_seconds"] == 185 * 60
        assert view["host_idle_seconds"] == 180 * 60
    assert "실제 경과: 3시간 5분" in world.output
    assert "활동 공백 추정(HOST_IDLE): 3시간" in world.output
    assert "[steam-ccu] 판단 보류" in world.output
    world.healthy(kst(21, 15, 20))
    world.check(kst(21, 15, 20))
    assert {world.verdict(name) for name in monitor.SUBJECTS} == {NORMAL}
    assert world.alerts == []


def test_failures_on_both_sides_of_a_gap_are_consecutive(world: World) -> None:
    world.healthy(kst(21, 12))
    world.check(kst(21, 12))
    world.ccu(kst(21, 12, 5), status="hard_failure")
    world.check(kst(21, 12, 10))
    world.ccu(kst(21, 15), status="hard_failure")
    world.healthy(kst(21, 15, 5), skip=(STEAM_CCU,))
    world.check(kst(21, 15, 5))
    view = world.view(STEAM_CCU)
    assert view["host_idle_seconds"] > 0
    assert (view["verdict"], view["reason"]) == (ABNORMAL, "RUN_FAILED")


def test_low_ratio_and_db_mismatch_are_not_suppressed_by_a_gap(world: World) -> None:
    world.healthy(kst(21, 12), skip=(STEAM_CCU,))
    world.ccu(kst(21, 11, 55), loaded=50, skipped=50)
    world.check(kst(21, 12))
    world.ccu(kst(21, 15), loaded=50, skipped=50)
    world.price(kst(21, 15))
    world.db.absent = {"fact_steam_price_1h"}
    world.check(kst(21, 15, 5))
    assert world.view(STEAM_CCU)["reason"] == "LOW_RATIO"
    assert world.view(STEAM_PRICE)["reason"] == "DB_MISMATCH"


def test_abnormal_before_a_gap_stays_abnormal(world: World) -> None:
    world.healthy(kst(21, 12))
    world.db.absent = {"fact_steam_ccu_30m"}
    world.check(kst(21, 12))
    world.db.down = True
    world.check(kst(21, 15))
    assert world.verdict(STEAM_CCU) == ABNORMAL


def test_active_time_accumulates_across_repeated_gaps(world: World) -> None:
    world.healthy(kst(21, 12))
    world.check(kst(21, 12))
    verdicts = []
    for start in (kst(21, 13), kst(21, 14, 30), kst(21, 16)):
        for minutes in (0, 25):
            now = start + minutes * MINUTE
            world.healthy(now, skip=(STEAM_CCU,))
            world.check(now)
            verdicts.append(world.verdict(STEAM_CCU))
    # Runs of other targets start 5 minutes before each check, so the active time is
    # 10, 35, 40, 65, 70, and 95 minutes; only the last exceeds the 70-minute deadline.
    assert verdicts == [NORMAL, PENDING, PENDING, PENDING, PENDING, ABNORMAL]
    assert world.view(STEAM_CCU)["reason"] == "NO_RECENT_RUN"


# AC-10 ------------------------------------------------------------------------------------


def test_either_activity_source_prevents_an_idle_estimate() -> None:
    start = kst(21, 12)
    checks_only = monitor.State()
    for step in range(12):
        assert monitor.update_host_idle(checks_only, [], start + step * 30 * MINUTE) == []

    runs_only = monitor.State()
    monitor.update_host_idle(runs_only, [], start)
    runs = [start + step * 35 * MINUTE for step in range(1, 11)]
    assert monitor.update_host_idle(runs_only, runs, runs[-1] + MINUTE) == []

    neither = monitor.State()
    monitor.update_host_idle(neither, [], start)
    end = start + 36 * MINUTE
    assert monitor.update_host_idle(neither, [], end) == [(start, end)]


def test_late_run_directory_revises_the_idle_estimate() -> None:
    state, start = monitor.State(), kst(21, 12)
    monitor.update_host_idle(state, [], start)
    assert monitor.update_host_idle(state, [], start + 40 * MINUTE)
    assert monitor.update_host_idle(state, [start + 20 * MINUTE], start + 60 * MINUTE) == []


def test_idle_longer_than_the_lookback_is_kept_once() -> None:
    state, start = monitor.State(), kst(1, 12)
    monitor.update_host_idle(state, [], start)
    end = start + dt.timedelta(days=4)
    for step in range(200):
        now = end + step * 30 * MINUTE
        idle = monitor.update_host_idle(state, [], now)
        assert idle == [(start, end)]
    assert len(state.activity) < 100
    assert monitor.idle_overlap(idle, start, now) == end - start


def test_stopped_collection_with_running_checker_is_abnormal(world: World) -> None:
    world.healthy(kst(21, 12))
    for step in range(6):
        world.check(kst(21, 12) + step * 30 * MINUTE)
    for name in (CHZZK, STEAM_CCU, STEAM_PRICE):
        assert world.view(name)["host_idle_seconds"] == 0
        assert world.view(name)["reason"] == "NO_RECENT_RUN"
    # Elapsed deadlines differ, so price follows in its own alert.
    assert len(world.alerts) == 2


# AC-11 ------------------------------------------------------------------------------------


def test_backlog_opens_a_bounded_number_of_runs(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = kst(21, 12)
    world.healthy(now, skip=(STEAM_CCU,))
    for index in range(2000):
        status = "hard_failure" if index % 7 else "success"
        world.ccu(now - (5 + 30 * index) * MINUTE, status=status)
    opened: list[Path] = []
    original = monitor.read_json_artifact

    def counting(path: Path) -> Any:
        if path.name == "result.json" and "ccu-30m" in path.parts:
            opened.append(path)
        return original(path)

    monkeypatch.setattr(monitor, "read_json_artifact", counting)
    world.check(now)
    assert len(opened) == len(set(opened)) == 50
    assert sum(table == "fact_steam_ccu_30m" for table, _ in world.db.queries) == 1
    assert world.alerts == []

    opened.clear()
    world.check(now + 5 * MINUTE)
    assert opened == []

    # A long checker outage: the backlog is bounded again and only the present is reported.
    world.db.queries.clear()
    for index in range(1, 200):
        world.ccu(now + 30 * index * MINUTE)
    later = now + 199 * 30 * MINUTE + 5 * MINUTE
    world.healthy(later, skip=(STEAM_CCU,))
    world.check(later)
    assert len(opened) == 50
    assert sum(table == "fact_steam_ccu_30m" for table, _ in world.db.queries) == 1
    assert world.verdict(STEAM_CCU) == NORMAL
    assert world.messages(STEAM_CCU) == []


def test_failure_count_survives_the_retained_window(world: World) -> None:
    start = kst(1, 12)
    world.ccu(start)
    for index in range(1, 121):
        world.ccu(start + 30 * index * MINUTE, status="hard_failure")
        if index % 40 == 0:
            now = start + (30 * index + 5) * MINUTE
            world.healthy(now, skip=(STEAM_CCU,))
            world.check(now)
            assert world.view(STEAM_CCU)["consecutive_failures"] == index
            assert world.view(STEAM_CCU)["last_loaded_at"] is not None


# AC-12, AC-13 -----------------------------------------------------------------------------


def break_ccu(world: World, now: dt.datetime) -> None:
    world.healthy(now)
    world.db.absent = {"fact_steam_ccu_30m"}


@pytest.mark.parametrize(
    ("status", "attempts"), [(500, 3), (503, 3), (429, 3), (400, 1), (403, 1), (302, 1)]
)
def test_failed_alert_is_retried_by_the_next_check(
    world: World, status: int, attempts: int
) -> None:
    now = kst(21, 12)
    break_ccu(world, now)
    world.ntfy = lambda: httpx.Response(status)
    assert world.check(now) == 0
    assert len(world.requests) == attempts + 1
    assert world.heartbeats == 1
    assert "알림: 실패" in world.output
    assert "미전송 알림 있음" in world.status(now)

    world.ntfy = lambda: httpx.Response(200)
    world.check(now + 5 * MINUTE)
    world.check(now + 10 * MINUTE)
    assert len(world.alerts) == 1
    assert "미전송 알림 있음" not in world.status(now + 10 * MINUTE)


def test_network_error_is_retried_within_the_check(world: World) -> None:
    now = kst(21, 12)
    break_ccu(world, now)
    outcomes = iter([httpx.ConnectError(SECRET_ERROR), httpx.ReadTimeout(SECRET_ERROR), None])

    def respond() -> httpx.Response:
        if (error := next(outcomes)) is not None:
            raise error
        return httpx.Response(200)

    world.ntfy = respond
    world.check(now)
    assert len(world.alerts) == 1


def test_undelivered_outage_that_recovered_is_only_recorded(world: World) -> None:
    now = kst(21, 12)
    world.healthy(now)
    world.check(now)
    world.ccu(now + 2 * MINUTE)
    world.db.absent = {"fact_steam_ccu_30m"}
    world.ntfy = lambda: httpx.Response(500)
    world.check(now + 5 * MINUTE)
    world.db.absent = set()
    world.ntfy = lambda: httpx.Response(200)
    world.check(now + 10 * MINUTE)
    assert world.alerts == []
    (recovery,) = [line for line in world.lines("transitions.jsonl") if "unnotified_outage" in line]
    assert (recovery["target"], recovery["to"]["verdict"]) == (STEAM_CCU, NORMAL)


def test_first_normal_is_silent_and_first_abnormal_is_sent(world: World) -> None:
    now = kst(21, 12)
    break_ccu(world, now)
    world.check(now)
    assert [alert["title"] for alert in world.alerts] == ["PMTS 수집 이상: steam-ccu"]


def test_changes_in_one_check_share_one_message(world: World) -> None:
    now = kst(21, 12)
    world.healthy(now)
    world.db.absent = {"fact_steam_ccu_30m", "fact_steam_price_1h"}
    world.check(now)
    assert len(world.alerts) == 1
    assert len(world.alerts[0]["message"].splitlines()) == 2
    world.price(now + MINUTE)
    world.db.absent = {"fact_steam_ccu_30m"}
    world.check(now + 5 * MINUTE)
    assert world.alerts[1]["message"].startswith("steam-price 복구")


def test_heartbeat_has_no_body_and_two_attempts(world: World) -> None:
    now = kst(21, 12)
    world.healthy(now)
    world.heartbeat = lambda: httpx.Response(500)
    assert world.check(now) == 0
    assert [str(request.url) for request in world.requests] == [SECRET_HEARTBEAT] * 2
    assert all(request.content == b"" for request in world.requests)


@pytest.mark.parametrize("name", ["state.json", "latest.json", "transitions.jsonl"])
def test_unsaved_state_sends_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    now = kst(21, 12)
    break_ccu(world, now)
    original = os.replace

    def failing(source: Any, target: Any) -> None:
        if Path(target).name == name:
            raise OSError(f"{SECRET_ERROR} {target}")
        original(source, target)

    monkeypatch.setattr(monitor.os, "replace", failing)
    assert world.check(now) == 1
    assert world.requests == []
    assert SECRET_ERROR not in world.output


def test_unexpected_error_is_reported_by_class_only(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    def explode(*args: object, **kwargs: object) -> None:
        raise RuntimeError(SECRET_ERROR)

    monkeypatch.setattr(monitor, "run_check", explode)
    assert world.check(kst(21, 12)) == 1
    assert world.requests == []
    assert world.output.strip() == "점검 실패: RuntimeError"


@pytest.mark.parametrize(
    "content",
    ["", "{", "[]", "{}", '{"version": 1, "subjects": {}}', "valid-but-wrong-verdict"],
)
def test_broken_state_restarts_without_stopping(world: World, content: str) -> None:
    now = kst(21, 12)
    world.healthy(now)
    world.check(now)
    state_path = world.state_dir / "state.json"
    if content == "valid-but-wrong-verdict":
        payload = json.loads(state_path.read_text(encoding="utf-8"))
        payload["subjects"][CHZZK]["settled"] = "fine"
        content = json.dumps(payload)
    state_path.write_text(content, encoding="utf-8")
    assert world.check(now + 5 * MINUTE) == 0
    assert world.heartbeats == 2
    assert world.verdict(STEAM_CCU) == NORMAL
    events = [line["cause"] for line in world.lines("transitions.jsonl") if "event" in line]
    assert events == ["missing", "corrupt"]
    assert "상태 파일 없음 또는 손상" in world.output


def test_state_round_trips(world: World) -> None:
    now = kst(21, 15)
    world.healthy(kst(21, 12))
    world.check(kst(21, 12))
    world.chzzk_failed(kst(21, 14, 50))
    world.check(now)
    state, reset = monitor.load_state(world.state_dir)
    assert reset is None
    assert monitor.decode_state(json.loads(json.dumps(monitor.encode_state(state)))) == state


# AC-14 ------------------------------------------------------------------------------------


def test_reason_changes_are_recorded_without_a_new_alert(world: World) -> None:
    world.chzzk(kst(21, 12))
    world.marker.unlink()
    now = kst(21, 13, 20)
    world.healthy(now, skip=(CHZZK,))
    # Collections of the other targets keep the host visibly active.
    for minutes in range(0, 80, 20):
        world.ccu(kst(21, 12) + minutes * MINUTE)
    world.check(now)
    assert world.view(CHZZK)["reason"] == "MARKER_MISSING"
    world.marker.touch()
    for minutes in (25, 40):
        world.chzzk_failed(kst(21, 13) + minutes * MINUTE)
    world.check(kst(21, 13, 45))
    assert world.view(CHZZK)["reason"] == "AUTH"
    assert len(world.messages(CHZZK)) == 1
    reasons = [
        line["to"]["reason"]
        for line in world.lines("transitions.jsonl")
        if line.get("target") == CHZZK
    ]
    assert reasons == ["MARKER_MISSING", "AUTH"]


def test_retention_limits(world: World) -> None:
    now = kst(31, 12)
    world.healthy(now)
    world.state_dir.mkdir()
    for day in (1, 2):
        (world.state_dir / f"history-200105{day:02}.jsonl").write_text("{}\n", encoding="utf-8")
    old = "".join(json.dumps({"n": index}) + "\n" for index in range(1500))
    (world.state_dir / "transitions.jsonl").write_text(old, encoding="utf-8")
    world.check(now)
    assert [path.name for path in sorted(world.state_dir.glob("history-*"))] == [
        "history-20010502.jsonl",
        "history-20010531.jsonl",
    ]
    transitions = world.lines("transitions.jsonl")
    assert len(transitions) == 1000
    assert transitions[-1]["target"] == OBSERVATION


def test_private_permissions(world: World) -> None:
    now = kst(21, 12)
    world.healthy(now)
    previous = os.umask(0)
    try:
        world.check(now)
    finally:
        os.umask(previous)
    assert stat.S_IMODE(world.state_dir.stat().st_mode) == 0o700
    files = list(world.state_dir.iterdir())
    assert {"state.json", "latest.json", "transitions.jsonl"} <= {path.name for path in files}
    assert {stat.S_IMODE(path.stat().st_mode) for path in files} == {0o600}


def test_status_marks_old_results(world: World) -> None:
    now = kst(21, 12)
    world.healthy(now)
    world.check(now)
    fresh = world.status(now + 45 * MINUTE)
    assert fresh.splitlines()[0] == "관측 시각: 2001-05-21 12:00:00 KST"
    assert "[steam-ccu] 정상" in fresh
    assert "최근 적재: gold 98 (98.0%)" in fresh
    for other in (now + 46 * MINUTE, now - 10 * MINUTE):
        stale = world.status(other)
        assert stale.startswith("오래된 결과")
        assert "정상" not in stale


def test_status_is_read_only(world: World) -> None:
    assert "점검 결과 없음" in world.status(kst(21, 12))
    assert not world.state_dir.exists()
    world.healthy(kst(21, 12))
    world.check(kst(21, 12))
    before = {path: path.read_bytes() for path in world.state_dir.iterdir()}
    requests, queries = len(world.requests), len(world.db.queries)
    world.status(kst(21, 12, 5))
    assert {path: path.read_bytes() for path in world.state_dir.iterdir()} == before
    assert (len(world.requests), len(world.db.queries)) == (requests, queries)


# AC-15 and command contract ---------------------------------------------------------------


def test_secrets_never_reach_outputs(world: World, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.NOTSET)
    world.healthy(kst(21, 12))
    collected = []

    def step(now: dt.datetime) -> None:
        world.check(now)
        collected.append(world.output)
        collected.append(world.status(now))

    step(kst(21, 12))
    world.db.down = True
    for minutes in (30, 60, 90):
        world.chzzk_failed(kst(21, 11, 55) + minutes * MINUTE)
        world.ccu(kst(21, 11, 55) + minutes * MINUTE, status="hard_failure")
        step(kst(21, 12) + minutes * MINUTE)
    world.price(kst(21, 13, 31))
    world.ntfy = lambda: (_ for _ in ()).throw(httpx.ConnectError(SECRET_ERROR))
    world.heartbeat = lambda: (_ for _ in ()).throw(httpx.ConnectError(SECRET_ERROR))
    step(kst(21, 13, 35))
    assert world.alerts

    stored = [path.read_text(encoding="utf-8") for path in world.state_dir.iterdir()]
    sent = [alert["title"] + alert["message"] for alert in world.alerts]
    everything = "\n".join([*collected, *stored, *sent, caplog.text])
    assert "OperationalError" in caplog.text
    assert "ConnectError" in caplog.text
    for secret in (
        SECRET_TOPIC,
        SECRET_HEARTBEAT,
        "SECRET-HEARTBEAT-MARK",
        SECRET_PASSWORD,
        SECRET_ERROR,
        SECRET_PATH,
        "db.invalid",
    ):
        assert secret not in everything


def test_dry_run_reads_without_storing_or_sending(world: World) -> None:
    now = kst(21, 12)
    break_ccu(world, now)
    assert world.check(now, "--dry-run") == 0
    assert "[steam-ccu] 이상" in world.output
    assert not world.state_dir.exists()
    assert world.requests == []


def test_concurrent_check_exits_75(world: World) -> None:
    now = kst(21, 12)
    world.healthy(now)
    world.check(now)
    before = (world.state_dir / "latest.json").read_bytes()
    with (world.state_dir / "monitor.lock").open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        assert world.check(now + 5 * MINUTE) == 75
    assert (world.state_dir / "latest.json").read_bytes() == before
    assert world.heartbeats == 1


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("PMTS_MONITOR_NTFY_TOPIC", None),
        ("PMTS_MONITOR_NTFY_TOPIC", "SECRET/TOPIC"),
        ("PMTS_MONITOR_HEARTBEAT_URL", None),
        ("PMTS_MONITOR_HEARTBEAT_URL", "SECRET-not-a-url"),
        ("POSTGRES_PASSWORD", None),
    ],
)
def test_configuration_errors_exit_2(
    world: World, monkeypatch: pytest.MonkeyPatch, name: str, value: str | None
) -> None:
    if value is None:
        monkeypatch.delenv(name)
    else:
        monkeypatch.setenv(name, value)
    assert world.check(kst(21, 12)) == 2
    assert name in world.output
    assert "SECRET" not in world.output
    assert world.requests == []
    assert not world.state_dir.exists()


def test_argument_errors_do_not_echo_values(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as raised:
        monitor.run_cli(["status", "--state-dir", "x", SECRET_PATH])
    assert raised.value.code == 2
    assert SECRET_PATH not in capsys.readouterr().err
