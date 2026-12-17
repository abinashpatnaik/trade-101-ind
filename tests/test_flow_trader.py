"""
Calendar-flow agent: the pure decision logic that keeps the LIVE strategy
identical to the VALIDATED one.

The asymmetry under test is deliberate and load-bearing:
  * entries fire ONLY on the exact entry day — a mid-window entry (deploy or
    restart partway through the window) trades an untested partial window, so
    the month is skipped instead;
  * a held position past the exit day is closed at the next opportunity and
    keeps signalling EXIT until the sell succeeds.
No broker, no network — dates and state only.
"""

from datetime import date, timedelta

import pytest

from agents.flow_trader import FlowState, decide, entry_exit_days


def _days(n=22, start=date(2026, 7, 1)):
    """n synthetic consecutive weekdays."""
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


DAYS = _days()
ENTRY, EXIT = entry_exit_days(DAYS)


# ------------------------------------------------------------- day math
def test_entry_is_seventh_last_and_exit_second_last():
    assert ENTRY == DAYS[-7]
    assert EXIT == DAYS[-2]
    assert ENTRY < EXIT


def test_short_month_yields_no_window():
    assert entry_exit_days(_days(6)) == (None, None)


# ------------------------------------------------------------- decide()
def test_enters_only_on_the_exact_entry_day():
    st = FlowState()
    assert decide(ENTRY, st, ENTRY, EXIT) == "ENTER"
    # one day late = untested partial window -> skip the month entirely
    assert decide(DAYS[-6], st, ENTRY, EXIT) is None
    assert decide(DAYS[-5], st, ENTRY, EXIT) is None
    # and days before the window never enter
    assert decide(DAYS[0], st, ENTRY, EXIT) is None


def test_no_double_entry_same_month():
    st = FlowState(holding_qty=0.0, entered_month=f"{ENTRY.year:04d}-{ENTRY.month:02d}")
    assert decide(ENTRY, st, ENTRY, EXIT) is None


def test_holds_through_the_window():
    st = FlowState(holding_qty=5.0, entered_month=f"{ENTRY.year:04d}-{ENTRY.month:02d}")
    for d in DAYS[-6:-2]:                      # between entry and exit
        assert decide(d, st, ENTRY, EXIT) is None


def test_exits_on_exit_day_and_keeps_retrying():
    st = FlowState(holding_qty=5.0, entered_month=f"{ENTRY.year:04d}-{ENTRY.month:02d}")
    assert decide(EXIT, st, ENTRY, EXIT) == "EXIT"
    # sell failed (still holding): next session must retry, not give up
    assert decide(DAYS[-1], st, ENTRY, EXIT) == "EXIT"


def test_month_rollover_forces_exit():
    """Agent down over the turn: position from June must be closed in July."""
    st = FlowState(holding_qty=5.0, entered_month="2026-06")
    assert decide(DAYS[0], st, ENTRY, EXIT) == "EXIT"


def test_flat_and_no_window_does_nothing():
    assert decide(DAYS[0], FlowState(), None, None) is None


# ------------------------------------------------------------- state file
def test_state_round_trip(tmp_path):
    p = str(tmp_path / "flow_state.json")
    st = FlowState(holding_qty=3.21, entered_month="2026-08", exited_month="2026-07")
    st.save(p)
    back = FlowState.load(p)
    assert back == st


def test_state_load_missing_file_is_flat(tmp_path):
    st = FlowState.load(str(tmp_path / "nope.json"))
    assert st.holding_qty == 0.0 and st.entered_month == ""


# ------------------------------------------------------- trader ignore list
def test_alpaca_ignore_parsing(monkeypatch):
    # alpaca-py lives only in the Docker images; skip locally, run in-container.
    pytest.importorskip("alpaca")
    from alpaca_connector import AlpacaConnector

    monkeypatch.setenv("ALPACA_IGNORE_SYMBOLS", "tlt, EDV ,")
    assert AlpacaConnector.ignored_symbols() == {"TLT", "EDV"}
    monkeypatch.setenv("ALPACA_IGNORE_SYMBOLS", "")
    assert AlpacaConnector.ignored_symbols() == set()


# ------------------------------------------------- mocked-broker behaviour
import json
import logging
from datetime import timezone

from agents.flow_trader import FlowTraderAgent


class _FakeCal:
    """Weekdays of the month, minus 25 Dec (holiday) — Dec 2026 entry/exit
    then land on 22/30 Dec as in the real NYSE calendar."""
    def schedule(self, start_date, end_date):
        import pandas as pd
        days = pd.bdate_range(start_date, end_date)
        days = [d for d in days if not (d.month == 12 and d.day == 25)]
        return type("S", (), {"index": pd.DatetimeIndex(days)})()


class _FakeBroker:
    def __init__(self, qty=0.0, avg=0.0, price=100.0, fill=None):
        self.qty, self.avg, self.price = qty, avg, price
        self.fill = fill            # (filled_qty, avg_price) or None
        self.orders = []
        self.positions_unavailable = False

    def get_positions(self, include_ignored=False):
        if self.positions_unavailable:
            return None
        if self.qty <= 0:
            return {}
        return {"TLT": {"quantity": self.qty, "avg_cost": self.avg}}

    def get_account_summary(self):
        return {"NetLiquidation": 100.0, "AvailableFunds": 100.0}

    def get_current_price(self, symbol):
        return self.price

    def place_market_order(self, symbol, action, quantity, **kw):
        self.orders.append((symbol, action, quantity))
        # simulate the fill landing at the broker
        if self.fill:
            if action == "BUY":
                self.qty += self.fill[0]; self.avg = self.fill[1]
            else:
                self.qty = max(self.qty - self.fill[0], 0.0)
        return "order-1"

    def get_order_fill(self, order_id, max_wait=10.0):
        return self.fill


class _FakeDB:
    def __init__(self):
        self.trades = []
    def insert_trade(self, **kw):
        self.trades.append(kw)


def _agent(tmp_path, broker, state=None):
    agent = object.__new__(FlowTraderAgent)
    agent.logger = logging.getLogger("test.flow")
    agent.broker = broker
    agent.db = _FakeDB()
    agent.cal = _FakeCal()
    agent.session = type("S", (), {"_tz": timezone.utc})()
    agent.state = state or FlowState()
    agent._state_path = str(tmp_path / "flow_state.json")
    agent._reconciled = True
    return agent


def test_exit_records_real_pnl_from_pre_sell_avg_cost(tmp_path):
    broker = _FakeBroker(qty=0.5, avg=90.0, price=91.0, fill=(0.5, 92.0))
    agent = _agent(tmp_path, broker,
                   FlowState(holding_qty=0.5, entered_month="2026-12",
                             entry_avg_cost=90.0))
    agent._exit(date(2026, 12, 30))
    assert agent.state.holding_qty == 0.0
    assert agent.state.exited_month == "2026-12"
    (trade,) = agent.db.trades
    assert trade["pnl"] == pytest.approx((92.0 - 90.0) * 0.5)
    assert trade["quantity"] == 0.5


def test_exit_partial_fill_keeps_remainder_for_retry(tmp_path):
    broker = _FakeBroker(qty=0.5, avg=90.0, price=92.0, fill=(0.3, 92.0))
    agent = _agent(tmp_path, broker,
                   FlowState(holding_qty=0.5, entered_month="2026-12",
                             entry_avg_cost=90.0))
    agent._exit(date(2026, 12, 30))
    assert agent.state.holding_qty == pytest.approx(0.2)
    assert agent.db.trades[0]["pnl"] == pytest.approx(2.0 * 0.3)
    assert decide(date(2026, 12, 31), agent.state,
                  date(2026, 12, 22), date(2026, 12, 30)) == "EXIT"


def test_entry_records_filled_qty_not_intended(tmp_path):
    # budget 50% of $100 at $100 -> intended 0.5; only 0.3 fills
    broker = _FakeBroker(price=100.0, fill=(0.3, 100.5))
    agent = _agent(tmp_path, broker)
    agent._enter(date(2026, 12, 22))
    assert agent.state.holding_qty == pytest.approx(0.3)
    assert agent.state.entry_avg_cost == pytest.approx(100.5)
    assert agent.db.trades[0]["quantity"] == pytest.approx(0.3)


def test_entry_never_double_enters_existing_broker_position(tmp_path):
    broker = _FakeBroker(qty=0.4, avg=88.0)
    agent = _agent(tmp_path, broker)
    agent._enter(date(2026, 12, 22))
    assert broker.orders == []                      # no buy placed
    assert agent.state.holding_qty == pytest.approx(0.4)   # adopted instead


def test_reconcile_adopts_orphan_inside_window_and_holds(tmp_path):
    broker = _FakeBroker(qty=0.4, avg=88.0)
    agent = _agent(tmp_path, broker)
    assert agent._reconcile(today=date(2026, 12, 23)) is True
    assert agent.state.holding_qty == pytest.approx(0.4)
    assert agent.state.entry_avg_cost == pytest.approx(88.0)
    assert agent.state.entered_month == "2026-12"
    assert decide(date(2026, 12, 23), agent.state,
                  date(2026, 12, 22), date(2026, 12, 30)) is None


def test_reconcile_adopts_orphan_outside_window_and_exits(tmp_path):
    broker = _FakeBroker(qty=0.4, avg=88.0)
    agent = _agent(tmp_path, broker)
    assert agent._reconcile(today=date(2026, 12, 10)) is True
    assert agent.state.entered_month == ""
    assert decide(date(2026, 12, 10), agent.state,
                  date(2026, 12, 22), date(2026, 12, 30)) == "EXIT"


def test_reconcile_clears_vanished_position(tmp_path):
    broker = _FakeBroker(qty=0.0)
    agent = _agent(tmp_path, broker,
                   FlowState(holding_qty=0.5, entered_month="2026-12"))
    assert agent._reconcile(today=date(2026, 12, 23)) is True
    assert agent.state.holding_qty == 0.0
    assert broker.orders == []


def test_reconcile_qty_mismatch_trusts_broker(tmp_path):
    broker = _FakeBroker(qty=0.2, avg=91.0)
    agent = _agent(tmp_path, broker,
                   FlowState(holding_qty=0.5, entered_month="2026-12",
                             entry_avg_cost=90.0))
    assert agent._reconcile(today=date(2026, 12, 23)) is True
    assert agent.state.holding_qty == pytest.approx(0.2)
    assert agent.state.entry_avg_cost == pytest.approx(91.0)


def test_reconcile_broker_unavailable_blocks_and_keeps_state(tmp_path):
    broker = _FakeBroker(qty=0.5, avg=90.0)
    broker.positions_unavailable = True
    agent = _agent(tmp_path, broker,
                   FlowState(holding_qty=0.5, entered_month="2026-12"))
    assert agent._reconcile(today=date(2026, 12, 23)) is False
    assert agent.state.holding_qty == pytest.approx(0.5)


def test_slippage_vs_reference_is_logged(tmp_path, caplog):
    broker = _FakeBroker(price=100.0, fill=(0.5, 100.10))
    agent = _agent(tmp_path, broker)
    with caplog.at_level(logging.INFO, logger="test.flow"):
        agent._enter(date(2026, 12, 22))
    assert "slippage vs reference" in caplog.text
    assert "+10.0 bps" in caplog.text


def test_state_file_without_entry_avg_cost_still_loads(tmp_path):
    p = tmp_path / "flow_state.json"
    p.write_text(json.dumps({"holding_qty": 0.5, "entered_month": "2026-12",
                             "exited_month": "2026-11"}))
    st = FlowState.load(str(p))
    assert st.holding_qty == 0.5 and st.entry_avg_cost == 0.0


def test_compose_passes_flow_timing_env_with_validated_defaults():
    compose = open("docker-compose.yml").read()
    flow = compose[compose.index("  flow-us:"):]
    flow = flow[:flow.index("\n  # ===")] if "\n  # ===" in flow else flow
    assert "FLOW_ENABLED=${FLOW_ENABLED:-false}" in flow
    assert "FLOW_ENTRY_DAYS_BEFORE_END=${FLOW_ENTRY_DAYS_BEFORE_END:-7}" in flow
    assert "FLOW_EXIT_DAYS_BEFORE_END=${FLOW_EXIT_DAYS_BEFORE_END:-1}" in flow
    assert "FLOW_ACT_WINDOW_MIN=${FLOW_ACT_WINDOW_MIN:-15}" in flow


def test_short_sale_guard_uses_broker_truth_despite_ignore_list(monkeypatch):
    pytest.importorskip("alpaca")
    from alpaca_connector import AlpacaConnector

    monkeypatch.setenv("ALPACA_IGNORE_SYMBOLS", "TLT")
    conn = object.__new__(AlpacaConnector)
    pos = type("P", (), {"qty": "0.5", "symbol": "TLT",
                         "avg_entry_price": "90", "market_value": "45"})()
    submitted = []
    conn.trading_client = type("C", (), {
        "get_all_positions": lambda self: [pos],
        "submit_order": lambda self, order_data: submitted.append(order_data)
        or type("O", (), {"id": "x1"})(),
    })()
    # default read hides the ignored symbol (intraday shield intact)...
    assert conn.get_positions() == {}
    # ...broker-truth read sees it, and the exit sell is not blocked
    assert conn.get_positions(include_ignored=True)["TLT"]["quantity"] == 0.5
    assert conn.place_market_order("TLT", "SELL", 0.5) == "x1"
    assert len(submitted) == 1
