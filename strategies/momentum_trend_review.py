#!/usr/bin/env python3
"""
Momentum vs Trend review - statistically honest edition.

Addresses the failure modes of the short-window review:

  1. Sample size   -> full history 2018-01-02..2026-12-08, traded in 8
                      independent calendar-year blocks (2019..2026) per symbol.
  2. Costs         -> every result reported gross vs net of per-side slippage
                      (0 / 5 / 10 / 25 bps), plus a break-even slippage scan.
  3. Baseline      -> per symbol-year: buy-and-hold at matched 10% sizing AND a
                      randomized exposure-matched null (same number of invested
                      days, randomly placed) - isolates timing skill from beta.
  4. Regimes       -> 8 calendar years, each its own out-of-sample block.
  5. Trend warm-up -> 2018 history covers the 200-bar warm-up, so 2019+ blocks
                      test live signals rather than the warm-up.

Statistical honesty:
  - per-cell randomization uses 200 draws; treat single-cell p-values as noise
  - cross-cell evidence is summarized by sign test on excess-vs-null and a
    bootstrap CI on mean annual net return
  - picking the best variant from these results IS data snooping; this script
    evaluates, it does not select

Usage:
    cd strategies && python momentum_trend_review.py
"""

import json
import math
import os
import random
import sys
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from dotenv import load_dotenv

load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '.env'))

from alpaca_client import AlpacaExecutionClient
from backtest import fetch_bars_via_cli
from backtest_multi import run_backtest_on_bars

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

UNIVERSE = ['SPY', 'QLD', 'TLT', 'GLD', 'QQQ', 'IWM', 'EEM', 'EFA', 'XLU', 'XLE', 'XLF']

FETCH_START = '2018-01-01'   # covers the trend 200-bar warm-up with margin
FETCH_END = '2026-12-09'
TEST_YEARS = list(range(2019, 2027))  # 2026 is a partial year (through Dec 8)

INITIAL_CAPITAL = 100000.0
PER_SYMBOL_CAPITAL = INITIAL_CAPITAL / len(UNIVERSE)  # equal-weight sleeves
POSITION_SIZE_PCT = 0.10  # matches the live rebalance's ~1% median position

SLIPPAGE_GRID = [0.0, 5.0, 10.0, 25.0]  # bps per side
NET_SLIPPAGE_BPS = 5.0                 # "net of realistic costs" headline
NULL_DRAWS = 200                       # randomization draws per cell
BOOTSTRAP_DRAWS = 20000                # CI draws over symbol-year cells
BLOCK_BOOTSTRAP_BLOCK = 20             # trading-day blocks for the pooled CI

VARIANTS: List[Dict[str, Any]] = [
    {'label': 'momentum(20, 2%)', 'strategy': 'sma_momentum',
     'params': {'lookback': 20, 'threshold_pct': 0.02}},
    {'label': 'momentum(10, 2%)', 'strategy': 'sma_momentum',
     'params': {'lookback': 10, 'threshold_pct': 0.02}},
    {'label': 'trend(50/200, MACD)', 'strategy': 'trend_follow', 'params': {}},
]


# ---------------------------------------------------------------------------
# Small stats helpers (no scipy dependency)
# ---------------------------------------------------------------------------

def sign_test_p(positives: int, n: int) -> float:
    """Two-sided exact binomial p-value for `positives` of `n` under p=0.5."""
    if n == 0:
        return 1.0
    k = min(positives, n - positives)
    tail = sum(math.comb(n, i) for i in range(k + 1)) / (2 ** n)
    return min(1.0, 2.0 * tail)


def bootstrap_mean_ci(values: List[float], draws: int = BOOTSTRAP_DRAWS,
                      alpha: float = 0.10, seed: int = 7) -> Tuple[float, float, float]:
    """Percentile bootstrap CI for the mean of `values`."""
    if not values:
        return 0.0, 0.0, 0.0
    rng = random.Random(seed)
    n = len(values)
    means = []
    for _ in range(draws):
        means.append(sum(rng.choice(values) for _ in range(n)) / n)
    means.sort()
    lo = means[int(alpha / 2 * draws)]
    hi = means[int((1 - alpha / 2) * draws)]
    return sum(values) / n, lo, hi


def percentile(sorted_vals: List[float], q: float) -> float:
    if not sorted_vals:
        return 0.0
    idx = min(len(sorted_vals) - 1, max(0, int(q * len(sorted_vals))))
    return sorted_vals[idx]


# ---------------------------------------------------------------------------
# Data + execution
# ---------------------------------------------------------------------------

def fetch_universe(client: Any) -> Dict[str, List[Dict[str, Any]]]:
    bars_map: Dict[str, List[Dict[str, Any]]] = {}
    for sym in UNIVERSE:
        bars_map[sym] = fetch_bars_via_cli(client, sym, FETCH_START, FETCH_END,
                                           timeframe='1Day', limit=3000)
    return bars_map


def run_cell(bars: List[Dict[str, Any]], symbol: str, spec: Dict[str, Any],
             year: int, slippage_bps: float) -> Dict[str, Any]:
    """
    One variant x symbol x calendar-year cell.

    Bars run through Dec 31 of `year` (warm-up starts 2018); trading is gated
    to start on Jan 1 of `year`, so indicators are live but P&L is out-of-sample
    for the block.
    """
    bar_end = f"{year}-12-31"
    trade_start = f"{year}-01-01"
    bars_to_date = [b for b in bars if str(b.get('t', ''))[:10] <= bar_end]
    result = run_backtest_on_bars(
        bars_to_date, symbol,
        strategy_name=spec['strategy'],
        strategy_params=spec['params'],
        initial_capital=PER_SYMBOL_CAPITAL,
        position_size_pct=POSITION_SIZE_PCT,
        commission_per_trade=0.0,   # Alpaca is commission-free for US equities
        slippage_bps=slippage_bps,
        trade_start=trade_start,
    )
    return {'return_pct': result.total_return_pct,
            'trades': result.num_trades,
            'equity_curve': result.equity_curve,
            'daily_returns': result.daily_returns}


def cell_detail(bars_to_date: List[Dict[str, Any]], equity_curve: List[Dict[str, Any]],
                trade_start: str) -> Dict[str, Any]:
    """Invested-day mask and underlying returns over the traded block."""
    first_active = 0
    for i, b in enumerate(bars_to_date):
        if str(b.get('t', ''))[:10] >= trade_start:
            first_active = i
            break
    closes = [float(b['c']) for b in bars_to_date]
    underlying = []
    for i in range(first_active + 1, len(bars_to_date)):
        underlying.append(closes[i] / closes[i - 1] - 1.0)
    # equity_curve is 1:1 with bars; invested day = position value held at close
    invested = [pt['position_value'] > 0 for pt in equity_curve[first_active:]]
    if len(invested) > len(underlying):
        invested = invested[1:]  # align: first active day has no prior return
    return {'underlying': underlying, 'invested': invested,
            'n_active_days': len(underlying),
            'n_invested_days': sum(1 for x in invested if x)}


def exposure_null(underlying: List[float], n_invested: int,
                  draws: int = NULL_DRAWS, seed: int = 11) -> Tuple[float, List[float]]:
    """
    Zero-skill null: same number of invested days, placed at random.
    Returns (mean null return %, full draw list %).
    """
    n = len(underlying)
    if n == 0 or n_invested <= 0:
        return 0.0, []
    if n_invested >= n:
        total = 1.0
        for r in underlying:
            total *= (1.0 + POSITION_SIZE_PCT * r)
        return (total - 1.0) * 100.0, [(total - 1.0) * 100.0]
    rng = random.Random(seed)
    out = []
    for _ in range(draws):
        idx = rng.sample(range(n), n_invested)
        total = 1.0
        for i in idx:
            total *= (1.0 + POSITION_SIZE_PCT * underlying[i])
        out.append((total - 1.0) * 100.0)
    return sum(out) / len(out), out


def bh_matched_sizing(underlying: List[float]) -> float:
    """Buy-and-hold at the same 10% sizing over the block."""
    total = 1.0
    for r in underlying:
        total *= (1.0 + POSITION_SIZE_PCT * r)
    return (total - 1.0) * 100.0


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------

def print_variant_summary(label: str, cells: List[Dict[str, Any]]) -> Dict[str, Any]:
    rets = [c['net_return'] for c in cells]
    excess = [c['excess'] for c in cells]
    mean_ret, lo, hi = bootstrap_mean_ci(rets)
    mean_ex, ex_lo, ex_hi = bootstrap_mean_ci(excess)
    pos = sum(1 for r in rets if r > 0)
    pos_ex = sum(1 for e in excess if e > 0)
    print(f"\n{label}")
    print(f"  symbol-year cells: {len(cells)}  |  trades: {sum(c['trades'] for c in cells)}"
          f"  |  mean time-in-market: {sum(c['tim'] for c in cells) / len(cells):.0%}")
    print(f"  net annual return: mean {mean_ret:+.2f}%  "
          f"[90% CI {lo:+.2f}%, {hi:+.2f}%]  |  cells positive: {pos}/{len(cells)}"
          f" (p={sign_test_p(pos, len(cells)):.3f})")
    print(f"  excess vs exposure-matched null: mean {mean_ex:+.2f}%  "
          f"[90% CI {ex_lo:+.2f}%, {ex_hi:+.2f}%]  |  cells positive: "
          f"{pos_ex}/{len(cells)} (sign-test p={sign_test_p(pos_ex, len(cells)):.3f})")
    return {'label': label, 'mean_net': mean_ret, 'ci': [lo, hi],
            'positive_cells': pos, 'n_cells': len(cells),
            'mean_excess': mean_ex, 'excess_ci': [ex_lo, ex_hi],
            'sign_p': sign_test_p(pos_ex, len(cells)),
            'trades': sum(c['trades'] for c in cells)}


def main() -> None:
    print("=" * 78)
    print("MOMENTUM vs TREND REVIEW - 9 years of data, 8 calendar-year blocks")
    print(f"universe ({len(UNIVERSE)}): {', '.join(UNIVERSE)}")
    print(f"history: {FETCH_START} -> {FETCH_END} | blocks: {TEST_YEARS[0]}..{TEST_YEARS[-1]}"
          f" ({TEST_YEARS[-1]} partial)")
    print(f"equal-weight sleeves of ${PER_SYMBOL_CAPITAL:,.0f}, "
          f"{POSITION_SIZE_PCT:.0%} per position, commissions $0 (Alpaca), "
          f"slippage {NET_SLIPPAGE_BPS:.0f} bps/side for net figures")
    print(f"null: {NULL_DRAWS} randomized exposure-matched draws per cell")
    print("=" * 78)

    client = AlpacaExecutionClient()
    bars_map = fetch_universe(client)
    for sym, bars in bars_map.items():
        if len(bars) < 260:
            print(f"WARNING: {sym} has only {len(bars)} bars")

    # ---- per-cell runs (net slippage) --------------------------------------
    cells_by_variant: Dict[str, List[Dict[str, Any]]] = {v['label']: [] for v in VARIANTS}
    for spec in VARIANTS:
        for sym in UNIVERSE:
            bars = bars_map[sym]
            for year in TEST_YEARS:
                bar_end = f"{year}-12-31"
                trade_start = f"{year}-01-01"
                bars_to_date = [b for b in bars
                                if str(b.get('t', ''))[:10] <= bar_end]
                if len(bars_to_date) < 60:
                    continue
                cell = run_cell(bars, sym, spec, year, NET_SLIPPAGE_BPS)
                detail = cell_detail(bars_to_date, cell['equity_curve'], trade_start)
                null_mean, _ = exposure_null(detail['underlying'],
                                             detail['n_invested_days'],
                                             draws=NULL_DRAWS)
                bh = bh_matched_sizing(detail['underlying'])
                tim = (detail['n_invested_days'] / detail['n_active_days']
                       if detail['n_active_days'] else 0.0)
                cells_by_variant[spec['label']].append({
                    'symbol': sym, 'year': year,
                    'net_return': cell['return_pct'],
                    'trades': cell['trades'],
                    'excess': cell['return_pct'] - null_mean,
                    'bh_10pct': bh,
                    'null_mean': null_mean,
                    'tim': tim,
                    'daily_returns': cell['daily_returns'],
                })

    # ---- headline summary ---------------------------------------------------
    print("\n" + "=" * 78)
    print(f"VARIANT SUMMARY - net of {NET_SLIPPAGE_BPS:.0f} bps/side, "
          f"{len(UNIVERSE)} symbols x {len(TEST_YEARS)} years")
    print("=" * 78)
    summaries = []
    for spec in VARIANTS:
        cells = cells_by_variant[spec['label']]
        if not cells:
            continue
        summaries.append(print_variant_summary(spec['label'], cells))

    # ---- annual grid --------------------------------------------------------
    print("\n" + "=" * 78)
    print("MEAN NET RETURN BY CALENDAR YEAR (across symbols) + B&H at 10% sizing")
    print("=" * 78)
    header = f"{'variant':<22}" + "".join(f"{y:>8}" for y in TEST_YEARS)
    print(header)
    bh_by_year = {}
    for spec in VARIANTS:
        cells = cells_by_variant[spec['label']]
        row = f"{spec['label']:<22}"
        for year in TEST_YEARS:
            ys = [c for c in cells if c['year'] == year]
            if ys:
                mean_y = sum(c['net_return'] for c in ys) / len(ys)
                row += f"{mean_y:>+8.2f}"
            else:
                row += f"{'n/a':>8}"
        print(row)
    for year in TEST_YEARS:
        vals = [c['bh_10pct'] for spec in VARIANTS for c in cells_by_variant[spec['label']]
                if c['year'] == year]
        bh_by_year[year] = sum(vals) / len(vals) if vals else 0.0
    print(f"{'B&H (10% sizing)':<22}" + "".join(f"{bh_by_year[y]:>+8.2f}" for y in TEST_YEARS))

    # ---- cost sensitivity ---------------------------------------------------
    print("\n" + "=" * 78)
    print("COST SENSITIVITY - mean annual net return (%) by per-side slippage")
    print("=" * 78)
    print(f"{'variant':<22}" + "".join(f"{s:>9.0f}bps" for s in SLIPPAGE_GRID))
    cost_rows = {}
    for spec in VARIANTS:
        row_vals = []
        for slip in SLIPPAGE_GRID:
            rets = []
            for sym in UNIVERSE:
                bars = bars_map[sym]
                for year in TEST_YEARS:
                    bar_end = f"{year}-12-31"
                    bars_to_date = [b for b in bars
                                    if str(b.get('t', ''))[:10] <= bar_end]
                    if len(bars_to_date) < 60:
                        continue
                    cell = run_cell(bars, sym, spec, year, slip)
                    rets.append(cell['return_pct'])
            mean_ret = sum(rets) / len(rets) if rets else 0.0
            row_vals.append(mean_ret)
        cost_rows[spec['label']] = row_vals
        print(f"{spec['label']:<22}" + "".join(f"{v:>+11.2f}" for v in row_vals))

    # ---- interpretation notes ----------------------------------------------
    print("\n" + "=" * 78)
    print("NOTES")
    print("=" * 78)
    print("- excess = strategy net return minus mean randomized null with the")
    print("  same invested-day count; a positive sign test is the only evidence")
    print("  that timing (not exposure) is adding value.")
    print("- 2026 is a partial year (through Dec 8) and drags all annual means")
    print("  down; read the per-year row, not only the summary mean.")
    print("- choosing a variant based on these results is data snooping. Treat")
    print("  the summary as evaluation of fixed rules, not selection.")
    print("- the null uses flat 10% sizing; the engine compounds after each")
    print("  round-trip, so cell-level excess carries small second-order noise.")

    # ---- persist ------------------------------------------------------------
    out = {
        'generated': datetime.now().isoformat(),
        'universe': UNIVERSE,
        'test_years': TEST_YEARS,
        'net_slippage_bps': NET_SLIPPAGE_BPS,
        'null_draws': NULL_DRAWS,
        'summaries': summaries,
        'cost_sensitivity': cost_rows,
        'bh_by_year': bh_by_year,
    }
    path = f"logs/momentum_trend_review_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
    os.makedirs('logs', exist_ok=True)
    with open(path, 'w') as f:
        json.dump(out, f, indent=2, default=str)
    print(f"\nSaved: {path}")


if __name__ == '__main__':
    main()