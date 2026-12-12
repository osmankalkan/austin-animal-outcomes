# Serving Layer Design — Austin Animal Center

## 1. The questions

Our serving layer answers four recurring questions about shelter length of stay (LOS), adoption outcomes, calendar patterns, and model features.

| # | Question | Asked how often, by whom | Rules the core query repeats |
|---|---|---|---|
| **Q1** | What are the mean length of stay, live adoption rate, and >14-day long-stay share for each canonical species and life stage? | Weekly, by shelter operations and M4/M7 reporting | Join `intakes_clean`, `animals_clean`, and `outcomes_clean`; exclude `duplicate_exit_for_stay`; filter `stay_sequence_flag = 'ok'` and `days_in_shelter_flag IN ('ok', 'unusual_high_stay')`; filter completed stays (`outcome_at IS NOT NULL`); repeat `CASE WHEN outcome_status = 'Adopted'` and `length_of_stay_days > 14.0`. |
| **Q2** | How do daily intake counts, mean length of stay, and adoption rates for Cats and Dogs change across Austin local seasons, weekends, and US holidays? | Weekly / monthly, by shelter staffing and capacity planners | Convert UTC `intake_at` to `America/Chicago` local date (DST-aware); compute season, weekend, and US/Austin holiday flags in SQL/Python; exclude first and last partial edge days (`is_valid_day = 0`); repeat all quality flag filters and numerator/denominator ratios. |
| **Q3** | Within Cat and Dog life stages, how do intake channel (`intake_type`) and spay/neuter status (`spayed_neutered`) compare on mean LOS and adoption rate? | Ad hoc and monthly, by shelter promotion and clinic teams | Join `intakes_clean`, `animals_clean`, and `outcomes_clean`; exclude `duplicate_exit_for_stay`; filter `stay_sequence_flag = 'ok'`, `days_in_shelter_flag IN ('ok', 'unusual_high_stay')`, `outcome_at IS NOT NULL`, and `animal_type IN ('Cat', 'Dog')`. |
| **Q4** | What is the clean recent 30-day cohort extract (intake-time animal, stay, and Austin local calendar features plus outcome targets) for M7 modelling? | Before each model training run, by the M7 modelling pipeline | Join all three M3 tables; filter valid completed stays; convert UTC `intake_at` to Austin local date, weekday, weekend, holiday, and season; derive binary targets `is_adopted` and `is_long_stay_14d`; filter by intake date window. |

### Core SQL queries (M3 cleaned layer)

Below is how each question must be written against the M3 core layer (`stays_clean_view`, which joins `intakes_clean`, `animals_clean`, and `outcomes_clean`). Notice how the same quality flags, target rules, and calendar logic repeat in every query.

**Q1 on M3 core (`stays_clean_view`):**
```sql
SELECT
    animal_type,
    life_stage,
    COUNT(*) AS n_stays,
    ROUND(SUM(length_of_stay_days) / COUNT(*), 2) AS mean_los_days,
    ROUND(100.0 * SUM(CASE WHEN outcome_status = 'Adopted' THEN 1 ELSE 0 END) / COUNT(*), 2) AS adoption_rate_pct,
    ROUND(100.0 * SUM(CASE WHEN length_of_stay_days > 14.0 THEN 1 ELSE 0 END) / COUNT(*), 2) AS long_stay_14d_pct
FROM stays_clean_view
WHERE outcome_at IS NOT NULL
  AND stay_sequence_flag = 'ok'
  AND days_in_shelter_flag IN ('ok', 'unusual_high_stay')
GROUP BY animal_type, life_stage
ORDER BY n_stays DESC;
```

**Q2 on M3 core (`stays_clean_view` — SQLite cannot compute DST-aware `America/Chicago` or US holidays natively, so core queries approximate with fixed offset `-6 hours` and hardcoded months):**
```sql
WITH local_stays AS (
    SELECT
        date(datetime(intake_at, '-6 hours')) AS approx_local_date,
        CAST(strftime('%m', datetime(intake_at, '-6 hours')) AS INTEGER) AS m,
        CAST(strftime('%w', datetime(intake_at, '-6 hours')) AS INTEGER) AS dow,
        animal_type,
        outcome_at,
        outcome_status,
        stay_sequence_flag,
        days_in_shelter_flag,
        length_of_stay_days
    FROM stays_clean_view
    WHERE animal_type IN ('Cat', 'Dog')
),
bounds AS (
    SELECT MIN(approx_local_date) AS min_d, MAX(approx_local_date) AS max_d
    FROM local_stays
)
SELECT
    CASE
        WHEN m IN (12, 1, 2) THEN 'Winter'
        WHEN m IN (3, 4, 5)  THEN 'Spring_Kitten'
        WHEN m IN (6, 7, 8)  THEN 'Summer_Peak'
        ELSE 'Fall'
    END AS season,
    CASE WHEN dow IN (0, 6) THEN 1 ELSE 0 END AS is_weekend,
    animal_type,
    COUNT(DISTINCT approx_local_date) AS n_days,
    COUNT(*) AS total_intakes,
    ROUND(
        SUM(CASE WHEN outcome_at IS NOT NULL AND stay_sequence_flag = 'ok'
                  AND days_in_shelter_flag IN ('ok', 'unusual_high_stay')
                 THEN length_of_stay_days ELSE 0.0 END)
        / NULLIF(SUM(CASE WHEN outcome_at IS NOT NULL AND stay_sequence_flag = 'ok'
                           AND days_in_shelter_flag IN ('ok', 'unusual_high_stay')
                          THEN 1 ELSE 0 END), 0),
        2
    ) AS mean_los_days,
    ROUND(
        100.0 * SUM(CASE WHEN outcome_at IS NOT NULL AND stay_sequence_flag = 'ok'
                          AND days_in_shelter_flag IN ('ok', 'unusual_high_stay')
                          AND outcome_status = 'Adopted'
                         THEN 1 ELSE 0 END)
        / NULLIF(SUM(CASE WHEN outcome_at IS NOT NULL AND stay_sequence_flag = 'ok'
                           AND days_in_shelter_flag IN ('ok', 'unusual_high_stay')
                          THEN 1 ELSE 0 END), 0),
        2
    ) AS adoption_rate_pct
FROM local_stays, bounds
WHERE approx_local_date > bounds.min_d
  AND approx_local_date < bounds.max_d
GROUP BY season, is_weekend, animal_type
ORDER BY season, is_weekend, animal_type;
```

**Q3 on M3 core (`stays_clean_view`):**
```sql
SELECT
    animal_type,
    life_stage,
    intake_type,
    spayed_neutered,
    COUNT(*) AS n_stays,
    ROUND(SUM(length_of_stay_days) / COUNT(*), 2) AS mean_los_days,
    ROUND(100.0 * SUM(CASE WHEN outcome_status = 'Adopted' THEN 1 ELSE 0 END) / COUNT(*), 2) AS adoption_rate_pct
FROM stays_clean_view
WHERE outcome_at IS NOT NULL
  AND stay_sequence_flag = 'ok'
  AND days_in_shelter_flag IN ('ok', 'unusual_high_stay')
  AND animal_type IN ('Cat', 'Dog')
GROUP BY animal_type, life_stage, intake_type, spayed_neutered
ORDER BY animal_type, life_stage, n_stays DESC;
```

**Q4 on M3 core (`stays_clean_view`):**
```sql
SELECT
    animal_key,
    date(datetime(intake_at, '-6 hours')) AS approx_local_date,
    animal_type,
    life_stage,
    sex,
    intake_type,
    intake_health,
    CASE WHEN outcome_status = 'Adopted' THEN 1 ELSE 0 END AS is_adopted,
    CASE WHEN length_of_stay_days > 14.0 THEN 1 ELSE 0 END AS is_long_stay_14d,
    length_of_stay_days
FROM stays_clean_view
WHERE intake_at >= '2026-11-01T00:00:00Z'
  AND outcome_at IS NOT NULL
  AND stay_sequence_flag = 'ok'
  AND days_in_shelter_flag IN ('ok', 'unusual_high_stay')
ORDER BY intake_at, animal_key;
```

---

## 2. The design

### Star schema diagram

```mermaid
erDiagram
    DIM_DATE ||--o{ FACT_STAY : "intake_date_key / outcome_date_key"
    DIM_ANIMAL ||--o{ FACT_STAY : "animal_key"
    DIM_DATE ||--o{ FACT_DAILY_SPECIES : "date_key"

    DIM_DATE {
        INTEGER date_key PK
        TEXT local_date UK
        INTEGER year
        INTEGER month
        INTEGER day
        TEXT weekday
        INTEGER is_weekend
        INTEGER is_holiday
        TEXT holiday_name
        INTEGER is_working_day
        TEXT season
    }

    DIM_ANIMAL {
        INTEGER animal_key PK
        TEXT animal_id UK
        TEXT animal_type
        TEXT life_stage
        TEXT sex
        TEXT primary_breed
        TEXT primary_color
        TEXT secondary_color
        TEXT date_of_birth
    }

    FACT_STAY {
        INTEGER animal_key PK, FK
        TEXT intake_at PK
        INTEGER intake_date_key FK
        TEXT outcome_at
        INTEGER outcome_date_key FK
        TEXT intake_type
        TEXT intake_health
        TEXT outcome_status
        TEXT spayed_neutered
        INTEGER stay_count
        INTEGER is_completed
        INTEGER is_valid_stay
        INTEGER is_adopted
        INTEGER is_long_stay_14d
        REAL length_of_stay_days
    }

    FACT_DAILY_SPECIES {
        INTEGER date_key PK, FK
        TEXT animal_type PK
        INTEGER intake_count
        INTEGER valid_completed_count
        INTEGER adopted_count
        INTEGER long_stay_14d_count
        REAL los_days_sum
        INTEGER is_valid_day
    }
```

### Tables and grain

Every table is `STRICT`, built in `src/build_serving.py`, and declares its exact single-sentence grain in its `CREATE TABLE` comment:

| Table | Role | Primary Key | Grain (exact match to `src/build_serving.py`) |
|---|---|---|---|
| `dim_date` | Conformed dimension | `date_key` (`YYYYMMDD`) | One row per Austin local calendar date (America/Chicago) covering the full intake and outcome date range. |
| `dim_animal` | Entity dimension (Type 1) | `animal_key` | One row per unique animal in animals_clean. |
| `fact_stay` | Transaction fact | `(animal_key, intake_at)` | One row per shelter stay in intakes_clean, paired with its primary outcome from outcomes_clean (excluding duplicate_exit_for_stay rows). |
| `fact_daily_species` | Daily summary fact | `(date_key, animal_type)` | One row per canonical animal_type per Austin local intake date that has at least one intake in fact_stay. |

### Additivity of measures

| Column | Table | Additivity | Stored with |
|---|---|---|---|
| `stay_count` | `fact_stay` | Additive | Always `1`; sums cleanly across any dimension |
| `is_completed` | `fact_stay` | Additive (0/1 indicator) | Sums to total completed stays |
| `is_valid_stay` | `fact_stay` | Additive (0/1 indicator) | Sums to valid stays passing M3 sequence and LOS flags |
| `is_adopted` | `fact_stay` | Additive (0/1 indicator) | Sums to adopted stays (numerator for adoption rate) |
| `is_long_stay_14d` | `fact_stay` | Additive (0/1 indicator) | Sums to stays >14 days (numerator for long-stay share) |
| `length_of_stay_days` | `fact_stay` | Additive (NULL for open/invalid stays) | Sums to total stay-days; divide by valid completed count for mean LOS |
| `intake_count` | `fact_daily_species` | Additive | Sums across dates and species to match `COUNT(*) FROM fact_stay` |
| `valid_completed_count` | `fact_daily_species` | Additive | Denominator for `mean_los_days`, `adoption_rate_pct`, and `long_stay_14d_pct` |
| `adopted_count` | `fact_daily_species` | Additive | Numerator for `adoption_rate_pct` |
| `long_stay_14d_count` | `fact_daily_species` | Additive | Numerator for `long_stay_14d_pct` |
| `los_days_sum` | `fact_daily_species` | Additive | Numerator for `mean_los_days` |
| `mean_los_days` *(derived)* | Query-time only | **Non-additive** | Never stored pre-averaged; computed as `SUM(los_days_sum) / NULLIF(SUM(valid_completed_count), 0)` |
| `adoption_rate_pct` *(derived)* | Query-time only | **Non-additive** | Never stored as a percentage; computed as `100.0 * SUM(adopted_count) / NULLIF(SUM(valid_completed_count), 0)` |

### Rules applied once in the build (`src/build_serving.py`)

1. **Quality flag consolidation (`is_valid_stay`):** A stay gets `is_valid_stay = 1` if `stay_sequence_flag = 'ok'` and either `outcome_at IS NULL` (open stay) or `days_in_shelter_flag IN ('ok', 'unusual_high_stay')`. Invalid stays are kept in `fact_stay` with `is_valid_stay = 0` and `length_of_stay_days = NULL` instead of being silently dropped.
2. **Austin local clock (`ZoneInfo("America/Chicago")`):** Every UTC `intake_at` and `outcome_at` timestamp is converted with DST-aware US Central rules into integer `YYYYMMDD` keys (`intake_date_key`, `outcome_date_key`) joined to `dim_date`.
3. **US/Austin holidays and shelter seasons:** `dim_date` precomputes `weekday`, `is_weekend`, `is_holiday`, `holiday_name`, `is_working_day`, and `season` (`Winter`, `Spring_Kitten`, `Summer_Peak`, `Fall`) once for every date in range.
4. **Edge-day coverage flag (`is_valid_day`):** In `fact_daily_species`, the first and last local intake dates are marked `is_valid_day = 0` because those edge days are partial. Rows are never deleted; queries simply filter `WHERE is_valid_day = 1`.
5. **Single atomic transaction:** `src/build_serving.py` runs `BEGIN IMMEDIATE`, drops and recreates all four serving tables, populates them, creates `idx_fact_stay_intake_date`, checks `PRAGMA foreign_key_check`, and commits once (`COMMIT` or full `ROLLBACK` on error).

### Star or not

We chose a **Star Schema** over a flat wide table or keeping only the M3 normalised tables:
- **Why not keep only M3 core tables:** Every query (Q1–Q4) had to repeat the same `LEFT JOIN` to exclude `duplicate_exit_for_stay`, repeat the same quality flag filters, and could not compute DST-aware `America/Chicago` dates or US holidays cleanly in plain SQLite SQL.
- **Why Star Schema fits our questions:** All four questions slice shelter stays by animal attributes (`dim_animal`) and Austin local calendar attributes (`dim_date`). Using `dim_date` as a **conformed dimension** shared by both `fact_stay` (stay-level grain) and `fact_daily_species` (daily summary grain) guarantees that both fact tables use the exact same local dates, holidays, and seasons without duplicating calendar columns on every stay row.

---

## 3. History

### Dimension attribute history (`dim_animal`)

All descriptive animal attributes in `dim_animal` use **SCD Type 1** (overwrite with the latest value from `animals_clean`). Attributes that legitimately change during a stay or across separate stays (`intake_type`, `intake_health`, `spayed_neutered`) are stored on the event row in `fact_stay`, not in `dim_animal`.

| Entity | Attribute | Type 1 / 2 | Why |
|---|---|---|---|
| `dim_animal` | `animal_type` | Type 1 | Canonical species is fixed for an animal; rare raw changes (`Dog`/`Puppy`, `Cat`/`Kitten`) are age-label fixes that `animals_clean` already maps to one canonical species. |
| `dim_animal` | `life_stage` | Type 1 | Derived from age at first intake (`<= 180` days vs `> 180` days). Changes only happen if `date_of_birth` is corrected after a vet exam, so the latest value is the accurate one. |
| `dim_animal` | `sex` | Type 1 | Biological sex does not change; transitions like `Unknown -> Male` or `Female -> Male` are staff corrections after physical examination. |
| `dim_animal` | `primary_breed` | Type 1 | Breed is a fixed physical trait; updates (e.g. `Domestic Medium Hair` -> `Domestic Shorthair`) are staff re-assessments, not real-world history. |
| `dim_animal` | `primary_color` | Type 1 | Coat colour does not change; edits (e.g. `Brown Tabby` -> `Grey Tabby`) are spelling or visual corrections. |
| `dim_animal` | `secondary_color` | Type 1 | Same as `primary_color`; zero changes observed across raw snapshots. |
| `dim_animal` | `date_of_birth` | Type 1 | Birth date is fixed; changes happen when shelter vets refine an estimated birth date after intake. Keeping old wrong estimates would hurt age-at-intake analysis. |

### Evidence of change

To verify whether animal attributes actually change across snapshots—and whether those changes are corrections or real history—we scanned all landed raw JSON files in `data/raw/` using the read-only Python check below:

```python
import json
from collections import defaultdict
from pathlib import Path

files = sorted(Path("data/raw").glob("*/*.json"))
fields = ("sex", "date_of_birth", "primary_breed", "primary_color", "secondary_color", "name", "type")
seen = {col: defaultdict(set) for col in fields}

for path in files:
    src = path.parent.name
    for r in json.loads(path.read_text(encoding="utf-8")):
        aid = (r.get("animal_id") or "").strip()
        if not aid:
            continue
        for col in fields:
            if col == "name" and src != "intakes":
                continue
            val = r.get(col)
            if val is not None and str(val).strip():
                seen[col][aid].add(str(val).strip())

for col in fields:
    changed = {aid: sorted(v) for aid, v in seen[col].items() if len(v) > 1}
    print(f"{col:16s}: {len(changed):4d} animals changed | examples: {list(changed.items())[:3]}")
```

**Observed output across all 108 landed raw JSON files (`data/raw/intakes/*.json` and `data/raw/outcomes/*.json`; `20,645` unique `animal_id`s):**

```text
sex               :  237 animals changed | examples: [('30234', ['Female', 'Male']), ('31253', ['Female', 'Unknown']), ('33141', ['Male', 'Unknown'])]
date_of_birth     :  128 animals changed | examples: [('30234', ['2014-10-09T00:00:00.000', '2016-07-20T00:00:00.000']), ('31010', ['2026-05-13T00:00:00.000', '2026-06-23T00:00:00.000']), ('32049', ['2026-06-07T00:00:00.000', '2026-06-22T00:00:00.000'])]
primary_breed     :   39 animals changed | examples: [('9035', ['American Pit Bull Terrier', 'Mixed Breed']), ('12430', ['Labrador Retriever', 'Mixed Breed']), ('18351', ['Catahoula Leopard Dog', 'Siberian Husky'])]
primary_color     :   38 animals changed | examples: [('9035', ['Black', 'Blue']), ('6793', ['Red Merle', 'Tri Color']), ('22065', ['Chocolate', 'Red'])]
secondary_color   :    4 animals changed | examples: [('35004', ['Black', 'Tri Color']), ('35007', ['Tri Color', 'White']), ('35084', ['Brown Tabby', 'White'])]
name_at_intake    :   51 animals changed | examples: [('8462', ['Glenda', 'Linda']), ('16524', ['Rocky', 'Teriyaki']), ('17865', ['Duchess', 'Flower'])]
type              :  707 animals changed | examples: [('26143', ['Cat', 'Kitten']), ('26144', ['Cat', 'Kitten']), ('26137', ['Cat', 'Kitten'])]
```

Every observed change is either a low-volume staff/vet correction (`237 / 20,645 = 1.15%` for `sex`, `128 / 20,645 = 0.62%` for `date_of_birth`, `< 0.2%` for breed/color) or a raw age-label flip (`Cat <-> Kitten`, `Dog <-> Puppy`) that `animals_clean` already maps to one canonical species plus `life_stage`. None of these need SCD Type 2 effective dates, which confirms Type 1 is the right choice for `dim_animal`.

### Changes of identity

- In the Austin Animal Center dataset, `animal_id` is a persistent shelter identifier assigned to one physical animal. When an animal returns to the shelter later (for example, an adopted pet returned or a repeat stray), the portal reuses the same `animal_id` rather than creating a new identity or merging two IDs.
- In our current database (`dim_animal = 19,602` animals, `fact_stay = 20,451` stays), **`748` animals** have more than one intake (up to **5 stays** for a single animal).
- `dim_animal` keeps one stable surrogate `animal_key` per `animal_id`, while each repeat arrival is stored as its own row in `fact_stay` keyed by `(animal_key, intake_at)`.

---

## 4. Physical design

Every number in this section comes from `python src/measure.py` (strictly read-only) and `python src/measure.py --benchmark` (temporary DB copies) run against our own database.

### Size and growth

- **Database file size:** `25.85 MB` (`data/austin_animals.db`, SQLite `3.45.3`, 14 `STRICT` tables).
- **Serving-layer table sizes:** `fact_stay = 20,496` rows (largest serving table), `dim_animal = 19,645` rows, `fact_daily_species = 1,789` rows, `dim_date = 587` rows.
- **Growth rate:** Across `585` valid full days (`2025-05-05` to `2026-12-10`), the shelter adds **`34.96` stays per day** on average (~`1,060` stays/month, ~`12,770` stays/year).
- **The 100x question:** At `34.96` stays/day, `fact_stay` (`20,496` rows) would take **`58,048` days (~`158.9` years, around year `2184`)** to reach 100x (`2,049,600` rows).

### Questions and plans

| Question | Query plan (`EXPLAIN QUERY PLAN`) | What it means | Time (ms, median of 5) |
|---|---|---|---:|
| **Q1** (Species & life-stage LOS/adoption) | `SCAN f \| SEARCH a USING INTEGER PRIMARY KEY (rowid=?) \| USE TEMP B-TREE FOR GROUP BY \| USE TEMP B-TREE FOR ORDER BY` | Full scan of `fact_stay` (needed because Q1 aggregates all stays), O(log n) primary-key lookup into `dim_animal`, temp B-tree for grouping/sorting 19 groups. | `16.35 ms` |
| **Q2** (Daily calendar, holiday, season) | `SCAN f \| SEARCH d USING INTEGER PRIMARY KEY (rowid=?) \| USE TEMP B-TREE FOR GROUP BY` | Scans the small `1,789`-row `fact_daily_species` summary table, primary-key lookup into `dim_date`, temp B-tree for grouping. | `1.46 ms` |
| **Q3** (Intake channel & sterilization) | `SCAN f \| SEARCH a USING INTEGER PRIMARY KEY (rowid=?) \| USE TEMP B-TREE FOR GROUP BY \| USE TEMP B-TREE FOR ORDER BY` | Full scan of `fact_stay` with primary-key lookup into `dim_animal` and grouping by species, life stage, intake channel, and spay/neuter status. | `34.80 ms` |
| **Q4** (M7 30-day cohort extract) | `SEARCH f USING INDEX idx_fact_stay_intake_date (intake_date_key>?) \| SEARCH a USING INTEGER PRIMARY KEY (rowid=?) \| SEARCH d USING INTEGER PRIMARY KEY (rowid=?) \| USE TEMP B-TREE FOR RIGHT PART OF ORDER BY` | Uses `idx_fact_stay_intake_date` to jump directly to rows with `intake_date_key >= 20261101`, then PK lookups into `dim_animal` and `dim_date`. | `2.99 ms` |

### Indexes

Beyond primary keys (which SQLite indexes automatically), the serving layer has **one** secondary index, created **after** the bulk `INSERT` inside `src/build_serving.py`:

| Index | For query | Plan before -> after | Time before -> after | Build & DB size (`VACUUM`), without -> with |
|---|---|---|---|---|
| `idx_fact_stay_intake_date` on `fact_stay(intake_date_key)` | **Q4** (M7 recent 30-day cohort extract) | `SCAN f \| ... \| USE TEMP B-TREE FOR ORDER BY` -> `SEARCH f USING INDEX idx_fact_stay_intake_date (intake_date_key>?) \| ... \| USE TEMP B-TREE FOR RIGHT PART OF ORDER BY` | `6.01 ms` -> `3.02 ms` (**2.0x faster**) | Size: `24.91 MB` -> `25.16 MB` (`+0.25 MB`, `+1.0%`). Created after `INSERT` so bulk loading pays no per-row B-tree update cost (full serving build ~`1.2s`). |

No other secondary index is created on the serving layer: Q1, Q2, and Q3 read all valid rows anyway, so an extra index would not help them and would only add build time and file size.

### The storage choice

SQLite is the right storage engine for our data and queries today: the entire database (M2 + M3 + M6) is `25.79 MB` in a single local file, all four serving queries finish in `2.4–35.9 ms`, the full serving rebuild runs in ~`1.2 s` inside one atomic transaction, and there is only one scheduled writer on Ferdi's laptop. To test what happens at **100x scale** instead of guessing, `python src/measure.py --benchmark` built a synthetic `2,045,100`-row `fact_stay_100x` table (`266.5 MB` scratch DB, built in `3.31 s`): on 2M rows, the indexed Q4 slice still ran in `1.57 s`, while the full-table Q1 aggregation took `3.09 s`. At 100x (or if we added multi-user concurrent dashboard writes or multi-year sensor/event streams), we would export `fact_stay` to **Parquet** and query analytics in **DuckDB** (columnar scans make full-table aggregations like Q1 much faster) or move to **PostgreSQL** if multiple services needed concurrent writes.

### Views or tables

- **`dim_date` — Table:** Rebuilt and validated by `src/build_serving.py` so DST-aware `America/Chicago` dates, US holidays, and shelter seasons are computed once in Python and checked by FK constraints before anyone reads them.
- **`dim_animal` — Table:** Materialized as a `STRICT` table with an integer primary key so fact joins use fast `rowid=?` lookups and `STOP-4` / `STOP-6` can validate exact row parity against `animals_clean`.
- **`fact_stay` — Table:** Materialized and indexed on `intake_date_key` so M3 quality/sequence rules and duplicate-exit exclusion run once per pipeline run and are verified by `validate.py` before downstream M7 training reads them.
- **`fact_daily_species` — Table:** Pre-aggregated daily table (`1,785` rows) so Q2 calendar/holiday queries scan `1,785` rows (`2.44 ms`) instead of rescanning `20,451` stays every time, and `STOP-7` can check additive rollup parity before publication.
- **`stays_clean_view` (M3) — View:** Kept from M3/M4 for backward compatibility with `notebooks/m4_eda.ipynb` and `sql/queries/m6_core_vs_serving.sql`, not used as a serving table.

### Core vs. Serving parity (`sql/queries/m6_core_vs_serving.sql`)

To confirm that moving the rules into `src/build_serving.py` did not change any analytical result, `sql/queries/m6_core_vs_serving.sql` runs the M4 core queries (`stays_clean_view`) side by side with the M6 serving queries (`fact_stay + dim_animal` and `fact_daily_species`). Both comparisons match to 6 decimal places:
- **Comparison 1 (Q1 — `animal_type, life_stage`):** `19/19` groups identical between core and `fact_stay`.
- **Comparison 2 (Q2 — `fact_daily_species` additive rollup vs core):**
  - `Cat`: `n = 11,122`, `mean_los_days = 18.760675`, `adoption_rate_pct = 52.616436` (core == serving)
  - `Dog`: `n = 7,075`, `mean_los_days = 29.634593`, `adoption_rate_pct = 52.367491` (core == serving)

### `measure.py` output

Output of `python src/measure.py` after a fresh `python src/run_pipeline.py --skip-ingest` run on `2026-12-12` (`run_id = 076783a5`) right before tagging `m6`:

```text
SQLite 3.45.3 | austin_animals.db: 25.85 MB
  animals                            19,645 rows
  animals_clean                      19,645 rows
  dim_animal                         19,645 rows
  dim_date                              587 rows
  fact_daily_species                  1,789 rows
  fact_stay                          20,496 rows
  intakes                            20,496 rows
  intakes_clean                      20,496 rows
  map_animal_type                        20 rows
  map_intake_type                        21 rows
  map_outcome_status                     27 rows
  outcomes                           19,571 rows
  outcomes_clean                     19,571 rows
  quarantine                          1,146 rows
  index idx_fact_stay_intake_date on fact_stay
  index idx_intakes_source_record_id on intakes
  index idx_outcomes_intake on outcomes
  index idx_outcomes_source_record_id on outcomes

Growth (valid days 2025-05-05..2026-12-10, n=585d): 34.96 stays/day
100x projection for fact_stay (20,496 -> 2,049,600 rows): 58,048 days (~158.9 years, around year 2184)

Q1 Species and life-stage LOS and adoption
  plan: SCAN f | SEARCH a USING INTEGER PRIMARY KEY (rowid=?) | USE TEMP B-TREE FOR GROUP BY | USE TEMP B-TREE FOR ORDER BY
  time: 16.35 ms (median of 5)

Q2 Daily calendar, holiday, and season patterns
  plan: SCAN f | SEARCH d USING INTEGER PRIMARY KEY (rowid=?) | USE TEMP B-TREE FOR GROUP BY
  time: 1.46 ms (median of 5)

Q3 Intake channel and sterilization comparison
  plan: SCAN f | SEARCH a USING INTEGER PRIMARY KEY (rowid=?) | USE TEMP B-TREE FOR GROUP BY | USE TEMP B-TREE FOR ORDER BY
  time: 34.80 ms (median of 5)

Q4 M7 recent cohort extract (last 30d window via intake_date_key)
  plan: SEARCH f USING INDEX idx_fact_stay_intake_date (intake_date_key>?) | SEARCH a USING INTEGER PRIMARY KEY (rowid=?) | SEARCH d USING INTEGER PRIMARY KEY (rowid=?) | USE TEMP B-TREE FOR RIGHT PART OF ORDER BY
  time: 2.99 ms (median of 5)
```

---

## 5. Validation

`src/validate.py` runs right after `src/build_serving.py` inside `src/run_pipeline.py`. On a healthy run, all 13 checks pass (`PASS=10 | INFO=3 | WARN=0 | STOP=0 | EXIT_CODE=0`). Each serving-layer `STOP` check was tested by breaking a temporary copy of the database via `python src/validate.py --test-stops`:

| Check | Level | What it checks | What it caught when we broke the build on purpose | Exit code |
|---|---|---|---|---:|
| **STOP-4** (`Reconciliation`) | `STOP` | `fact_stay == intakes_clean`, `dim_animal == animals_clean`, `SUM(fact_daily_species.intake_count) == fact_stay` | Deleted 1 row from `fact_stay` -> `Reconciliation mismatch: fact_stay (20450) != intakes_clean (20451); SUM(fact_daily_species.intake_count) (20451) != fact_stay (20450)` | `1` |
| **STOP-5** (`Each record once`) | `STOP` | 0 duplicate keys in `fact_stay` / `fact_daily_species`, and `SUM(valid_completed_count) == fact_stay` valid completed count | Inflated `fact_daily_species.valid_completed_count` by +5 -> `SUM(fact_daily_species.valid_completed_count) (19396) != fact_stay valid completed (19391)` | `1` |
| **STOP-6** (`No orphan dimension row`) | `STOP` | Every `animal_key` exists in `dim_animal`, every `date_key` / `intake_date_key` / non-null `outcome_date_key` exists in `dim_date`, and 0 `intakes_clean` rows are missing from `fact_stay` | Deleted 1 date row from `dim_date` (with FKs off in test copy) -> `fact_stay missing intake dim_date=6; fact_daily_species missing dim_date=2` | `1` |
| **STOP-7** (`Additive parts agree`) | `STOP` | `SUM(los_days_sum)/SUM(valid_completed_count)` and `SUM(adopted_count)/SUM(valid_completed_count)` in `fact_daily_species` match M3 core (`Cat`, `Dog`, `ALL`) within `1e-6` | Added `+100.0` to one `Cat` row's `los_days_sum` -> `Cat avg_los diff=8.99e-03 (serving=18.769666, core=18.760675); ALL avg_los diff=5.16e-03 (serving=23.067244, core=23.062087)` | `1` |
| **WARN-3** (`Serving day coverage`) | `WARN` | Counts `is_valid_day = 0` partial edge days in `fact_daily_species` (passes when `<= 2` expected first/last edges, warns if `> 2`) | Healthy run: `2 partial edge day(s) marked is_valid_day=0 (5 rows <= 2 expected edges)` -> `PASS` | `0` |

*(Because `dim_animal` uses SCD Type 1, there is no `is_current` column; `animal_key PRIMARY KEY` and `animal_id UNIQUE` enforce one row per animal.)*

---

## 6. What this design doesn't handle

1. **Exact medians and percentiles at arbitrary rollups:** `fact_daily_species` stores additive sums and counts (`los_days_sum`, `valid_completed_count`), which give exact means and rates at any coarser grain, but cannot compute exact medians (`p50`) or `p95` length of stay. Questions needing medians or percentiles must query `fact_stay` directly.
2. **Outcome-date daily rollups:** `fact_daily_species` is grouped by **intake** local date (`intake_date_key`). If shelter managers later ask for daily adoption counts by **outcome** date, they currently have to aggregate `fact_stay` by `outcome_date_key` (or we would add a `fact_daily_outcomes` table keyed by `outcome_date_key`).
3. **Hour-of-day rush patterns:** `dim_date` has daily grain (`YYYYMMDD`), not hourly grain. Hour-of-day arrival/discharge analysis still has to read `intake_at` / `outcome_at` timestamps from `fact_stay` and convert to `America/Chicago` in Python.
4. **Point-in-time historical breeds or names:** Because `dim_animal` is SCD Type 1, if someone ever wanted to know what an animal's *original* estimated breed or temporary shelter name was before a staff correction, they would have to read `data/raw/` snapshots.
5. **What we would change first if requirements grow:** First, add an index on `fact_stay(outcome_date_key)` if outcome-date dashboards become frequent; second, if the dataset ever approached 100x (`>2M` rows) with heavy ad hoc analytical scans, export `fact_stay` to Parquet for DuckDB queries while keeping SQLite for the scheduled operational pipeline.
