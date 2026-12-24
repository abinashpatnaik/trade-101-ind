"""India IPO listing-day sell (Shoonya NRO) — approved design 2026-12-24.

Deliberately separate from india_sip.py: the SIP accumulator keeps its
no-sell invariant and 9-symbol whitelist untouched. This module is the
only sell path, and it is narrow by construction:

- Sells ONLY symbols explicitly recorded in data/india_ipo_state.json
  as allotted IPO entries {symbol, qty, listing_date, status}.
- Hard blocklist: the 9 SIP basket symbols can never be sold here,
  even if mistakenly recorded as an IPO entry.
- Quantity capped at min(recorded allotted qty, actual holdings qty).
- Marketable limit sell at LTP - 0.5%, rounded DOWN to 0.10 tick
  (Shoonya API bans market orders: ALGO_CHK, live 2026-12-24),
  prd=C, ret=DAY, remarks india-ipo-sell-SYMBOL.
- plan mode (default) reports only. execute requires
  INDIA_IPO_SELL_APPROVED=SYMBOL:YYYY-MM-DD matching the entry's
  symbol and listing date. Kill switch: INDIA_IPO_KILL=true.
- Idempotent: status moves allotted -> sell-placed -> sold (orderno
  recorded before verification); any non-"allotted" status refuses.
- Fill verified via OrderBook (status COMPLETE); accepted != filled.
  A placed-but-unconfirmed order is never re-placed automatically.

Pipeline (see docs/india-ipo.md): watch flags >30x mainboard IPOs,
user approves the UPI/ASBA mandate himself (no broker API can),
allotment is recorded in the state file, listing-day execute sells.
Credentials via env only (SHOONYA_*), never logged.
"""
from __future__ import annotations

import json
import logging
import math
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import india_sip as sip

log = logging.getLogger("india_ipo_sell")

BLOCKLIST = sip.WHITELIST  # 9 SIP basket symbols: never sold here
TICK = 0.10
DISCOUNT = 0.005  # marketable limit 0.5% below LTP


def sell_limit(ltp: float) -> float:
    """LTP - 0.5%, rounded DOWN to the 0.10 tick (valid for 0.05 names)."""
    if ltp <= 0:
        raise ValueError("no usable LTP")
    return round(math.floor(ltp * (1 - DISCOUNT) / TICK) * TICK, 2)


def load_state(path: Path) -> dict:
    if path.exists():
        try:
            state = json.loads(path.read_text())
            if isinstance(state.get("entries"), list):
                return state
        except (ValueError, OSError):
            log.warning("IPO state unreadable; refusing to guess")
    return {"entries": []}


def save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2))
    tmp.replace(path)


def validate_entry(entry: dict) -> str | None:
    """Return a refusal reason, or None if the entry is sellable."""
    sym = str(entry.get("symbol", "")).upper()
    if not sym:
        return "entry has no symbol"
    if sym in BLOCKLIST:
        return f"{sym} is a SIP basket name (hard blocklist)"
    if int(entry.get("qty") or 0) <= 0:
        return f"{sym}: recorded qty not positive"
    if entry.get("status") != "allotted":
        return f"{sym}: status is {entry.get('status')!r}, not 'allotted'"
    return None


class IpoShoonyaClient(sip.ShoonyaClient):
    """Shoonya client + the one narrow sell path. Inherits OAuth
    auto-login; india_sip.ShoonyaClient itself stays buy-only."""

    def holdings_all(self) -> dict:
        """symbol -> qty for ALL holdings (SIP holdings() filters to
        the basket; IPO names are by definition outside it)."""
        resp = self._post("Holdings", {"actid": self.actid, "prd": "C"})
        rows = resp if isinstance(resp, list) else resp.get("holdings", [])

        def n(row, key):
            return int(float(row.get(key) or 0))

        out = {}
        for row in rows:
            tsyms = [e.get("tsym", "") for e in row.get("exch_tsym") or []
                     if e.get("exch") == "NSE"]
            sym = tsyms[0].replace("-EQ", "") if tsyms else ""
            if not sym:
                continue
            qty = (n(row, "btstqty") + n(row, "holdqty") + n(row, "brkcolqty")
                   + n(row, "unplgdqty") + n(row, "benqty")
                   + max(n(row, "npoadqty"), n(row, "dpqty"))
                   - n(row, "usedqty"))
            if qty > 0:
                out[sym] = qty
        return out

    def price(self, symbol: str) -> float | None:
        for tsym in (f"{symbol}-EQ", symbol):
            found = self._post("SearchScrip",
                               {"exch": "NSE", "stext": tsym})
            token = next((v["token"] for v in found.get("values") or []
                          if v.get("tsym") == tsym), None)
            if token:
                q = self._post("GetQuotes", {"exch": "NSE", "token": token})
                if q.get("lp"):
                    return float(q["lp"])
        return None

    def place_sell(self, symbol: str, qty: int, ltp: float) -> dict:
        assert symbol not in BLOCKLIST, f"SIP basket symbol {symbol}"
        assert qty > 0
        return self._post("PlaceOrder", {
            "actid": self.actid, "exch": "NSE", "tsym": f"{symbol}-EQ",
            "qty": str(qty), "prc": f"{sell_limit(ltp):.2f}", "prd": "C",
            "trantype": "S", "prctyp": "LMT", "ret": "DAY",
            "remarks": f"india-ipo-sell-{symbol}",
        })

    def order_status(self, orderno: str) -> dict | None:
        resp = self._post("OrderBook", {"actid": self.actid})
        rows = resp if isinstance(resp, list) else resp.get("orders", [])
        for row in rows:
            if str(row.get("norenordno")) == str(orderno):
                return {"status": row.get("status"),
                        "fillshares": row.get("fillshares"),
                        "avgprc": row.get("avgprc"),
                        "rejreason": row.get("rejreason")}
        return None


def run(mode: str, client, state_path: Path,
        now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    if sip.env_bool("INDIA_IPO_KILL"):
        return {"status": "killed"}
    state = load_state(state_path)
    entries = state["entries"]
    if not entries:
        return {"status": "no-entries", "entries": []}

    holdings = client.holdings_all()
    report_entries = []
    for entry in entries:
        sym = str(entry.get("symbol", "")).upper()
        refusal = validate_entry(entry)
        held = holdings.get(sym, 0)
        sell_qty = 0 if refusal else min(int(entry["qty"]), held)
        report_entries.append({
            "symbol": sym, "recorded_qty": entry.get("qty"),
            "held_qty": held, "sell_qty": sell_qty,
            "listing_date": entry.get("listing_date"),
            "entry_status": entry.get("status"),
            "refusal": refusal or (None if sell_qty else
                                   "no shares in holdings yet"),
        })
    report = {"status": "planned", "entries": report_entries}

    if mode != "execute":
        report["status"] = "planned-not-approved"
        return report

    approved = os.environ.get("INDIA_IPO_SELL_APPROVED", "")
    match = [e for e in entries
             if f"{str(e.get('symbol', '')).upper()}:{e.get('listing_date')}"
             == approved]
    if len(match) != 1:
        report["status"] = "approval-mismatch-refused"
        report["approved"] = approved or None
        return report
    entry = match[0]
    sym = str(entry["symbol"]).upper()
    refusal = validate_entry(entry)
    if refusal:
        return {"status": "refused", "reason": refusal, "symbol": sym}
    if not sip.market_open(now):
        return {"status": "market-closed-refused", "symbol": sym}

    qty = min(int(entry["qty"]), holdings.get(sym, 0))
    if qty <= 0:
        return {"status": "nothing-held-refused", "symbol": sym,
                "recorded_qty": entry["qty"],
                "held_qty": holdings.get(sym, 0)}
    ltp = client.price(sym)
    if not ltp:
        return {"status": "no-price-refused", "symbol": sym}

    # Record intent BEFORE placing so a crash can't double-sell.
    entry["status"] = "sell-placed"
    entry["sell_attempted_at"] = now.isoformat()
    entry["sell_qty"] = qty
    entry["limit"] = sell_limit(ltp)
    save_state(state_path, state)

    resp = client.place_sell(sym, qty, ltp)
    entry["orderno"] = resp.get("norenordno")
    entry["emsg"] = resp.get("emsg")
    save_state(state_path, state)
    if resp.get("stat") != "Ok" or not entry["orderno"]:
        # Rejected outright: nothing sold, free the entry for retry.
        entry["status"] = "allotted"
        save_state(state_path, state)
        return {"status": "order-rejected", "symbol": sym, "qty": qty,
                "emsg": resp.get("emsg")}

    fill = client.order_status(entry["orderno"])
    if fill and fill.get("status") == "COMPLETE":
        entry["status"] = "sold"
        entry["fill"] = fill
        save_state(state_path, state)
        return {"status": "sold", "symbol": sym, "qty": qty,
                "orderno": entry["orderno"], "fill": fill}
    # Accepted but unconfirmed: keep sell-placed, never auto-retry.
    entry["fill"] = fill
    save_state(state_path, state)
    return {"status": "sell-placed-unconfirmed", "symbol": sym,
            "qty": qty, "orderno": entry["orderno"], "fill": fill}


def main(argv=None) -> int:
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    argv = argv or sys.argv[1:]
    mode = argv[0] if argv else "plan"
    if mode not in ("plan", "execute"):
        print(__doc__)
        return 2
    state_path = Path(os.environ.get("INDIA_IPO_STATE",
                                     "data/india_ipo_state.json"))
    client = IpoShoonyaClient()
    client.authenticate()
    print(json.dumps(run(mode, client, state_path), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
