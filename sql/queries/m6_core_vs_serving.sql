-- =====================================================================
-- M6 Section 7 (Recommended Verification): Core vs Serving Layer Parity
-- Purpose: Prove side by side that rules moved cleanly from repeated core
--          queries (stays_clean_view) into the star schema serving layer
--          (dim_animal, fact_stay, fact_daily_species), producing exact
--          identical counts, means, and rates.
-- Static SQLite SQL only; zero runtime value formatting.
-- =====================================================================

-- ---------------------------------------------------------------------
-- Comparison 1 (Q1): Species & Life Stage Length of Stay and Adoption Rate
-- Grain: One row per (animal_type, life_stage).
-- ---------------------------------------------------------------------

-- 1a. Core version (stays_clean_view with repeated quality & sequence filters)
SELECT
    s.animal_type,
    s.life_stage,
    COUNT(*) AS n_stays,
    ROUND(AVG(s.length_of_stay_days), 6) AS mean_los_days,
    ROUND(100.0 * SUM(CASE WHEN s.outcome_status = 'Adopted' THEN 1 ELSE 0 END) / COUNT(*), 6) AS adoption_rate_pct
FROM stays_clean_view AS s
WHERE s.outcome_at IS NOT NULL
  AND s.stay_sequence_flag = 'ok'
  AND s.days_in_shelter_flag IN ('ok', 'unusual_high_stay')
GROUP BY s.animal_type, s.life_stage
ORDER BY s.animal_type, s.life_stage;

-- 1b. Serving version (fact_stay + dim_animal; rules applied once in build)
SELECT
    a.animal_type,
    a.life_stage,
    SUM(f.stay_count) AS n_stays,
    ROUND(SUM(f.length_of_stay_days) / SUM(f.stay_count), 6) AS mean_los_days,
    ROUND(100.0 * SUM(f.is_adopted) / SUM(f.stay_count), 6) AS adoption_rate_pct
FROM fact_stay AS f
JOIN dim_animal AS a ON a.animal_key = f.animal_key
WHERE f.is_valid_stay = 1
  AND f.is_completed = 1
GROUP BY a.animal_type, a.life_stage
ORDER BY a.animal_type, a.life_stage;

-- ---------------------------------------------------------------------
-- Comparison 2 (Q2): Additive Rollup Parity (fact_daily_species vs Core)
-- Grain: One row per canonical animal_type ('Cat' and 'Dog').
-- ---------------------------------------------------------------------

-- 2a. Core version (stays_clean_view)
SELECT
    s.animal_type,
    COUNT(*) AS valid_completed_count,
    ROUND(SUM(s.length_of_stay_days) / COUNT(*), 6) AS mean_los_days,
    ROUND(100.0 * SUM(CASE WHEN s.outcome_status = 'Adopted' THEN 1 ELSE 0 END) / COUNT(*), 6) AS adoption_rate_pct
FROM stays_clean_view AS s
WHERE s.outcome_at IS NOT NULL
  AND s.stay_sequence_flag = 'ok'
  AND s.days_in_shelter_flag IN ('ok', 'unusual_high_stay')
  AND s.animal_type IN ('Cat', 'Dog')
GROUP BY s.animal_type
ORDER BY s.animal_type;

-- 2b. Serving version (fact_daily_species additive rollup: SUM(sum) / SUM(count))
SELECT
    d.animal_type,
    SUM(d.valid_completed_count) AS valid_completed_count,
    ROUND(SUM(d.los_days_sum) / SUM(d.valid_completed_count), 6) AS mean_los_days,
    ROUND(100.0 * SUM(d.adopted_count) / SUM(d.valid_completed_count), 6) AS adoption_rate_pct
FROM fact_daily_species AS d
WHERE d.animal_type IN ('Cat', 'Dog')
GROUP BY d.animal_type
ORDER BY d.animal_type;
