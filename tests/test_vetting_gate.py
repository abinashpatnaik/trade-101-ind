"""
Vetting gate + phantom trailing-stop state.

Bug 1 (live, 2026-12-17): vetting blocked every nomination (0 approved —
each replay produced 0 trades, FAIL under VETTING_MIN_BACKTEST_TRADES=1)
yet MRNA was bought. `_effective_targets()` only honoured the verdict when
`approved` was non-empty; an empty list fell through to the daily-targets
file / full config universe, so the backtest screen was advisory exactly
when it said "trade nothing".

Bug 2 (live, 2026-12-17): close_position() popped the in-memory trailing
tracker but never persisted, leaving MRNA's trailing stop in
executor_state_US.json after exit — a phantom stop reloaded on restart.
"""

import json
import os
from datetime import datetime, timedelta, timezone

from agents.trader import TradingAgent

TODAY = "2026-12-17"
NOW = datetime(2026, 12, 17, 15, 0, tzinfo=timezone.utc)


def _verdict(approved, blocked=None, session_date=TODAY, age_minutes=30):
    return {
        "session_date": session_date,
        "generated_at": (NOW - timedelta(minutes=age_minutes)).isoformat(),
        "approved": approved,
        "blocked": blocked or {},
        "source": "premarket",
    }


def gate(vetted, enabled=True, **kw):
    return TradingAgent._vetting_gate(vetted, TODAY, enabled, now=NOW, **kw)


# ----------------------------------------------------------------------
# Gate ON: verdict is authoritative, fail-closed
# ----------------------------------------------------------------------

def test_zero_approved_blocks_all_entries():
    """The exact 2026-12-17 case: 0 approved must mean no targets, NOT
    fall-through to the universe."""
    targets, reason = gate(_verdict([], {"MRNA": "backtest_ev=0.00% over 0 trades"}))
    assert targets == []
    assert "approved 0" in reason


def test_approved_symbols_are_the_only_targets():
    targets, _ = gate(_verdict(["AAPL", "MSFT"], {"MRNA": "backtest_ev=-1%"}))
    assert sorted(targets) == ["AAPL", "MSFT"]


def test_blocked_symbol_never_entered_even_if_also_approved():
    targets, _ = gate(_verdict(["MRNA", "AAPL"], {"MRNA": "blocked"}))
    assert targets == ["AAPL"]


def test_missing_report_fails_closed():
    for vetted in (None, {}, "garbage", []):
        targets, reason = gate(vetted)
        assert targets == [], vetted
        assert "missing" in reason


def test_stale_session_date_fails_closed():
    targets, reason = gate(_verdict(["AAPL"], session_date="2026-12-16"))
    assert targets == []
    assert "stale" in reason


def test_missing_timestamp_fails_closed():
    v = _verdict(["AAPL"])
    del v["generated_at"]
    targets, reason = gate(v)
    assert targets == []
    assert "generated_at" in reason


def test_old_report_fails_closed():
    targets, reason = gate(_verdict(["AAPL"], age_minutes=721))
    assert targets == []
    assert "stale" in reason


def test_premarket_report_still_fresh_at_close():
    # Vetted ~08:00 ET, checked 15:00 ET = 420 min — inside the 720 default.
    targets, _ = gate(_verdict(["AAPL"], age_minutes=420))
    assert targets == ["AAPL"]


def test_malformed_approved_fails_closed():
    v = _verdict(["AAPL"])
    v["approved"] = "AAPL"
    targets, reason = gate(v)
    assert targets == []
    assert "malformed" in reason


# ----------------------------------------------------------------------
# Gate OFF: legacy advisory behaviour (rollback path)
# ----------------------------------------------------------------------

def test_gate_off_honours_nonempty_verdict():
    targets, _ = gate(_verdict(["AAPL"], {"MRNA": "x"}), enabled=False)
    assert targets == ["AAPL"]


def test_gate_off_empty_verdict_falls_through():
    """Rollback restores the old advisory fall-through (targets=None)."""
    targets, _ = gate(_verdict([], {"MRNA": "x"}), enabled=False)
    assert targets is None


def test_gate_off_missing_report_falls_through():
    targets, _ = gate(None, enabled=False)
    assert targets is None


# ----------------------------------------------------------------------
# Compose: US opts into the gate, with a named rollback var
# ----------------------------------------------------------------------

def test_compose_us_vetting_gate_default():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    compose = open(os.path.join(root, "docker-compose.yml")).read()
    us_block = compose.split("agent-us:")[1].split("orchestrator-us:")[0]
    assert "VETTING_GATE_ENTRIES=${US_VETTING_GATE_ENTRIES:-true}" in us_block


# ----------------------------------------------------------------------
# Phantom trailing-stop state
# ----------------------------------------------------------------------

class _BrokerStub:
    def is_connected(self):
        return True

    def place_market_order(self, symbol, action, quantity, outsideRth=False):
        return 12345

    def get_current_price(self, symbol):
        return 100.0

    def get_order_fill_price(self, order_id):
        return 99.4

    def cancel_order(self, order_id):
        pass


def _executor(tmp_path, monkeypatch):
    import order_executor
    monkeypatch.setattr(order_executor, "_DATA_DIR", str(tmp_path))
    ex = order_executor.OrderExecutor(_BrokerStub())
    # Point state dumps at tmp_path regardless of repo data dir.
    state_path = str(tmp_path / "executor_state_US.json")
    monkeypatch.setattr(ex, "_get_state_path", lambda: state_path)
    return ex, state_path


def test_close_position_persists_cleared_state(tmp_path, monkeypatch):
    ex, state_path = _executor(tmp_path, monkeypatch)
    ex._trailing_high["MRNA"] = 280.0
    ex._lock_armed["MRNA"] = True
    ex._dump_state()
    assert "MRNA" in json.load(open(state_path))["trailing_high"]

    assert ex.close_position("MRNA", 0.0648, signal_price=275.62) is True

    on_disk = json.load(open(state_path))
    assert "MRNA" not in on_disk["trailing_high"]
    assert "MRNA" not in on_disk["open_orders"]
    assert "MRNA" not in on_disk.get("lock_armed", {})


def test_sync_prunes_phantom_trailing_state_immediately(tmp_path, monkeypatch):
    ex, state_path = _executor(tmp_path, monkeypatch)
    # Phantom: trailing state with no open order and no broker position.
    ex._trailing_high["MRNA"] = 280.0
    ex._lock_armed["MRNA"] = True
    ex._dump_state()

    ex.sync_positions({}, _BrokerStub())

    assert "MRNA" not in ex._trailing_high
    assert "MRNA" not in json.load(open(state_path))["trailing_high"]
