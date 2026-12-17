"""
alpaca_connector.py
===================
Alpaca REST API connector for US Equities.

Handles authentication, order execution, position querying, and account summary
using the official alpaca-py SDK.

This is a self-contained, drop-in replacement for zerodha_connector.py.
"""

from __future__ import annotations

import logging
import os
import time
from typing import Dict, List, Optional

from alpaca.trading.client import TradingClient
from alpaca.trading.requests import MarketOrderRequest, LimitOrderRequest, StopOrderRequest, TrailingStopOrderRequest, GetOrdersRequest
from alpaca.trading.enums import OrderSide, TimeInForce, QueryOrderStatus
from alpaca.data.historical import StockHistoricalDataClient
from alpaca.data.requests import StockLatestQuoteRequest
from alpaca.data.live import StockDataStream
from alpaca.data.models.trades import Trade
from alpaca.data.models.quotes import Quote
import threading
import asyncio
from typing import Dict, List, Optional, Callable

from config import config

logger = logging.getLogger(__name__)


class AlpacaConnector:
    """
    High-level interface to the Alpaca API for US Equities.
    """

    def __init__(self) -> None:
        self.api_key = config.alpaca.api_key
        self.api_secret = config.alpaca.api_secret
        self.paper_mode = config.alpaca.paper_mode

        self.trading_client: Optional[TradingClient] = None
        self.data_client: Optional[StockHistoricalDataClient] = None
        self.stream: Optional[StockDataStream] = None
        self._stream_thread: Optional[threading.Thread] = None
        self._tick_callbacks: List[Callable] = []
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._authenticated = False

        if not self.api_key or not self.api_secret:
            logger.warning("AlpacaConnector: APCA_API_KEY_ID or APCA_API_SECRET_KEY not set.")

    # ------------------------------------------------------------------
    # Authentication & Session Management
    # ------------------------------------------------------------------

    def wait_for_gateway(self, timeout_seconds: int = 120) -> bool:
        try:
            self.connect()
            return self._authenticated
        except Exception as exc:
            logger.error("wait_for_gateway failed: %s", exc)
            return False

    def is_authenticated(self) -> bool:
        return self._authenticated

    def is_connected(self) -> bool:
        return self.is_authenticated()

    def connect(self) -> None:
        """Authenticate with Alpaca."""
        if not self.api_key or not self.api_secret:
            raise ConnectionError("Alpaca credentials missing.")

        try:
            self.trading_client = TradingClient(self.api_key, self.api_secret, paper=self.paper_mode)
            self.data_client = StockHistoricalDataClient(self.api_key, self.api_secret)
            self.stream = StockDataStream(self.api_key, self.api_secret)
            
            # Test connection by fetching account
            account = self.trading_client.get_account()
            if account.account_blocked:
                raise ConnectionError("Alpaca account is blocked.")
                
            self._authenticated = True
            logger.info("Successfully connected to Alpaca (Paper=%s).", self.paper_mode)
        except Exception as exc:
            self._authenticated = False
            logger.error("Alpaca connection failed: %s", exc)
            raise ConnectionError(f"Alpaca connection failed: {exc}")

    def disconnect(self) -> None:
        logger.info("AlpacaConnector: disconnect() called.")
        if self.stream and self._loop:
            try:
                self.stream.stop_ws()
            except Exception as e:
                logger.error("Error stopping Alpaca stream: %s", e)

    def keepalive(self) -> None:
        if not self.is_authenticated():
            self.connect()

    # ------------------------------------------------------------------
    # Live WebSocket Streams
    # ------------------------------------------------------------------

    def _run_stream(self):
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_until_complete(self.stream._run_forever())
        except Exception as e:
            logger.error("Alpaca stream error: %s", e)

    async def _handle_trade(self, t: Trade):
        price = float(t.price)
        if hasattr(self, "on_price_update_callback") and callable(getattr(self, "on_price_update_callback")):
            try:
                self.on_price_update_callback(t.symbol, price)
            except Exception as e:
                logger.error("Error in on_price_update_callback for %s: %s", t.symbol, e)

    async def _handle_quote(self, q: Quote):
        price = float(q.ask_price) if q.ask_price > 0 else float(q.bid_price)
        if price > 0:
            if hasattr(self, "on_price_update_callback") and callable(getattr(self, "on_price_update_callback")):
                try:
                    self.on_price_update_callback(q.symbol, price)
                except Exception as e:
                    logger.error("Error in on_price_update_callback for %s: %s", q.symbol, e)

    def subscribe(self, symbols: List[str]) -> None:
        """Subscribe to live ticker updates for the given list of symbols."""
        if not self.stream:
            logger.warning("Alpaca data stream not initialized.")
            return

        if not symbols:
            return

        self.stream.subscribe_trades(self._handle_trade, *symbols)
        logger.info("Subscribed to Alpaca live TRADES feed for %d symbols.", len(symbols))

        if self._stream_thread is None or not self._stream_thread.is_alive():
            self._stream_thread = threading.Thread(target=self._run_stream, daemon=True)
            self._stream_thread.start()

    # ------------------------------------------------------------------
    # Account & Portfolio API
    # ------------------------------------------------------------------

    #: FEE descriptions that belong to MOVING money, not to trading. Wire /
    #: FX-conversion / ACH charges are a cost of funding the account and must
    #: not be charged to the strategy. Regulatory fees (SEC, TAF) are NOT
    #: listed: those are genuine costs of trading and must stay in P&L.
    _FUNDING_FEE_HINTS = ("funding", "conversion", "wire", "transfer",
                          "deposit", "withdraw", "ach")

    def net_cash_transfers_today(self) -> float:
        """Net external cash movement TODAY, including its own fees.

        Alpaca's daily P&L is ``equity - last_equity``, which counts anything
        to do with funding as trading profit or loss. On 2026-07-27 a $53.31
        deposit plus its $0.80 FX-conversion fee turned a +$0.11 trading day
        into a reported +$52.58; excluding only the deposit still left the
        $0.80 fee charged to the bot as a fake loss (−$0.73).

        Returns deposits(+) − withdrawals(−) + funding fees(−), so subtracting
        it from the equity delta leaves TRADING P&L alone.

        The SDK exposes no activities method, so this hits the REST endpoint
        directly. Cached per-day (transfers are rare, this is polled every
        loop) and fails OPEN at 0.0 — a transient API error must never corrupt
        P&L into a worse lie than the one it fixes.
        """
        from datetime import date as _date
        today = _date.today().isoformat()
        if getattr(self, "_transfers_day", None) == today:
            return self._transfers_amount
        amount = 0.0
        try:
            import requests
            base = ("https://paper-api.alpaca.markets" if config.alpaca.paper_mode
                    else "https://api.alpaca.markets")
            resp = requests.get(
                f"{base}/v2/account/activities",
                headers={"APCA-API-KEY-ID": config.alpaca.api_key,
                         "APCA-API-SECRET-KEY": config.alpaca.api_secret},
                params={"activity_types": "CSD,CSW,JNLC,JNLS,FEE"}, timeout=10)
            resp.raise_for_status()
            for act in resp.json() or []:
                if str(act.get("date")) != today:
                    continue
                net = float(act.get("net_amount") or 0.0)
                if act.get("activity_type") == "FEE":
                    desc = str(act.get("description") or "").lower()
                    if not any(h in desc for h in self._FUNDING_FEE_HINTS):
                        continue          # trading/regulatory fee — keep in P&L
                    logger.info("Funding fee excluded from P&L: %.2f (%s)",
                                net, act.get("description"))
                amount += net
            if amount:
                logger.info("Net cash movement today: %.2f (excluded from daily P&L).",
                            amount)
        except Exception as exc:
            logger.warning("Cash-transfer lookup failed (daily P&L unadjusted): %s", exc)
            return 0.0
        self._transfers_day = today
        self._transfers_amount = amount
        return amount

    def get_account_summary(self) -> Dict[str, float]:
        if not self.trading_client:
            return {}
        try:
            account = self.trading_client.get_account()

            net_liquidation = float(account.portfolio_value)
            available_funds = float(account.cash)
            # Deposits/withdrawals are not trading P&L — strip them out.
            daily_pnl = float(account.equity) - float(account.last_equity) if account.last_equity else 0.0
            daily_pnl -= self.net_cash_transfers_today()

            buying_power = float(account.buying_power)

            result = {
                "NetLiquidation": net_liquidation,
                "AvailableFunds": available_funds,
                "DailyPnL": daily_pnl,
                "BuyingPower": buying_power,
            }
            logger.debug("Alpaca Account summary: %s", result)
            return result
        except Exception as exc:
            logger.error("Failed to get Alpaca account summary: %s", exc)
            return {}

    def is_margin_account(self) -> bool:
        """
        True if this account trades on margin (and is therefore subject to
        the Pattern Day Trader rule). Cash accounts are PDT-exempt — Alpaca
        leaves ``pattern_day_trader``/``daytrade_count`` as None for them and
        sets ``multiplier`` to 1 (vs 2/4 for margin).
        """
        if not self.trading_client:
            return False
        try:
            account = self.trading_client.get_account()
            return account.pattern_day_trader is not None or float(account.multiplier) > 1.0
        except Exception as exc:
            logger.warning("Failed to determine Alpaca account type: %s — assuming margin (safer).", exc)
            return True

    @staticmethod
    def ignored_symbols() -> set:
        """Symbols the intraday agent must never adopt or manage.

        Mirror of ZERODHA_IGNORE_HOLDINGS: positions run by OTHER agents (the
        calendar-flow trader's TLT) must be invisible here, or the intraday
        machinery would stop-manage and EOD-flatten a strategy whose validated
        spec is hold-with-no-stop across sessions.
        """
        return {s.strip().upper()
                for s in os.getenv("ALPACA_IGNORE_SYMBOLS", "").split(",")
                if s.strip()}

    def get_positions(self, include_ignored: bool = False) -> Optional[Dict[str, Dict]]:
        """Broker positions. Ignored symbols (other agents' holdings) are
        hidden by default; pass include_ignored=True for broker-truth reads
        (short-sale guard, the owning agent's reconciliation) so behaviour
        never depends on ALPACA_IGNORE_SYMBOLS being unset in a container."""
        if not self.trading_client:
            return None
        ignored = set() if include_ignored else self.ignored_symbols()
        try:
            alpaca_positions = self.trading_client.get_all_positions()
            positions = {}
            for pos in alpaca_positions:
                qty = float(pos.qty)
                if qty == 0:
                    continue
                symbol = pos.symbol
                if symbol.upper() in ignored:
                    continue
                positions[symbol] = {
                    "quantity": qty,
                    "avg_cost": float(pos.avg_entry_price),
                    "market_value": float(pos.market_value),
                    "conid": 0,
                }
            logger.debug("Alpaca positions synced: %d active.", len(positions))
            return positions
        except Exception as exc:
            logger.error("Failed to get Alpaca positions: %s", exc)
            return None

    # ------------------------------------------------------------------
    # Market Data
    # ------------------------------------------------------------------

    def get_current_price(self, symbol: str) -> Optional[float]:
        if not self.data_client:
            return None
        try:
            req = StockLatestQuoteRequest(symbol_or_symbols=[symbol])
            quotes = self.data_client.get_stock_latest_quote(req)
            if symbol in quotes:
                return float(quotes[symbol].ask_price)
        except Exception as exc:
            logger.error("Failed to get current price for %s: %s", symbol, exc)
        return None

    def get_conid(self, symbol: str) -> Optional[int]:
        return 0

    # ------------------------------------------------------------------
    # Order Execution API
    # ------------------------------------------------------------------

    def place_market_order(self, symbol: str, action: str, quantity: float, **kwargs) -> Optional[str]:
        if not self.trading_client:
            return None

        if action.upper() == "SELL" and not config.risk.allow_short_selling:
            positions = self.get_positions(include_ignored=True) or {}
            held_qty = float(positions.get(symbol, {}).get("quantity", 0))
            if held_qty <= 0:
                logger.warning("Short selling blocked for %s.", symbol)
                return None
            if quantity > held_qty:
                quantity = held_qty

        # Extended-hours close (e.g. pre-market dump protection): Alpaca rejects
        # MARKET orders outside regular hours entirely — must be a LIMIT order
        # with extended_hours=True. Previously this flag was silently dropped
        # (absorbed by **kwargs, never read), so these calls no-op'd.
        if kwargs.get("outsideRth"):
            return self._place_extended_hours_limit_order(symbol, action, quantity)

        try:
            side = OrderSide.BUY if action.upper() == "BUY" else OrderSide.SELL
            req = MarketOrderRequest(
                symbol=symbol,
                qty=round(quantity, 4),
                side=side,
                time_in_force=TimeInForce.DAY
            )
            order = self.trading_client.submit_order(order_data=req)
            logger.info("Alpaca MARKET order placed: %s %.4f %s, ID: %s", action, quantity, symbol, order.id)
            return str(order.id)
        except Exception as exc:
            logger.error("Failed to place MARKET order for %s: %s", symbol, exc)
            return None

    def get_order_fill(self, order_id: str, max_wait: float = 10.0):
        """(filled_qty, filled_avg_price) for *order_id*, or None.

        Polls until the order reaches a terminal state or *max_wait*
        elapses. A partially filled order that is still working at the
        deadline returns the partial fill seen so far (qty may grow later —
        callers reconcile against the broker position). Returns None only
        when no fill information could be obtained at all.
        """
        if not self.trading_client or not order_id:
            return None
        deadline = time.monotonic() + max_wait
        partial = None
        while True:
            try:
                order = self.trading_client.get_order_by_id(order_id)
                qty = float(getattr(order, "filled_qty", 0) or 0)
                fill = getattr(order, "filled_avg_price", None)
                if qty > 0 and fill is not None and float(fill) > 0:
                    partial = (qty, float(fill))
                status = str(getattr(order, "status", "")).lower()
                if "filled" in status and "partially" not in status:
                    return partial
                if status in ("canceled", "cancelled", "rejected", "expired"):
                    if partial is None:
                        logger.warning("Order %s reached terminal status %s with no fill.", order_id, status)
                    return partial
            except Exception as exc:
                logger.error("Failed to fetch fill for order %s: %s", order_id, exc)
                return partial
            if time.monotonic() >= deadline:
                if partial is None:
                    logger.warning("Fill for order %s not available after %.1fs.", order_id, max_wait)
                return partial
            time.sleep(0.2)

    def get_order_fill_price(self, order_id: str, max_wait: float = 3.0) -> Optional[float]:
        """Average fill price for *order_id*, or None (see get_order_fill)."""
        fill = self.get_order_fill(order_id, max_wait=max_wait)
        return fill[1] if fill else None

    def get_last_fill_price(self, symbol: str, side: str = "sell") -> Optional[float]:
        """
        Return the average fill price of the most recent FILLED *side* order for
        *symbol*, straight from the broker's order history.

        This is the authoritative exit price when the position was closed by
        something other than our own ``close_position`` call (e.g. a native
        broker stop, or a fill that landed between position-sync polls). Returns
        ``None`` if no matching filled order is found.
        """
        if not self.trading_client:
            return None
        try:
            want = OrderSide.SELL if side.lower() == "sell" else OrderSide.BUY
            req = GetOrdersRequest(status=QueryOrderStatus.CLOSED, symbols=[symbol], limit=20)
            orders = self.trading_client.get_orders(filter=req)
            best = None
            for o in orders:
                if getattr(o, "side", None) != want:
                    continue
                fill = getattr(o, "filled_avg_price", None)
                if fill is None or float(fill) <= 0:
                    continue
                filled_at = getattr(o, "filled_at", None)
                if best is None or (filled_at and best[0] and filled_at > best[0]):
                    best = (filled_at, float(fill))
            if best is not None:
                return best[1]
        except Exception as exc:
            logger.error("Failed to fetch last %s fill price for %s: %s", side, symbol, exc)
        return None

    def _place_extended_hours_limit_order(self, symbol: str, action: str, quantity: float) -> Optional[str]:
        """
        Place a LIMIT order eligible for pre/post-market execution.

        Alpaca requires extended_hours orders to be LIMIT + DAY (market, stop,
        and trailing-stop orders are all rejected outside regular hours). We
        simulate a marketable order with a buffer around the latest quote,
        the same pattern zerodha_connector.py uses for its LIMIT-as-MARKET
        orders. NOTE: on the free/IEX data feed, quotes are stale outside
        regular hours (IEX itself is closed) — this can still fail to get a
        useful reference price; that is a data-plan limitation, not a bug in
        this method, and is handled by failing safe (returns None).
        """
        ref_price = self.get_current_price(symbol)
        if not ref_price or ref_price <= 0:
            logger.error(
                "Cannot place extended-hours order for %s: no reference price "
                "available (IEX feed has no quotes outside regular hours).",
                symbol,
            )
            return None

        # Sell: buffer down to raise fill odds; buy: buffer up. 1% is wider
        # than the regular-hours buffer since extended-hours spreads are wider.
        buffer = 0.99 if action.upper() == "SELL" else 1.01
        limit_price = round(ref_price * buffer, 2)

        try:
            side = OrderSide.BUY if action.upper() == "BUY" else OrderSide.SELL
            req = LimitOrderRequest(
                symbol=symbol,
                qty=round(quantity, 4),
                side=side,
                time_in_force=TimeInForce.DAY,
                limit_price=limit_price,
                extended_hours=True,
            )
            order = self.trading_client.submit_order(order_data=req)
            logger.info(
                "Alpaca EXTENDED-HOURS LIMIT order placed: %s %.4f %s @ %.2f (ref=%.2f), ID: %s",
                action, quantity, symbol, limit_price, ref_price, order.id,
            )
            return str(order.id)
        except Exception as exc:
            logger.error("Failed to place extended-hours LIMIT order for %s: %s", symbol, exc)
            return None

    def place_stop_order(self, symbol: str, action: str, quantity: int, stop_price: float) -> Optional[str]:
        if not self.trading_client:
            return None
        try:
            side = OrderSide.BUY if action.upper() == "BUY" else OrderSide.SELL
            req = StopOrderRequest(
                symbol=symbol,
                qty=quantity,
                side=side,
                time_in_force=TimeInForce.DAY,
                stop_price=round(stop_price, 2)
            )
            order = self.trading_client.submit_order(order_data=req)
            return str(order.id)
        except Exception as exc:
            logger.error("Failed to place stop order for %s: %s", symbol, exc)
            return None

    def place_stop_loss(self, symbol: str, action: str, quantity: int, stop_price: float) -> Optional[str]:
        return self.place_stop_order(symbol, action, quantity, stop_price)

    def place_trailing_stop_order(self, symbol: str, action: str, quantity: float, trail_percent: float) -> Optional[str]:
        if not self.trading_client:
            return None
        try:
            side = OrderSide.BUY if action.upper() == "BUY" else OrderSide.SELL
            req = TrailingStopOrderRequest(
                symbol=symbol,
                qty=round(quantity, 4),
                side=side,
                time_in_force=TimeInForce.DAY,
                trail_percent=round(trail_percent * 100, 2)  # Alpaca expects percentage as e.g. 1.5
            )
            order = self.trading_client.submit_order(order_data=req)
            logger.info("Alpaca TRAILING STOP order placed: %s %.4f %s, ID: %s, Trail: %.2f%%", action, quantity, symbol, order.id, trail_percent * 100)
            return str(order.id)
        except Exception as exc:
            logger.error("Failed to place trailing stop order for %s: %s", symbol, exc)
            return None

    def place_limit_order(self, symbol: str, action: str, quantity: int, limit_price: float) -> Optional[str]:
        if not self.trading_client:
            return None
        try:
            side = OrderSide.BUY if action.upper() == "BUY" else OrderSide.SELL
            req = LimitOrderRequest(
                symbol=symbol,
                qty=quantity,
                side=side,
                time_in_force=TimeInForce.DAY,
                limit_price=round(limit_price, 2)
            )
            order = self.trading_client.submit_order(order_data=req)
            return str(order.id)
        except Exception as exc:
            logger.error("Failed to place limit order for %s: %s", symbol, exc)
            return None

    def cancel_order(self, order_id: str) -> bool:
        if not self.trading_client:
            return False
        try:
            self.trading_client.cancel_order_by_id(order_id)
            return True
        except Exception as exc:
            logger.error("Failed to cancel Alpaca order %s: %s", order_id, exc)
            return False

    def get_open_orders(self) -> List[Dict]:
        if not self.trading_client:
            return []
        try:
            orders = self.trading_client.get_orders()
            return [o.dict() for o in orders]
        except Exception as exc:
            logger.error("Failed to get open orders from Alpaca: %s", exc)
            return []
