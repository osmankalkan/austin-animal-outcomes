"""
Milestone M6 — Star Schema Serving Layer Builder (`src/build_serving.py`).

Builds the four STRICT serving-layer tables from the M3 cleaned tables inside
a single atomic SQLite transaction (DROP + CREATE + INSERT + CREATE INDEX):
    1. dim_date
    2. dim_animal (Type 1)
    3. fact_stay
    4. fact_daily_species

Rules enforced:
- Reads ONLY from M3 cleaned tables (`animals_clean`, `intakes_clean`,
  `outcomes_clean`). Never touches M2 raw tables or `data/raw/`.
- Connects through `src.db.connect(..., create=False)` so a missing database
  raises FileNotFoundError instead of creating an empty SQLite file.
- Every CREATE TABLE statement declares its single-sentence grain in a comment.
- Non-additive metrics are stored with their additive numerator/denominator parts.
- Rules (quality flags, America/Chicago local clock, coverage indicator
  `is_valid_day`) are applied once in the build without silently dropping rows.
- Every runtime value reaches SQL through `?` or `:name` placeholders (zero SQL
  string formatting anywhere).
"""

from __future__ import annotations

import argparse
from datetime import date, datetime, timedelta, timezone, tzinfo
from pathlib import Path
import sqlite3
import sys
import time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from src.db import connect, get_db_path, get_run_time  # noqa: E402

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

AUSTIN_TZ_NAME = "America/Chicago"
REQUIRED_SOURCE_TABLES = ("animals_clean", "intakes_clean", "outcomes_clean")
SERVING_TABLES_DROP_ORDER = ("fact_daily_species", "fact_stay", "dim_animal", "dim_date")
WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


class _USCentralFallbackTZ(tzinfo):
    """Pure-Python US Central DST fallback used only if IANA tzdata is absent."""

    @staticmethod
    def _dst_bounds_utc(year: int) -> tuple[datetime, datetime]:
        mar1 = date(year, 3, 1)
        mar_first_sun = 1 + (6 - mar1.weekday()) % 7
        mar_second_sun = mar_first_sun + 7
        dst_start = datetime(year, 3, mar_second_sun, 8, 0, 0, tzinfo=timezone.utc)

        nov1 = date(year, 11, 1)
        nov_first_sun = 1 + (6 - nov1.weekday()) % 7
        dst_end = datetime(year, 11, nov_first_sun, 7, 0, 0, tzinfo=timezone.utc)
        return dst_start, dst_end

    def fromutc(self, dt: datetime) -> datetime:
        utc_dt = dt.replace(tzinfo=timezone.utc)
        start, end = self._dst_bounds_utc(utc_dt.year)
        offset = timedelta(hours=-5) if start <= utc_dt < end else timedelta(hours=-6)
        return (dt + offset).replace(tzinfo=self)

    def utcoffset(self, dt: datetime | None) -> timedelta:
        if dt is None:
            return timedelta(hours=-6)
        start_local = self._dst_bounds_utc(dt.year)[0].replace(tzinfo=None) - timedelta(hours=6)
        end_local = self._dst_bounds_utc(dt.year)[1].replace(tzinfo=None) - timedelta(hours=5)
        naive = dt.replace(tzinfo=None)
        return timedelta(hours=-5) if start_local <= naive < end_local else timedelta(hours=-6)

    def dst(self, dt: datetime | None) -> timedelta:
        return timedelta(hours=1) if self.utcoffset(dt) == timedelta(hours=-5) else timedelta(0)

    def tzname(self, dt: datetime | None) -> str:
        return "CDT" if self.utcoffset(dt) == timedelta(hours=-5) else "CST"


def get_austin_tz() -> tzinfo:
    """Returns ZoneInfo('America/Chicago'), falling back to US Central DST rules."""
    try:
        return ZoneInfo(AUSTIN_TZ_NAME)
    except ZoneInfoNotFoundError:
        return _USCentralFallbackTZ()


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    """Returns the n-th (1-based) occurrence of `weekday` (0=Mon..6=Sun) in month."""
    first = date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + timedelta(days=offset + (n - 1) * 7)


def _last_weekday(year: int, month: int, weekday: int) -> date:
    """Returns the last occurrence of `weekday` (0=Mon..6=Sun) in month."""
    next_month = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
    last_day = next_month - timedelta(days=1)
    offset = (last_day.weekday() - weekday) % 7
    return last_day - timedelta(days=offset)


def us_holidays_for_year(year: int) -> dict[date, str]:
    """Returns US/Austin shelter-relevant calendar holidays for a given year."""
    thanksgiving = _nth_weekday(year, 11, 3, 4)  # 4th Thursday in November
    return {
        date(year, 1, 1): "New Year's Day",
        _nth_weekday(year, 1, 0, 3): "MLK Day",
        _nth_weekday(year, 2, 0, 3): "Presidents' Day",
        _last_weekday(year, 5, 0): "Memorial Day",
        date(year, 6, 19): "Juneteenth",
        date(year, 7, 4): "Independence Day",
        _nth_weekday(year, 9, 0, 1): "Labor Day",
        date(year, 11, 11): "Veterans Day",
        thanksgiving: "Thanksgiving Day",
        thanksgiving + timedelta(days=1): "Day after Thanksgiving",
        date(year, 12, 24): "Christmas Eve",
        date(year, 12, 25): "Christmas Day",
    }


def season_for_month(month: int) -> str:
    """Maps calendar month to Austin Animal Center seasonal domain labels."""
    if month in (12, 1, 2):
        return "Winter"
    if month in (3, 4, 5):
        return "Spring_Kitten"
    if month in (6, 7, 8):
        return "Summer_Peak"
    return "Fall"


def utc_iso_to_local_date(ts_iso: str, austin_tz: tzinfo) -> date:
    """Converts a canonical ISO 8601 UTC timestamp (`...Z`) to Austin local date."""
    dt_utc = datetime.strptime(ts_iso, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    return dt_utc.astimezone(austin_tz).date()


def date_to_key(d: date) -> int:
    """Converts a Python date to integer surrogate YYYYMMDD key."""
    return d.year * 10000 + d.month * 100 + d.day


# ---------------------------------------------------------------------------
# Static SQL Statements (zero string formatting; every DDL declares its grain)
# ---------------------------------------------------------------------------

SELECT_REQUIRED_TABLES_SQL = """
SELECT name
FROM sqlite_master
WHERE type = 'table'
  AND name IN (?, ?, ?);
"""

DROP_STATEMENTS = {
    "fact_daily_species": "DROP TABLE IF EXISTS fact_daily_species;",
    "fact_stay": "DROP TABLE IF EXISTS fact_stay;",
    "dim_animal": "DROP TABLE IF EXISTS dim_animal;",
    "dim_date": "DROP TABLE IF EXISTS dim_date;",
}

CREATE_DIM_DATE_SQL = """
-- Grain: One row per Austin local calendar date (America/Chicago) covering the full intake and outcome date range.
CREATE TABLE dim_date (
    date_key        INTEGER PRIMARY KEY,
    local_date      TEXT    NOT NULL UNIQUE,
    year            INTEGER NOT NULL,
    month           INTEGER NOT NULL,
    day             INTEGER NOT NULL,
    weekday         TEXT    NOT NULL CHECK (weekday IN ('Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun')),
    is_weekend      INTEGER NOT NULL CHECK (is_weekend IN (0, 1)),
    is_holiday      INTEGER NOT NULL CHECK (is_holiday IN (0, 1)),
    holiday_name    TEXT,
    is_working_day  INTEGER NOT NULL CHECK (is_working_day IN (0, 1)),
    season          TEXT    NOT NULL CHECK (season IN ('Winter', 'Spring_Kitten', 'Summer_Peak', 'Fall'))
) STRICT;
"""

CREATE_DIM_ANIMAL_SQL = """
-- Grain: One row per unique animal in animals_clean.
CREATE TABLE dim_animal (
    animal_key       INTEGER PRIMARY KEY,
    animal_id        TEXT    NOT NULL UNIQUE,
    animal_type      TEXT    NOT NULL,
    life_stage       TEXT    NOT NULL,
    sex              TEXT,
    primary_breed    TEXT,
    primary_color    TEXT,
    secondary_color  TEXT,
    date_of_birth    TEXT
) STRICT;
"""

CREATE_FACT_STAY_SQL = """
-- Grain: One row per shelter stay in intakes_clean, paired with its primary outcome from outcomes_clean (excluding duplicate_exit_for_stay rows).
CREATE TABLE fact_stay (
    animal_key           INTEGER NOT NULL REFERENCES dim_animal(animal_key),
    intake_at            TEXT    NOT NULL,
    intake_date_key      INTEGER NOT NULL REFERENCES dim_date(date_key),
    outcome_at           TEXT,
    outcome_date_key     INTEGER REFERENCES dim_date(date_key),
    intake_type          TEXT    NOT NULL,
    intake_health        TEXT,
    outcome_status       TEXT,
    spayed_neutered      TEXT,
    stay_count           INTEGER NOT NULL CHECK (stay_count = 1),
    is_completed         INTEGER NOT NULL CHECK (is_completed IN (0, 1)),
    is_valid_stay        INTEGER NOT NULL CHECK (is_valid_stay IN (0, 1)),
    is_adopted           INTEGER NOT NULL CHECK (is_adopted IN (0, 1)),
    is_long_stay_14d     INTEGER NOT NULL CHECK (is_long_stay_14d IN (0, 1)),
    length_of_stay_days  REAL    CHECK (length_of_stay_days IS NULL OR length_of_stay_days >= 0.0),
    PRIMARY KEY (animal_key, intake_at)
) STRICT;
"""

CREATE_FACT_DAILY_SPECIES_SQL = """
-- Grain: One row per canonical animal_type per Austin local intake date that has at least one intake in fact_stay.
CREATE TABLE fact_daily_species (
    date_key               INTEGER NOT NULL REFERENCES dim_date(date_key),
    animal_type            TEXT    NOT NULL,
    intake_count           INTEGER NOT NULL,
    valid_completed_count  INTEGER NOT NULL,
    adopted_count          INTEGER NOT NULL,
    long_stay_14d_count    INTEGER NOT NULL,
    los_days_sum           REAL    NOT NULL,
    is_valid_day           INTEGER NOT NULL CHECK (is_valid_day IN (0, 1)),
    PRIMARY KEY (date_key, animal_type)
) STRICT;
"""

CREATE_INDEX_FACT_STAY_INTAKE_DATE_SQL = """
CREATE INDEX idx_fact_stay_intake_date ON fact_stay (intake_date_key);
"""

INSERT_DIM_DATE_SQL = """
INSERT INTO dim_date (
    date_key, local_date, year, month, day, weekday,
    is_weekend, is_holiday, holiday_name, is_working_day, season
) VALUES (
    :date_key, :local_date, :year, :month, :day, :weekday,
    :is_weekend, :is_holiday, :holiday_name, :is_working_day, :season
);
"""

INSERT_DIM_ANIMAL_FROM_CLEAN_SQL = """
INSERT INTO dim_animal (
    animal_key, animal_id, animal_type, life_stage, sex,
    primary_breed, primary_color, secondary_color, date_of_birth
)
SELECT
    animal_key,
    animal_id,
    animal_type,
    life_stage,
    sex,
    primary_breed,
    primary_color,
    secondary_color,
    date_of_birth
FROM animals_clean
ORDER BY animal_key;
"""

SELECT_CLEAN_STAYS_SQL = """
SELECT
    i.animal_key,
    i.intake_at,
    i.intake_type,
    i.intake_health,
    i.stay_sequence_flag,
    o.outcome_at,
    o.outcome_status,
    o.spayed_neutered,
    o.length_of_stay_days,
    o.days_in_shelter_flag
FROM intakes_clean AS i
LEFT JOIN outcomes_clean AS o
    ON o.animal_key = i.animal_key
   AND o.intake_at  = i.intake_at
   AND o.days_in_shelter_flag <> 'duplicate_exit_for_stay'
ORDER BY i.animal_key, i.intake_at;
"""

INSERT_FACT_STAY_SQL = """
INSERT INTO fact_stay (
    animal_key, intake_at, intake_date_key, outcome_at, outcome_date_key,
    intake_type, intake_health, outcome_status, spayed_neutered,
    stay_count, is_completed, is_valid_stay, is_adopted, is_long_stay_14d,
    length_of_stay_days
) VALUES (
    :animal_key, :intake_at, :intake_date_key, :outcome_at, :outcome_date_key,
    :intake_type, :intake_health, :outcome_status, :spayed_neutered,
    :stay_count, :is_completed, :is_valid_stay, :is_adopted, :is_long_stay_14d,
    :length_of_stay_days
);
"""

SELECT_FACT_STAY_DATE_BOUNDS_SQL = """
SELECT MIN(intake_date_key), MAX(intake_date_key)
FROM fact_stay;
"""

INSERT_FACT_DAILY_SPECIES_SQL = """
INSERT INTO fact_daily_species (
    date_key, animal_type, intake_count, valid_completed_count,
    adopted_count, long_stay_14d_count, los_days_sum, is_valid_day
)
SELECT
    f.intake_date_key AS date_key,
    a.animal_type AS animal_type,
    SUM(f.stay_count) AS intake_count,
    SUM(CASE WHEN f.is_valid_stay = 1 AND f.is_completed = 1 THEN 1 ELSE 0 END) AS valid_completed_count,
    SUM(CASE WHEN f.is_valid_stay = 1 AND f.is_completed = 1 AND f.is_adopted = 1 THEN 1 ELSE 0 END) AS adopted_count,
    SUM(CASE WHEN f.is_valid_stay = 1 AND f.is_completed = 1 AND f.is_long_stay_14d = 1 THEN 1 ELSE 0 END) AS long_stay_14d_count,
    SUM(CASE WHEN f.is_valid_stay = 1 AND f.is_completed = 1 THEN COALESCE(f.length_of_stay_days, 0.0) ELSE 0.0 END) AS los_days_sum,
    CASE
        WHEN f.intake_date_key > :min_date_key AND f.intake_date_key < :max_date_key THEN 1
        ELSE 0
    END AS is_valid_day
FROM fact_stay AS f
JOIN dim_animal AS a ON a.animal_key = f.animal_key
GROUP BY f.intake_date_key, a.animal_type
ORDER BY f.intake_date_key, a.animal_type;
"""

COUNT_SERVING_SQL = {
    "dim_date": "SELECT COUNT(*) FROM dim_date;",
    "dim_animal": "SELECT COUNT(*) FROM dim_animal;",
    "fact_stay": "SELECT COUNT(*) FROM fact_stay;",
    "fact_daily_species": "SELECT COUNT(*) FROM fact_daily_species;",
}


class ServingBuildError(Exception):
    """Raised when prerequisites or integrity checks fail while building serving tables."""


def _build_dim_date_rows(min_day: date | None, max_day: date | None) -> list[dict]:
    """Generates contiguous calendar rows between min_day and max_day inclusive."""
    if min_day is None or max_day is None:
        return []
    holidays: dict[date, str] = {}
    for yr in range(min_day.year, max_day.year + 1):
        holidays.update(us_holidays_for_year(yr))

    rows: list[dict] = []
    cur = min_day
    while cur <= max_day:
        is_weekend = 1 if cur.weekday() >= 5 else 0
        holiday_name = holidays.get(cur)
        is_holiday = 1 if holiday_name is not None else 0
        is_working_day = 1 if (not is_weekend and not is_holiday) else 0
        rows.append({
            "date_key": date_to_key(cur),
            "local_date": cur.isoformat(),
            "year": cur.year,
            "month": cur.month,
            "day": cur.day,
            "weekday": WEEKDAYS[cur.weekday()],
            "is_weekend": is_weekend,
            "is_holiday": is_holiday,
            "holiday_name": holiday_name,
            "is_working_day": is_working_day,
            "season": season_for_month(cur.month),
        })
        cur += timedelta(days=1)
    return rows


def _prepare_stay_rows_and_date_bounds(
    raw_stays: list[tuple],
    austin_tz: tzinfo,
) -> tuple[list[dict], date | None, date | None]:
    """Converts clean stays to fact_stay rows and tracks min/max Austin local dates."""
    fact_rows: list[dict] = []
    min_local_day: date | None = None
    max_local_day: date | None = None

    for (
        animal_key,
        intake_at,
        intake_type,
        intake_health,
        stay_sequence_flag,
        outcome_at,
        outcome_status,
        spayed_neutered,
        length_of_stay_days,
        days_in_shelter_flag,
    ) in raw_stays:
        intake_local_day = utc_iso_to_local_date(intake_at, austin_tz)
        if min_local_day is None or intake_local_day < min_local_day:
            min_local_day = intake_local_day
        if max_local_day is None or intake_local_day > max_local_day:
            max_local_day = intake_local_day

        if outcome_at is not None:
            outcome_local_day = utc_iso_to_local_date(outcome_at, austin_tz)
            if outcome_local_day < min_local_day:
                min_local_day = outcome_local_day
            if outcome_local_day > max_local_day:
                max_local_day = outcome_local_day
            outcome_date_key: int | None = date_to_key(outcome_local_day)
            is_completed = 1
        else:
            outcome_date_key = None
            is_completed = 0

        is_valid_stay = 1 if (
            stay_sequence_flag == "ok"
            and (outcome_at is None or days_in_shelter_flag in ("ok", "unusual_high_stay"))
        ) else 0

        los_clean = (
            float(length_of_stay_days)
            if (is_valid_stay == 1 and is_completed == 1 and length_of_stay_days is not None)
            else None
        )
        is_adopted = 1 if outcome_status == "Adopted" else 0
        is_long_stay_14d = 1 if (los_clean is not None and los_clean > 14.0) else 0

        fact_rows.append({
            "animal_key": animal_key,
            "intake_at": intake_at,
            "intake_date_key": date_to_key(intake_local_day),
            "outcome_at": outcome_at,
            "outcome_date_key": outcome_date_key,
            "intake_type": intake_type,
            "intake_health": intake_health,
            "outcome_status": outcome_status,
            "spayed_neutered": spayed_neutered,
            "stay_count": 1,
            "is_completed": is_completed,
            "is_valid_stay": is_valid_stay,
            "is_adopted": is_adopted,
            "is_long_stay_14d": is_long_stay_14d,
            "length_of_stay_days": los_clean,
        })

    return fact_rows, min_local_day, max_local_day


def _populate_serving_layer_in_tx(con: sqlite3.Connection) -> dict[str, int]:
    """Drops, recreates, populates, and indexes all 4 serving tables inside active tx."""
    austin_tz = get_austin_tz()
    raw_stays = con.execute(SELECT_CLEAN_STAYS_SQL).fetchall()
    fact_rows, min_local_day, max_local_day = _prepare_stay_rows_and_date_bounds(
        raw_stays, austin_tz
    )
    date_rows = _build_dim_date_rows(min_local_day, max_local_day)

    for tbl in SERVING_TABLES_DROP_ORDER:
        con.execute(DROP_STATEMENTS[tbl])

    con.execute(CREATE_DIM_DATE_SQL)
    con.execute(CREATE_DIM_ANIMAL_SQL)
    con.execute(CREATE_FACT_STAY_SQL)
    con.execute(CREATE_FACT_DAILY_SPECIES_SQL)

    if date_rows:
        con.executemany(INSERT_DIM_DATE_SQL, date_rows)
    con.execute(INSERT_DIM_ANIMAL_FROM_CLEAN_SQL)
    if fact_rows:
        con.executemany(INSERT_FACT_STAY_SQL, fact_rows)

    min_dk, max_dk = con.execute(SELECT_FACT_STAY_DATE_BOUNDS_SQL).fetchone()
    if min_dk is not None and max_dk is not None:
        con.execute(
            INSERT_FACT_DAILY_SPECIES_SQL,
            {"min_date_key": min_dk, "max_date_key": max_dk},
        )

    # Create post-INSERT serving index so bulk load avoids incremental B-tree overhead.
    con.execute(CREATE_INDEX_FACT_STAY_INTAKE_DATE_SQL)

    fk_violations = con.execute("PRAGMA foreign_key_check").fetchall()
    if fk_violations:
        raise ServingBuildError(f"Foreign key violations in serving layer: {fk_violations[:5]}")

    return {
        tbl: con.execute(sql).fetchone()[0]
        for tbl, sql in COUNT_SERVING_SQL.items()
    }


def build_serving(
    db_path: str | Path | None = None,
    run_time: str | None = None,
    quiet: bool = False,
) -> dict:
    """
    Rebuilds the star schema serving layer atomically from M3 cleaned tables.
    Returns build counts and duration; raises on any error.
    """
    resolved_run_time = get_run_time(run_time)
    started = time.time()

    con = connect(db_path, create=False)
    try:
        present = {
            row[0]
            for row in con.execute(
                SELECT_REQUIRED_TABLES_SQL, REQUIRED_SOURCE_TABLES
            ).fetchall()
        }
        missing = [t for t in REQUIRED_SOURCE_TABLES if t not in present]
        if missing:
            raise ServingBuildError(
                f"Missing required M3 cleaned table(s): {', '.join(missing)}. Run `python src/clean.py` first."
            )

        # Manage transaction explicitly so DDL + DML execute atomically in one transaction.
        con.isolation_level = None
        con.execute("BEGIN IMMEDIATE")
        try:
            counts = _populate_serving_layer_in_tx(con)
            con.execute("COMMIT")
        except Exception:
            if con.in_transaction:
                con.execute("ROLLBACK")
            raise
    finally:
        con.close()

    elapsed = round(time.time() - started, 2)
    result = {
        "db_path": Path(db_path) if db_path else get_db_path(),
        "run_time": resolved_run_time,
        "counts": counts,
        "seconds": elapsed,
    }
    if not quiet:
        print(
            f"STATUS: OK | dim_date={counts['dim_date']} | dim_animal={counts['dim_animal']} "
            f"| fact_stay={counts['fact_stay']} | fact_daily_species={counts['fact_daily_species']}"
        )
    return result


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Build the M6 star schema serving layer from M3 cleaned tables."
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
        build_serving(db_path=args.db, run_time=args.run_time)
        return 0
    except Exception as exc:
        print(f"SERVING BUILD FAILED: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
