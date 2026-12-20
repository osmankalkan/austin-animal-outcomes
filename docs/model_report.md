# Model Report — Austin Animal Center Intakes & Outcomes

## 1. The problem card

| Item | Answer |
|---|---|
| **Unit** | One row per valid completed shelter stay `(animal_key, intake_at)` in `train_stay_los` (`19,491` total rows spanning `2025-05-04` to `2026-12-16`). To avoid right-censoring bias from animals still in the shelter, the last `45` intake days (`2026-11-02 .. 2026-12-16`, `n = 952`) are excluded as a censoring buffer. That leaves `17,098` training stays (`2025-05-04 .. 2026-09-17`) and `1,441` final test stays (`2026-09-18 .. 2026-11-01`). |
| **Target** | `target_los_days` (`length_of_stay_days`): exact number of days from `intake_at` to primary `outcome_at` for valid completed stays in `fact_stay` (continuous, `>= 0.0`). |
| **Prediction time and horizon** | Prediction is made at `intake_at` (when the animal arrives at the shelter). The horizon is the full stay duration until the animal leaves the shelter (`outcome_at`). |
| **Known at that time** | Intake-time animal attributes (`animal_type`, `life_stage`, `sex`, `primary_breed`, `age_at_intake_days`), intake event details (`intake_type`, `intake_health`), Austin local calendar context (`season`, `weekday`, `is_weekend`, `is_holiday`), the animal's past visit count (`prior_stay_count`), and shelter intake volume for the same species over the previous 7 calendar days (`prior_7d_species_intakes`, computed as of `intake_local_date - 1 day`). |
| **Decision it serves** | Early kennel planning and promotion triage: shelter staff want to spot animals likely to stay a long time right at intake so they can give them foster placement, photos, or adoption promotion earlier. |
| **Cost of errors** | Errors are asymmetric in practice, but we score overall accuracy in days using **MAE (Mean Absolute Error)**. Under-predicting a long stay means an animal misses early promotion and occupies kennel space longer; over-predicting a short stay wastes staff promotion time on an animal that would leave quickly anyway. |
| **Baselines to beat** | Three training-only median baselines: `overall_median` (`8.2937` days), `species_median` (median LOS per canonical `animal_type`, e.g. Cat `8.05`d, Dog `10.47`d, Wildlife `3.42`d), and `species_life_stage_median` (median LOS per `(animal_type, life_stage)` with species fallback). |

---

## 2. The training table

The training table `train_stay_los` is built by `src/build_training.py` inside a single atomic SQLite transaction (`BEGIN IMMEDIATE ... COMMIT`). It is a `STRICT` table and reads **only** from the M6 serving layer (`fact_stay`, `dim_animal`, `dim_date`, `fact_daily_species`) — never from M2/M3 tables or `data/raw/`.

- **Grain (exact match to `src/build_training.py`):** `One row per valid completed shelter stay in fact_stay with all features computed as of the intake timestamp.`
- **Current size and span:** `19,491` rows covering Austin local intake dates `2025-05-04 .. 2026-12-16` (built in pipeline run `5beefbea`).
- **Calendar-aligned rolling features:** `prior_7d_species_intakes` sums `fact_daily_species.intake_count` over `[date(intake_local_date, '-7 day'), date(intake_local_date, '-1 day')]` rather than using row-offset `LAG()`, so quiet days with zero intakes never shift the lookback window.

### Automated training table checks (`src/validate.py`)

`src/validate.py` runs three M7 `STOP` checks against `train_stay_los` on every pipeline run:

| Check | Rule verified | Healthy run result |
|---|---|---|
| `STOP-8` | `COUNT(*) FROM train_stay_los == COUNT(*) FROM fact_stay` (valid & completed), `0` unmatched rows, and `0` NULL or negative `target_los_days`. | `PASS` — `train_stay_los=19491, 0 unmatched fact_stay rows, 0 invalid targets` |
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

1. `overall_median`: predicts the single training median (`8.2937` days) for every animal.
2. `species_median`: predicts the training median for each canonical `animal_type` (falling back to `overall_median` for unseen species).
3. `species_life_stage_median`: predicts the training median for each `(animal_type, life_stage)` pair (falling back to `species_median`, then `overall_median`).

### Temporal split and censoring buffer

Shelter data arrives over time and shows strong seasonal waves, so rows are **never shuffled**. We split `train_stay_los` (`n = 19,491`) strictly by `intake_local_date`:

| Partition | Date window (`intake_local_date`) | Rows (`n`) | Purpose |
|---|---|---:|---|
| **Training window** | `2025-05-04 .. 2026-09-17` | `17,098` | Fit baselines, preprocessors, models, guard bounds, and rolling-origin dev folds |
| **Final test window** | `2026-09-18 .. 2026-11-01` (45 days) | `1,441` | Evaluated **once** at the end after model and hyperparameter selection are frozen |
| **Right-censoring buffer** | `2026-11-02 .. 2026-12-16` (45 days) | `952` *(excluded)* | Excluded because animals entering in the last 45 days who are still in the shelter have no outcome yet; keeping only completed stays from this window would bias targets toward artificially short stays |

### Development folds

All model selection and hyperparameter tuning use **4 weekly rolling-origin folds** at the tail of the training window:
- Fold 1: `2026-08-21 .. 2026-08-27`
- Fold 2: `2026-08-28 .. 2026-09-03`
- Fold 3: `2026-09-04 .. 2026-09-10`
- Fold 4: `2026-09-11 .. 2026-09-17`

Inside each fold, every baseline, imputer, scaler, encoder, and estimator is refitted strictly on rows with `intake_local_date < val_start`.

### Choice of metric (MAE)

We evaluate models with **Mean Absolute Error (MAE, in days)** rather than RMSE. Shelter length of stay is heavily right-skewed (median ~8 days, long tail >100–400 days). RMSE squares large errors and gets dominated by a small number of rare long-term medical or court-hold stays, whereas MAE measures typical day-level error directly and matches the median-based baselines.

---

## 5. Models and tuning

We tested three model families, each wrapped in a single `scikit-learn Pipeline` with a `ColumnTransformer` (`SimpleImputer`, `OneHotEncoder(min_frequency=20, handle_unknown="ignore")`, and `StandardScaler` for linear models). Predictions are clipped at `>= 0.0` days.

| Model family | Loss / objective | Tuned hyperparameter grid | Best setting (by dev MAE) | Mean Dev MAE (days) | 4-Fold Dev MAEs (days) |
|---|---|---|---|---:|---|
| `overall_median` *(baseline)* | Training median | — | — | `10.6204` | — |
| `species_median` *(best baseline)* | Group training median | — | — | `10.5552` | — |
| `species_life_stage_median` *(baseline)* | Group training median | — | — | `10.6747` | — |
| `Ridge` | Squared error ($L_2$) | `alpha` in `(1, 10, 100, 500, 1000)` | `alpha = 1000.0` | `20.6608` | `18.48, 21.62, 21.36, 21.18` |
| `HuberRegressor` | Robust Huber (`epsilon=1.35`) | `alpha` in `(0.01, 0.1, 1, 10, 100)` | `alpha = 10.0` | `12.1482` | `10.52, 13.21, 13.06, 11.80` |
| **`HistGradientBoostingRegressor`** *(selected)* | **`absolute_error` ($L_1$)** | `max_depth` in `(3, 5, 8)` (`max_iter=200`, `lr=0.05`) | **`max_depth = 3`** | **`11.1923`** | `9.51, 11.40, 12.02, 11.84` |

### Grid search detail (mean dev MAE across 4 rolling-origin folds)

- **`Ridge`:** `alpha=1.0` (`23.5224`), `10.0` (`23.2477`), `100.0` (`21.7716`), `500.0` (`20.7761`), `1000.0` (`20.6608`). Even at heavy regularization, squared-error regression predicts toward the right-skewed mean rather than the median, causing high MAE.
- **`HuberRegressor`:** `alpha=0.01` (`14.7349`), `0.1` (`14.4920`), `1.0` (`13.0774`), `10.0` (`12.1482`), `100.0` (`12.2940`). Much better than Ridge because Huber loss reduces outlier pull.
- **`HistGradientBoostingRegressor` (`loss="absolute_error"`):** `max_depth=3` (`11.1923`), `max_depth=5` (`11.6695`), `max_depth=8` (`11.9475`). Shallow trees (`max_depth=3`) generalize best on the rolling-origin folds, while deeper trees overfit noise.

**Selected model:** `hist_gbr` (`max_depth=3`) is selected strictly by lowest model mean dev MAE (`11.1923` days), with `species_median` (`10.5552` dev MAE) as the primary baseline to beat. Notice already on development folds that even the best tuned model (`11.1923`d) does **not** beat `species_median` (`10.5552`d) — an early sign of a tight predictability ceiling, examined in Sections 6–9.

---

## 6. Diagnosis

> *Pending Ferdi (Commit 2/3).*

---

## 7. The ceiling

> *Pending Ferdi (Commit 2/3).*

---

## 8. Results

> *Pending Ferdi (Commit 2/3).*

---

## 9. Uncertainty

> *Pending Ferdi (Commit 2/3).*

---

## 10. The model card

> *Pending Ferdi (Commit 2/3).*

---

## 11. What would change the answer

> *Pending Ferdi (Commit 2/3).*
