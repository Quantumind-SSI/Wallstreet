#!/usr/bin/env python3
"""
Multi-strategy backtesting engine using Alpaca historical market data.

Tests multiple strategy types and parameter combinations across symbols,
ranks by total return, Sharpe, and max drawdown to find winning strategies.
"""

import json
import logging
import math
import os
import sys
from datetime import datetime, timedelta
from itertools import product
from typing import Any, Dict, List, Optional, Tuple

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from backtest import fetch_bars_via_cli, BacktestResult, aggregate_results, trend_follow_strategy
from alpaca_cli import AlpacaCLIClient

logger = logging.getLogger(__name__)


# =============================================================================
# STRATEGY SIGNAL GENERATORS
# =============================================================================

def sma_momentum_signal(bars: List[Dict[str, Any]],
                        lookback: int = 20,
                        threshold_pct: float = 0.02) -> List[Dict[str, Any]]:
    """SMA Momentum: BUY when close > SMA*(1+thresh), SELL when close < SMA*(1-thresh)."""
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
        signals.append({"signal": signal, "price": price, "sma": sma,
                        "timestamp": bars[i].get("t")})
    return signals


def dual_ma_signal(bars: List[Dict[str, Any]],
                   fast: int = 10,
                   slow: int = 30) -> List[Dict[str, Any]]:
    """Dual Moving Average Crossover: BUY when fast crosses above slow."""
    signals = []
    closes = [float(b["c"]) for b in bars if b.get("c") is not None]

    for i in range(len(bars)):
        if i < slow:
            signals.append({"signal": "HOLD", "price": None})
            continue
        fast_ma = sum(closes[i - fast:i]) / fast
        slow_ma = sum(closes[i - slow:i]) / slow
        prev_fast = sum(closes[i - fast - 1:i - 1]) / fast if i > fast else fast_ma
        prev_slow = sum(closes[i - slow - 1:i - 1]) / slow if i > slow else slow_ma

        price = float(bars[i]["c"])
        if prev_fast <= prev_slow and fast_ma > slow_ma:
            signal = "BUY"
        elif prev_fast >= prev_slow and fast_ma < slow_ma:
            signal = "SELL"
        else:
            signal = "HOLD"
        signals.append({"signal": signal, "price": price,
                        "fast_ma": fast_ma, "slow_ma": slow_ma,
                        "timestamp": bars[i].get("t")})
    return signals


def mean_reversion_signal(bars: List[Dict[str, Any]],
                          lookback: int = 20,
                          entry_z: float = 2.0,
                          exit_z: float = 0.0) -> List[Dict[str, Any]]:
    """Mean Reversion: BUY when z-score < -entry_z, SELL when z-score > entry_z."""
    signals = []
    closes = [float(b["c"]) for b in bars if b.get("c") is not None]

    for i in range(len(bars)):
        if i < lookback:
            signals.append({"signal": "HOLD", "price": None})
            continue
        window = closes[i - lookback:i]
        mean = sum(window) / len(window)
        var = sum((x - mean) ** 2 for x in window) / len(window)
        std = math.sqrt(var) if var > 0 else 0.001
        price = float(bars[i]["c"])
        z = (price - mean) / std

        if z < -entry_z:
            signal = "BUY"
        elif z > entry_z:
            signal = "SELL"
        elif abs(z) < exit_z and z != 0:
            # Exit mean-reversion position toward mean
            signal = "HOLD"  # handled by position logic
        else:
            signal = "HOLD"
        signals.append({"signal": signal, "price": price, "z": z,
                        "mean": mean, "timestamp": bars[i].get("t")})
    return signals


def rsi_signal(bars: List[Dict[str, Any]],
               period: int = 14,
               oversold: float = 30.0,
               overbought: float = 70.0) -> List[Dict[str, Any]]:
    """RSI: BUY when RSI < oversold, SELL when RSI > overbought."""
    signals = []
    closes = [float(b["c"]) for b in bars if b.get("c") is not None]

    for i in range(len(bars)):
        if i < period:
            signals.append({"signal": "HOLD", "price": None})
            continue
        window = closes[i - period:i + 1]
        gains = [max(window[j] - window[j - 1], 0) for j in range(1, len(window))]
        losses = [max(window[j - 1] - window[j], 0) for j in range(1, len(window))]
        avg_gain = sum(gains) / len(gains)
        avg_loss = sum(losses) / len(losses)
        if avg_loss == 0:
            rsi = 100.0
        else:
            rs = avg_gain / avg_loss
            rsi = 100 - (100 / (1 + rs))

        price = float(bars[i]["c"])
        if rsi < oversold:
            signal = "BUY"
        elif rsi > overbought:
            signal = "SELL"
        else:
            signal = "HOLD"
        signals.append({"signal": signal, "price": price, "rsi": rsi,
                        "timestamp": bars[i].get("t")})
    return signals


def bollinger_bands_signal(bars: List[Dict[str, Any]],
                           lookback: int = 20,
                           num_std: float = 2.0) -> List[Dict[str, Any]]:
    """Bollinger Bands: BUY when close < lower band, SELL when close > upper band."""
    signals = []
    closes = [float(b["c"]) for b in bars if b.get("c") is not None]

    for i in range(len(bars)):
        if i < lookback:
            signals.append({"signal": "HOLD", "price": None})
            continue
        window = closes[i - lookback:i]
        mean = sum(window) / len(window)
        var = sum((x - mean) ** 2 for x in window) / len(window)
        std = math.sqrt(var)
        upper = mean + num_std * std
        lower = mean - num_std * std
        price = float(bars[i]["c"])

        if price < lower:
            signal = "BUY"
        elif price > upper:
            signal = "SELL"
        else:
            signal = "HOLD"
        signals.append({"signal": signal, "price": price, "upper": upper,
                        "lower": lower, "mean": mean, "timestamp": bars[i].get("t")})
    return signals


def trend_follow_signal(bars: List[Dict[str, Any]],
                        sma_fast: int = 50,
                        sma_slow: int = 200) -> List[Dict[str, Any]]:
    """Trend following: dual-SMA alignment + MACD histogram (see backtest.py)."""
    return trend_follow_strategy(bars, sma_fast=sma_fast, sma_slow=sma_slow)


STRATEGY_MAP = {
    "sma_momentum": sma_momentum_signal,
    "dual_ma": dual_ma_signal,
    "mean_reversion": mean_reversion_signal,
    "rsi": rsi_signal,
    "bollinger": bollinger_bands_signal,
    "trend_follow": trend_follow_signal,
}


# =============================================================================
# BACKTEST EXECUTION (generic, strategy-agnostic)
# =============================================================================

def run_backtest_on_bars(
    bars: List[Dict[str, Any]],
    symbol: str,
    strategy_name: str,
    strategy_params: Dict[str, Any],
    initial_capital: float = 100000.0,
    position_size_pct: float = 0.10,
    timeframe: str = "1Day",
    commission_per_trade: float = 0.0,
    start_invested: bool = False,
    stop_loss_pct: Optional[float] = None,
    take_profit_pct: Optional[float] = None,
    slippage_bps: float = 0.0,
    trade_start: Optional[str] = None,
) -> BacktestResult:
    """
    Run a backtest on an already-fetched list of bars (no re-fetching).

    Execution model:
    - BUY: allocate position_size_pct of capital to long
    - SELL: close position to cash
    - Optional stop-loss and take-profit
    - Only one position at a time
    - slippage_bps: per-side slippage in basis points, charged on the fill
      price of every buy (pay more) and sell (receive less)
    - trade_start: optional date (YYYY-MM-DD); bars before it are used for
      signal warm-up only - no trades are taken - so calendar-window tests
      keep their indicator history without leaking it into P&L
    """
    if not bars:
        result = BacktestResult(symbol, initial_capital)
        logger.warning(f"No bars for {symbol}")
        return result

    signal_fn = STRATEGY_MAP.get(strategy_name)
    if signal_fn is None:
        raise ValueError(f"Unknown strategy: {strategy_name}")

    slippage_frac = slippage_bps / 10000.0 if slippage_bps else 0.0

    signals = signal_fn(bars, **strategy_params)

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

    for i, bar in enumerate(bars):
        price = float(bar["c"])
        signal = signals[i]["signal"] if i < len(signals) else "HOLD"
        timestamp = bar.get("t", "")
        # Bars before trade_start are signal-only (indicator warm-up)
        active = trade_start is None or str(timestamp)[:10] >= trade_start[:10]
        if not active:
            signal = "HOLD"

        # Stop-loss / take-profit check
        if position_qty > 0:
            pnl_pct = (price - position_entry_price) / position_entry_price
            if stop_loss_pct and pnl_pct <= -stop_loss_pct:
                signal = "SELL"
            elif take_profit_pct and pnl_pct >= take_profit_pct:
                signal = "SELL"

        if signal == "BUY" and active and position_qty == 0 and capital > 0:
            trade_value = capital * position_size_pct
            fill_price = price * (1.0 + slippage_frac)
            qty = trade_value / fill_price if fill_price > 0 else 0.0
            commission = commission_per_trade
            capital -= trade_value + commission
            position_qty = qty
            position_entry_price = price
            position_entry_date = timestamp
            trades.append({
                "type": "BUY", "symbol": symbol, "qty": qty, "price": price,
                "timestamp": timestamp, "commission": commission,
                "trade_value": trade_value,
            })

        elif signal == "SELL" and active and position_qty > 0:
            trade_value = position_qty * price * (1.0 - slippage_frac)
            commission = commission_per_trade
            capital += trade_value - commission
            pnl = trade_value - (position_qty * position_entry_price) - (2 * commission_per_trade)
            trades.append({
                "type": "SELL", "symbol": symbol, "qty": position_qty, "price": price,
                "timestamp": timestamp, "commission": commission,
                "trade_value": trade_value, "pnl": pnl,
            })
            position_qty = 0.0
            position_entry_price = 0.0
            position_entry_date = None

        position_value = position_qty * price
        equity = capital + position_value
        equity_curve.append({
            "timestamp": timestamp, "equity": equity,
            "capital": capital, "position_value": position_value, "price": price,
        })
        if prev_equity > 0:
            daily_returns.append((equity - prev_equity) / prev_equity)
        prev_equity = equity

    # Force close at end
    if position_qty > 0:
        last_price = float(bars[-1]["c"])
        trade_value = position_qty * last_price
        commission = commission_per_trade
        capital += trade_value - commission
        pnl = trade_value - (position_qty * position_entry_price) - (2 * commission_per_trade)
        trades.append({
            "type": "SELL (forced)", "symbol": symbol, "qty": position_qty,
            "price": last_price, "timestamp": bars[-1].get("t", ""),
            "commission": commission, "trade_value": trade_value, "pnl": pnl,
        })
        equity_curve[-1]["equity"] = capital
        equity_curve[-1]["position_value"] = 0.0

    result = BacktestResult(symbol, initial_capital)
    result.final_capital = capital
    result.total_return_dollars = capital - initial_capital
    result.total_return_pct = (capital / initial_capital - 1) * 100 if initial_capital > 0 else 0
    result.num_trades = len([t for t in trades if t["type"] == "BUY"])
    result.equity_curve = equity_curve
    result.trades = trades
    result.daily_returns = daily_returns

    sell_trades = [t for t in trades if t["type"].startswith("SELL") and "pnl" in t]
    if sell_trades:
        wins = [t for t in sell_trades if t["pnl"] > 0]
        result.num_wins = len(wins)
        result.num_losses = len(sell_trades) - len(wins)
        result.win_rate_pct = (len(wins) / len(sell_trades)) * 100

    if daily_returns:
        mean_r = sum(daily_returns) / len(daily_returns)
        if len(daily_returns) > 1:
            var = sum((r - mean_r) ** 2 for r in daily_returns) / (len(daily_returns) - 1)
            std = math.sqrt(var)
            if std > 0:
                result.sharpe_ratio = (mean_r / std) * math.sqrt(252)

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


def run_strategy_backtest(client: AlpacaCLIClient, symbol: str,
                          start: str, end: str,
                          strategy_name: str,
                          strategy_params: Dict[str, Any],
                          initial_capital: float = 100000.0,
                          position_size_pct: float = 0.10,
                          timeframe: str = "1Day",
                          commission_per_trade: float = 0.0,
                          start_invested: bool = False,
                          stop_loss_pct: Optional[float] = None,
                          take_profit_pct: Optional[float] = None) -> BacktestResult:
    """
    Run a backtest with any strategy generator.

    Execution model:
    - BUY: allocate position_size_pct of capital to long
    - SELL: close position to cash
    - Optional stop-loss and take-profit
    - Only one position at a time
    """
    bars = fetch_bars_via_cli(client, symbol, start, end, timeframe=timeframe, limit=2000)

    return run_backtest_on_bars(
        bars=bars,
        symbol=symbol,
        strategy_name=strategy_name,
        strategy_params=strategy_params,
        initial_capital=initial_capital,
        position_size_pct=position_size_pct,
        timeframe=timeframe,
        commission_per_trade=commission_per_trade,
        start_invested=start_invested,
        stop_loss_pct=stop_loss_pct,
        take_profit_pct=take_profit_pct,
    )


# =============================================================================
# PARAMETER SWEEP
# =============================================================================

STRATEGY_PARAM_GRIDS = {
    "sma_momentum": {
        "lookback": [10, 20, 50],
        "threshold_pct": [0.005, 0.01, 0.02, 0.03],
    },
    "dual_ma": {
        "fast": [5, 10, 20],
        "slow": [20, 50, 100],
    },
    "mean_reversion": {
        "lookback": [10, 20, 50],
        "entry_z": [1.5, 2.0, 2.5],
        "exit_z": [0.0, 0.5],
    },
    "rsi": {
        "period": [10, 14, 21],
        "oversold": [25.0, 30.0, 35.0],
        "overbought": [65.0, 70.0, 75.0],
    },
    "bollinger": {
        "lookback": [10, 20, 50],
        "num_std": [1.5, 2.0, 2.5],
    },
}


def param_combinations(param_grid: Dict[str, List[Any]]) -> List[Dict[str, Any]]:
    """Generate all parameter combinations from a grid."""
    keys = list(param_grid.keys())
    values = list(param_grid.values())
    combos = []
    for combo in product(*values):
        combos.append(dict(zip(keys, combo)))
    return combos


def sweep_strategy(client: AlpacaCLIClient, symbol: str,
                   start: str, end: str,
                   strategy_name: str,
                   initial_capital: float = 100000.0,
                   position_size_pct: float = 0.10,
                   timeframe: str = "1Day",
                   top_n: int = 10) -> List[Tuple[Dict[str, Any], BacktestResult]]:
    """
    Run parameter sweep for a strategy on a symbol.
    Returns list of (params, result) sorted by total return desc.
    """
    grid = STRATEGY_PARAM_GRIDS.get(strategy_name)
    if grid is None:
        raise ValueError(f"No param grid for strategy: {strategy_name}")

    combos = param_combinations(grid)
    results = []

    for params in combos:
        result = run_strategy_backtest(
            client, symbol, start, end,
            strategy_name=strategy_name,
            strategy_params=params,
            initial_capital=initial_capital,
            position_size_pct=position_size_pct,
            timeframe=timeframe,
        )
        results.append((params, result))

    # Sort by total return desc
    results.sort(key=lambda x: x[1].total_return_pct, reverse=True)
    return results[:top_n]


def sweep_multi_symbol(client: AlpacaCLIClient, symbols: List[str],
                       start: str, end: str,
                       strategy_name: str,
                       initial_capital: float = 100000.0,
                       timeframe: str = "1Day",
                       top_n: int = 10) -> Dict[str, List[Tuple[Dict[str, Any], BacktestResult]]]:
    """Sweep a strategy across multiple symbols."""
    all_results = {}
    for symbol in symbols:
        logger.info(f"Sweeping {strategy_name} on {symbol}...")
        all_results[symbol] = sweep_strategy(
            client, symbol, start, end, strategy_name,
            initial_capital=initial_capital,
            timeframe=timeframe, top_n=top_n,
        )
    return all_results


# =============================================================================
# PORTFOLIO BACKTEST (equal-weight combo of strategies)
# =============================================================================

def run_portfolio_backtest(client: AlpacaCLIClient, symbols: List[str],
                           start: str, end: str,
                           strategy_name: str,
                           strategy_params: Dict[str, Any],
                           initial_capital: float = 100000.0,
                           timeframe: str = "1Day") -> Dict[str, Any]:
    """Run equal-weight portfolio backtest across symbols with one strategy."""
    per_symbol_capital = initial_capital / len(symbols) if symbols else initial_capital
    results = {}
    for symbol in symbols:
        r = run_strategy_backtest(
            client, symbol, start, end,
            strategy_name=strategy_name,
            strategy_params=strategy_params,
            initial_capital=per_symbol_capital,
            timeframe=timeframe,
        )
        results[symbol.upper()] = r
    return aggregate_results(results, initial_capital)


# =============================================================================
# REPORTING
# =============================================================================

def print_sweep_results(sweep: List[Tuple[Dict[str, Any], BacktestResult]],
                        symbol: str, strategy_name: str):
    """Print top parameter sweep results."""
    print(f"\n{'='*70}")
    print(f"STRATEGY: {strategy_name} | SYMBOL: {symbol}")
    print(f"{'='*70}")
    print(f"{'Rank':<6} {'Return %':>10} {'Sharpe':>8} {'MaxDD %':>9} {'Trades':>7} {'Win%':>7}  Params")
    print("-" * 70)
    for rank, (params, result) in enumerate(sweep, 1):
        params_str = ", ".join(f"{k}={v}" for k, v in params.items())
        print(f"{rank:<6} {result.total_return_pct:>9.2f}% {result.sharpe_ratio:>7.2f} "
              f"{result.max_drawdown_pct:>8.2f}% {result.num_trades:>6} "
              f"{result.win_rate_pct:>6.1f}%  {params_str}")


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Multi-strategy backtest sweep")
    parser.add_argument("--symbols", nargs="+", default=["SPY", "TLT", "GLD", "QQQ", "IWM"])
    parser.add_argument("--start", default="2026-09-01")
    parser.add_argument("--end", default="2026-11-27")
    parser.add_argument("--capital", type=float, default=100000.0)
    parser.add_argument("--strategy", choices=list(STRATEGY_MAP.keys()), default=None)
    parser.add_argument("--sweep", action="store_true", help="Run parameter sweep")
    parser.add_argument("--top-n", type=int, default=10)
    args = parser.parse_args()

    logging.basicConfig(level=logging.WARNING)
    client = AlpacaCLIClient(paper=True)

    if args.sweep:
        for strategy_name in STRATEGY_MAP:
            for symbol in args.symbols:
                sweep = sweep_strategy(client, symbol, args.start, args.end,
                                       strategy_name, args.capital, top_n=args.top_n)
                print_sweep_results(sweep, symbol, strategy_name)
    else:
        strategy_name = args.strategy or "sma_momentum"
        agg = run_portfolio_backtest(client, args.symbols, args.start, args.end,
                                     strategy_name, {}, args.capital)
        print(f"\n=== Portfolio Backtest: {strategy_name} ===")
        for k, v in agg.items():
            if k != "symbols":
                print(f"  {k}: {v}")
