#!/usr/bin/env python3
"""
Backtesting engine using Alpaca historical market data (via alpaca_cli.py).

Fetches historical bars from Alpaca CLI (IEX feed for free tier), runs strategy
signals against historical data, simulates portfolio execution, and reports
performance metrics (total return, Sharpe, max drawdown, win rate).
"""

import json
import logging
import math
import os
import sys
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from alpaca_cli import AlpacaCLIClient
from alpaca.data.timeframe import TimeFrame, TimeFrameUnit

logger = logging.getLogger(__name__)


class BacktestResult:
    """Container for backtest performance metrics."""

    def __init__(self, symbol: str, initial_capital: float):
        self.symbol = symbol
        self.initial_capital = initial_capital
        self.final_capital = initial_capital
        self.total_return_pct = 0.0
        self.total_return_dollars = 0.0
        self.sharpe_ratio = 0.0
        self.max_drawdown_pct = 0.0
        self.win_rate_pct = 0.0
        self.num_trades = 0
        self.num_wins = 0
        self.num_losses = 0
        self.equity_curve: List[Dict[str, Any]] = []
        self.trades: List[Dict[str, Any]] = []
        self.daily_returns: List[float] = []


def fetch_bars_via_cli(client: AlpacaCLIClient, symbol: str,
                       start: str, end: str,
                       timeframe: str = "1Day",
                       limit: int = 1000) -> List[Dict[str, Any]]:
    """
    Fetch historical bars for a symbol via the Alpaca CLI.

    Returns list of dicts with keys: t, o, h, l, c, v, vw, n.
    Sorted ascending by time.
    """
    # Convert timeframe string to TimeFrame enum for SDK client;
    # CLI client accepts string directly.
    tf_map = {
        '1m': TimeFrame(1, TimeFrameUnit.Minute),
        '5m': TimeFrame(5, TimeFrameUnit.Minute),
        '15m': TimeFrame(15, TimeFrameUnit.Minute),
        '1h': TimeFrame(1, TimeFrameUnit.Hour),
        '1d': TimeFrame.Day,
    }
    tf = tf_map.get(timeframe.lower(), TimeFrame.Day)
    # If client is SDK AlpacaExecutionClient, pass TimeFrame enum;
    # if CLI-backed AlpacaCLIClient, pass string.
    from alpaca_client import AlpacaExecutionClient
    if isinstance(client, AlpacaExecutionClient):
        timeframe_arg = tf
    else:
        timeframe_arg = timeframe

    data = client.get_bars(
        [symbol],
        timeframe=timeframe_arg,
        start=start,
        end=end,
        limit=limit,
    )
    raw = data.get(symbol.upper(), [])
    bars = []
    if hasattr(raw, 'iterrows'):
        # SDK client returns a DataFrame
        for _, row in raw.iterrows():
            bars.append({
                't': str(row.name),
                'o': float(row.get('open', 0)) if 'open' in row.index else float(row.get('o', 0)),
                'h': float(row.get('high', 0)) if 'high' in row.index else float(row.get('h', 0)),
                'l': float(row.get('low', 0)) if 'low' in row.index else float(row.get('l', 0)),
                'c': float(row.get('close', 0)) if 'close' in row.index else float(row.get('c', 0)),
                'v': float(row.get('volume', 0)) if 'volume' in row.index else float(row.get('v', 0)),
                'vw': float(row.get('vwap', 0)) if 'vwap' in row.index else float(row.get('vw', 0)),
                'n': int(row.get('num_trades', 0)) if 'num_trades' in row.index else int(row.get('n', 0)),
            })
    else:
        # CLI client returns list of dicts
        bars = list(raw) if raw else []
    # Sort ascending by timestamp
    bars.sort(key=lambda b: b.get("t", ""))
    return bars


def _ema_series(values: List[float], span: int) -> List[Optional[float]]:
    """
    EMA series aligned to input indices; None until `span` values are available.
    Seeded with the SMA of the first `span` values (standard convention).
    """
    out: List[Optional[float]] = [None] * len(values)
    if len(values) < span or span <= 0:
        return out
    alpha = 2.0 / (span + 1.0)
    ema = sum(values[:span]) / span
    out[span - 1] = ema
    for i in range(span, len(values)):
        ema = alpha * values[i] + (1.0 - alpha) * ema
        out[i] = ema
    return out


def macd_hist_series(closes: List[float],
                     fast: int = 12, slow: int = 26,
                     signal_span: int = 9) -> List[Optional[float]]:
    """
    MACD histogram series aligned to input indices (None during warm-up).
    hist = EMA(fast) - EMA(slow) - EMA(signal_span) of the MACD line.
    """
    ema_fast = _ema_series(closes, fast)
    ema_slow = _ema_series(closes, slow)
    macd: List[Optional[float]] = [None] * len(closes)
    for i in range(len(closes)):
        if ema_fast[i] is not None and ema_slow[i] is not None:
            macd[i] = ema_fast[i] - ema_slow[i]

    hist: List[Optional[float]] = [None] * len(closes)
    start = slow - 1
    if start < 0 or len(closes) <= start:
        return hist
    macd_values = [m for m in macd[start:] if m is not None]
    signal_values = _ema_series(macd_values, signal_span)
    for j, sig in enumerate(signal_values):
        idx = start + j
        if sig is not None and macd[idx] is not None:
            hist[idx] = macd[idx] - sig
    return hist


def trend_follow_strategy(bars: List[Dict[str, Any]],
                          sma_fast: int = 50,
                          sma_slow: int = 200) -> List[Dict[str, Any]]:
    """
    Trend-following strategy on historical bars (mirrors
    strategy_technical_trend_follow in technical_strategies.py).

    Long:  close > SMA(fast) > SMA(slow) AND MACD histogram > 0 and rising
    Short: close < SMA(fast) < SMA(slow) AND MACD histogram < 0 and falling
    HOLD:  otherwise (no aligned trend -> no new position)

    Returns list of signal dicts aligned with bars (same length).
    """
    closes = [float(b["c"]) for b in bars if b.get("c") is not None]
    warmup = max(sma_slow, 26 + 9)
    hist = macd_hist_series(closes)

    signals = []
    for i in range(len(bars)):
        if i < warmup or len(closes) <= i:
            signals.append({"signal": "HOLD", "price": None})
            continue

        price = closes[i]
        sma_f = sum(closes[i - sma_fast:i]) / sma_fast
        sma_s = sum(closes[i - sma_slow:i]) / sma_slow
        h = hist[i]
        h_prev = hist[i - 1] if i > 0 else None

        signal = "HOLD"
        if h is not None and h_prev is not None:
            if price > sma_f > sma_s and h > 0 and h_prev < h:
                signal = "BUY"
            elif price < sma_f < sma_s and h < 0 and h_prev > h:
                signal = "SELL"

        signals.append({
            "signal": signal,
            "price": price,
            "sma_fast": sma_f,
            "sma_slow": sma_s,
            "macd_hist": h,
            "timestamp": bars[i].get("t"),
        })

    return signals


def simple_momentum_strategy(bars: List[Dict[str, Any]],
                             lookback: int = 20,
                             threshold_pct: float = 0.02) -> List[Dict[str, Any]]:
    """
    Simple momentum strategy on historical bars.

    Signal: BUY when close > lookback SMA * (1 + threshold)
            SELL when close < lookback SMA * (1 - threshold)
            HOLD otherwise

    Returns list of signal dicts aligned with bars (same length).
    """
    signals = []
    closes = [float(b["c"]) for b in bars if b.get("c") is not None]

    for i in range(len(bars)):
        if i < lookback:
            signals.append({"signal": "HOLD", "price": None})
            continue

        window = closes[i - lookback:i]
        sma = sum(window) / len(window)
        price = float(bars[i]["c"])

        if price > sma * (1 + threshold_pct):
            signal = "BUY"
        elif price < sma * (1 - threshold_pct):
            signal = "SELL"
        else:
            signal = "HOLD"

        signals.append({
            "signal": signal,
            "price": price,
            "sma": sma,
            "timestamp": bars[i].get("t"),
        })

    return signals


STRATEGY_SIGNAL_FUNCS: Dict[str, Any] = {
    "momentum": simple_momentum_strategy,
    "trend": trend_follow_strategy,
}


def run_backtest(client: AlpacaCLIClient, symbol: str,
                 start: str, end: str,
                 initial_capital: float = 100000.0,
                 position_size_pct: float = 0.10,
                 timeframe: str = "1Day",
                 lookback: int = 20,
                 threshold_pct: float = 0.02,
                 commission_per_trade: float = 0.0,
                 start_invested: bool = False,
                 strategy: str = "momentum",
                 bars: Optional[List[Dict[str, Any]]] = None,
                 trade_start: Optional[str] = None) -> BacktestResult:
    """
    Run a backtest for a single symbol using Alpaca historical bars.

    Execution model:
    - On BUY signal: allocate position_size_pct of current capital to long
    - On SELL signal: close position to cash
    - Only one position at a time
    - Commissions deducted per trade

    Args:
        strategy: Signal function to use - "momentum" (SMA) or "trend"
            (dual-SMA + MACD alignment).
        bars: Optional pre-fetched bars; when provided the fetch is skipped
            (lets callers warm up indicators before the traded window).
        trade_start: Optional date (YYYY-MM-DD). Bars before this date are used
            for signal computation only - no trades are taken - which keeps
            out-of-sample runs honest without losing indicator warm-up.
    """
    strategy_key = (strategy or "momentum").lower()
    if strategy_key not in STRATEGY_SIGNAL_FUNCS:
        raise ValueError(
            f"Unknown strategy '{strategy}'. Choose from: {sorted(STRATEGY_SIGNAL_FUNCS)}"
        )

    if bars is None:
        bars = fetch_bars_via_cli(client, symbol, start, end, timeframe=timeframe, limit=1000)

    if not bars:
        result = BacktestResult(symbol, initial_capital)
        logger.warning(f"No bars returned for {symbol} from {start} to {end}")
        return result

    if strategy_key == "trend":
        signals = trend_follow_strategy(bars)
    else:
        signals = simple_momentum_strategy(bars, lookback=lookback, threshold_pct=threshold_pct)

    capital = initial_capital
    position_qty = 0.0
    position_entry_price = 0.0
    position_entry_date = None

    equity_curve = []
    trades = []
    daily_returns = []
    prev_equity = initial_capital

    # Optionally start fully invested in the symbol
    first_bar_active = trade_start is None or str(bars[0].get("t", ""))[:10] >= trade_start[:10]
    if start_invested and bars and first_bar_active:
        first_price = float(bars[0]["c"])
        position_qty = initial_capital / first_price
        capital = 0.0
        position_entry_price = first_price
        position_entry_date = bars[0].get("t", "")
        trades.append({
            "type": "BUY (initial)",
            "symbol": symbol,
            "qty": position_qty,
            "price": first_price,
            "timestamp": position_entry_date,
            "commission": commission_per_trade,
            "trade_value": initial_capital,
        })
        prev_equity = initial_capital
    prev_equity = initial_capital

    for i, bar in enumerate(bars):
        price = float(bar["c"])
        signal = signals[i]["signal"] if i < len(signals) else "HOLD"
        timestamp = bar.get("t", "")
        # Bars before trade_start are signal-only (indicator warm-up)
        active = trade_start is None or str(timestamp)[:10] >= trade_start[:10]

        # Execute signals
        if signal == "BUY" and active and position_qty == 0 and capital > 0:
            # Enter long position
            trade_value = capital * position_size_pct
            qty = trade_value / price
            commission = commission_per_trade
            capital -= trade_value + commission
            position_qty = qty
            position_entry_price = price
            position_entry_date = timestamp

            trades.append({
                "type": "BUY",
                "symbol": symbol,
                "qty": qty,
                "price": price,
                "timestamp": timestamp,
                "commission": commission,
                "trade_value": trade_value,
            })

        elif signal == "SELL" and active and position_qty > 0:
            # Exit long position
            trade_value = position_qty * price
            commission = commission_per_trade
            capital += trade_value - commission
            pnl = trade_value - (position_qty * position_entry_price) - (2 * commission_per_trade)
            trades.append({
                "type": "SELL",
                "symbol": symbol,
                "qty": position_qty,
                "price": price,
                "timestamp": timestamp,
                "commission": commission,
                "trade_value": trade_value,
                "pnl": pnl,
            })
            position_qty = 0.0
            position_entry_price = 0.0
            position_entry_date = None

        # Calculate current equity
        position_value = position_qty * price
        equity = capital + position_value
        equity_curve.append({
            "timestamp": timestamp,
            "equity": equity,
            "capital": capital,
            "position_value": position_value,
            "price": price,
        })

        # Daily return
        if prev_equity > 0:
            daily_return = (equity - prev_equity) / prev_equity
            daily_returns.append(daily_return)
        prev_equity = equity

    # Close any open position at end
    if position_qty > 0:
        last_price = float(bars[-1]["c"])
        trade_value = position_qty * last_price
        commission = commission_per_trade
        capital += trade_value - commission
        pnl = trade_value - (position_qty * position_entry_price) - (2 * commission_per_trade)
        trades.append({
            "type": "SELL (forced close)",
            "symbol": symbol,
            "qty": position_qty,
            "price": last_price,
            "timestamp": bars[-1].get("t", ""),
            "commission": commission,
            "trade_value": trade_value,
            "pnl": pnl,
        })
        position_qty = 0.0
        equity = capital
        equity_curve[-1]["equity"] = equity
        equity_curve[-1]["capital"] = capital
        equity_curve[-1]["position_value"] = 0.0

    # Compute metrics
    result = BacktestResult(symbol, initial_capital)
    result.final_capital = capital
    result.total_return_dollars = capital - initial_capital
    result.total_return_pct = (capital / initial_capital - 1) * 100 if initial_capital > 0 else 0
    result.num_trades = len([t for t in trades if t["type"] == "BUY"])
    result.equity_curve = equity_curve
    result.trades = trades
    result.daily_returns = daily_returns

    # Win rate
    sell_trades = [t for t in trades if t["type"].startswith("SELL") and "pnl" in t]
    if sell_trades:
        wins = [t for t in sell_trades if t["pnl"] > 0]
        result.num_wins = len(wins)
        result.num_losses = len(sell_trades) - len(wins)
        result.win_rate_pct = (len(wins) / len(sell_trades)) * 100

    # Sharpe ratio (annualized, assuming daily returns)
    if daily_returns:
        mean_return = sum(daily_returns) / len(daily_returns)
        if len(daily_returns) > 1:
            variance = sum((r - mean_return) ** 2 for r in daily_returns) / (len(daily_returns) - 1)
            std_dev = math.sqrt(variance)
            if std_dev > 0:
                # Annualize: sqrt(252) for daily
                result.sharpe_ratio = (mean_return / std_dev) * math.sqrt(252)

    # Max drawdown
    peak = initial_capital
    max_dd = 0.0
    for point in equity_curve:
        eq = point["equity"]
        if eq > peak:
            peak = eq
        dd = (peak - eq) / peak * 100 if peak > 0 else 0
        if dd > max_dd:
            max_dd = dd
    result.max_drawdown_pct = max_dd

    return result


def run_multi_symbol_backtest(client: AlpacaCLIClient, symbols: List[str],
                              start: str, end: str,
                              initial_capital: float = 100000.0,
                              **kwargs) -> Dict[str, BacktestResult]:
    """Run backtests for multiple symbols and return results dict."""
    results = {}
    per_symbol_capital = initial_capital / len(symbols) if symbols else initial_capital

    for symbol in symbols:
        logger.info(f"Running backtest for {symbol}...")
        result = run_backtest(
            client, symbol, start, end,
            initial_capital=per_symbol_capital,
            **kwargs,
        )
        results[symbol.upper()] = result

    return results


def aggregate_results(results: Dict[str, BacktestResult],
                      initial_capital: float) -> Dict[str, Any]:
    """Aggregate multi-symbol backtest results into portfolio-level metrics."""
    if not results:
        return {}

    total_final = sum(r.final_capital for r in results.values())
    total_return_pct = (total_final / initial_capital - 1) * 100 if initial_capital > 0 else 0

    avg_sharpe = sum(r.sharpe_ratio for r in results.values()) / len(results)
    max_dd = max(r.max_drawdown_pct for r in results.values())

    total_trades = sum(r.num_trades for r in results.values())
    total_wins = sum(r.num_wins for r in results.values())
    overall_win_rate = (total_wins / total_trades * 100) if total_trades > 0 else 0

    return {
        "num_symbols": len(results),
        "initial_capital": initial_capital,
        "final_capital": total_final,
        "total_return_pct": total_return_pct,
        "total_return_dollars": total_final - initial_capital,
        "avg_sharpe_ratio": avg_sharpe,
        "max_drawdown_pct": max_dd,
        "total_trades": total_trades,
        "overall_win_rate_pct": overall_win_rate,
        "symbols": {
            sym: {
                "final_capital": r.final_capital,
                "total_return_pct": r.total_return_pct,
                "sharpe_ratio": r.sharpe_ratio,
                "max_drawdown_pct": r.max_drawdown_pct,
                "num_trades": r.num_trades,
                "win_rate_pct": r.win_rate_pct,
            }
            for sym, r in results.items()
        },
    }


# =============================================================================
# CLI INTEGRATION HELPERS
# =============================================================================

def format_result_table(result: BacktestResult) -> List[List[str]]:
    """Format a single backtest result as table rows."""
    return [
        ["Symbol", result.symbol],
        ["Initial Capital", f"${result.initial_capital:,.2f}"],
        ["Final Capital", f"${result.final_capital:,.2f}"],
        ["Total Return", f"{result.total_return_pct:+.2f}% (${result.total_return_dollars:+,.2f})"],
        ["Sharpe Ratio", f"{result.sharpe_ratio:.2f}"],
        ["Max Drawdown", f"{result.max_drawdown_pct:.2f}%"],
        ["Trades", str(result.num_trades)],
        ["Wins", str(result.num_wins)],
        ["Losses", str(result.num_losses)],
        ["Win Rate", f"{result.win_rate_pct:.1f}%"],
    ]


def print_result(result: BacktestResult, console=None):
    """Print a single backtest result."""
    if console:
        from rich.table import Table
        from rich.panel import Panel

        table = Table(title=f"Backtest Results: {result.symbol}")
        table.add_column("Metric", style="cyan")
        table.add_column("Value", style="green")

        for row in format_result_table(result):
            table.add_row(row[0], row[1])

        console.print(Panel.fit(table, title=f"Backtest: {result.symbol}", border_style="blue"))
    else:
        print(f"\n=== Backtest Results: {result.symbol} ===")
        for row in format_result_table(result):
            print(f"  {row[0]}: {row[1]}")


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Alpaca backtesting engine")
    parser.add_argument("--symbol", required=True, help="Symbol to backtest")
    parser.add_argument("--start", required=True, help="Start date (YYYY-MM-DD)")
    parser.add_argument("--end", required=True, help="End date (YYYY-MM-DD)")
    parser.add_argument("--capital", type=float, default=100000.0, help="Initial capital")
    parser.add_argument("--lookback", type=int, default=20, help="SMA lookback period")
    parser.add_argument("--threshold", type=float, default=0.02, help="Signal threshold (decimal)")
    parser.add_argument("--timeframe", default="1Day", help="Bar timeframe")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO)

    client = AlpacaCLIClient(paper=True)
    result = run_backtest(
        client, args.symbol, args.start, args.end,
        initial_capital=args.capital,
        lookback=args.lookback,
        threshold_pct=args.threshold,
        timeframe=args.timeframe,
    )
    print_result(result)
