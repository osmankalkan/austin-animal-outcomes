# Model Report — Austin Animal Center Intakes & Outcomes

## 1. The problem card

| Item | Answer |
|---|---|
| **Unit** | One row per valid completed shelter stay `(animal_key, intake_at)` in `train_stay_los` (`19,685` total rows spanning `2025-05-04` to `2026-12-19`). To avoid right-censoring bias from animals still in the shelter, the last `45` intake days (`2026-11-05 .. 2026-12-19`, `n = 860`) are excluded as a censoring buffer. That leaves `17,315` training stays (`2025-05-04 .. 2026-09-20`) and `1,510` final test stays (`2026-09-21 .. 2026-11-04`). |
| **Target** | `target_los_days` (`length_of_stay_days`): exact number of days from `intake_at` to primary `outcome_at` for valid completed stays in `fact_stay` (continuous, `>= 0.0`). |
| **Prediction time and horizon** | Prediction is made at `intake_at` (when the animal arrives at the shelter). The horizon is the full stay duration until the animal leaves the shelter (`outcome_at`). |
| **Known at that time** | Intake-time animal attributes (`animal_type`, `life_stage`, `sex`, `primary_breed`, `age_at_intake_days`), intake event details (`intake_type`, `intake_health`), Austin local calendar context (`season`, `weekday`, `is_weekend`, `is_holiday`), the animal's past visit count (`prior_stay_count`), and shelter intake volume for the same species over the previous 7 calendar days (`prior_7d_species_intakes`, computed as of `intake_local_date - 1 day`). |
| **Decision it serves** | Early kennel planning and promotion triage: shelter staff want to spot animals likely to stay a long time right at intake so they can give them foster placement, photos, or adoption promotion earlier. |
| **Cost of errors** | Errors are asymmetric in practice, but we score overall accuracy in days using **MAE (Mean Absolute Error)**. Under-predicting a long stay means an animal misses early promotion and occupies kennel space longer; over-predicting a short stay wastes staff promotion time on an animal that would leave quickly anyway. |
| **Baselines to beat** | Three training-only median baselines: `overall_median` (`8.2309` days), `species_median` (median LOS per canonical `animal_type`, e.g. Cat `8.025`d, Dog `10.2514`d, Wildlife `1.4181`d), and `species_life_stage_median` (median LOS per `(animal_type, life_stage)` with species fallback). |

---

## 2. The training table

The training table `train_stay_los` is built by `src/build_training.py` inside a single atomic SQLite transaction (`BEGIN IMMEDIATE ... COMMIT`). It is a `STRICT` table and reads **only** from the M6 serving layer (`fact_stay`, `dim_animal`, `dim_date`, `fact_daily_species`) — never from M2/M3 tables or `data/raw/`.

- **Grain (exact match to `src/build_training.py`):** `One row per valid completed shelter stay in fact_stay with all features computed as of the intake timestamp.`
- **Current size and span:** `19,685` rows covering Austin local intake dates `2025-05-04 .. 2026-12-19` (built in pipeline run `b1e36326`).
- **Calendar-aligned rolling features:** `prior_7d_species_intakes` sums `fact_daily_species.intake_count` over `[date(intake_local_date, '-7 day'), date(intake_local_date, '-1 day')]` rather than using row-offset `LAG()`, so quiet days with zero intakes never shift the lookback window.

### Automated training table checks (`src/validate.py`)

`src/validate.py` runs three M7 `STOP` checks against `train_stay_los` on every pipeline run:

| Check | Rule verified | Healthy run result |
|---|---|---|
| `STOP-8` | `COUNT(*) FROM train_stay_los == COUNT(*) FROM fact_stay` (valid & completed), `0` unmatched rows, and `0` NULL or negative `target_los_days`. | `PASS` — `train_stay_los=19685, 0 unmatched fact_stay rows, 0 invalid targets` |
| `STOP-9` | `feature_as_of_date == date(intake_local_date, '-1 day')` and `feature_as_of_date < intake_local_date` for every row. | `PASS` — `0 leakage rows; all feature_as_of_date values equal date(intake_local_date, '-1 day')` |
| `STOP-10` | `0` duplicate `(animal_key, intake_at)` keys in `train_stay_los`. | `PASS` — `0 duplicate (animal_key, intake_at) keys in train_stay_los` |

We verified all three checks by breaking temporary copies of the database with `python src/validate.py --test-stops`:

```text
Test STOP-8 (Training Reconciliation):    status=STOP, exit_code=1 -> train_stay_los (19490) != valid completed fact_stay (19491)
Test STOP-9 (Training As-Of Leakage):     status=STOP, exit_code=1 -> feature_as_of_date != intake_local_date - 1 day: 1; feature_as_of_date >= intake_local_date: 1
Test STOP-10 (Training Grain Duplicate):  status=STOP, exit_code=1 -> duplicate train_stay_los (animal_key, intake_at) keys=1
------------------------------------------------------------------------
STOP CHECK SELF-TEST RESULT: ALL 10 STOP CHECKS VERIFIED
```

---

## 3. Leakage audit

Every feature entering `src/train_model.py` (5 numeric + 8 categorical = 13 features) and every fitted transformer or statistic is audited below.

| Feature / Fitted Object | Comes from (table, column) | Becomes known at | Known by the prediction time? | Fitted on |
|---|---|---|---|---|
| `age_at_intake_days` | `dim_animal.date_of_birth` + `dim_date.local_date` | Intake (or vet exam update) | Almost *(see Type 1 note)* | — (imputed on training rows only) |
| `is_weekend` | `dim_date.is_weekend` (via `intake_date_key`) | Calendar date of intake | Yes | — |
| `is_holiday` | `dim_date.is_holiday` (via `intake_date_key`) | Calendar date of intake | Yes | — |
| `prior_stay_count` | `fact_stay` count where `prev.intake_at < f.intake_at` | Strictly before `intake_at` | Yes | — |
| `prior_7d_species_intakes` | `fact_daily_species.intake_count` over `[d-7 .. d-1]` | End of `intake_local_date - 1 day` | Yes | — |
| `animal_type` | `dim_animal.animal_type` | At intake | Almost *(see Type 1 note)* | — |
| `life_stage` | `dim_animal.life_stage` | At intake (from age or raw type) | Almost *(see Type 1 note)* | — |
| `sex` | `dim_animal.sex` | At intake (or vet exam update) | Almost *(see Type 1 note)* | — |
| `primary_breed` | `dim_animal.primary_breed` | At intake (or staff update) | Almost *(see Type 1 note)* | — |
| `intake_type` | `fact_stay.intake_type` | At intake | Yes | — |
| `intake_health` | `fact_stay.intake_health` | At intake | Yes | — |
| `season` | `dim_date.season` (via `intake_date_key`) | Calendar date of intake | Yes | — |
| `weekday` | `dim_date.weekday` (via `intake_date_key`) | Calendar date of intake | Yes | — |
| `SimpleImputer` (numeric median & cat `"MISSING"`) | Fitted inside `Pipeline` | Training step | Yes | Training rows only |
| `StandardScaler` (numeric, Ridge & Huber only) | Fitted inside `Pipeline` | Training step | Yes | Training rows only |
| `OneHotEncoder(min_frequency=20)` | Fitted inside `Pipeline` | Training step | Yes | Training rows only |
| Baselines (`overall_median`, `species_median`, `species_life_stage_median`) | `train_stay_los.target_los_days` | Training step | Yes | Training rows only |
| Input range guard bounds (`age_min/max`, `prior_7d_max`, `prior_stay_max`) | `train_stay_los` numeric columns | Training step | Yes | Training rows only |

> **Note on `Almost` (`dim_animal` SCD Type 1):** As documented in [docs/design.md](design.md), `dim_animal` stores the latest staff/vet correction for `sex`, `date_of_birth`, `primary_breed`, and `animal_type`. Across snapshots, only ~0.2–1.1% of animals have a post-intake correction (for example, `sex` updated from `Unknown` to `Male` during exam). This is a minor Type 1 limitation, not outcome leakage, and we record it openly here and in the model card.

### Removed features

The following columns from the serving and cleaned layers are **explicitly excluded** from `train_stay_los` and `src/train_model.py`:

- **Exit-time leakage columns (known only when the stay ends):** `outcome_at`, `outcome_date_key`, `outcome_status`, `spayed_neutered` (recorded at outcome), `euthanasia_reason`, `is_adopted`, `is_long_stay_14d`, and `days_in_shelter`. Using any of these would leak the future exit into an intake-time prediction.
- **Uninformative high-cardinality column:** `primary_color` was excluded because it explains almost none of the variance in length of stay ($R^2 \approx 0.007$) and adds noise to the one-hot matrix.

---

## 4. Baselines and evaluation design

### Baselines

We compare all models against three simple median baselines fitted **strictly on training rows only** (`fit_baselines()` in `src/train_model.py`):

1. `overall_median`: predicts the single training median (`8.2309` days) for every animal.
2. `species_median`: predicts the training median for each canonical `animal_type` (falling back to `overall_median` for unseen species).
3. `species_life_stage_median`: predicts the training median for each `(animal_type, life_stage)` pair (falling back to `species_median`, then `overall_median`).

### Temporal split and censoring buffer

Shelter data arrives over time and shows strong seasonal waves, so rows are **never shuffled**. We split `train_stay_los` (`n = 19,685`) strictly by `intake_local_date`:

| Partition | Date window (`intake_local_date`) | Rows (`n`) | Purpose |
|---|---|---:|---|
| **Training window** | `2025-05-04 .. 2026-09-20` | `17,315` | Fit baselines, preprocessors, models, guard bounds, and rolling-origin dev folds |
| **Final test window** | `2026-09-21 .. 2026-11-04` (45 days) | `1,510` | Evaluated **once** at the end after model and hyperparameter selection are frozen |
| **Right-censoring buffer** | `2026-11-05 .. 2026-12-19` (45 days) | `860` *(excluded)* | Excluded because animals entering in the last 45 days who are still in the shelter have no outcome yet; keeping only completed stays from this window would bias targets toward artificially short stays |

### Development folds

All model selection and hyperparameter tuning use **4 weekly rolling-origin folds** at the tail of the training window:
- Fold 1: `2026-08-24 .. 2026-08-30`
- Fold 2: `2026-08-31 .. 2026-09-06`
- Fold 3: `2026-09-07 .. 2026-09-13`
- Fold 4: `2026-09-14 .. 2026-09-20`

Inside each fold, every baseline, imputer, scaler, encoder, and estimator is refitted strictly on rows with `intake_local_date < val_start`.

### Choice of metric (MAE)

We evaluate models with **Mean Absolute Error (MAE, in days)** rather than RMSE. Shelter length of stay is heavily right-skewed (median ~8 days, long tail >100–400 days). RMSE squares large errors and gets dominated by a small number of rare long-term medical or court-hold stays, whereas MAE measures typical day-level error directly and matches the median-based baselines.

---

## 5. Models and tuning

We tested three model families, each wrapped in a single `scikit-learn Pipeline` with a `ColumnTransformer` (`SimpleImputer`, `OneHotEncoder(min_frequency=20, handle_unknown="ignore")`, and `StandardScaler` for linear models). Predictions are clipped at `>= 0.0` days.

| Model family | Loss / objective | Tuned hyperparameter grid | Best setting (by dev MAE) | Mean Dev MAE (days) | 4-Fold Dev MAEs (days) |
|---|---|---|---|---:|---|
| `overall_median` *(baseline)* | Training median | — | — | `10.3345` | — |
| `species_median` *(best baseline)* | Group training median | — | — | `10.1523` | — |
| `species_life_stage_median` *(baseline)* | Group training median | — | — | `10.3282` | — |
| `Ridge` | Squared error ($L_2$) | `alpha` in `(1, 10, 100, 500, 1000)` | `alpha = 1000.0` | `20.8493` | `19.3149, 21.9709, 21.208, 20.9035` |
| `HuberRegressor` | Robust Huber (`epsilon=1.35`) | `alpha` in `(0.01, 0.1, 1, 10, 100)` | `alpha = 10.0` | `11.8931` | `10.7893, 13.2068, 12.307, 11.2692` |
| **`HistGradientBoostingRegressor`** *(selected)* | **`absolute_error` ($L_1$)** | `max_depth` in `(3, 5, 8)` (`max_iter=200`, `lr=0.05`) | **`max_depth = 3`** | **`10.8255`** | `8.7502, 12.0947, 11.4144, 11.0428` |

### Grid search detail (mean dev MAE across 4 rolling-origin folds)

- **`Ridge`:** `alpha=1.0` (`23.8687`), `10.0` (`23.6206`), `100.0` (`22.1783`), `500.0` (`21.0569`), `1000.0` (`20.8493`). Even at heavy regularization, squared-error regression predicts toward the right-skewed mean rather than the median, causing high MAE.
- **`HuberRegressor`:** `alpha=0.01` (`14.4244`), `0.1` (`14.1987`), `1.0` (`12.856`), `10.0` (`11.8931`), `100.0` (`11.9853`). Much better than Ridge because Huber loss reduces outlier pull.
- **`HistGradientBoostingRegressor` (`loss="absolute_error"`):** `max_depth=3` (`10.8255`), `max_depth=5` (`11.4948`), `max_depth=8` (`11.5428`). Shallow trees (`max_depth=3`) generalize best on the rolling-origin folds, while deeper trees overfit noise.

**Selected model:** `hist_gbr` (`max_depth=3`) is selected strictly by lowest model mean dev MAE (`10.8255` days), with `species_median` (`10.1523` dev MAE) as the primary baseline to beat. Notice already on development folds that even the best tuned model (`10.8255`d) does **not** beat `species_median` (`10.1523`d) — an early sign of a tight predictability ceiling, examined in Sections 6–9.

---

## 6. Diagnosis

| Model / Baseline | Dev MAE (days) | Train MAE (days) | Test MAE (days) |
|---|---:|---:|---:|
| `overall_median` *(baseline)* | `10.3345` | `21.4763` | `8.7208` |
| `species_median` *(best baseline by dev)* | `10.1523` | `21.3704` | `8.7745` |
| `species_life_stage_median` *(baseline)* | `10.3282` | `21.3171` | `8.9632` |
| `ridge` (`alpha=1000.0`) | `20.8493` | `24.8414` | `19.1786` |
| `huber` (`alpha=10.0`) | `11.8931` | `21.0136` | `10.3833` |
| **`hist_gbr` (`max_depth=3`, selected)** | **`10.8255`** | **`19.8856`** | **`8.5096`** |

*(Note why `Train MAE` is ~`21` days while `Test MAE` is ~`8.5` days: the training window includes completed ultra-long medical/court holds of `100–484` days, whereas in the more recent 45-day test window stays still in the shelter past `45–90` days have not exited yet.)*

**Diagnosis (which of the three problems):**
1. **A few rows decide everything (outliers & skewed tail):** `Ridge` ($L_2$ loss) gets `19.1786` test MAE—more than double the baseline—because squared error pulls predictions toward rare `100–484`-day stays. Switching to a robust loss (`HuberRegressor`) immediately cuts test MAE from `19.1786` to `10.3833` days, and using `absolute_error` ($L_1$) in `HistGradientBoostingRegressor` cuts it further to `8.5096` days.
2. **Too little information (low ceiling):** Even with the right loss and shallow trees (`max_depth=3`), `hist_gbr` (`19.8856` train vs `10.8255` dev) is not badly overfitting relative to the baselines (`21.3704` train vs `10.1523` dev). The main reason it only edges out `species_median` by `-0.26` days on the test set is that intake-time metadata cannot see what actually drives long shelter stays (see Section 7).

---

## 7. The ceiling

We estimated the predictability ceiling strictly on the training rows (`n = 17,315`):

- **Numeric correlation vs. `species_median` residual (`target - species_median`):**
  - Strongest numeric feature: **`prior_7d_species_intakes`**, with $r = -0.0623$.
  - Single-feature linear floor: $\sqrt{1 - r^2} = \sqrt{1 - (-0.0623)^2} = \mathbf{0.9981}$ (at most a **0.19%** reduction in error from the strongest numeric feature alone).
  - Other numeric correlations are even smaller: `age_at_intake_days` (`+0.0206`), `is_weekend` (`-0.0077`), `prior_stay_count` (`-0.0004`), `is_holiday` (`-0.0003`).
- **Categorical training $R^2$ (variance explained on `target_los_days`):**
  - `primary_breed`: **`0.0992`** *(strongest signal in the entire table)*
  - `animal_type`: `0.0185`
  - `intake_type`: `0.0081`

**Reading our result against the ceiling:** Numeric intake-time features carry almost no linear signal (`sqrt(1 - r^2) = 0.9981`). Adding `primary_breed` (`R² = 0.0992`) gave `hist_gbr` a modest point-estimate gain of **`0.2649` days (`3.0%` lower MAE than `species_median`)**, which is realistic and completely consistent with such a low ceiling.

---

## 8. Results

Single comparison table on the final test set (`2026-09-21 .. 2026-11-04`, `n = 1,510` stays across `45` intake dates; lower MAE is better):

| Forecast | MAE on Final Test Set (days) | Mean Dev MAE (4 rolling folds) | Notes |
|---|---:|---:|---|
| `overall_median` *(baseline)* | `8.7208` | `10.3345` | Single training median (`8.2309`d) |
| `species_median` *(best baseline by dev)* | `8.7745` | **`10.1523`** | Primary baseline chosen on dev folds |
| `species_life_stage_median` *(baseline)* | `8.9632` | `10.3282` | `(animal_type, life_stage)` median |
| `ridge` (`alpha=1000.0`) | `19.1786` | `20.8493` | L2 loss pulled up by extreme right tail |
| `huber` (`alpha=10.0`) | `10.3833` | `11.8931` | Robust loss halves Ridge's error |
| **`hist_gbr` (`max_depth=3`, guarded)** | **`8.5096`** | `10.8255` | `0 / 1,510` guard fallbacks (`unguarded = 8.5096`) |

**Input range guard:** Configured to fall back to `species_median` if `age_at_intake_days` is outside `[0.0, 8035.0]`, `prior_7d_species_intakes > 290`, or `prior_stay_count > 4`. On the final test set, **`0` of `1,510`** rows triggered the guard.

---

## 9. Uncertainty

We compared the selected guarded model (`hist_gbr`) against the best development baseline (`species_median`) using a **paired bootstrap over the `45` independent test intake dates** (`10,000` resamples, `seed = 42`):

- **Paired difference (`hist_gbr − species_median`):** **`-0.2649` days**
- **95% confidence interval:** **`[-0.5966, +0.0948]` days**

**Why resample intake dates instead of individual stays?** Multiple animals entering on the same day share shelter crowding, staffing, weather, and holiday conditions, so individual rows are not independent; resampling whole intake dates (`intake_local_date`) keeps that within-day correlation intact.

**Honest conclusion:** Although `hist_gbr` has a slightly lower point MAE (`8.5096` vs `8.7745` days), the 95% confidence interval **`[-0.5966, +0.0948]` includes zero**. Therefore, a reliable improvement over `species_median` is **not statistically established** on this 45-day test window.

---

## 10. The model card

Every number in this report is read directly from [`models/los_model.json`](../models/los_model.json), generated automatically by `src/train_model.py` (artifact saved to `models/los_model.joblib`):

| Field | Value in `models/los_model.json` |
|---|---|
| `built_from_run_id` | `b1e36326` |
| `training_window` / `test_window` | `["2025-05-04", "2026-09-20"]` (`n=17,315`) / `["2026-09-21", "2026-11-04"]` (`n=1,510`) |
| `censor_buffer_window` | `["2026-11-05", "2026-12-19"]` (`n=860` excluded) |
| `includes_primary_breed` | `true` (`13` total features) |
| `model` & `settings` | `hist_gbr`, `{"max_depth": 3}` |
| `best_baseline_by_dev` | `species_median` (`dev=10.1523`, `test=8.7745`) |
| `metrics` (test MAE) | `model=8.5096`, `overall_median=8.7208`, `species_median=8.7745`, `species_life_stage_median=8.9632` |
| `uncertainty` | `-0.2649 [-0.5966, +0.0948]` days (`45` test dates, `10,000` resamples, `seed=42`) |
| `guard` | `0 / 1,510` test rows fell back to `species_median` |

**Known limits (from model card):**
- Excludes the most recent 45 intake days as a right-censoring buffer; very long stays (>45 days) in the test window are still slightly underrepresented if not yet discharged.
- `dim_animal` uses SCD Type 1 (latest vet/staff correction); rare post-intake edits (~0.2–1.1%) are reflected in the table.
- No clinical notes, weight, behavior scores, foster availability, or adoption-event promotion data are stored in the pipeline.
- Rare species (`Other`, `Livestock`) have very few stays and rely on regularization or species median fallback.

---

## 11. What would change the answer

1. **Richer intake-time data (biggest impact):** Adding animal weight, medical triage severity/notes, behavioral assessment scores, and live foster/kennel capacity would attack the low ceiling directly.
2. **A longer history and test window:** With `120+` test days instead of `45` (and completed stays across a full year), the right-censoring buffer would no longer truncate recent long stays and the paired bootstrap interval would be narrower.
3. **Framing as classification or survival analysis:** Because shelter stays are right-censored and staff care most about spotting long stays early, a survival model (accounting for still-open stays) or a binary classifier for `length_of_stay_days > 14` would match the operational decision better than point-day regression.
4. **First thing we would do next:** Collect `weight` and medical condition flags from the shelter's intake exam notes (if published) and evaluate a binary `> 14 day` long-stay classifier using recall at a fixed alert budget.
