"""
Phase 1 chunk 2: triple-barrier labels, purged/embargoed CV, schema
guard, calibrated-bundle overwrite protection, metrics reporting.

Pins the behaviours that used to be broken:
- labels describe the live exit system (profit-lock vs ATR stop vs
  time/EOD), path-aware, conservative on both-touch and gap-through;
- CV folds slice TIME across symbols, purge label overlap, embargo;
- a schema-mismatched model bundle is refused (fail closed), never
  silently realigned;
- the EOD retrain cannot overwrite a calibrated bundle with an
  uncalibrated one;
- a training run reports per-fold AUC/Brier and stamps the bundle.
"""

import numpy as np
import pandas as pd
import pytest

from config import RiskConfig
from features import FEATURE_COLUMNS, FEATURE_SCHEMA_VERSION
from labels import barrier_levels, triple_barrier_labels
from ml_cv import purged_kfold_splits

RISK = RiskConfig()  # US defaults: profit-lock +0.75%, stop floor -2.5%


def _bars(rows, start="2026-01-05 09:30", freq="5min", tz="America/New_York"):
    idx = pd.date_range(start, periods=len(rows), freq=freq, tz=tz)
    df = pd.DataFrame(rows, columns=["Open", "High", "Low", "Close"], index=idx)
    df["Volume"] = 1000.0
    df["atr"] = 0.0  # stop = floor 2.5% unless a test sets ATR
    return df


FLAT = (100.0, 100.1, 99.9, 100.0)


# ---------------------------------------------------------------- labels

def test_barrier_levels_come_from_risk_config():
    upper, lower = barrier_levels(100.0, atr=0.0, risk=RISK)
    assert upper == pytest.approx(100.75)
    assert lower == pytest.approx(97.5)
    # ATR widens the stop: 2*ATR/price = 4% > floor.
    _, lower_atr = barrier_levels(100.0, atr=2.0, risk=RISK)
    assert lower_atr == pytest.approx(96.0)
    # ...capped at 5%.
    _, lower_cap = barrier_levels(100.0, atr=10.0, risk=RISK)
    assert lower_cap == pytest.approx(95.0)


def test_upper_barrier_first_labels_one():
    df = _bars([FLAT, (100.0, 101.0, 99.9, 100.9), FLAT, FLAT])
    out = triple_barrier_labels(df, RISK, horizon_bars=3)
    assert out["label"].iloc[0] == 1
    assert out["outcome"].iloc[0] == "upper"
    assert out["label_end"].iloc[0] == df.index[1]


def test_lower_barrier_first_labels_zero_even_if_it_recovers():
    # Dips through the stop, then rallies through the upper barrier:
    # live, the position is already stopped out. Old point-to-point
    # label (+0.75% at horizon) called this a win.
    df = _bars([FLAT, (100.0, 100.2, 97.0, 98.0),
                (98.0, 102.0, 98.0, 101.5), FLAT])
    out = triple_barrier_labels(df, RISK, horizon_bars=3)
    assert out["label"].iloc[0] == 0
    assert out["outcome"].iloc[0] == "lower"


def test_both_barriers_same_bar_is_conservative_lower():
    df = _bars([FLAT, (100.0, 101.0, 97.0, 100.0), FLAT, FLAT])
    out = triple_barrier_labels(df, RISK, horizon_bars=3)
    assert out["label"].iloc[0] == 0
    assert out["outcome"].iloc[0] == "lower"


def test_gap_through_lower_counts_before_recovery():
    df = _bars([FLAT, (96.0, 101.5, 95.5, 101.0), FLAT, FLAT])
    out = triple_barrier_labels(df, RISK, horizon_bars=3)
    assert out["label"].iloc[0] == 0
    assert out["outcome"].iloc[0] == "lower"


def test_gap_through_upper_labels_one():
    df = _bars([FLAT, (101.0, 101.2, 100.8, 101.0), FLAT, FLAT])
    out = triple_barrier_labels(df, RISK, horizon_bars=3)
    assert out["label"].iloc[0] == 1
    assert out["outcome"].iloc[0] == "upper"


def test_time_barrier_labels_by_expiry_sign():
    up = _bars([FLAT, (100.0, 100.4, 99.9, 100.3),
                (100.3, 100.5, 100.1, 100.4), FLAT])
    out = triple_barrier_labels(up, RISK, horizon_bars=2)
    assert out["outcome"].iloc[0] == "time"
    assert out["label"].iloc[0] == 1  # EOD exit banks +0.4%

    down = _bars([FLAT, (100.0, 100.1, 99.6, 99.8),
                  (99.8, 99.9, 99.5, 99.7), FLAT])
    out = triple_barrier_labels(down, RISK, horizon_bars=2)
    assert out["outcome"].iloc[0] == "time"
    assert out["label"].iloc[0] == 0


def test_day_horizon_truncates_at_session_close():
    # Signal at 15:50, one bar left today; tomorrow gaps up through
    # the upper barrier. EOD flatten means tomorrow is irrelevant.
    idx = pd.DatetimeIndex([
        "2026-01-05 15:50", "2026-01-05 15:55",
        "2026-01-06 09:30", "2026-01-06 09:35",
    ]).tz_localize("America/New_York")
    df = pd.DataFrame(
        {"Open": [100.0, 100.0, 102.0, 102.0],
         "High": [100.1, 100.2, 102.5, 102.5],
         "Low": [99.9, 99.9, 101.5, 101.5],
         "Close": [100.0, 100.1, 102.0, 102.0],
         "Volume": 1000.0, "atr": 0.0}, index=idx)
    out = triple_barrier_labels(df, RISK, horizon_bars=36,
                                same_session_only=True)
    assert out["outcome"].iloc[0] == "time"
    assert out["label_end"].iloc[0] == idx[1]
    # Signal on the session's last bar: unobservable, not fabricated.
    assert np.isnan(out["label"].iloc[1])


def test_unobservable_horizon_is_nan_not_fabricated():
    df = _bars([FLAT, FLAT, FLAT])
    out = triple_barrier_labels(df, RISK, horizon_bars=5)
    assert out["label"].isna().all()


# -------------------------------------------------------------------- CV

def _cv_frame(n_days=50, symbols=("AAA", "BBB", "CCC")):
    rows = []
    for sym in symbols:
        for d in range(n_days):
            ts = pd.Timestamp("2026-01-01", tz="America/New_York") + pd.Timedelta(days=d)
            rows.append({"symbol": sym, "timestamp": ts,
                         "label_end": ts + pd.Timedelta(days=5)})
    return pd.DataFrame(rows)


def test_cv_folds_slice_time_across_all_symbols():
    df = _cv_frame()
    # Symbol-major order, exactly what the old concat produced.
    splits = list(purged_kfold_splits(df["timestamp"], df["label_end"],
                                      n_splits=5,
                                      embargo=pd.Timedelta(days=5)))
    assert len(splits) == 5
    for train_idx, test_idx in splits:
        # Every fold tests every symbol (old folds tested symbol blocks).
        assert set(df["symbol"].iloc[test_idx]) == {"AAA", "BBB", "CCC"}
        assert len(set(test_idx) & set(train_idx)) == 0


def test_cv_purges_label_overlap_and_embargoes():
    df = _cv_frame()
    embargo = pd.Timedelta(days=5)
    for train_idx, test_idx in purged_kfold_splits(
            df["timestamp"], df["label_end"], n_splits=5, embargo=embargo):
        test_start = df["timestamp"].iloc[test_idx].min()
        test_end = df["timestamp"].iloc[test_idx].max()
        train = df.iloc[train_idx]
        # No training label was decided by prices inside the test span.
        overlap = (train["timestamp"] <= test_end) & (train["label_end"] >= test_start)
        assert not overlap.any()
        # Nothing starts inside the embargo window after the test fold.
        in_embargo = (train["timestamp"] > test_end) & (
            train["timestamp"] <= test_end + embargo)
        assert not in_embargo.any()


def test_cv_test_folds_partition_all_samples():
    df = _cv_frame()
    seen = []
    for _, test_idx in purged_kfold_splits(df["timestamp"], df["label_end"],
                                           n_splits=5,
                                           embargo=pd.Timedelta(days=5)):
        seen.extend(test_idx.tolist())
    assert sorted(seen) == list(range(len(df)))


# --------------------------------------------------------- schema guard

def _validator_with_bundle(tmp_path, monkeypatch, bundle):
    import joblib
    from ai_validator import AIValidator
    path = tmp_path / "ml_validator_model_US_day.pkl"
    joblib.dump(bundle, path)
    validator = object.__new__(AIValidator)
    validator.enabled = True
    validator.active_market = "US"
    validator._in_docker = False
    monkeypatch.setattr(validator, "_get_model_path", lambda mode: str(path))
    return validator


class _FakeModel:
    def __init__(self, columns):
        self.feature_names_in_ = np.array(columns)

    def predict_proba(self, X):
        return np.array([[0.4, 0.6]] * len(X))


def test_old_schema_bundle_is_refused(tmp_path, monkeypatch):
    old_columns = FEATURE_COLUMNS[:5] + ["sentiment_score"] + FEATURE_COLUMNS[5:]
    bundle = {"model": _FakeModel(old_columns), "calibrator": object(),
              "feature_columns": old_columns, "schema_version": 1}
    validator = _validator_with_bundle(tmp_path, monkeypatch, bundle)
    model, calibrator = validator._load_single_model("day")
    assert model is None and calibrator is None


def test_current_schema_bundle_loads(tmp_path, monkeypatch):
    bundle = {"model": _FakeModel(FEATURE_COLUMNS), "calibrator": None,
              "feature_columns": FEATURE_COLUMNS,
              "schema_version": FEATURE_SCHEMA_VERSION}
    validator = _validator_with_bundle(tmp_path, monkeypatch, bundle)
    model, _ = validator._load_single_model("day")
    assert model is not None


def test_bare_classifier_with_old_schema_is_refused(tmp_path, monkeypatch):
    old_columns = FEATURE_COLUMNS + ["sentiment_score"]
    validator = _validator_with_bundle(tmp_path, monkeypatch,
                                       _FakeModel(old_columns))
    model, _ = validator._load_single_model("day")
    assert model is None


# ------------------------------------------- calibrated-bundle protection

def _cl(tmp_path):
    from continuous_learning import ContinuousLearning
    cl = object.__new__(ContinuousLearning)
    cl.features_log_path = str(tmp_path / "training_features_US.csv")
    cl.model_path = str(tmp_path / "ml_validator_model_US_swing.pkl")
    return cl


def _logged_rows(n=240, start="2026-01-01"):
    rng = np.random.default_rng(7)
    dates = pd.date_range(start, periods=n, freq="D")
    df = pd.DataFrame({col: rng.normal(size=n) for col in FEATURE_COLUMNS})
    df.insert(0, "symbol", "TEST")
    df.insert(0, "date", dates.strftime("%Y-%m-%d"))
    df["target"] = (df["rsi"] + rng.normal(size=n) > 0).astype(int)
    return df


def test_eod_retrain_saves_calibrated_schema_stamped_bundle(tmp_path):
    import joblib
    cl = _cl(tmp_path)
    assert cl._retrain_and_save(_logged_rows()) is True
    bundle = joblib.load(cl.model_path)
    assert bundle["calibrator"] is not None
    assert bundle["feature_columns"] == FEATURE_COLUMNS
    assert bundle["schema_version"] == FEATURE_SCHEMA_VERSION


def test_eod_retrain_refuses_to_overwrite_calibrated_bundle(tmp_path):
    import joblib
    cl = _cl(tmp_path)
    sentinel = {"model": "keep-me", "calibrator": object(),
                "feature_columns": FEATURE_COLUMNS,
                "schema_version": FEATURE_SCHEMA_VERSION}
    joblib.dump(sentinel, cl.model_path)
    # Too few rows for any OOF calibration -> must refuse, not clobber.
    assert cl._retrain_and_save(_logged_rows(n=30)) is False
    assert joblib.load(cl.model_path)["model"] == "keep-me"


# ------------------------------------------------------- training smoke

def test_train_on_synthetic_frame_reports_metrics():
    import ml_trainer
    rng = np.random.default_rng(3)
    frames = []
    for sym in ("AAA", "BBB"):
        n = 600
        close = 100 * np.exp(np.cumsum(rng.normal(0, 0.004, n)))
        idx = pd.date_range("2026-01-05 09:30", periods=n, freq="5min",
                            tz="America/New_York")
        bars = pd.DataFrame(
            {"Open": close, "High": close * 1.003, "Low": close * 0.997,
             "Close": close, "Volume": rng.integers(1000, 5000, n).astype(float)},
            index=idx)
        labelled = ml_trainer._labelled_frame("day", {sym: bars})
        frames.append(labelled)
    full = pd.concat(frames, ignore_index=True)
    bundle, metrics = ml_trainer.train_on_frame(full, "day")
    assert bundle["feature_columns"] == FEATURE_COLUMNS
    assert bundle["schema_version"] == FEATURE_SCHEMA_VERSION
    assert bundle["calibrator"] is not None
    assert metrics["label"] == "triple_barrier"
    assert len(metrics["folds"]) == 5
    for fold in metrics["folds"]:
        assert "auc" in fold and "brier_raw" in fold
        assert "brier_calibrated" in fold
    assert 0.0 <= metrics["pooled_oof"]["auc"] <= 1.0
    assert metrics["pooled_oof"]["n"] > 100
