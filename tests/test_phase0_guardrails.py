"""
Phase 0 guardrails (2026-12-17 rebuild plan).

Live evidence behind each gate:
- 09:xx ET entries lost $5.30 over 162 trips; 10:xx entries net positive
  -> earliest-entry gate (10:00 America/New_York in US compose).
- July 2026 churn (210 round trips) was the account's biggest bleed;
  Aug-Sep at ~2 trips/day were ~break-even -> daily trade cap.
- Buy gate approved 85/85 post-calibration and silent fallbacks ran the
  pipeline in unchosen configurations for months -> fail-closed entries.
- Sell-leg slippage unmeasured because close_position() exits logged no
  order intent -> SELL intent logging with signal/reference price.

All gates are entries-only: exits must never be blocked.
"""

from __future__ import annotations

import csv
import datetime as _dt
import logging
import os
import threading

import pytest

from config import config
from decision_engine import DecisionEngine
from trend_engine import TrendSignal

PORTFOLIO = {"portfolio_value": 100_000.0, "available_funds": 100_000.0,
             "open_positions": {}}


@pytest.fixture()
def buy_signal():
    return TrendSignal(
        symbol="AAPL", rsi=55.0, ema_signal="bullish", macd_signal="bullish",
        vwap_signal="above", overall_trend=0.8, atr=4.0, current_price=100.0,
        adx=30.0, volume_ratio=2.0,
    )


@pytest.fixture()
def engine(monkeypatch):
    eng = DecisionEngine()
    # Isolate from whatever the ambient env/compose set.
    monkeypatch.setattr(eng._risk, "max_entries_per_symbol_per_day", 0, raising=False)
    monkeypatch.setattr(eng._risk, "max_trades_per_day", 0, raising=False)
    monkeypatch.setattr(eng._risk, "earliest_entry_time", "", raising=False)
    monkeypatch.setattr(config.agent, "fail_closed_entries", False, raising=False)
    return eng


def _decide(eng, signal, symbol="AAPL", ml=0.99, portfolio=None):
    return eng.make_decision(
        symbol=symbol, trend_signal=signal, sentiment_score=0.0,
        current_price=100.0, portfolio=portfolio or PORTFOLIO,
        ml_confidence_day=ml,
    )


# ----------------------------------------------------------------------
# Daily trade cap
# ----------------------------------------------------------------------

def test_daily_cap_blocks_after_limit(engine, buy_signal, monkeypatch):
    monkeypatch.setattr(engine._risk, "max_trades_per_day", 2, raising=False)
    for sym in ("AAPL", "MSFT"):
        assert _decide(engine, buy_signal, symbol=sym).action == "BUY"
        engine.register_entry(sym)
    blocked = _decide(engine, buy_signal, symbol="NVDA")
    assert blocked.action == "HOLD"
    assert "daily trade cap" in blocked.reason.lower()


def test_daily_cap_zero_is_unlimited(engine, buy_signal):
    for i in range(6):
        assert _decide(engine, buy_signal, symbol=f"S{i}").action == "BUY"
        engine.register_entry(f"S{i}")
    assert engine.entries_used_today() == 6


def test_daily_cap_never_blocks_exits(engine, buy_signal, monkeypatch):
    monkeypatch.setattr(engine._risk, "max_trades_per_day", 1, raising=False)
    engine.register_entry("MSFT")
    held = {"portfolio_value": 100_000.0, "available_funds": 100_000.0,
            "open_positions": {"AAPL": {"quantity": 10, "avg_cost": 100.0}}}
    d = _decide(engine, buy_signal, ml=0.05, portfolio=held)
    assert d.action != "BUY"
    assert "daily trade cap" not in d.reason.lower()


# ----------------------------------------------------------------------
# Earliest-entry gate
# ----------------------------------------------------------------------

def _fake_now(monkeypatch, utc_dt):
    real = _dt.datetime

    class _Fake(real):
        @classmethod
        def now(cls, tz=None):
            base = real(utc_dt.year, utc_dt.month, utc_dt.day,
                        utc_dt.hour, utc_dt.minute, tzinfo=_dt.timezone.utc)
            return base.astimezone(tz) if tz else base.replace(tzinfo=None)

    monkeypatch.setattr("decision_engine.datetime", _Fake)


def test_earliest_gate_blocks_0930_est(engine, buy_signal, monkeypatch):
    monkeypatch.setattr(engine._risk, "earliest_entry_time", "10:00", raising=False)
    monkeypatch.setattr(engine._risk, "earliest_entry_tz", "America/New_York", raising=False)
    _fake_now(monkeypatch, _dt.datetime(2026, 1, 15, 14, 30))  # 09:30 EST
    d = _decide(engine, buy_signal)
    assert d.action == "HOLD"
    assert "earliest entry" in d.reason.lower()


def test_earliest_gate_allows_1030_edt(engine, buy_signal, monkeypatch):
    monkeypatch.setattr(engine._risk, "earliest_entry_time", "10:00", raising=False)
    monkeypatch.setattr(engine._risk, "earliest_entry_tz", "America/New_York", raising=False)
    _fake_now(monkeypatch, _dt.datetime(2026, 7, 15, 14, 30))  # 10:30 EDT
    assert _decide(engine, buy_signal).action == "BUY"


def test_earliest_gate_disabled_by_default(engine, buy_signal):
    assert engine._earliest_entry_block() is None
    assert _decide(engine, buy_signal).action == "BUY"


def test_earliest_gate_malformed_config_disables(engine, monkeypatch):
    monkeypatch.setattr(engine._risk, "earliest_entry_time", "ten", raising=False)
    assert engine._earliest_entry_block() is None


# ----------------------------------------------------------------------
# Fail-closed entries (decision engine)
# ----------------------------------------------------------------------

def test_fail_closed_blocks_entry_without_ml(engine, buy_signal, monkeypatch):
    monkeypatch.setattr(config.agent, "fail_closed_entries", True, raising=False)
    monkeypatch.setattr(config.ai, "enabled", True, raising=False)
    monkeypatch.setattr(config.ai, "primary_driver", True, raising=False)
    d = _decide(engine, buy_signal, ml=0.0)
    assert d.action == "HOLD"
    assert "fail-closed" in d.reason.lower()


def test_fail_closed_off_keeps_classic_fallback(engine, buy_signal, monkeypatch):
    monkeypatch.setattr(config.ai, "enabled", True, raising=False)
    monkeypatch.setattr(config.ai, "primary_driver", True, raising=False)
    # fail_closed_entries is False via the engine fixture: classic path.
    assert _decide(engine, buy_signal, ml=0.0).action == "BUY"


def test_fail_closed_never_strands_held_position(engine, buy_signal, monkeypatch):
    monkeypatch.setattr(config.agent, "fail_closed_entries", True, raising=False)
    monkeypatch.setattr(config.ai, "enabled", True, raising=False)
    monkeypatch.setattr(config.ai, "primary_driver", True, raising=False)
    held = {"portfolio_value": 100_000.0, "available_funds": 100_000.0,
            "open_positions": {"AAPL": {"quantity": 10, "avg_cost": 100.0}}}
    d = _decide(engine, buy_signal, ml=0.0, portfolio=held)
    assert "fail-closed" not in d.reason.lower()


# ----------------------------------------------------------------------
# Fail-closed vetting
# ----------------------------------------------------------------------

class _BusStub:
    def __init__(self):
        self.state = {}

    def set_state(self, key, value):
        self.state[key] = value

    def publish(self, *a, **k):
        pass

    def heartbeat(self, *a, **k):
        pass

    def set_marker(self, *a, **k):
        pass


class _SessionStub:
    def get_session_date(self):
        return "2026-12-17"


class _ExplodingFeed:
    def get_ohlcv(self, *a, **k):
        raise RuntimeError("data feed down")


def _vetting_agent(monkeypatch, fail_closed, model_day=object()):
    from agents.vetting import VettingAgent
    agent = VettingAgent.__new__(VettingAgent)
    agent.logger = logging.getLogger("test-vetting")
    agent.config = config
    agent.market = "US"
    agent._stop = threading.Event()
    agent.bus = _BusStub()
    agent.session = _SessionStub()
    agent.price_feed = _ExplodingFeed()
    agent.decision_engine = DecisionEngine()
    agent.trend_engine = None
    agent.ai_validator = type("V", (), {"model_day": model_day,
                                        "model_swing": object()})()
    agent._vet_lock = threading.Lock()
    monkeypatch.setattr(config.agent, "fail_closed_entries", fail_closed, raising=False)
    monkeypatch.setattr(config.ai, "enabled", True, raising=False)
    return agent


def test_vetting_data_failure_blocks_when_fail_closed(monkeypatch, tmp_path):
    monkeypatch.setattr("agents.vetting._DATA_DIR", str(tmp_path))
    agent = _vetting_agent(monkeypatch, fail_closed=True)
    agent._vet_targets(["AAPL"], "test")
    vetted = agent.bus.state["vetted_targets"]
    assert vetted["approved"] == []
    assert "AAPL" in vetted["blocked"]


def test_vetting_data_failure_passes_when_not_fail_closed(monkeypatch, tmp_path):
    monkeypatch.setattr("agents.vetting._DATA_DIR", str(tmp_path))
    agent = _vetting_agent(monkeypatch, fail_closed=False)
    agent._vet_targets(["AAPL"], "test")
    assert agent.bus.state["vetted_targets"]["approved"] == ["AAPL"]


def test_vetting_missing_model_blocks_when_fail_closed(monkeypatch, tmp_path):
    monkeypatch.setattr("agents.vetting._DATA_DIR", str(tmp_path))
    agent = _vetting_agent(monkeypatch, fail_closed=True, model_day=None)
    agent._vet_targets(["AAPL"], "test")
    vetted = agent.bus.state["vetted_targets"]
    assert vetted["approved"] == []
    assert "ML model unavailable" in vetted["blocked"]["AAPL"]


# ----------------------------------------------------------------------
# SELL order-intent logging (sell-leg slippage)
# ----------------------------------------------------------------------

class _BrokerStub:
    def __init__(self, price=99.5):
        self._price = price
        self.placed = []

    def is_connected(self):
        return True

    def place_market_order(self, symbol, action, quantity, outsideRth=False):
        self.placed.append((symbol, action, quantity))
        return 4242

    def get_current_price(self, symbol):
        return self._price

    def get_order_fill_price(self, order_id):
        return 99.4

    def cancel_order(self, order_id):
        pass


def _executor(monkeypatch, tmp_path, broker):
    import order_executor
    monkeypatch.setattr(order_executor, "_DATA_DIR", str(tmp_path))
    ex = order_executor.OrderExecutor(broker)
    # Keep state dumps out of the repo data dir.
    monkeypatch.setattr(ex, "_dump_state", lambda: None)
    return ex


def _intent_rows(tmp_path):
    files = [f for f in os.listdir(tmp_path) if f.startswith("order_intents_")]
    assert len(files) == 1, files
    with open(os.path.join(tmp_path, files[0])) as f:
        return list(csv.DictReader(f))


def test_close_position_logs_sell_intent_with_signal_price(monkeypatch, tmp_path):
    ex = _executor(monkeypatch, tmp_path, _BrokerStub())
    assert ex.close_position("AAPL", 0.5, signal_price=100.25) is True
    rows = _intent_rows(tmp_path)
    assert len(rows) == 1
    assert rows[0]["action"] == "SELL"
    assert float(rows[0]["signal_price"]) == pytest.approx(100.25)
    assert float(rows[0]["quantity"]) == pytest.approx(0.5)


def test_close_position_falls_back_to_broker_price(monkeypatch, tmp_path):
    ex = _executor(monkeypatch, tmp_path, _BrokerStub(price=88.8))
    assert ex.close_position("MSFT", 1.0) is True
    rows = _intent_rows(tmp_path)
    assert float(rows[0]["signal_price"]) == pytest.approx(88.8)


# ----------------------------------------------------------------------
# Compose defaults pin the US guardrails
# ----------------------------------------------------------------------

def test_compose_us_guardrail_defaults():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    compose = open(os.path.join(root, "docker-compose.yml")).read()
    us_block = compose.split("agent-us:")[1].split("orchestrator-us:")[0]
    assert "MAX_ENTRIES_PER_SYMBOL_PER_DAY=${US_MAX_ENTRIES_PER_SYMBOL:-1}" in us_block
    assert "MAX_TRADES_PER_DAY=${US_MAX_TRADES_PER_DAY:-4}" in us_block
    assert "EARLIEST_ENTRY_TIME=${US_EARLIEST_ENTRY_ET:-10:00}" in us_block
    assert "FAIL_CLOSED_ENTRIES=${US_FAIL_CLOSED_ENTRIES:-true}" in us_block
    assert "PYRAMID_ENABLED=${US_PYRAMID_ENABLED:-false}" in us_block
