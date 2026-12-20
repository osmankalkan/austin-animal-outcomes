# Model Report — Austin Animal Center Intakes & Outcomes

## 1. The problem card

| Row | Answer |
|---|---|
| **Unit** | One row per valid completed shelter stay `(animal_key, intake_at)` in `train_stay_los` (`19,686` total rows spanning `2025-05-04` to `2026-12-19`). To prevent right-censoring bias from animals still in the shelter, the last `45` intake days (`2026-11-05 .. 2026-12-19`, `n = 860`) are excluded as a censoring buffer, leaving `17,316` training stays (`2025-05-04 .. 2026-09-20`) and `1,510` final test stays (`2026-09-21 .. 2026-11-04`). |
| **Target** | `target_los_days` (`length_of_stay_days`): exact days from `intake_at` to primary `outcome_at` for valid completed stays in `fact_stay` (`>= 0.0`). Inside every `scikit-learn Pipeline`, the target is modelled as the **anomaly relative to the training-only `species_median` baseline** (`y - species_median(animal_type)`), so the model's zero is the baseline. |
| **Prediction time and horizon** | Prediction is made at `intake_at` (when the animal arrives at the shelter). The horizon is the animal's stay duration until discharge (`outcome_at`). |
| **Known at that time** | Intake-time animal traits (`animal_type`, `life_stage`, `sex`, `primary_breed`, `age_at_intake_days`), intake details (`intake_type`, `intake_health`), Austin local calendar context (`season`, `weekday`, `is_weekend`, `is_holiday`), past visits by the same animal (`prior_stay_count`), and trailing 7-day intake volume for that species (`prior_7d_species_intakes`, computed on `[intake_local_date - 7d .. intake_local_date - 1d]`). |
| **Decision it serves** | Early kennel and promotion triage: shelter staff want to flag animals likely to stay longer right at intake so they can prioritize foster placement, photography, and adoption promotion. |
| **Cost of errors** | Asymmetric operationally, scored in days with **MAE (Mean Absolute Error)**. Under-predicting a long stay misses early foster/promotion intervention and ties up kennel space; over-predicting a short stay spends promotion effort on an animal that leaves quickly anyway. |
| **Baselines to beat** | Three training-only median baselines: `overall_median` (`8.2309` days), `species_median` (Cat `8.025`d, Dog `10.2514`d, Small Mammal `15.5381`d, Reptile `6.9938`d, Livestock `6.075`d, Bird `5.9424`d, Other `5.453`d, Wildlife `1.4181`d), and `species_life_stage_median` (`(animal_type, life_stage)` median with species fallback). |

---

## 2. The training table

`train_stay_los` is built by `src/build_training.py` inside a single atomic SQLite transaction (`BEGIN IMMEDIATE ... COMMIT`) as step 5 of `src/run_pipeline.py` (after `src/build_serving.py` and before `src/validate.py`). It is a `STRICT` table and reads **only** from the M6 serving layer (`fact_stay`, `dim_animal`, `dim_date`, `fact_daily_species`).

- **Grain (exact match to `CREATE TABLE` comment in `src/build_training.py`):** `One row per valid completed shelter stay in fact_stay with all features computed as of the intake timestamp.`
- **Rows and date range:** `19,686` rows across Austin local intake dates `2025-05-04 .. 2026-12-19` (`built_from_run_id = c60d677e`).
- **Calendar-based as-of window:** `prior_7d_species_intakes` joins `fact_daily_species` on calendar dates `[date(intake_local_date, '-7 day'), date(intake_local_date, '-1 day')]` rather than `LAG()` over rows, and stores `feature_as_of_date = date(intake_local_date, '-1 day')` on every row.

### STOP checks and failure drill (`src/validate.py`)

`src/validate.py` enforces three M7 `STOP` checks (`STOP-8`, `STOP-9`, `STOP-10`) on every run, verified on broken temporary DB copies via `python src/validate.py --test-stops`:

| Check | Rule verified | Failure drill (what we broke, message, exit code) |
|---|---|---|
| `STOP-8` | `train_stay_los` row count matches valid completed `fact_stay` (`19,686`), `0` unmatched rows, `0` NULL/negative targets. | Deleted 1 row from `train_stay_los` -> `status=STOP, exit_code=1 -> train_stay_los (19685) != valid completed fact_stay (19686)` |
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
3. **Target completion horizon at split boundaries:** Stays entering near `train_end` (`2026-09-20`) whose discharge occurred after `2026-09-20` remain in `train_df` so the training tail is not truncated to short stays only; in live weekly retraining, open stays are excluded until discharge.

**Features removed and why:**
- **Exit-time leakage columns (`8` columns removed):** `outcome_at`, `outcome_date_key`, `outcome_status`, `spayed_neutered` (recorded at exit), `euthanasia_reason`, `is_adopted`, `is_long_stay_14d`, and `days_in_shelter` — none of these exist at `intake_at`, and `sql/queries/m7_leakage_and_split_check.sql` verifies `0` of them appear in `train_stay_los`.
- **Noisy low-signal attribute (`1` column removed):** `primary_color` ($R^2 \approx 0.007$ on training rows) added high-cardinality dummy columns without reducing dev error.

---

## 4. Baselines and evaluation design

- **Baselines (fitted strictly on training rows):** `overall_median` (`8.2309`d), `species_median`, and `species_life_stage_median`.
- **Why split by Time (and our Time-vs-Entity overlap check):** In production, shelter staff predict LOS for **future arrivals** amidst strong seasonal waves (spring kitten season, holiday closures), so rows are split chronologically and **never shuffled**:
  - **Training window:** `2025-05-04 .. 2026-09-20` (`n = 17,316` stays across `16,682` unique animals).
  - **Final test window (evaluated once):** `2026-09-21 .. 2026-11-04` (`45` days, `n = 1,510` stays).
  - **Right-censoring buffer (excluded):** `2026-11-05 .. 2026-12-19` (`45` days, `n = 860` completed stays excluded so still-open stays from the last 45 days do not skew test targets downward).
  - **Entity overlap check ("Both" — Section 5.2):** Out of `1,510` test stays, **`1,453` (`96.23%`) belong to brand-new unseen animals** never present in `train_df`, and only `57` (`3.77%`) are repeat visits of previously seen animals. Time matters far more than entity grouping because `96.23%` of test rows are already new entities, and evaluating strictly on those `1,453` unseen animals gives the same conclusion (`hist_gbr` `8.3340`d vs `species_median` `8.6428`d).
- **Development scheme:** `3` weekly rolling-origin folds at the tail of `train_df` (`2026-08-31..2026-09-06`, `2026-09-07..2026-09-13`, `2026-09-14..2026-09-20`), plus `2` inner weekly folds inside each outer origin for **true nested rolling-origin evaluation**.
- **Metric:** **MAE (days)** — matches median baselines and avoids squaring `100–484`-day medical/court-hold outliers.

---

## 5. Models and tuning

Every model sits inside a single `scikit-learn Pipeline` wrapping `SpeciesAnomalyEstimator`, which centers `y` around the training-fold `species_median` before fitting `ColumnTransformer` + the estimator (`y_hat = clip(species_median + adjustment, 0, inf)`).

| Model / Baseline | Hyperparameter grid | Nested Rolling MAE (3 outer × 2 inner) | Nested chosen params per origin | Final setting (3 dev folds) | Mean Dev MAE (days) |
|---|---|---:|---|---|---:|
| `overall_median` *(baseline)* | — | `10.4197` | — | — | `10.4197` |
| `species_median` *(best baseline)* | — | **`10.2529`** | — | — | **`10.2529`** |
| `species_life_stage_median` *(baseline)* | — | `10.4396` | — | — | `10.4396` |
| `ridge` (Week 11 $L_2$) | `alpha` in `(1, 10, 100, 1000)` | `22.0932` | `[100.0, 1000.0, 1000.0]` | `alpha = 1000.0` | `21.4292` |
| `huber` (Week 11 robust, `eps=1.35`) | `alpha` in `(0.1, 1, 10, 100)` | `12.4764` | `[1.0, 10.0, 100.0]` | `alpha = 100.0` | `12.1631` |
| **`hist_gbr` (Week 12 $L_1$ trees, selected)** | `max_depth` in `(3, 5, 8)` (`seed=42`) | **`11.2512`** | `[3, 3, 3]` | **`max_depth = 3`** | **`11.2512`** |

**Grid scores across the 3 training dev folds:**
- `ridge`: `alpha=1.0` (`25.2868`), `10.0` (`25.0488`), `100.0` (`23.478`), `1000.0` (`21.4292`).
- `huber`: `alpha=0.1` (`15.1315`), `1.0` (`13.6789`), `10.0` (`12.2867`), `100.0` (`12.1631`).
- `hist_gbr`: `max_depth=3` (`11.2512`), `5` (`11.615`), `8` (`12.2521`).

`hist_gbr` (`max_depth=3`) wins among the models by lowest nested rolling-origin MAE (`11.2512`d), with `species_median` (`10.2529`d) as the best baseline.

---

## 6. Diagnosis

| Model / Baseline | Nested Rolling MAE | Train MAE (days) | Test MAE (days) |
|---|---:|---:|---:|
| `overall_median` *(baseline)* | `10.4197` | `21.4913` | `8.7208` |
| `species_median` *(best baseline)* | `10.2529` | `21.3853` | `8.7745` |
| `species_life_stage_median` *(baseline)* | `10.4396` | `21.3319` | `8.9635` |
| `ridge` (`alpha=1000.0`) | `22.0932` | `24.8986` | `19.2343` |
| `huber` (`alpha=100.0`) | `12.4764` | `21.3271` | `10.3713` |
| **`hist_gbr` (`max_depth=3`, selected)** | **`11.2512`** | **`19.9511`** | **`8.5578`** |

*(Why `Train MAE` is ~`21`d while `Test MAE` is ~`8.5`d: the 16-month training window includes completed `100–484`-day holds, whereas stays in the recent 45-day test window that will last `>45–90` days are still open and not yet in `train_stay_los`.)*

**Diagnosis and measured evidence (Week 11, Segment 2):**
1. **A few rows decide everything (outliers pull $L_2$ loss):** When we remove just the top `1%` longest training stays (`target_los_days > 212.87`d, `174` of `17,316` rows), `Ridge`'s adjustment coefficients jump by up to **`4.9420` days** (mean shift `0.4068`d), whereas `HuberRegressor`'s coefficients move by at most **`0.2723` days** (mean shift **`0.0250`d** — **16× more stable**). Readable `Huber` day adjustments relative to `species_median` also match shelter domain knowledge: `Mixed Breed` adds `+1.8026`d and `sex=Male` adds `+2.0109`d, while `Chihuahua - Smooth` subtracts `-1.6832`d and `sex=MISSING` (fast TNR/wildlife processing) subtracts `-3.6156`d. Across the 3 rolling origins, Huber's numeric coefficient standard deviation is only `0.0134`d (variance is well controlled).
2. **Too little information (low ceiling):** Even with $L_1$ loss (`hist_gbr`, `max_depth=3`), test MAE (`8.5578`d) only edges out `species_median` (`8.7745`d) by `0.2167` days because intake metadata lacks clinical and behavioral drivers of stay duration.

---

## 7. The ceiling

Computed strictly on the `17,316` training rows:
- **Strongest numeric correlation with `(target_los_days - species_median)`:** `prior_7d_species_intakes` has $r = -0.0622$, giving a single-feature linear error floor of $\sqrt{1 - r^2} = \mathbf{0.9981}$ (less than `0.2%` linear error reduction). Other numeric features are even weaker (`age_at_intake_days` `+0.0206`, `is_weekend` `-0.0078`, `prior_stay_count` `-0.0005`, `is_holiday` `-0.0003`).
- **Categorical training $R^2$:** `primary_breed` explains **`0.0991`** (`9.91%`) of training variance, compared with `0.0186` for `animal_type` and `0.0081` for `intake_type`.
- **Missing information argument:** What actually decides whether a healthy dog leaves in 4 days or 60 days — weight/size, medical exam notes, behavior/leash reactivity, foster availability, and adoption-event marketing — is not published in the Socrata intake feed. Against a ceiling where `primary_breed` explains ~`9.9%` of variance and numeric features have $\sqrt{1-r^2}=0.9981$, our model's **`2.47%` (`0.2167`d) test MAE reduction** over `species_median` is completely realistic.

---

## 8. Results

All baselines and tuned models evaluated **once** on the final test set (`2026-09-21 .. 2026-11-04`, `n = 1,510` stays, `45` intake dates), alongside their nested rolling-origin MAE:

| Forecast | Final Test MAE (days) | Nested Rolling-Origin MAE (days) | New-Animal Test MAE (`n = 1,453`) |
|---|---:|---:|---:|
| `overall_median` *(baseline)* | `8.7208` | `10.4197` | — |
| `species_median` *(best baseline)* | `8.7745` | **`10.2529`** | `8.6428` |
| `species_life_stage_median` *(baseline)* | `8.9635` | `10.4396` | — |
| `ridge` (`alpha=1000.0`, anomaly) | `19.2343` | `22.0932` | — |
| `huber` (`alpha=100.0`, anomaly) | `10.3713` | `12.4764` | — |
| **`hist_gbr` (`max_depth=3`, anomaly, guarded)** | **`8.5578`** | `11.2512` | **`8.3340`** |

**Guard:** Falls back to `species_median` when `age_at_intake_days` lies outside `[0.0, 8035.0]`, `prior_7d_species_intakes > 290`, or `prior_stay_count > 4`. On the final test set, **`0` of `1,510`** rows triggered the guard (`unguarded = 8.5578`).

---

## 9. Uncertainty

Paired bootstrap comparison of our selected guarded model (`hist_gbr`) minus our best baseline (`species_median`), resampling whole **`intake_local_date` clusters** (`45` test dates, `10,000` resamples, `seed = 42`):

- **Paired difference (`hist_gbr − species_median`):** **`-0.2167` days**
- **95% confidence interval:** **`[-0.5530, +0.1372]` days**

**Why resample `intake_local_date`:** Animals arriving on the same calendar day share shelter crowding, staffing, weekend/holiday closures, and weather, so stays within a day are correlated rather than independent.

**Conclusion:** `hist_gbr` achieves a `-0.2167`-day lower point MAE than `species_median`, **but the 95% interval `[-0.5530, +0.1372]` contains zero**, so an improvement over the species median baseline is **not statistically established** on this 45-day test set.

---

## 10. The model card

Every number in this report comes directly from [`models/los_model.json`](../models/los_model.json) (saved alongside [`models/los_model.joblib`](../models/los_model.joblib)):

| Field | Value in `models/los_model.json` |
|---|---|
| `built_from_run_id` | `c60d677e` (logged in `data/pipeline_log.db` for both `src/build_training.py` and `src/train_model.py`) |
| `training_window` / `test_window` | `["2025-05-04", "2026-09-20"]` (`n=17,316`) / `["2026-09-21", "2026-11-04"]` (`n=1,510`) |
| `censor_buffer_window` | `["2026-11-05", "2026-12-19"]` (`n=860` excluded) |
| `model` & `settings` | `Pipeline(SpeciesAnomalyEstimator(hist_gbr, max_depth=3))`, `{"max_depth": 3}` |
| `metrics` (test MAE, days) | `model=8.5578`, `overall_median=8.7208`, `species_median=8.7745`, `species_life_stage_median=8.9635`, `huber=10.3713`, `ridge=19.2343` |
| `uncertainty` | `-0.2167 [-0.5530, +0.1372]` days (`45` test intake dates, `10,000` resamples, `seed=42`) |
| `guard` | `0` of `1,510` test rows fell back to `species_median` |

---

## 11. What would change the answer

1. **Clinical, weight, and behavioral features at intake:** Recording body weight, veterinary triage severity, and kennel behavior scores would raise the ceiling far more than trying deeper model families on coarse intake categories.
2. **Longer test horizon (`120+` days):** A 4-month test window after a full year of completed stays would narrow the paired bootstrap interval (currently `0.69` days wide across `45` dates) enough to tell whether a `~0.2–0.3` day gain is real.
3. **Survival / binary `> 14 day` triage framing:** Because open stays are right-censored and staff act on *high-risk long-stay alerts*, reframing M7 as survival analysis (or recall at top-20% alert rate for `length_of_stay_days > 14`) would align directly with kennel intervention.
4. **What we would do first:** Ingest animal weight/condition notes if an endpoint becomes available, and evaluate a calibrated `> 14 day` alert classifier on a 90-day censoring buffer.
