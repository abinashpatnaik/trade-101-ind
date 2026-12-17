"""CL target overrides are OFF by default (Phase 2, 2026-12-17).

_apply_trade_outcome_overrides relabels every bar of a traded
(symbol, date) by that day's gross P&L sign -- 4,209 row-assignments
from 197 trades in the 2026-12-17 US retrain -- before base rate /
AUC / calibration / thresholds. It is now gated behind
CL_TARGET_OVERRIDES_ENABLED (default false); the code path stays
intact for a possible entry-bar / net-P&L redesign.
"""

import sqlite3

import pandas as pd
import pytest

import ml_trainer
from ml_trainer import _apply_trade_outcome_overrides, cl_target_overrides_enabled


def _frame():
    ts = pd.date_range("2026-11-02 10:00", periods=4, freq="5min",
                       tz="America/New_York")
    return pd.DataFrame({
        "timestamp": ts,
        "symbol": ["MU"] * 4,
        "target": [1, 1, 0, 1],  # clean triple-barrier labels
    })


@pytest.fixture
def trades_db(tmp_path, monkeypatch):
    """A trades DB with one losing MU trade on 2026-11-02, wired in
    via ml_trainer.__file__ (the override path resolves data/ relative
    to the module file)."""
    (tmp_path / "data").mkdir()
    db = tmp_path / "data" / f"trading_{ml_trainer.ACTIVE_MARKET}.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE trades (symbol TEXT, pnl REAL, exit_reason TEXT, "
        "date TEXT, time TEXT, action TEXT)")
    conn.execute(
        "INSERT INTO trades VALUES ('MU', -5.0, 'STOP_LOSS', "
        "'2026-11-02', '11:00', 'BUY')")
    conn.commit()
    conn.close()
    monkeypatch.setattr(ml_trainer, "__file__", str(tmp_path / "ml_trainer.py"))
    return db


@pytest.mark.parametrize("value,expected", [
    (None, False), ("", False), ("false", False), ("0", False),
    ("no", False), ("off", False), ("garbage", False),
    ("true", True), ("TRUE", True), (" True ", True),
    ("1", True), ("yes", True), ("on", True),
])
def test_switch_parsing(monkeypatch, value, expected):
    if value is None:
        monkeypatch.delenv("CL_TARGET_OVERRIDES_ENABLED", raising=False)
    else:
        monkeypatch.setenv("CL_TARGET_OVERRIDES_ENABLED", value)
    assert cl_target_overrides_enabled() is expected


def test_overrides_off_by_default_labels_unchanged(monkeypatch, trades_db):
    monkeypatch.delenv("CL_TARGET_OVERRIDES_ENABLED", raising=False)
    out = _apply_trade_outcome_overrides(_frame(), "day")
    assert out["target"].tolist() == [1, 1, 0, 1]


def test_overrides_explicitly_off_labels_unchanged(monkeypatch, trades_db):
    monkeypatch.setenv("CL_TARGET_OVERRIDES_ENABLED", "false")
    out = _apply_trade_outcome_overrides(_frame(), "swing")
    assert out["target"].tolist() == [1, 1, 0, 1]


def test_overrides_on_applies_coarse_relabel(monkeypatch, trades_db):
    """Opt-in restores the old behaviour exactly: every bar of the
    traded symbol-day takes the trade's gross-P&L sign (loss -> 0)."""
    monkeypatch.setenv("CL_TARGET_OVERRIDES_ENABLED", "true")
    out = _apply_trade_outcome_overrides(_frame(), "day")
    assert out["target"].tolist() == [0, 0, 0, 0]
