"""
Phase 1 chunk 1: one shared feature pipeline (features.py).

Pins the identities that used to be broken:
- training row == live feature vector on the same bars (parity),
- VWAP resets each session (incl. across a DST boundary),
- research RTH filter is New-York session time in both EST and EDT,
- sentiment is dropped from the schema (v2, chunk 2) on every path,
- golden values for RSI/MACD/ATR/ADX so definition drift is loud.
"""

import numpy as np
import pandas as pd
import pytest

from config import config
from features import (
    FEATURE_COLUMNS,
    FEATURE_SCHEMA_VERSION,
    build_features,
    latest_features,
    session_vwap,
)


def _fixture(n=120, tz="America/New_York", start="2026-01-05 09:30"):
    rng = np.random.default_rng(42)
    close = 100 * np.exp(np.cumsum(rng.normal(0.0005, 0.01, n)))
    idx = pd.date_range(start, periods=n, freq="5min", tz=tz)
    return pd.DataFrame(
        {
            "Open": close,
            "High": close * 1.002,
            "Low": close * 0.998,
            "Close": close,
            "Volume": rng.integers(1000, 5000, n).astype(float),
        },
        index=idx,
    )


# ---------------------------------------------------------------- parity

def test_training_row_equals_live_feature_vector(monkeypatch):
    """ml_trainer.build_features last row == TrendEngine ml_features."""
    import ml_trainer
    import trend_engine
    from trend_engine import TrendEngine

    # Earlier tests reload the config module, so ml_trainer and
    # trend_engine may hold different config objects; pin both.
    monkeypatch.setattr(ml_trainer.config.market, "timezone", "America/New_York")
    monkeypatch.setattr(trend_engine.config.market, "timezone", "America/New_York")

    df = _fixture()
    train_row = ml_trainer.build_features(df).iloc[-1]

    # TrendEngine drops the forming candle, so hand it one extra bar;
    # the analysed bar is then df's last bar, as in training.
    extra = df.iloc[[-1]].copy()
    extra.index = [df.index[-1] + pd.Timedelta(minutes=5)]
    signal = TrendEngine().analyse("TEST", pd.concat([df, extra]))
    assert signal is not None and signal.ml_features is not None

    for col in FEATURE_COLUMNS:
        assert signal.ml_features[col] == pytest.approx(
            float(train_row[col]), rel=0, abs=1e-12), col
    # Scalar TrendSignal fields mirror the shared vector (no rounding).
    assert signal.rsi == signal.ml_features["rsi"]
    assert signal.adx == signal.ml_features["adx"]
    assert signal.atr_pct == signal.ml_features["atr_pct"]


def test_latest_features_is_last_build_row():
    df = _fixture()
    row = build_features(df).iloc[-1]
    latest = latest_features(df)
    for col in FEATURE_COLUMNS:
        assert latest[col] == float(row[col])


def test_ai_validator_feeds_shared_vector_without_sentiment():
    from ai_validator import AIValidator
    from trend_engine import TrendSignal

    captured = {}

    class FakeModel:
        feature_names_in_ = FEATURE_COLUMNS

        def predict_proba(self, X):
            captured["X"] = X
            return np.array([[0.4, 0.6]])

    validator = object.__new__(AIValidator)
    validator.enabled = True
    validator.model_day = FakeModel()
    validator.model_swing = None
    validator.calibrator_day = None
    validator.calibrator_swing = None

    ml = {col: 1.5 for col in FEATURE_COLUMNS}
    signal = TrendSignal(
        symbol="TEST", rsi=55.0, ema_signal="bullish",
        macd_signal="bullish", atr=1.0, vwap_signal="above",
        overall_trend=0.5, current_price=100.0, ml_features=dict(ml),
    )
    # A loud live sentiment must NOT reach the model: sentiment left
    # the feature schema in v2 (it was constant in training).
    prob = validator.get_ml_confidence(signal, sentiment_score=0.9, mode="day")
    assert prob == pytest.approx(0.6)
    fed = captured["X"].iloc[0]
    assert "sentiment_score" not in captured["X"].columns
    assert list(captured["X"].columns) == FEATURE_COLUMNS
    for col in FEATURE_COLUMNS:
        assert fed[col] == ml[col]


def test_sentiment_dropped_from_training_features():
    built = build_features(_fixture())
    assert "sentiment_score" not in built.columns
    assert FEATURE_SCHEMA_VERSION == 2
    assert FEATURE_COLUMNS == [
        'rsi', 'rsi_slope', 'macd_signal', 'ema_signal', 'vwap_signal',
        'adx', 'atr_pct', 'volume_ratio', 'bb_position', 'price_vs_sma50',
    ]


# ------------------------------------------------------------------ VWAP

def test_vwap_resets_each_session():
    idx = pd.DatetimeIndex([
        "2026-01-05 15:55", "2026-01-06 09:30", "2026-01-06 09:35",
    ]).tz_localize("America/New_York")
    df = pd.DataFrame(
        {"Open": [100.0, 200.0, 210.0], "High": [101.0, 201.0, 211.0],
         "Low": [99.0, 199.0, 209.0], "Close": [100.0, 200.0, 210.0],
         "Volume": [1000.0, 1000.0, 1000.0]},
        index=idx,
    )
    vwap = session_vwap(df)
    # Day 2 opens a fresh session: VWAP is that bar's typical price,
    # unpolluted by day 1 (the old cumulative VWAP would read ~150).
    assert vwap.iloc[1] == pytest.approx(200.0)
    assert vwap.iloc[2] == pytest.approx(205.0)


def test_vwap_session_boundary_across_dst():
    # Fri 2026-03-06 is EST (UTC-5); Mon 2026-03-09 is EDT (UTC-4,
    # spring-forward was Sun 2026-03-08). 13:30 UTC Monday is 09:30 EDT
    # -- a new session -- while the same UTC time Friday was 08:30 EST.
    idx = pd.DatetimeIndex([
        "2026-03-06 20:55",  # Fri 15:55 EST
        "2026-03-09 13:30",  # Mon 09:30 EDT
        "2026-03-09 13:35",  # Mon 09:35 EDT
    ]).tz_localize("UTC")
    df = pd.DataFrame(
        {"Open": [100.0, 200.0, 210.0], "High": [101.0, 201.0, 211.0],
         "Low": [99.0, 199.0, 209.0], "Close": [100.0, 200.0, 210.0],
         "Volume": [1000.0, 1000.0, 1000.0]},
        index=idx,
    )
    vwap = session_vwap(df, session_tz="America/New_York")
    assert vwap.iloc[1] == pytest.approx(200.0)
    assert vwap.iloc[2] == pytest.approx(205.0)


def test_daily_bar_vwap_is_typical_price():
    idx = pd.date_range("2026-01-05", periods=3, freq="1D",
                        tz="America/New_York")
    df = pd.DataFrame(
        {"Open": [100.0, 110.0, 120.0], "High": [103.0, 113.0, 123.0],
         "Low": [97.0, 107.0, 117.0], "Close": [101.0, 111.0, 121.0],
         "Volume": [1000.0, 2000.0, 3000.0]},
        index=idx,
    )
    vwap = session_vwap(df)
    typical = (df["High"] + df["Low"] + df["Close"]) / 3
    pd.testing.assert_series_equal(vwap, typical, check_names=False)


# ------------------------------------------------------------- RTH / feed

def test_research_rth_filter_est_and_edt():
    from research.data import filter_us_rth

    def frame(stamps):
        idx = pd.DatetimeIndex(stamps).tz_localize("UTC")
        return pd.DataFrame({"Close": range(len(idx))}, index=idx)

    # EST (January): session is 14:30-21:00 UTC. The old hardcoded
    # 13:30-20:00 UTC window kept 09:00 ET pre-market and dropped
    # 15:55 ET -- both wrong.
    est = frame(["2026-01-05 14:00", "2026-01-05 14:30",
                 "2026-01-05 20:55", "2026-01-05 21:00"])
    kept = filter_us_rth(est)
    assert [str(t) for t in kept.index] == [
        "2026-01-05 14:30:00+00:00", "2026-01-05 20:55:00+00:00"]

    # EDT (July): session is 13:30-20:00 UTC.
    edt = frame(["2026-07-06 13:00", "2026-07-06 13:30",
                 "2026-07-06 19:55", "2026-07-06 20:00"])
    kept = filter_us_rth(edt)
    assert [str(t) for t in kept.index] == [
        "2026-07-06 13:30:00+00:00", "2026-07-06 19:55:00+00:00"]


def test_research_feed_matches_shared_config(monkeypatch):
    # Import config fresh: earlier tests reload the config module, so
    # the module-level `config` imported above may be a stale object
    # while research.data reads the current one.
    import config as config_module
    from research.data import _alpaca_feed

    live_config = config_module.config
    assert live_config.alpaca.data_feed == "iex"  # default until SIP decision
    assert _alpaca_feed() == live_config.alpaca.data_feed
    monkeypatch.setattr(live_config.alpaca, "data_feed", "sip")
    assert _alpaca_feed() == "sip"


# ----------------------------------------------------------------- golden

def test_golden_values():
    """Fixed-fixture values; any definition change must update these
    deliberately, with the PR explaining why."""
    built = build_features(_fixture())
    last = built.iloc[-1]
    assert last["rsi"] == pytest.approx(43.02805443215551)
    assert built["rsi"].iloc[20] == pytest.approx(36.738632999988376)
    assert last["macd"] == pytest.approx(-1.3248617450973086)
    assert last["macd_sig_line"] == pytest.approx(-1.4866875859823192)
    assert last["atr"] == pytest.approx(0.8608600121787529)
    assert last["atr_pct"] == pytest.approx(0.8716728397985587)
    assert last["adx"] == pytest.approx(27.178478608682223)
    assert last["vwap"] == pytest.approx(102.85207063838965)
    assert last["bb_position"] == pytest.approx(0.43573401724371497)
    assert last["price_vs_sma50"] == pytest.approx(-3.642709665629318)


def test_research_and_strategy_use_shared_definitions():
    import features
    import research.signals as signals
    from agents.strategy import compute_index_indicators

    assert signals._rsi is features.rsi
    assert signals._true_range is features.true_range

    df = _fixture(n=80)
    ind = compute_index_indicators(df, df)
    expected_adx = features.adx(df["High"], df["Low"], df["Close"]).dropna().iloc[-1]
    assert ind["adx"] == pytest.approx(float(expected_adx))
