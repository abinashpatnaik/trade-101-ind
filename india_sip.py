"""India monthly SIP accumulator (Shoonya NRO, delivery buys only).

Standalone service, deliberately separate from the trading bots:
- Buys only (CNC/delivery), NEVER sells. There is no sell code path.
- Fixed 8-name whitelist with target weights; monthly rotation buys the
  most-underweight names in whole shares within a hard Rs10,000 cap.
- Approval-first: default run only generates the order list/report.
  Orders are placed only if INDIA_SIP_APPROVED_MONTH matches the run
  month, or INDIA_SIP_AUTO=true (separate opt-in, default off).
- Kill switch: INDIA_SIP_KILL=true blocks everything.
- Idempotency: one executed run per calendar month (state file).
- Valuation guardrail: a name is skipped that month if its P/E exceeds
  INDIA_SIP_PE_CEILING_MULT (default 1.5x) its entry-zone P/E.
  P/E source is explicit: INDIA_SIP_PE_JSON env ({"HDFCBANK": 16.9, ...})
  or INDIA_SIP_PE_FILE (JSON file). If the guardrail is on (default) and
  a name's P/E is unavailable, that name is skipped (fail-safe).
  Set INDIA_SIP_PE_GUARDRAIL=off to disable consciously.
- Credentials via env only (SHOONYA_*), never logged.

Shoonya auth (per public Noren API docs, Dec 2026): OAuth only, no
TOTP auto-login. Each run day Abinash opens the authorize URL, logs in
(2FA in browser), captures the auth code from the redirect, and either
sets SHOONYA_AUTH_CODE (exchanged via GenAcsTok with SHA256 checksum of
client_id+secret+auth_code) or sets SHOONYA_ACCESS_TOKEN directly.
SEBI retail-algo rules: orders must come from the registered static IP
(the server's fixed IP) — register it with Shoonya for the API key.

Daily monitor mode is read-only: drawdown/valuation/stale-data alerts,
no orders. News/results monitoring is out of scope for v1.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

log = logging.getLogger("india_sip")

HARD_MONTHLY_CAP = 10_000.0  # Rs; env can lower, never raise

# name -> (Noren tradingsymbol, target weight, entry-zone P/E from screen)
BASKET = {
    "HDFCBANK": ("HDFCBANK-EQ", 0.15, 16.9),
    "AXISBANK": ("AXISBANK-EQ", 0.10, 14.6),
    "SHRIRAMFIN": ("SHRIRAMFIN-EQ", 0.075, 16.5),
    "ICICIBANK": ("ICICIBANK-EQ", 0.075, 19.9),
    "INFY": ("INFY-EQ", 0.20, 14.1),
    "TCS": ("TCS-EQ", 0.15, 16.8),
    "ITC": ("ITC-EQ", 0.15, 20.2),
    "HINDUNILVR": ("HINDUNILVR-EQ", 0.10, 45.7),
}
WHITELIST = frozenset(BASKET)
assert abs(sum(w for _, w, _ in BASKET.values()) - 1.0) < 1e-9


@dataclass
class Holding:
    symbol: str
    quantity: int
    avg_cost: float
    ltp: float


@dataclass
class PlannedOrder:
    symbol: str
    tradingsymbol: str
    quantity: int
    price: float

    @property
    def value(self) -> float:
        return self.quantity * self.price


@dataclass
class Plan:
    month: str
    orders: list = field(default_factory=list)
    skipped: dict = field(default_factory=dict)  # symbol -> reason
    budget: float = 0.0
    residual_cash: float = 0.0

    @property
    def total(self) -> float:
        return sum(o.value for o in self.orders)


def env_bool(name: str, default: bool = False) -> bool:
    v = os.environ.get(name)
    if v is None:
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


def monthly_budget() -> float:
    raw = float(os.environ.get("INDIA_SIP_MONTHLY_RS", HARD_MONTHLY_CAP))
    return max(0.0, min(raw, HARD_MONTHLY_CAP))


def load_pe_map() -> dict:
    """Explicit P/E source: env JSON or JSON file. {} if unavailable."""
    raw = os.environ.get("INDIA_SIP_PE_JSON")
    if raw:
        try:
            return {k.upper(): float(v) for k, v in json.loads(raw).items()}
        except (ValueError, AttributeError):
            log.warning("INDIA_SIP_PE_JSON unparseable; treating P/E as unavailable")
            return {}
    path = os.environ.get("INDIA_SIP_PE_FILE")
    if path and Path(path).exists():
        try:
            data = json.loads(Path(path).read_text())
            return {k.upper(): float(v) for k, v in data.items()}
        except (ValueError, AttributeError, OSError):
            log.warning("P/E file unparseable; treating P/E as unavailable")
    return {}


def guardrail_skips(pe_map: dict) -> dict:
    """symbol -> reason for names the valuation guardrail excludes."""
    if not env_bool("INDIA_SIP_PE_GUARDRAIL", default=True):
        return {}
    mult = float(os.environ.get("INDIA_SIP_PE_CEILING_MULT", "1.5"))
    skips = {}
    for sym, (_, _, entry_pe) in BASKET.items():
        pe = pe_map.get(sym)
        if pe is None:
            skips[sym] = "P/E unavailable (guardrail fail-safe)"
        elif pe > entry_pe * mult:
            skips[sym] = f"P/E {pe:.1f} > ceiling {entry_pe * mult:.1f} ({mult}x entry {entry_pe})"
    return skips


def build_plan(month: str, holdings: dict, prices: dict, cash: float,
               pe_map: dict, budget: float | None = None) -> Plan:
    """Greedy rotation: repeatedly buy 1 share of the most-underweight
    (largest target-value deficit) eligible name that fits the budget."""
    budget = monthly_budget() if budget is None else min(budget, HARD_MONTHLY_CAP)
    budget = min(budget, max(0.0, cash))
    plan = Plan(month=month, budget=budget)
    plan.skipped = guardrail_skips(pe_map)

    values = {}
    for sym in BASKET:
        h = holdings.get(sym)
        price = prices.get(sym) or (h.ltp if h else None)
        if not price or price <= 0:
            plan.skipped.setdefault(sym, "no usable price")
            price = 0.0
        values[sym] = (h.quantity * price) if h else 0.0
    total_after = sum(values.values()) + budget

    bought = {sym: 0 for sym in BASKET}
    spent = 0.0
    while True:
        best, best_deficit = None, 0.0
        for sym, (_, weight, _) in BASKET.items():
            if sym in plan.skipped:
                continue
            price = prices.get(sym) or (holdings[sym].ltp if sym in holdings else 0)
            if not price or spent + price > budget:
                continue
            deficit = weight * total_after - (values[sym] + bought[sym] * price)
            if deficit > best_deficit:
                best, best_deficit = sym, deficit
        if best is None:
            break
        price = prices.get(best) or holdings[best].ltp
        bought[best] += 1
        spent += price

    for sym, qty in bought.items():
        if qty:
            price = prices.get(sym) or holdings[sym].ltp
            plan.orders.append(PlannedOrder(sym, BASKET[sym][0], qty, price))
    plan.orders.sort(key=lambda o: -o.value)
    plan.residual_cash = budget - plan.total
    assert plan.total <= HARD_MONTHLY_CAP + 1e-9
    assert all(o.symbol in WHITELIST and o.quantity > 0 for o in plan.orders)
    return plan


# ---------------------------------------------------------------- state
def load_state(path: Path) -> dict:
    if path.exists():
        try:
            return json.loads(path.read_text())
        except (ValueError, OSError):
            log.warning("state file unreadable; starting fresh (check manually!)")
    return {"months": {}}


def save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2))
    tmp.replace(path)


# ---------------------------------------------------------------- client
class ShoonyaClient:
    """Minimal Noren REST client. Buy-only by construction: the only
    order method asserts B/C/whitelist and there is no sell path."""

    HOST = "https://api.shoonya.com/NorenWClientAPI/"

    def __init__(self, session=None):
        self.uid = os.environ["SHOONYA_USER_ID"]
        self.actid = os.environ.get("SHOONYA_ACCOUNT_ID", self.uid)
        self._token = os.environ.get("SHOONYA_ACCESS_TOKEN")
        if session is None:
            import requests
            session = requests.Session()
        self._s = session

    def _post(self, endpoint: str, payload: dict) -> dict:
        payload = {"uid": self.uid, **payload}
        headers = {}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        r = self._s.post(self.HOST + endpoint,
                         data={"jData": json.dumps(payload)},
                         headers=headers, timeout=30)
        r.raise_for_status()
        return r.json()

    def authenticate(self) -> None:
        """Exchange SHOONYA_AUTH_CODE for a token if no token supplied.
        The browser OAuth+2FA step itself is manual (see module docstring)."""
        if self._token:
            return
        code = os.environ["SHOONYA_AUTH_CODE"]
        client_id = os.environ["SHOONYA_CLIENT_ID"]
        secret = os.environ["SHOONYA_SECRET"]
        checksum = hashlib.sha256((client_id + secret + code).encode()).hexdigest()
        resp = self._post("GenAcsTok", {"code": code, "checksum": checksum})
        self._token = resp.get("susertoken") or resp.get("access_token")
        if not self._token:
            raise RuntimeError(f"GenAcsTok returned no token: {resp.get('emsg', resp)}")

    def holdings(self) -> dict:
        resp = self._post("Holdings", {"actid": self.actid})
        out = {}
        rows = resp if isinstance(resp, list) else resp.get("holdings", [])
        for row in rows:
            tsym = row.get("tsym", "")
            sym = tsym.replace("-EQ", "")
            if sym not in WHITELIST:
                continue  # ignore anything outside the basket
            qty = int(float(row.get("npoadqty") or row.get("holdqty") or 0))
            if qty <= 0:
                continue
            out[sym] = Holding(sym, qty,
                               float(row.get("upldprc") or 0),
                               float(row.get("lp") or 0))
        return out

    def cash(self) -> float:
        resp = self._post("Limits", {"actid": self.actid})
        return float(resp.get("cash") or resp.get("payin") or 0)

    def prices(self) -> dict:
        """LTP per basket name via SearchScrip + GetQuotes."""
        out = {}
        for sym, (tsym, _, _) in BASKET.items():
            found = self._post("SearchScrip", {"exch": "NSE", "stext": tsym})
            values = found.get("values") or []
            token = next((v["token"] for v in values if v.get("tsym") == tsym), None)
            if not token:
                log.warning("SearchScrip found no token for %s", tsym)
                continue
            q = self._post("GetQuotes", {"exch": "NSE", "token": token})
            if q.get("lp"):
                out[sym] = float(q["lp"])
        return out

    def place_buy(self, order: PlannedOrder, month: str) -> dict:
        assert order.symbol in WHITELIST, f"non-whitelist symbol {order.symbol}"
        assert order.quantity > 0
        return self._post("PlaceOrder", {
            "actid": self.actid, "exch": "NSE", "tsym": order.tradingsymbol,
            "qty": str(order.quantity), "prc": "0", "prd": "C",  # CNC delivery
            "trantype": "B", "prctyp": "MKT", "ret": "DAY",
            "remarks": f"india-sip-{month}-{order.symbol}",
        })


# ---------------------------------------------------------------- monitor
def monitor_alerts(holdings: dict, prices: dict, pe_map: dict,
                   quote_age_minutes: float | None = None) -> list:
    alerts = []
    for sym, h in holdings.items():
        price = prices.get(sym) or h.ltp
        if h.avg_cost > 0 and price > 0:
            dd = (price / h.avg_cost - 1) * 100
            if dd <= -25:
                alerts.append(f"{sym}: {dd:.1f}% below avg cost {h.avg_cost:.2f} "
                              f"(LTP {price:.2f}) — thesis check, no auto action")
        pe = pe_map.get(sym)
        if pe is not None and pe <= BASKET[sym][2]:
            alerts.append(f"{sym}: P/E {pe:.1f} at/below entry zone "
                          f"{BASKET[sym][2]} — rotation will lean in")
    if quote_age_minutes is not None and quote_age_minutes > 30:
        alerts.append(f"quotes stale: {quote_age_minutes:.0f} min old")
    return alerts


# ---------------------------------------------------------------- runner
def run(mode: str, month: str, client, state_path: Path,
        now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    if env_bool("INDIA_SIP_KILL"):
        return {"status": "killed", "month": month}
    holdings, prices, cash = client.holdings(), client.prices(), client.cash()
    pe_map = load_pe_map()

    if mode == "monitor":
        return {"status": "monitor", "month": month,
                "alerts": monitor_alerts(holdings, prices, pe_map)}

    plan = build_plan(month, holdings, prices, cash, pe_map)
    report = {"status": "planned", "month": month, "budget": plan.budget,
              "total": round(plan.total, 2),
              "residual_cash": round(plan.residual_cash, 2),
              "orders": [vars(o) | {"value": round(o.value, 2)} for o in plan.orders],
              "skipped": plan.skipped}

    approved = (os.environ.get("INDIA_SIP_APPROVED_MONTH") == month
                or env_bool("INDIA_SIP_AUTO"))
    if mode != "execute" or not approved:
        report["status"] = "planned-not-approved"
        return report

    state = load_state(state_path)
    if month in state["months"]:
        return {"status": "duplicate-month-refused", "month": month,
                "previous": state["months"][month]}
    if plan.total > HARD_MONTHLY_CAP:
        return {"status": "cap-exceeded-refused", "month": month}

    results = []
    for order in plan.orders:  # buys only; place_buy asserts whitelist
        resp = client.place_buy(order, month)
        results.append({"symbol": order.symbol, "qty": order.quantity,
                        "orderno": resp.get("norenordno"),
                        "stat": resp.get("stat")})
    state["months"][month] = {"executed_at": now.isoformat(),
                              "total": round(plan.total, 2), "results": results}
    save_state(state_path, state)
    report.update(status="executed", results=results)
    return report


def main(argv=None) -> int:
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    argv = argv or sys.argv[1:]
    mode = argv[0] if argv else "plan"
    if mode not in ("plan", "execute", "monitor"):
        print(__doc__)
        return 2
    month = os.environ.get("INDIA_SIP_MONTH") or datetime.now().strftime("%Y-%m")
    state_path = Path(os.environ.get("INDIA_SIP_STATE",
                                     "data/india_sip_state.json"))
    client = ShoonyaClient()
    client.authenticate()
    print(json.dumps(run(mode, month, client, state_path), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
