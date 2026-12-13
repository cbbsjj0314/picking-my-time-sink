from __future__ import annotations

from pathlib import Path

import duckdb
import pytest

VIEW_PATH = Path("sql/postgres/024_srv_game_explore_period_metrics.sql")


def test_explore_view_pins_active_universe_and_metric_anchors() -> None:
    sql = VIEW_PATH.read_text(encoding="utf-8").lower()

    assert "create or replace view srv_game_explore_period_metrics" in sql
    assert "from tracked_game as tg" in sql
    assert "where tg.is_active = true" in sql
    assert "select max(bucket_date) as anchor_date" in sql
    assert "from agg_steam_ccu_daily" in sql
    assert (
        "raw_ccu_distinct_buckets as (\n"
        "    select distinct bucket_time from fact_steam_ccu_30m\n"
        ")" in sql
    )
    assert "raw_ccu_complete_dates as" in sql
    assert "select (bucket_time at time zone 'asia/seoul')::date as bucket_date" in sql
    assert "from raw_ccu_distinct_buckets" in sql
    assert "group by (bucket_time at time zone 'asia/seoul')::date" in sql
    assert "having count(*) = 48" in sql
    assert "select max(bucket_date) as anchor_date" in sql
    assert "from raw_ccu_complete_dates" in sql
    assert "select max((bucket_time at time zone 'asia/seoul')::date) as anchor_date" not in sql
    assert "from fact_steam_ccu_30m" in sql
    assert "select max(snapshot_date) as anchor_date" in sql
    assert "from fact_steam_reviews_daily" in sql


def test_explore_view_requires_full_7d_ccu_windows() -> None:
    sql = VIEW_PATH.read_text(encoding="utf-8").lower()

    assert "ca.anchor_date - 6" in sql
    assert "ca.anchor_date - 13" in sql
    assert "ca.anchor_date - 7" in sql
    assert "count(agg.bucket_date) filter" in sql
    assert ") = 7" in sql
    assert "period_avg_ccu_7d" in sql
    assert "period_peak_ccu_7d" in sql
    assert "delta_period_avg_ccu_7d_pct" in sql
    assert "previous_period_avg_ccu_7d <= 0.0" in sql
    assert "previous_period_peak_ccu_7d <= 0" in sql


def test_explore_view_uses_strict_raw_30m_player_hours_windows() -> None:
    sql = VIEW_PATH.read_text(encoding="utf-8").lower()

    assert "raw_ccu_anchor" in sql
    assert "raw_ccu_complete_dates" in sql
    assert "select min(bucket_time) as first_bucket, max(bucket_time) as last_bucket" in sql
    assert (
        "from raw_ccu_distinct_buckets\n"
        "        where (bucket_time at time zone 'asia/seoul')::date\n"
        "            between rca.anchor_date - 13 and rca.anchor_date\n"
        "    ) as bounds"
    ) in sql
    assert "raw_ccu_window_samples as materialized (" in sql
    assert "left join fact_steam_ccu_30m as raw_ccu" in sql
    assert "raw_ccu.bucket_time between bounds.first_bucket and bounds.last_bucket" in sql
    assert (
        "left join raw_ccu_window_samples as raw_ccu\n"
        "        on raw_ccu.canonical_game_id = ag.canonical_game_id\n"
        "    group by ag.canonical_game_id\n"
    ) in sql
    assert "raw_ccu.ccu::double precision * 0.5" in sql
    assert "between rca.anchor_date - 6 and rca.anchor_date" in sql
    assert "between rca.anchor_date - 13 and rca.anchor_date - 7" in sql
    assert "count(raw_ccu.bucket_time) filter" in sql
    assert "selected_raw_bucket_count = 336" in sql
    assert "previous_raw_bucket_count != 336" in sql
    assert "observed_player_hours_7d" in sql
    assert "estimated_player_hours_7d_observed_bucket_count" in sql
    assert "estimated_player_hours_7d_expected_bucket_count" in sql
    assert "estimated_player_hours_7d_coverage_ratio" in sql
    assert "least(1.0, greatest(0.0" in sql
    assert "estimated_player_hours_7d" in sql
    assert "delta_estimated_player_hours_7d_abs" in sql
    assert "delta_estimated_player_hours_7d_pct" in sql
    assert "previous_observed_player_hours_7d <= 0.0" in sql
    assert "avg_ccu * 24" not in sql
    assert "avg_ccu) * 24" not in sql
    assert "* 24 * 7" not in sql


def test_explore_view_uses_review_boundary_snapshots_without_gap_fill() -> None:
    sql = VIEW_PATH.read_text(encoding="utf-8").lower()

    assert "current_reviews.snapshot_date = ra.anchor_date" in sql
    assert "boundary_7d.snapshot_date = ra.anchor_date - 7" in sql
    assert "boundary_14d.snapshot_date = ra.anchor_date - 14" in sql
    assert "boundary_30d.snapshot_date = ra.anchor_date - 30" in sql
    assert "boundary_60d.snapshot_date = ra.anchor_date - 60" in sql
    assert "total_reviews - boundary_7d_total_reviews < 0" in sql
    assert "boundary_7d_total_reviews - boundary_14d_total_reviews < 0" in sql
    assert "boundary_30d_total_reviews - boundary_60d_total_reviews < 0" in sql
    assert "positive_added_7d > reviews_added_7d" in sql
    assert "previous_positive_added_7d > previous_reviews_added_7d" in sql
    assert "positive_added_30d > reviews_added_30d" in sql
    assert "previous_positive_added_30d > previous_reviews_added_30d" in sql
    assert "period_positive_ratio_7d" in sql
    assert "period_positive_ratio_30d" in sql
    assert "delta_reviews_added_7d_abs" in sql
    assert "delta_reviews_added_7d_pct" in sql
    assert "delta_period_positive_ratio_7d_pp" in sql
    assert "delta_reviews_added_30d_abs" in sql
    assert "delta_reviews_added_30d_pct" in sql
    assert "delta_period_positive_ratio_30d_pp" in sql
    assert "previous_reviews_added_7d <= 0" in sql
    assert "previous_reviews_added_30d <= 0" in sql


def test_explore_view_keeps_top_selling_out_of_explore_contract() -> None:
    sql = VIEW_PATH.read_text(encoding="utf-8").lower()

    assert "srv_game_latest_ccu" in sql
    assert "srv_game_latest_price" in sql
    assert "srv_rank_latest_kr_top_selling" not in sql
    assert "fact_steam_rank_daily" not in sql


@pytest.fixture
def db():
    with duckdb.connect(":memory:") as conn:
        conn.execute("""
            SET TimeZone = 'UTC';
            CREATE TABLE dim_game (canonical_game_id BIGINT, canonical_name TEXT);
            CREATE TABLE tracked_game (
                canonical_game_id BIGINT, is_active BOOLEAN, priority INTEGER, sources TEXT[]
            );
            CREATE TABLE game_external_id (canonical_game_id BIGINT, external_id TEXT, source TEXT);
            CREATE TABLE agg_steam_ccu_daily (
                canonical_game_id BIGINT, bucket_date DATE, avg_ccu DOUBLE, peak_ccu INTEGER
            );
            CREATE TABLE fact_steam_ccu_30m (
                canonical_game_id BIGINT, bucket_time TIMESTAMPTZ, ccu INTEGER,
                collected_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (canonical_game_id, bucket_time)
            );
            CREATE TABLE fact_steam_reviews_daily (
                canonical_game_id BIGINT, snapshot_date DATE, total_reviews INTEGER,
                total_positive INTEGER, total_negative INTEGER, positive_ratio DOUBLE
            );
            CREATE TABLE srv_game_latest_price (
                canonical_game_id BIGINT, bucket_time TIMESTAMPTZ, region TEXT, currency_code TEXT,
                initial_price_minor INTEGER, final_price_minor INTEGER, discount_percent INTEGER,
                is_free BOOLEAN
            );
            INSERT INTO dim_game VALUES (1, 'Game A'), (2, 'Game B'), (3, 'Game C'),
                (4, 'Inactive A'), (5, 'Inactive B');
            INSERT INTO tracked_game VALUES (1, TRUE, 1, ['steam']), (2, TRUE, 1, ['steam']),
                (3, TRUE, 1, ['steam']), (4, FALSE, 1, ['steam']), (5, FALSE, 1, ['steam']);
        """)
        conn.execute(VIEW_PATH.with_name("020_srv_game_latest_ccu.sql").read_text(encoding="utf-8"))
        conn.execute(VIEW_PATH.read_text(encoding="utf-8"))
        yield conn


def player_hours(db):
    return db.execute("""
        SELECT canonical_game_id, observed_player_hours_7d,
            estimated_player_hours_7d_observed_bucket_count,
            estimated_player_hours_7d_expected_bucket_count,
            estimated_player_hours_7d_coverage_ratio, estimated_player_hours_7d,
            delta_estimated_player_hours_7d_abs, delta_estimated_player_hours_7d_pct
        FROM srv_game_explore_period_metrics
        ORDER BY canonical_game_id
    """).fetchall()


def test_raw_anchor_requires_exactly_48_global_distinct_buckets(db) -> None:
    db.execute("""
        INSERT INTO fact_steam_ccu_30m (canonical_game_id, bucket_time, ccu) VALUES
            (1, TIMESTAMPTZ '1988-10-02 00:00:00+10', 4),
            (1, TIMESTAMPTZ '2000-01-01 00:00:00+09', 1000);
        -- This KST day lasted 25 hours. These are 49 aligned, distinct buckets.
        INSERT INTO fact_steam_ccu_30m (canonical_game_id, bucket_time, ccu)
        SELECT 1, TIMESTAMPTZ '1988-10-09 00:00:00+10' + n * INTERVAL '30 minutes', 1000
        FROM range(49) AS buckets(n);
    """)
    assert db.execute("""
        SELECT COUNT(DISTINCT bucket_time)
        FROM fact_steam_ccu_30m
        WHERE (bucket_time AT TIME ZONE 'Asia/Seoul')::DATE = DATE '1988-10-09'
    """).fetchone() == (49,)
    missing = (None, 0, 336, 0.0, None, None, None)
    assert player_hours(db) == [(1, *missing), (2, *missing), (3, *missing)]

    db.execute("""
        INSERT INTO fact_steam_ccu_30m (canonical_game_id, bucket_time, ccu)
        SELECT game_id, TIMESTAMPTZ '1988-10-08 00:00:00+10' + n * INTERVAL '30 minutes', 10
        FROM range(48) AS buckets(n)
        CROSS JOIN (VALUES (4), (5)) AS games(game_id)
        WHERE (game_id = 4 AND n <= 24) OR (game_id = 5 AND n >= 23);
    """)
    assert player_hours(db) == [
        (1, 2.0, 1, 336, pytest.approx(1 / 336), None, None, None),
        (2, *missing),
        (3, *missing),
    ]


def test_raw_windows_keep_kst_boundaries_and_strict_coverage(db) -> None:
    db.execute("""
        INSERT INTO fact_steam_ccu_30m (canonical_game_id, bucket_time, ccu)
        SELECT game_id, TIMESTAMPTZ '2026-01-01 00:00:00+09' + n * INTERVAL '30 minutes',
            CASE WHEN n < 336 THEN 2 ELSE 6 END
        FROM range(672) AS buckets(n)
        CROSS JOIN (VALUES (1), (2), (3)) AS games(game_id)
        WHERE (game_id != 2 OR n != 336) AND (game_id != 3 OR n != 335);
        INSERT INTO fact_steam_ccu_30m (canonical_game_id, bucket_time, ccu) VALUES
            (1, TIMESTAMPTZ '2025-12-31 23:30:00+09', 1000),
            (1, TIMESTAMPTZ '2026-01-15 00:00:00+09', 1000);
    """)
    assert player_hours(db) == [
        (1, 1008.0, 336, 336, 1.0, 1008.0, 672.0, 200.0),
        (2, 1005.0, 335, 336, pytest.approx(335 / 336), None, None, None),
        (3, 1008.0, 336, 336, 1.0, 1008.0, None, None),
    ]


def test_latest_ccu_lookup_is_correlated_by_game() -> None:
    sql = " ".join(VIEW_PATH.read_text(encoding="utf-8").lower().split())
    assert (
        "left join lateral ( "
        "select bucket_time, latest_ccu, prev_day_same_bucket_ccu, delta_ccu_day "
        "from srv_game_latest_ccu as current_value "
        "where current_value.canonical_game_id = ag.canonical_game_id "
        "limit 1 ) as latest_ccu on true"
    ) in sql


def test_latest_ccu_keeps_active_games_and_exact_previous_bucket(db) -> None:
    db.execute("""
        INSERT INTO fact_steam_ccu_30m (canonical_game_id, bucket_time, ccu) VALUES
            (1, TIMESTAMPTZ '2026-01-01 12:00:00+09', 8),
            (1, TIMESTAMPTZ '2026-01-01 12:30:00+09', 99),
            (1, TIMESTAMPTZ '2026-01-02 12:00:00+09', 6),
            (2, TIMESTAMPTZ '2026-01-02 12:30:00+09', 0),
            (2, TIMESTAMPTZ '2026-01-03 12:30:00+09', 5),
            (4, TIMESTAMPTZ '2026-01-04 12:30:00+09', 100);
    """)

    def latest():
        return db.execute("""
            SELECT canonical_game_id, (ccu_bucket_time AT TIME ZONE 'Asia/Seoul')::VARCHAR,
                current_ccu, current_delta_ccu_abs, current_delta_ccu_pct, current_ccu_missing_flag
            FROM srv_game_explore_period_metrics
            ORDER BY canonical_game_id
        """).fetchall()

    assert latest() == [
        (1, "2026-01-02 12:00:00", 6, -2, -25.0, False),
        (2, "2026-01-03 12:30:00", 5, 5, None, False),
        (3, None, None, None, None, True),
    ]
    db.execute("""
        INSERT INTO fact_steam_ccu_30m (canonical_game_id, bucket_time, ccu) VALUES
            (1, TIMESTAMPTZ '2026-01-03 12:30:00+09', 0);
    """)
    assert latest()[0] == (1, "2026-01-03 12:30:00", 0, None, None, True)
