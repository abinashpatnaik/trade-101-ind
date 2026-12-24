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
  P/E source: INDIA_SIP_PE_JSON env ({"HDFCBANK": 16.9, ...}), else
  INDIA_SIP_PE_FILE (JSON file), else Yahoo trailing P/E via yfinance
  (INDIA_SIP_PE_SOURCE=manual turns Yahoo off). If the guardrail is on and
  a name's P/E is unavailable, that name is skipped (fail-safe).
  Set INDIA_SIP_PE_GUARDRAIL=off to disable consciously.
- Credentials via env only (SHOONYA_*), never logged.

Shoonya auth, two routes:
1. Auto-login (preferred, approved 2026-12-21): if SHOONYA_PASSWORD and
   SHOONYA_TOTP_SECRET are set, authenticate() drives Shoonya's OAuth
   login page headlessly (Selenium, per Shoonya's own automation guide),
   captures the redirect auth code and exchanges it via GenAcsTok.
   Legacy Noren QuickAuth is tried only if Selenium is unavailable
   (it returned 502 live on 2026-12-21, likely retired).
   Password/TOTP secret live in server .env only, never logged.
2. Manual OAuth fallback: SHOONYA_AUTH_CODE from the browser authorize
   redirect, exchanged via GenAcsTok (SHA256 client_id+secret+code),
   or SHOONYA_ACCESS_TOKEN directly.
SEBI retail-algo rules: orders must come from the registered static IP
(the server's fixed IP) — register it with Shoonya for the API key.

Daily monitor mode is read-only: drawdown/valuation/stale-data alerts,
no orders. News/results monitoring is out of scope for v1.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import struct
import time
import json
import logging
import os
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

log = logging.getLogger("india_sip")

IST = timezone(timedelta(hours=5, minutes=30))
HARD_MONTHLY_CAP = 10_000.0  # Rs; env can lower, never raise

# name -> (Noren tradingsymbol, target weight, entry-zone P/E from screen)
# Core 8-name basket scaled to 75% + 25% Nifty Midcap 150 ETF satellite
# (approved 2026-12-23; index 10Y TRI ~17.7%/yr, P/E 27.8 at entry).
BASKET = {
    "HDFCBANK": ("HDFCBANK-EQ", 0.1125, 16.9),
    "AXISBANK": ("AXISBANK-EQ", 0.075, 14.6),
    "SHRIRAMFIN": ("SHRIRAMFIN-EQ", 0.05625, 16.5),
    "ICICIBANK": ("ICICIBANK-EQ", 0.05625, 19.9),
    "INFY": ("INFY-EQ", 0.15, 14.1),
    "TCS": ("TCS-EQ", 0.1125, 16.8),
    "ITC": ("ITC-EQ", 0.1125, 20.2),
    "HINDUNILVR": ("HINDUNILVR-EQ", 0.075, 45.7),
    "MID150BEES": ("MID150BEES-EQ", 0.25, 27.8),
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


def fetch_pe_yahoo() -> dict:
    """Trailing P/E per basket name from Yahoo (yfinance, SYMBOL.NS).
    Names Yahoo can't price are left out, so the guardrail skips them."""
    try:
        import yfinance as yf
    except ImportError:
        log.warning("yfinance not installed; no automatic P/E")
        return {}
    out = {}
    for sym in BASKET:
        try:
            pe = yf.Ticker(f"{sym}.NS").info.get("trailingPE")
        except Exception as e:  # network/format errors: skip the name
            log.warning("Yahoo P/E failed for %s: %s", sym, e)
            continue
        if isinstance(pe, (int, float)) and pe > 0:
            out[sym] = float(pe)
    return out


def load_pe_map() -> dict:
    """P/E source, in order: INDIA_SIP_PE_JSON, INDIA_SIP_PE_FILE, then
    Yahoo (unless INDIA_SIP_PE_SOURCE=manual). {} if all unavailable."""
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
    if os.environ.get("INDIA_SIP_PE_SOURCE", "yahoo").lower() == "manual":
        return {}
    return fetch_pe_yahoo()


def market_open(now: datetime) -> bool:
    """NSE regular session, Mon-Fri 09:15-15:30 IST. Exchange holidays
    aren't listed: orders on one are rejected and the month is freed."""
    ist = now.astimezone(IST)
    hm = (ist.hour, ist.minute)
    return ist.weekday() < 5 and (9, 15) <= hm < (15, 30)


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


def totp_now(secret_b32: str, at: float | None = None) -> str:
    """RFC 6238 TOTP (SHA1, 30s, 6 digits) from a base32 secret."""
    key = base64.b32decode(secret_b32.replace(" ", "").upper())
    counter = int((time.time() if at is None else at) // 30)
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return f"{code % 1_000_000:06d}"


# ---------------------------------------------------------------- client
class ShoonyaClient:
    """Minimal Noren REST client. Buy-only by construction: the only
    order method asserts B/C/whitelist and there is no sell path."""

    HOST = "https://api.shoonya.com/NorenWClientAPI/"
    TP_HOST = "https://api.shoonya.com/NorenWClientTP/"

    def __init__(self, session=None):
        self.uid = os.environ["SHOONYA_USER_ID"]
        self.actid = os.environ.get("SHOONYA_ACCOUNT_ID", self.uid)
        self._token = os.environ.get("SHOONYA_ACCESS_TOKEN")
        self._jkey = None
        if session is None:
            import requests
            session = requests.Session()
        self._s = session

    def _post(self, endpoint: str, payload: dict) -> dict:
        # Noren wants a raw body "jData=<json>[&jKey=..]", not form-encoding
        # (form-encoded jData was rejected live with HTTP 400, 2026-12-21).
        payload = {"uid": self.uid, **payload}
        headers = {"Content-Type": "text/plain"}
        body = "jData=" + json.dumps(payload)
        host = self.HOST
        if self._jkey:
            host = self.TP_HOST
            body += "&jKey=" + self._jkey
        elif self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        r = self._s.post(host + endpoint, data=body,
                         headers=headers, timeout=30)
        r.raise_for_status()
        return r.json()

    def _oauth_auto_login(self) -> str:
        """Drive Shoonya OAuth login headlessly; return auth code.
        Mirrors Shoonya's published Selenium automation guide."""
        import time as _time
        from urllib.parse import parse_qs, urlparse
        from selenium import webdriver
        from selenium.webdriver.common.by import By
        from selenium.webdriver.support import expected_conditions as EC
        from selenium.webdriver.support.ui import WebDriverWait

        client_id = os.environ["SHOONYA_CLIENT_ID"]
        url = ("https://api.shoonya.com/OAuthlogin/investor-entry-level/"
               f"login?api_key={client_id}&route_to={self.uid}")
        options = webdriver.ChromeOptions()
        for arg in ("--headless=new", "--no-sandbox",
                    "--disable-dev-shm-usage", "--window-size=1920,1080"):
            options.add_argument(arg)
        options.set_capability("goog:loggingPrefs", {"performance": "ALL"})
        driver = webdriver.Chrome(options=options)
        try:
            wait = WebDriverWait(driver, 30)
            driver.get(url)
            wait.until(EC.element_to_be_clickable(
                (By.CSS_SELECTOR, "input[type='password']")))
            _time.sleep(1)
            inputs = [i for i in driver.find_elements(
                By.CSS_SELECTOR,
                "input:not([type='hidden']):not([type='checkbox'])"
                ":not([type='radio'])") if i.is_displayed()]
            if len(inputs) < 3:
                raise RuntimeError(
                    f"OAuth login page: {len(inputs)} visible inputs")
            values = [self.uid, os.environ["SHOONYA_PASSWORD"],
                      totp_now(os.environ["SHOONYA_TOTP_SECRET"])]
            for element, value in zip(inputs, values):
                element.click(); _time.sleep(0.1)
                element.clear(); element.send_keys(value); _time.sleep(0.1)
            wait.until(EC.element_to_be_clickable(
                (By.XPATH, "//button[normalize-space()='LOGIN']"))).click()
            deadline = _time.time() + 60
            while _time.time() < deadline:
                for entry in driver.get_log("performance"):
                    try:
                        msg = json.loads(entry["message"])["message"]
                    except Exception:
                        continue
                    if msg.get("method") != "Network.requestWillBeSent":
                        continue
                    req_url = msg.get("params", {}).get(
                        "request", {}).get("url", "")
                    if "code=" in req_url:
                        code = parse_qs(urlparse(req_url).query).get(
                            "code", [None])[0]
                        if code:
                            return code
                if "code=" in driver.current_url:
                    code = parse_qs(urlparse(
                        driver.current_url).query).get("code", [None])[0]
                    if code:
                        return code
                _time.sleep(0.5)
            raise RuntimeError("OAuth auto-login: no auth code in 60s")
        finally:
            driver.quit()

    def _quick_auth(self) -> None:
        """Noren QuickAuth auto-login with password + generated TOTP."""
        password = os.environ["SHOONYA_PASSWORD"]
        secret = os.environ["SHOONYA_SECRET"]
        payload = {
            "apkversion": "1.0.0",
            "uid": self.uid,
            "pwd": hashlib.sha256(password.encode()).hexdigest(),
            "factor2": totp_now(os.environ["SHOONYA_TOTP_SECRET"]),
            "vc": os.environ.get("SHOONYA_VENDOR_CODE")
                  or os.environ["SHOONYA_CLIENT_ID"],
            "appkey": hashlib.sha256(
                f"{self.uid}|{secret}".encode()).hexdigest(),
            "imei": os.environ.get("SHOONYA_IMEI", "abc1234"),
            "source": "API",
        }
        r = self._s.post(self.TP_HOST + "QuickAuth",
                         data="jData=" + json.dumps(payload),
                         headers={"Content-Type": "text/plain"}, timeout=30)
        r.raise_for_status()
        resp = r.json()
        self._jkey = resp.get("susertoken")
        if not self._jkey:
            raise RuntimeError(
                f"QuickAuth failed: {resp.get('emsg', 'no susertoken')}")
        log.info("Shoonya QuickAuth login ok for %s", self.uid)

    def authenticate(self) -> None:
        """Auto-login via QuickAuth when password+TOTP are configured;
        otherwise exchange SHOONYA_AUTH_CODE (manual OAuth fallback)."""
        if self._token or self._jkey:
            return
        if os.environ.get("SHOONYA_PASSWORD") and \
                os.environ.get("SHOONYA_TOTP_SECRET"):
            try:
                code = self._oauth_auto_login()
            except ImportError:
                self._quick_auth()
                return
            os.environ["SHOONYA_AUTH_CODE"] = code
            # fall through to GenAcsTok exchange below
        code = os.environ["SHOONYA_AUTH_CODE"]
        client_id = os.environ["SHOONYA_CLIENT_ID"]
        secret = os.environ["SHOONYA_SECRET"]
        checksum = hashlib.sha256((client_id + secret + code).encode()).hexdigest()
        resp = self._post("GenAcsTok", {"code": code, "checksum": checksum})
        self._token = resp.get("susertoken") or resp.get("access_token")
        if not self._token:
            raise RuntimeError(f"GenAcsTok returned no token: {resp.get('emsg', resp)}")

    def holdings(self) -> dict:
        resp = self._post("Holdings",
                          {"actid": self.actid, "prd": "C"})
        out = {}
        rows = resp if isinstance(resp, list) else resp.get("holdings", [])
        def n(row, key):
            return int(float(row.get(key) or 0))

        for row in rows:
            # Noren nests the symbol: exch_tsym=[{"exch","token","tsym"}, ...]
            tsyms = [e.get("tsym", "") for e in row.get("exch_tsym") or []
                     if e.get("exch") == "NSE"]
            sym = tsyms[0].replace("-EQ", "") if tsyms else ""
            if sym not in WHITELIST:
                continue  # ignore anything outside the basket
            # Noren's documented valuation quantity.
            qty = (n(row, "btstqty") + n(row, "holdqty") + n(row, "brkcolqty")
                   + n(row, "unplgdqty") + n(row, "benqty")
                   + max(n(row, "npoadqty"), n(row, "dpqty")) - n(row, "usedqty"))
            if qty <= 0:
                continue
            # Holdings carry no LTP; prices() supplies it.
            out[sym] = Holding(sym, qty, float(row.get("upldprc") or 0), 0.0)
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
        # Shoonya API rejects market orders (ALGO_CHK, live 2026-12-24):
        # marketable limit 0.5% above plan LTP, rounded up to 5p tick.
        import math
        limit = math.ceil(order.price * 1.005 / 0.10) * 0.10  # TCS tick is 0.10
        return self._post("PlaceOrder", {
            "actid": self.actid, "exch": "NSE", "tsym": order.tradingsymbol,
            "qty": str(order.quantity), "prc": f"{limit:.2f}", "prd": "C",
            "trantype": "B", "prctyp": "LMT", "ret": "DAY",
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
    if not pe_map and env_bool("INDIA_SIP_PE_GUARDRAIL", default=True):
        report["warning"] = ("No P/E data: the valuation guardrail skipped "
                             "every name. Set INDIA_SIP_PE_JSON or check "
                             "Yahoo access.")

    approved = (os.environ.get("INDIA_SIP_APPROVED_MONTH") == month
                or env_bool("INDIA_SIP_AUTO"))
    if mode != "execute" or not approved:
        report["status"] = "planned-not-approved"
        return report

    if not market_open(now):
        report["status"] = "market-closed-refused"
        return report

    state = load_state(state_path)
    if month in state["months"]:
        return {"status": "duplicate-month-refused", "month": month,
                "previous": state["months"][month]}
    if plan.total > HARD_MONTHLY_CAP:
        return {"status": "cap-exceeded-refused", "month": month}
    if not plan.orders:
        # Don't burn the month on an empty plan (e.g. no P/E source set).
        report["status"] = "nothing-to-execute"
        return report

    # Record the month BEFORE placing, and after each order, so a crash
    # mid-loop can't lead to a re-run that buys the same names twice.
    results = []
    state["months"][month] = {"executed_at": now.isoformat(),
                              "total": round(plan.total, 2), "results": results}
    save_state(state_path, state)
    for order in plan.orders:  # buys only; place_buy asserts whitelist
        resp = client.place_buy(order, month)
        results.append({"symbol": order.symbol, "qty": order.quantity,
                        "orderno": resp.get("norenordno"),
                        "stat": resp.get("stat"),
                        "emsg": resp.get("emsg")})
        save_state(state_path, state)
    ok = [r for r in results if r["stat"] == "Ok"]
    if not ok:
        # Every order rejected (e.g. market closed): nothing bought, so
        # free the month for a retry.
        del state["months"][month]
        save_state(state_path, state)
        report.update(status="all-orders-rejected", results=results)
        return report
    status = "executed" if len(ok) == len(results) else "executed-with-rejections"
    report.update(status=status, results=results)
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
