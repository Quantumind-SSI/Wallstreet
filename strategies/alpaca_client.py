#!/usr/bin/env python3
"""
Alpaca Execution Client for OpenBB Revenue Strategies
Paper trading by default, switch to live with ALPACA_LIVE=true
"""

import os
import asyncio
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Any, Tuple
from dataclasses import dataclass, field
from enum import Enum
import json

from alpaca.trading.client import TradingClient
from alpaca.trading.requests import (
    MarketOrderRequest, LimitOrderRequest, StopOrderRequest,
    TrailingStopOrderRequest, GetOrdersRequest
)
from alpaca.trading.enums import OrderSide, TimeInForce, OrderType, QueryOrderStatus
from alpaca.data.historical import StockHistoricalDataClient, CryptoHistoricalDataClient
from alpaca.data.requests import StockBarsRequest, CryptoBarsRequest, StockQuotesRequest
from alpaca.data.timeframe import TimeFrame, TimeFrameUnit
from alpaca.data.enums import DataFeed
from alpaca.common.exceptions import APIError

# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


class OrderStatus(Enum):
    PENDING = "pending"
    SUBMITTED = "submitted"
    FILLED = "filled"
    PARTIALLY_FILLED = "partially_filled"
    CANCELLED = "cancelled"
    REJECTED = "rejected"
    EXPIRED = "expired"


@dataclass
class Position:
    symbol: str
    qty: float
    side: str  # 'long' or 'short'
    avg_entry_price: float
    market_value: float
    unrealized_pl: float
    unrealized_plpc: float
    current_price: float
    last_updated: datetime = field(default_factory=datetime.now)


@dataclass
class Order:
    id: str
    symbol: str
    qty: float
    side: OrderSide
    order_type: OrderType
    status: OrderStatus
    limit_price: Optional[float] = None
    stop_price: Optional[float] = None
    filled_qty: float = 0
    filled_avg_price: Optional[float] = None
    submitted_at: datetime = field(default_factory=datetime.now)
    filled_at: Optional[datetime] = None
    client_order_id: Optional[str] = None


@dataclass
class AccountInfo:
    equity: float
    buying_power: float
    cash: float
    portfolio_value: float
    initial_margin: float
    maintenance_margin: float
    daytrade_count: int
    pattern_day_trader: bool
    trading_blocked: bool
    transfers_blocked: bool
    account_blocked: bool


class AlpacaExecutionClient:
    """
    Alpaca execution client with paper/live mode, order management,
    position tracking, and risk controls.
    """
    
    def __init__(
        self,
        api_key: Optional[str] = None,
        secret_key: Optional[str] = None,
        paper: bool = True,
        base_url: Optional[str] = None
    ):
        # Load credentials from env if not provided
        self.api_key = api_key or os.getenv("ALPACA_API_KEY")
        self.secret_key = secret_key or os.getenv("ALPACA_SECRET_KEY")
        
        if not self.api_key or not self.secret_key:
            raise ValueError(
                "Alpaca credentials required. Set ALPACA_API_KEY and ALPACA_SECRET_KEY "
                "or pass api_key/secret_key parameters."
            )
        
        # Determine mode
        self.paper = paper or os.getenv("ALPACA_LIVE", "false").lower() != "true"
        
        # Initialize clients
        self.trading_client = TradingClient(
            api_key=self.api_key,
            secret_key=self.secret_key,
            paper=self.paper
        )
        
        self.stock_data_client = StockHistoricalDataClient(
            api_key=self.api_key,
            secret_key=self.secret_key
        )
        
        self.crypto_data_client = CryptoHistoricalDataClient(
            api_key=self.api_key,
            secret_key=self.secret_key
        )
        
        # Order tracking
        self._open_orders: Dict[str, Order] = {}
        self._order_history: List[Order] = []
        
        logger.info(f"Alpaca client initialized: {'PAPER' if self.paper else 'LIVE'} mode")
    
    # =========================================================================
    # ACCOUNT & POSITIONS
    # =========================================================================
    
    def get_account(self) -> AccountInfo:
        """Get account info with buying power, equity, etc."""
        try:
            acct = self.trading_client.get_account()
            return AccountInfo(
                equity=float(acct.equity),
                buying_power=float(acct.buying_power),
                cash=float(acct.cash),
                portfolio_value=float(acct.portfolio_value),
                initial_margin=float(acct.initial_margin),
                maintenance_margin=float(acct.maintenance_margin),
                daytrade_count=acct.daytrade_count,
                pattern_day_trader=acct.pattern_day_trader,
                trading_blocked=acct.trading_blocked,
                transfers_blocked=acct.transfers_blocked,
                account_blocked=acct.account_blocked
            )
        except APIError as e:
            logger.error(f"Failed to get account: {e}")
            raise
    
    def get_positions(self) -> Dict[str, Position]:
        """Get all current positions as a dict."""
        try:
            positions = self.trading_client.get_all_positions()
            result = {}
            for p in positions:
                qty = float(p.qty)
                result[p.symbol] = Position(
                    symbol=p.symbol,
                    qty=abs(qty),
                    side='long' if qty > 0 else 'short',
                    avg_entry_price=float(p.avg_entry_price),
                    market_value=float(p.market_value),
                    unrealized_pl=float(p.unrealized_pl),
                    unrealized_plpc=float(p.unrealized_plpc),
                    current_price=float(p.current_price)
                )
            return result
        except APIError as e:
            logger.error(f"Failed to get positions: {e}")
            return {}
    
    def get_position(self, symbol: str) -> Optional[Position]:
        """Get single position."""
        positions = self.get_positions()
        return positions.get(symbol.upper())
    
    # =========================================================================
    # ORDER MANAGEMENT
    # =========================================================================
    
    def place_market_order(
        self,
        symbol: str,
        qty: float,
        side: OrderSide,
        notional: Optional[float] = None,
        time_in_force: TimeInForce = TimeInForce.DAY,
        client_order_id: Optional[str] = None
    ) -> Order:
        """Place a market order. Use either qty OR notional (fractional)."""
        try:
            if notional:
                req = MarketOrderRequest(
                    symbol=symbol.upper(),
                    notional=notional,
                    side=side,
                    time_in_force=time_in_force,
                    client_order_id=client_order_id
                )
            else:
                req = MarketOrderRequest(
                    symbol=symbol.upper(),
                    qty=qty,
                    side=side,
                    time_in_force=time_in_force,
                    client_order_id=client_order_id
                )
            
            order = self.trading_client.submit_order(req)
            return self._convert_order(order)
            
        except APIError as e:
            logger.error(f"Market order failed for {symbol}: {e}")
            raise
    
    def place_limit_order(
        self,
        symbol: str,
        qty: float,
        side: OrderSide,
        limit_price: float,
        time_in_force: TimeInForce = TimeInForce.GTC,
        client_order_id: Optional[str] = None
    ) -> Order:
        """Place a limit order."""
        try:
            req = LimitOrderRequest(
                symbol=symbol.upper(),
                qty=qty,
                side=side,
                limit_price=limit_price,
                time_in_force=time_in_force,
                client_order_id=client_order_id
            )
            
            order = self.trading_client.submit_order(req)
            return self._convert_order(order)
            
        except APIError as e:
            logger.error(f"Limit order failed for {symbol}: {e}")
            raise
    
    def place_stop_order(
        self,
        symbol: str,
        qty: float,
        side: OrderSide,
        stop_price: float,
        time_in_force: TimeInForce = TimeInForce.GTC,
        client_order_id: Optional[str] = None
    ) -> Order:
        """Place a stop (stop-loss) order."""
        try:
            req = StopOrderRequest(
                symbol=symbol.upper(),
                qty=qty,
                side=side,
                stop_price=stop_price,
                time_in_force=time_in_force,
                client_order_id=client_order_id
            )
            
            order = self.trading_client.submit_order(req)
            return self._convert_order(order)
            
        except APIError as e:
            logger.error(f"Stop order failed for {symbol}: {e}")
            raise
    
    def place_trailing_stop_order(
        self,
        symbol: str,
        qty: float,
        side: OrderSide,
        trail_percent: Optional[float] = None,
        trail_price: Optional[float] = None,
        time_in_force: TimeInForce = TimeInForce.GTC,
        client_order_id: Optional[str] = None
    ) -> Order:
        """Place a trailing stop order (percent or dollar)."""
        try:
            req = TrailingStopOrderRequest(
                symbol=symbol.upper(),
                qty=qty,
                side=side,
                trail_percent=trail_percent,
                trail_price=trail_price,
                time_in_force=time_in_force,
                client_order_id=client_order_id
            )
            
            order = self.trading_client.submit_order(req)
            return self._convert_order(order)
            
        except APIError as e:
            logger.error(f"Trailing stop order failed for {symbol}: {e}")
            raise
    
    def place_bracket_order(
        self,
        symbol: str,
        qty: float,
        side: OrderSide,
        take_profit_price: float,
        stop_loss_price: float,
        limit_price: Optional[float] = None,
        time_in_force: TimeInForce = TimeInForce.DAY,
        client_order_id: Optional[str] = None
    ) -> Order:
        """Place a bracket order (entry + take profit + stop loss)."""
        # Alpaca bracket orders via order_class='bracket' in JSON
        # For now, place entry + separate OCO - use limit if provided
        try:
            if limit_price:
                entry = self.place_limit_order(
                    symbol, qty, side, limit_price, time_in_force, client_order_id
                )
            else:
                entry = self.place_market_order(
                    symbol, qty, side, time_in_force=time_in_force, client_order_id=client_order_id
                )
            
            # Place take profit (opposite side)
            tp_side = OrderSide.SELL if side == OrderSide.BUY else OrderSide.BUY
            self.place_limit_order(
                symbol, qty, tp_side, take_profit_price, TimeInForce.GTC,
                f"{client_order_id}_tp" if client_order_id else None
            )
            
            # Place stop loss (opposite side)
            sl_side = OrderSide.SELL if side == OrderSide.BUY else OrderSide.BUY
            self.place_stop_order(
                symbol, qty, sl_side, stop_loss_price, TimeInForce.GTC,
                f"{client_order_id}_sl" if client_order_id else None
            )
            
            return entry
            
        except APIError as e:
            logger.error(f"Bracket order failed for {symbol}: {e}")
            raise
    
    def cancel_order(self, order_id: str) -> bool:
        """Cancel a single order."""
        try:
            self.trading_client.cancel_order_by_id(order_id)
            if order_id in self._open_orders:
                self._open_orders[order_id].status = OrderStatus.CANCELLED
            return True
        except APIError as e:
            logger.error(f"Cancel order {order_id} failed: {e}")
            return False
    
    def cancel_all_orders(self) -> int:
        """Cancel all open orders."""
        try:
            self.trading_client.cancel_orders()
            count = len(self._open_orders)
            for order in self._open_orders.values():
                order.status = OrderStatus.CANCELLED
            self._open_orders.clear()
            return count
        except APIError as e:
            logger.error(f"Cancel all orders failed: {e}")
            return 0
    
    def get_order(self, order_id: str) -> Optional[Order]:
        """Get order status by ID."""
        try:
            order = self.trading_client.get_order_by_id(order_id)
            return self._convert_order(order)
        except APIError:
            return None
    
    def get_open_orders(self) -> List[Order]:
        """Get all open orders."""
        try:
            orders = self.trading_client.get_orders(
                GetOrdersRequest(status=QueryOrderStatus.OPEN, limit=500)
            )
            result = [self._convert_order(o) for o in orders]
            self._open_orders = {o.id: o for o in result}
            return result
        except APIError as e:
            logger.error(f"Get open orders failed: {e}")
            return []
    
    def get_order_history(self, limit: int = 100) -> List[Order]:
        """Get recent order history."""
        try:
            orders = self.trading_client.get_orders(
                GetOrdersRequest(status=QueryOrderStatus.CLOSED, limit=limit)
            )
            return [self._convert_order(o) for o in orders]
        except APIError as e:
            logger.error(f"Get order history failed: {e}")
            return []
    
    # =========================================================================
    # MARKET DATA
    # =========================================================================
    
    def get_asset_names(self, symbols: List[str]) -> Dict[str, str]:
        """Tradable-asset names for symbols (best effort, per symbol)."""
        names: Dict[str, str] = {}
        for sym in symbols:
            try:
                asset = self.trading_client.get_asset(sym.upper())
                name = getattr(asset, 'name', None)
                if name:
                    names[sym.upper()] = str(name)
            except Exception:
                continue
        return names

    def get_latest_quote(self, symbols: List[str]) -> Dict[str, Dict]:
        """Get latest bid/ask for symbols."""
        try:
            quotes = self.stock_data_client.get_stock_latest_quote(
                StockQuotesRequest(symbol_or_symbols=[s.upper() for s in symbols], feed=DataFeed.IEX)
            )
            result = {}
            for sym, q in quotes.items():
                result[sym] = {
                    'bid': float(q.bid_price),
                    'ask': float(q.ask_price),
                    'bid_size': q.bid_size,
                    'ask_size': q.ask_size,
                    'timestamp': q.timestamp
                }
            return result
        except APIError as e:
            logger.error(f"Get quotes failed: {e}")
            return {}
    
    def get_bars(
        self,
        symbols: List[str],
        timeframe: TimeFrame = TimeFrame.Day,
        start: Optional[str] = None,
        end: Optional[str] = None,
        limit: Optional[int] = None
    ) -> Dict[str, Any]:
        """Get historical bars for symbols."""
        try:
            # Handle crypto symbols
            crypto_symbols = [s for s in symbols if '/' in s or s.endswith('USD')]
            stock_symbols = [s for s in symbols if s not in crypto_symbols]
            
            result = {}
            
            if stock_symbols:
                bars = self.stock_data_client.get_stock_bars(
                    StockBarsRequest(
                        symbol_or_symbols=[s.upper() for s in stock_symbols],
                        timeframe=timeframe,
                        start=start,
                        end=end,
                        limit=limit
                    )
                )
                for sym, df in bars.df.groupby(level=0):
                    result[sym] = df.droplevel(0)
            
            if crypto_symbols:
                bars = self.crypto_data_client.get_crypto_bars(
                    CryptoBarsRequest(
                        symbol_or_symbols=crypto_symbols,
                        timeframe=timeframe,
                        start=start,
                        end=end,
                        limit=limit
                    )
                )
                for sym, df in bars.df.groupby(level=0):
                    result[sym] = df.droplevel(0)
            
            return result
            
        except APIError as e:
            logger.error(f"Get bars failed: {e}")
            return {}
    
    def get_daily_bars(self, symbols: List[str], days: int = 252) -> Dict[str, Any]:
        """Get daily bars for lookback period."""
        end = datetime.now()
        start = end - timedelta(days=days)
        return self.get_bars(symbols, TimeFrame.Day, start=start.strftime('%Y-%m-%d'), end=end.strftime('%Y-%m-%d'))
    
    # =========================================================================
    # TRADING HELPERS
    # =========================================================================
    
    def calculate_order_qty(
        self,
        symbol: str,
        target_weight: float,
        current_price: Optional[float] = None
    ) -> float:
        """Calculate order quantity for target portfolio weight."""
        account = self.get_account()
        target_value = account.portfolio_value * target_weight
        
        if current_price is None:
            quotes = self.get_latest_quote([symbol])
            if symbol.upper() in quotes:
                current_price = (quotes[symbol.upper()]['bid'] + quotes[symbol.upper()]['ask']) / 2
            else:
                # Fallback to last close
                bars = self.get_daily_bars([symbol], days=2)
                if symbol.upper() in bars and not bars[symbol.upper()].empty:
                    current_price = float(bars[symbol.upper()].iloc[-1]['close'])
        
        if current_price and current_price > 0:
            return round(target_value / current_price, 4)
        return 0
    
    # ---------------------------------------------------------------------------
    # Execution reliability - prevents "floating orders" (orders accepted by the
    # submit endpoint but never processed, which happened on 2026-12-11 when a
    # 140-order rebalance ran into an Alpaca API outage: every order sat
    # pending/submitted with zero fills for 2.5+ hours and nothing noticed).
    #
    # Defence in depth, applied at the single execution choke point:
    #   1. pre-flight   - probe account + orders endpoints; ABORT before any
    #                    order is placed if the API is not answering
    #   2. pre-clean    - cancel stale, unfilled orders left by earlier runs
    #   3. batched submit - chunked submission (sells first, so buys have the
    #                    sale proceeds), with a pause between chunks, instead
    #                    of firing 140 orders at the broker in one burst
    #   4. post-flight  - after submitting, wait, then verify fills; cancel
    #                    anything still unfilled so nothing is left floating
    # A stuck-order watchdog in monitor_alerts.py re-checks independent of runs.
    # ---------------------------------------------------------------------------

    def _preflight_api_ok(self, retries: int = 3, delay_s: float = 3.0) -> Tuple[bool, Optional[str]]:
        """Cheap authenticated probe of the endpoints a rebalance depends on."""
        last_err: Optional[str] = None
        for attempt in range(1, max(1, retries) + 1):
            try:
                self.get_account()
                self.get_open_orders()
                return True, None
            except Exception as e:
                last_err = str(e)
                logger.warning(f"Pre-flight API check failed "
                               f"(attempt {attempt}/{retries}): {e}")
                if attempt < retries:
                    time.sleep(delay_s)
        return False, last_err

    def _cancel_stale_orders(self, stale_minutes: float = 10.0
                              ) -> List[Dict[str, Any]]:
        """
        Cancel open orders that have had zero fills for longer than
        stale_minutes. Partially-filled orders are left alone.
        """
        cancelled: List[Dict[str, Any]] = []
        try:
            open_orders = self.get_open_orders()
        except Exception as e:
            logger.warning(f"Stale-order check: could not fetch open orders: {e}")
            return cancelled
        now = datetime.now(timezone.utc)
        for o in open_orders:
            submitted = getattr(o, 'submitted_at', None)
            filled = float(getattr(o, 'filled_qty', 0) or 0)
            if filled > 0 or submitted is None:
                continue
            try:
                age_minutes = (now - submitted).total_seconds() / 60.0
            except TypeError:
                continue
            if age_minutes < stale_minutes:
                continue
            try:
                self.cancel_order(o.id)
                cancelled.append({'symbol': o.symbol, 'order_id': str(o.id),
                                  'age_minutes': round(age_minutes, 1)})
                logger.info(f"Cancelled stale unfilled order: {o.symbol} "
                            f"({age_minutes:.0f}m old)")
            except Exception as e:
                logger.warning(f"Could not cancel stale order {o.id}: {e}")
        return cancelled

    def rebalance_to_target(
        self,
        target_weights: Dict[str, float],
        max_turnover: float = 0.2,
        dry_run: bool = False,
        batch_size: Optional[int] = None,
        batch_pause_s: Optional[float] = None,
        verify_seconds: Optional[float] = None,
        stale_cancel_minutes: Optional[float] = None,
    ) -> Dict[str, Any]:
        """
        Rebalance portfolio to target weights.
        target_weights: {'SPY': 0.10, 'TLT': 0.08, 'XLE': -0.05, ...}
        Negative weights = short positions.
        max_turnover: max portfolio turnover per rebalance (0.2 = 20%)
        dry_run: build the plan and return it - never submit anything.

        Live execution is failure-safe (see the reliability note above):
        aborts on an unhealthy API, cancels stale orders first, submits in
        batches (sells before buys), then verifies fills and cancels
        anything left unfilled. Env overrides: REBALANCE_BATCH_SIZE (15),
        REBALANCE_BATCH_PAUSE_S (1.5), REBALANCE_VERIFY_SECONDS (90),
        REBALANCE_STALE_CANCEL_MINUTES (10),
        REBALANCE_PREFLIGHT_RETRIES (3), REBALANCE_PREFLIGHT_DELAY_S (3).
        """
        account = self.get_account()
        current_positions = self.get_positions()

        # Current weights
        current_weights = {}
        for sym, pos in current_positions.items():
            current_weights[sym] = pos.market_value / account.portfolio_value * (1 if pos.side == 'long' else -1)

        # Execution-reliability settings
        batch_size = int(batch_size if batch_size is not None
                         else os.getenv('REBALANCE_BATCH_SIZE', '15'))
        batch_pause_s = float(batch_pause_s if batch_pause_s is not None
                              else os.getenv('REBALANCE_BATCH_PAUSE_S', '1.5'))
        verify_seconds = float(verify_seconds if verify_seconds is not None
                               else os.getenv('REBALANCE_VERIFY_SECONDS', '90'))
        stale_minutes = float(stale_cancel_minutes if stale_cancel_minutes is not None
                              else os.getenv('REBALANCE_STALE_CANCEL_MINUTES', '10'))
        preflight_retries = int(os.getenv('REBALANCE_PREFLIGHT_RETRIES', '3'))
        preflight_delay = float(os.getenv('REBALANCE_PREFLIGHT_DELAY_S', '3'))

        # Calculate target values
        results: Dict[str, Any] = {
            'orders': [], 'skipped': [], 'turnover': 0,
            'cancelled_stale': [], 'cancelled_unfilled': [],
            'still_open_after_verify': 0, 'aborted': None,
            'batch_size': batch_size,
        }
        total_turnover = 0
        plan: List[Dict[str, Any]] = []  # live submission queue

        for symbol, target_weight in target_weights.items():
            symbol = symbol.upper()
            current_weight = current_weights.get(symbol, 0)
            weight_diff = target_weight - current_weight

            # Check turnover limit
            turnover = abs(weight_diff)
            if total_turnover + turnover > max_turnover:
                results['skipped'].append({
                    'symbol': symbol,
                    'reason': f'Turnover limit reached ({total_turnover:.2%})',
                    'target_weight': target_weight,
                    'current_weight': current_weight
                })
                continue

            target_value = account.portfolio_value * target_weight
            current_value = account.portfolio_value * current_weight
            trade_value = target_value - current_value

            if abs(trade_value) < 10:  # Skip tiny trades (<$10)
                continue

            # Get current price for qty calculation
            quotes = self.get_latest_quote([symbol])
            if symbol not in quotes:
                results['skipped'].append({
                    'symbol': symbol,
                    'reason': 'No quote available'
                })
                continue

            mid_price = (quotes[symbol]['bid'] + quotes[symbol]['ask']) / 2
            qty = abs(trade_value) / mid_price

            # Determine side
            side = OrderSide.BUY if trade_value > 0 else OrderSide.SELL

            if dry_run:
                results['orders'].append({
                    'symbol': symbol,
                    'side': side.value,
                    'qty': round(qty, 4),
                    'est_price': mid_price,
                    'est_value': abs(trade_value),
                    'target_weight': target_weight,
                    'current_weight': current_weight
                })
            else:
                plan.append({
                    'symbol': symbol,
                    'side': side,
                    'side_value': side.value,
                    'qty': round(qty, 4),
                    'est_price': mid_price,
                    'est_value': abs(trade_value),
                    'target_weight': target_weight,
                    'current_weight': current_weight,
                })

            total_turnover += turnover

        # ---- live submission -------------------------------------------------
        if not dry_run and plan:
            # 1. never submit into a broken API
            ok, err = self._preflight_api_ok(preflight_retries, preflight_delay)
            if not ok:
                results['aborted'] = f'api_unhealthy: {err}'
                results['plan'] = plan  # keep the plan for the audit log
                results['turnover'] = 0.0
                results['portfolio_value'] = account.portfolio_value
                logger.error(f"Rebalance ABORTED - no orders placed, "
                             f"Alpaca API not responding ({err}); "
                             f"{len(plan)} planned orders left unsubmitted")
                return results

            # 2. clear stale unfilled orders from earlier runs
            results['cancelled_stale'] = self._cancel_stale_orders(stale_minutes)

            # 3. batched submission, sells first (buys use sale proceeds)
            def _submit(batch: List[Dict[str, Any]]) -> None:
                for item in batch:
                    try:
                        order = self.place_market_order(
                            item['symbol'], item['qty'], item['side'])
                        results['orders'].append({
                            'symbol': item['symbol'],
                            'side': item['side_value'],
                            'qty': item['qty'],
                            'order_id': order.id,
                            'status': order.status.value,
                        })
                    except Exception as e:
                        results['skipped'].append({
                            'symbol': item['symbol'],
                            'reason': f'Order submit failed: {e}'
                        })

            sells = [p for p in plan if p['side'] == OrderSide.SELL]
            buys = [p for p in plan if p['side'] == OrderSide.BUY]
            for group in (sells, buys):
                for i in range(0, len(group), max(1, batch_size)):
                    _submit(group[i:i + max(1, batch_size)])
                    if i + max(1, batch_size) < len(group):
                        time.sleep(batch_pause_s)

            # 4. verify fills; cancel anything still floating
            submitted_ids = {o['order_id'] for o in results['orders']
                             if o.get('order_id')}
            if submitted_ids and verify_seconds > 0:
                logger.info(f"Verifying {len(submitted_ids)} submitted orders "
                            f"after {verify_seconds:.0f}s...")
                time.sleep(verify_seconds)
                try:
                    open_orders = {str(o.id): o for o in self.get_open_orders()}
                except Exception as e:
                    open_orders = {}
                    logger.warning(f"Post-flight verification fetch failed: {e}")
                for oid in submitted_ids:
                    o = open_orders.get(str(oid))
                    if o is None:
                        continue  # closed / filled
                    if float(getattr(o, 'filled_qty', 0) or 0) > 0:
                        continue  # partly filled - leave it to work
                    try:
                        self.cancel_order(o.id)
                        results['cancelled_unfilled'].append({
                            'symbol': o.symbol, 'order_id': str(o.id),
                            'status': o.status.value})
                        logger.warning(f"Cancelled unfilled order after "
                                       f"verification: {o.symbol} ({o.status.value})")
                    except Exception as e:
                        results['cancelled_unfilled'].append({
                            'symbol': o.symbol, 'order_id': str(oid),
                            'status': f'cancel_failed: {e}'})
                results['still_open_after_verify'] = len(results['cancelled_unfilled'])

        results['turnover'] = total_turnover
        results['portfolio_value'] = account.portfolio_value
        return results
    
    def close_all_positions(self, dry_run: bool = False) -> Dict[str, Any]:
        """Close all open positions."""
        positions = self.get_positions()
        results = {'orders': [], 'errors': []}
        
        for symbol, pos in positions.items():
            side = OrderSide.SELL if pos.side == 'long' else OrderSide.BUY
            qty = pos.qty
            
            if dry_run:
                results['orders'].append({
                    'symbol': symbol,
                    'side': side.value,
                    'qty': qty,
                    'action': 'CLOSE'
                })
            else:
                try:
                    order = self.place_market_order(symbol, qty, side)
                    results['orders'].append({
                        'symbol': symbol,
                        'side': side.value,
                        'qty': qty,
                        'order_id': order.id
                    })
                except Exception as e:
                    results['errors'].append({
                        'symbol': symbol,
                        'error': str(e)
                    })
        
        return results
    
    # =========================================================================
    # INTERNAL HELPERS
    # =========================================================================
    
    def _convert_order(self, alpaca_order) -> Order:
        """Convert Alpaca order to our Order dataclass."""
        status_map = {
            'new': OrderStatus.PENDING,
            'partially_filled': OrderStatus.PARTIALLY_FILLED,
            'filled': OrderStatus.FILLED,
            'done_for_day': OrderStatus.EXPIRED,
            'canceled': OrderStatus.CANCELLED,
            'expired': OrderStatus.EXPIRED,
            'replaced': OrderStatus.PENDING,
            'pending_cancel': OrderStatus.PENDING,
            'pending_replace': OrderStatus.PENDING,
            'accepted': OrderStatus.SUBMITTED,
            'pending_new': OrderStatus.PENDING,
            'accepted_for_bidding': OrderStatus.SUBMITTED,
            'stopped': OrderStatus.PENDING,
            'rejected': OrderStatus.REJECTED,
            'suspended': OrderStatus.REJECTED,
            'calculated': OrderStatus.PENDING,
        }
        
        order = Order(
            id=alpaca_order.id,
            symbol=alpaca_order.symbol,
            qty=float(alpaca_order.qty) if alpaca_order.qty else 0,
            side=OrderSide(alpaca_order.side),
            order_type=OrderType(alpaca_order.order_type),
            status=status_map.get(alpaca_order.status, OrderStatus.PENDING),
            limit_price=float(alpaca_order.limit_price) if alpaca_order.limit_price else None,
            stop_price=float(alpaca_order.stop_price) if alpaca_order.stop_price else None,
            filled_qty=float(alpaca_order.filled_qty) if alpaca_order.filled_qty else 0,
            filled_avg_price=float(alpaca_order.filled_avg_price) if alpaca_order.filled_avg_price else None,
            submitted_at=alpaca_order.submitted_at if hasattr(alpaca_order, 'submitted_at') else datetime.now(),
            filled_at=alpaca_order.filled_at if hasattr(alpaca_order, 'filled_at') else None,
            client_order_id=alpaca_order.client_order_id
        )
        
        self._open_orders[order.id] = order
        return order
    
    def __repr__(self):
        return f"AlpacaExecutionClient(mode={'PAPER' if self.paper else 'LIVE'})"


# =========================================================================
# CONVENIENCE FUNCTIONS
# =========================================================================

def create_client(paper: bool = True) -> AlpacaExecutionClient:
    """Create client from environment variables."""
    return AlpacaExecutionClient(paper=paper)


def test_connection() -> bool:
    """Test Alpaca connection."""
    try:
        client = create_client(paper=True)
        account = client.get_account()
        print(f"✅ Connected to Alpaca {'PAPER' if client.paper else 'LIVE'}")
        print(f"   Equity: ${account.equity:,.2f}")
        print(f"   Buying Power: ${account.buying_power:,.2f}")
        print(f"   Portfolio Value: ${account.portfolio_value:,.2f}")
        return True
    except Exception as e:
        print(f"❌ Connection failed: {e}")
        return False


if __name__ == '__main__':
    # Test connection
    test_connection()