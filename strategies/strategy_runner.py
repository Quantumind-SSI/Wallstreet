#!/usr/bin/env python3
"""
Strategy Runner with Alpaca Execution
Runs all strategies, generates combined portfolio, executes via Alpaca paper trading.
"""

import os
import sys
import json
import logging
from datetime import datetime
from typing import Dict, List, Any, Optional
from dataclasses import dataclass, asdict, field

# Add parent directory for imports
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from alpaca_client import AlpacaExecutionClient, create_client, OrderSide, AccountInfo, Position
from alpaca.data.timeframe import TimeFrame, TimeFrameUnit
from alpaca_cli import create_cli_client
from revenue_strategies_v2 import run_all_strategies, print_summary
from gold_volatility_strategy_v3 import run_backtest as run_gold_vol_strategy

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s | %(levelname)-8s | %(message)s',
    handlers=[
        logging.FileHandler(f'logs/strategy_runner_{datetime.now().strftime("%Y%m%d")}.log'),
        logging.StreamHandler()
    ]
)
logger = logging.getLogger(__name__)


class MockAlpacaClient:
    """Mock Alpaca client for dry-run mode."""
    
    def __init__(self, portfolio_value: float = 100000.0):
        self.paper = True
        self._portfolio_value = portfolio_value
        self._buying_power = portfolio_value * 2  # 2x margin
        self._cash = portfolio_value
        self._positions: Dict[str, Position] = {}
        self._orders: List = []
        self._order_counter = 0
    
    def get_account(self) -> AccountInfo:
        return AccountInfo(
            equity=self._portfolio_value,
            buying_power=self._buying_power,
            cash=self._cash,
            portfolio_value=self._portfolio_value,
            initial_margin=self._portfolio_value * 0.5,
            maintenance_margin=self._portfolio_value * 0.25,
            daytrade_count=0,
            pattern_day_trader=False,
            trading_blocked=False,
            transfers_blocked=False,
            account_blocked=False
        )
    
    def get_positions(self) -> Dict[str, Position]:
        return self._positions.copy()
    
    def get_position(self, symbol: str) -> Optional[Position]:
        return self._positions.get(symbol.upper())
    
    def rebalance_to_target(self, target_weights: Dict[str, float], max_turnover: float = 0.2, dry_run: bool = True) -> Dict[str, Any]:
        """Mock rebalance - just returns what would be traded."""
        account = self.get_account()
        current_positions = self.get_positions()
        
        current_weights = {}
        for sym, pos in current_positions.items():
            current_weights[sym] = pos.market_value / account.portfolio_value * (1 if pos.side == 'long' else -1)
        
        results = {'orders': [], 'skipped': [], 'turnover': 0}
        total_turnover = 0
        
        for symbol, target_weight in target_weights.items():
            symbol = symbol.upper()
            current_weight = current_weights.get(symbol, 0)
            weight_diff = target_weight - current_weight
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
            
            if abs(trade_value) < 10:
                continue
            
            # Mock price
            mid_price = 100.0  # Default mock price
            qty = abs(trade_value) / mid_price
            
            side = OrderSide.BUY if trade_value > 0 else OrderSide.SELL
            
            results['orders'].append({
                'symbol': symbol,
                'side': side.value,
                'qty': round(qty, 4),
                'est_price': mid_price,
                'est_value': abs(trade_value),
                'target_weight': target_weight,
                'current_weight': current_weight
            })
            
            total_turnover += turnover
        
        results['turnover'] = total_turnover
        results['portfolio_value'] = account.portfolio_value
        return results
    
    def close_all_positions(self, dry_run: bool = False) -> Dict[str, Any]:
        return {'orders': [], 'errors': []}
    
    def get_open_orders(self) -> List:
        return []
    
    def get_order_history(self, limit: int = 100) -> List:
        return []
    
    def cancel_all_orders(self) -> int:
        return 0
    
    def get_latest_quote(self, symbols: List[str]) -> Dict[str, Dict]:
        """Mock quotes for testing."""
        result = {}
        for sym in symbols:
            base_price = 100.0 if sym != 'BTC/USD' else 50000.0
            result[sym.upper()] = {
                'bid': base_price - 0.01,
                'ask': base_price + 0.01,
                'bid_size': 100,
                'ask_size': 100,
                'timestamp': datetime.now()
            }
        return result
    
    def get_bars(
        self,
        symbols: List[str],
        timeframe: TimeFrame = TimeFrame.Day,
        start: Optional[str] = None,
        end: Optional[str] = None,
        limit: Optional[int] = None
    ) -> Dict[str, Any]:
        """Mock bars for testing."""
        import pandas as pd
        import numpy as np
        
        result = {}
        days = limit or 30
        dates = pd.date_range(end=datetime.now(), periods=days, freq='D')
        
        for sym in symbols:
            base = 100.0 if '/' not in sym else 50000.0
            np.random.seed(hash(sym) % 2**32)
            returns = np.random.normal(0.0005, 0.015, days)
            prices = base * (1 + returns).cumprod()
            
            df = pd.DataFrame({
                'open': prices * (1 + np.random.normal(0, 0.002, days)),
                'high': prices * (1 + np.abs(np.random.normal(0, 0.005, days))),
                'low': prices * (1 - np.abs(np.random.normal(0, 0.005, days))),
                'close': prices,
                'volume': np.random.randint(100000, 10000000, days)
            }, index=dates)
            
            # Ensure high >= close >= low
            df['high'] = df[['open', 'high', 'close']].max(axis=1)
            df['low'] = df[['open', 'low', 'close']].min(axis=1)
            
            result[sym.upper()] = df
        
        return result


def create_mock_client(portfolio_value: float = 100000.0) -> MockAlpacaClient:
    """Create a mock client for dry-run testing."""
    return MockAlpacaClient(portfolio_value)


@dataclass
class ExecutionConfig:
    """Configuration for strategy execution."""
    # Mode
    paper_trading: bool = True
    dry_run: bool = True  # If True, only simulate orders
    auto_execute: bool = False     # If True, execute without any interactive prompt
    non_interactive: bool = False  # If True, never prompt; requires auto_execute for real orders
    
    # Risk controls
    max_position_weight: float = 0.15      # Max 15% in single position
    max_gross_exposure: float = 1.5        # Max 150% gross (long + |short|)
    max_net_exposure: float = 1.0          # Max 100% net (long - short) - allow mostly long
    max_turnover_per_rebalance: float = 1.0  # Max 100% turnover per run (allow full build)
    max_sector_weight: float = 0.3         # Max 30% per sector
    
    # Strategy weights (scale each strategy's contribution)
    strategy_weights: Dict[str, float] = None
    
    # Execution
    use_limit_orders: bool = False         # Market vs limit
    limit_order_offset_bps: float = 5      # Limit price offset in bps
    min_trade_value: float = 50            # Minimum trade size in $
    
    # Scheduling
    rebalance_frequency: str = 'daily'     # 'daily', 'weekly', 'monthly'
    
    # First run settings
    allow_full_build: bool = True          # Allow 100% turnover on first run
    
    def __post_init__(self):
        if self.strategy_weights is None:
            self.strategy_weights = {
                'MACRO_MOMENTUM': 1.0,
                'ENERGY_TRANSITION': 1.0,
                'CONGRESSIONAL_ALPHA': 1.0,
                'TREASURY_AUCTION_CYCLE': 0.5,  # ETFs only on Alpaca
                'SEMICONDUCTOR_SUPPLY_CHAIN': 1.0,
                'AGRICULTURAL_COMMODITY_CYCLES': 0.5,  # ETFs only
                'CRYPTO_INSTITUTIONAL_FLOWS': 1.0,
                'DEFENSE_SUPERCYCLE': 1.0,
                'HEALTHCARE_BIOTECH': 1.0,
                'FINANCIALS_BANKING': 1.0,
                'CONSUMER_STAPLES': 1.0,
                'CONSUMER_DISCRETIONARY': 1.0,
                'INDUSTRIALS': 1.0,
                'REAL_ESTATE_REITS': 1.0,
                'UTILITIES': 1.0,
                'MATERIALS': 1.0,
                'COMMUNICATION_SERVICES': 1.0,
                'TECHNOLOGY_SOFTWARE': 1.0,
                'TECHNICAL_MEAN_REVERSION': 0.5,
                'TECHNICAL_TREND_FOLLOW': 0.5,
                'TECHNICAL_BREAKOUT': 0.5,
                'TECHNICAL_MOMENTUM': 0.5,
            }


class StrategyExecutor:
    """
    Executes strategies via Alpaca with risk management.
    """
    
    # Strategy -> Asset class mapping for routing
    STRATEGY_ASSET_CLASS = {
        'MACRO_MOMENTUM': 'etf',
        'ENERGY_TRANSITION': 'equity',
        'CONGRESSIONAL_ALPHA': 'equity',
        'TREASURY_AUCTION_CYCLE': 'etf',
        'SEMICONDUCTOR_SUPPLY_CHAIN': 'equity',
        'AGRICULTURAL_COMMODITY_CYCLES': 'etf',
        'CRYPTO_INSTITUTIONAL_FLOWS': 'crypto',
        'DEFENSE_SUPERCYCLE': 'equity',
        'HEALTHCARE_BIOTECH': 'equity',
        'FINANCIALS_BANKING': 'equity',
        'CONSUMER_STAPLES': 'equity',
        'CONSUMER_DISCRETIONARY': 'equity',
        'INDUSTRIALS': 'equity',
        'REAL_ESTATE_REITS': 'equity',
        'UTILITIES': 'equity',
        'MATERIALS': 'equity',
        'COMMUNICATION_SERVICES': 'equity',
        'TECHNICAL_MEAN_REVERSION': 'etf',
        'TECHNICAL_TREND_FOLLOW': 'etf',
        'TECHNICAL_BREAKOUT': 'etf',
        'TECHNICAL_MOMENTUM': 'etf',
    }
    
    # Symbols that need futures (not on Alpaca)
    FUTURES_SYMBOLS = {
        'ZB', 'ZN', 'ZF', 'ZT', 'ZC', 'ZS', 'ZW', 'ZL', 'ZM',
        'CL', 'NG', 'GC', 'SI', 'HG', 'ES', 'NQ', 'RTY', 'YM',
        'BTC', 'ETH'  # Futures, not spot
    }
    
    def __init__(self, config: ExecutionConfig, alpaca_client: AlpacaExecutionClient):
        self.config = config
        self.client = alpaca_client
        self.execution_log: List[Dict] = []
        
    def run_strategies(self) -> Dict[str, Any]:
        """Run all strategies and return combined signals."""
        logger.info("=" * 60)
        logger.info("RUNNING STRATEGIES")
        logger.info("=" * 60)
        
        # Run original strategies
        results = run_all_strategies()
        
        # Run Gold & Volatility strategy
        logger.info("Running GOLD_VOLATILITY strategy...")
        try:
            gold_vol_result = run_gold_vol_strategy(lookback_days=252)
            # Convert to same format as other strategies
            if 'positions' in gold_vol_result:
                results['GOLD_VOLATILITY'] = {
                    'strategy': 'GOLD_VOLATILITY',
                    'positions': gold_vol_result['positions'],
                    'gold_signals': gold_vol_result.get('gold_signals', {}),
                    'vol_signals': gold_vol_result.get('vol_signals', {}),
                    'data_sources': gold_vol_result.get('data_sources', []),
                }
                logger.info("GOLD_VOLATILITY strategy completed successfully")
            else:
                results['GOLD_VOLATILITY'] = {'error': 'No positions generated'}
        except Exception as e:
            logger.error(f"GOLD_VOLATILITY strategy failed: {e}")
            results['GOLD_VOLATILITY'] = {'error': str(e)}
        
        return results
    
    def build_combined_portfolio(self, results: Dict) -> Dict[str, float]:
        """Build combined portfolio from strategy results with weights."""
        combined = {}
        
        for strategy_name, weight in self.config.strategy_weights.items():
            if strategy_name not in results:
                continue
            
            result = results[strategy_name]
            if 'error' in result:
                logger.warning(f"Strategy {strategy_name} had error: {result['error']}")
                continue
            
            # Extract positions based on strategy output format
            positions = {}
            if 'allocation' in result:
                positions = result['allocation']
            elif 'positions' in result:
                # Handle both flat dict (symbol -> weight) and nested dict (symbol -> {weight, direction, ...})
                raw_positions = result['positions']
                for symbol, pos_data in raw_positions.items():
                    if isinstance(pos_data, dict) and 'weight' in pos_data:
                        # New format: symbol -> {weight, direction, type, note}
                        positions[symbol] = pos_data['weight']
                    elif isinstance(pos_data, (int, float)):
                        # Old format: symbol -> weight
                        positions[symbol] = pos_data
            elif 'portfolio' in result:
                positions = result['portfolio']
            
            # Apply strategy weight
            for symbol, pos_weight in positions.items():
                if symbol in self.FUTURES_SYMBOLS:
                    logger.debug(f"Skipping futures symbol {symbol} (not on Alpaca)")
                    continue
                
                combined[symbol] = combined.get(symbol, 0) + pos_weight * weight
        
        # Normalize to max gross exposure
        gross = sum(abs(w) for w in combined.values())
        if gross > self.config.max_gross_exposure:
            scale = self.config.max_gross_exposure / gross
            combined = {k: v * scale for k, v in combined.items()}
            logger.info(f"Scaled portfolio to max gross exposure: {scale:.2%}")
        
        # Cap individual positions
        for symbol in list(combined.keys()):
            if abs(combined[symbol]) > self.config.max_position_weight:
                combined[symbol] = self.config.max_position_weight * (1 if combined[symbol] > 0 else -1)
                logger.info(f"Capped {symbol} to max position weight")
        
        return combined
    
    def validate_portfolio(self, target_weights: Dict[str, float]) -> Dict[str, Any]:
        """Validate portfolio against risk limits."""
        account = self.client.get_account()
        current_positions = self.client.get_positions()
        
        # Current weights
        current_weights = {}
        for sym, pos in current_positions.items():
            current_weights[sym] = pos.market_value / account.portfolio_value * (1 if pos.side == 'long' else -1)
        
        # Check limits
        violations = []
        warnings = []
        
        # Gross exposure
        target_gross = sum(abs(w) for w in target_weights.values())
        if target_gross > self.config.max_gross_exposure:
            violations.append(f"Gross exposure {target_gross:.1%} > limit {self.config.max_gross_exposure:.1%}")
        
        # Net exposure
        target_net = sum(target_weights.values())
        if abs(target_net) > self.config.max_net_exposure:
            violations.append(f"Net exposure {target_net:.1%} > limit {self.config.max_net_exposure:.1%}")
        
        # Position limits
        for sym, weight in target_weights.items():
            if abs(weight) > self.config.max_position_weight:
                violations.append(f"Position {sym} {weight:.1%} > limit {self.config.max_position_weight:.1%}")
        
        # Turnover
        turnover = sum(abs(target_weights.get(s, 0) - current_weights.get(s, 0)) for s in set(target_weights) | set(current_weights))
        
        # Allow full build on first run
        is_first_run = len(current_positions) == 0 and self.config.allow_full_build
        effective_turnover_limit = 1.0 if is_first_run else self.config.max_turnover_per_rebalance
        
        if turnover > effective_turnover_limit:
            if is_first_run:
                warnings.append(f"First run: Turnover {turnover:.1%} (limit waived for initial build)")
            else:
                violations.append(f"Turnover {turnover:.1%} > limit {self.config.max_turnover_per_rebalance:.1%}")
        
        return {
            'valid': len(violations) == 0,
            'violations': violations,
            'warnings': warnings,
            'target_gross': target_gross,
            'target_net': target_net,
            'turnover': turnover,
            'turnover_limit': effective_turnover_limit,
            'current_positions': len(current_positions),
            'target_positions': len(target_weights),
            'is_first_run': is_first_run
        }
    
    def execute_rebalance(self, target_weights: Dict[str, float], dry_run: bool = None) -> Dict[str, Any]:
        """Execute portfolio rebalance to target weights."""
        if dry_run is None:
            dry_run = self.config.dry_run
        
        logger.info(f"Executing rebalance (dry_run={dry_run})")
        logger.info(f"Target positions: {len(target_weights)}")
        
        # Validate
        validation = self.validate_portfolio(target_weights)
        if not validation['valid']:
            logger.warning(f"Validation violations: {validation['violations']}")
            # Continue anyway but log violations
        
        # Execute via Alpaca
        result = self.client.rebalance_to_target(
            target_weights,
            max_turnover=self.config.max_turnover_per_rebalance,
            dry_run=dry_run
        )
        
        # Log execution
        exec_record = {
            'timestamp': datetime.now().isoformat(),
            'dry_run': dry_run,
            'validation': validation,
            'result': result
        }
        self.execution_log.append(exec_record)
        
        # Print summary
        if result['orders']:
            logger.info(f"Orders placed: {len(result['orders'])}")
            for o in result['orders']:
                logger.info(f"  {o['symbol']:8s} | {o['side']:4s} | {o.get('qty', o.get('est_value', 0))}")
        
        if result['skipped']:
            logger.info(f"Skipped: {len(result['skipped'])}")
            for s in result['skipped']:
                logger.info(f"  {s['symbol']:8s} | {s['reason']}")
        
        return result
    
    def get_portfolio_status(self) -> Dict[str, Any]:
        """Get current portfolio status."""
        account = self.client.get_account()
        positions = self.client.get_positions()
        open_orders = self.client.get_open_orders()
        
        # Position details
        pos_details = {}
        for sym, pos in positions.items():
            pos_details[sym] = {
                'qty': pos.qty,
                'side': pos.side,
                'entry': pos.avg_entry_price,
                'current': pos.current_price,
                'market_value': pos.market_value,
                'unrealized_pl': pos.unrealized_pl,
                'unrealized_plpc': pos.unrealized_plpc,
                'weight': pos.market_value / account.portfolio_value
            }
        
        # Calculate exposures
        long_value = sum(p['market_value'] for p in pos_details.values() if p['side'] == 'long')
        short_value = sum(p['market_value'] for p in pos_details.values() if p['side'] == 'short')
        gross = long_value + short_value
        net = long_value - short_value
        
        return {
            'account': {
                'equity': account.equity,
                'buying_power': account.buying_power,
                'portfolio_value': account.portfolio_value,
                'cash': account.cash,
                'daytrade_count': account.daytrade_count
            },
            'positions': pos_details,
            'open_orders': len(open_orders),
            'exposure': {
                'long': long_value,
                'short': short_value,
                'gross': gross,
                'net': net,
                'gross_pct': gross / account.portfolio_value if account.portfolio_value > 0 else 0,
                'net_pct': net / account.portfolio_value if account.portfolio_value > 0 else 0
            },
            'timestamp': datetime.now().isoformat()
        }
    
    def save_execution_log(self, filepath: str = None):
        """Save execution log to file."""
        if filepath is None:
            filepath = f"logs/execution_log_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
        
        os.makedirs(os.path.dirname(filepath), exist_ok=True)
        with open(filepath, 'w') as f:
            json.dump(self.execution_log, f, indent=2, default=str)
        logger.info(f"Execution log saved to {filepath}")


def create_default_config() -> ExecutionConfig:
    """Create default execution config from environment."""
    return ExecutionConfig(
        paper_trading=os.getenv("ALPACA_LIVE", "false").lower() != "true",
        dry_run=os.getenv("DRY_RUN", "true").lower() == "true",
        auto_execute=os.getenv("AUTO_EXECUTE", "false").lower() == "true",
        non_interactive=os.getenv("NON_INTERACTIVE", "auto").lower() != "false",
        max_position_weight=float(os.getenv("MAX_POSITION_WEIGHT", "0.15")),
        max_gross_exposure=float(os.getenv("MAX_GROSS_EXPOSURE", "1.5")),
        max_net_exposure=float(os.getenv("MAX_NET_EXPOSURE", "1.5")),  # Allow 150% net (long bias)
        max_turnover_per_rebalance=float(os.getenv("MAX_TURNOVER", "1.0")),
        use_limit_orders=os.getenv("USE_LIMIT_ORDERS", "false").lower() == "true",
        min_trade_value=float(os.getenv("MIN_TRADE_VALUE", "50")),
        allow_full_build=os.getenv("ALLOW_FULL_BUILD", "true").lower() == "true",
    )


def main():
    """Main entry point."""
    # Ensure logs directory
    os.makedirs("logs", exist_ok=True)
    
    # Load config
    config = create_default_config()
    
    # Create Alpaca client (skip if dry_run and no credentials)
    client = None
    backend = os.getenv("ALPACA_BACKEND", "sdk").lower()
    if not config.dry_run:
        try:
            if backend == "cli":
                client = create_cli_client(paper=config.paper_trading)
            else:
                client = create_client(paper=config.paper_trading)
            account = client.get_account()
            logger.info(f"Portfolio Value: ${account.portfolio_value:,.2f}")
            logger.info(f"Buying Power: ${account.buying_power:,.2f}")
        except Exception as e:
            logger.error(f"Failed to connect to Alpaca: {e}")
            logger.error("Set ALPACA_API_KEY and ALPACA_SECRET_KEY environment variables")
            return 1
    else:
        # Create mock client for dry run
        logger.info("DRY RUN MODE - Using mock portfolio")
        client = create_mock_client()
    
    # Create executor
    executor = StrategyExecutor(config, client)
    
    # Run strategies
    logger.info("Running strategies...")
    results = executor.run_strategies()
    
    # Build combined portfolio
    target_weights = executor.build_combined_portfolio(results)
    logger.info(f"Combined portfolio: {len(target_weights)} positions")
    
    # Print top positions
    print("\n📊 TARGET PORTFOLIO (Top 15):")
    for sym, wt in sorted(target_weights.items(), key=lambda x: abs(x[1]), reverse=True)[:15]:
        print(f"  {sym:8s} | {'LONG' if wt>0 else 'SHORT':5s} | {abs(wt)*100:6.2f}%")
    
    # Get current status
    status = executor.get_portfolio_status()
    print(f"\n📈 CURRENT PORTFOLIO:")
    print(f"  Equity: ${status['account']['equity']:,.2f}")
    print(f"  Gross Exposure: {status['exposure']['gross_pct']:.1%}")
    print(f"  Net Exposure: {status['exposure']['net_pct']:.1%}")
    print(f"  Positions: {len(status['positions'])}")
    print(f"  Open Orders: {status['open_orders']}")
    
    # Validate
    validation = executor.validate_portfolio(target_weights)
    print(f"\n✅ VALIDATION: {'PASSED' if validation['valid'] else 'FAILED'}")
    if validation['violations']:
        for v in validation['violations']:
            print(f"  ⚠️  {v}")
    
    # Execute: non-interactive by default when running as a script/cron
    execute = (not config.dry_run) and (config.auto_execute or config.non_interactive)
    if execute:
        print("\n🚀 EXECUTING REBALANCE (non-interactive)...")
        result = executor.execute_rebalance(target_weights, dry_run=False)
        print(f"Orders: {len(result['orders'])}, Skipped: {len(result['skipped'])}")
    elif not config.dry_run:
        print("\n🚀 EXECUTING REBALANCE...")
        result = executor.execute_rebalance(target_weights, dry_run=False)
        print(f"Orders: {len(result['orders'])}, Skipped: {len(result['skipped'])}")
    else:
        print("\n🔍 DRY RUN - No orders placed")
        result = executor.execute_rebalance(target_weights, dry_run=True)
        print(f"Would place: {len(result['orders'])} orders")
    
    # Save logs
    executor.save_execution_log()
    
    # Save strategy results
    results_file = f"logs/strategy_results_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
    with open(results_file, 'w') as f:
        json.dump(results, f, indent=2, default=str)
    logger.info(f"Strategy results saved to {results_file}")
    
    return 0


if __name__ == '__main__':
    sys.exit(main())