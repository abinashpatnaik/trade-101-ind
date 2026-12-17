"""
agents.backtest_sim
===================
OHLCV replay engine used by the vetting agent's backtest screen and the
research harness. Phase 1 chunk 3 (2026-12-17) made this a parity engine
rather than an approximation:

- Entry decisions go through the live ``DecisionEngine.make_decision``
  with the engine's clock pinned to each bar (``set_replay_now``), so the
  Phase 0 gates — earliest entry 10:00 ET, churn cap 1/symbol/day, max
  trades/day, sell cooldown, fail-closed on missing ML — fire in replay
  exactly as live, and entries are registered against the caps.
- Exit geometry is ``exit_logic.evaluate_exit`` — THE same function the
  live OrderExecutor calls. No mirrored math remains here.
- Exits trigger INTRABAR on bar high/low (live polls ticks; a 5m bar's
  extremes are the closest replay analogue). Ordering within a bar is
  conservative, consistent with labels.py: gap-through at the open first,
  then the adverse extreme (low) before the favourable one (high) when
  both could fire — a bar that touches both stop and profit-lock arm is
  scored as the stop.
- Position sizing/heat come from the decision engine against a real
  simulated account (``SimParams.account_value``; US default ~$100
  fractional, matching the live account — not the old synthetic $100k).
- ML sell path included: a held position is re-decided every bar and a
  SELL decision goes through ``AIValidator.validate_decision`` (swing
  model, flat 0.40 bar — the known absolute-threshold veto, reproduced
  faithfully and documented, NOT redesigned here).
- Overnight holds mirror trader.close_all_positions: swing confidence
  >= 0.65 (sentiment discount n/a in replay, sentiment is 0) or the
  hold-losing carve-out; next session's first bar runs the morning
  gap check (gap <= -stop_loss_pct vs entry -> MORNING_GAP_STOP).
- Dynamic per-symbol thresholds: pass ``SimParams.dynamic_thresholds``
  (vetting's published map) and they are installed on the decision
  engine for the replay, exactly as the trader installs the bus state.
  Trained thresholds load from disk inside DecisionEngine as live.
- Friction: trading_costs round-trip at the simulated notional
  (US default 0.18%), deducted per trade; overnight trades pay the
  overnight schedule.

Remaining known gaps (documented, not hidden): single-symbol replay
(no cross-symbol heat contention / scanner selection), entries fill at
bar close (live fills intrabar at marketable limit), sentiment fixed
0.0 (no point-in-time news), swing confidence for overnight/sell uses
the intraday signal (live uses daily bars), PDT/cash-settlement not
modelled, broker native stops for whole shares not modelled (software
exit path only — which is the US fractional live path).
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

import pandas as pd

from config import ACTIVE_MARKET, config
from exit_logic import ExitParams, ExitState, evaluate_exit, pyramid_step_earned
from trading_costs import (
    PROFIT_LOCK_ARM_MULTIPLE,
    net_breakeven_pct as _net_be,
    round_trip_cost_pct as _rt_cost,
)

logger = logging.getLogger(__name__)


def _representative_notional() -> float:
    return config.wallet.min_trade_value * 2


def _default_cost_pct() -> float:
    return _rt_cost(_representative_notional(), overnight=False)


def _default_breakeven_pct() -> float:
    return _net_be(_representative_notional(), overnight=False)


def _default_account_value() -> float:
    """Simulated account size. US mirrors the live ~$100 fractional
    account (env SIM_ACCOUNT_VALUE overrides); IN keeps a large book so
    whole-share sizing behaves as before."""
    env = os.getenv("SIM_ACCOUNT_VALUE")
    if env:
        try:
            return float(env)
        except ValueError:
            pass
    return 100.0 if ACTIVE_MARKET == "US" else 100_000.0


@dataclass
class SimParams:
    """Exit/entry parameters (defaults mirror the live config)."""
    stop_loss_pct: float = field(default_factory=lambda: config.risk.stop_loss_pct)
    take_profit_pct: float = field(default_factory=lambda: config.risk.take_profit_pct)
    profit_lock_threshold: float = field(default_factory=lambda: config.risk.profit_lock_threshold)
    trailing_gap_base: float = field(default_factory=lambda: config.risk.trailing_gap_base)
    round_trip_cost_pct: float = field(default_factory=_default_cost_pct)
    net_breakeven_pct: float = field(default_factory=_default_breakeven_pct)
    # Price friction/break-even per-trade at the simulated notional via
    # trading_costs (US parity default) instead of the representative
    # flat values above. IN/tests keep the flat representative values.
    per_notional_costs: bool = field(
        default_factory=lambda: ACTIVE_MARKET == "US")
    warmup_bars: int = 50
    max_window_bars: int = 200
    pyramid_enabled: bool = field(default_factory=lambda: config.risk.pyramid_enabled)
    pyramid_step_atr_multiple: float = field(
        default_factory=lambda: config.risk.pyramid_step_atr_multiple)
    pyramid_max_adds: int = field(default_factory=lambda: config.risk.pyramid_max_adds)
    pyramid_add_size_decay: float = field(
        default_factory=lambda: config.risk.pyramid_add_size_decay)
    # --- Phase 1 chunk 3 parity controls ---
    account_value: float = field(default_factory=_default_account_value)
    intrabar_exits: bool = True
    allow_overnight_hold: bool = field(
        default_factory=lambda: config.risk.allow_overnight_hold)
    overnight_swing_threshold: float = 0.65
    hold_losing_swing_threshold: float = field(
        default_factory=lambda: config.risk.hold_losing_swing_threshold)
    morning_gap_stop: bool = True
    # Install vetting's per-symbol dynamic thresholds for this replay.
    dynamic_thresholds: Optional[Dict[str, float]] = None
    # Apply AIValidator.validate_decision (buy re-check + swing sell veto)
    # when a validator is supplied, as the trader does.
    ml_sell_validation: bool = True

    def cost_pct(self, notional: float, overnight: bool = False) -> float:
        if self.per_notional_costs:
            return _rt_cost(max(notional, 0.0), overnight=overnight)
        return self.round_trip_cost_pct

    def breakeven_pct(self, notional: float) -> float:
        if self.per_notional_costs:
            return _net_be(max(notional, 0.0), overnight=False)
        return self.net_breakeven_pct


@dataclass
class SimTrade:
    entry_ts: str
    exit_ts: str
    entry_price: float
    exit_price: float
    return_pct: float
    exit_reason: str
    add_count: int = 0
    quantity: float = 0.0
    pnl: float = 0.0
    overnight: bool = False


@dataclass
class SimResult:
    symbol: str
    n_trades: int = 0
    wins: int = 0
    total_return_pct: float = 0.0
    avg_return_pct: float = 0.0
    trades: List[SimTrade] = field(default_factory=list)
    total_adds: int = 0
    error: Optional[str] = None
    ml_day_values: List[float] = field(default_factory=list)
    final_equity: float = 0.0
    blocked_entries: int = 0

    @property
    def exit_reason_counts(self) -> Dict[str, int]:
        counts: Dict[str, int] = {}
        for t in self.trades:
            counts[t.exit_reason] = counts.get(t.exit_reason, 0) + 1
        return counts


@dataclass
class _Position:
    entry_ts: str
    entry_price: float
    stop_loss_price: float
    take_profit_price: float
    initial_trailing_pct: float
    high_water: float
    lock_armed: bool = False
    quantity: float = 1.0
    add_count: int = 0
    last_add_price: float = 0.0
    entry_date: object = None
    overnight: bool = False
    base_quantity: float = 0.0


def _exit_params(pos: _Position, params: SimParams) -> ExitParams:
    notional = pos.entry_price * pos.quantity
    breakeven = params.breakeven_pct(notional)
    arm = max(params.profit_lock_threshold,
              breakeven * PROFIT_LOCK_ARM_MULTIPLE)
    return ExitParams(
        trailing_gap_base=params.trailing_gap_base,
        breakeven_pct=breakeven,
        arm_pct=arm,
    )


def simulate_exit(
    pos: _Position,
    current_price: float,
    params: SimParams,
) -> Optional[str]:
    """One tick of exit checking via the shared exit_logic (live parity)."""
    state = ExitState(
        entry_price=pos.entry_price,
        stop_loss_price=pos.stop_loss_price,
        take_profit_price=pos.take_profit_price,
        initial_trailing_pct=pos.initial_trailing_pct,
        high_water=pos.high_water,
        lock_armed=pos.lock_armed,
    )
    ev = evaluate_exit(state, current_price, _exit_params(pos, params))
    pos.high_water = state.high_water
    pos.lock_armed = state.lock_armed
    return ev.reason


def simulate_exit_bar(
    pos: _Position,
    bar_open: float,
    bar_high: float,
    bar_low: float,
    bar_close: float,
    params: SimParams,
) -> Tuple[Optional[str], float]:
    """Intrabar exit check. Returns (reason, exit_price).

    Conservative ordering (labels.py-consistent): a gap through a level
    at the open fills at the open; otherwise the adverse extreme (low)
    is evaluated before the favourable extreme (high) can arm/raise the
    trail — except the high is first allowed to arm the lock and lift
    the high-water mark, because live ticks would have seen it; the
    subsequent low is then tested against the resulting trigger. The
    one case scored adversely is both-touch of stop vs arm: stop wins,
    because the low is tested against the pre-bar state first.
    """
    # 1. Gap-through at the open (stop side first).
    if bar_open > 0:
        reason = simulate_exit(pos, bar_open, params)
        if reason is not None:
            return reason, bar_open
    # 2. Adverse extreme against pre-bar state (stop / armed trail).
    if bar_low > 0:
        reason = simulate_exit(pos, bar_low, params)
        if reason is not None:
            # Fill at the trigger level if the bar traded through it,
            # else at the low (gap within bar unknown — conservative).
            return reason, min(bar_low, _trigger_estimate(pos, params)) \
                if reason == "TRAILING_STOP" else bar_low
    # 3. Favourable extreme: arm the lock / raise high-water; a take-profit
    #    touch fills at the target.
    if bar_high > 0:
        reason = simulate_exit(pos, bar_high, params)
        if reason is not None:
            fill = pos.take_profit_price if reason == "TAKE_PROFIT" else bar_high
            return reason, fill
        # Armed/raised by the high — re-test the low against the new trigger.
        if bar_low > 0:
            reason = simulate_exit(pos, bar_low, params)
            if reason is not None:
                return reason, bar_low
    # 4. Close.
    if bar_close > 0:
        reason = simulate_exit(pos, bar_close, params)
        if reason is not None:
            return reason, bar_close
    return None, bar_close


def _trigger_estimate(pos: _Position, params: SimParams) -> float:
    return pos.entry_price * (1.0 + params.breakeven_pct(
        pos.entry_price * pos.quantity))


def simulate_pyramid_check(pos: _Position, current_price: float,
                           params: SimParams) -> Optional[float]:
    """Relative add size (decay**(adds+1) of the base unit) if the next
    pyramid step is earned. Step geometry is exit_logic's, shared live."""
    if not params.pyramid_enabled:
        return None
    earned = pyramid_step_earned(
        lock_armed=pos.lock_armed,
        add_count=pos.add_count,
        max_adds=params.pyramid_max_adds,
        entry_price=pos.entry_price,
        last_add_price=pos.last_add_price,
        initial_trailing_pct=pos.initial_trailing_pct,
        trailing_gap_base=params.trailing_gap_base,
        step_atr_multiple=params.pyramid_step_atr_multiple,
        current_price=current_price,
    )
    if not earned:
        return None
    return params.pyramid_add_size_decay ** (pos.add_count + 1)


def simulate_add(pos: _Position, add_price: float, add_quantity: float) -> None:
    """Mirrors OrderExecutor.record_add: volume-weighted entry blend."""
    if add_quantity <= 0 or add_price <= 0:
        return
    total_qty = pos.quantity + add_quantity
    if total_qty <= 0:
        return
    pos.entry_price = (
        (pos.entry_price * pos.quantity) + (add_price * add_quantity)
    ) / total_qty
    pos.quantity = total_qty
    pos.add_count += 1
    pos.last_add_price = add_price


def _entry_levels(price: float, atr: float, params: SimParams,
                  decision=None) -> Tuple[float, float, float]:
    """Stop/target/trailing levels. Prefer the decision's own levels (the
    live BUY carries them); fall back to the same formulas."""
    if decision is not None and getattr(decision, "stop_loss_price", 0):
        trail = float(getattr(decision, "trailing_stop_pct", 0.0) or 0.0)
        if trail <= 0:
            atr_pct = (atr * 2.0) / price if price > 0 else 0.025
            trail = max(0.01, min(0.04, atr_pct))
        return (float(decision.stop_loss_price),
                float(decision.take_profit_price), trail)
    atr_pct = (atr * 2.0) / price if price > 0 else 0.025
    dynamic_stop_pct = max(params.stop_loss_pct, min(0.05, atr_pct))
    stop_loss_price = round(price * (1.0 - dynamic_stop_pct), 4)
    take_profit_price = round(price * (1.0 + params.take_profit_pct), 4)
    initial_trailing_pct = max(0.01, min(0.04, atr_pct))
    return stop_loss_price, take_profit_price, initial_trailing_pct


def replay(
    symbol: str,
    df: pd.DataFrame,
    decision_engine,
    trend_engine,
    params: Optional[SimParams] = None,
    ai_validator=None,
) -> SimResult:
    """Replay OHLCV bars through the live entry/exit path (see module doc)."""
    params = params or SimParams()
    result = SimResult(symbol=symbol, final_equity=params.account_value)

    if df is None or df.empty or len(df) <= params.warmup_bars:
        result.error = "insufficient data"
        return result

    cash = float(params.account_value)
    position: Optional[_Position] = None
    dates = df.index.date

    prev_dynamic = getattr(decision_engine, "_dynamic_thresholds", {})
    # Each replay is an independent screen: snapshot the live gate state
    # (churn counters, cooldowns) and restore it afterwards, so replaying
    # symbol B's history is not blocked by symbol A's simulated entries.
    # Cross-symbol contention for the daily cap is therefore NOT modelled
    # (documented gap); within one replay the caps fire exactly as live.
    _gate_state = (
        dict(getattr(decision_engine, "_entries_today", {}) or {}),
        getattr(decision_engine, "_entries_date", None),
        dict(getattr(decision_engine, "_sell_cooldowns", {}) or {}),
    )
    if hasattr(decision_engine, "_entries_today"):
        decision_engine._entries_today = {}
        decision_engine._entries_date = None
    if hasattr(decision_engine, "_sell_cooldowns"):
        decision_engine._sell_cooldowns = {}
    if params.dynamic_thresholds is not None and hasattr(
            decision_engine, "set_dynamic_thresholds"):
        decision_engine.set_dynamic_thresholds(params.dynamic_thresholds)

    def _portfolio(price: float) -> Dict:
        open_positions = {}
        equity = cash
        if position is not None:
            mv = position.quantity * price
            equity += mv
            open_positions[symbol] = {
                "quantity": position.quantity,
                "avg_cost": position.entry_price,
                "market_value": mv,
            }
        return {
            "portfolio_value": equity,
            "available_funds": cash,
            "open_positions": open_positions,
        }

    def _close_position(pos: _Position, ts, price: float, reason: str) -> None:
        nonlocal cash
        notional = pos.entry_price * pos.quantity
        cost_pct = params.cost_pct(notional, overnight=pos.overnight)
        cost_pct += cost_pct * 0.5 * pos.add_count
        gross_pct = ((price / pos.entry_price) - 1.0) * 100.0 if pos.entry_price > 0 else 0.0
        ret = gross_pct - cost_pct * 100.0
        pnl = pos.quantity * (price - pos.entry_price) - cost_pct * notional
        cash += pos.quantity * price - cost_pct * notional
        result.trades.append(SimTrade(
            entry_ts=str(pos.entry_ts), exit_ts=str(ts),
            entry_price=pos.entry_price, exit_price=price,
            return_pct=ret, exit_reason=reason, add_count=pos.add_count,
            quantity=pos.quantity, pnl=pnl, overnight=pos.overnight,
        ))
        result.n_trades += 1
        result.total_adds += pos.add_count
        if ret > 0:
            result.wins += 1
        result.total_return_pct += ret
        # Live registers a sell cooldown after every close.
        if hasattr(decision_engine, "register_cooldown"):
            decision_engine.register_cooldown(symbol, is_loss=(pnl < 0))

    try:
        for i in range(params.warmup_bars, len(df)):
            ts = df.index[i]
            if hasattr(decision_engine, "set_replay_now"):
                decision_engine.set_replay_now(
                    ts.to_pydatetime() if hasattr(ts, "to_pydatetime") else ts)
            bar_open = float(df["Open"].iloc[i]) if "Open" in df else float(df["Close"].iloc[i])
            bar_high = float(df["High"].iloc[i]) if "High" in df else float(df["Close"].iloc[i])
            bar_low = float(df["Low"].iloc[i]) if "Low" in df else float(df["Close"].iloc[i])
            price = float(df["Close"].iloc[i])
            if price <= 0:
                continue
            is_first_bar_of_session = i == 0 or dates[i - 1] != dates[i]
            is_last_bar_of_session = (i == len(df) - 1) or (dates[i + 1] != dates[i])

            if position is not None:
                # Morning gap check for overnight holds (trader parity):
                # gap vs ENTRY cost, flat stop_loss_pct, at the open.
                if (position.overnight and is_first_bar_of_session
                        and params.morning_gap_stop and bar_open > 0
                        and position.entry_price > 0
                        and (bar_open - position.entry_price) / position.entry_price
                        <= -params.stop_loss_pct):
                    _close_position(position, ts, bar_open, "MORNING_GAP_STOP")
                    position = None
                    continue

                if params.intrabar_exits:
                    reason, exit_price = simulate_exit_bar(
                        position, bar_open, bar_high, bar_low, price, params)
                else:
                    reason = simulate_exit(position, price, params)
                    exit_price = price
                if reason is not None:
                    _close_position(position, ts, exit_price, reason)
                    position = None
                    continue

                # ML/classic SELL path (trader parity): re-decide the held
                # position; a SELL must survive validate_decision's swing
                # veto (flat 0.40 — known absolute-threshold issue,
                # reproduced, not redesigned).
                window = df.iloc[max(0, i - params.max_window_bars): i + 1]
                try:
                    signal = trend_engine.analyse(symbol, window)
                except Exception:
                    signal = None
                if signal is not None:
                    ml_day = ml_swing = 0.0
                    if ai_validator is not None:
                        ml_day = ai_validator.get_ml_confidence(signal, 0.0, "day")
                        ml_swing = ai_validator.get_ml_confidence(signal, 0.0, "swing")
                    decision = decision_engine.make_decision(
                        symbol=symbol, trend_signal=signal,
                        sentiment_score=0.0, current_price=price,
                        portfolio=_portfolio(price),
                        ml_confidence_day=ml_day, ml_confidence_swing=ml_swing,
                    )
                    if (decision.action == "SELL" and ai_validator is not None
                            and params.ml_sell_validation
                            and hasattr(ai_validator, "validate_decision")):
                        decision = ai_validator.validate_decision(
                            symbol=symbol, trend_signal_day=signal,
                            trend_signal_swing=signal, sentiment_score=0.0,
                            decision=decision,
                            buy_threshold=decision_engine.get_ml_buy_threshold(
                                symbol, is_swing=False)
                            if hasattr(decision_engine, "get_ml_buy_threshold") else 0.60,
                            record_log=False,
                        )
                    if decision.action == "SELL":
                        _close_position(position, ts, price, "SELL_SIGNAL")
                        position = None
                        continue
                    # Stash swing confidence for the EOD hold decision.
                    position_swing_conf = ml_swing
                else:
                    position_swing_conf = 0.0

                if is_last_bar_of_session:
                    is_losing = price < position.entry_price
                    hold = False
                    if params.allow_overnight_hold and \
                            position_swing_conf >= params.overnight_swing_threshold:
                        hold = True
                    elif (is_losing and params.hold_losing_swing_threshold > 0
                            and position_swing_conf
                            >= params.hold_losing_swing_threshold):
                        hold = True
                    if hold and i != len(df) - 1:
                        position.overnight = True
                        continue
                    _close_position(position, ts, price, "EOD")
                    position = None
                    continue

                add_rel = simulate_pyramid_check(position, price, params)
                if add_rel is not None:
                    base = position.base_quantity or position.quantity
                    add_qty = add_rel * base
                    if cash >= add_qty * price:
                        cash -= add_qty * price
                        simulate_add(position, price, add_qty)
                continue

            # --- No position: entry evaluation (never on session's last bar)
            if is_last_bar_of_session:
                continue
            window = df.iloc[max(0, i - params.max_window_bars): i + 1]
            try:
                signal = trend_engine.analyse(symbol, window)
            except Exception as exc:
                logger.debug("replay(%s): analyse failed at %s: %s", symbol, ts, exc)
                continue
            if signal is None:
                continue

            if ai_validator is not None:
                ml_day = ai_validator.get_ml_confidence(signal, 0.0, "day")
                ml_swing = ai_validator.get_ml_confidence(signal, 0.0, "swing")
                result.ml_day_values.append(ml_day)
            else:
                ml_day = ml_swing = 0.0

            decision = decision_engine.make_decision(
                symbol=symbol, trend_signal=signal, sentiment_score=0.0,
                current_price=price, portfolio=_portfolio(price),
                ml_confidence_day=ml_day, ml_confidence_swing=ml_swing,
            )
            if decision.action == "BUY" and ai_validator is not None \
                    and params.ml_sell_validation \
                    and hasattr(ai_validator, "validate_decision"):
                decision = ai_validator.validate_decision(
                    symbol=symbol, trend_signal_day=signal,
                    trend_signal_swing=signal, sentiment_score=0.0,
                    decision=decision,
                    buy_threshold=decision_engine.get_ml_buy_threshold(
                        symbol, is_swing=False)
                    if hasattr(decision_engine, "get_ml_buy_threshold") else 0.60,
                    record_log=False,
                )
            if decision.action != "BUY":
                if "blocked" in (decision.reason or "").lower() or \
                        "cap" in (decision.reason or "").lower() or \
                        "deferred" in (decision.reason or "").lower() or \
                        "cooldown" in (decision.reason or "").lower() or \
                        "fail-closed" in (decision.reason or "").lower():
                    result.blocked_entries += 1
                continue

            quantity = float(getattr(decision, "quantity", 0) or 0)
            if quantity <= 0:
                continue
            if quantity * price > cash:
                quantity = cash / price if price > 0 else 0.0
            if quantity <= 0:
                continue
            stop, target, trail = _entry_levels(
                price, float(signal.atr), params, decision)
            cash -= quantity * price
            position = _Position(
                entry_ts=str(ts), entry_price=price,
                stop_loss_price=stop, take_profit_price=target,
                initial_trailing_pct=trail, high_water=price,
                quantity=quantity, last_add_price=price,
                entry_date=dates[i], base_quantity=quantity,
            )
            # Live registers the fill against churn/daily caps.
            if hasattr(decision_engine, "register_entry"):
                decision_engine.register_entry(symbol)

        if position is not None:
            _close_position(position, df.index[-1],
                            float(df["Close"].iloc[-1]), "EOD")
            position = None
    finally:
        if hasattr(decision_engine, "set_replay_now"):
            decision_engine.set_replay_now(None)
        if params.dynamic_thresholds is not None and hasattr(
                decision_engine, "set_dynamic_thresholds"):
            decision_engine.set_dynamic_thresholds(prev_dynamic)
        if hasattr(decision_engine, "_entries_today"):
            decision_engine._entries_today = _gate_state[0]
            decision_engine._entries_date = _gate_state[1]
        if hasattr(decision_engine, "_sell_cooldowns"):
            decision_engine._sell_cooldowns = _gate_state[2]

    result.final_equity = cash
    if result.n_trades:
        result.avg_return_pct = result.total_return_pct / result.n_trades
    return result


def verdict(result: SimResult, ev_threshold_pct: float = 0.0, min_trades: int = 0) -> str:
    """
    'FAIL' (block the symbol) when the replay demonstrably fails the screen.

    - Data errors are always neutral PASSes (never block on missing data)
      UNLESS min_trades > 0: with a minimum-evidence requirement, an error
      is also insufficient evidence and blocks (fail closed).
    - A symbol that traded is blocked when its net EV is below threshold.
    - Fewer than min_trades trades blocks: absence of evidence is not
      approval.
    """
    if min_trades > 0 and result.n_trades < min_trades:
        return "FAIL"
    if result.error is not None:
        return "PASS"
    if result.n_trades >= 1 and result.total_return_pct < ev_threshold_pct:
        return "FAIL"
    return "PASS"
