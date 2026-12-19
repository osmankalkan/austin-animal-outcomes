"""
Milestone M7 — Training Table Builder (`src/build_training.py`).

Builds the STRICT `train_stay_los` training table exclusively from the M6
serving layer (`fact_stay`, `dim_animal`, `dim_date`, `fact_daily_species`)
inside a single atomic SQLite transaction (DROP + CREATE + INSERT).

Rules enforced:
- Reads ONLY from M6 serving tables (`fact_stay`, `dim_animal`, `dim_date`,
  `fact_daily_species`). Never reads M2/M3 tables or `data/raw/`.
- Connects via `src.db.connect(..., create=False)` so a missing database
  raises FileNotFoundError instead of creating an empty SQLite file.
- Computes all time-lagged features on calendar dates (`date(..., '-1 day')`
  and `[date(..., '-7 day'), date(..., '-1 day')]`), never row-offset `LAG()`.
- Excludes all post-intake / post-outcome leakage columns (`outcome_at`,
  `outcome_date_key`, `outcome_status`, `spayed_neutered`, `is_adopted`,
  `is_long_stay_14d`).
- Every runtime value reaches SQL through `?` or `:name` placeholders (zero SQL
  string formatting anywhere).
"""

from __future__ import annotations

import argparse
from pathlib import Path
import sqlite3
import sys
import time

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from src.db import connect, get_db_path, get_run_time  # noqa: E402

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

REQUIRED_SERVING_TABLES = (
    "fact_stay",
    "dim_animal",
    "dim_date",
    "fact_daily_species",
)

# ---------------------------------------------------------------------------
# Static SQL Statements (zero string formatting; grain declared on DDL)
# ---------------------------------------------------------------------------

SELECT_REQUIRED_TABLES_SQL = """
SELECT name
FROM sqlite_master
WHERE type = 'table'
  AND name IN (?, ?, ?, ?);
"""

DROP_TRAIN_STAY_LOS_SQL = "DROP TABLE IF EXISTS train_stay_los;"

CREATE_TRAIN_STAY_LOS_SQL = """
-- Grain: One row per valid completed shelter stay in fact_stay with all features computed as of the intake timestamp.
CREATE TABLE train_stay_los (
    animal_key                INTEGER NOT NULL,
    intake_at                 TEXT    NOT NULL,
    intake_date_key           INTEGER NOT NULL,
    intake_local_date         TEXT    NOT NULL,
    feature_as_of_date        TEXT    NOT NULL,
    animal_type               TEXT    NOT NULL,
    life_stage                TEXT    NOT NULL,
    sex                       TEXT,
    primary_breed             TEXT,
    intake_type               TEXT    NOT NULL,
    intake_health             TEXT,
    age_at_intake_days        REAL    CHECK (age_at_intake_days IS NULL OR age_at_intake_days >= 0.0),
    season                    TEXT    NOT NULL,
    weekday                   TEXT    NOT NULL,
    is_weekend                INTEGER NOT NULL CHECK (is_weekend IN (0, 1)),
    is_holiday                INTEGER NOT NULL CHECK (is_holiday IN (0, 1)),
    prior_stay_count          INTEGER NOT NULL CHECK (prior_stay_count >= 0),
    prior_7d_species_intakes  INTEGER NOT NULL CHECK (prior_7d_species_intakes >= 0),
    target_los_days           REAL    NOT NULL CHECK (target_los_days >= 0.0),
    PRIMARY KEY (animal_key, intake_at)
) STRICT;
"""

INSERT_TRAIN_STAY_LOS_SQL = """
WITH daily_with_date AS (
    SELECT
        d2.local_date,
        fds.animal_type,
        fds.intake_count
    FROM fact_daily_species AS fds
    JOIN dim_date AS d2 ON d2.date_key = fds.date_key
),
rolling_7d AS (
    SELECT
        d_ref.date_key,
        sp.animal_type,
        COALESCE(SUM(dw.intake_count), 0) AS prior_7d_species_intakes
    FROM dim_date AS d_ref
    CROSS JOIN (SELECT DISTINCT animal_type FROM dim_animal) AS sp
    LEFT JOIN daily_with_date AS dw
        ON dw.animal_type = sp.animal_type
       AND dw.local_date >= date(d_ref.local_date, '-7 day')
       AND dw.local_date <= date(d_ref.local_date, '-1 day')
    GROUP BY d_ref.date_key, sp.animal_type
)
INSERT INTO train_stay_los (
    animal_key,
    intake_at,
    intake_date_key,
    intake_local_date,
    feature_as_of_date,
    animal_type,
    life_stage,
    sex,
    primary_breed,
    intake_type,
    intake_health,
    age_at_intake_days,
    season,
    weekday,
    is_weekend,
    is_holiday,
    prior_stay_count,
    prior_7d_species_intakes,
    target_los_days
)
SELECT
    f.animal_key,
    f.intake_at,
    f.intake_date_key,
    d.local_date AS intake_local_date,
    date(d.local_date, '-1 day') AS feature_as_of_date,
    a.animal_type,
    a.life_stage,
    a.sex,
    a.primary_breed,
    f.intake_type,
    f.intake_health,
    CASE
        WHEN a.date_of_birth IS NOT NULL
         AND (julianday(d.local_date) - julianday(a.date_of_birth)) >= 0.0
        THEN ROUND(julianday(d.local_date) - julianday(a.date_of_birth), 4)
        ELSE NULL
    END AS age_at_intake_days,
    d.season,
    d.weekday,
    d.is_weekend,
    d.is_holiday,
    (
        SELECT COUNT(*)
        FROM fact_stay AS prev
        WHERE prev.animal_key = f.animal_key
          AND prev.intake_at < f.intake_at
    ) AS prior_stay_count,
    COALESCE(r7.prior_7d_species_intakes, 0) AS prior_7d_species_intakes,
    f.length_of_stay_days AS target_los_days
FROM fact_stay AS f
JOIN dim_animal AS a ON a.animal_key = f.animal_key
JOIN dim_date AS d ON d.date_key = f.intake_date_key
LEFT JOIN rolling_7d AS r7
    ON r7.date_key = f.intake_date_key
   AND r7.animal_type = a.animal_type
WHERE f.is_valid_stay = 1
  AND f.is_completed = 1
  AND f.length_of_stay_days IS NOT NULL
ORDER BY f.animal_key, f.intake_at;
"""

SELECT_SUMMARY_SQL = """
SELECT
    COUNT(*),
    MIN(intake_local_date),
    MAX(intake_local_date)
FROM train_stay_los;
"""


class TrainingBuildError(Exception):
    """Raised when serving prerequisites or build invariants fail."""


def build_training(
    db_path: str | Path | None = None,
    run_time: str | None = None,
    quiet: bool = False,
) -> dict:
    """
    Rebuilds `train_stay_los` atomically from the M6 serving layer tables.
    Returns row count, date span, and elapsed seconds; raises on any error.
    """
    resolved_run_time = get_run_time(run_time)
    started = time.time()

    con = connect(db_path, create=False)
    try:
        present = {
            row[0]
            for row in con.execute(
                SELECT_REQUIRED_TABLES_SQL, REQUIRED_SERVING_TABLES
            ).fetchall()
        }
        missing = [t for t in REQUIRED_SERVING_TABLES if t not in present]
        if missing:
            raise TrainingBuildError(
                f"Missing required M6 serving table(s): {', '.join(missing)}. "
                "Run `python src/build_serving.py` first."
            )

        con.isolation_level = None
        con.execute("BEGIN IMMEDIATE")
        try:
            con.execute(DROP_TRAIN_STAY_LOS_SQL)
            con.execute(CREATE_TRAIN_STAY_LOS_SQL)
            con.execute(INSERT_TRAIN_STAY_LOS_SQL)
            n_rows, min_date, max_date = con.execute(SELECT_SUMMARY_SQL).fetchone()
            con.execute("COMMIT")
        except Exception:
            if con.in_transaction:
                con.execute("ROLLBACK")
            raise
    finally:
        con.close()

    elapsed = round(time.time() - started, 2)
    date_range = f"{min_date}..{max_date}" if min_date and max_date else "empty"
    result = {
        "db_path": Path(db_path) if db_path else get_db_path(),
        "run_time": resolved_run_time,
        "rows": int(n_rows),
        "min_date": min_date,
        "max_date": max_date,
        "seconds": elapsed,
    }
    if not quiet:
        print(f"STATUS: OK | train_stay_los={n_rows} | range={date_range}")
    return result


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Build the M7 STRICT training table train_stay_los from M6 serving tables."
    )
    parser.add_argument(
        "--db",
        default=None,
        help="Optional SQLite database path (defaults to DB_PATH or data/austin_animals.db).",
    )
    parser.add_argument(
        "--run-time",
        default=None,
        help="Optional ISO 8601 UTC pipeline run timestamp (defaults to PIPELINE_RUN_TIME or current UTC).",
    )
    return parser


def main() -> int:
    parser = build_arg_parser()
    args = parser.parse_args()
    try:
        build_training(db_path=args.db, run_time=args.run_time)
        return 0
    except Exception as exc:
        print(f"TRAINING BUILD FAILED: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
