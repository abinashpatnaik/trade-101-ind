"""
agents.flow_trader
==================
Calendar-flow agent: trades the validated MONTH-END TREASURY FLOW on the US
account. Deliberately separate from the intraday trader — different horizon,
different rules, and the intraday machinery (stops, EOD flatten, vetting,
churn caps) must never touch its position.

THE STRATEGY (validated 2026-07-22; see research/calendar_flow.py)
    Long TLT from the close of the 7th-last trading day of each month to the
    close of the 2nd-last. Mechanism: bond index funds must extend duration at
    month end as the index takes on new long paper — forced buying that
    unwinds early the next month. 24 years / 288 trades: +0.304%/trade gross,
    59.7% win, survived the full robustness battery (parameter plateau,
    walk-forward, drop-best-year, duration gradient, rest-of-month control).

DESIGN RULES (each is load-bearing):
  * LONG LEG ONLY — the account is cash and cannot short.
  * NO STOP LOSS — the tested strategy holds entry-close to exit-close.
    Adding a stop would deploy something that was never validated. Risk is
    bounded by position size (FLOW_ALLOC_PCT of NAV), not by an exit rule.
  * ENTER ONLY ON THE EXACT ENTRY DAY. A mid-window entry (agent deployed or
    restarted partway through) trades an untested partial window — skip the
    month instead. Missing an EXIT is the opposite: never hold past the
    window, so a missed exit is closed at the next opportunity.
  * The intraday trader must ignore the position: ALPACA_IGNORE_SYMBOLS=TLT
    keeps it out of position adoption, exit management and the EOD flatten.
  * Idempotent via a state file — restarts must not double-enter.
  * Broker is truth on startup: state is reconciled against the actual
    broker position (adopt orphans, clear vanished positions, trust broker
    qty on mismatch) so a lost/corrupt state file can never orphan a
    position or double-enter. Entries are blocked until reconciliation
    succeeds.

Trades are recorded in the trades DB (exit_reason FLOW_ENTRY/FLOW_EXIT) so the
dashboard's net accounting includes them.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import date, datetime
from typing import List, Optional

from agents.base import BaseAgent

_IN_DOCKER = os.path.exists("/app")
_STATE_PATH = (f"/app/data/flow_state_US.json" if _IN_DOCKER
               else "data/flow_state_US.json")

FLOW_ENABLED = os.getenv("FLOW_ENABLED", "false").lower() == "true"
FLOW_SYMBOL = os.getenv("FLOW_SYMBOL", "TLT").strip().upper()
FLOW_ALLOC_PCT = float(os.getenv("FLOW_ALLOC_PCT", "0.5"))
ENTRY_DAYS_BEFORE_END = int(os.getenv("FLOW_ENTRY_DAYS_BEFORE_END", "7"))
EXIT_DAYS_BEFORE_END = int(os.getenv("FLOW_EXIT_DAYS_BEFORE_END", "1"))
# act within this many minutes of the close ("at the close" per the backtest)
ACT_WINDOW_MIN = float(os.getenv("FLOW_ACT_WINDOW_MIN", "15"))


# ---------------------------------------------------------------- pure logic
def month_days(cal, year: int, month: int) -> List[date]:
    """Trading days of one month from a pandas_market_calendars calendar."""
    start = date(year, month, 1)
    end = date(year + (month == 12), (month % 12) + 1, 1)
    sched = cal.schedule(start_date=start.isoformat(), end_date=end.isoformat())
    return [d.date() for d in sched.index if d.date() < end]


def entry_exit_days(days: List[date],
                    entry_before: int = ENTRY_DAYS_BEFORE_END,
                    exit_before: int = EXIT_DAYS_BEFORE_END):
    """(entry_day, exit_day) for one month's trading days, or (None, None).

    Mirrors research.calendar_flow.MonthEndFlow: buy the close of
    days[-entry_before], sell the close of days[-(exit_before + 1)].
    """
    if len(days) < entry_before + 1:
        return None, None
    return days[-entry_before], days[-(exit_before + 1)]


@dataclass
class FlowState:
    holding_qty: float = 0.0
    entered_month: str = ""       # "YYYY-MM" of the last entry
    exited_month: str = ""        # "YYYY-MM" of the last exit
    entry_avg_cost: float = 0.0   # avg fill price of the open position

    def __post_init__(self):
        # tolerate state files written before a field existed / extra keys
        self.holding_qty = float(self.holding_qty or 0.0)
        self.entry_avg_cost = float(self.entry_avg_cost or 0.0)

    @classmethod
    def load(cls, path: str = _STATE_PATH) -> "FlowState":
        try:
            with open(path) as fh:
                raw = json.load(fh)
            known = {f for f in cls.__dataclass_fields__}
            return cls(**{k: v for k, v in raw.items() if k in known})
        except Exception:
            return cls()

    def save(self, path: str = _STATE_PATH) -> None:
        tmp = path + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(self.__dict__, fh)
        os.replace(tmp, path)


def decide(today: date, state: FlowState, entry_day: Optional[date],
           exit_day: Optional[date]) -> Optional[str]:
    """
    'ENTER' | 'EXIT' | None for this session.

    Encodes the asymmetry that keeps the live strategy identical to the
    validated one: entries happen ONLY on the exact entry day (a missed or
    partial window is skipped — untested territory), while a held position
    past the exit day is closed at the very next opportunity (holding into
    month-end turn territory is equally untested, in the dangerous direction).
    """
    month_key = f"{today.year:04d}-{today.month:02d}"
    if state.holding_qty > 0:
        # Holding: the only question is "should we still be?" Exit on the
        # exit day, past it (missed session), or if the month rolled over —
        # and keep signalling EXIT until the sell actually succeeds
        # (holding_qty stays > 0 on a failed order, so this retries).
        if exit_day is None or today >= exit_day or state.entered_month != month_key:
            return "EXIT"
        return None
    if entry_day is None or exit_day is None:
        return None
    if today == entry_day and state.entered_month != month_key:
        return "ENTER"
    return None


# ---------------------------------------------------------------- the agent
class FlowTraderAgent(BaseAgent):
    """Month-end bond-flow trader (US). Sleeps 99% of the time by design."""

    name = "flow"
    tick_seconds = 60.0

    def setup(self) -> None:
        if self.market != "US":
            self.logger.warning("flow_trader is US-only; %s does nothing.", self.market)
            return
        if not FLOW_ENABLED:
            self.logger.info("FLOW_ENABLED=false — agent idles (heartbeat only).")
            return
        from alpaca_connector import AlpacaConnector
        from market_session import MarketSession
        from db import TradingDB
        import pandas_market_calendars as mcal

        self.broker = AlpacaConnector()
        self.broker.connect()
        self.session = MarketSession()
        self.db = TradingDB()
        self.cal = mcal.get_calendar(self.config.market.calendar)
        self.state = FlowState.load()
        self._reconciled = self._reconcile()
        self._log_next_dates()

    def _log_next_dates(self) -> None:
        today = datetime.now(self.session._tz).date()
        days = month_days(self.cal, today.year, today.month)
        e, x = entry_exit_days(days)
        self.logger.info(
            "Flow schedule %04d-%02d: entry=%s exit=%s | holding=%.4f %s | "
            "alloc=%.0f%% of NAV, no stop (validated spec)",
            today.year, today.month, e, x, self.state.holding_qty, FLOW_SYMBOL,
            FLOW_ALLOC_PCT * 100,
        )

    def tick(self) -> None:
        if self.market != "US" or not FLOW_ENABLED:
            return
        if not self.session.is_market_open():
            return
        if self.session.minutes_remaining() > ACT_WINDOW_MIN:
            return

        today = datetime.now(self.session._tz).date()
        days = month_days(self.cal, today.year, today.month)
        entry_day, exit_day = entry_exit_days(days)
        if not getattr(self, "_reconciled", False):
            self._reconciled = self._reconcile()
        action = decide(today, self.state, entry_day, exit_day)
        if action == "ENTER" and not self._reconciled:
            self.logger.error("ENTER blocked — broker reconciliation has not "
                              "succeeded; refusing to risk a double entry.")
            return
        if action == "ENTER":
            self._enter(today)
        elif action == "EXIT":
            self._exit(today)

    # ------------------------------------------------------- reconciliation
    def _broker_position(self):
        """(qty, avg_cost) for FLOW_SYMBOL from the broker, or None on error.

        include_ignored=True: broker truth must not depend on whether this
        container happens to set ALPACA_IGNORE_SYMBOLS.
        """
        try:
            positions = self.broker.get_positions(include_ignored=True)
        except TypeError:                      # older connector signature
            positions = self.broker.get_positions()
        if positions is None:
            return None
        pos = positions.get(FLOW_SYMBOL, {})
        return float(pos.get("quantity", 0.0)), float(pos.get("avg_cost", 0.0))

    def _reconcile(self, today: Optional[date] = None) -> bool:
        """Reconcile saved state against the broker position. Broker wins.

        Policy (never double-enter, never orphan silently):
          * broker holds, state flat  -> ADOPT broker qty/cost. If today is
            inside this month's [entry_day, exit_day) window, treat it as
            this month's entry and hold to the exit day; otherwise mark it
            as a prior-month orphan so decide() exits it next tick.
          * state holds, broker flat  -> position vanished (manual sell /
            liquidation): clear state, log loudly, never try to sell air.
          * both hold, qty differs    -> trust broker qty/cost, log loudly.
          * broker unreachable        -> keep state, return False; entries
            stay blocked until a reconcile succeeds.
        Returns True when state now matches the broker.
        """
        bp = self._broker_position()
        if bp is None:
            self.logger.error("RECONCILE FAILED — broker positions unavailable; "
                              "keeping saved state (holding=%.4f), entries blocked.",
                              self.state.holding_qty)
            return False
        broker_qty, broker_avg = bp
        today = today or datetime.now(self.session._tz).date()
        month_key = f"{today.year:04d}-{today.month:02d}"
        st = self.state
        if broker_qty > 0 and st.holding_qty <= 0:
            days = month_days(self.cal, today.year, today.month)
            entry_day, exit_day = entry_exit_days(days)
            in_window = (entry_day is not None and exit_day is not None
                         and entry_day <= today < exit_day)
            st.holding_qty = broker_qty
            st.entry_avg_cost = broker_avg
            st.entered_month = month_key if in_window else ""
            st.save(getattr(self, "_state_path", _STATE_PATH))
            self.logger.error(
                "RECONCILE: adopted orphaned broker position %s x%.4f @ %.2f "
                "(state was flat). %s", FLOW_SYMBOL, broker_qty, broker_avg,
                "Inside flow window — holding to exit day." if in_window
                else "Outside flow window — will EXIT next tick.")
        elif broker_qty <= 0 and st.holding_qty > 0:
            self.logger.error(
                "RECONCILE: state held %s x%.4f but broker is flat — position "
                "vanished (manual sell/liquidation?). Clearing state.",
                FLOW_SYMBOL, st.holding_qty)
            st.holding_qty = 0.0
            st.entry_avg_cost = 0.0
            st.exited_month = month_key
            st.save(getattr(self, "_state_path", _STATE_PATH))
        elif broker_qty > 0 and abs(broker_qty - st.holding_qty) > 1e-9:
            self.logger.error(
                "RECONCILE: qty mismatch for %s — state %.4f vs broker %.4f; "
                "trusting broker.", FLOW_SYMBOL, st.holding_qty, broker_qty)
            st.holding_qty = broker_qty
            if broker_avg > 0:
                st.entry_avg_cost = broker_avg
            st.save(getattr(self, "_state_path", _STATE_PATH))
        else:
            self.logger.info("Reconciled with broker: %s holding=%.4f.",
                             FLOW_SYMBOL, st.holding_qty)
        return True

    def _fill(self, order_id: str):
        """(filled_qty, avg_price) or None, tolerating older connectors."""
        if hasattr(self.broker, "get_order_fill"):
            return self.broker.get_order_fill(order_id)
        price = self.broker.get_order_fill_price(order_id)
        return (None, price) if price else None

    def _log_slippage(self, side: str, reference: float, fill: float) -> None:
        """Fill vs reference quote at order time — measures the pre-close
        execution cost the close-to-close backtest assumes away. (The day's
        official close is not known at order time; reference-quote slippage
        is the measurable live quantity.)"""
        if reference and reference > 0 and fill and fill > 0:
            bps = (fill - reference) / reference * 1e4
            self.logger.info(
                "FLOW %s slippage vs reference: fill=%.4f reference=%.4f "
                "diff=%+.1f bps (%s)", side, fill, reference, bps,
                "cost" if (side == "BUY") == (bps > 0) else "favourable")

    # ------------------------------------------------------------- orders
    def _enter(self, today: date) -> None:
        # Never double-enter: if the broker already holds the symbol (state
        # lost, manual buy), adopt it via reconciliation instead of adding.
        bp = self._broker_position()
        if bp is None:
            self.logger.error("ENTER aborted — broker position unknown.")
            return
        if bp[0] > 0:
            self.logger.error("ENTER aborted — broker already holds %s x%.4f; "
                              "reconciling instead of double-entering.",
                              FLOW_SYMBOL, bp[0])
            self._reconciled = self._reconcile(today)
            return
        summary = self.broker.get_account_summary() or {}
        nav = float(summary.get("NetLiquidation") or 0.0)
        cash = float(summary.get("AvailableFunds") or 0.0)
        price = self.broker.get_current_price(FLOW_SYMBOL)
        if nav <= 0 or not price or price <= 0:
            self.logger.error("ENTER aborted — nav=%.2f price=%s", nav, price)
            return
        # Cash account: the intraday trader may be holding positions, so the
        # allocation must also fit in SETTLED cash (95% buffer for drift).
        budget = min(nav * FLOW_ALLOC_PCT, cash * 0.95)
        qty = round(budget / price, 4)
        if qty < 0.01:
            self.logger.warning("ENTER skipped — allocation too small (qty=%.4f).", qty)
            return
        order_id = self.broker.place_market_order(FLOW_SYMBOL, "BUY", qty)
        if not order_id:
            self.logger.error("ENTER order failed for %s x%.4f.", FLOW_SYMBOL, qty)
            return
        fill_info = self._fill(order_id)
        if fill_info and fill_info[0]:
            filled_qty, fill = float(fill_info[0]), float(fill_info[1])
        else:
            # Fill unknown: derive from broker position; last resort assume
            # intended qty (loudly) so the position is never orphaned, and
            # mark entered so we cannot double-enter next tick.
            bp = self._broker_position()
            filled_qty = bp[0] if bp and bp[0] > 0 else qty
            fill = (fill_info[1] if fill_info and fill_info[1] else price)
            self.logger.error("ENTER fill unconfirmed for order %s — recording "
                              "qty=%.4f from %s; will reconcile on restart.",
                              order_id, filled_qty,
                              "broker position" if bp and bp[0] > 0 else "intended qty")
        if filled_qty < qty:
            self.logger.warning("ENTER partial fill: %.4f of %.4f %s.",
                                filled_qty, qty, FLOW_SYMBOL)
        self.state.holding_qty = filled_qty
        self.state.entry_avg_cost = fill
        self.state.entered_month = f"{today.year:04d}-{today.month:02d}"
        self.state.save(getattr(self, "_state_path", _STATE_PATH))
        self._record(today, "BUY", filled_qty, fill, "FLOW_ENTRY", pnl=0.0)
        self._log_slippage("BUY", price, fill)
        self.logger.info("FLOW ENTER: %s x%.4f @ %.2f (%.0f%% of NAV %.2f)",
                         FLOW_SYMBOL, filled_qty, fill, FLOW_ALLOC_PCT * 100, nav)

    def _exit(self, today: date) -> None:
        qty = self.state.holding_qty
        # Capture avg cost BEFORE selling — after the sell the position is
        # gone and avg cost reads back as the fill, recording pnl ~= 0.
        bp = self._broker_position()
        if bp is not None:
            broker_qty, broker_avg = bp
            if broker_qty <= 0:
                self.logger.error("EXIT: broker flat but state holds %.4f — "
                                  "reconciling (clearing state).", qty)
                self._reconciled = self._reconcile(today)
                return
            if broker_qty < qty:
                self.logger.warning("EXIT qty capped to broker holding %.4f "
                                    "(state %.4f).", broker_qty, qty)
                qty = broker_qty
            avg = broker_avg or self.state.entry_avg_cost
        else:
            avg = self.state.entry_avg_cost
            self.logger.warning("EXIT: broker position unknown; using state "
                                "avg cost %.2f.", avg)
        price = self.broker.get_current_price(FLOW_SYMBOL) or 0.0
        order_id = self.broker.place_market_order(FLOW_SYMBOL, "SELL", qty)
        if not order_id:
            self.logger.error("EXIT order failed for %s x%.4f — will retry next tick.",
                              FLOW_SYMBOL, qty)
            return
        fill_info = self._fill(order_id)
        if fill_info and fill_info[0]:
            filled_qty, fill = float(fill_info[0]), float(fill_info[1])
        else:
            bp = self._broker_position()
            remaining = bp[0] if bp is not None else 0.0
            filled_qty = max(qty - remaining, 0.0) if bp is not None else qty
            fill = (fill_info[1] if fill_info and fill_info[1] else price)
            self.logger.error("EXIT fill unconfirmed for order %s — recording "
                              "filled=%.4f derived from broker position.",
                              order_id, filled_qty)
        if not avg:
            avg = fill
            self.logger.warning("EXIT avg cost unknown — recorded pnl will be 0.")
        pnl = (fill - avg) * filled_qty
        remaining_qty = round(qty - filled_qty, 4)
        if remaining_qty > 0:
            self.logger.warning("EXIT partial fill: %.4f of %.4f; %.4f remains, "
                                "will retry next tick.", filled_qty, qty, remaining_qty)
            self.state.holding_qty = remaining_qty
        else:
            self.state.holding_qty = 0.0
            self.state.entry_avg_cost = 0.0
            self.state.exited_month = f"{today.year:04d}-{today.month:02d}"
        self.state.save(getattr(self, "_state_path", _STATE_PATH))
        if filled_qty > 0:
            self._record(today, "SELL", filled_qty, fill, "FLOW_EXIT", pnl=pnl)
        self._log_slippage("SELL", price, fill)
        self.logger.info("FLOW EXIT: %s x%.4f @ %.2f avg_cost=%.2f pnl=%.2f",
                         FLOW_SYMBOL, filled_qty, fill, avg, pnl)

    def _record(self, today: date, action: str, qty: float, price: float,
                reason: str, pnl: float) -> None:
        try:
            mode = "paper" if os.getenv("TRADING_MODE", "paper").lower() == "paper" else "live"
            self.db.insert_trade(
                date=str(today), time=datetime.now(self.session._tz).strftime("%H:%M:%S"),
                symbol=FLOW_SYMBOL, action=action, quantity=qty, price=price,
                notional=qty * price, pnl=pnl, exit_reason=reason, mode=mode)
        except Exception as exc:
            self.logger.error("trade record failed (order is live regardless): %s", exc)


def main() -> None:
    FlowTraderAgent().run()


if __name__ == "__main__":
    main()
