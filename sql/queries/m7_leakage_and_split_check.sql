-- =====================================================================
-- M7 Leakage, Breed Coverage, and Temporal Split Audit Queries
-- Purpose: Verify read-only against `data/austin_animals.db` that
--          `train_stay_los` contains zero as-of leakage, zero forbidden
--          exit-time/unapproved columns, healthy primary_breed coverage,
--          and exact 45-day censoring buffer / 45-day test / train splits
--          matching `src/train_model.py`.
-- Static SQLite SQL only; zero runtime value formatting.
-- =====================================================================

-- ---------------------------------------------------------------------
-- 1. Leakage & As-Of Check
-- Expected: 0 rows violating feature_as_of_date = intake_local_date - 1d
--           or feature_as_of_date >= intake_local_date.
-- ---------------------------------------------------------------------
SELECT COUNT(*) AS as_of_leakage_violations
FROM train_stay_los
WHERE feature_as_of_date != date(intake_local_date, '-1 day')
   OR feature_as_of_date >= intake_local_date;

-- ---------------------------------------------------------------------
-- 2. Forbidden Exit-Time Column Check
-- Expected: 0 forbidden post-intake, post-outcome, or excluded columns.
-- ---------------------------------------------------------------------
SELECT COUNT(*) AS forbidden_columns_found
FROM pragma_table_info('train_stay_los')
WHERE name IN (
    'outcome_at',
    'outcome_date_key',
    'outcome_status',
    'spayed_neutered',
    'euthanasia_reason',
    'is_adopted',
    'is_long_stay_14d',
    'days_in_shelter',
    'primary_color'
);

-- ---------------------------------------------------------------------
-- 3. Primary Breed Coverage & Top 10 Breeds
-- Summarizes overall non-null primary_breed coverage alongside the 10
-- most frequent breeds with row count, share, mean LOS, and median LOS.
-- ---------------------------------------------------------------------
WITH coverage AS (
    SELECT
        COUNT(*) AS total_rows,
        SUM(CASE WHEN primary_breed IS NOT NULL THEN 1 ELSE 0 END) AS non_null_breed_rows,
        ROUND(
            100.0 * SUM(CASE WHEN primary_breed IS NOT NULL THEN 1 ELSE 0 END) / COUNT(*),
            2
        ) AS breed_coverage_pct
    FROM train_stay_los
),
ranked_breeds AS (
    SELECT
        primary_breed,
        target_los_days,
        ROW_NUMBER() OVER (PARTITION BY primary_breed ORDER BY target_los_days) AS rn,
        COUNT(*) OVER (PARTITION BY primary_breed) AS breed_n
    FROM train_stay_los
    WHERE primary_breed IS NOT NULL
),
breed_stats AS (
    SELECT
        primary_breed,
        MAX(breed_n) AS n_stays,
        ROUND(AVG(target_los_days), 2) AS mean_los_days,
        ROUND(
            AVG(CASE WHEN rn IN ((breed_n + 1) / 2, (breed_n + 2) / 2) THEN target_los_days END),
            2
        ) AS median_los_days
    FROM ranked_breeds
    GROUP BY primary_breed
)
SELECT
    b.primary_breed,
    b.n_stays,
    ROUND(100.0 * b.n_stays / c.total_rows, 2) AS share_of_all_rows_pct,
    b.mean_los_days,
    b.median_los_days,
    c.non_null_breed_rows,
    c.total_rows,
    c.breed_coverage_pct
FROM breed_stats AS b
CROSS JOIN coverage AS c
ORDER BY b.n_stays DESC, b.primary_breed ASC
LIMIT 10;

-- ---------------------------------------------------------------------
-- 4. Temporal Partition & Right-Censoring Buffer Summary
-- Matches src/train_model.py: CENSOR_BUFFER_DAYS = 45, TEST_WINDOW_DAYS = 45
-- (test_end = max_date - 45d, train_end = max_date - 90d).
-- ---------------------------------------------------------------------
WITH bounds AS (
    SELECT
        MAX(intake_local_date) AS max_date,
        date(MAX(intake_local_date), '-45 day') AS test_end_date,
        date(MAX(intake_local_date), '-90 day') AS train_end_date
    FROM train_stay_los
),
tagged AS (
    SELECT
        t.intake_local_date,
        t.target_los_days,
        CASE
            WHEN t.intake_local_date > b.test_end_date THEN '3_censor_buffer_45d'
            WHEN t.intake_local_date > b.train_end_date THEN '2_final_test_45d'
            ELSE '1_train'
        END AS partition_name
    FROM train_stay_los AS t
    CROSS JOIN bounds AS b
),
ranked AS (
    SELECT
        partition_name,
        intake_local_date,
        target_los_days,
        ROW_NUMBER() OVER (PARTITION BY partition_name ORDER BY target_los_days) AS rn,
        COUNT(*) OVER (PARTITION BY partition_name) AS part_n
    FROM tagged
)
SELECT
    partition_name,
    MAX(part_n) AS n_rows,
    MIN(intake_local_date) AS start_date,
    MAX(intake_local_date) AS end_date,
    ROUND(AVG(target_los_days), 2) AS mean_los_days,
    ROUND(
        AVG(CASE WHEN rn IN ((part_n + 1) / 2, (part_n + 2) / 2) THEN target_los_days END),
        2
    ) AS median_los_days
FROM ranked
GROUP BY partition_name
ORDER BY partition_name;
