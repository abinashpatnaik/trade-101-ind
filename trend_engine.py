"""
trend_engine.py
===============
Technical-analysis engine that computes a composite trend signal from
RSI, EMA crossover, MACD histogram, ATR, and VWAP.

Returns a TrendSignal dataclass with an overall_trend score in [-1.0, 1.0]
that is consumed by the DecisionEngine.

All indicator math lives in features.py -- the single definition shared
with training (ml_trainer.py) and research. This module only maps the
shared feature row onto TrendSignal labels/scores; it must never grow
its own RSI/MACD/VWAP/ATR/ADX implementation again (Phase 1: the old
pandas-ta live definitions silently disagreed with training's).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Optional

import numpy as np
import pandas as pd
from config import config
from features import FEATURE_COLUMNS, build_features

logger = logging.getLogger(__name__)


@dataclass
class TrendSignal:
    """
    Result produced by TrendEngine.analyse().

    Fields
    ------
    symbol:
        The ticker that was analysed.
    rsi:
        Current RSI value (0–100).
    ema_signal:
        ``'bullish'`` if EMA-short > EMA-long, ``'bearish'`` if EMA-short < EMA-long,
        else ``'neutral'``.
    macd_signal:
        ``'bullish'`` if MACD histogram is positive (or turning up),
        ``'bearish'`` if negative (or turning down), else ``'neutral'``.
    atr:
        Latest ATR value in price units — used for position sizing.
    vwap_signal:
        ``'above'`` if current price > VWAP, else ``'below'``.
    overall_trend:
        Weighted composite score in [-1.0, 1.0].
        Positive → bullish bias; negative → bearish bias.
    current_price:
        Last close price used for VWAP comparison.
    """

    symbol: str
    rsi: float
    ema_signal: str          # 'bullish' | 'bearish' | 'neutral'
    macd_signal: str         # 'bullish' | 'bearish' | 'neutral'
    atr: float
    vwap_signal: str         # 'above' | 'below'
    overall_trend: float     # [-1.0, 1.0]
    current_price: float
    adx: float = 0.0         # Average Directional Index (0-100)
    volume_ratio: float = 1.0  # Current volume / 20-day avg volume
    rsi_slope: float = 0.0     # RSI rate of change (3-period diff)
    atr_pct: float = 0.0       # ATR as % of price (volatility measure)
    bb_position: float = 0.5   # Price position within Bollinger Bands (0-1)
    price_vs_sma50: float = 0.0  # Price distance from SMA50 in %
    # The exact shared feature vector (features.FEATURE_COLUMNS) for the
    # last analysed bar. ai_validator feeds THIS to the model, so live
    # inputs are bit-identical to training rows on the same bars.
    # None only for hand-constructed signals (tests); ai_validator then
    # falls back to mapping the label fields above.
    ml_features: Optional[dict] = None


class TrendEngine:
    """
    Computes technical trend signals for a single equity.

    Design
    ------
    Sub-signals are each normalised to a value in {-1.0, 0.0, +1.0} and
    then combined with equal weights into the overall_trend score.

    Sub-signals and their weights:
        - RSI-based signal      (weight 1 / 4)
        - EMA-crossover signal  (weight 1 / 4)
        - MACD-histogram signal (weight 1 / 4)
        - VWAP-position signal  (weight 1 / 4)

    ATR is computed but not included in the composite score; it is used
    by the DecisionEngine for ATR-based position sizing.

    Usage
    -----
    >>> engine = TrendEngine()
    >>> price_feed = PriceFeed()
    >>> df = price_feed.get_ohlcv('HSBA', period='5d', interval='5m')
    >>> signal = engine.analyse('HSBA', df)
    >>> print(signal.overall_trend)
    """

    # Sub-signal numeric values used in the weighted average.
    _BULLISH_VALUE = 1.0
    _BEARISH_VALUE = -1.0
    _NEUTRAL_VALUE = 0.0

    # Equal weights for the four sub-signals.
    _WEIGHTS = {
        "rsi":  0.25,
        "ema":  0.25,
        "macd": 0.25,
        "vwap": 0.25,
    }

    def __init__(self) -> None:
        self._cfg = config.trend
        logger.debug("TrendEngine initialised.")

    # ------------------------------------------------------------------
    # Internal helpers — individual sub-signals
    # ------------------------------------------------------------------

    def _rsi_score(self, rsi_val: float) -> float:
        """RSI value -> composite-score contribution in [-1, 1].

        +1.0 if RSI < oversold threshold (oversold -> potential long entry)
        -1.0 if RSI > overbought threshold (overbought -> potential short/exit)
        scaled linearly in between (negative -> bullish).
        """
        if rsi_val < self._cfg.rsi_oversold:
            return self._BULLISH_VALUE
        if rsi_val > self._cfg.rsi_overbought:
            return self._BEARISH_VALUE
        mid = 50.0
        half_range = (self._cfg.rsi_overbought - self._cfg.rsi_oversold) / 2.0
        scaled = (rsi_val - mid) / half_range  # -1 -> +1
        return float(np.clip(-scaled, -1.0, 1.0))

    @staticmethod
    def _label(value: float, bullish: str, bearish: str) -> str:
        if value > 0:
            return bullish
        if value < 0:
            return bearish
        return "neutral"

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def analyse(
        self,
        symbol: str,
        df: pd.DataFrame,
    ) -> Optional[TrendSignal]:
        """
        Run the full suite of technical indicators on *df* and return a
        ``TrendSignal``.

        Parameters
        ----------
        symbol:
            The ticker being analysed (for logging only).
        df:
            OHLCV DataFrame with columns Open, High, Low, Close, Volume.
            Must contain at least ``max(ema_long, macd_slow + macd_signal) + 5``
            rows to allow all indicators to compute non-NaN values.

        Returns
        -------
        TrendSignal or None
            Returns None if the DataFrame is invalid or too short for any
            indicator to produce a result.
        """
        if df is None or df.empty:
            logger.warning("TrendEngine.analyse(): empty DataFrame for %s", symbol)
            return None

        required_cols = {"Open", "High", "Low", "Close", "Volume"}
        if not required_cols.issubset(df.columns):
            logger.warning(
                "TrendEngine.analyse(): missing columns for %s. Have: %s",
                symbol, list(df.columns),
            )
            return None

        # Minimum bar count: enough for the longest indicator + buffer.
        min_bars = max(
            self._cfg.ema_long,
            self._cfg.macd_slow + self._cfg.macd_signal,
            self._cfg.rsi_period,
            self._cfg.atr_period,
        ) + 5

        if len(df) < min_bars:
            logger.warning(
                "TrendEngine.analyse(): insufficient bars for %s "
                "(have %d, need %d).",
                symbol, len(df), min_bars,
            )
            return None

        try:
            # Drop the currently forming (incomplete) candle to prevent 
            # mid-minute repainting jitter which causes erratic ML decisions.
            if len(df) > 1:
                df = df.iloc[:-1].copy()

            # One shared feature computation (features.py) -- the same
            # code training rows come from. Session timezone is the
            # market's, so VWAP resets at the local trading-day boundary
            # for both US (America/New_York) and IN (Asia/Kolkata).
            built = build_features(df, session_tz=config.market.timezone)
            row = built.iloc[-1]
            current_price = float(df["Close"].astype(float).iloc[-1])

            ml_features = {col: float(row[col]) for col in FEATURE_COLUMNS}

            # RSI is NaN until warmed up; min_bars normally prevents
            # that, but keep the historical neutral fallback.
            rsi_val = ml_features["rsi"]
            if not np.isfinite(rsi_val):
                rsi_val = 50.0
                ml_features["rsi"] = rsi_val
            rsi_score = self._rsi_score(rsi_val)
            adx_val = ml_features["adx"]
            ema_score = ml_features["ema_signal"]
            macd_score = ml_features["macd_signal"]
            vwap_score = ml_features["vwap_signal"]
            atr_val = float(row["atr"]) if np.isfinite(row["atr"]) else 0.0

            # --- Dynamic Regime Detection ---
            w_rsi = self._WEIGHTS["rsi"]
            w_ema = self._WEIGHTS["ema"]
            w_macd = self._WEIGHTS["macd"]
            w_vwap = self._WEIGHTS["vwap"]

            # If market is strongly trending, RSI overbought is normal momentum
            if adx_val >= 25.0:
                if rsi_score < 0:  # Suppress RSI overbought bearish penalty
                    rsi_score = 0.0
                    logger.debug("Strong trend (ADX=%.1f) detected for %s, suppressing RSI overbought penalty.", adx_val, symbol)
                # Shift weight from RSI to EMA/MACD momentum
                w_rsi = 0.0
                w_ema += 0.125
                w_macd += 0.125

            # --- Weighted composite score ---
            overall_trend = (
                w_rsi  * rsi_score
                + w_ema  * ema_score
                + w_macd * macd_score
                + w_vwap * vwap_score
            )
            # Clip to guarantee [-1, 1] even with floating-point imprecision.
            overall_trend = float(np.clip(overall_trend, -1.0, 1.0))

            # Full precision, no rounding: ml_features must stay
            # bit-identical to a training row on the same bars, and the
            # scalar fields mirror it (display layers format as needed).
            signal = TrendSignal(
                symbol=symbol,
                rsi=rsi_val,
                ema_signal=self._label(ema_score, "bullish", "bearish"),
                macd_signal=self._label(macd_score, "bullish", "bearish"),
                atr=atr_val,
                vwap_signal=self._label(vwap_score, "above", "below"),
                overall_trend=overall_trend,
                current_price=current_price,
                adx=adx_val,
                volume_ratio=ml_features["volume_ratio"],
                rsi_slope=ml_features["rsi_slope"],
                atr_pct=ml_features["atr_pct"],
                bb_position=ml_features["bb_position"],
                price_vs_sma50=ml_features["price_vs_sma50"],
                ml_features=ml_features,
            )

            logger.info(
                "TrendSignal %s: rsi=%.1f ema=%s macd=%s vwap=%s "
                "atr=%.4f adx=%.1f vol_ratio=%.2f overall=%.4f",
                symbol, signal.rsi, signal.ema_signal, signal.macd_signal,
                signal.vwap_signal, signal.atr, signal.adx, signal.volume_ratio,
                signal.overall_trend,
            )
            return signal

        except Exception as exc:
            logger.error(
                "TrendEngine.analyse() failed for %s: %s",
                symbol, exc, exc_info=True,
            )
            return None
