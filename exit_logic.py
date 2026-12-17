"""
exit_logic
==========
THE single definition of the software exit math, shared by the live
executor (``order_executor.OrderExecutor.check_exit_conditions``) and the
replay simulator (``agents.backtest_sim``).

Phase 1 chunk 3 (2026-12-17): before this module the simulator carried a
hand-mirrored reimplementation of the live exit logic, kept in sync by
convention and pinning tests. Mirrors drift; this extraction makes drift
impossible for the exit geometry itself. Callers keep everything that is
genuinely theirs: the live executor owns broker state, logging and state
persistence; the simulator owns bar sequencing and fills.

Semantics (unchanged from the live executor — this is an extraction, not
a redesign):

- Hard stop first, then take-profit, then the ATR profit-lock graduated
  trailing stop.
- High-water mark is a one-way ratchet: advanced on new highs, never
  lowered.
- Profit-lock arming is a one-way latch: once the gain clears the
  (cost-aware) arm threshold it stays armed for the life of the position.
- Trailing gap graduates tighter as gain-from-high grows
  (base, x0.83, x0.67, x0.50, x0.33 at +0.5/+1/+2/+3%).
- Trailing trigger never sits below net break-even
  (entry x (1 + breakeven_pct)).
- A trailing exit is labelled TRAILING_STOP only when the exit price is
  at/above entry, else STOP_LOSS (honest labelling on gap-throughs).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional


@dataclass
class ExitState:
    """Mutable per-position exit state (the ratchet + the latch)."""

    entry_price: float
    stop_loss_price: float
    take_profit_price: float
    initial_trailing_pct: float
    high_water: float
    lock_armed: bool = False


@dataclass
class ExitParams:
    """Exit parameters for one evaluation.

    ``breakeven_pct`` / ``arm_pct`` are cost-aware values the CALLER derives
    from the position's notional (live: trading_costs.net_breakeven_pct /
    profit_lock_arm_pct; sim: the same helpers at the simulated notional,
    or pinned values in tests). Keeping them inputs — rather than reading
    config here — is what lets live and sim share this code while pricing
    friction for their own account size.
    """

    trailing_gap_base: float
    breakeven_pct: float
    arm_pct: float


@dataclass
class ExitEvaluation:
    reason: Optional[str]          # STOP_LOSS | TAKE_PROFIT | TRAILING_STOP | None
    trigger_price: float = 0.0     # level that fired (stop/target/trail trigger)
    base_gap_pct: float = 0.0      # derived ATR/config gap (dashboard parity)
    trail_gap_pct: float = 0.0     # graduated gap actually applied, if armed
    newly_armed: bool = False      # lock latched on THIS evaluation


def evaluate_exit(
    state: ExitState,
    current_price: float,
    params: ExitParams,
) -> ExitEvaluation:
    """One tick/bar of exit checking. Mutates ``state.high_water`` (ratchet)
    and ``state.lock_armed`` (latch) exactly as the live executor always has.
    """
    if current_price <= 0 or state.entry_price <= 0:
        return ExitEvaluation(reason=None)

    if current_price > state.high_water:
        state.high_water = current_price

    gain_from_entry = (current_price / state.entry_price) - 1.0
    gain_from_high = (state.high_water / state.entry_price) - 1.0

    # --- 1. Hard stop loss ---
    if state.stop_loss_price > 0 and current_price <= state.stop_loss_price:
        return ExitEvaluation(reason="STOP_LOSS",
                              trigger_price=state.stop_loss_price)

    # --- 2. Take profit ---
    if state.take_profit_price > 0 and current_price >= state.take_profit_price:
        return ExitEvaluation(reason="TAKE_PROFIT",
                              trigger_price=state.take_profit_price)

    # --- 3. ATR-based profit-lock graduated trailing stop ---
    atr_gap = state.initial_trailing_pct if state.initial_trailing_pct > 0 else 0.0
    config_gap = params.trailing_gap_base
    base_gap = max(atr_gap, config_gap) if atr_gap > 0 else config_gap

    newly_armed = False
    if gain_from_entry >= params.arm_pct and not state.lock_armed:
        state.lock_armed = True
        newly_armed = True

    if state.lock_armed:
        if gain_from_high >= 0.03:
            trail_gap = base_gap * 0.33
        elif gain_from_high >= 0.02:
            trail_gap = base_gap * 0.50
        elif gain_from_high >= 0.01:
            trail_gap = base_gap * 0.67
        elif gain_from_high >= 0.005:
            trail_gap = base_gap * 0.83
        else:
            trail_gap = base_gap

        trigger = state.high_water * (1.0 - trail_gap)
        # Never below NET break-even (fees + one leg of slippage; entry
        # slippage is already inside entry_price).
        trigger = max(trigger, state.entry_price * (1.0 + params.breakeven_pct))

        if current_price <= trigger:
            reason = "TRAILING_STOP" if current_price >= state.entry_price else "STOP_LOSS"
            return ExitEvaluation(
                reason=reason,
                trigger_price=trigger,
                base_gap_pct=base_gap,
                trail_gap_pct=trail_gap,
                newly_armed=newly_armed,
            )
        return ExitEvaluation(
            reason=None, trigger_price=trigger,
            base_gap_pct=base_gap, trail_gap_pct=trail_gap,
            newly_armed=newly_armed,
        )

    return ExitEvaluation(reason=None, base_gap_pct=base_gap,
                          newly_armed=newly_armed)


def pyramid_step_earned(
    *,
    lock_armed: bool,
    add_count: int,
    max_adds: int,
    entry_price: float,
    last_add_price: float,
    initial_trailing_pct: float,
    trailing_gap_base: float,
    step_atr_multiple: float,
    current_price: float,
) -> bool:
    """Shared pyramid step test (live check_pyramid_conditions + sim).

    Sizing stays with the caller (portfolio heat is not this module's
    business); this is only "has the next ATR step been earned".
    """
    if current_price <= 0 or not lock_armed:
        return False
    if add_count >= max_adds:
        return False
    atr_gap_pct = initial_trailing_pct if initial_trailing_pct > 0 else trailing_gap_base
    step = entry_price * atr_gap_pct * step_atr_multiple
    if step <= 0:
        return False
    reference = last_add_price if last_add_price > 0 else entry_price
    return current_price >= reference + step
