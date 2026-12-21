# India monthly SIP accumulator

Standalone from the trading bots. Shoonya (Finvasia) NRO account,
delivery (CNC) buys only, **never sells**, Rs10,000/month hard cap.

Basket (target weights): Infosys 20%, HDFC Bank 15%, TCS 15%, ITC 15%,
Axis Bank 10%, HUL 10%, Shriram Finance 7.5%, ICICI Bank 7.5%.
Each month buys the most-underweight names in whole shares. Leftover
cash stays in the account but is NOT added to next month's budget (the
Rs10,000 cap applies to each run). Rebalance by contribution only.

## Safety invariants
- Whitelist of exactly 8 symbols; `place_buy` asserts membership.
  There is no sell code path in the module.
- Hard cap Rs10,000/month in code; env can lower, never raise.
  Budget also capped by available cash.
- Default mode `plan`: generates order list + report, places nothing.
  `execute` additionally requires `INDIA_SIP_APPROVED_MONTH=YYYY-MM`
  matching the run month, or `INDIA_SIP_AUTO=true` (default off).
- Kill switch `INDIA_SIP_KILL=true` blocks all modes.
- Idempotency: executed months recorded in `data/india_sip_state.json`;
  a second execute for the same month is refused.
- Valuation guardrail: skip a name that month if P/E > 1.5x its
  entry-zone P/E (configurable). P/E source, in order:
  `INDIA_SIP_PE_JSON`, `INDIA_SIP_PE_FILE`, then Yahoo trailing P/E
  (yfinance, `SYMBOL.NS`; `INDIA_SIP_PE_SOURCE=manual` turns Yahoo off).
  A name with no P/E is skipped (fail-safe); if none have one, the
  report carries a `warning`. Yahoo's P/E may be consolidated while the
  entry-zone numbers came from a screen, so check the first few months.
  `INDIA_SIP_PE_GUARDRAIL=off` disables consciously.
- `execute` refuses outside NSE hours (Mon-Fri 09:15-15:30 IST). Exchange
  holidays aren't listed: orders on one are rejected, and a run where
  every order is rejected frees the month for a retry.
- Compose service is profile-gated (`india-sip`) in
  `docker-compose.india-sip.yml`; normal deploy does not start it.

## What Abinash does each run
1. Fund Shoonya from the NRO account (>= monthly amount).
2. Auth: auto-login when `SHOONYA_PASSWORD` + `SHOONYA_TOTP_SECRET`
   are set in server `.env` (Noren QuickAuth, TOTP generated locally,
   vendor code defaults to client id). Fallback: browser OAuth —
   open `https://api.shoonya.com/OAuthlogin/authorize/oauth?client_id=<id>`,
   log in with 2FA, copy the auth code from the redirect, set
   `SHOONYA_AUTH_CODE` (or `SHOONYA_ACCESS_TOKEN` directly).
   Credentials live in server `.env` only, never in chat or git.
3. Ensure the server's static IP is registered with Shoonya for the
   API key (SEBI retail-algo rule: orders only from registered IP).
4. Run `plan`, review the list, then set
   `INDIA_SIP_APPROVED_MONTH=YYYY-MM` and run `execute`.
5. Optional: override Yahoo with your own `INDIA_SIP_PE_JSON`.
   Annually: thesis review (sell decisions stay manual, in the app).

## Schedule (host crontab, not installed by deploy)
Nothing in the repo schedules this bot. To run `monitor` every weekday
morning and `plan` on the 1st, add to the host's crontab (times in UTC;
04:15 UTC = 09:45 IST):

    15 4 * * 1-5 cd /root/trading-agent && docker compose -f docker-compose.yml -f docker-compose.india-sip.yml --profile india-sip run --rm india-sip python -m india_sip monitor >> logs/india_sip.log 2>&1
    15 4 1 * *   cd /root/trading-agent && docker compose -f docker-compose.yml -f docker-compose.india-sip.yml --profile india-sip run --rm india-sip python -m india_sip plan >> logs/india_sip.log 2>&1

Output goes only to that log; nothing is emailed. `execute` stays manual.

## Monitor mode (read-only)
`python -m india_sip monitor` — alerts on >25% drawdown from average
cost, P/E back in entry zone, stale quotes. No orders.
News/results monitoring is out of scope for v1.

## Rollback
Profile off (default) = service never runs. `INDIA_SIP_KILL=true`
stops everything. Removing the override file removes the service;
holdings are unaffected (delivery shares in demat).

## Risks / unverified
- Live Shoonya API behaviour unverified (no live calls made in dev;
  Noren field names from public docs: PlaceOrder/Holdings/Limits/
  SearchScrip/GetQuotes/GenAcsTok, product `C`, `trantype B`).
  First live run must be `plan`, then a single approved month watched
  closely; confirm fills in the Shoonya app.
- Market orders at monthly size: slippage small but nonzero.
- Concentration: 8 names / 3 sectors is not index diversification.
- NRO tax/TDS and repatriation rules apply as usual.
