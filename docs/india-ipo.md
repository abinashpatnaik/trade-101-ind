# India IPO listing-day sell

Approved design 2026-12-24. Selective mainboard IPO applications
(>30x subscription filter; EV research: ~Rs115/application after tax
in a good regime, ~half in a weak one) with an automated listing-day
sell. This is a small positive-carry lottery, not a profit engine.

## Pipeline

1. **Watch** — scheduled check flags mainboard IPOs (never SME)
   closing soon with total subscription tracking >30x: name, close
   date, lot size/amount, subscription multiple.
2. **Apply** — 1 lot (~Rs15k) at cut-off price. No broker API can
   complete an IPO bid: the UPI/ASBA mandate must be approved by the
   account holder with his PIN (Shoonya app HUB > IPO if the NRI
   investor type works there, else HDFC ASBA from the NRO account).
   Never apply for more than 1 lot — oversubscribed retail allotment
   caps at 1 lot by lottery, so a bigger bid only blocks more cash.
3. **Record allotment** — if allotted, add to
   `data/india_ipo_state.json`:
   `{"entries": [{"symbol": "NEWCO", "qty": 10,
   "listing_date": "2027-01-15", "status": "allotted"}]}`
4. **Listing-day sell** — `python -m india_ipo_sell plan` reports;
   execute only with explicit approval for that entry:

   ```
   INDIA_IPO_SELL_APPROVED=NEWCO:2027-01-15 \
     docker compose -f docker-compose.yml \
       -f docker-compose.india-sip.yml --profile india-sip \
       run --rm -e INDIA_IPO_SELL_APPROVED india-sip \
       python -m india_ipo_sell execute
   ```

## Safety invariants (test-enforced)

- Separate module: `india_sip.py` keeps its no-sell path and
  9-symbol whitelist untouched.
- Sells only symbols recorded as allotted IPO entries; the 9 SIP
  basket names are a hard blocklist even if recorded by mistake.
- Qty = min(recorded allotted qty, actual holdings qty).
- Marketable limit LTP - 0.5% rounded down to 0.10 tick (Shoonya API
  rejects market orders, ALGO_CHK), prd=C, ret=DAY,
  remarks `india-ipo-sell-SYMBOL`. `emsg` captured on rejection.
- Approval gate `INDIA_IPO_SELL_APPROVED=SYMBOL:YYYY-MM-DD` must
  match the entry exactly; kill switch `INDIA_IPO_KILL=true`.
- Idempotent: intent recorded before placing, orderno after; fill
  verified via OrderBook COMPLETE. Accepted-but-unconfirmed orders
  are never auto-retried — check manually before any re-run.
  A rejected order frees the entry back to `allotted`.

## Risks

- Allotment adverse selection: hot IPOs list high but allot rarely;
  cold IPOs allot fully and list flat/down. ~30-35% list below issue.
- Listing-day price can gap through the -0.5% limit in illiquid
  names; the DAY limit may not fill. Unfilled = manual decision,
  no automatic re-price.
- Short-term capital gains tax (~20% + surcharge/cess) applies;
  NRO proceeds stay non-repatriable. Keep contract notes for filing.
- State file is the source of truth: a wrong symbol/qty recorded
  there is what gets sold (blocklist and holdings cap are the only
  guards). Verify the entry against the allotment advice first.
