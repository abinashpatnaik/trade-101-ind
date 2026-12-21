"""India SIP accumulator: rotation, caps, whitelist, no-sell, idempotency."""
import json

import pytest

import india_sip as sip

REAL_MARKET_OPEN = sip.market_open  # the autouse fixture stubs it out

PRICES = {"HDFCBANK": 877, "AXISBANK": 1405, "SHRIRAMFIN": 889,
          "ICICIBANK": 1636, "INFY": 1099, "TCS": 2540,
          "ITC": 305, "HINDUNILVR": 2178}
PE_OK = {s: pe for s, (_, _, pe) in sip.BASKET.items()}


class FakeClient:
    def __init__(self, holdings=None, cash=50_000):
        self._holdings = holdings or {}
        self._cash = cash
        self.placed = []

    def holdings(self):
        return self._holdings

    def prices(self):
        return dict(PRICES)

    def cash(self):
        return self._cash

    def place_buy(self, order, month):
        assert order.symbol in sip.WHITELIST
        self.placed.append(order)
        return {"stat": "Ok", "norenordno": f"ORD{len(self.placed)}"}


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for k in ("INDIA_SIP_KILL", "INDIA_SIP_AUTO", "INDIA_SIP_APPROVED_MONTH",
              "INDIA_SIP_PE_JSON", "INDIA_SIP_PE_FILE", "INDIA_SIP_PE_GUARDRAIL",
              "INDIA_SIP_PE_CEILING_MULT", "INDIA_SIP_MONTHLY_RS"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("INDIA_SIP_PE_JSON", json.dumps(PE_OK))
    monkeypatch.delenv("INDIA_SIP_PE_SOURCE", raising=False)
    monkeypatch.setattr(sip, "market_open", lambda now: True)


def test_basket_weights_and_whitelist():
    assert len(sip.WHITELIST) == 8
    assert abs(sum(w for _, w, _ in sip.BASKET.values()) - 1) < 1e-9
    assert all(t.endswith("-EQ") for t, _, _ in sip.BASKET.values())


def test_rotation_month1_within_cap():
    plan = sip.build_plan("2027-01", {}, PRICES, cash=50_000, pe_map=PE_OK)
    assert 9_000 < plan.total <= 10_000
    assert plan.residual_cash == pytest.approx(10_000 - plan.total)
    assert all(o.symbol in sip.WHITELIST for o in plan.orders)


def test_rotation_buys_underweight_not_overweight():
    holdings = {"INFY": sip.Holding("INFY", 100, 1000, PRICES["INFY"])}
    plan = sip.build_plan("2027-02", holdings, PRICES, 50_000, PE_OK)
    assert all(o.symbol != "INFY" for o in plan.orders)


def test_hard_cap_env_cannot_raise(monkeypatch):
    monkeypatch.setenv("INDIA_SIP_MONTHLY_RS", "50000")
    assert sip.monthly_budget() == 10_000
    plan = sip.build_plan("2027-01", {}, PRICES, 999_999, PE_OK, budget=50_000)
    assert plan.total <= 10_000


def test_cash_limits_budget():
    plan = sip.build_plan("2027-01", {}, PRICES, cash=3_000, pe_map=PE_OK)
    assert plan.total <= 3_000


def test_guardrail_skips_expensive_and_missing_pe():
    pe = dict(PE_OK, HINDUNILVR=45.7 * 2)
    del pe["TCS"]
    plan = sip.build_plan("2027-01", {}, PRICES, 50_000, pe)
    bought = {o.symbol for o in plan.orders}
    assert "HINDUNILVR" not in bought and "TCS" not in bought
    assert "ceiling" in plan.skipped["HINDUNILVR"]
    assert "unavailable" in plan.skipped["TCS"]


def test_guardrail_off_is_explicit(monkeypatch):
    monkeypatch.setenv("INDIA_SIP_PE_GUARDRAIL", "off")
    assert sip.guardrail_skips({}) == {}


def test_no_sell_path_exists():
    assert not hasattr(sip.ShoonyaClient, "place_sell")
    src = open(sip.__file__).read()
    assert '"trantype": "S"' not in src and "'S'" not in src.split("place_buy")[1]


def test_plan_mode_places_nothing(tmp_path):
    c = FakeClient()
    out = sip.run("plan", "2027-01", c, tmp_path / "s.json")
    assert out["status"] == "planned-not-approved" and c.placed == []


def test_execute_requires_approval(tmp_path):
    c = FakeClient()
    out = sip.run("execute", "2027-01", c, tmp_path / "s.json")
    assert out["status"] == "planned-not-approved" and c.placed == []


def test_execute_approved_then_idempotent(tmp_path, monkeypatch):
    monkeypatch.setenv("INDIA_SIP_APPROVED_MONTH", "2027-01")
    c = FakeClient()
    out = sip.run("execute", "2027-01", c, tmp_path / "s.json")
    assert out["status"] == "executed" and c.placed
    assert out["total"] <= 10_000
    n = len(c.placed)
    out2 = sip.run("execute", "2027-01", c, tmp_path / "s.json")
    assert out2["status"] == "duplicate-month-refused"
    assert len(c.placed) == n  # nothing placed twice


def test_kill_switch(tmp_path, monkeypatch):
    monkeypatch.setenv("INDIA_SIP_KILL", "true")
    monkeypatch.setenv("INDIA_SIP_AUTO", "true")
    c = FakeClient()
    assert sip.run("execute", "2027-01", c, tmp_path / "s.json")["status"] == "killed"
    assert c.placed == []


def test_monitor_alerts_read_only(tmp_path):
    holdings = {"ITC": sip.Holding("ITC", 10, 500, PRICES["ITC"])}  # -39%
    c = FakeClient(holdings)
    out = sip.run("monitor", "2027-01", c, tmp_path / "s.json")
    assert any("ITC" in a and "below avg cost" in a for a in out["alerts"])
    assert c.placed == []


def test_place_buy_rejects_non_whitelist(monkeypatch):
    monkeypatch.setenv("SHOONYA_USER_ID", "TEST")
    monkeypatch.setenv("SHOONYA_ACCESS_TOKEN", "x")
    client = sip.ShoonyaClient(session=object())
    with pytest.raises(AssertionError):
        client.place_buy(sip.PlannedOrder("RELIANCE", "RELIANCE-EQ", 1, 100),
                         "2027-01")


def test_totp_rfc6238_vector():
    # RFC 6238 SHA1 test secret "12345678901234567890" base32, T=59 -> 94287082 (8-digit); 6-digit tail
    assert sip.totp_now("GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ", at=59) == "287082"


class _Resp:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        pass

    def json(self):
        return self._payload


class _Session:
    def __init__(self):
        self.calls = []

    def post(self, url, data=None, headers=None, timeout=None):
        self.calls.append((url, data, headers))
        if url.endswith("QuickAuth"):
            return _Resp({"stat": "Ok", "susertoken": "tok123"})
        return _Resp({"stat": "Ok", "cash": "0"})


def test_quick_auth_auto_login(monkeypatch):
    monkeypatch.setenv("SHOONYA_USER_ID", "FN1")
    monkeypatch.setenv("SHOONYA_CLIENT_ID", "FN1_U")
    monkeypatch.setenv("SHOONYA_SECRET", "sekret")
    monkeypatch.setenv("SHOONYA_PASSWORD", "hunter2")
    monkeypatch.setenv("SHOONYA_TOTP_SECRET", "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ")
    monkeypatch.delenv("SHOONYA_ACCESS_TOKEN", raising=False)
    session = _Session()
    client = sip.ShoonyaClient(session=session)
    client.authenticate()
    url, data, _ = session.calls[0]
    assert url.endswith("NorenWClientTP/QuickAuth")
    import hashlib, json
    assert data.startswith("jData=")
    payload = json.loads(data[len("jData="):])
    assert payload["pwd"] == hashlib.sha256(b"hunter2").hexdigest()
    assert payload["appkey"] == hashlib.sha256(b"FN1|sekret").hexdigest()
    assert payload["vc"] == "FN1_U"
    assert len(payload["factor2"]) == 6 and payload["factor2"].isdigit()
    assert "hunter2" not in data
    # subsequent calls carry jKey on TP host
    assert client.cash() == 0.0
    url2, data2, _ = session.calls[1]
    assert "NorenWClientTP/Limits" in url2
    assert data2.startswith("jData=") and data2.endswith("&jKey=tok123")


def test_genacstok_sends_raw_jdata_body(monkeypatch):
    monkeypatch.setenv("SHOONYA_USER_ID", "FN1")
    monkeypatch.setenv("SHOONYA_CLIENT_ID", "FN1_U")
    monkeypatch.setenv("SHOONYA_SECRET", "sekret")
    monkeypatch.setenv("SHOONYA_AUTH_CODE", "abc")
    for k in ("SHOONYA_PASSWORD", "SHOONYA_TOTP_SECRET", "SHOONYA_ACCESS_TOKEN"):
        monkeypatch.delenv(k, raising=False)

    class S(_Session):
        def post(self, url, data=None, headers=None, timeout=None):
            self.calls.append((url, data, headers))
            return _Resp({"stat": "Ok", "access_token": "at1"})

    session = S()
    client = sip.ShoonyaClient(session=session)
    client.authenticate()
    url, data, headers = session.calls[0]
    assert url.endswith("NorenWClientAPI/GenAcsTok")
    assert isinstance(data, str) and data.startswith("jData=")
    assert json.loads(data[len("jData="):])["code"] == "abc"
    assert client._token == "at1"


def test_holdings_parses_noren_shape(monkeypatch):
    monkeypatch.setenv("SHOONYA_USER_ID", "FN1")
    monkeypatch.setenv("SHOONYA_ACCESS_TOKEN", "t")
    rows = [
        {"stat": "Ok", "exch_tsym": [{"exch": "NSE", "token": "1333", "tsym": "HDFCBANK-EQ"},
                                     {"exch": "BSE", "token": "500180", "tsym": "HDFCBANK"}],
         "holdqty": "0", "dpqty": "3", "npoadqty": "0", "btstqty": "0",
         "usedqty": "0", "upldprc": "1650.50"},
        {"stat": "Ok", "exch_tsym": [{"exch": "NSE", "token": "9", "tsym": "IDEA-EQ"}],
         "holdqty": "100", "upldprc": "8"},
    ]

    class S(_Session):
        def post(self, url, data=None, headers=None, timeout=None):
            return _Resp(rows)

    h = sip.ShoonyaClient(session=S()).holdings()
    assert list(h) == ["HDFCBANK"]
    assert h["HDFCBANK"].quantity == 3 and h["HDFCBANK"].avg_cost == 1650.50


def test_execute_empty_plan_does_not_burn_month(tmp_path, monkeypatch):
    monkeypatch.setenv("INDIA_SIP_APPROVED_MONTH", "2027-01")
    monkeypatch.delenv("INDIA_SIP_PE_JSON")  # no P/E -> guardrail skips all
    monkeypatch.setenv("INDIA_SIP_PE_SOURCE", "manual")
    c = FakeClient()
    state = tmp_path / "s.json"
    r = sip.run("execute", "2027-01", c, state)
    assert r["status"] == "nothing-to-execute" and not c.placed
    assert "No P/E data" in r["warning"]
    assert not state.exists() or "2027-01" not in json.loads(state.read_text())["months"]


def test_all_rejected_frees_month(tmp_path, monkeypatch):
    monkeypatch.setenv("INDIA_SIP_APPROVED_MONTH", "2027-01")

    class Rejecting(FakeClient):
        def place_buy(self, order, month):
            self.placed.append(order)
            return {"stat": "Not_Ok", "emsg": "market closed"}

    state = tmp_path / "s.json"
    r = sip.run("execute", "2027-01", Rejecting(), state)
    assert r["status"] == "all-orders-rejected"
    assert "2027-01" not in json.loads(state.read_text())["months"]


def test_crash_mid_execute_still_blocks_rerun(tmp_path, monkeypatch):
    monkeypatch.setenv("INDIA_SIP_APPROVED_MONTH", "2027-01")

    class Crashing(FakeClient):
        def place_buy(self, order, month):
            if self.placed:
                raise ConnectionError("network")
            return super().place_buy(order, month)

    state = tmp_path / "s.json"
    with pytest.raises(ConnectionError):
        sip.run("execute", "2027-01", Crashing(), state)
    saved = json.loads(state.read_text())["months"]["2027-01"]
    assert len(saved["results"]) == 1
    c2 = FakeClient()
    assert sip.run("execute", "2027-01", c2, state)["status"] == "duplicate-month-refused"
    assert not c2.placed


def test_market_open_ist_window():
    from datetime import datetime, timezone
    utc = timezone.utc
    assert REAL_MARKET_OPEN(datetime(2026, 12, 21, 4, 0, tzinfo=utc))       # Mon 09:30 IST
    assert not REAL_MARKET_OPEN(datetime(2026, 12, 21, 3, 30, tzinfo=utc))  # Mon 09:00 IST
    assert not REAL_MARKET_OPEN(datetime(2026, 12, 21, 10, 0, tzinfo=utc)) # Mon 15:30 IST
    assert not REAL_MARKET_OPEN(datetime(2026, 12, 19, 5, 0, tzinfo=utc))  # Saturday


def test_execute_refused_when_market_closed(tmp_path, monkeypatch):
    monkeypatch.setenv("INDIA_SIP_APPROVED_MONTH", "2027-01")
    monkeypatch.setattr(sip, "market_open", lambda now: False)
    c = FakeClient()
    r = sip.run("execute", "2027-01", c, tmp_path / "s.json")
    assert r["status"] == "market-closed-refused" and not c.placed
    assert not (tmp_path / "s.json").exists()


def test_pe_falls_back_to_yahoo(monkeypatch):
    import sys, types
    monkeypatch.delenv("INDIA_SIP_PE_JSON")
    pes = {"INFY.NS": 22.5, "TCS.NS": None}

    class T:
        def __init__(self, t):
            self.info = {"trailingPE": pes.get(t)}

    monkeypatch.setitem(sys.modules, "yfinance", types.SimpleNamespace(Ticker=T))
    assert sip.load_pe_map() == {"INFY": 22.5}
    monkeypatch.setenv("INDIA_SIP_PE_SOURCE", "manual")
    assert sip.load_pe_map() == {}
