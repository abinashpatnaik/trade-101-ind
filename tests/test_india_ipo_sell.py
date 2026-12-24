"""India IPO listing-day sell: blocklist, qty cap, approval, idempotency."""
import json

import pytest

import india_ipo_sell as ipo
import india_sip as sip


class FakeClient:
    def __init__(self, holdings=None, ltp=500.0, fill="COMPLETE",
                 reject=False):
        self._holdings = holdings or {}
        self._ltp = ltp
        self._fill = fill
        self._reject = reject
        self.placed = []

    def holdings_all(self):
        return dict(self._holdings)

    def price(self, symbol):
        return self._ltp

    def place_sell(self, symbol, qty, ltp):
        assert symbol not in ipo.BLOCKLIST
        self.placed.append((symbol, qty, ltp))
        if self._reject:
            return {"stat": "Not_Ok", "emsg": "Rejected: test"}
        return {"stat": "Ok", "norenordno": "ORD1"}

    def order_status(self, orderno):
        return {"status": self._fill, "fillshares": "10",
                "avgprc": "499.00", "rejreason": None}


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for k in ("INDIA_IPO_KILL", "INDIA_IPO_SELL_APPROVED"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(sip, "market_open", lambda now: True)


def write_state(tmp_path, entries):
    p = tmp_path / "ipo.json"
    p.write_text(json.dumps({"entries": entries}))
    return p


ENTRY = {"symbol": "NEWCO", "qty": 10, "listing_date": "2027-01-15",
         "status": "allotted"}


def test_blocklist_is_sip_basket():
    assert ipo.BLOCKLIST == sip.WHITELIST and len(ipo.BLOCKLIST) == 9
    assert not hasattr(sip.ShoonyaClient, "place_sell")  # SIP invariant


def test_sell_limit_rounds_down_to_010_tick():
    assert ipo.sell_limit(500.0) == 497.50
    assert ipo.sell_limit(231.92) == 230.70  # 230.76 -> down
    assert ipo.sell_limit(100.04) == 99.50
    with pytest.raises(ValueError):
        ipo.sell_limit(0)


def test_plan_places_nothing(tmp_path):
    c = FakeClient({"NEWCO": 10})
    out = ipo.run("plan", c, write_state(tmp_path, [dict(ENTRY)]))
    assert out["status"] == "planned-not-approved" and c.placed == []
    assert out["entries"][0]["sell_qty"] == 10


def test_execute_requires_exact_approval(tmp_path, monkeypatch):
    c = FakeClient({"NEWCO": 10})
    p = write_state(tmp_path, [dict(ENTRY)])
    assert ipo.run("execute", c, p)["status"] == "approval-mismatch-refused"
    monkeypatch.setenv("INDIA_IPO_SELL_APPROVED", "NEWCO:2027-01-16")
    assert ipo.run("execute", c, p)["status"] == "approval-mismatch-refused"
    assert c.placed == []


def test_execute_sells_and_is_idempotent(tmp_path, monkeypatch):
    monkeypatch.setenv("INDIA_IPO_SELL_APPROVED", "NEWCO:2027-01-15")
    c = FakeClient({"NEWCO": 10})
    p = write_state(tmp_path, [dict(ENTRY)])
    out = ipo.run("execute", c, p)
    assert out["status"] == "sold" and c.placed == [("NEWCO", 10, 500.0)]
    state = json.loads(p.read_text())
    assert state["entries"][0]["status"] == "sold"
    assert state["entries"][0]["orderno"] == "ORD1"
    out2 = ipo.run("execute", c, p)
    assert out2["status"] == "refused" and len(c.placed) == 1


def test_qty_capped_at_holdings(tmp_path, monkeypatch):
    monkeypatch.setenv("INDIA_IPO_SELL_APPROVED", "NEWCO:2027-01-15")
    c = FakeClient({"NEWCO": 4})  # recorded 10, only 4 held
    out = ipo.run("execute", c, write_state(tmp_path, [dict(ENTRY)]))
    assert out["status"] == "sold" and c.placed[0][1] == 4


def test_nothing_held_refused(tmp_path, monkeypatch):
    monkeypatch.setenv("INDIA_IPO_SELL_APPROVED", "NEWCO:2027-01-15")
    c = FakeClient({})
    out = ipo.run("execute", c, write_state(tmp_path, [dict(ENTRY)]))
    assert out["status"] == "nothing-held-refused" and c.placed == []


def test_sip_basket_name_blocked_even_if_recorded(tmp_path, monkeypatch):
    monkeypatch.setenv("INDIA_IPO_SELL_APPROVED", "TCS:2027-01-15")
    entry = {"symbol": "TCS", "qty": 1, "listing_date": "2027-01-15",
             "status": "allotted"}
    c = FakeClient({"TCS": 1})
    out = ipo.run("execute", c, write_state(tmp_path, [entry]))
    assert out["status"] == "refused" and "blocklist" in out["reason"]
    assert c.placed == []


def test_kill_switch(tmp_path, monkeypatch):
    monkeypatch.setenv("INDIA_IPO_KILL", "true")
    monkeypatch.setenv("INDIA_IPO_SELL_APPROVED", "NEWCO:2027-01-15")
    c = FakeClient({"NEWCO": 10})
    out = ipo.run("execute", c, write_state(tmp_path, [dict(ENTRY)]))
    assert out["status"] == "killed" and c.placed == []


def test_rejected_order_frees_entry(tmp_path, monkeypatch):
    monkeypatch.setenv("INDIA_IPO_SELL_APPROVED", "NEWCO:2027-01-15")
    c = FakeClient({"NEWCO": 10}, reject=True)
    p = write_state(tmp_path, [dict(ENTRY)])
    out = ipo.run("execute", c, p)
    assert out["status"] == "order-rejected" and out["emsg"]
    assert json.loads(p.read_text())["entries"][0]["status"] == "allotted"


def test_unconfirmed_fill_never_retries(tmp_path, monkeypatch):
    monkeypatch.setenv("INDIA_IPO_SELL_APPROVED", "NEWCO:2027-01-15")
    c = FakeClient({"NEWCO": 10}, fill="OPEN")
    p = write_state(tmp_path, [dict(ENTRY)])
    out = ipo.run("execute", c, p)
    assert out["status"] == "sell-placed-unconfirmed"
    out2 = ipo.run("execute", c, p)
    assert out2["status"] == "refused" and len(c.placed) == 1


def test_place_sell_payload_shape(monkeypatch):
    monkeypatch.setenv("SHOONYA_USER_ID", "FN000000")
    client = ipo.IpoShoonyaClient(session=object())
    captured = {}
    client._post = lambda ep, payload: captured.update(
        endpoint=ep, **payload) or {"stat": "Ok"}
    client.place_sell("NEWCO", 10, 500.0)
    assert captured["endpoint"] == "PlaceOrder"
    assert captured["trantype"] == "S" and captured["prctyp"] == "LMT"
    assert captured["prd"] == "C" and captured["ret"] == "DAY"
    assert captured["tsym"] == "NEWCO-EQ" and captured["prc"] == "497.50"
    assert captured["remarks"] == "india-ipo-sell-NEWCO"
    with pytest.raises(AssertionError):
        client.place_sell("INFY", 1, 100.0)
