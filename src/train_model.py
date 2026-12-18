"""
Milestone M7 — Honest Model Training & Evaluation (`src/train_model.py`).

Trains and evaluates intake-time length-of-stay (`target_los_days`) models from
the M7 `train_stay_los` table using strict temporal splitting, a right-censoring
buffer, training-only baselines and preprocessing inside scikit-learn Pipelines,
rolling-origin development tuning, a single final test evaluation, an input
range guard, paired bootstrap uncertainty over intake dates, and a machine-
readable model card (`models/los_model.json`) alongside `models/los_model.joblib`.

Rules enforced:
- Reads `train_stay_los` strictly read-only (`mode=ro`, `PRAGMA query_only = ON`).
- Zero SQL string formatting anywhere (static SQL + `?` placeholders only).
- Every fitted object (baselines, imputer, scaler, encoder, estimator, guard
  bounds, ceiling correlation) is fitted strictly on training rows only.
- Hyperparameters and winning model selection use rolling-origin folds inside
  the training window; the final test set is evaluated once at the end.
- `built_from_run_id` is passed via `--run-id` or `PIPELINE_RUN_ID` by
  `src/run_pipeline.py` (never `"unknown"`).
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import sys

import joblib
import numpy as np
import pandas as pd
from sklearn.compose import ColumnTransformer
from sklearn.ensemble import HistGradientBoostingRegressor
from sklearn.impute import SimpleImputer
from sklearn.linear_model import HuberRegressor, Ridge
from sklearn.metrics import mean_absolute_error
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import OneHotEncoder, StandardScaler

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from src.db import get_db_path, get_run_time  # noqa: E402

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

MODELS_DIR = ROOT_DIR / "models"
DEFAULT_MODEL_PATH = MODELS_DIR / "los_model.joblib"
DEFAULT_CARD_PATH = MODELS_DIR / "los_model.json"
DEFAULT_LOG_DB = ROOT_DIR / "data" / "pipeline_log.db"

# ---------------------------------------------------------------------------
# Named Split, Tuning, and Bootstrap Constants
# ---------------------------------------------------------------------------
# Exclude the most recent 45 intake days so still-open stays do not bias
# completed-stay targets toward artificially short lengths of stay.
CENSOR_BUFFER_DAYS = 45

# Hold out the 45 days immediately before the censoring buffer as the single-use
# final test set.
TEST_WINDOW_DAYS = 45

# Rolling-origin development folds inside the end of the training window.
DEV_FOLD_WEEKS = 4
DEV_FOLD_STEP_DAYS = 7

# Minimum category frequency for OneHotEncoder (fitted on training rows only).
MIN_CATEGORY_FREQUENCY = 20

# Hyperparameter grids (chosen strictly by mean MAE on development folds).
RIDGE_ALPHAS = (1.0, 10.0, 100.0, 500.0, 1000.0)
HUBER_ALPHAS = (0.01, 0.1, 1.0, 10.0, 100.0)
HGB_MAX_DEPTHS = (3, 5, 8)
HGB_RANDOM_STATE = 42

# Paired bootstrap over independent intake dates (intake_local_date).
BOOTSTRAP_RESAMPLES = 10_000
BOOTSTRAP_SEED = 42

# ---------------------------------------------------------------------------
# Static SQL Statements (zero string formatting)
# ---------------------------------------------------------------------------
SQL_TABLE_INFO = "PRAGMA table_info(train_stay_los);"

SQL_SELECT_BASE = """
SELECT
    animal_key,
    intake_at,
    intake_date_key,
    intake_local_date,
    feature_as_of_date,
    animal_type,
    life_stage,
    sex,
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
FROM train_stay_los
ORDER BY intake_local_date, intake_at, animal_key;
"""

SQL_SELECT_WITH_BREED = """
SELECT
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
FROM train_stay_los
ORDER BY intake_local_date, intake_at, animal_key;
"""

SQL_LATEST_TRAINING_RUN_ID = """
SELECT run_id
FROM pipeline_run
WHERE step = ?
  AND exit_code = 0
ORDER BY finished_at DESC
LIMIT 1;
"""

NUMERIC_FEATURES = [
    "age_at_intake_days",
    "is_weekend",
    "is_holiday",
    "prior_stay_count",
    "prior_7d_species_intakes",
]

BASE_CATEGORICAL_FEATURES = [
    "animal_type",
    "life_stage",
    "sex",
    "intake_type",
    "intake_health",
    "season",
    "weekday",
]


def connect_readonly(db_path: Path) -> sqlite3.Connection:
    """Opens SQLite in strict read-only mode."""
    uri = f"file:{db_path.resolve().as_posix()}?mode=ro"
    con = sqlite3.connect(uri, uri=True)
    con.execute("PRAGMA query_only = ON;")
    return con


def resolve_run_id(cli_run_id: str | None, log_db_path: Path = DEFAULT_LOG_DB) -> str:
    """Resolves a real non-unknown run_id from CLI, env, or pipeline_log.db."""
    for candidate in (cli_run_id, os.environ.get("PIPELINE_RUN_ID")):
        if candidate and candidate.strip() and candidate.strip().lower() != "unknown":
            return candidate.strip()
    if log_db_path.exists():
        con = connect_readonly(log_db_path)
        try:
            row = con.execute(SQL_LATEST_TRAINING_RUN_ID, ("src/build_training.py",)).fetchone()
            if row and row[0]:
                return str(row[0])
        finally:
            con.close()
    return "manual_" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def load_training_dataframe(db_path: Path) -> tuple[pd.DataFrame, list[str], bool]:
    """Loads `train_stay_los` read-only and detects optional `primary_breed` column."""
    if not db_path.exists():
        raise FileNotFoundError(f"Database not found: {db_path}")
    con = connect_readonly(db_path)
    try:
        cols = [row[1] for row in con.execute(SQL_TABLE_INFO).fetchall()]
        if not cols:
            raise RuntimeError("Table `train_stay_los` not found. Run `python src/build_training.py` first.")
        has_breed = "primary_breed" in cols
        sql = SQL_SELECT_WITH_BREED if has_breed else SQL_SELECT_BASE
        df = pd.read_sql_query(sql, con)
    finally:
        con.close()

    cat_features = list(BASE_CATEGORICAL_FEATURES)
    if has_breed:
        cat_features.insert(3, "primary_breed")
    return df, cat_features, has_breed


def make_temporal_split(
    df: pd.DataFrame,
) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, dict[str, str]]:
    """
    Splits chronologically into train, final test, and excluded right-censor buffer.
    Never shuffles rows.
    """
    dates = pd.to_datetime(df["intake_local_date"])
    max_date = dates.max()
    test_end = max_date - pd.Timedelta(days=CENSOR_BUFFER_DAYS)
    test_start = test_end - pd.Timedelta(days=TEST_WINDOW_DAYS - 1)
    train_end = test_start - pd.Timedelta(days=1)

    train_df = df.loc[dates <= train_end].copy().reset_index(drop=True)
    test_df = df.loc[(dates >= test_start) & (dates <= test_end)].copy().reset_index(drop=True)
    buffer_df = df.loc[dates > test_end].copy().reset_index(drop=True)

    meta = {
        "data_min_date": str(dates.min().date()),
        "data_max_date": str(max_date.date()),
        "train_start": str(pd.to_datetime(train_df["intake_local_date"]).min().date()),
        "train_end": str(pd.to_datetime(train_df["intake_local_date"]).max().date()),
        "test_start": str(pd.to_datetime(test_df["intake_local_date"]).min().date()),
        "test_end": str(pd.to_datetime(test_df["intake_local_date"]).max().date()),
        "buffer_start": str((test_end + pd.Timedelta(days=1)).date()),
        "buffer_end": str(max_date.date()),
    }
    return train_df, test_df, buffer_df, meta


def development_folds(
    train_df: pd.DataFrame,
    weeks: int = DEV_FOLD_WEEKS,
    step_days: int = DEV_FOLD_STEP_DAYS,
) -> list[tuple[pd.DataFrame, pd.DataFrame, str]]:
    """
    Returns rolling-origin weekly folds at the tail of `train_df`.
    Each fold fits strictly on rows before the validation week.
    """
    dates = pd.to_datetime(train_df["intake_local_date"])
    end = dates.max() + pd.Timedelta(days=1)
    folds: list[tuple[pd.DataFrame, pd.DataFrame, str]] = []
    for k in range(weeks, 0, -1):
        val_start = end - pd.Timedelta(days=step_days * k)
        val_end = val_start + pd.Timedelta(days=step_days)
        fit_mask = dates < val_start
        val_mask = (dates >= val_start) & (dates < val_end)
        if fit_mask.sum() > 0 and val_mask.sum() > 0:
            label = f"{val_start.date()}..{(val_end - pd.Timedelta(days=1)).date()}"
            folds.append((train_df.loc[fit_mask], train_df.loc[val_mask], label))
    return folds


def fit_baselines(fit_df: pd.DataFrame) -> dict:
    """Fits median-based baselines (MAE-optimal) strictly on `fit_df`."""
    overall = float(fit_df["target_los_days"].median())
    by_species = fit_df.groupby("animal_type")["target_los_days"].median().to_dict()
    by_species_stage = (
        fit_df.groupby(["animal_type", "life_stage"])["target_los_days"].median().to_dict()
    )
    return {
        "overall_median": overall,
        "species_median": {str(k): float(v) for k, v in by_species.items()},
        "species_life_stage_median": {
            f"{k[0]}|{k[1]}": float(v) for k, v in by_species_stage.items()
        },
    }


def predict_baselines(df: pd.DataFrame, baselines: dict) -> dict[str, np.ndarray]:
    """Generates baseline predictions without peeking at `df` targets."""
    overall = baselines["overall_median"]
    sp_map = baselines["species_median"]
    sps_map = baselines["species_life_stage_median"]

    pred_overall = np.full(len(df), overall, dtype=float)
    pred_species = np.array(
        [sp_map.get(str(sp), overall) for sp in df["animal_type"]], dtype=float
    )
    pred_sps = np.array(
        [
            sps_map.get(f"{sp}|{ls}", sp_map.get(str(sp), overall))
            for sp, ls in zip(df["animal_type"], df["life_stage"])
        ],
        dtype=float,
    )
    return {
        "overall_median": pred_overall,
        "species_median": pred_species,
        "species_life_stage_median": pred_sps,
    }


def build_preprocessor(cat_features: list[str], scale_numeric: bool = True) -> ColumnTransformer:
    """Builds a preprocessing ColumnTransformer fitted strictly inside a Pipeline."""
    num_steps: list[tuple[str, object]] = [("imputer", SimpleImputer(strategy="median"))]
    if scale_numeric:
        num_steps.append(("scaler", StandardScaler()))
    cat_steps: list[tuple[str, object]] = [
        ("imputer", SimpleImputer(strategy="constant", fill_value="MISSING")),
        (
            "encoder",
            OneHotEncoder(
                handle_unknown="ignore",
                min_frequency=MIN_CATEGORY_FREQUENCY,
                sparse_output=False,
            ),
        ),
    ]
    return ColumnTransformer(
        transformers=[
            ("num", Pipeline(num_steps), NUMERIC_FEATURES),
            ("cat", Pipeline(cat_steps), cat_features),
        ],
        remainder="drop",
    )


def make_pipeline(model_name: str, param_value: float | int, cat_features: list[str]) -> Pipeline:
    """Constructs a single scikit-learn Pipeline for the requested model family."""
    if model_name == "ridge":
        estimator = Ridge(alpha=float(param_value))
        scale = True
    elif model_name == "huber":
        estimator = HuberRegressor(alpha=float(param_value), max_iter=500, epsilon=1.35)
        scale = True
    elif model_name == "hist_gbr":
        estimator = HistGradientBoostingRegressor(
            loss="absolute_error",
            max_depth=int(param_value),
            max_iter=200,
            learning_rate=0.05,
            random_state=HGB_RANDOM_STATE,
        )
        scale = False
    else:
        raise ValueError(f"Unknown model_name: {model_name}")
    return Pipeline(
        steps=[
            ("prep", build_preprocessor(cat_features, scale_numeric=scale)),
            ("model", estimator),
        ]
    )


def tune_model(
    model_name: str,
    grid: tuple[float | int, ...],
    folds: list[tuple[pd.DataFrame, pd.DataFrame, str]],
    feature_cols: list[str],
    cat_features: list[str],
) -> tuple[float | int, dict[str, float], list[float]]:
    """Selects hyperparameter strictly by mean MAE over rolling-origin dev folds."""
    scores: dict[str, float] = {}
    fold_scores_by_param: dict[str, list[float]] = {}
    for val in grid:
        f_maes: list[float] = []
        for fit_df, val_df, _ in folds:
            pipe = make_pipeline(model_name, val, cat_features)
            pipe.fit(fit_df[feature_cols], fit_df["target_los_days"].to_numpy())
            preds = np.clip(pipe.predict(val_df[feature_cols]), 0.0, None)
            f_maes.append(float(mean_absolute_error(val_df["target_los_days"], preds)))
        key = str(val)
        scores[key] = round(float(np.mean(f_maes)), 4)
        fold_scores_by_param[key] = [round(x, 4) for x in f_maes]

    best_val = min(grid, key=lambda v: scores[str(v)])
    return best_val, scores, fold_scores_by_param[str(best_val)]


def fit_guard_bounds(train_df: pd.DataFrame) -> dict[str, float]:
    """Computes training-only range bounds for the fallback guard."""
    age_valid = train_df["age_at_intake_days"].dropna()
    return {
        "age_min": float(age_valid.min()) if len(age_valid) else 0.0,
        "age_max": float(age_valid.max()) if len(age_valid) else 0.0,
        "prior_7d_max": float(train_df["prior_7d_species_intakes"].max()),
        "prior_stay_max": float(train_df["prior_stay_count"].max()),
    }


def apply_guard(
    df: pd.DataFrame,
    raw_preds: np.ndarray,
    fallback_preds: np.ndarray,
    bounds: dict[str, float],
) -> tuple[np.ndarray, int]:
    """Falls back to baseline whenever a numeric input lies outside its training range."""
    age = df["age_at_intake_days"].to_numpy(dtype=float)
    age_out = np.isfinite(age) & ((age < bounds["age_min"]) | (age > bounds["age_max"]))
    prior7_out = df["prior_7d_species_intakes"].to_numpy(dtype=float) > bounds["prior_7d_max"]
    stays_out = df["prior_stay_count"].to_numpy(dtype=float) > bounds["prior_stay_max"]
    outside = age_out | prior7_out | stays_out
    guarded = np.where(outside, fallback_preds, np.clip(raw_preds, 0.0, None))
    return guarded, int(outside.sum())


def compute_ceiling_estimate(train_df: pd.DataFrame, baselines: dict) -> dict:
    """
    Computes training-only residual-correlation ceiling relative to species_median.
    Reports strongest numeric correlation r with (target - species_median) and
    sqrt(1 - r^2), plus categorical eta^2 for intake_type and (if present) primary_breed.
    """
    y = train_df["target_los_days"].to_numpy(dtype=float)
    base = predict_baselines(train_df, baselines)["species_median"]
    resid = y - base

    num_corrs: dict[str, float] = {}
    for col in NUMERIC_FEATURES:
        vals = train_df[col].to_numpy(dtype=float)
        mask = np.isfinite(vals)
        if mask.sum() > 2 and np.std(vals[mask]) > 0 and np.std(resid[mask]) > 0:
            r = float(np.corrcoef(vals[mask], resid[mask])[0, 1])
            num_corrs[col] = round(r, 4)

    strongest_col = max(num_corrs, key=lambda k: abs(num_corrs[k]))
    r_max = num_corrs[strongest_col]
    linear_floor_ratio = float(np.sqrt(max(0.0, 1.0 - r_max ** 2)))

    # Training-only R^2 (variance explained) of key categorical group means on y
    ss_tot = float(np.sum((y - y.mean()) ** 2))
    cat_r2: dict[str, float] = {}
    for col in [c for c in ("animal_type", "intake_type", "primary_breed") if c in train_df.columns]:
        grp_means = train_df.groupby(col, dropna=False)["target_los_days"].transform("mean").to_numpy()
        ss_between = float(np.sum((grp_means - y.mean()) ** 2))
        cat_r2[col] = round(ss_between / ss_tot, 4) if ss_tot > 0 else 0.0

    return {
        "strongest_numeric_feature": strongest_col,
        "strongest_numeric_r_vs_species_residual": r_max,
        "sqrt_1_minus_r2": round(linear_floor_ratio, 4),
        "numeric_correlations_vs_species_residual": num_corrs,
        "categorical_train_r2": cat_r2,
    }


def paired_bootstrap_mae_diff(
    units: pd.Series,
    err_model: np.ndarray,
    err_baseline: np.ndarray,
    n_resamples: int = BOOTSTRAP_RESAMPLES,
    seed: int = BOOTSTRAP_SEED,
) -> tuple[float, float, float, int]:
    """
    Vectorized paired bootstrap of MAE(model) - MAE(baseline) resampling whole
    independent units (`intake_local_date`). Negative difference means model wins.
    """
    frame = pd.DataFrame({"a": err_model, "b": err_baseline, "u": units.to_numpy()})
    grouped = frame.groupby("u", sort=True)
    sum_a = grouped["a"].sum().to_numpy(dtype=float)
    sum_b = grouped["b"].sum().to_numpy(dtype=float)
    counts = grouped.size().to_numpy(dtype=float)
    n_units = len(counts)

    rng = np.random.default_rng(seed)
    draws = rng.integers(0, n_units, size=(n_resamples, n_units))
    diffs = (sum_a[draws].sum(axis=1) - sum_b[draws].sum(axis=1)) / counts[draws].sum(axis=1)
    point = float(err_model.mean() - err_baseline.mean())
    low, high = np.percentile(diffs, [2.5, 97.5])
    return round(point, 4), round(float(low), 4), round(float(high), 4), n_units


def train_and_evaluate(
    db_path: Path | None = None,
    run_time: str | None = None,
    run_id: str | None = None,
    model_path: Path = DEFAULT_MODEL_PATH,
    card_path: Path = DEFAULT_CARD_PATH,
) -> dict:
    """Runs full honest M7 training, tuning, single test evaluation, and card export."""
    resolved_db = db_path if db_path is not None else get_db_path()
    resolved_run_time = get_run_time(run_time)
    resolved_run_id = resolve_run_id(run_id)

    df, cat_features, has_breed = load_training_dataframe(resolved_db)
    feature_cols = NUMERIC_FEATURES + cat_features
    train_df, test_df, buffer_df, split_meta = make_temporal_split(df)
    folds = development_folds(train_df)

    # 1. Fit baselines on train only & evaluate on dev folds
    train_baselines = fit_baselines(train_df)
    base_dev_maes: dict[str, list[float]] = {k: [] for k in train_baselines}
    for fit_df, val_df, _ in folds:
        fb = fit_baselines(fit_df)
        vp = predict_baselines(val_df, fb)
        for name, preds in vp.items():
            base_dev_maes[name].append(float(mean_absolute_error(val_df["target_los_days"], preds)))
    base_dev_mean = {k: round(float(np.mean(v)), 4) for k, v in base_dev_maes.items()}

    # 2. Tune each model family strictly on rolling-origin development folds
    grids: dict[str, tuple[float | int, ...]] = {
        "ridge": RIDGE_ALPHAS,
        "huber": HUBER_ALPHAS,
        "hist_gbr": HGB_MAX_DEPTHS,
    }
    tuning_results: dict[str, dict] = {}
    for m_name, grid in grids.items():
        best_param, grid_scores, best_fold_scores = tune_model(
            m_name, grid, folds, feature_cols, cat_features
        )
        tuning_results[m_name] = {
            "best_param": best_param,
            "dev_mae_mean": grid_scores[str(best_param)],
            "dev_fold_maes": best_fold_scores,
            "grid_scores": grid_scores,
        }

    # Pick winning model strictly by development MAE (never by test MAE!)
    best_model_name = min(tuning_results, key=lambda k: tuning_results[k]["dev_mae_mean"])
    best_baseline_name = min(base_dev_mean, key=lambda k: base_dev_mean[k])

    # 3. Fit guard bounds and all final models on full train_df
    guard_bounds = fit_guard_bounds(train_df)
    y_train = train_df["target_los_days"].to_numpy(dtype=float)
    y_test = test_df["target_los_days"].to_numpy(dtype=float)

    train_base_preds = predict_baselines(train_df, train_baselines)
    test_base_preds = predict_baselines(test_df, train_baselines)

    all_metrics: dict[str, dict] = {}
    for b_name in train_baselines:
        all_metrics[b_name] = {
            "family": "baseline",
            "dev_mae": base_dev_mean[b_name],
            "train_mae": round(float(mean_absolute_error(y_train, train_base_preds[b_name])), 4),
            "test_mae": round(float(mean_absolute_error(y_test, test_base_preds[b_name])), 4),
        }

    fitted_pipelines: dict[str, Pipeline] = {}
    best_test_preds_guarded: np.ndarray | None = None
    best_test_preds_unguarded: np.ndarray | None = None
    best_guard_count = 0

    for m_name, info in tuning_results.items():
        pipe = make_pipeline(m_name, info["best_param"], cat_features)
        pipe.fit(train_df[feature_cols], y_train)
        fitted_pipelines[m_name] = pipe

        tr_pred = np.clip(pipe.predict(train_df[feature_cols]), 0.0, None)
        te_pred_raw = np.clip(pipe.predict(test_df[feature_cols]), 0.0, None)
        te_pred_guarded, fb_count = apply_guard(
            test_df, te_pred_raw, test_base_preds["species_median"], guard_bounds
        )
        all_metrics[m_name] = {
            "family": "model",
            "best_param": info["best_param"],
            "dev_mae": info["dev_mae_mean"],
            "train_mae": round(float(mean_absolute_error(y_train, tr_pred)), 4),
            "test_mae_unguarded": round(float(mean_absolute_error(y_test, te_pred_raw)), 4),
            "test_mae": round(float(mean_absolute_error(y_test, te_pred_guarded)), 4),
            "guard_fallbacks": fb_count,
        }
        if m_name == best_model_name:
            best_test_preds_guarded = te_pred_guarded
            best_test_preds_unguarded = te_pred_raw
            best_guard_count = fb_count

    assert best_test_preds_guarded is not None and best_test_preds_unguarded is not None

    # 4. Paired bootstrap over intake_local_date (best guarded model vs best baseline)
    err_model = np.abs(y_test - best_test_preds_guarded)
    err_base = np.abs(y_test - test_base_preds[best_baseline_name])
    diff_pt, diff_lo, diff_hi, n_test_days = paired_bootstrap_mae_diff(
        test_df["intake_local_date"], err_model, err_base
    )

    # 5. Training-only ceiling estimate
    ceiling = compute_ceiling_estimate(train_df, train_baselines)

    # 6. Save model artifact and JSON model card
    model_path.parent.mkdir(parents=True, exist_ok=True)
    card_path.parent.mkdir(parents=True, exist_ok=True)
    joblib.dump(fitted_pipelines[best_model_name], model_path)

    param_key = "max_depth" if best_model_name == "hist_gbr" else "alpha"
    card = {
        "target": "length_of_stay_days (days from intake_at to primary outcome_at for valid completed stays in fact_stay)",
        "unit": "One row per valid completed shelter stay (animal_key, intake_at) with intake_local_date <= max_date - 45 days",
        "prediction_time": "At intake_at, using only intake-time attributes and calendar-aligned prior-day features (feature_as_of_date = intake_local_date - 1 day)",
        "built_from_run_id": resolved_run_id,
        "run_time": resolved_run_time,
        "rows": {
            "total_train_stay_los": int(len(df)),
            "train_rows": int(len(train_df)),
            "test_rows": int(len(test_df)),
            "censor_buffer_rows_excluded": int(len(buffer_df)),
        },
        "training_window": [split_meta["train_start"], split_meta["train_end"]],
        "test_window": [split_meta["test_start"], split_meta["test_end"]],
        "censor_buffer_window": [split_meta["buffer_start"], split_meta["buffer_end"]],
        "features": feature_cols,
        "includes_primary_breed": has_breed,
        "model": best_model_name,
        "settings": {param_key: tuning_results[best_model_name]["best_param"]},
        "settings_chosen_by": (
            f"Lowest mean MAE over {len(folds)} rolling-origin weekly folds at the end of the "
            f"training window ({', '.join(lbl for _, _, lbl in folds)}); all preprocessors and "
            f"baselines refitted inside each fold."
        ),
        "baselines": {
            "overall_median": round(train_baselines["overall_median"], 4),
            "species_median": {k: round(v, 4) for k, v in sorted(train_baselines["species_median"].items())},
            "species_life_stage_median": "Training-only median grouped by (animal_type, life_stage) with species fallback",
        },
        "best_baseline_by_dev": best_baseline_name,
        "metrics": {
            "metric": "MAE (days)",
            "model": all_metrics[best_model_name]["test_mae"],
            "model_unguarded": all_metrics[best_model_name]["test_mae_unguarded"],
            "overall_median": all_metrics["overall_median"]["test_mae"],
            "species_median": all_metrics["species_median"]["test_mae"],
            "species_life_stage_median": all_metrics["species_life_stage_median"]["test_mae"],
        },
        "all_metrics": all_metrics,
        "tuning_results": tuning_results,
        "uncertainty": (
            f"{best_model_name} (guarded) - {best_baseline_name}, paired bootstrap over "
            f"{n_test_days} test intake dates, {BOOTSTRAP_RESAMPLES:,} resamples (seed={BOOTSTRAP_SEED}): "
            f"{diff_pt:+.4f} [{diff_lo:+.4f}, {diff_hi:+.4f}] days"
        ),
        "uncertainty_values": {
            "diff_mae_days": diff_pt,
            "ci95_low": diff_lo,
            "ci95_high": diff_hi,
            "n_test_days": n_test_days,
            "resamples": BOOTSTRAP_RESAMPLES,
            "seed": BOOTSTRAP_SEED,
        },
        "guard": (
            f"Fall back to species_median when age_at_intake_days outside "
            f"[{guard_bounds['age_min']:.1f}, {guard_bounds['age_max']:.1f}], "
            f"prior_7d_species_intakes > {guard_bounds['prior_7d_max']:.0f}, or "
            f"prior_stay_count > {guard_bounds['prior_stay_max']:.0f}; "
            f"{best_guard_count} of {len(test_df)} test rows fell back."
        ),
        "guard_bounds": guard_bounds,
        "guard_fallback_count": best_guard_count,
        "ceiling": ceiling,
        "known_limits": [
            "Excludes the most recent 45 intake days as a right-censoring buffer; very long stays (>45 days) in the test window are still slightly underrepresented if not yet discharged.",
            "dim_animal attributes use SCD Type 1 (latest vet/staff correction); rare post-intake edits to sex, date_of_birth, or primary_breed (~0.2-1.1%) are reflected in the current table.",
            "No clinical notes, weight, behavior scores, foster availability, or adoption-event promotion data are stored in the pipeline.",
            "Rare species (Other, Livestock) have very few stays and rely heavily on pooled regularization or species median fallback.",
        ],
    }

    card_path.write_text(json.dumps(card, indent=2) + "\n", encoding="utf-8")

    print("=" * 72)
    print("AUSTIN ANIMAL CENTER -- M7 HONEST MODEL TRAINING & EVALUATION")
    print("=" * 72)
    print(f"built_from_run_id : {resolved_run_id} | includes_primary_breed={has_breed}")
    print(f"train window      : {split_meta['train_start']} .. {split_meta['train_end']} (n={len(train_df):,})")
    print(f"test window       : {split_meta['test_start']} .. {split_meta['test_end']} (n={len(test_df):,}, {n_test_days} days)")
    print(f"censor buffer     : {split_meta['buffer_start']} .. {split_meta['buffer_end']} (n={len(buffer_df):,} excluded)")
    print("-" * 72)
    print(f"{'Name':28s} {'Dev MAE':>10s} {'Train MAE':>10s} {'Test MAE':>10s}")
    for name, m in all_metrics.items():
        tag = " *" if name == best_model_name else ""
        print(f"{name + tag:28s} {m['dev_mae']:10.4f} {m['train_mae']:10.4f} {m['test_mae']:10.4f}")
    print("-" * 72)
    print(f"Uncertainty : {card['uncertainty']}")
    print(f"Guard       : {best_guard_count}/{len(test_df)} test rows fell back to species_median")
    print(f"Saved model : {model_path}")
    print(f"Saved card  : {card_path}")
    print(
        f"STATUS: OK | model={best_model_name} | test_mae={all_metrics[best_model_name]['test_mae']:.4f} "
        f"| baseline={best_baseline_name}:{all_metrics[best_baseline_name]['test_mae']:.4f} "
        f"| diff={diff_pt:+.4f} [{diff_lo:+.4f}, {diff_hi:+.4f}]"
    )
    return card


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Train and honestly evaluate M7 length-of-stay models from train_stay_los."
    )
    parser.add_argument("--db", default=None, help="Optional SQLite DB path.")
    parser.add_argument("--run-time", default=None, help="Optional ISO 8601 UTC run timestamp.")
    parser.add_argument("--run-id", default=None, help="Pipeline run_id recorded in pipeline_run.")
    parser.add_argument("--model-out", default=str(DEFAULT_MODEL_PATH), help="Output joblib path.")
    parser.add_argument("--card-out", default=str(DEFAULT_CARD_PATH), help="Output JSON card path.")
    return parser


def main() -> int:
    args = build_arg_parser().parse_args()
    try:
        train_and_evaluate(
            db_path=Path(args.db) if args.db else None,
            run_time=args.run_time,
            run_id=args.run_id,
            model_path=Path(args.model_out),
            card_path=Path(args.card_out),
        )
        return 0
    except Exception as exc:
        print(f"TRAIN MODEL FAILED: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
