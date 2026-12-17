"""Phase 1 chunk 3: replay/live parity.

Same synthetic bars through (a) the live path — DecisionEngine with its
clock pinned to the bar + OrderExecutor.check_exit_conditions ticked on
bar extremes — and (b) agents.backtest_sim.replay. Entries, exit reasons
and exit bars must agree. Also pins the Phase 0 gates inside replay
(earliest entry, churn, fail-closed), overnight/gap handling, the ML
sell + swing-veto path, dynamic thresholds, and vetting's
minimum-evidence verdict.
"""

import pandas as pd
import pytest

from agents.backtest_sim import SimParams, replay, verdict, SimResult
from config import config
from decision_engine import DecisionEngine
from order_executor import OpenOrder, OrderExecutor
from trend_engine import TrendSignal

SYM = "TEST"


class FakeTrend:
    """Constant bullish signal (or time-gated via `bullish_until`)."""

    def __init__(self, overall=0.9, bullish_until=None):
        self.overall = overall
        self.bullish_until = bullish_until

    def analyse(self, symbol, window):
        overall = self.overall
        if self.bullish_until is not None and window.index[-1] >= self.bullish_until:
            overall = 0.0
        return TrendSignal(
            symbol=symbol, rsi=50.0, ema_signal="bullish",
            macd_signal="bullish", atr=0.5, vwap_signal="above",
            overall_trend=overall, current_price=float(window["Close"].iloc[-1]),
            adx=30.0, volume_ratio=2.0,
        )


class StubValidator:
    def __init__(self, day=0.9, swing=0.7):
        self.day, self.swing = day, swing
        self.model_day = object()
        self.model_swing = object()
        self.enabled = True

    def get_ml_confidence(self, signal, sentiment, mode="day"):
        return self.day if mode == "day" else self.swing

    def validate_decision(self, symbol, trend_signal_day, trend_signal_swing,
                          sentiment_score, decision, buy_threshold=0.60,
                          record_log=True):
        # Mirror ai_validator's flat bars: BUY needs day >= threshold,
        # SELL needs swing <= 0.40 (the known absolute-threshold veto).
        if decision.action == "BUY" and self.day < buy_threshold:
            decision.action = "HOLD"
        elif decision.action == "SELL" and self.swing > 0.40:
            decision.action = "HOLD"
            decision.reason = "ML Validator (SWING) REJECTED SELL"
        return decision


def bars(rows, start="2026-12-16 09:55", tz="America/New_York"):
    """rows: list of (open, high, low, close) at 5m spacing from start,
    preceded by 5 warmup bars flat at the first open."""
    idx = pd.date_range(start, periods=len(rows) + 5, freq="5min", tz=tz)
    warm = [(rows[0][0],) * 4] * 5
    data = warm + rows
    return pd.DataFrame(
        {"Open": [r[0] for r in data], "High": [r[1] for r in data],
         "Low": [r[2] for r in data], "Close": [r[3] for r in data],
         "Volume": [10000.0] * len(data)},
        index=idx,
    )


@pytest.fixture
def engine(monkeypatch):
    de = DecisionEngine()
    monkeypatch.setattr(config.risk, "earliest_entry_time", "10:00")
    monkeypatch.setattr(config.risk, "earliest_entry_tz", "America/New_York")
    monkeypatch.setattr(config.risk, "max_entries_per_symbol_per_day", 1)
    monkeypatch.setattr(config.risk, "max_trades_per_day", 4)
    monkeypatch.setattr(config.risk, "max_risk_per_trade_pct", 0.0)
    monkeypatch.setattr(config.risk, "max_portfolio_heat_pct", 0.0)
    monkeypatch.setattr(config.ai, "enabled", False)
    monkeypatch.setattr(config.ai, "primary_driver", False)
    monkeypatch.setattr(config.agent, "fail_closed_entries", False)
    de._sig.min_edge_multiple = 0.0
    de._sig.rsi_overbought_block = 0.0
    de._cooldown_seconds = 0
    return de


def params(**kw):
    base = dict(warmup_bars=5, account_value=100_000.0,
                round_trip_cost_pct=0.0018, net_breakeven_pct=0.0012,
                per_notional_costs=False, allow_overnight_hold=False,
                profit_lock_threshold=0.0075, trailing_gap_base=0.008)
    base.update(kw)
    return SimParams(**base)


def live_exit_reason(entry, stop, trail, tick_prices):
    """Feed ticks through the real OrderExecutor (mocked broker)."""
    ex = OrderExecutor.__new__(OrderExecutor)
    ex._ibkr = object()  # not Zerodha -> fractional software path
    ex._open_orders = {SYM: OpenOrder(
        symbol=SYM, entry_order_id=1, order_type="BUY", quantity=0.5,
        entry_price=entry, stop_loss_price=stop, take_profit_price=1099.0,
        is_fractional=True, initial_trailing_pct=trail)}
    ex._trailing_high = {}
    ex._lock_armed = {}
    ex._lock_levels = {}
    ex._dump_state = lambda: None
    for price in tick_prices:
        reason = ex.check_exit_conditions(SYM, price, {})
        if reason:
            return reason
    return None


# ----------------------------------------------------------------------
# Exit parity: live executor vs sim on identical price paths
# ----------------------------------------------------------------------

def test_trailing_stop_parity(engine):
    df = bars([
        (100.0, 100.1, 99.9, 100.0),      # 10:20 entry bar (after warmup)
        (101.0, 102.0, 101.0, 101.8),     # arms lock, high 102
        (101.5, 101.9, 100.8, 100.9),     # low through trail trigger
        (100.9, 101.0, 100.7, 100.8),
    ], start="2026-12-16 09:55")
    result = replay(SYM, df, engine, FakeTrend(), params())
    assert result.n_trades == 1
    trade = result.trades[0]
    assert trade.exit_reason == "TRAILING_STOP"
    # Live executor ticked on the same extremes (open, low, high, close).
    ticks = [101.0, 101.0, 102.0, 101.8, 101.5, 100.8, 101.9, 100.9]
    assert live_exit_reason(100.0, trade.entry_price * 0.975, 0.01, ticks) \
        == "TRAILING_STOP"


def test_hard_stop_intrabar_parity(engine):
    df = bars([
        (100.0, 100.1, 99.9, 100.0),
        (99.5, 99.8, 97.4, 99.0),         # low through -2.5% stop, close recovers
        (99.0, 99.5, 98.8, 99.2),
    ])
    result = replay(SYM, df, engine, FakeTrend(), params())
    assert result.n_trades == 1
    assert result.trades[0].exit_reason == "STOP_LOSS"
    assert result.trades[0].exit_price == pytest.approx(97.4)
    assert live_exit_reason(100.0, 97.5, 0.01, [99.5, 97.4, 99.8, 99.0]) \
        == "STOP_LOSS"


def test_eod_exit(engine):
    df = bars([
        (100.0, 100.2, 99.9, 100.1),
        (100.1, 100.3, 100.0, 100.2),
    ])
    result = replay(SYM, df, engine, FakeTrend(), params())
    assert result.n_trades == 1
    assert result.trades[0].exit_reason == "EOD"


def test_overnight_hold_then_morning_gap_stop(engine):
    day1 = bars([
        (100.0, 100.2, 99.9, 100.1),
        (100.1, 100.3, 100.0, 100.2),     # last bar of day 1
    ], start="2026-12-16 15:45")
    # Warmup bars land 15:45-16:05... rebuild manually for clean sessions:
    idx = pd.to_datetime([
        "2026-12-16 15:30", "2026-12-16 15:35", "2026-12-16 15:40",
        "2026-12-16 15:45", "2026-12-16 15:50",   # warmup (5)
        "2026-12-16 15:55",                        # entry
        "2026-12-16 16:00",                        # EOD decision -> hold
        "2026-12-17 09:30",                        # gap-down open
        "2026-12-17 09:35",
    ]).tz_localize("America/New_York")
    rows = [(100.0,) * 4] * 5 + [
        (100.0, 100.1, 99.9, 100.0),
        (100.0, 100.2, 99.9, 100.1),
        (97.0, 97.3, 96.8, 97.1),          # -3% gap vs entry
        (97.1, 97.4, 97.0, 97.2),
    ]
    df = pd.DataFrame(
        {"Open": [r[0] for r in rows], "High": [r[1] for r in rows],
         "Low": [r[2] for r in rows], "Close": [r[3] for r in rows],
         "Volume": [10000.0] * len(rows)}, index=idx)
    result = replay(SYM, df, engine, FakeTrend(),
                    params(allow_overnight_hold=True),
                    ai_validator=StubValidator(day=0.9, swing=0.70))
    assert result.n_trades == 1
    assert result.trades[0].exit_reason == "MORNING_GAP_STOP"
    assert result.trades[0].overnight is True
    assert result.trades[0].exit_price == pytest.approx(97.0)


# ----------------------------------------------------------------------
# Phase 0 gates inside replay
# ----------------------------------------------------------------------

def test_earliest_entry_gate_blocks_093x(engine):
    df = bars([
        (100.0, 100.1, 99.9, 100.0),      # 09:20 after warmup from 08:55
        (100.0, 100.1, 99.9, 100.0),
        (100.0, 100.1, 99.9, 100.0),
    ], start="2026-12-16 08:55")
    # Signal dies at 10:00, so only pre-10:00 bars could have entered.
    trend = FakeTrend(bullish_until=pd.Timestamp(
        "2026-12-16 10:00", tz="America/New_York"))
    result = replay(SYM, df, engine, trend, params())
    assert result.n_trades == 0
    assert result.blocked_entries >= 1


def test_churn_cap_blocks_same_day_reentry(engine):
    df = bars([
        (100.0, 100.1, 99.9, 100.0),      # entry
        (99.5, 99.8, 97.4, 99.0),         # stop-out
        (99.0, 99.6, 98.9, 99.5),         # signal still bullish: re-entry?
        (99.5, 100.0, 99.4, 99.8),
        (99.8, 100.2, 99.7, 100.0),
    ])
    result = replay(SYM, df, engine, FakeTrend(), params())
    assert result.n_trades == 1            # churn cap 1/symbol/day
    assert result.blocked_entries >= 1


def test_fail_closed_missing_ml_blocks_entries(engine, monkeypatch):
    monkeypatch.setattr(config.ai, "enabled", True)
    monkeypatch.setattr(config.ai, "primary_driver", True)
    monkeypatch.setattr(config.agent, "fail_closed_entries", True)
    df = bars([(100.0, 100.5, 99.9, 100.4)] * 4)
    result = replay(SYM, df, engine, FakeTrend(), params(),
                    ai_validator=None)
    assert result.n_trades == 0
    assert result.blocked_entries >= 1


def test_dynamic_thresholds_installed(engine, monkeypatch):
    monkeypatch.setattr(config.ai, "enabled", True)
    monkeypatch.setattr(config.ai, "primary_driver", True)
    df = bars([(100.0, 100.5, 99.9, 100.4)] * 4)
    # Day confidence 0.90 clears the trained fallback but not a 0.95
    # per-symbol dynamic threshold.
    blocked = replay(SYM, df, engine, FakeTrend(),
                     params(dynamic_thresholds={SYM: 0.95}),
                     ai_validator=StubValidator(day=0.90, swing=0.5))
    assert blocked.n_trades == 0
    allowed = replay(SYM, df, engine, FakeTrend(), params(),
                     ai_validator=StubValidator(day=0.90, swing=0.5))
    assert allowed.n_trades >= 1


# ----------------------------------------------------------------------
# ML sell + swing veto
# ----------------------------------------------------------------------

def test_ml_sell_signal_and_swing_veto(engine, monkeypatch):
    monkeypatch.setattr(config.ai, "enabled", True)
    monkeypatch.setattr(config.ai, "primary_driver", True)

    class FlipTrend(FakeTrend):
        def analyse(self, symbol, window):
            sig = super().analyse(symbol, window)
            # After entry the day model collapses -> SELL condition.
            return sig

    df = bars([
        (100.0, 100.1, 99.9, 100.0),
        (100.0, 100.2, 99.9, 100.1),
        (100.1, 100.2, 100.0, 100.1),
        (100.1, 100.2, 100.0, 100.1),
    ])

    class CollapsingValidator(StubValidator):
        def __init__(self, swing):
            super().__init__(day=0.9, swing=swing)
            self.calls = 0

        def get_ml_confidence(self, signal, sentiment, mode="day"):
            if mode == "swing":
                return self.swing
            self.calls += 1
            return 0.9 if self.calls <= 2 else 0.30  # entry, then collapse

    # Swing 0.70 > 0.40 flat bar -> SELL vetoed, position rides to EOD.
    vetoed = replay(SYM, df, engine, FlipTrend(), params(),
                    ai_validator=CollapsingValidator(swing=0.70))
    assert vetoed.n_trades == 1
    assert vetoed.trades[0].exit_reason == "EOD"
    # Swing 0.30 <= 0.40 -> SELL approved.
    sold = replay(SYM, df, engine, FlipTrend(), params(),
                  ai_validator=CollapsingValidator(swing=0.30))
    assert sold.n_trades == 1
    assert sold.trades[0].exit_reason == "SELL_SIGNAL"


# ----------------------------------------------------------------------
# Sizing + verdict
# ----------------------------------------------------------------------

def test_small_account_sizing(engine):
    df = bars([(100.0, 100.5, 99.9, 100.4)] * 4)
    result = replay(SYM, df, engine, FakeTrend(),
                    params(account_value=1_000.0))
    assert result.n_trades >= 1
    trade = result.trades[0]
    # max_position_size_pct (30%) caps notional; never the old $100k book.
    assert trade.quantity * trade.entry_price <= 300.0 + 1e-6
    assert result.final_equity == pytest.approx(
        1_000.0 + sum(t.pnl for t in result.trades), abs=0.01)


def test_verdict_min_trades_fails_closed():
    assert verdict(SimResult(symbol="X", n_trades=0), min_trades=1) == "FAIL"
    assert verdict(SimResult(symbol="X", n_trades=0, error="insufficient data"),
                   min_trades=1) == "FAIL"
    assert verdict(SimResult(symbol="X", n_trades=0)) == "PASS"  # legacy
    assert verdict(SimResult(symbol="X", n_trades=2, total_return_pct=0.5),
                   min_trades=1) == "PASS"
