"""
features.py
===========
THE single definition of the ML feature set, shared by training
(ml_trainer.py), live validation (trend_engine.py -> ai_validator.py),
continuous learning, and research/.

Phase 1 of the US rebuild (2026-12-17). Before this module, training and
live computed the "same" 11 features differently:

- RSI: training used a simple 14-bar mean of gains/losses; live used
  pandas-ta's Wilder RSI.            -> Wilder (the standard definition).
- EMA/MACD signals: training used ewm(adjust=False) seeded at the first
  close and a plain sign() of the gap/histogram; live used pandas-ta
  seeding and, for MACD, extra histogram-direction conditions that could
  return "neutral" where training said +/-1.
                                      -> ewm(adjust=False), plain sign().
- VWAP: training used a 14-bar SMA of typical price (not volume-weighted
  at all); live used cumulative typical-price x volume over the whole
  fetched multi-day window, never resetting at the session boundary.
                                      -> true session VWAP, resetting each
                                         trading day in the market timezone.
- ADX: training and live agreed (14-bar SMA smoothing) but agents/strategy
  used Wilder smoothing for the same quantity.
                                      -> Wilder, matching ATR's family.
- ATR%: training used SMA-of-true-range; live used pandas-ta Wilder ATR.
                                      -> Wilder ATR.
- volume_ratio / bb_position / price_vs_sma50 / rsi_slope: definitions
  already agreed; kept as they were.
- sentiment_score: constant 0.0 in training, real news sentiment live.
  A model trained on a constant feature never splits on it, so the live
  value was pure noise input. Chunk 1 pinned it to 0.0 on every path;
  chunk 2 (2026-12-17) DROPPED it: the vector is 10 features and
  FEATURE_SCHEMA_VERSION bumped to 2. A bundle trained on the old
  11-feature schema is refused at load (ai_validator) rather than
  silently misaligned -- under FAIL_CLOSED_ENTRIES that blocks new
  entries until the retrain publishes a v2 bundle. Sentiment still
  feeds decision_engine's combined score separately.

Warm-up / NaN policy: Wilder indicators are NaN until `period`
observations exist (training dropna()s those rows; live requires enough
bars before analysing). Derived features fall back exactly as the old
code did: adx/atr_pct/price_vs_sma50/rsi_slope -> 0.0, volume_ratio ->
1.0, bb_position -> 0.5. RSI itself stays NaN in the frame; the live
path substitutes 50.0 for display/scoring as it always has.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

#: The 10 ML features, in model-input order (schema v2: sentiment_score
#: dropped 2026-12-17, see module docstring).
FEATURE_COLUMNS = [
    'rsi', 'rsi_slope', 'macd_signal', 'ema_signal', 'vwap_signal',
    'adx', 'atr_pct', 'volume_ratio', 'bb_position', 'price_vs_sma50',
]

#: Feature-schema version stamped into every model bundle
#: (ml_trainer / continuous_learning) and checked at load
#: (ai_validator). Bump on ANY change to FEATURE_COLUMNS or to a
#: feature definition that changes served values: a mismatched bundle
#: must fail closed, never serve misaligned inputs.
#:   v1: 11 features incl. constant sentiment_score placeholder.
#:   v2: 10 features, sentiment dropped (Phase 1 chunk 2).
FEATURE_SCHEMA_VERSION = 2

RSI_PERIOD = 14
EMA_SHORT = 9
EMA_LONG = 21
MACD_FAST = 12
MACD_SLOW = 26
MACD_SIGNAL = 9
ADX_PERIOD = 14
ATR_PERIOD = 14
VOLUME_WINDOW = 20
BB_WINDOW = 20
SMA_LONG = 50


def ema(series: pd.Series, span: int) -> pd.Series:
    """Exponential moving average, seeded at the first observation."""
    return series.ewm(span=span, adjust=False).mean()


def sma(series: pd.Series, window: int) -> pd.Series:
    return series.rolling(window=window).mean()


def _wilder(series: pd.Series, period: int) -> pd.Series:
    """Wilder smoothing: EMA with alpha=1/period, NaN until warmed up."""
    return series.ewm(alpha=1.0 / period, adjust=False,
                      min_periods=period).mean()


def rsi(close: pd.Series, period: int = RSI_PERIOD) -> pd.Series:
    """Wilder RSI. 100 when there are gains and no losses, 50 when flat."""
    delta = close.diff()
    gain = delta.clip(lower=0)
    loss = (-delta).clip(lower=0)
    avg_gain = _wilder(gain, period)
    avg_loss = _wilder(loss, period)
    rs = avg_gain / avg_loss.replace(0, np.nan)
    out = 100 - (100 / (1 + rs))
    out = out.where(avg_loss != 0, 100.0)
    out = out.where(~((avg_gain == 0) & (avg_loss == 0)), 50.0)
    return out


def true_range(high: pd.Series, low: pd.Series, close: pd.Series) -> pd.Series:
    prev_close = close.shift(1)
    return pd.concat(
        [high - low, (high - prev_close).abs(), (low - prev_close).abs()],
        axis=1,
    ).max(axis=1)


def atr(high: pd.Series, low: pd.Series, close: pd.Series,
        period: int = ATR_PERIOD) -> pd.Series:
    """Wilder ATR."""
    return _wilder(true_range(high, low, close), period)


def adx(high: pd.Series, low: pd.Series, close: pd.Series,
        period: int = ADX_PERIOD) -> pd.Series:
    """Wilder ADX."""
    up = high.diff()
    down = -low.diff()
    plus_dm = up.where((up > down) & (up > 0), 0.0)
    minus_dm = down.where((down > up) & (down > 0), 0.0)
    atr_smooth = atr(high, low, close, period)
    plus_di = 100 * _wilder(plus_dm, period) / atr_smooth
    minus_di = 100 * _wilder(minus_dm, period) / atr_smooth
    di_sum = (plus_di + minus_di).replace(0, np.nan)
    dx = 100 * (plus_di - minus_di).abs() / di_sum
    return _wilder(dx, period)


def session_vwap(df: pd.DataFrame, session_tz: str = "America/New_York") -> pd.Series:
    """Volume-weighted average price, resetting every trading session.

    Sessions are calendar days in `session_tz`. A tz-aware index is
    converted to that zone first (Alpaca bars arrive in UTC, yfinance US
    bars in America/New_York); a naive index is taken to already be in
    session-local time. Daily bars therefore each form their own
    one-bar session and VWAP is that bar's typical price -- honest, if
    less informative than the old 14-day typical-price SMA proxy.
    Zero-volume sessions yield NaN rather than a fabricated price.
    """
    typical_price = (df['High'] + df['Low'] + df['Close']) / 3.0
    idx = df.index
    if isinstance(idx, pd.DatetimeIndex):
        if idx.tz is not None:
            session_day = idx.tz_convert(session_tz).normalize()
        else:
            session_day = idx.normalize()
        # tz-aware group keys are fine; strip tz so grouping is by date.
        keys = pd.Series(session_day.tz_localize(None), index=df.index)
    else:
        # No timestamps: the whole frame is one session (old behaviour).
        keys = pd.Series(0, index=df.index)
    pv = typical_price * df['Volume']
    cum_pv = pv.groupby(keys).cumsum()
    cum_vol = df['Volume'].groupby(keys).cumsum()
    vwap = cum_pv / cum_vol.replace(0, np.nan)
    vwap.name = 'vwap'
    return vwap


def _sign(series: pd.Series) -> pd.Series:
    return np.sign(series).fillna(0.0)


def build_features(df: pd.DataFrame,
                   session_tz: str = "America/New_York") -> pd.DataFrame:
    """Add the shared ML features (FEATURE_COLUMNS) to an OHLCV frame.

    Input columns: Open, High, Low, Close, Volume (Title Case, as every
    feed in this repo normalises to). Returns a copy; the caller's frame
    is untouched. Intermediate columns (ema_9, ema_21, macd,
    macd_sig_line, vwap, atr) are kept for inspection/logging.
    """
    df = df.copy()
    close = df['Close'].astype(float)
    high = df['High'].astype(float)
    low = df['Low'].astype(float)
    volume = df['Volume'].astype(float)

    df['rsi'] = rsi(close, RSI_PERIOD)
    df['rsi_slope'] = df['rsi'].diff(3).fillna(0.0)

    df['ema_9'] = ema(close, EMA_SHORT)
    df['ema_21'] = ema(close, EMA_LONG)
    df['ema_signal'] = _sign(df['ema_9'] - df['ema_21'])

    df['macd'] = ema(close, MACD_FAST) - ema(close, MACD_SLOW)
    df['macd_sig_line'] = ema(df['macd'], MACD_SIGNAL)
    df['macd_signal'] = _sign(df['macd'] - df['macd_sig_line'])

    df['vwap'] = session_vwap(df, session_tz)
    df['vwap_signal'] = _sign(close - df['vwap'])

    df['adx'] = adx(high, low, close, ADX_PERIOD).fillna(0.0)
    df['atr'] = atr(high, low, close, ATR_PERIOD)
    df['atr_pct'] = (df['atr'] / close * 100).fillna(0.0)

    avg_vol = volume.rolling(window=VOLUME_WINDOW, min_periods=1).mean()
    df['volume_ratio'] = (volume / avg_vol.replace(0, np.nan)).fillna(1.0)

    sma_bb = sma(close, BB_WINDOW)
    std_bb = close.rolling(window=BB_WINDOW).std()
    bb_upper = sma_bb + 2 * std_bb
    bb_lower = sma_bb - 2 * std_bb
    bb_width = (bb_upper - bb_lower).replace(0, np.nan)
    df['bb_position'] = ((close - bb_lower) / bb_width).clip(0, 1).fillna(0.5)

    sma_long = sma(close, SMA_LONG)
    df['price_vs_sma50'] = ((close / sma_long) - 1.0).fillna(0.0) * 100

    return df


def latest_features(df: pd.DataFrame,
                    session_tz: str = "America/New_York") -> dict:
    """The live-path feature vector: FEATURE_COLUMNS of the last bar.

    This is exactly the last row of build_features() -- the parity test
    pins that identity so train and serve can never drift apart again.
    """
    built = build_features(df, session_tz=session_tz)
    row = built.iloc[-1]
    return {col: float(row[col]) for col in FEATURE_COLUMNS}
