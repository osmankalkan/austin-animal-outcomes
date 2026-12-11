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

**Observed output across 4 raw JSON files (`intakes/20261123T192855Z.json`, `intakes/20261208T171603Z.json`, `outcomes/20261123T193000Z.json`, `outcomes/20261208T171606Z.json`; `20,544` unique `animal_id`s):**

```text
sex               :   20 animals changed | examples: [('37882', ['Female', 'Male']), ('37884', ['Female', 'Male']), ('38389', ['Male', 'Unknown'])]
date_of_birth     :   32 animals changed | examples: [('37370', ['2026-09-11T00:00:00.000', '2026-10-02T00:00:00.000']), ('37519', ['2026-09-15T00:00:00.000', '2026-09-25T00:00:00.000']), ('37654', ['2026-09-10T00:00:00.000', '2026-09-11T00:00:00.000'])]
primary_breed     :    4 animals changed | examples: [('32049', ['Anatolian Shepherd', 'Golden Retriever']), ('38216', ['Domestic Medium Hair', 'Domestic Shorthair']), ('38217', ['Domestic Medium Hair', 'Domestic Shorthair'])]
primary_color     :    4 animals changed | examples: [('37785', ['Brown Tabby', 'Grey Tabby']), ('37977', ['Brown Tabby', 'Torbie']), ('38300', ['Blue', 'Grey'])]
secondary_color   :    0 animals changed | examples: []
name_at_intake    :    0 animals changed | examples: []
type              :    4 animals changed | examples: [('37611', ['Dog', 'Puppy']), ('37863', ['Dog', 'Puppy']), ('38216', ['Cat', 'Kitten'])]
```

Every observed change is a low-volume staff or veterinary correction (at most `32 / 20,544 = 0.16%` of animals for `date_of_birth` and `20 / 20,544 = 0.10%` for `sex`). None of these represent historical business states worth tracking with SCD Type 2 effective dates, which confirms Type 1 is the right choice for `dim_animal`.

### Changes of identity

- In the Austin Animal Center dataset, `animal_id` is a persistent shelter identifier assigned to one physical animal. When an animal returns to the shelter later (for example, an adopted pet returned or a repeat stray), the portal reuses the same `animal_id` rather than creating a new identity or merging two IDs.
- In our current database (`dim_animal = 19,356` animals, `fact_stay = 20,196` stays), **`739` animals** have more than one intake (up to **5 stays** for a single animal).
- `dim_animal` keeps one stable surrogate `animal_key` per `animal_id`, while each repeat arrival is stored as its own row in `fact_stay` keyed by `(animal_key, intake_at)`.

---

## 4. Physical design

> *Pending Ferdi (Commit 2/3).*

---

## 5. Validation

> *Pending Ferdi (Commit 2/3).*

---

## 6. What this design doesn't handle

> *Pending Ferdi (Commit 2/3).*
