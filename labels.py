"""
labels.py
=========
Triple-barrier labels for the ML validator models (Phase 1 chunk 2,
2026-12-17), replacing point-to-point future-return labels.

Why: the old day label was "+0.75% at exactly +36 bars (3h)" and the
swing label "+1% at exactly +5 days". The live exit system never
realises either quantity: wins are harvested by the profit-lock
trailing stop (arms at config.risk.profit_lock_threshold, +0.75% US),
losses are cut by the ATR-dynamic hard stop (floored at
config.risk.stop_loss_pct, -2.5% US), and anything still open is
flattened at EOD. A path that touches +2% then collapses to -3% inside
the horizon was a positive training example for a system that would
have banked a trailing-stop win early -- and a path that drifts to
+0.8% at bar 36 after first dipping through the stop was positive for
a system that would already have been stopped out. The label did not
describe the trade the bot actually takes, which is one reason live
entry confidence ranked barely better than chance (AUC 0.537 on real
trades; 0.444 in the earlier PR #61 measurement).

The label now asks the question the exit system answers: starting at
the signal bar's close, which barrier is touched FIRST within the
horizon?

- upper barrier: entry x (1 + profit_lock_threshold) -- the gain at
  which the profit-lock trailing stop arms. Touching it means the
  trade reached the state where live exits lock in a non-negative
  result (trailing trigger floored at net break-even in
  order_executor.check_exit_conditions). Label 1.
- lower barrier: entry x (1 - dynamic_stop_pct) where the stop
  distance is RiskConfig.dynamic_stop_pct(price, atr) -- the exact
  helper decision_engine prices the live stop with (2xATR, floored at
  stop_loss_pct, capped at 5%). Label 0.
- time barrier: horizon expiry (day model: 36 bars or session close,
  whichever first -- EOD flatten; swing model: 5 daily bars). Label
  by the sign of the expiry return, because that is the P&L the EOD /
  time exit actually realises: > 0 -> 1, else 0.

Path-awareness: barriers are tested against each forward bar's
High/Low, not just closes. Conventions, chosen conservatively:

- A bar whose range touches BOTH barriers labels 0 (lower first):
  intrabar order is unknowable from OHLC, and assuming the win is how
  backtests lie.
- A bar that OPENS beyond a barrier (gap-through) counts as touching
  that barrier at the open, before any intrabar range is considered.
  If it gaps through the lower barrier, label 0 even if the same bar
  later recovers through the upper.
- Entry is the signal bar's Close; the signal bar's own High/Low are
  never used (they are in the past relative to the decision).

Barrier parameters come from config.risk -- the same values the live
exit code reads -- never re-typed here. One deliberate simplification:
the live profit-lock arm is cost-aware (trading_costs
.profit_lock_arm_pct raises it above the configured floor when the
notional is small enough that friction matters). The label uses the
configured floor because training rows have no notional; at the
current account size the arm can sit above +0.75%, so the label is
slightly optimistic about what "reaching the lock" takes. Documented,
not hidden.

Samples whose horizon runs off the end of the available bars get
label NaN (dropped by training) rather than a fabricated time-barrier
outcome -- except day-model samples truncated by session close, which
is a real EOD exit and labels normally.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

#: Outcome codes, for logging/metrics. label is 1 only for UPPER and
#: for a profitable TIME expiry.
OUTCOME_UPPER = "upper"
OUTCOME_LOWER = "lower"
OUTCOME_TIME = "time"


def barrier_levels(entry_price: float, atr: float, risk) -> tuple[float, float]:
    """(upper, lower) barrier prices for a hypothetical entry.

    `risk` is a config.RiskConfig (or anything with profit_lock_threshold
    and dynamic_stop_pct). Single source of truth shared with the live
    exit pricing -- see module docstring.
    """
    upper = entry_price * (1.0 + risk.profit_lock_threshold)
    lower = entry_price * (1.0 - risk.dynamic_stop_pct(entry_price, atr))
    return upper, lower


def _session_days(index: pd.Index, session_tz: str) -> pd.Series:
    """Calendar day of each bar in the market timezone (for EOD cutoff)."""
    if isinstance(index, pd.DatetimeIndex):
        if index.tz is not None:
            days = index.tz_convert(session_tz).normalize()
        else:
            days = index.normalize()
        return pd.Series(days.tz_localize(None), index=index)
    return pd.Series(0, index=index)


def triple_barrier_labels(
    df: pd.DataFrame,
    risk,
    horizon_bars: int,
    session_tz: str = "America/New_York",
    same_session_only: bool = False,
) -> pd.DataFrame:
    """Label every row of an OHLCV(+atr) frame by first barrier touch.

    df needs Open/High/Low/Close and `atr` (features.build_features
    provides it). Returns a frame aligned to df.index with columns:
      label       1.0 / 0.0, NaN when the horizon is not observable
      outcome     'upper' | 'lower' | 'time' | None
      label_end   timestamp of the bar where the outcome was decided
                  (the purge/embargo CV in ml_cv.py keys off this --
                  a sample "knows" prices up to label_end)
      expiry_return  return at the deciding bar's close (diagnostics)

    same_session_only=True (day model) truncates the horizon at the
    session close: the EOD flatten is the time barrier, so a 15:50
    signal has a 2-bar horizon, not 36 bars into tomorrow.
    """
    n = len(df)
    label = np.full(n, np.nan)
    outcome = np.array([None] * n, dtype=object)
    label_end = np.array([pd.NaT] * n, dtype=object)
    expiry_return = np.full(n, np.nan)

    if n == 0:
        return pd.DataFrame(
            {"label": label, "outcome": outcome,
             "label_end": label_end, "expiry_return": expiry_return},
            index=df.index,
        )

    opens = df["Open"].to_numpy(dtype=float)
    highs = df["High"].to_numpy(dtype=float)
    lows = df["Low"].to_numpy(dtype=float)
    closes = df["Close"].to_numpy(dtype=float)
    atrs = df["atr"].to_numpy(dtype=float) if "atr" in df else np.zeros(n)
    days = _session_days(df.index, session_tz).to_numpy()

    for i in range(n):
        entry = closes[i]
        if not np.isfinite(entry) or entry <= 0:
            continue
        upper, lower = barrier_levels(entry, atrs[i], risk)

        last = min(i + horizon_bars, n - 1)
        if same_session_only:
            # Walk to the last bar of this session within the horizon.
            j = i
            while j + 1 <= last and days[j + 1] == days[i]:
                j += 1
            last = j
        if last <= i:
            # No forward bar in the session/data: outcome unobservable.
            # (For same_session_only this is a signal on the session's
            # last bar -- live, that entry would be flattened at once;
            # training on it teaches nothing.)
            continue
        if not same_session_only and i + horizon_bars > n - 1:
            # Horizon runs off the data: do not fabricate a time exit.
            continue

        decided = None
        for j in range(i + 1, last + 1):
            # Gap-through first: the open is the first price of the bar.
            if opens[j] <= lower:
                decided = (0.0, OUTCOME_LOWER, j)
                break
            if opens[j] >= upper:
                decided = (1.0, OUTCOME_UPPER, j)
                break
            hit_lower = lows[j] <= lower
            hit_upper = highs[j] >= upper
            if hit_lower and hit_upper:
                decided = (0.0, OUTCOME_LOWER, j)  # conservative: lower first
                break
            if hit_lower:
                decided = (0.0, OUTCOME_LOWER, j)
                break
            if hit_upper:
                decided = (1.0, OUTCOME_UPPER, j)
                break
        if decided is None:
            ret = closes[last] / entry - 1.0
            decided = (1.0 if ret > 0 else 0.0, OUTCOME_TIME, last)
        lab, out, j = decided
        label[i] = lab
        outcome[i] = out
        label_end[i] = df.index[j]
        expiry_return[i] = closes[j] / entry - 1.0

    return pd.DataFrame(
        {"label": label, "outcome": outcome,
         "label_end": label_end, "expiry_return": expiry_return},
        index=df.index,
    )
