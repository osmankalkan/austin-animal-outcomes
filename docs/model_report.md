# Model Report — Austin Animal Center Intakes & Outcomes

## 1. The problem card

| Row | Answer |
|---|---|
| **Unit** | One row per valid completed shelter stay `(animal_key, intake_at)` in `train_stay_los` (`19,779` total rows spanning `2025-05-04` to `2026-12-22`). To prevent right-censoring bias from animals still in the shelter, the last `45` intake days (`2026-11-08 .. 2026-12-22`, `n = 858`) are excluded as a censoring buffer, leaving `17,465` training stays (`2025-05-04 .. 2026-09-23`) and `1,456` final test stays (`2026-09-24 .. 2026-11-07`). |
| **Target** | `target_los_days` (`length_of_stay_days`): exact days from `intake_at` to primary `outcome_at` for valid completed stays in `fact_stay` (`>= 0.0`). Inside every `scikit-learn Pipeline`, the target is modelled as the **anomaly relative to the training-only `species_median` baseline** (`y - species_median(animal_type)`), so the model's zero is the baseline. |
| **Prediction time and horizon** | Prediction is made at `intake_at` (when the animal arrives at the shelter). The horizon is the animal's stay duration until discharge (`outcome_at`). |
| **Known at that time** | Intake-time animal traits (`animal_type`, `life_stage`, `sex`, `primary_breed`, `age_at_intake_days`), intake details (`intake_type`, `intake_health`), Austin local calendar context (`season`, `weekday`, `is_weekend`, `is_holiday`), past visits by the same animal (`prior_stay_count`), and trailing 7-day intake volume for that species (`prior_7d_species_intakes`, computed on `[intake_local_date - 7d .. intake_local_date - 1d]`). |
| **Decision it serves** | Early kennel and promotion triage: shelter staff want to flag animals likely to stay longer right at intake so they can prioritize foster placement, photography, and adoption promotion. |
| **Cost of errors** | Asymmetric operationally, scored in days with **MAE (Mean Absolute Error)**. Under-predicting a long stay misses early foster/promotion intervention and ties up kennel space; over-predicting a short stay spends promotion effort on an animal that leaves quickly anyway. |
| **Baselines to beat** | Three training-only median baselines: `overall_median` (`8.2194` days), `species_median` (Cat `8.0188`d, Dog `10.2122`d, Small Mammal `14.8889`d, Reptile `6.9938`d, Livestock `6.075`d, Bird `5.9424`d, Other `5.453`d, Wildlife `1.3729`d), and `species_life_stage_median` (`(animal_type, life_stage)` median with species fallback). |

---

## 2. The training table

`train_stay_los` is built by `src/build_training.py` inside a single atomic SQLite transaction (`BEGIN IMMEDIATE ... COMMIT`) as step 5 of `src/run_pipeline.py` (after `src/build_serving.py` and before `src/validate.py`). It is a `STRICT` table and reads **only** from the M6 serving layer (`fact_stay`, `dim_animal`, `dim_date`, `fact_daily_species`).

- **Grain (exact match to `CREATE TABLE` comment in `src/build_training.py`):** `One row per valid completed shelter stay in fact_stay with all features computed as of the intake timestamp.`
- **Rows and date range:** `19,779` rows across Austin local intake dates `2025-05-04 .. 2026-12-22` (`built_from_run_id = ddddfbbd`).
- **Calendar-based as-of window:** `prior_7d_species_intakes` joins `fact_daily_species` on calendar dates `[date(intake_local_date, '-7 day'), date(intake_local_date, '-1 day')]` rather than `LAG()` over rows, and stores `feature_as_of_date = date(intake_local_date, '-1 day')` on every row.

### STOP checks and failure drill (`src/validate.py`)

`src/validate.py` enforces three M7 `STOP` checks (`STOP-8`, `STOP-9`, `STOP-10`) on every run, verified on broken temporary DB copies via `python src/validate.py --test-stops`:

| Check | Rule verified | Failure drill (what we broke, message, exit code) |
|---|---|---|
| `STOP-8` | `train_stay_los` row count matches valid completed `fact_stay` (`19,779`), `0` unmatched rows, `0` NULL/negative targets. | Deleted 1 row from `train_stay_los` -> `status=STOP, exit_code=1 -> train_stay_los (19778) != valid completed fact_stay (19779)` |
| `STOP-9` | `feature_as_of_date == date(intake_local_date, '-1 day')` and `< intake_local_date` on every row. | Set 1 row's `feature_as_of_date = intake_local_date` -> `status=STOP, exit_code=1 -> feature_as_of_date != intake_local_date - 1 day: 1; feature_as_of_date >= intake_local_date: 1` |
| `STOP-10` | `0` duplicate `(animal_key, intake_at)` units in `train_stay_los`. | Inserted duplicate `(animal_key, intake_at)` in unindexed test copy -> `status=STOP, exit_code=1 -> duplicate train_stay_los (animal_key, intake_at) keys=1` |

---

## 3. Leakage audit

Every feature used by `src/train_model.py` (`13` features: `5` numeric + `8` categorical) and every fitted statistic or transformer is audited below:

| Feature / Fitted Statistic | Comes from (table, column) | Becomes known at | Known by prediction time? | Fitted on |
|---|---|---|---|---|
| `age_at_intake_days` | `dim_date.local_date - dim_animal.date_of_birth` | Intake (or vet DOB fix) | **Almost** *(Type 1 note)* | Not fitted (missing values imputed on training rows only) |
| `is_weekend` | `dim_date.is_weekend` (`intake_date_key`) | Calendar date of intake | **Yes** | Not fitted |
| `is_holiday` | `dim_date.is_holiday` (`intake_date_key`) | Calendar date of intake | **Yes** | Not fitted |
| `prior_stay_count` | `fact_stay` where `prev.intake_at < f.intake_at` | Strictly before `intake_at` | **Yes** | Not fitted |
| `prior_7d_species_intakes` | `fact_daily_species.intake_count` over `[d-7 .. d-1]` | End of `intake_local_date - 1 day` | **Almost** *(Arrival note)* | Not fitted |
| `animal_type` | `dim_animal.animal_type` | At intake | **Almost** *(Type 1 note)* | Not fitted |
| `life_stage` | `dim_animal.life_stage` | At intake | **Almost** *(Type 1 note)* | Not fitted |
| `sex` | `dim_animal.sex` | At intake (or vet exam fix) | **Almost** *(Type 1 note)* | Not fitted |
| `primary_breed` | `dim_animal.primary_breed` | At intake (or staff fix) | **Almost** *(Type 1 note)* | Not fitted |
| `intake_type` | `fact_stay.intake_type` | At intake | **Yes** | Not fitted |
| `intake_health` | `fact_stay.intake_health` | At intake | **Yes** | Not fitted |
| `season` | `dim_date.season` (`intake_date_key`) | Calendar date of intake | **Yes** | Not fitted |
| `weekday` | `dim_date.weekday` (`intake_date_key`) | Calendar date of intake | **Yes** | Not fitted |
| `SpeciesAnomalyEstimator` (`species_median_` center) | `target_los_days` by `animal_type` | Model fitting | **Yes** | **Training rows only** (inside `Pipeline.fit`) |
| `SimpleImputer` (numeric median & cat `"MISSING"`) | Numeric & categorical features | Model fitting | **Yes** | **Training rows only** (inside `Pipeline.fit`) |
| `StandardScaler` (`Ridge` & `HuberRegressor`) | Numeric features | Model fitting | **Yes** | **Training rows only** (inside `Pipeline.fit`) |
| `OneHotEncoder(min_frequency=20, handle_unknown="ignore")` | Categorical features | Model fitting | **Yes** | **Training rows only** (inside `Pipeline.fit`) |
| External baselines (`overall_median`, `species_median`, `species_life_stage_median`) | `target_los_days` | Baseline fitting | **Yes** | **Training rows only** |
| Input range guard bounds (`age_min/max`, `prior_7d_max`, `prior_stay_max`) | Numeric features | Guard fitting | **Yes** | **Training rows only** |

**Arrival and revision notes (`Almost`):**
1. **Week 7 portal arrival lag (`prior_7d_species_intakes`):** In M5 we measured up to `~18.9` hours of publication delay on Socrata. For an early-morning intake on day `d`, a few late-evening arrivals from `d - 1` might not have posted to the portal yet, whereas our table reflects what has arrived now (`<= 2–5` records difference out of a 7-day sum of `100–290`).
2. **SCD Type 1 staff corrections (`dim_animal`):** As measured in [docs/design.md](design.md), ~`0.2–1.1%` of animals have a post-intake correction to `sex`, `date_of_birth`, or `primary_breed`.
3. **Target completion horizon at split boundaries:** Stays entering near `train_end` (`2026-09-23`) whose discharge occurred after `2026-09-23` remain in `train_df` so the training tail is not truncated to short stays only; in live weekly retraining, open stays are excluded until discharge.

**Features removed and why:**
- **Exit-time leakage columns (`8` columns removed):** `outcome_at`, `outcome_date_key`, `outcome_status`, `spayed_neutered` (recorded at exit), `euthanasia_reason`, `is_adopted`, `is_long_stay_14d`, and `days_in_shelter` — none of these exist at `intake_at`, and `sql/queries/m7_leakage_and_split_check.sql` verifies `0` of them appear in `train_stay_los`.
- **Noisy low-signal attribute (`1` column removed):** `primary_color` ($R^2 \approx 0.007$ on training rows) added high-cardinality dummy columns without reducing dev error.

---

## 4. Baselines and evaluation design

- **Baselines (fitted strictly on training rows):** `overall_median` (`8.2194`d), `species_median`, and `species_life_stage_median`.
- **Why split by Time (and our Time-vs-Entity overlap check):** In production, shelter staff predict LOS for **future arrivals** amidst strong seasonal waves (spring kitten season, holiday closures), so rows are split chronologically and **never shuffled**:
  - **Training window:** `2025-05-04 .. 2026-09-23` (`n = 17,465` stays across `16,818` unique animals).
  - **Final test window (evaluated once):** `2026-09-24 .. 2026-11-07` (`45` days, `n = 1,456` stays).
  - **Right-censoring buffer (excluded):** `2026-11-08 .. 2026-12-22` (`45` days, `n = 858` completed stays excluded so still-open stays from the last 45 days do not skew test targets downward).
  - **Entity overlap check ("Both" — Section 5.2):** Out of `1,456` test stays, **`1,409` (`96.77%`) belong to brand-new unseen animals** never present in `train_df`, and only `47` (`3.23%`) are repeat visits of previously seen animals. Time matters far more than entity grouping because `96.77%` of test rows are already new entities, and evaluating strictly on those `1,409` unseen animals gives the same conclusion (`hist_gbr` `8.4692`d vs `species_median` `8.9735`d).
- **Development scheme:** `3` weekly rolling-origin folds at the tail of `train_df` (`2026-09-03..2026-09-09`, `2026-09-10..2026-09-16`, `2026-09-17..2026-09-23`), plus `2` inner weekly folds inside each outer origin for **true nested rolling-origin evaluation**.
- **Metric:** **MAE (days)** — matches median baselines and avoids squaring `100–484`-day medical/court-hold outliers.

---

## 5. Models and tuning

Every model sits inside a single `scikit-learn Pipeline` wrapping `SpeciesAnomalyEstimator`, which centers `y` around the training-fold `species_median` before fitting `ColumnTransformer` + the estimator (`y_hat = clip(species_median + adjustment, 0, inf)`).

| Model / Baseline | Hyperparameter grid | Nested Rolling MAE (3 outer × 2 inner) | Nested chosen params per origin | Final setting (3 dev folds) | Mean Dev MAE (days) |
|---|---|---:|---|---|---:|
| `overall_median` *(baseline)* | — | `10.4668` | — | — | `10.4668` |
| `species_median` *(best baseline)* | — | **`10.4370`** | — | — | **`10.4370`** |
| `species_life_stage_median` *(baseline)* | — | `10.6926` | — | — | `10.6926` |
| `ridge` (Week 11 $L_2$) | `alpha` in `(1, 10, 100, 1000)` | `20.9856` | `[1000.0, 1000.0, 1000.0]` | `alpha = 1000.0` | `20.9856` |
| `huber` (Week 11 robust, `eps=1.35`) | `alpha` in `(0.1, 1, 10, 100)` | `12.2625` | `[10.0, 10.0, 10.0]` | `alpha = 100.0` | `12.2450` |
| **`hist_gbr` (Week 12 $L_1$ trees, selected)** | `max_depth` in `(3, 5, 8)` (`seed=42`) | **`11.1710`** | `[3, 3, 3]` | **`max_depth = 3`** | **`11.1710`** |

**Grid scores across the 3 training dev folds:**
- `ridge`: `alpha=1.0` (`23.9918`), `10.0` (`23.7762`), `100.0` (`22.4299`), `1000.0` (`20.9856`).
- `huber`: `alpha=0.1` (`14.6395`), `1.0` (`13.3738`), `10.0` (`12.2625`), `100.0` (`12.245`).
- `hist_gbr`: `max_depth=3` (`11.171`), `5` (`11.3356`), `8` (`11.93`).

`hist_gbr` (`max_depth=3`) wins among the models by lowest nested rolling-origin MAE (`11.1710`d), with `species_median` (`10.4370`d) as the best baseline.

---

## 6. Diagnosis

| Model / Baseline | Nested Rolling MAE | Train MAE (days) | Test MAE (days) |
|---|---:|---:|---:|
| `overall_median` *(baseline)* | `10.4668` | `21.4415` | `8.9466` |
| `species_median` *(best baseline)* | `10.4370` | `21.3391` | `8.9775` |
| `species_life_stage_median` *(baseline)* | `10.6926` | `21.2884` | `9.1203` |
| `ridge` (`alpha=1000.0`) | `20.9856` | `24.8581` | `19.1158` |
| `huber` (`alpha=100.0`) | `12.2625` | `21.2763` | `10.4495` |
| **`hist_gbr` (`max_depth=3`, selected)** | **`11.1710`** | **`19.9010`** | **`8.6126`** |

*(Why `Train MAE` is ~`21`d while `Test MAE` is ~`8.6`d: the 16-month training window includes completed `100–484`-day holds, whereas stays in the recent 45-day test window that will last `>45–90` days are still open and not yet in `train_stay_los`.)*

**Diagnosis and measured evidence (Week 11, Segment 2):**
1. **A few rows decide everything (outliers pull $L_2$ loss):** When we remove just the top `1%` longest training stays (`target_los_days > 212.52`d, `175` of `17,465` rows), `Ridge`'s adjustment coefficients jump by up to **`4.9416` days** (mean shift `0.4020`d), whereas `HuberRegressor`'s coefficients move by at most **`0.2712` days** (mean shift **`0.0250`d** — **18.2× smaller max shift**). Readable `Huber` day adjustments relative to `species_median` also match shelter domain knowledge: `Mixed Breed` adds `+1.8204`d and `sex=Male` adds `+2.0278`d, while `Chihuahua - Smooth` subtracts `-1.6856`d and `sex=MISSING` (fast TNR/wildlife processing) subtracts `-3.6453`d. Across the 3 rolling origins, Huber's numeric coefficient standard deviation is only `0.0126`d (variance is well controlled).
2. **Too little information (low ceiling):** Even with $L_1$ loss (`hist_gbr`, `max_depth=3`), test MAE (`8.6126`d) only edges out `species_median` (`8.9775`d) by `0.3649` days because intake metadata lacks clinical and behavioral drivers of stay duration.

---

## 7. The ceiling

Computed strictly on the `17,465` training rows:
- **Strongest numeric correlation with `(target_los_days - species_median)`:** `prior_7d_species_intakes` has $r = -0.0630$, giving a single-feature linear error floor of $\sqrt{1 - r^2} = \mathbf{0.9980}$ (less than `0.2%` linear error reduction). Other numeric features are even weaker (`age_at_intake_days` `+0.0199`, `is_weekend` `-0.0072`, `is_holiday` `-0.0002`, `prior_stay_count` `0.0000`).
- **Categorical training $R^2$:** `primary_breed` explains **`0.0986`** (`9.86%`) of training variance, compared with `0.0184` for `animal_type` and `0.0080` for `intake_type`.
- **Missing information argument:** What actually decides whether a healthy dog leaves in 4 days or 60 days — weight/size, medical exam notes, behavior/leash reactivity, foster availability, and adoption-event marketing — is not published in the Socrata intake feed. Against a ceiling where `primary_breed` explains ~`9.9%` of variance and numeric features have $\sqrt{1-r^2}=0.9980$, our model's **`4.06%` (`0.3649`d) test MAE reduction** over `species_median` is completely realistic.

---

## 8. Results

All baselines and tuned models evaluated **once** on the final test set (`2026-09-24 .. 2026-11-07`, `n = 1,456` stays, `45` intake dates), alongside their nested rolling-origin MAE:

| Forecast | Final Test MAE (days) | Nested Rolling-Origin MAE (days) | New-Animal Test MAE (`n = 1,409`) |
|---|---:|---:|---:|
| `overall_median` *(baseline)* | `8.9466` | `10.4668` | — |
| `species_median` *(best baseline)* | `8.9775` | **`10.4370`** | `8.9735` |
| `species_life_stage_median` *(baseline)* | `9.1203` | `10.6926` | — |
| `ridge` (`alpha=1000.0`, anomaly) | `19.1158` | `20.9856` | — |
| `huber` (`alpha=100.0`, anomaly) | `10.4495` | `12.2625` | — |
| **`hist_gbr` (`max_depth=3`, anomaly, guarded)** | **`8.6126`** | `11.1710` | **`8.4692`** |

**Guard:** Falls back to `species_median` when `age_at_intake_days` lies outside `[0.0, 8035.0]`, `prior_7d_species_intakes > 290`, or `prior_stay_count > 4`. On the final test set, **`0` of `1,456`** rows triggered the guard (`unguarded = 8.6126`).

---

## 9. Uncertainty

Paired bootstrap comparison of our selected guarded model (`hist_gbr`) minus our best baseline (`species_median`), resampling whole **`intake_local_date` clusters** (`45` test dates, `10,000` resamples, `seed = 42`):

- **Paired difference (`hist_gbr − species_median`):** **`-0.3649` days**
- **95% confidence interval:** **`[-0.7196, -0.0127]` days**

**Why resample `intake_local_date`:** Animals arriving on the same calendar day share shelter crowding, staffing, weekend/holiday closures, and weather, so stays within a day are correlated rather than independent.

**Conclusion:** `hist_gbr` achieves a `-0.3649`-day lower point MAE than `species_median`, and the 95% interval `[-0.7196, -0.0127]` barely clears zero (`upper = -0.0127`d). Because `hist_gbr`'s nested rolling-origin MAE (`11.1710`d) was higher than `species_median` (`10.4370`d) and the upper bound sits close to zero on a single 45-day test window, we treat this as a **modest, borderline gain** rather than strong operational evidence.

---

## 10. The model card

Every number in this report comes directly from [`models/los_model.json`](../models/los_model.json) (saved alongside [`models/los_model.joblib`](../models/los_model.joblib)):

| Field | Value in `models/los_model.json` |
|---|---|
| `built_from_run_id` | `ddddfbbd` (logged in `data/pipeline_log.db` for both `src/build_training.py` and `src/train_model.py`) |
| `training_window` / `test_window` | `["2025-05-04", "2026-09-23"]` (`n=17,465`) / `["2026-09-24", "2026-11-07"]` (`n=1,456`) |
| `censor_buffer_window` | `["2026-11-08", "2026-12-22"]` (`n=858` excluded) |
| `model` & `settings` | `Pipeline(SpeciesAnomalyEstimator(hist_gbr, max_depth=3, random_state=42))`, `{"max_depth": 3, "random_state": 42}` |
| `metrics` (test MAE, days) | `model=8.6126`, `overall_median=8.9466`, `species_median=8.9775`, `species_life_stage_median=9.1203`, `huber=10.4495`, `ridge=19.1158` |
| `uncertainty` | `-0.3649 [-0.7196, -0.0127]` days (`45` test intake dates, `10,000` resamples, `seed=42`) |
| `guard` | `0` of `1,456` test rows fell back to `species_median` |

---

## 11. What would change the answer

1. **Clinical, weight, and behavioral features at intake:** Recording body weight, veterinary triage severity, and kennel behavior scores would raise the ceiling far more than trying deeper model families on coarse intake categories.
2. **Longer test horizon (`120+` days):** A 4-month test window after a full year of completed stays would narrow the paired bootstrap interval (currently `0.71` days wide across `45` dates) enough to tell whether a `~0.2–0.3` day gain is real.
3. **Survival / binary `> 14 day` triage framing:** Because open stays are right-censored and staff act on *high-risk long-stay alerts*, reframing M7 as survival analysis (or recall at top-20% alert rate for `length_of_stay_days > 14`) would align directly with kennel intervention.
4. **What we would do first:** Ingest animal weight/condition notes if an endpoint becomes available, and evaluate a calibrated `> 14 day` alert classifier on a 90-day censoring buffer.
