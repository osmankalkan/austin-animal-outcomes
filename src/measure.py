"""
Milestone M6 — Read-Only Physical Design Measurement Script (`src/measure.py`).

Reproduces every physical-design number quoted in `docs/design.md`:
- Default mode (`python src/measure.py`): strictly read-only (`mode=ro`,
  `PRAGMA query_only = ON`) against `data/austin_animals.db`. Prints SQLite
  version, database file size, row counts for all tables, non-auto indexes,
  daily growth rate and 100x projection, and EXPLAIN QUERY PLAN + median of
  5 runs (after 1 warm-up) for Q1..Q4 against the serving layer.
- Benchmark mode (`python src/measure.py --benchmark`): runs on temporary
  copies inside `tempfile.TemporaryDirectory()` (never touches the live DB)
  to measure:
    1. Index cost for `idx_fact_stay_intake_date` (plan, query time, build
       time, and VACUUMed DB file size with vs. without the index).
    2. Synthetic 100x scale test of `fact_stay` (~2M rows) in a scratch DB.
"""

from __future__ import annotations

import argparse
from datetime import date, timedelta
from pathlib import Path
import shutil
import sqlite3
import statistics
import sys
import tempfile
import time

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from src.build_serving import build_serving  # noqa: E402
from src.db import get_db_path  # noqa: E402

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# ---------------------------------------------------------------------------
# Serving-Layer Benchmark Queries (matching docs/design.md Section 1)
# ---------------------------------------------------------------------------
QUERIES: dict[str, str] = {
    "Q1 Species and life-stage LOS and adoption": """
        SELECT
            a.animal_type,
            a.life_stage,
            COUNT(*) AS n_stays,
            ROUND(SUM(f.length_of_stay_days) / COUNT(*), 2) AS mean_los_days,
            ROUND(100.0 * SUM(f.is_adopted) / COUNT(*), 2) AS adoption_rate_pct,
            ROUND(100.0 * SUM(f.is_long_stay_14d) / COUNT(*), 2) AS long_stay_14d_pct
        FROM fact_stay AS f
        JOIN dim_animal AS a ON a.animal_key = f.animal_key
        WHERE f.is_valid_stay = 1
          AND f.is_completed = 1
        GROUP BY a.animal_type, a.life_stage
        ORDER BY n_stays DESC;
    """,
    "Q2 Daily calendar, holiday, and season patterns": """
        SELECT
            d.season,
            d.is_holiday,
            d.is_weekend,
            f.animal_type,
            COUNT(*) AS n_days,
            SUM(f.intake_count) AS total_intakes,
            ROUND(SUM(f.los_days_sum) / NULLIF(SUM(f.valid_completed_count), 0), 2) AS mean_los_days,
            ROUND(100.0 * SUM(f.adopted_count) / NULLIF(SUM(f.valid_completed_count), 0), 2) AS adoption_rate_pct
        FROM fact_daily_species AS f
        JOIN dim_date AS d ON d.date_key = f.date_key
        WHERE f.is_valid_day = 1
          AND f.animal_type IN ('Cat', 'Dog')
        GROUP BY d.season, d.is_holiday, d.is_weekend, f.animal_type
        ORDER BY d.season, d.is_holiday, d.is_weekend, f.animal_type;
    """,
    "Q3 Intake channel and sterilization comparison": """
        SELECT
            a.animal_type,
            a.life_stage,
            f.intake_type,
            f.spayed_neutered,
            COUNT(*) AS n_stays,
            ROUND(SUM(f.length_of_stay_days) / COUNT(*), 2) AS mean_los_days,
            ROUND(100.0 * SUM(f.is_adopted) / COUNT(*), 2) AS adoption_rate_pct
        FROM fact_stay AS f
        JOIN dim_animal AS a ON a.animal_key = f.animal_key
        WHERE f.is_valid_stay = 1
          AND f.is_completed = 1
          AND a.animal_type IN ('Cat', 'Dog')
        GROUP BY a.animal_type, a.life_stage, f.intake_type, f.spayed_neutered
        ORDER BY a.animal_type, a.life_stage, n_stays DESC;
    """,
    "Q4 M7 recent cohort extract (last 30d window via intake_date_key)": """
        SELECT
            f.animal_key,
            f.intake_date_key,
            a.animal_type,
            a.life_stage,
            a.sex,
            f.intake_type,
            f.intake_health,
            d.season,
            d.weekday,
            d.is_weekend,
            d.is_holiday,
            f.is_adopted,
            f.is_long_stay_14d,
            f.length_of_stay_days
        FROM fact_stay AS f
        JOIN dim_animal AS a ON a.animal_key = f.animal_key
        JOIN dim_date AS d ON d.date_key = f.intake_date_key
        WHERE f.intake_date_key >= 20261101
          AND f.is_valid_stay = 1
          AND f.is_completed = 1
        ORDER BY f.intake_date_key, f.animal_key;
    """,
}

# Fixed allow-list of known tables so row-count queries never format arbitrary values.
STATIC_COUNT_SQL: dict[str, str] = {
    "animals": "SELECT COUNT(*) FROM animals;",
    "animals_clean": "SELECT COUNT(*) FROM animals_clean;",
    "dim_animal": "SELECT COUNT(*) FROM dim_animal;",
    "dim_date": "SELECT COUNT(*) FROM dim_date;",
    "fact_daily_species": "SELECT COUNT(*) FROM fact_daily_species;",
    "fact_stay": "SELECT COUNT(*) FROM fact_stay;",
    "intakes": "SELECT COUNT(*) FROM intakes;",
    "intakes_clean": "SELECT COUNT(*) FROM intakes_clean;",
    "map_animal_type": "SELECT COUNT(*) FROM map_animal_type;",
    "map_intake_type": "SELECT COUNT(*) FROM map_intake_type;",
    "map_outcome_status": "SELECT COUNT(*) FROM map_outcome_status;",
    "outcomes": "SELECT COUNT(*) FROM outcomes;",
    "outcomes_clean": "SELECT COUNT(*) FROM outcomes_clean;",
    "quarantine": "SELECT COUNT(*) FROM quarantine;",
}

SQL_LIST_TABLES = """
SELECT name
FROM sqlite_master
WHERE type = 'table'
  AND name NOT LIKE 'sqlite_%'
ORDER BY name;
"""

SQL_LIST_INDEXES = """
SELECT name, tbl_name
FROM sqlite_master
WHERE type = 'index'
  AND sql IS NOT NULL
ORDER BY name;
"""

SQL_GROWTH_STATS = """
SELECT
    MIN(d.local_date) AS first_day,
    MAX(d.local_date) AS last_day,
    COUNT(DISTINCT f.date_key) AS active_days,
    SUM(f.intake_count) AS total_intakes
FROM fact_daily_species AS f
JOIN dim_date AS d ON d.date_key = f.date_key
WHERE f.is_valid_day = 1;
"""


def connect_readonly(db_path: Path) -> sqlite3.Connection:
    """Opens SQLite in strict read-only mode so measurement can never mutate data."""
    uri = f"file:{db_path.resolve().as_posix()}?mode=ro"
    con = sqlite3.connect(uri, uri=True)
    con.execute("PRAGMA query_only = ON;")
    return con


def explain_plan(con: sqlite3.Connection, sql: str) -> str:
    """Returns a single-line EXPLAIN QUERY PLAN summary for a static SQL query."""
    rows = con.execute("EXPLAIN QUERY PLAN " + sql).fetchall()
    return " | ".join(row[3] for row in rows)


def timed_median_ms(con: sqlite3.Connection, sql: str, n: int = 5) -> float:
    """Returns median execution time in milliseconds over `n` runs after 1 warm-up."""
    con.execute(sql).fetchall()
    runs: list[float] = []
    for _ in range(n):
        t0 = time.perf_counter()
        con.execute(sql).fetchall()
        runs.append((time.perf_counter() - t0) * 1000.0)
    return statistics.median(runs)


def measure_readonly(db_path: Path, n_runs: int = 5) -> int:
    """Runs all read-only physical design measurements and prints the report."""
    if not db_path.exists():
        print(f"measure: {db_path} not found", file=sys.stderr)
        return 1

    con = connect_readonly(db_path)
    try:
        size_mb = db_path.stat().st_size / 1e6
        print(f"SQLite {sqlite3.sqlite_version} | {db_path.name}: {size_mb:.2f} MB")

        tables = [row[0] for row in con.execute(SQL_LIST_TABLES).fetchall()]
        row_counts: dict[str, int] = {}
        for name in tables:
            count_sql = STATIC_COUNT_SQL.get(name)
            if count_sql is None:
                continue
            cnt = con.execute(count_sql).fetchone()[0]
            row_counts[name] = cnt
            print(f"  {name:28s} {cnt:>12,} rows")

        indexes = con.execute(SQL_LIST_INDEXES).fetchall()
        for idx_name, tbl_name in indexes:
            print(f"  index {idx_name} on {tbl_name}")

        if "fact_daily_species" in row_counts and "fact_stay" in row_counts:
            first_day, last_day, active_days, valid_intakes = con.execute(
                SQL_GROWTH_STATS
            ).fetchone()
            if active_days and active_days > 0:
                rows_per_day = valid_intakes / active_days
                current_stays = row_counts["fact_stay"]
                remaining_for_100x = current_stays * 99
                days_to_100x = remaining_for_100x / rows_per_day
                years_to_100x = days_to_100x / 365.25
                last_dt = date.fromisoformat(last_day)
                projected_year = int(last_dt.year + years_to_100x)
                print(
                    f"\nGrowth (valid days {first_day}..{last_day}, n={active_days}d): "
                    f"{rows_per_day:.2f} stays/day"
                )
                print(
                    f"100x projection for fact_stay ({current_stays:,} -> {current_stays * 100:,} rows): "
                    f"{days_to_100x:,.0f} days (~{years_to_100x:.1f} years, around year {projected_year})"
                )

        for label, sql in QUERIES.items():
            q_plan = explain_plan(con, sql)
            q_ms = timed_median_ms(con, sql, n=n_runs)
            print(f"\n{label}")
            print(f"  plan: {q_plan}")
            print(f"  time: {q_ms:.2f} ms (median of {n_runs})")
    finally:
        con.close()
    return 0


def run_benchmarks(db_path: Path, n_runs: int = 5) -> int:
    """Runs index-cost and synthetic 100x benchmarks on temporary copies."""
    if not db_path.exists():
        print(f"measure: {db_path} not found", file=sys.stderr)
        return 1

    print("\n" + "=" * 72)
    print("TEMPORARY-COPY BENCHMARKS (live database untouched)")
    print("=" * 72)

    q4_label = "Q4 M7 recent cohort extract (last 30d window via intake_date_key)"
    q4_sql = QUERIES[q4_label]
    q1_label = "Q1 Species and life-stage LOS and adoption"
    q1_sql = QUERIES[q1_label]

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_path = Path(tmpdir)

        # 1. Index cost: with vs. without idx_fact_stay_intake_date
        db_with = tmp_path / "with_index.db"
        shutil.copy2(db_path, db_with)
        t0 = time.perf_counter()
        build_serving(db_path=db_with, quiet=True)
        build_with_ms = (time.perf_counter() - t0) * 1000.0
        con_w = sqlite3.connect(db_with)
        con_w.execute("VACUUM;")
        plan_with = explain_plan(con_w, q4_sql)
        q4_with_ms = timed_median_ms(con_w, q4_sql, n=n_runs)
        con_w.close()
        size_with_mb = db_with.stat().st_size / 1e6

        db_without = tmp_path / "without_index.db"
        shutil.copy2(db_path, db_without)
        t0 = time.perf_counter()
        build_serving(db_path=db_without, quiet=True)
        con_wo = sqlite3.connect(db_without)
        con_wo.execute("DROP INDEX IF EXISTS idx_fact_stay_intake_date;")
        build_without_ms = (time.perf_counter() - t0) * 1000.0
        con_wo.execute("VACUUM;")
        plan_without = explain_plan(con_wo, q4_sql)
        q4_without_ms = timed_median_ms(con_wo, q4_sql, n=n_runs)
        con_wo.close()
        size_without_mb = db_without.stat().st_size / 1e6

        print("\n[1] Index Cost: idx_fact_stay_intake_date on fact_stay(intake_date_key)")
        print(f"  [no-index] plan: {plan_without}")
        print(f"             Q4 time: {q4_without_ms:.2f} ms | build: {build_without_ms:.1f} ms | size: {size_without_mb:.2f} MB")
        print(f"  [indexed ] plan: {plan_with}")
        print(f"             Q4 time: {q4_with_ms:.2f} ms | build: {build_with_ms:.1f} ms | size: {size_with_mb:.2f} MB")

        # 2. Synthetic 100x scale test of fact_stay in a scratch DB
        bench_db = tmp_path / "bench_100x.db"
        shutil.copy2(db_with, bench_db)
        con_b = sqlite3.connect(bench_db)
        con_b.execute("PRAGMA synchronous = OFF;")
        con_b.execute("PRAGMA journal_mode = MEMORY;")
        con_b.execute("DROP TABLE IF EXISTS fact_stay_100x;")
        con_b.execute("""
            CREATE TABLE fact_stay_100x (
                copy_id              INTEGER NOT NULL,
                animal_key           INTEGER NOT NULL,
                intake_at            TEXT    NOT NULL,
                intake_date_key      INTEGER NOT NULL,
                outcome_at           TEXT,
                outcome_date_key     INTEGER,
                intake_type          TEXT    NOT NULL,
                intake_health        TEXT,
                outcome_status       TEXT,
                spayed_neutered      TEXT,
                stay_count           INTEGER NOT NULL,
                is_completed         INTEGER NOT NULL,
                is_valid_stay        INTEGER NOT NULL,
                is_adopted           INTEGER NOT NULL,
                is_long_stay_14d     INTEGER NOT NULL,
                length_of_stay_days  REAL
            ) STRICT;
        """)
        t_gen = time.perf_counter()
        con_b.execute("""
            WITH RECURSIVE copies(c) AS (
                SELECT 1
                UNION ALL
                SELECT c + 1 FROM copies WHERE c < 100
            )
            INSERT INTO fact_stay_100x
            SELECT
                copies.c,
                f.animal_key, f.intake_at, f.intake_date_key, f.outcome_at,
                f.outcome_date_key, f.intake_type, f.intake_health,
                f.outcome_status, f.spayed_neutered, f.stay_count,
                f.is_completed, f.is_valid_stay, f.is_adopted,
                f.is_long_stay_14d, f.length_of_stay_days
            FROM fact_stay AS f
            CROSS JOIN copies;
        """)
        con_b.execute("CREATE INDEX idx_fact_stay_100x_intake_date ON fact_stay_100x (intake_date_key);")
        con_b.commit()
        gen_s = time.perf_counter() - t_gen

        rows_100x = con_b.execute("SELECT COUNT(*) FROM fact_stay_100x;").fetchone()[0]
        q1_100x_sql = q1_sql.replace("FROM fact_stay AS f", "FROM fact_stay_100x AS f")
        q4_100x_sql = q4_sql.replace("FROM fact_stay AS f", "FROM fact_stay_100x AS f")
        q1_100x_ms = timed_median_ms(con_b, q1_100x_sql, n=3)
        q4_100x_ms = timed_median_ms(con_b, q4_100x_sql, n=3)
        q4_100x_plan = explain_plan(con_b, q4_100x_sql)
        con_b.close()
        bench_size_mb = bench_db.stat().st_size / 1e6

        print(f"\n[2] Synthetic 100x Scale Test ({rows_100x:,} rows, scratch DB {bench_size_mb:.1f} MB, built in {gen_s:.2f}s)")
        print(f"  Q1 (full aggregation on 100x fact_stay): {q1_100x_ms:.2f} ms (median of 3)")
        print(f"  Q4 (indexed 30d slice on 100x fact_stay): {q4_100x_ms:.2f} ms (median of 3)")
        print(f"  Q4 100x plan: {q4_100x_plan}")

    return 0


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Read-only physical design measurements for M6 docs/design.md."
    )
    parser.add_argument(
        "--db",
        default=None,
        help="Optional SQLite database path (defaults to DB_PATH or data/austin_animals.db).",
    )
    parser.add_argument(
        "--runs",
        type=int,
        default=5,
        help="Number of timed runs per query after warm-up (default: 5).",
    )
    parser.add_argument(
        "--benchmark",
        action="store_true",
        help="Also run index-cost and synthetic 100x benchmarks on temporary DB copies.",
    )
    return parser


def main() -> int:
    args = build_arg_parser().parse_args()
    db_path = Path(args.db) if args.db else get_db_path()
    rc = measure_readonly(db_path, n_runs=args.runs)
    if rc != 0:
        return rc
    if args.benchmark:
        return run_benchmarks(db_path, n_runs=args.runs)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
