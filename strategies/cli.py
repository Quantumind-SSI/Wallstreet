#!/usr/bin/env python3
"""
Alpaca Strategy CLI - Command line interface for OpenBB Revenue Strategies
"""

import os
import sys
import json
import logging
from datetime import datetime
from typing import Optional, List, Dict, Any
from dataclasses import asdict

import click
from rich.console import Console
from rich.table import Table
from rich.panel import Panel
from rich.progress import Progress, SpinnerColumn, TextColumn
from rich.prompt import Confirm
from dotenv import load_dotenv

# Load environment
load_dotenv()

# Add local path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from sampling import (
    walk_forward_analysis, purged_k_fold_cv, block_bootstrap,
    monte_carlo_simulation, parameter_stability,
    print_walk_forward, print_purged_kfold, print_bootstrap,
    print_monte_carlo, print_parameter_stability,
)
from alpaca_client import AlpacaExecutionClient, create_client, OrderSide, TimeInForce, OrderStatus
from alpaca.data.timeframe import TimeFrame, TimeFrameUnit
from alpaca_cli import create_cli_client
from backtest import run_backtest, aggregate_results, print_result
from strategy_runner import StrategyExecutor, ExecutionConfig, create_default_config, create_mock_client
from revenue_strategies_v2 import run_all_strategies, print_summary

console = Console()

# Configure logging
logging.basicConfig(level=logging.WARNING)
logger = logging.getLogger(__name__)


# =============================================================================
# CLI COMMANDS
# =============================================================================

@click.group()
@click.option('--verbose', '-v', is_flag=True, help='Verbose output')
@click.option('--backend', '-b', type=click.Choice(['auto', 'cli', 'sdk', 'mock'], case_sensitive=False),
              default='auto', help='Execution backend: auto (ALPACA_BACKEND env), cli (official Alpaca CLI), sdk (Python SDK), mock')
@click.pass_context
def cli(ctx, verbose, backend):
    """OpenBB Revenue Strategies - Alpaca Trading CLI"""
    ctx.ensure_object(dict)
    ctx.obj['verbose'] = verbose
    ctx.obj['backend'] = backend
    if verbose:
        logging.getLogger().setLevel(logging.INFO)


# -----------------------------------------------------------------------------
# ACCOUNT COMMANDS
# -----------------------------------------------------------------------------

@cli.group()
def account():
    """Account information and status"""
    pass


@account.command()
@click.option('--live', is_flag=True, help='Use live account (default: paper)')
@click.pass_context
def status(ctx, live):
    """Show account status, buying power, positions"""
    client = _get_client(ctx, live=live)
    if not client:
        return
    
    try:
        with Progress(SpinnerColumn(), TextColumn("[progress.description]{task.description}")) as progress:
            task = progress.add_task("Fetching account...", total=None)
            acct = client.get_account()
            positions = client.get_positions()
            open_orders = client.get_open_orders()
            progress.update(task, completed=True)
        
        # Account panel
        acct_table = Table(title="Account Status", show_header=False)
        acct_table.add_column("Field", style="cyan")
        acct_table.add_column("Value", style="green")
        
        acct_table.add_row("Mode", "LIVE" if not client.paper else "PAPER")
        acct_table.add_row("Equity", f"${acct.equity:,.2f}")
        acct_table.add_row("Buying Power", f"${acct.buying_power:,.2f}")
        acct_table.add_row("Cash", f"${acct.cash:,.2f}")
        acct_table.add_row("Portfolio Value", f"${acct.portfolio_value:,.2f}")
        acct_table.add_row("Initial Margin", f"${acct.initial_margin:,.2f}")
        acct_table.add_row("Maintenance Margin", f"${acct.maintenance_margin:,.2f}")
        acct_table.add_row("Day Trades (5d)", str(acct.daytrade_count))
        acct_table.add_row("Pattern Day Trader", "Yes" if acct.pattern_day_trader else "No")
        acct_table.add_row("Trading Blocked", "Yes" if acct.trading_blocked else "No")
        
        console.print(acct_table)
        
        # Positions table
        if positions:
            pos_table = Table(title=f"Positions ({len(positions)})")
            pos_table.add_column("Symbol", style="cyan")
            pos_table.add_column("Side", style="magenta")
            pos_table.add_column("Qty", justify="right")
            pos_table.add_column("Entry", justify="right")
            pos_table.add_column("Current", justify="right")
            pos_table.add_column("Market Value", justify="right")
            pos_table.add_column("Unrealized P&L", justify="right")
            pos_table.add_column("P&L %", justify="right")
            pos_table.add_column("Weight %", justify="right")
            
            total_mv = sum(p.market_value for p in positions.values())
            for sym, pos in sorted(positions.items(), key=lambda x: -abs(x[1].market_value)):
                weight = pos.market_value / acct.portfolio_value * 100
                pnl_color = "green" if pos.unrealized_pl >= 0 else "red"
                pos_table.add_row(
                    sym,
                    pos.side.upper(),
                    f"{pos.qty:,.4f}",
                    f"${pos.avg_entry_price:,.2f}",
                    f"${pos.current_price:,.2f}",
                    f"${pos.market_value:,.2f}",
                    f"[{pnl_color}]${pos.unrealized_pl:,.2f}[/{pnl_color}]",
                    f"[{pnl_color}]{pos.unrealized_plpc:.2%}[/{pnl_color}]",
                    f"{weight:.2f}%"
                )
            console.print(pos_table)
        else:
            console.print("[yellow]No open positions[/yellow]")
        
        # Open orders
        if open_orders:
            order_table = Table(title=f"Open Orders ({len(open_orders)})")
            order_table.add_column("ID", style="dim")
            order_table.add_column("Symbol", style="cyan")
            order_table.add_column("Side", style="magenta")
            order_table.add_column("Type", style="blue")
            order_table.add_column("Qty", justify="right")
            order_table.add_column("Status", style="yellow")
            for o in open_orders:
                order_table.add_row(
                    str(o.id)[:8] + "...",
                    o.symbol,
                    o.side.value,
                    o.order_type.value,
                    f"{o.qty:,.4f}",
                    o.status.value
                )
            console.print(order_table)
            
    except Exception as e:
        console.print(f"[red]Error: {e}[/red]")
        if ctx.obj['verbose']:
            raise


@account.command()
@click.option('--live', is_flag=True, help='Use live account')
@click.option('--limit', default=20, help='Number of orders to show')
@click.pass_context
def history(ctx, live, limit):
    """Show recent order history"""
    client = _get_client(ctx, live=live)
    if not client:
        return
    
    try:
        orders = client.get_order_history(limit=limit)
        if not orders:
            console.print("[yellow]No order history[/yellow]")
            return
        
        table = Table(title=f"Order History (Last {limit})")
        table.add_column("Time", style="dim")
        table.add_column("Symbol", style="cyan")
        table.add_column("Side", style="magenta")
        table.add_column("Type", style="blue")
        table.add_column("Qty", justify="right")
        table.add_column("Filled", justify="right")
        table.add_column("Avg Price", justify="right")
        table.add_column("Status", style="yellow")
        
        for o in orders:
            time_str = o.submitted_at.strftime("%m-%d %H:%M") if o.submitted_at else "N/A"
            status_color = {
                OrderStatus.FILLED: "green",
                OrderStatus.PARTIALLY_FILLED: "yellow",
                OrderStatus.CANCELLED: "red",
                OrderStatus.REJECTED: "red bold"
            }.get(o.status, "white")
            
            table.add_row(
                time_str,
                o.symbol,
                o.side.value,
                o.order_type.value,
                f"{o.qty:,.4f}",
                f"{o.filled_qty:,.4f}",
                f"${o.filled_avg_price:,.2f}" if o.filled_avg_price else "N/A",
                f"[{status_color}]{o.status.value}[/{status_color}]"
            )
        console.print(table)
        
    except Exception as e:
        console.print(f"[red]Error: {e}[/red]")


# -----------------------------------------------------------------------------
# POSITION COMMANDS
# -----------------------------------------------------------------------------

@cli.group()
def position():
    """Position management"""
    pass


@position.command('list')
@click.option('--live', is_flag=True, help='Use live account')
@click.pass_context
def position_list(ctx, live):
    """List all positions with details"""
    ctx.invoke(status, live=live)


@position.command('close')
@click.argument('symbol', required=False)
@click.option('--all', 'close_all', is_flag=True, help='Close all positions')
@click.option('--live', is_flag=True, help='Use live account (default: paper)')
@click.option('--dry-run', is_flag=True, help='Simulate only')
@click.option('--confirm/--no-confirm', default=False, help='Prompt before closing (default: non-interactive)')
@click.pass_context
def position_close(ctx, symbol, close_all, live, dry_run, confirm):
    """Close a position or all positions"""
    client = _get_client(ctx, live=live)
    if not client:
        return
    
    if not symbol and not close_all:
        console.print("[red]Specify a symbol or use --all[/red]")
        return
    
    positions = client.get_positions()
    
    if close_all:
        if not positions:
            console.print("[yellow]No positions to close[/yellow]")
            return
        
        if confirm:
            if not Confirm.ask(f"Close ALL {len(positions)} positions?"):
                return
        
        with Progress(SpinnerColumn(), TextColumn("[progress.description]{task.description}")) as progress:
            task = progress.add_task("Closing all positions...", total=None)
            result = client.close_all_positions(dry_run=dry_run)
            progress.update(task, completed=True)
        
        _print_execution_result(result, dry_run)
        
    else:
        symbol = symbol.upper()
        if symbol not in positions:
            console.print(f"[red]No position in {symbol}[/red]")
            return
        
        pos = positions[symbol]
        side = OrderSide.SELL if pos.side == 'long' else OrderSide.BUY
        
        if confirm:
            if not Confirm.ask(f"Close {symbol} ({pos.side} {pos.qty:,.4f})?"):
                return
        
        with Progress(SpinnerColumn(), TextColumn("[progress.description]{task.description}")) as progress:
            task = progress.add_task(f"Closing {symbol}...", total=None)
            if dry_run:
                # Mock result
                result = {'orders': [{'symbol': symbol, 'side': side.value, 'qty': pos.qty, 'action': 'CLOSE'}], 'errors': []}
            else:
                order = client.place_market_order(symbol, pos.qty, side)
                result = {'orders': [{'symbol': symbol, 'side': side.value, 'qty': pos.qty, 'order_id': order.id}], 'errors': []}
            progress.update(task, completed=True)
        
        _print_execution_result(result, dry_run)


@position.command('rebalance')
@click.option('--live', is_flag=True, help='Use live account')
@click.option('--dry-run/--no-dry-run', default=None, help='Dry run (default: DRY_RUN env, safe=true)')
@click.option('--strategy', multiple=True, help='Run specific strategies only')
@click.option('--confirm', is_flag=True, help='Prompt before executing (default: non-interactive)')
@click.option('--entry-gate/--no-entry-gate', default=None,
              help='Block long buys lacking price confirmation (default: ENTRY_GATE_ENABLED env, on)')
@click.option('--gate-rule', type=click.Choice(['momentum', 'trend', 'both']), default=None,
              help='Entry gate rule (default: ENTRY_GATE_RULE env, momentum)')
@click.option('--gate-lookback', type=int, default=None, help='Momentum gate lookback (default 20)')
@click.option('--gate-threshold', type=float, default=None, help='Momentum gate threshold (default 0.02)')
@click.pass_context
def position_rebalance(ctx, live, dry_run, strategy, confirm, entry_gate, gate_rule, gate_lookback, gate_threshold):
    """Rebalance portfolio to strategy targets"""
    config = create_default_config()
    if dry_run is not None:
        config.dry_run = dry_run
    if entry_gate is not None:
        config.entry_gate_enabled = entry_gate
    if gate_rule is not None:
        config.entry_gate_rule = gate_rule
    if gate_lookback is not None:
        config.entry_gate_lookback = gate_lookback
    if gate_threshold is not None:
        config.entry_gate_threshold = gate_threshold
    # Non-interactive by default (safe for cron); --confirm restores interactive mode
    config.non_interactive = not confirm
    config.auto_execute = config.non_interactive

    if strategy:
        config.strategy_weights = {s.upper(): 1.0 for s in strategy}

    client = _get_client(ctx, live=live)
    if not client:
        return

    executor = StrategyExecutor(config, client)

    with Progress(SpinnerColumn(), TextColumn("[progress.description]{task.description}")) as progress:
        task = progress.add_task("Running strategies...", total=None)
        results = executor.run_strategies()
        progress.update(task, description="Building portfolio...")
        target_weights = executor.build_combined_portfolio(results)
        progress.update(task, description="Validating...")
        validation = executor.validate_portfolio(target_weights)
        progress.update(task, completed=True)

    # Show target portfolio
    _print_target_portfolio(target_weights)
    _print_validation(validation)

    if not validation['valid'] and not config.dry_run:
        if confirm and not Confirm.ask("Validation failed. Continue anyway?"):
            return

    with Progress(SpinnerColumn(), TextColumn("[progress.description]{task.description}")) as progress:
        task = progress.add_task("Executing rebalance...", total=None)
        result = executor.execute_rebalance(target_weights, dry_run=config.dry_run)
        progress.update(task, completed=True)

    _print_execution_result(result, config.dry_run)

    # Entry gate summary (applied inside execute_rebalance)
    gate = executor.execution_log[-1].get('entry_gate', {}) if executor.execution_log else {}
    if gate.get('applied'):
        console.print(f"[bold]Entry gate ({gate['rule']}):[/bold] blocked "
                      f"{len(gate.get('blocked', []))} of {gate.get('n_long_targets', 0)} long targets")
        for b in gate.get('blocked', [])[:10]:
            console.print(f"  [dim]{b['symbol']:<8s} {b.get('reason', '')}[/dim]")
    elif gate.get('enabled') and gate.get('reason'):
        console.print(f"[yellow]Entry gate not applied: {gate['reason']}[/yellow]")

    executor.save_execution_log()


# -----------------------------------------------------------------------------
# ORDER COMMANDS
# -----------------------------------------------------------------------------

@cli.group()
def order():
    """Order management"""
    pass


@order.command('place')
@click.argument('symbol')
@click.argument('side', type=click.Choice(['buy', 'sell'], case_sensitive=False))
@click.argument('qty', type=float)
@click.option('--type', 'order_type', type=click.Choice(['market', 'limit', 'stop', 'trailing']), default='market')
@click.option('--price', type=float, help='Limit/stop price')
@click.option('--trail-pct', type=float, help='Trailing stop percent')
@click.option('--trail-price', type=float, help='Trailing stop dollar amount')
@click.option('--tif', type=click.Choice(['day', 'gtc', 'opg', 'cls', 'ioc', 'fok']), default='day')
@click.option('--notional', type=float, help='Order by dollar amount (fractional)')
@click.option('--live', is_flag=True, help='Use live account')
@click.option('--dry-run', is_flag=True, help='Simulate only')
@click.option('--confirm', is_flag=True, help='Prompt before submitting (default: non-interactive)')
@click.pass_context
def order_place(ctx, symbol, side, qty, order_type, price, trail_pct, trail_price, tif, notional, live, dry_run, confirm):
    """Place an order"""
    client = _get_client(ctx, live=live)
    if not client:
        return
    
    symbol = symbol.upper()
    order_side = OrderSide.BUY if side.lower() == 'buy' else OrderSide.SELL
    tif_enum = TimeInForce[tif.upper()]
    
    # Confirm
    if not dry_run:
        desc = f"{order_type.upper()} {side.upper()} {qty} {symbol}"
        if price:
            desc += f" @ ${price}"
        if notional:
            desc = f"{order_type.upper()} {side.upper()} ${notional:,.2f} {symbol}"
        if confirm and not Confirm.ask(f"Place order: {desc}?"):
            return
    
    try:
        with Progress(SpinnerColumn(), TextColumn("[progress.description]{task.description}")) as progress:
            task = progress.add_task("Placing order...", total=None)
            
            if dry_run:
                result = {
                    'symbol': symbol,
                    'side': order_side.value,
                    'qty': qty if not notional else f"${notional:,.2f}",
                    'type': order_type,
                    'price': price,
                    'status': 'DRY_RUN'
                }
            else:
                if order_type == 'market':
                    order = client.place_market_order(symbol, qty, order_side, notional=notional, time_in_force=tif_enum)
                elif order_type == 'limit':
                    if not price:
                        console.print("[red]Limit price required for limit orders[/red]")
                        return
                    order = client.place_limit_order(symbol, qty, order_side, price, time_in_force=tif_enum)
                elif order_type == 'stop':
                    if not price:
                        console.print("[red]Stop price required for stop orders[/red]")
                        return
                    order = client.place_stop_order(symbol, qty, order_side, price, time_in_force=tif_enum)
                elif order_type == 'trailing':
                    if not trail_pct and not trail_price:
                        console.print("[red]Trail percent or price required[/red]")
                        return
                    order = client.place_trailing_stop_order(
                        symbol, qty, order_side, 
                        trail_percent=trail_pct, trail_price=trail_price,
                        time_in_force=tif_enum
                    )
                else:
                    console.print(f"[red]Unknown order type: {order_type}[/red]")
                    return
                
                result = {
                    'order_id': order.id,
                    'symbol': order.symbol,
                    'side': order.side.value,
                    'qty': order.qty,
                    'type': order.order_type.value,
                    'status': order.status.value
                }
            
            progress.update(task, completed=True)
        
        console.print(Panel.fit(
            json.dumps(result, indent=2, default=str),
            title="Order Result",
            border_style="green" if not dry_run else "yellow"
        ))
        
    except Exception as e:
        console.print(f"[red]Order failed: {e}[/red]")
        if ctx.obj['verbose']:
            raise


@order.command('cancel')
@click.argument('order_id', required=False)
@click.option('--all', 'cancel_all', is_flag=True, help='Cancel all open orders')
@click.option('--live', is_flag=True, help='Use live account')
@click.option('--confirm', is_flag=True, help='Prompt before cancelling (default: non-interactive)')
@click.pass_context
def order_cancel(ctx, order_id, cancel_all, live, confirm):
    """Cancel an order or all orders"""
    client = _get_client(ctx, live=live)
    if not client:
        return
    
    if cancel_all:
        if confirm and not Confirm.ask("Cancel ALL open orders?"):
            return
        count = client.cancel_all_orders()
        console.print(f"[green]Cancelled {count} orders[/green]")
    elif order_id:
        if client.cancel_order(order_id):
            console.print(f"[green]Cancelled order {order_id}[/green]")
        else:
            console.print(f"[red]Failed to cancel order {order_id}[/red]")
    else:
        console.print("[red]Specify order_id or use --all[/red]")


@order.command('open')
@click.option('--live', is_flag=True, help='Use live account')
@click.pass_context
def order_open(ctx, live):
    """Show open orders"""
    client = _get_client(ctx, live=live)
    if not client:
        return
    
    orders = client.get_open_orders()
    if not orders:
        console.print("[yellow]No open orders[/yellow]")
        return
    
    table = Table(title=f"Open Orders ({len(orders)})")
    table.add_column("ID", style="dim")
    table.add_column("Symbol", style="cyan")
    table.add_column("Side", style="magenta")
    table.add_column("Type", style="blue")
    table.add_column("Qty", justify="right")
    table.add_column("Filled", justify="right")
    table.add_column("Limit/Stop", justify="right")
    table.add_column("TIF", style="blue")
    table.add_column("Status", style="yellow")
    table.add_column("Submitted", style="dim")
    
    for o in orders:
        limit_stop = ""
        if o.limit_price:
            limit_stop = f"LMT ${o.limit_price:,.2f}"
        elif o.stop_price:
            limit_stop = f"STP ${o.stop_price:,.2f}"
        
        table.add_row(
            str(o.id)[:8] + "...",
            o.symbol,
            o.side.value,
            o.order_type.value,
            f"{o.qty:,.4f}",
            f"{o.filled_qty:,.4f}",
            limit_stop,
            "DAY" if "DAY" in str(o) else "GTC",
            o.status.value,
            o.submitted_at.strftime("%m-%d %H:%M") if o.submitted_at else "N/A"
        )
    console.print(table)


# -----------------------------------------------------------------------------
# STRATEGY COMMANDS
# -----------------------------------------------------------------------------

@cli.group()
def strategy():
    """Strategy management and analysis"""
    pass


@strategy.command('run')
@click.option('--strategy', multiple=True, help='Run specific strategies (macro, energy, congressional, treasury, semi, ag, crypto, defense)')
@click.option('--live', is_flag=True, help='Use live account for data')
@click.option('--save/--no-save', default=True, help='Save results to logs')
@click.pass_context
def strategy_run(ctx, strategy, live, save):
    """Run strategies and show target portfolio"""
    client = _get_client(ctx, live=live)
    if not client:
        # Use mock for dry run
        client = create_mock_client()
    
    config = create_default_config()
    
    # Map short names to full strategy names
    strategy_map = {
        'macro': 'MACRO_MOMENTUM',
        'energy': 'ENERGY_TRANSITION',
        'congressional': 'CONGRESSIONAL_ALPHA',
        'treasury': 'TREASURY_AUCTION_CYCLE',
        'semi': 'SEMICONDUCTOR_SUPPLY_CHAIN',
        'ag': 'AGRICULTURAL_COMMODITY_CYCLES',
        'crypto': 'CRYPTO_INSTITUTIONAL_FLOWS',
        'defense': 'DEFENSE_SUPERCYCLE',
        'gold': 'GOLD_VOLATILITY',
    }
    
    if strategy:
        # Only enable specified strategies
        config.strategy_weights = {}
        for s in strategy:
            if s.lower() == 'all':
                # Enable all strategies with default weights
                config.strategy_weights = {
                    'MACRO_MOMENTUM': 1.0,
                    'ENERGY_TRANSITION': 1.0,
                    'CONGRESSIONAL_ALPHA': 1.0,
                    'TREASURY_AUCTION_CYCLE': 0.5,
                    'SEMICONDUCTOR_SUPPLY_CHAIN': 1.0,
                    'AGRICULTURAL_COMMODITY_CYCLES': 0.5,
                    'CRYPTO_INSTITUTIONAL_FLOWS': 1.0,
                    'DEFENSE_SUPERCYCLE': 1.0,
                    'GOLD_VOLATILITY': 1.0,
                }
                break
            full_name = strategy_map.get(s.lower(), s.upper())
            config.strategy_weights[full_name] = 1.0
    
    executor = StrategyExecutor(config, client)
    
    with Progress(SpinnerColumn(), TextColumn("[progress.description]{task.description}")) as progress:
        task = progress.add_task("Running strategies...", total=None)
        results = executor.run_strategies()
        progress.update(task, description="Building portfolio...")
        target_weights = executor.build_combined_portfolio(results)
        progress.update(task, description="Validating...")
        validation = executor.validate_portfolio(target_weights)
        progress.update(task, completed=True)
    
    _print_target_portfolio(target_weights)
    _print_validation(validation)
    
    if save:
        results_file = f"logs/strategy_results_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
        os.makedirs("logs", exist_ok=True)
        with open(results_file, 'w') as f:
            json.dump(results, f, indent=2, default=str)
        console.print(f"[green]Results saved to {results_file}[/green]")


@strategy.command('list')
@click.pass_context
def strategy_list(ctx):
    """List available strategies"""
    strategies = [
        ("MACRO_MOMENTUM", "IMF GDP forecasts → Risk on/off ETF rotation", "Monthly", "ETFs"),
        ("ENERGY_TRANSITION", "Cu/Li/U deficit vs oil/gas demand destruction", "Quarterly", "Equities/ETFs"),
        ("CONGRESSIONAL_ALPHA", "Legislative calendar + STOCK Act disclosures", "Weekly", "Equities/ETFs/Crypto"),
        ("TREASURY_AUCTION_CYCLE", "Auction concession/rally + curve trades", "Per Auction", "ETFs (Futures*)"),
        ("SEMICONDUCTOR_SUPPLY_CHAIN", "Capex cycle + equipment leading indicators", "Quarterly", "Equities/ETFs"),
        ("AGRICULTURAL_COMMODITY_CYCLES", "Seasonal patterns + USDA report catalysts", "Weekly/Monthly", "ETFs (Futures*)"),
        ("CRYPTO_INSTITUTIONAL_FLOWS", "13F ETF flows + legislation + miner economics", "Quarterly", "Crypto/Equities"),
        ("DEFENSE_SUPERCYCLE", "NATO 2% mandate + procurement cycles", "Semi-Annual", "Equities/ETFs"),
        ("GOLD_VOLATILITY", "CBOE VIX + TMX miners + IMF/OECD + Deribit → Gold & Vol alpha", "Daily", "ETFs/Miners/Crypto"),
    ]
    
    table = Table(title="Available Strategies")
    table.add_column("Name", style="cyan")
    table.add_column("Description", style="white")
    table.add_column("Frequency", style="blue")
    table.add_column("Assets", style="green")
    
    for name, desc, freq, assets in strategies:
        table.add_row(name, desc, freq, assets)
    
    console.print(table)
    console.print("\n[dim]* Futures require Tradovate account (not on Alpaca)[/dim]")


@strategy.command('signals')
@click.argument('strategy_name')
@click.option('--live', is_flag=True, help='Use live account')
@click.pass_context
def strategy_signals(ctx, strategy_name, live):
    """Show detailed signals for a specific strategy"""
    client = _get_client(ctx, live=live)
    if not client:
        client = create_mock_client()
    
    # Run single strategy
    from revenue_strategies_v2 import (
        strategy_macro_momentum, strategy_energy_transition,
        strategy_congressional_alpha, strategy_treasury_auction_cycle,
        strategy_semiconductor_supply_chain, strategy_agricultural_commodity_cycles,
        strategy_crypto_institutional_flows, strategy_defense_supercycle
    )
    
    strategy_map = {
        'macro': strategy_macro_momentum,
        'energy': strategy_energy_transition,
        'congressional': strategy_congressional_alpha,
        'treasury': strategy_treasury_auction_cycle,
        'semi': strategy_semiconductor_supply_chain,
        'ag': strategy_agricultural_commodity_cycles,
        'crypto': strategy_crypto_institutional_flows,
        'defense': strategy_defense_supercycle,
    }
    
    key = strategy_name.lower().replace('_', '')
    if key not in strategy_map:
        console.print(f"[red]Unknown strategy: {strategy_name}[/red]")
        console.print(f"Available: {', '.join(strategy_map.keys())}")
        return
    
    with Progress(SpinnerColumn(), TextColumn("[progress.description]{task.description}")) as progress:
        task = progress.add_task(f"Running {strategy_name}...", total=None)
        result = strategy_map[key]()
        progress.update(task, completed=True)
    
    console.print(Panel.fit(
        json.dumps(result, indent=2, default=str),
        title=f"{strategy_name.upper()} Signals",
        border_style="cyan"
    ))


# -----------------------------------------------------------------------------
# MARKET DATA COMMANDS
# -----------------------------------------------------------------------------

@cli.group()
def market():
    """Market data queries"""
    pass


@market.command('quote')
@click.argument('symbols', nargs=-1, required=True)
@click.option('--live', is_flag=True, help='Use live account')
@click.pass_context
def market_quote(ctx, symbols, live):
    """Get latest quotes"""
    client = _get_client(ctx, live=live)
    if not client:
        return
    
    quotes = client.get_latest_quote(list(symbols))
    if not quotes:
        console.print("[yellow]No quotes available[/yellow]")
        return
    
    table = Table(title="Latest Quotes")
    table.add_column("Symbol", style="cyan")
    table.add_column("Bid", justify="right", style="green")
    table.add_column("Ask", justify="right", style="red")
    table.add_column("Spread", justify="right")
    table.add_column("Spread %", justify="right")
    table.add_column("Bid Size", justify="right")
    table.add_column("Ask Size", justify="right")
    
    for sym, q in quotes.items():
        spread = q['ask'] - q['bid']
        spread_pct = spread / q['bid'] * 100 if q['bid'] > 0 else 0
        table.add_row(
            sym,
            f"${q['bid']:,.4f}",
            f"${q['ask']:,.4f}",
            f"${spread:.4f}",
            f"{spread_pct:.3f}%",
            f"{q['bid_size']:,}",
            f"{q['ask_size']:,}"
        )
    console.print(table)


@market.command('bars')
@click.argument('symbols', nargs=-1, required=True)
@click.option('--timeframe', type=click.Choice(['1m', '5m', '15m', '1h', '1d']), default='1d')
@click.option('--days', type=int, default=30)
@click.option('--live', is_flag=True, help='Use live account')
@click.pass_context
def market_bars(ctx, symbols, timeframe, days, live):
    """Get historical bars"""
    client = _get_client(ctx, live=live)
    if not client:
        return
    
    tf_map = {
        '1m': TimeFrame(1, TimeFrameUnit.Minute),
        '5m': TimeFrame(5, TimeFrameUnit.Minute),
        '15m': TimeFrame(15, TimeFrameUnit.Minute),
        '1h': TimeFrame(1, TimeFrameUnit.Hour),
        '1d': TimeFrame.Day,
    }
    
    bars = client.get_bars(list(symbols), tf_map[timeframe], limit=days)
    
    for sym, df in bars.items():
        if df.empty:
            console.print(f"[yellow]{sym}: No data[/yellow]")
            continue
        
        table = Table(title=f"{sym} - Last 10 bars ({timeframe})")
        table.add_column("Date", style="dim")
        table.add_column("Open", justify="right")
        table.add_column("High", justify="right")
        table.add_column("Low", justify="right")
        table.add_column("Close", justify="right", style="bold")
        table.add_column("Volume", justify="right")
        
        for _, row in df.tail(10).iterrows():
            table.add_row(
                str(row.name)[:10],
                f"${row['open']:,.2f}",
                f"${row['high']:,.2f}",
                f"${row['low']:,.2f}",
                f"${row['close']:,.2f}",
                f"{row['volume']:,.0f}"
            )
        console.print(table)


# -----------------------------------------------------------------------------
# CONFIG COMMANDS
# -----------------------------------------------------------------------------

@cli.group()
def config():
    """Configuration management"""
    pass


@config.command('show')
@click.pass_context
def config_show(ctx):
    """Show current configuration"""
    config = create_default_config()
    
    table = Table(title="Current Configuration")
    table.add_column("Setting", style="cyan")
    table.add_column("Value", style="green")
    table.add_column("Source", style="dim")
    
    env_prefix = "ALPACA_" if "ALPACA" in str(config) else ""
    
    settings = [
        ("Paper Trading", config.paper_trading, "ALPACA_LIVE=false"),
        ("Dry Run", config.dry_run, "DRY_RUN=true"),
        ("Max Position Weight", f"{config.max_position_weight:.0%}", "MAX_POSITION_WEIGHT"),
        ("Max Gross Exposure", f"{config.max_gross_exposure:.0%}", "MAX_GROSS_EXPOSURE"),
        ("Max Net Exposure", f"{config.max_net_exposure:.0%}", "MAX_NET_EXPOSURE"),
        ("Max Turnover", f"{config.max_turnover_per_rebalance:.0%}", "MAX_TURNOVER"),
        ("Min Trade Value", f"${config.min_trade_value:,.0f}", "MIN_TRADE_VALUE"),
        ("Use Limit Orders", str(config.use_limit_orders), "USE_LIMIT_ORDERS"),
        ("Allow Full Build", str(config.allow_full_build), "ALLOW_FULL_BUILD"),
    ]
    
    for name, value, env in settings:
        env_val = os.getenv(env, "default")
        table.add_row(name, str(value), env_val)
    
    console.print(table)
    
    # Strategy weights
    if config.strategy_weights:
        table2 = Table(title="Strategy Weights")
        table2.add_column("Strategy", style="cyan")
        table2.add_column("Weight", justify="right", style="green")
        for s, w in config.strategy_weights.items():
            table2.add_row(s, f"{w:.1f}x")
        console.print(table2)


@config.command('init')
@click.pass_context
def config_init(ctx):
    """Create .env file from template"""
    if os.path.exists(".env"):
        if not Confirm.ask(".env already exists. Overwrite?"):
            return
    
    import shutil
    shutil.copy(".env.example", ".env")
    console.print("[green]Created .env from template[/green]")
    console.print("[yellow]Edit .env and add your Alpaca API keys[/yellow]")


# -----------------------------------------------------------------------------
# UTILITY COMMANDS
# -----------------------------------------------------------------------------

@cli.command()
@click.option('--live', is_flag=True, help='Use live account')
@click.pass_context
def test(ctx, live):
    """Test Alpaca connection"""
    client = _get_client(ctx, live=live)
    if not client:
        return
    
    try:
        acct = client.get_account()
        console.print(Panel.fit(
            f"[green]✓ Connected[/green]\n"
            f"Mode: {'LIVE' if not client.paper else 'PAPER'}\n"
            f"Equity: ${acct.equity:,.2f}\n"
            f"Buying Power: ${acct.buying_power:,.2f}\n"
            f"Portfolio: ${acct.portfolio_value:,.2f}",
            title="Connection Test",
            border_style="green"
        ))
    except Exception as e:
        console.print(f"[red]✗ Connection failed: {e}[/red]")
        sys.exit(1)


@cli.command()
@click.pass_context
def version(ctx):
    """Show version info"""
    console.print(Panel.fit(
        "[bold]OpenBB Revenue Strategies CLI[/bold]\n"
        "Version: 1.0.0\n"
        "Alpaca SDK: alpaca-py\n"
        "OpenBB: openbb\n"
        "Python: 3.11+",
        title="Version Info",
        border_style="blue"
    ))


# =============================================================================
# BACKTEST COMMANDS
# =============================================================================

@cli.group()
def backtest():
    """Backtest strategies using Alpaca historical market data."""
    pass


@backtest.command('run')
@click.argument('symbols', nargs=-1, required=True)
@click.option('--start', required=True, help='Start date (YYYY-MM-DD)')
@click.option('--end', required=True, help='End date (YYYY-MM-DD)')
@click.option('--capital', type=float, default=100000.0, help='Initial capital')
@click.option('--lookback', type=int, default=20, help='SMA lookback period')
@click.option('--threshold', type=float, default=0.02, help='Signal threshold (decimal)')
@click.option('--timeframe', type=click.Choice(['1m', '5m', '15m', '1h', '1d']), default='1d', help='Bar timeframe')
@click.option('--invested/--cash', default=False, help='Start fully invested vs cash')
@click.option('--strategy', 'strategy_name', type=click.Choice(['momentum', 'trend']),
              default='momentum',
              help='Signal strategy: momentum (SMA) or trend (dual-SMA + MACD alignment)')
@click.pass_context
def backtest_run(ctx, symbols, start, end, capital, lookback, threshold, timeframe, invested, strategy_name):
    """Run backtest on one or more symbols using Alpaca historical bars."""
    client = _get_client(ctx, live=False)
    if not client:
        return

    try:
        with Progress(SpinnerColumn(), TextColumn("[progress.description]{task.description}")) as progress:
            task = progress.add_task("Fetching Alpaca historical data...", total=None)
            results = {}
            for sym in symbols:
                progress.update(task, description=f"Backtesting {sym}...")
                r = run_backtest(
                    client, sym, start, end,
                    initial_capital=capital / len(symbols),
                    lookback=lookback,
                    threshold_pct=threshold,
                    timeframe=timeframe,
                    start_invested=invested,
                    strategy=strategy_name,
                )
                results[sym.upper()] = r
            progress.update(task, completed=True)

        agg = aggregate_results(results, capital)

        # Portfolio summary panel
        console.print(Panel.fit(
            f"[bold]Initial Capital:[/bold] ${agg['initial_capital']:,.2f}\n"
            f"[bold]Final Capital:[/bold] ${agg['final_capital']:,.2f}\n"
            f"[bold]Total Return:[/bold] {agg['total_return_pct']:+.2f}% (${agg['total_return_dollars']:+,.2f})\n"
            f"[bold]Avg Sharpe:[/bold] {agg['avg_sharpe_ratio']:.2f}\n"
            f"[bold]Max Drawdown:[/bold] {agg['max_drawdown_pct']:.2f}%\n"
            f"[bold]Trades:[/bold] {agg['total_trades']} | [bold]Win Rate:[/bold] {agg['overall_win_rate_pct']:.1f}%",
            title=f"Backtest Portfolio ({len(symbols)} symbols)",
            border_style="green" if agg['total_return_pct'] >= 0 else "red"
        ))

        # Per-symbol table
        table = Table(title="Per-Symbol Results")
        table.add_column("Symbol", style="cyan")
        table.add_column("Return %", justify="right", style="green")
        table.add_column("Sharpe", justify="right")
        table.add_column("Max DD %", justify="right", style="red")
        table.add_column("Trades", justify="right")
        table.add_column("Win Rate %", justify="right")

        for sym in sorted(agg['symbols'].keys()):
            m = agg['symbols'][sym]
            ret_color = "green" if m['total_return_pct'] >= 0 else "red"
            table.add_row(
                sym,
                f"[{ret_color}]{m['total_return_pct']:+.2f}%[/{ret_color}]",
                f"{m['sharpe_ratio']:.2f}",
                f"{m['max_drawdown_pct']:.2f}%",
                str(m['num_trades']),
                f"{m['win_rate_pct']:.1f}%",
            )
        console.print(table)

    except Exception as e:
        console.print(f"[red]Backtest failed: {e}[/red]")
        if ctx.obj.get('verbose'):
            raise


@backtest.command('walk-forward')
@click.argument('symbol', required=True)
@click.option('--start', required=True, help='Start date (YYYY-MM-DD)')
@click.option('--end', required=True, help='End date (YYYY-MM-DD)')
@click.option('--strategy', default='sma_momentum', help='Strategy name')
@click.option('--capital', type=float, default=100000.0, help='Initial capital')
@click.option('--n-folds', type=int, default=5, help='Number of forward test folds')
@click.option('--mode', type=click.Choice(['expanding', 'rolling']), default='expanding', help='Train window mode')
@click.option('--timeframe', type=click.Choice(['1m', '5m', '15m', '1h', '1d', '1Day']), default='1Day', help='Bar timeframe')
@click.pass_context
def backtest_walk_forward(ctx, symbol, start, end, strategy, capital, n_folds, mode, timeframe):
    """Walk-forward analysis: train on past, test on forward-only data."""
    client = _get_client(ctx, live=False)
    if not client:
        return
    try:
        params = {}
        if strategy == 'sma_momentum':
            params = {'lookback': 10, 'threshold_pct': 0.02}
        elif strategy == 'mean_reversion':
            params = {'lookback': 50, 'entry_z': 2.0, 'exit_z': 0.0}
        elif strategy == 'rsi':
            params = {'period': 10, 'oversold': 25.0, 'overbought': 65.0}
        wf = walk_forward_analysis(
            client=client, symbol=symbol, start=start, end=end,
            strategy_name=strategy, strategy_params=params,
            initial_capital=capital, position_size_pct=0.10,
            timeframe=timeframe, n_folds=n_folds, mode=mode,
        )
        print_walk_forward(wf)
    except Exception as e:
        console.print(f"[red]Walk-forward failed: {e}[/red]")
        if ctx.obj.get('verbose'):
            raise


@backtest.command('purged-kfold')
@click.argument('symbol', required=True)
@click.option('--start', required=True, help='Start date (YYYY-MM-DD)')
@click.option('--end', required=True, help='End date (YYYY-MM-DD)')
@click.option('--strategy', default='sma_momentum', help='Strategy name')
@click.option('--capital', type=float, default=100000.0, help='Initial capital')
@click.option('--n-splits', type=int, default=5, help='Number of folds')
@click.option('--embargo', type=float, default=0.05, help='Embargo fraction (0.0-1.0)')
@click.option('--timeframe', type=click.Choice(['1m', '5m', '15m', '1h', '1d', '1Day']), default='1Day', help='Bar timeframe')
@click.pass_context
def backtest_purged_kfold(ctx, symbol, start, end, strategy, capital, n_splits, embargo, timeframe):
    """Purged k-fold cross-validation with embargo to prevent leakage."""
    client = _get_client(ctx, live=False)
    if not client:
        return
    try:
        params = {}
        if strategy == 'sma_momentum':
            params = {'lookback': 10, 'threshold_pct': 0.02}
        elif strategy == 'mean_reversion':
            params = {'lookback': 50, 'entry_z': 2.0, 'exit_z': 0.0}
        elif strategy == 'rsi':
            params = {'period': 10, 'oversold': 25.0, 'overbought': 65.0}
        pk = purged_k_fold_cv(
            client=client, symbol=symbol, start=start, end=end,
            strategy_name=strategy, strategy_params=params,
            initial_capital=capital, position_size_pct=0.10,
            timeframe=timeframe, n_splits=n_splits, embargo_pct=embargo,
        )
        print_purged_kfold(pk)
    except Exception as e:
        console.print(f"[red]Purged k-fold failed: {e}[/red]")
        if ctx.obj.get('verbose'):
            raise


@backtest.command('bootstrap')
@click.argument('symbol', required=True)
@click.option('--start', required=True, help='Start date (YYYY-MM-DD)')
@click.option('--end', required=True, help='End date (YYYY-MM-DD)')
@click.option('--strategy', default='sma_momentum', help='Strategy name')
@click.option('--capital', type=float, default=100000.0, help='Initial capital')
@click.option('--iterations', type=int, default=200, help='Number of bootstrap iterations')
@click.option('--timeframe', type=click.Choice(['1m', '5m', '15m', '1h', '1d', '1Day']), default='1Day', help='Bar timeframe')
@click.pass_context
def backtest_bootstrap(ctx, symbol, start, end, strategy, capital, iterations, timeframe):
    """Block bootstrap resampling to estimate return distribution."""
    client = _get_client(ctx, live=False)
    if not client:
        return
    try:
        from backtest_multi import fetch_bars_via_cli
        params = {}
        if strategy == 'sma_momentum':
            params = {'lookback': 10, 'threshold_pct': 0.02}
        elif strategy == 'mean_reversion':
            params = {'lookback': 50, 'entry_z': 2.0, 'exit_z': 0.0}
        elif strategy == 'rsi':
            params = {'period': 10, 'oversold': 25.0, 'overbought': 65.0}
        bars = fetch_bars_via_cli(client, symbol, start, end, timeframe=timeframe, limit=2000)
        bs = block_bootstrap(
            bars=bars, strategy_name=strategy, strategy_params=params,
            initial_capital=capital, position_size_pct=0.10,
            timeframe=timeframe, n_iterations=iterations,
        )
        print_bootstrap(bs, symbol)
    except Exception as e:
        console.print(f"[red]Bootstrap failed: {e}[/red]")
        if ctx.obj.get('verbose'):
            raise


@backtest.command('monte-carlo')
@click.argument('symbol', required=True)
@click.option('--start', required=True, help='Start date (YYYY-MM-DD)')
@click.option('--end', required=True, help='End date (YYYY-MM-DD)')
@click.option('--strategy', default='sma_momentum', help='Strategy name')
@click.option('--capital', type=float, default=100000.0, help='Initial capital')
@click.option('--simulations', type=int, default=1000, help='Number of Monte Carlo paths')
@click.option('--timeframe', type=click.Choice(['1m', '5m', '15m', '1h', '1d', '1Day']), default='1Day', help='Bar timeframe')
@click.pass_context
def backtest_monte_carlo(ctx, symbol, start, end, strategy, capital, simulations, timeframe):
    """Monte Carlo equity path simulation from historical daily returns."""
    client = _get_client(ctx, live=False)
    if not client:
        return
    try:
        from backtest_multi import fetch_bars_via_cli, run_backtest_on_bars
        params = {}
        if strategy == 'sma_momentum':
            params = {'lookback': 10, 'threshold_pct': 0.02}
        elif strategy == 'mean_reversion':
            params = {'lookback': 50, 'entry_z': 2.0, 'exit_z': 0.0}
        elif strategy == 'rsi':
            params = {'period': 10, 'oversold': 25.0, 'overbought': 65.0}
        bars = fetch_bars_via_cli(client, symbol, start, end, timeframe=timeframe, limit=2000)
        base = run_backtest_on_bars(
            bars=bars, symbol=symbol, strategy_name=strategy,
            strategy_params=params, initial_capital=capital,
            position_size_pct=0.10, timeframe=timeframe,
        )
        mc = monte_carlo_simulation(
            base.daily_returns, initial_capital=capital,
            n_simulations=simulations,
        )
        print_monte_carlo(mc)
    except Exception as e:
        console.print(f"[red]Monte Carlo failed: {e}[/red]")
        if ctx.obj.get('verbose'):
            raise


# =============================================================================
# HELPER FUNCTIONS
# =============================================================================

def _get_client(ctx, live: bool = False, backend: str = "auto") -> Optional[AlpacaExecutionClient]:
    """Get Alpaca client from context or create new.

    backend: "auto" (default) picks CLI backend when ALPACA_BACKEND=cli,
    "cli" forces the official Alpaca CLI, "sdk" forces alpaca-py Python SDK,
    "mock" forces the dry-run mock client.
    """
    # Resolve backend: explicit arg > ctx.obj > env > auto
    if backend == "auto":
        backend = ctx.obj.get('backend', 'auto') if ctx.obj else 'auto'
    if backend == "mock":
        return create_mock_client()

    if backend == "cli" or (backend == "auto" and os.getenv("ALPACA_BACKEND") == "cli"):
        try:
            return create_cli_client(paper=not live)
        except ValueError as e:
            console.print(f"[red]{e}[/red]")
            return None

    # SDK path (default when ALPACA_BACKEND=sdk or unset)
    api_key = os.getenv("ALPACA_API_KEY")
    secret_key = os.getenv("ALPACA_SECRET_KEY")

    has_valid_creds = (api_key and secret_key and
                       api_key != "your_paper_api_key_here" and
                       secret_key != "your_paper_secret_key_here")

    if not has_valid_creds:
        console.print("[yellow]No valid Alpaca credentials - using mock client[/yellow]")
        return create_mock_client()

    try:
        return create_client(paper=not live)
    except ValueError as e:
        console.print(f"[red]{e}[/red]")
        console.print("[yellow]Run 'config init' and add API keys to .env[/yellow]")
        return None


def _print_target_portfolio(weights: Dict[str, float]):
    """Print target portfolio table"""
    if not weights:
        console.print("[yellow]No target positions[/yellow]")
        return
    
    table = Table(title="Target Portfolio")
    table.add_column("Rank", justify="right", style="dim")
    table.add_column("Symbol", style="cyan")
    table.add_column("Direction", style="magenta")
    table.add_column("Weight", justify="right", style="green")
    table.add_column("Est. Value ($100k)", justify="right")
    
    for i, (sym, wt) in enumerate(sorted(weights.items(), key=lambda x: -abs(x[1])), 1):
        direction = "LONG" if wt > 0 else "SHORT"
        table.add_row(
            str(i),
            sym,
            direction,
            f"{abs(wt)*100:.2f}%",
            f"${abs(wt)*100000:,.0f}"
        )
    console.print(table)


def _print_validation(validation: Dict):
    """Print validation results"""
    if validation['valid']:
        console.print("[green]✓ Validation PASSED[/green]")
    else:
        console.print("[red]✗ Validation FAILED[/red]")
        for v in validation['violations']:
            console.print(f"  [red]• {v}[/red]")
    
    for w in validation.get('warnings', []):
        console.print(f"  [yellow]⚠ {w}[/yellow]")
    
    console.print(f"  Gross: {validation['target_gross']:.1%} | Net: {validation['target_net']:.1%} | Turnover: {validation['turnover']:.1%}")


def _print_execution_result(result: Dict, dry_run: bool):
    """Print execution results"""
    prefix = "[yellow]DRY RUN[/yellow]" if dry_run else "[green]LIVE[/green]"
    
    if result.get('orders'):
        console.print(f"\n{prefix} Orders placed: {len(result['orders'])}")
        for o in result['orders']:
            if 'est_value' in o:
                console.print(f"  {o['symbol']:8s} | {o['side']:4s} | {o.get('qty', 0):>10} | ~${o.get('est_value', 0):,.0f}")
            else:
                console.print(f"  {o.get('symbol', 'N/A'):8s} | {o.get('side', 'N/A'):4s} | {o.get('qty', 0):>10} | ID: {str(o.get('order_id', 'N/A'))[:8]}...")
    
    if result.get('skipped'):
        console.print(f"\nSkipped: {len(result['skipped'])}")
        for s in result['skipped'][:5]:
            console.print(f"  {s['symbol']:8s} | {s['reason']}")
        if len(result['skipped']) > 5:
            console.print(f"  ... and {len(result['skipped']) - 5} more")
    
    if result.get('errors'):
        console.print(f"\n[red]Errors: {len(result['errors'])}[/red]")
        for e in result['errors']:
            console.print(f"  [red]• {e}[/red]")


# =============================================================================
# ENTRY POINT
# =============================================================================

if __name__ == '__main__':
    cli()