#!/usr/bin/env python3
"""
Headless Alpaca monitoring daemon - alerts only, no dashboard.

Polls the Alpaca account that strategy_runner trades and pushes alerts to
Telegram and/or Slack (configure TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID, or
SLACK_WEBHOOK_URL, in .env). With no channel configured it still runs as a
heartbeat log.

Alert rules:
- fills:        any new fill since the previous poll
- daily loss:   equity vs the day's starting equity (persisted across restarts)
- margin:       equity / maintenance margin below threshold
- blocked:      Alpaca reports trading/account blocked
- position:     any single position down more than N% (once per symbol per day)
- gate:         a new execution log appears -> rebalance summary with the
                entry-gate outcome (blocked/passed targets, orders placed)
- digest:       one daily summary message after MONITOR_DIGEST_HOUR
- stale:        the Alpaca poll itself is failing

Usage:
    cd strategies
    python monitor_alerts.py            # run the daemon
    python monitor_alerts.py --once     # evaluate rules once, print, exit
"""

import argparse
import glob
import json
import logging
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import asdict, is_dataclass
from datetime import date, datetime, timezone
from enum import Enum
from typing import Any, Dict, List, Optional, Set

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from dotenv import load_dotenv

load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '.env'))

from alpaca_client import AlpacaExecutionClient

# ---------------------------------------------------------------------------
# Configuration (all overridable via .env / environment)
# ---------------------------------------------------------------------------

_HERE = os.path.dirname(os.path.abspath(__file__))
LOG_DIRS = [os.path.join(_HERE, '..', 'logs'), os.path.join(_HERE, 'logs')]
LOG_DIR = LOG_DIRS[0]

POLL_SECONDS = float(os.getenv('MONITOR_POLL_SECONDS', '15'))
DAILY_LOSS_PCT = float(os.getenv('MONITOR_DAILY_LOSS_PCT', '0.03'))
MARGIN_ALERT_LEVEL = float(os.getenv('MONITOR_MARGIN_ALERT_LEVEL', '150'))
POSITION_LOSS_PCT = float(os.getenv('MONITOR_POSITION_LOSS_PCT', '0.15'))
DIGEST_HOUR = int(os.getenv('MONITOR_DIGEST_HOUR', '16'))  # machine local time
ALERT_COOLDOWN_S = float(os.getenv('MONITOR_ALERT_COOLDOWN_S', '300'))
# Stuck-order watchdog: open, unfilled orders older than this are cancelled
# (safety assumption: this system only places DAY market orders - any open
# order that cannot fill within minutes is floating, not waiting)
STUCK_ORDER_MINUTES = float(os.getenv('MONITOR_STUCK_ORDER_MINUTES', '10'))
AUTOCANCEL_STUCK = os.getenv('MONITOR_AUTOCANCEL_STUCK', 'true').lower() == 'true'

TELEGRAM_BOT_TOKEN = os.getenv('TELEGRAM_BOT_TOKEN', '')
TELEGRAM_CHAT_ID = os.getenv('TELEGRAM_CHAT_ID', '')
SLACK_WEBHOOK_URL = os.getenv('SLACK_WEBHOOK_URL', '')

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s | %(levelname)-8s | %(message)s',
    handlers=[
        logging.FileHandler(os.path.join(
            LOG_DIR, f'monitor_alerts_{datetime.now().strftime("%Y%m%d")}.log')),
        logging.StreamHandler(),
    ],
    force=True,
)
logger = logging.getLogger(__name__)


def _jsonable(obj: Any) -> Any:
    if is_dataclass(obj) and not isinstance(obj, type):
        return _jsonable(asdict(obj))
    if isinstance(obj, Enum):
        return obj.value
    if isinstance(obj, datetime):
        return obj.isoformat()
    if isinstance(obj, dict):
        return {str(k): _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_jsonable(v) for v in obj]
    return obj


def _fmt_money(v: Optional[float]) -> str:
    if v is None:
        return 'n/a'
    sign = '-' if v < 0 else ''
    return f"{sign}${abs(v):,.2f}"


def _fmt_pct(v: Optional[float]) -> str:
    if v is None:
        return 'n/a'
    return f"{v:+.2f}%"


# ---------------------------------------------------------------------------
# Alert daemon
# ---------------------------------------------------------------------------

class AlertDaemon:
    """Polls Alpaca, evaluates alert rules, pushes to Telegram/Slack."""

    def __init__(self, poll_seconds: float = POLL_SECONDS):
        self.poll_seconds = poll_seconds
        self.client = AlpacaExecutionClient()
        self._stop = threading.Event()

        # alert state
        self._active: Dict[str, bool] = {}
        self._last_sent: Dict[str, float] = {}
        self._fills_baseline: Optional[int] = None
        self._seen_gate_logs: Set[str] = set()

        # day baselines
        self._day: Optional[str] = None
        self._day_start_equity: Optional[float] = None
        self._digest_sent: Optional[str] = None
        self._position_alerted: Set[str] = set()

        self._load_state()

    # -- persistence -------------------------------------------------------

    def _state_path(self) -> str:
        return os.path.join(LOG_DIR, 'monitor_alerts_state.json')

    def _load_state(self) -> None:
        """Restore day-start equity, digest marker and gate-log cursor."""
        try:
            with open(self._state_path()) as f:
                state = json.load(f)
        except Exception:
            return
        today = date.today().isoformat()
        if state.get('day') == today:
            self._day = today
            self._day_start_equity = state.get('day_start_equity')
            self._digest_sent = state.get('digest_sent')
            self._position_alerted = set(state.get('position_alerted', []))
        self._seen_gate_logs = set(state.get('seen_gate_logs', []))

    def _save_state(self) -> None:
        try:
            with open(self._state_path(), 'w') as f:
                json.dump({
                    'day': self._day,
                    'day_start_equity': self._day_start_equity,
                    'digest_sent': self._digest_sent,
                    'position_alerted': sorted(self._position_alerted),
                    'seen_gate_logs': sorted(self._seen_gate_logs),
                }, f)
        except OSError as e:
            logger.warning(f"Could not persist alert state: {e}")

    def _roll_day(self, equity: float) -> None:
        today = date.today().isoformat()
        if self._day != today or self._day_start_equity is None:
            self._day = today
            self._day_start_equity = equity
            self._digest_sent = None
            self._position_alerted = set()
            self._save_state()
            logger.info(f"New trading day baseline: equity {equity:,.2f}")

    # -- delivery ----------------------------------------------------------

    def send(self, text: str, key: str = 'generic') -> bool:
        """Push an alert to every configured channel. Returns True if delivered."""
        delivered = False
        if TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID:
            try:
                payload = json.dumps({'chat_id': TELEGRAM_CHAT_ID,
                                      'text': text}).encode()
                req = urllib.request.Request(
                    f'https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage',
                    data=payload, headers={'Content-Type': 'application/json'})
                with urllib.request.urlopen(req, timeout=10) as resp:
                    if resp.status == 200:
                        delivered = True
                    else:
                        logger.warning(f"Telegram returned {resp.status}")
            except (urllib.error.URLError, OSError) as e:
                logger.warning(f"Telegram send failed: {e}")
        if SLACK_WEBHOOK_URL:
            try:
                payload = json.dumps({'text': text}).encode()
                req = urllib.request.Request(
                    SLACK_WEBHOOK_URL, data=payload,
                    headers={'Content-Type': 'application/json'})
                with urllib.request.urlopen(req, timeout=10) as resp:
                    if resp.status == 200:
                        delivered = True
                    else:
                        logger.warning(f"Slack returned {resp.status}")
            except (urllib.error.URLError, OSError) as e:
                logger.warning(f"Slack send failed: {e}")
        if not (TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID) and not SLACK_WEBHOOK_URL:
            logger.info(f"[no channel configured] {text}")

        logger.info(f"ALERT {text}")
        self._last_sent[key] = time.time()
        return delivered

    def alert(self, key: str, text: str, cooldown_s: float = ALERT_COOLDOWN_S) -> None:
        """Fire once per activation; re-arms only after clear_alert()."""
        if self._active.get(key):
            last = self._last_sent.get(key, 0.0)
            if time.time() - last < cooldown_s:
                return
        self._active[key] = True
        self.send(text, key=key)

    def clear(self, key: str) -> None:
        if self._active.pop(key, None) is not None:
            self._last_sent[key] = 0.0

    # -- gate / rebalance logs ---------------------------------------------

    def _new_gate_logs(self) -> List[str]:
        """Execution logs written since the previous poll."""
        paths: List[str] = []
        for log_dir in LOG_DIRS:
            paths.extend(glob.glob(os.path.join(log_dir, 'execution_log_*.json')))
        new = []
        for path in sorted(set(paths)):
            mtime = os.path.getmtime(path)
            cursor = f"{os.path.basename(path)}:{mtime:.0f}"
            if cursor not in self._seen_gate_logs:
                new.append(path)
        return new

    def _gate_alert_for(self, path: str) -> Optional[str]:
        try:
            with open(path) as f:
                records = json.load(f)
        except Exception as e:
            logger.debug(f"Unreadable execution log {path}: {e}")
            return None
        for record in reversed(records):
            gate = record.get('entry_gate')
            if not gate:
                continue
            result = record.get('result', {})
            orders = result.get('orders', []) if isinstance(result, dict) else []
            buys = sum(1 for o in orders if o.get('side') == 'buy')
            sells = sum(1 for o in orders if o.get('side') == 'sell')
            mode = 'DRY RUN' if record.get('dry_run') else 'LIVE'
            blocked = gate.get('blocked', [])
            return (
                f"[GATE] Rebalance ({mode}) at "
                f"{str(record.get('timestamp', ''))[:19]}\n"
                f"rule={gate.get('rule', '?')} | blocked "
                f"{len(blocked)}/{gate.get('n_long_targets', '?')} long targets | "
                f"passed {len(gate.get('passed', []))}\n"
                f"orders: {len(orders)} ({buys} buys, {sells} sells)"
            )
        return None

    # -- stuck-order watchdog ------------------------------------------------

    def _stuck_order_watchdog(self) -> None:
        """
        Catch floating orders: open, zero-fill orders older than
        STUCK_ORDER_MINUTES. Alerts, and by default auto-cancels them once per
        episode (the rebalance path already cancels in-line; this is the
        backstop for orders that float without a rebalance running).
        """
        try:
            open_orders = self.client.get_open_orders()
        except Exception as e:
            logger.warning(f"Stuck-order watchdog: could not fetch open orders: {e}")
            return
        now = datetime.now(timezone.utc)
        stuck = []
        for o in open_orders:
            filled = float(getattr(o, 'filled_qty', 0) or 0)
            submitted = getattr(o, 'submitted_at', None)
            if filled > 0 or submitted is None:
                continue
            try:
                age_min = (now - submitted).total_seconds() / 60.0
            except TypeError:
                continue
            if age_min >= STUCK_ORDER_MINUTES:
                stuck.append((o, age_min))

        if not stuck:
            self.clear('stuck_orders')
            return

        preview = ", ".join(
            f"{o.symbol} ({age_min:.0f}m)" for o, age_min in stuck[:8])
        note = ''
        if AUTOCANCEL_STUCK and not self._active.get('stuck_orders'):
            try:
                n = self.client.cancel_all_orders()
                if n:
                    note = f" - auto-cancelled {n} order(s)"
                    logger.warning(f"Auto-cancelled {n} stuck order(s)")
            except Exception as e:
                logger.warning(f"Auto-cancel of stuck orders failed: {e}")
        self.alert('stuck_orders',
                   f"[ORDER] {len(stuck)} open order(s) unfilled for "
                   f">{STUCK_ORDER_MINUTES:.0f} min: {preview}{note}")

    # -- evaluation ---------------------------------------------------------

    def poll_once(self) -> Dict[str, Any]:
        account = self.client.get_account()
        positions = self.client.get_positions()
        orders = self.client.get_order_history(limit=100)

        equity = float(account.equity)
        self._roll_day(equity)

        pos_list = _jsonable(list(positions.values()))
        pos_list.sort(key=lambda p: abs(float(p.get('market_value', 0))), reverse=True)
        unrealized = sum(float(p.get('unrealized_pl', 0)) for p in pos_list)
        long_value = sum(float(p.get('market_value', 0)) for p in pos_list)
        maint = float(account.maintenance_margin) or 0.0
        margin_level = (equity / maint * 100.0) if maint > 0 else None

        day_pnl = equity - self._day_start_equity if self._day_start_equity else 0.0
        day_pnl_pct = (day_pnl / self._day_start_equity * 100.0
                       if self._day_start_equity else 0.0)

        fills_today = 0
        for o in orders:
            if str(o.status.value) != 'filled':
                continue
            t = o.filled_at or o.submitted_at
            if t and t.date() == date.today():
                fills_today += 1

        # -- risk rules ----------------------------------------------------
        if day_pnl_pct <= -DAILY_LOSS_PCT * 100.0:
            self.alert('daily_loss',
                       f"[RISK] Day P&L {_fmt_money(day_pnl)} "
                       f"({_fmt_pct(day_pnl_pct)}) breached "
                       f"{DAILY_LOSS_PCT:.0%} limit | equity {_fmt_money(equity)}")
        else:
            self.clear('daily_loss')

        if margin_level is not None and margin_level < MARGIN_ALERT_LEVEL:
            self.alert('margin_level',
                       f"[RISK] Margin level {margin_level:.0f}% below "
                       f"{MARGIN_ALERT_LEVEL:.0f}% | equity {_fmt_money(equity)} "
                       f"vs maintenance {_fmt_money(maint)}")
        else:
            self.clear('margin_level')

        if account.trading_blocked or account.account_blocked:
            self.alert('account_blocked',
                       "[CRITICAL] Alpaca reports the account is blocked from trading")
        else:
            self.clear('account_blocked')

        # -- fills ----------------------------------------------------------
        if self._fills_baseline is not None and fills_today > self._fills_baseline:
            new_orders = [o for o in orders
                          if str(o.status.value) == 'filled'
                          and (o.filled_at or o.submitted_at)
                          and (o.filled_at or o.submitted_at).date() == date.today()]
            new_orders = new_orders[:fills_today - self._fills_baseline]
            lines = [f"[FILL] {fills_today - self._fills_baseline} new fill(s) today"]
            for o in new_orders[:5]:
                side = o.side.value if hasattr(o.side, 'value') else o.side
                price = (f"${float(o.filled_avg_price):,.2f}"
                         if o.filled_avg_price else 'n/a')
                lines.append(f"  {o.symbol} {side} {float(o.filled_qty or 0):,.4f} @ {price}")
            self.alert('new_fills', "\n".join(lines), cooldown_s=60.0)
        self._fills_baseline = fills_today

        # -- floating-order watchdog -----------------------------------------
        self._stuck_order_watchdog()

        # -- position-level losses ------------------------------------------
        for p in pos_list:
            pct = float(p.get('unrealized_plpc', 0)) * 100.0
            if pct <= -POSITION_LOSS_PCT * 100.0 and p['symbol'] not in self._position_alerted:
                self._position_alerted.add(p['symbol'])
                self.alert(
                    f"position_{p['symbol']}",
                    f"[POSITION] {p['symbol']} down {_fmt_pct(pct)} "
                    f"({_fmt_money(p['unrealized_pl'])}) | "
                    f"entry {_fmt_money(p['avg_entry_price'])} -> "
                    f"last {_fmt_money(p['current_price'])}")
        self._save_state()

        # -- gate / rebalance events ---------------------------------------
        for path in self._new_gate_logs():
            text = self._gate_alert_for(path)
            self._seen_gate_logs.add(
                f"{os.path.basename(path)}:{os.path.getmtime(path):.0f}")
            if text:
                self.alert(f"gate_{os.path.basename(path)}", text, cooldown_s=0.0)
        self._save_state()

        # -- daily digest ---------------------------------------------------
        now = datetime.now()
        if (self._digest_sent != self._day and now.hour >= DIGEST_HOUR):
            top = pos_list[:3]
            lines = [
                f"[DIGEST] {now.strftime('%Y-%m-%d %H:%M')}",
                f"equity {_fmt_money(equity)} | day P&L "
                f"{_fmt_money(day_pnl)} ({_fmt_pct(day_pnl_pct)})",
                f"unrealized {_fmt_money(unrealized)} | positions {len(pos_list)} | "
                f"gross {_fmt_money(long_value)} ({long_value / equity * 100:.0f}%)",
                f"margin level "
                f"{margin_level:.0f}% | fills today: {fills_today}",
            ]
            if top:
                lines.append("largest: " + ", ".join(
                    f"{p['symbol']} {_fmt_pct(float(p['unrealized_plpc']) * 100)}"
                    for p in top))
            self.send("\n".join(lines), key='digest')
            self._digest_sent = self._day
            self._save_state()

        return {
            'polled_at': now.isoformat(timespec='seconds'),
            'equity': equity,
            'day_pnl': day_pnl,
            'day_pnl_pct': day_pnl_pct,
            'unrealized_pl': unrealized,
            'positions': len(pos_list),
            'margin_level_pct': margin_level,
            'fills_today': fills_today,
        }

    # -- loop ---------------------------------------------------------------

    def run_forever(self) -> None:
        channels = []
        if TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID:
            channels.append('telegram')
        if SLACK_WEBHOOK_URL:
            channels.append('slack')
        logger.info(f"Alert daemon started (every {self.poll_seconds}s, "
                    f"channels: {channels or 'none - log only'})")
        if not channels:
            logger.warning("No alert channel configured - set TELEGRAM_BOT_TOKEN/"
                           "TELEGRAM_CHAT_ID or SLACK_WEBHOOK_URL in .env")
        while not self._stop.is_set():
            try:
                summary = self.poll_once()
                logger.info(
                    f"poll ok: equity {summary['equity']:,.2f} | "
                    f"day {summary['day_pnl']:+,.2f} | "
                    f"positions {summary['positions']} | "
                    f"fills {summary['fills_today']}")
            except Exception as e:
                logger.error(f"Poll failed: {e}")
                self.alert('poll_failed', f"[WARN] Alpaca poll failing: {e}",
                           cooldown_s=600.0)
            self._stop.wait(self.poll_seconds)

    def stop(self) -> None:
        self._stop.set()


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(description='Alpaca headless alert daemon')
    parser.add_argument('--poll', type=float, default=POLL_SECONDS,
                        help='seconds between polls')
    parser.add_argument('--once', action='store_true',
                        help='evaluate rules once and exit')
    args = parser.parse_args()

    daemon = AlertDaemon(poll_seconds=args.poll)
    if args.once:
        summary = daemon.poll_once()
        print(json.dumps(summary, indent=2, default=str))
        return
    daemon.run_forever()


if __name__ == '__main__':
    main()