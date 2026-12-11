# Wallstreet — Alpaca CLI Strategy Backtesting & Validation Engine

> Institutional-grade strategy backtesting and validation for retail traders.  
> Built on the official Alpaca CLI with rigorous, out-of-sample sampling methods that prevent look-ahead bias, overfitting, and data snooping.

---

[![GitHub](https://img.shields.io/badge/GitHub-Quantumind-SSI%2FWallstreet-blue?logo=github)](https://github.com/Quantumind-SSI/Wallstreet)
[![Python](https://img.shields.io/badge/Python-3.11-blue?logo=python)](https://www.python.org/)
[![Alpaca CLI](https://img.shields.io/badge/Alpaca-CLI-orange)](https://github.com/alpacahq/cli)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

---

## The Problem

Most retail backtesters lie.

They show you "past performance" that:
- **Look-aheads** into the future (survivorship bias)
- **Overfits** to a single time regime that won't repeat
- **Ignores** parameter sensitivity (curve-fitting)
- **Never validates** on unseen market data

Result: strategies that look amazing in backtests and bleed money live.

---

## The Solution: Nine-Pass Validation

Wallstreet doesn't just backtest — it **validates**. Every strategy goes through a rigorous nine-pass gauntlet before it's deemed tradeable:

| Pass | What it does | Why it matters |
|------|-------------|----------------|
| **1. Baseline Sweep** | All 5 strategies × 11 symbols × full parameter grid | Finds candidates, not promises |
| **2. Walk-Forward** | Train on past, test on forward-only windows | Simulates live trading |
| **3. Purged k-Fold CV** | Embargo-gapped folds prevent leakage | No train/test contamination |
| **4. Block Bootstrap** | Resamples contiguous return blocks | Preserves autocorrelation |
| **5. Monte Carlo** | 1,000 simulated equity paths | Probability of profit, VaR |
| **6. Parameter Stability** | CV of returns across folds | Flags curve-fit parameters |
| **7. Expanded Grids** | Finer parameter granularity around winners | Confirms robustness |
| **8. Out-of-Sample** | Different time window, different regime | Regime-change proof |
| **9. Consolidated Portfolio** | Equal-weight combo + CLI smoke test | Production-ready |

---

## What We Found (Real Alpaca Paper Data)

Validated against **real Alpaca market data** (2025-12-01 → 2026-07-31, 167 bars per symbol), paper-trading account with $100,000 equity.

### 🏆 Top Performer: QLD RSI
| Metric | Value |
|--------|-------|
| **Return** | +4.09% |
| **Sharpe** | +3.27 |
| **Max Drawdown** | 0.54% |
| **Trades** | 2 |
| **Win Rate** | 100% |
| **Parameters** | period=21, oversold=35, overbought=75 |
| **Out-of-Sample** | +1.15%, Sharpe 2.68, 0% DD |

### 🥈 Runner-Up: XLE SMA Momentum
| Metric | Value |
|--------|-------|
| **Return** | +2.91% |
| **Sharpe** | +2.23 |
| **Max Drawdown** | 1.61% |
| **Trades** | 4 |
| **Win Rate** | 50% |
| **Parameters** | lookback=10, threshold=0.02 |
| **Out-of-Sample** | Holds up (walk-forward +0.26%) |

### 📊 Monte Carlo (1,000 paths)
- **Probability of profit**: 96%–100%
- **Mean final equity**: ~+3.2%
- **5th percentile**: ~$9,200 (VaR 95%)

---

## How It Works

### 1. Connect to Alpaca
```bash
# Set your paper trading keys
export ALPACA_API_KEY=your_key
export ALPACA_SECRET_KEY=your_secret
export ALPACA_LIVE=false

# Verify connection
python strategies/cli.py test
```

### 2. Run a Backtest
```bash
python strategies/cli.py backtest run XLE QLD SPY \
  --start 2025-12-01 --end 2026-07-31 \
  --capital 100000 --timeframe 1d \
  --strategy momentum    # or: trend (dual-SMA + MACD alignment)
```

### 3. Run Nine-Pass Validation
```bash
python strategies/nine_pass_validation.py
```

### 4. Rebalance Execution Reliability

`rebalance_to_target` (the single execution choke point used by both `cli.py position rebalance` and `strategy_runner.py`) is failure-safe against floating orders — orders accepted by the submit endpoint but never filled (this happened on 2026-12-11: 140 orders sat pending for 2.5h during an Alpaca API outage):

1. **Pre-flight** — probes the account + orders endpoints; aborts before placing any order if Alpaca isn't answering
2. **Pre-clean** — cancels stale zero-fill orders left by earlier runs
3. **Batched submission** — chunks of `REBALANCE_BATCH_SIZE` (sells first, so buys have sale proceeds) instead of one burst
4. **Post-flight** — waits `REBALANCE_VERIFY_SECONDS`, then cancels anything still unfilled
5. **Watchdog** — `monitor_alerts.py` independently re-checks every poll: open unfilled orders older than `MONITOR_STUCK_ORDER_MINUTES` are alerted and auto-cancelled

All knobs are in `.env.example`.

### 5. Live Monitoring (alert daemon)

```bash
cd strategies
python monitor_alerts.py            # headless daemon, polls every 15s
python monitor_alerts.py --once     # evaluate all rules once, print summary, exit
```

Alerts only — no dashboard, no web dependency. Pushes to **Telegram** (`TELEGRAM_BOT_TOKEN` + `TELEGRAM_CHAT_ID`) and/or **Slack** (`SLACK_WEBHOOK_URL`); with no channel configured it runs as a heartbeat log.

Alert rules:
- **Fills** — any new fill since the previous poll, with symbol/side/qty/price
- **Daily loss** — equity vs the day's start (`MONITOR_DAILY_LOSS_PCT`, default 3%)
- **Margin** — equity / maintenance margin below `MONITOR_MARGIN_ALERT_LEVEL` (default 150%)
- **Position** — any single name down more than `MONITOR_POSITION_LOSS_PCT` (default 15%), once per symbol per day
- **Gate** — every new rebalance log: blocked/passed targets + orders placed (dry-run vs live)
- **Blocked account** — Alpaca trading/account flags
- **Stale** — the Alpaca poll itself failing
- **Digest** — one daily summary after `MONITOR_DIGEST_HOUR` (machine local time, default 16:00)

Day start equity, digest marker, gate-log cursor and per-symbol alert state persist in `logs/monitor_alerts_state.json`, so restarts don't re-fire or lose baselines.

**Run as an always-on service** (launchd, installed on this machine as `com.revenue.alpaca-alerts`; replaced the earlier web-dashboard service, which is currently unloaded):

```bash
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.revenue.alpaca-alerts.plist  # start
launchctl kickstart -k gui/$(id -u)/com.revenue.alpaca-alerts                            # restart
launchctl bootout    gui/$(id -u) com.revenue.alpaca-alerts                              # stop
launchctl list | grep revenue                                                             # status
```

Logs: `logs/monitor_alerts_YYYYMMDD.log` (service stdout/stderr in `logs/monitor_alerts_std*.log`).

**Optional web dashboard** (`strategies/web_monitor.py`, currently unloaded) if you ever want the visual version — FastAPI dashboard + JSON API on `http://127.0.0.1:8000`, separate launchd label `com.revenue.alpaca-monitor`.

### 6. Finance Blog (data-driven publishing)

`strategies/blog_publisher.py` turns live system data into dated, factual posts — five scheduled slots per day, static HTML + Markdown, RSS:

| Slot | When (ET) | Content |
|---|---|---|
| `pre_market` | 08:30 Mon–Fri | Prior-session universe recap, pre-market quotes, book snapshot, day's plan |
| `market_open` | 09:35 Mon–Fri | Opening gaps, entry-gate alignment of top holdings, last rebalance outcome |
| `midday` | 12:00 Mon–Fri | Movers, portfolio day progress, verbatim system alert digest |
| `post_market` | 16:15 Mon–Fri | P&L, winners/losers, exposure/margin, fills, gate outcome, book structure |
| `weekly_review` | Sat 09:00 | 7-day performance, universe weekly moves, momentum-vs-trend evaluation |

```bash
cd strategies
python blog_publisher.py post --slot post_market          # publish one
python blog_publisher.py post --slot post_market --dry-run # preview, write nothing
python blog_publisher.py --cron                            # cron lines
./cron_setup.sh install                                     # includes blog slots
```

- Output: `docs/blog/` — `posts/<date>-<slot>.html` + `.md`, `index.html`, `rss.xml`, `posts.json`; GitHub-Pages ready (Settings → Pages → source: `main` / `docs`)
- **Every number is sourced**: Alpaca bars/quotes/account/orders, execution logs (entry gate), the alert log, or the review JSON. Quotes failing validation (bad bid/ask, implausible gaps) are excluded and disclosed in the post
- Privacy: `BLOG_PORTFOLIO_MODE=aggregate` (default: counts, percentages, weights, per-position P&L — no absolute account balances), `full` (absolute figures), `market` (market data only)
- Styling/titles via `BLOG_TITLE`, `BLOG_AUTHOR`, `BLOG_BASE_URL`, `BLOG_UNIVERSE`, `BLOG_WATCHLIST_SIZE`

### 7. Walk-Forward Analysis
```bash
python strategies/cli.py backtest walk-forward XLE \
  --start 2025-12-01 --end 2026-07-31 \
  --n-folds 5 --mode expanding
```

### 5. Purged k-Fold CV
```bash
python strategies/cli.py backtest purged-kfold XLE \
  --start 2025-12-01 --end 2026-07-31 \
  --n-splits 5 --embargo 0.05
```

### 6. Block Bootstrap
```bash
python strategies/cli.py backtest bootstrap XLE \
  --start 2025-12-01 --end 2026-07-31 \
  --iterations 200
```

### 7. Monte Carlo Simulation
```bash
python strategies/cli.py backtest monte-carlo XLE \
  --start 2025-12-01 --end 2026-07-31 \
  --simulations 1000
```

---

## Architecture

```
strategies/
├── cli.py                 # Click-based CLI (backtest, walk-forward, bootstrap, Monte Carlo)
├── backtest.py            # Single-symbol backtest engine
├── backtest_multi.py      # Multi-strategy sweep + portfolio aggregation
├── sampling.py            # Walk-forward, purged k-fold, block bootstrap, Monte Carlo, parameter stability
├── nine_pass_validation.py # Nine-pass iterative validation harness
├── momentum_trend_review.py # Momentum vs trend review: 8 calendar-year blocks,
│                            # slippage costs, exposure-matched + randomized
│                            # baselines, bootstrap CIs
├── alpaca_cli.py          # Official Alpaca CLI wrapper
├── alpaca_client.py       # Alpaca Python SDK execution client
├── strategy_runner.py     # Strategy execution runner (with entry gate)
├── web_monitor.py         # Live monitoring web service (dashboard + JSON API + alerts)
├── revenue_strategies.py  # Core strategy logic
├── revenue_strategies_v2.py
├── technical_strategies.py
├── model_trading_agent.py
├── gold_volatility_strategy.py (v1-v3)
├── intraday_tactical.py
├── premarket_checklist.py
├── cron_setup.sh
└── signals_to_alpaca.md
```

### Strategies Implemented
| Strategy | Description |
|----------|-------------|
| **SMA Momentum** | BUY when close > SMA×(1+thresh), SELL when close < SMA×(1-thresh) |
| **Dual MA Crossover** | BUY on fast cross above slow, SELL on cross below |
| **Mean Reversion** | BUY when z-score < -entry_z, SELL when z-score > exit_z |
| **RSI** | BUY when RSI < oversold, SELL when RSI > overbought |
| **Bollinger Bands** | BUY below lower band, SELL above upper band |

### Symbols Validated
SPY, QLD, TLT, GLD, QQQ, IWM, EEM, EFA, XLU, XLE, XLF

---

## Why Wallstreet?

| Feature | Typical Retail Backtester | Wallstreet |
|---------|--------------------------|------------|
| Look-ahead bias | ❌ Common | ✅ Eliminated |
| Train/test leakage | ❌ Ignored | ✅ Purged k-fold + embargo |
| Overfitting detection | ❌ None | ✅ Parameter stability (CV) |
| Out-of-sample testing | ❌ Rare | ✅ Dedicated pass + different regime |
| Monte Carlo validation | ❌ None | ✅ 1,000-path equity simulation |
| Block bootstrap | ❌ None | ✅ Autocorrelation-preserving |
| Walk-forward simulation | ❌ None | ✅ Expanding & rolling windows |
| CLI + paper trading | ❌ SDK only | ✅ Official Alpaca CLI |
| Production smoke test | ❌ No | ✅ Pass 9 |

---

## Quick Start

```bash
# Clone
git clone https://github.com/Quantumind-SSI/Wallstreet.git
cd Wallstreet

# Install dependencies
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt  # or use the existing .venv

# Configure
cp .env.example .env
# Edit .env with your Alpaca paper trading keys

# Test connection
cd strategies && python cli.py test

# Run validation
python nine_pass_validation.py
```

---

## Roadmap

- [ ] Live paper trading execution (not just backtest)
- [ ] Additional symbols (crypto, forex, international)
- [ ] Portfolio optimization (Kelly criterion, risk parity)
- [ ] Real-time alerting (Telegram, Slack, email)
- [ ] Strategy ML meta-layer (regime detection)
- [ ] Docker containerization
- [ ] Web dashboard (Streamlit/React)

---

## License

MIT License. See [LICENSE](LICENSE) for details.

---

## Disclaimer

This software is for educational and research purposes only. Past performance does not guarantee future results. Trading involves substantial risk of loss. Always paper trade before risking real capital. The authors are not financial advisors.

---

**Built with [Alpaca CLI](https://github.com/alpacahq/cli) • [Python](https://python.org) • [Click](https://click.palletsprojects.com/)**
