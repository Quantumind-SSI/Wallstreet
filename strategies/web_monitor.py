#!/usr/bin/env python3
"""
Live monitoring web service for the Alpaca strategy system.

Serves a real-time view of the paper/live Alpaca account that strategy_runner
trades: equity, positions with live P&L, recent fills, exposure aggregates,
the latest entry-gate decision, and an equity curve built from logged EOD
snapshots plus live polling.

Design:
- one daemon thread polls Alpaca every MONITOR_POLL_SECONDS (default 15) and
  caches the snapshot, so the dashboard never rate-limits the API;
- endpoints serve the cached snapshot, with stale/last_error surfaced;
- optional Telegram alerts (TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID) on new
  fills, daily-loss breach, low margin level, blocked account, stale data;
- binds 127.0.0.1 by default; set MONITOR_TOKEN to require an auth header.

Usage:
    cd strategies
    python web_monitor.py                     # serve on http://127.0.0.1:8000
    python web_monitor.py --once              # print one snapshot as JSON and exit
    python web_monitor.py --host 0.0.0.0 --port 8080 --poll 30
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
from datetime import datetime, date
from enum import Enum
from typing import Any, Dict, List, Optional

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from dotenv import load_dotenv

load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '.env'))

from alpaca_client import AlpacaExecutionClient
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
import uvicorn

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

# logs live in repo-root logs/ and strategies/logs/ depending on the writer's
# CWD (cron jobs cd into strategies/); check both
_HERE = os.path.dirname(os.path.abspath(__file__))
LOG_DIRS = [os.path.join(_HERE, '..', 'logs'), os.path.join(_HERE, 'logs')]
POLL_SECONDS = float(os.getenv('MONITOR_POLL_SECONDS', '15'))
DAILY_LOSS_ALERT_PCT = float(os.getenv('MONITOR_DAILY_LOSS_PCT', '0.03'))
MARGIN_ALERT_LEVEL = float(os.getenv('MONITOR_MARGIN_ALERT_LEVEL', '150'))  # % of maintenance margin
STALE_AFTER_SECONDS = float(os.getenv('MONITOR_STALE_SECONDS', '120'))
MONITOR_TOKEN = os.getenv('MONITOR_TOKEN', '')
HISTORY_POINTS = 500  # in-memory equity ring buffer size

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s | %(levelname)-8s | %(message)s',
    handlers=[
        logging.FileHandler(os.path.join(
            LOG_DIRS[0], f'web_monitor_{datetime.now().strftime("%Y%m%d")}.log')),
        logging.StreamHandler(),
    ],
    force=True,  # alpaca_client configures the root logger at import; override it
)
logger = logging.getLogger(__name__)


def _jsonable(obj: Any) -> Any:
    """Dataclass / enum / datetime -> JSON-safe structure."""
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


# ---------------------------------------------------------------------------
# Monitor service
# ---------------------------------------------------------------------------

class MonitorService:
    """Polls Alpaca, caches a snapshot, and evaluates alert rules."""

    def __init__(self, poll_seconds: float = POLL_SECONDS):
        self.poll_seconds = poll_seconds
        self.client = AlpacaExecutionClient()
        self.snapshot: Dict[str, Any] = {}
        self.equity_history: List[Dict[str, Any]] = []
        self.day_start_equity: Optional[float] = None
        self.day_start_date: Optional[str] = None
        self.alerts: List[Dict[str, Any]] = []
        self._alert_active: Dict[str, bool] = {}
        self._last_alert_sent: Dict[str, float] = {}
        self._filled_count: Optional[int] = None
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._load_day_start()
        self._load_equity_history()

    # -- historical context ------------------------------------------------

    def _glob_logs(self, pattern: str) -> List[str]:
        paths: List[str] = []
        for log_dir in LOG_DIRS:
            paths.extend(glob.glob(os.path.join(log_dir, pattern)))
        return sorted(set(paths))

    def _day_start_path(self) -> str:
        return os.path.join(LOG_DIRS[0], 'monitor_daystart.json')

    def _load_day_start(self) -> None:
        """Restore today's baseline equity so day P&L survives restarts."""
        try:
            with open(self._day_start_path()) as f:
                data = json.load(f)
            today = date.today().isoformat()
            if today in data:
                self.day_start_date = today
                self.day_start_equity = float(data[today])
        except Exception:
            pass  # no usable baseline yet

    def _save_day_start(self) -> None:
        try:
            with open(self._day_start_path()) as f:
                data = json.load(f)
        except Exception:
            data = {}
        data[self.day_start_date] = self.day_start_equity
        try:
            with open(self._day_start_path(), 'w') as f:
                json.dump(data, f)
        except OSError as e:
            logger.warning(f"Could not persist day-start equity: {e}")

    def _history_path(self) -> str:
        return os.path.join(LOG_DIRS[0], 'monitor_equity_history.jsonl')

    def _load_equity_history(self) -> None:
        """Load the persisted equity curve (JSONL) plus EOD-log backfill."""
        points: List[Dict[str, Any]] = []
        try:
            with open(self._history_path()) as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    pt = json.loads(line)
                    points.append({'t': str(pt.get('t', ''))[:19],
                                   'equity': float(pt.get('equity', 0))})
        except Exception:
            pass  # no persisted history yet
        for path in self._glob_logs('eod_*.log'):
            try:
                with open(path) as f:
                    data = json.load(f)
                points.append({'t': str(data.get('timestamp', ''))[:19],
                               'equity': float(data.get('equity', 0))})
            except Exception as e:
                logger.debug(f"Skipping unreadable EOD log {path}: {e}")
        points.sort(key=lambda p: p['t'])
        if points:
            self.equity_history = points[-HISTORY_POINTS:]
            logger.info(f"Equity history loaded: {len(self.equity_history)} points")

    def _persist_equity_point(self, t: str, equity: float) -> None:
        try:
            with open(self._history_path(), 'a') as f:
                f.write(json.dumps({'t': t, 'equity': equity}) + '\n')
        except OSError as e:
            logger.warning(f"Could not persist equity point: {e}")

    # -- snapshot ----------------------------------------------------------

    def build_snapshot(self) -> Dict[str, Any]:
        account = self.client.get_account()
        positions = self.client.get_positions()
        orders = self.client.get_order_history(limit=100)

        now = datetime.now()
        account_json = _jsonable(account)
        equity = float(account.equity)
        portfolio_value = float(account.portfolio_value)

        # track day-start equity for the daily-loss alert
        today = date.today().isoformat()
        if self.day_start_date != today or self.day_start_equity is None:
            self.day_start_date = today
            self.day_start_equity = equity
            self._save_day_start()

        pos_list = _jsonable(list(positions.values()))
        pos_list.sort(key=lambda p: abs(float(p.get('market_value', 0))), reverse=True)

        long_value = sum(float(p.get('market_value', 0)) for p in pos_list
                         if p.get('side') == 'long')
        short_value = sum(float(p.get('market_value', 0)) for p in pos_list
                          if p.get('side') == 'short')
        unrealized = sum(float(p.get('unrealized_pl', 0)) for p in pos_list)
        winners = [p for p in pos_list if float(p.get('unrealized_pl', 0)) > 0]
        losers = [p for p in pos_list if float(p.get('unrealized_pl', 0)) < 0]

        maint = float(account.maintenance_margin) or 0.0
        margin_level = (equity / maint * 100.0) if maint > 0 else None

        day_pnl = equity - self.day_start_equity if self.day_start_equity else 0.0
        day_pnl_pct = (day_pnl / self.day_start_equity * 100.0
                       if self.day_start_equity else 0.0)

        fills_today = 0
        for o in orders:
            if str(o.status.value) != 'filled':
                continue
            t = o.filled_at or o.submitted_at
            if t and t.date() == date.today():
                fills_today += 1

        # live point in the equity curve (before the snapshot slices it)
        stamp = now.isoformat(timespec='seconds')
        if not self.equity_history or self.equity_history[-1]['t'] != stamp:
            self.equity_history.append({'t': stamp, 'equity': equity})
            self.equity_history = self.equity_history[-HISTORY_POINTS:]
            self._persist_equity_point(stamp, equity)

        snapshot = {
            'generated_at': now.isoformat(timespec='seconds'),
            'poll_interval_s': self.poll_seconds,
            'stale': False,
            'last_error': None,
            'account': account_json,
            'positions': pos_list,
            'aggregates': {
                'positions': len(pos_list),
                'long_value': long_value,
                'short_value': short_value,
                'gross_exposure': long_value + abs(short_value),
                'net_exposure': long_value - abs(short_value),
                'gross_pct': (long_value + abs(short_value)) / equity * 100.0 if equity else 0.0,
                'unrealized_pl': unrealized,
                'winners': len(winners),
                'losers': len(losers),
                'win_rate_pct': (len(winners) / len(pos_list) * 100.0) if pos_list else 0.0,
                'day_pnl': day_pnl,
                'day_pnl_pct': day_pnl_pct,
                'margin_level_pct': margin_level,
                'fills_today': fills_today,
            },
            'orders': _jsonable(list(orders))[:50],
            'gate': self._latest_gate(),
            'equity_history': self.equity_history[-120:],
            'alerts': self.alerts[-20:],
        }

        return snapshot

    def _latest_gate(self) -> Optional[Dict[str, Any]]:
        """Entry-gate summary from the most recent execution log record."""
        paths = self._glob_logs('execution_log_*.json')
        for path in reversed(paths):
            try:
                with open(path) as f:
                    records = json.load(f)
                for record in reversed(records):
                    gate = record.get('entry_gate')
                    if gate:
                        return gate
            except Exception as e:
                logger.debug(f"Unreadable execution log {path}: {e}")
        return None

    # -- alerting ----------------------------------------------------------

    def _send_telegram(self, text: str) -> None:
        token = os.getenv('TELEGRAM_BOT_TOKEN', '')
        chat_id = os.getenv('TELEGRAM_CHAT_ID', '')
        if not token or not chat_id:
            logger.info(f"[alert, telegram unconfigured] {text}")
            return
        payload = json.dumps({'chat_id': chat_id, 'text': text}).encode()
        req = urllib.request.Request(
            f'https://api.telegram.org/bot{token}/sendMessage',
            data=payload, headers={'Content-Type': 'application/json'})
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                if resp.status != 200:
                    logger.warning(f"Telegram send returned {resp.status}")
        except (urllib.error.URLError, OSError) as e:
            logger.warning(f"Telegram send failed: {e}")

    def _raise_alert(self, key: str, level: str, text: str,
                     min_interval_s: float = 300.0) -> None:
        """Raise once per condition activation; re-arms after the condition clears."""
        now = time.time()
        if self._alert_active.get(key):
            last = self._last_alert_sent.get(key, 0.0)
            if now - last < min_interval_s:
                return
        self._alert_active[key] = True
        self._last_alert_sent[key] = now
        self.alerts.append({'t': datetime.now().isoformat(timespec='seconds'),
                            'level': level, 'text': text})
        self.alerts = self.alerts[-50:]
        logger.warning(f"ALERT [{level}] {text}")
        self._send_telegram(f"[{level}] {text}")

    def _clear_alert(self, key: str) -> None:
        if self._alert_active.get(key):
            self._alert_active[key] = False
            self._last_alert_sent[key] = 0.0

    def check_alerts(self, snapshot: Dict[str, Any]) -> None:
        agg = snapshot.get('aggregates', {})
        account = snapshot.get('account', {})

        # daily loss breach
        day_pnl_pct = agg.get('day_pnl_pct', 0.0)
        if day_pnl_pct <= -DAILY_LOSS_ALERT_PCT * 100.0:
            self._raise_alert('daily_loss', 'risk',
                             f"Day P&L {day_pnl_pct:+.2f}% breached "
                             f"{DAILY_LOSS_ALERT_PCT:.0%} limit")
        else:
            self._clear_alert('daily_loss')

        # margin level (equity vs maintenance margin)
        ml = agg.get('margin_level_pct')
        if ml is not None and ml < MARGIN_ALERT_LEVEL:
            self._raise_alert('margin_level', 'risk',
                              f"Margin level {ml:.0f}% below "
                              f"{MARGIN_ALERT_LEVEL:.0f}% threshold")
        else:
            self._clear_alert('margin_level')

        # blocked account
        if account.get('trading_blocked') or account.get('account_blocked'):
            self._raise_alert('account_blocked', 'critical',
                              "Alpaca reports the account is blocked from trading")
        else:
            self._clear_alert('account_blocked')

        # new fills
        fills = agg.get('fills_today', 0)
        if self._filled_count is not None and fills > self._filled_count:
            self._raise_alert('new_fills', 'info',
                              f"{fills - self._filled_count} new fill(s) today "
                              f"({fills} total)")
        self._filled_count = fills

    # -- loop --------------------------------------------------------------

    def poll_once(self) -> Dict[str, Any]:
        try:
            snapshot = self.build_snapshot()
            snapshot['stale'] = False
            snapshot['last_error'] = None
            self.check_alerts(snapshot)
            return snapshot
        except Exception as e:
            logger.error(f"Poll failed: {e}")
            stale = dict(self.snapshot or {})
            stale['stale'] = True
            stale['last_error'] = str(e)
            stale['generated_at'] = datetime.now().isoformat(timespec='seconds')
            self._raise_alert('stale_data', 'warning',
                              f"Alpaca poll failing: {e}", min_interval_s=600.0)
            return stale

    def run_forever(self) -> None:
        logger.info(f"Monitor poller started (every {self.poll_seconds}s)")
        while not self._stop.is_set():
            snapshot = self.poll_once()
            with self._lock:
                self.snapshot = snapshot
            self._stop.wait(self.poll_seconds)

    def start_background(self) -> None:
        thread = threading.Thread(target=self.run_forever, daemon=True,
                                  name='monitor-poller')
        thread.start()
        # take the first snapshot synchronously so / serves real data
        with self._lock:
            self.snapshot = self.poll_once()
        return thread

    def stop(self) -> None:
        self._stop.set()

    def get_snapshot(self) -> Dict[str, Any]:
        with self._lock:
            snap = self.snapshot
        age = None
        if snap.get('generated_at'):
            try:
                age = (datetime.now()
                       - datetime.fromisoformat(snap['generated_at'])).total_seconds()
            except ValueError:
                age = None
        if age is not None and age > STALE_AFTER_SECONDS:
            snap = dict(snap)
            snap['stale'] = True
            snap['last_error'] = snap.get('last_error') or 'snapshot age exceeds limit'
        return snap


# ---------------------------------------------------------------------------
# Web app
# ---------------------------------------------------------------------------

service = MonitorService(poll_seconds=POLL_SECONDS)
app = FastAPI(title='Alpaca Strategy Monitor', version='1.0')


@app.middleware('http')
async def token_guard(request: Request, call_next):
    if MONITOR_TOKEN and request.url.path.startswith('/api'):
        if request.headers.get('X-Monitor-Token') != MONITOR_TOKEN:
            return JSONResponse({'error': 'unauthorized'}, status_code=401)
    return await call_next(request)


@app.get('/healthz')
def healthz():
    return {'status': 'ok', 'time': datetime.now().isoformat(timespec='seconds')}


@app.get('/api/snapshot')
def api_snapshot():
    return service.get_snapshot()


@app.get('/api/account')
def api_account():
    return {'account': service.get_snapshot().get('account', {})}


@app.get('/api/positions')
def api_positions():
    snap = service.get_snapshot()
    return {'positions': snap.get('positions', []),
            'aggregates': snap.get('aggregates', {})}


@app.get('/api/orders')
def api_orders():
    return {'orders': service.get_snapshot().get('orders', [])}


@app.get('/api/gate')
def api_gate():
    return {'gate': service.get_snapshot().get('gate')}


@app.get('/api/history')
def api_history():
    return {'equity_history': service.get_snapshot().get('equity_history', [])}


DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Alpaca Strategy Monitor</title>
<style>
  :root { --bg:#0d1117; --panel:#161b22; --border:#30363d; --text:#e6edf3;
          --dim:#8b949e; --green:#3fb950; --red:#f85149; --accent:#58a6ff; }
  * { box-sizing:border-box; }
  body { margin:0; background:var(--bg); color:var(--text);
         font:14px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",monospace;
         padding:16px; }
  h1 { font-size:18px; margin:0 0 4px; }
  h2 { font-size:13px; color:var(--dim); text-transform:uppercase;
       letter-spacing:.08em; margin:18px 0 8px; }
  .banner { padding:6px 10px; border-radius:6px; margin-bottom:10px;
            display:none; font-weight:600; }
  .banner.warn { display:block; background:#3d2b00; color:#f0c674;
                 border:1px solid #6e5300; }
  .cards { display:grid; gap:10px; grid-template-columns:repeat(auto-fit,minmax(140px,1fr)); }
  .card { background:var(--panel); border:1px solid var(--border);
          border-radius:8px; padding:10px 12px; }
  .card .k { color:var(--dim); font-size:11px; text-transform:uppercase;
             letter-spacing:.06em; }
  .card .v { font-size:18px; font-weight:600; margin-top:2px; }
  .grid { display:grid; gap:12px; grid-template-columns:2fr 1fr; }
  @media (max-width:900px){ .grid{grid-template-columns:1fr;} }
  .panel { background:var(--panel); border:1px solid var(--border);
           border-radius:8px; padding:12px; overflow-x:auto; }
  table { width:100%; border-collapse:collapse; white-space:nowrap; }
  th { text-align:left; color:var(--dim); font-weight:500; font-size:11px;
       text-transform:uppercase; letter-spacing:.06em;
       border-bottom:1px solid var(--border); padding:4px 8px; }
  td { padding:4px 8px; border-bottom:1px solid #21262d; }
  tr:hover td { background:#1c2128; }
  .num { text-align:right; font-variant-numeric:tabular-nums; }
  .pos { color:var(--green); } .neg { color:var(--red); }
  .dim { color:var(--dim); }
  .muted { font-size:11px; color:var(--dim); }
  svg { display:block; width:100%; height:90px; }
  a { color:var(--accent); }
</style>
</head>
<body>
<h1>Alpaca Strategy Monitor</h1>
<div class="muted" id="gen"></div>
<div class="banner warn" id="banner"></div>

<div class="cards" id="cards"></div>

<h2>Equity</h2>
<div class="panel"><svg id="spark" viewBox="0 0 600 90" preserveAspectRatio="none"></svg></div>

<div class="grid">
  <div>
    <h2>Positions <span class="muted" id="poscount"></span></h2>
    <div class="panel"><table id="positions"></table></div>
  </div>
  <div>
    <h2>Entry Gate</h2>
    <div class="panel" id="gate"></div>
    <h2>Recent Orders</h2>
    <div class="panel"><table id="orders"></table></div>
    <h2>Alerts</h2>
    <div class="panel" id="alerts"></div>
  </div>
</div>

<script>
const TOKEN = new URLSearchParams(location.search).get('token') || '';
const H = TOKEN ? {'X-Monitor-Token': TOKEN} : {};
const fmt$ = v => (v==null?'—':(v<0?'-$':'$')+Math.abs(v).toLocaleString(undefined,{minimumFractionDigits:2,maximumFractionDigits:2}));
const fmtPct = v => (v==null?'—':(v>=0?'+':'')+Number(v).toFixed(2)+'%');
const cls = v => v>=0?'pos':'neg';

async function refresh() {
  let s;
  try { s = await (await fetch('/api/snapshot', {headers:H})).json(); }
  catch(e) { banner('Monitor unreachable', 'warn'); return; }

  document.getElementById('gen').textContent =
    'snapshot ' + (s.generated_at||'—') + ' | poll ' + (s.poll_interval_s||'?') + 's';
  if (s.stale) banner('STALE' + (s.last_error ? ': ' + s.last_error : ''), 'warn');
  else document.getElementById('banner').style.display = 'none';

  const a = s.account || {}, g = s.aggregates || {};
  const cards = [
    ['Equity', fmt$(a.equity), ''],
    ['Day P&L', fmt$(g.day_pnl) + ' (' + fmtPct(g.day_pnl_pct) + ')', cls(g.day_pnl||0)],
    ['Unrealized P&L', fmt$(g.unrealized_pl) + ' (' + (g.win_rate_pct||0).toFixed(0) + '% win)', cls(g.unrealized_pl||0)],
    ['Cash', fmt$(a.cash), cls(a.cash||0)],
    ['Buying Power', fmt$(a.buying_power), ''],
    ['Gross Exposure', (g.gross_pct||0).toFixed(1) + '%', ''],
    ['Margin Level', g.margin_level_pct==null?'—':g.margin_level_pct.toFixed(0)+'%', g.margin_level_pct<150?'neg':''],
    ['Positions', g.positions, ''],
  ];
  document.getElementById('cards').innerHTML = cards.map(c =>
    `<div class="card"><div class="k">${c[0]}</div><div class="v ${c[2]}">${c[1]}</div></div>`).join('');

  // sparkline
  const hist = s.equity_history || [];
  const svg = document.getElementById('spark');
  if (hist.length > 1) {
    const xs = hist.map((_,i)=>i/(hist.length-1)*600);
    const ys = hist.map(p=>p.equity);
    const lo = Math.min(...ys), hi = Math.max(...ys), rng = (hi-lo)||1;
    const pts = xs.map((x,i)=>`${x.toFixed(1)},${(84-(ys[i]-lo)/rng*80).toFixed(1)}`).join(' ');
    svg.innerHTML = `<polyline points="${pts}" fill="none" stroke="#58a6ff" stroke-width="1.5"/>`
      + `<text x="4" y="10" fill="#8b949e" font-size="9">hi ${fmt$(hi)}</text>`
      + `<text x="4" y="84" fill="#8b949e" font-size="9">lo ${fmt$(lo)} · ${hist.length} pts</text>`;
  }

  document.getElementById('poscount').textContent = '(' + (g.positions||0) + ')';
  const ps = (s.positions||[]).slice(0, 40);
  document.getElementById('positions').innerHTML =
    `<tr><th>Sym</th><th class="num">Qty</th><th class="num">Entry</th><th class="num">Last</th>` +
    `<th class="num">Mkt Value</th><th class="num">Unreal P&L</th><th class="num">%</th></tr>` +
    ps.map(p => `<tr><td>${p.symbol}</td><td class="num">${(+p.qty).toFixed(2)}</td>` +
      `<td class="num">${(+p.avg_entry_price).toFixed(2)}</td><td class="num">${(+p.current_price).toFixed(2)}</td>` +
      `<td class="num">${fmt$(p.market_value)}</td>` +
      `<td class="num ${cls(p.unrealized_pl)}">${fmt$(p.unrealized_pl)}</td>` +
      `<td class="num ${cls(p.unrealized_plpc)}">${fmtPct(p.unrealized_plpc*100)}</td></tr>`).join('');

  const gate = s.gate;
  document.getElementById('gate').innerHTML = !gate ? '<span class="dim">no execution log yet</span>' :
    `<div>rule: <b>${gate.rule||'—'}</b></div>` +
    `<div>blocked: <b>${(gate.blocked||[]).length}</b> / ${gate.n_long_targets||'?'} long targets</div>` +
    `<div>passed: <b>${(gate.passed||[]).length}</b></div>` +
    `<div class="muted">run: ${gate.timestamp||gate.generated||'—'}</div>` +
    (gate.blocked||[]).slice(0,8).map(b =>
      `<div class="muted">${b.symbol}: ${b.reason||'no confirmation'}</div>`).join('');

  const os = (s.orders||[]).slice(0, 12);
  document.getElementById('orders').innerHTML =
    `<tr><th>Time</th><th>Sym</th><th>Side</th><th class="num">Qty</th><th class="num">Fill</th><th>Status</th></tr>` +
    os.map(o => { const t=(o.filled_at||o.submitted_at||'').slice(5,16);
      return `<tr><td class="dim">${t}</td><td>${o.symbol}</td><td>${o.side}</td>` +
      `<td class="num">${(+ (o.filled_qty||o.qty||0)).toFixed(2)}</td>` +
      `<td class="num">${o.filled_avg_price?(+o.filled_avg_price).toFixed(2):'—'}</td>` +
      `<td class="dim">${o.status}</td></tr>`; }).join('');

  const al = s.alerts || [];
  document.getElementById('alerts').innerHTML = !al.length ? '<span class="dim">none</span>' :
    al.slice().reverse().map(x =>
      `<div class="${x.level==='critical'?'neg':x.level==='risk'?'neg':'dim'}">${x.t} [${x.level}] ${x.text}</div>`).join('');
}
function banner(text, kind) {
  const b = document.getElementById('banner');
  b.textContent = text; b.className = 'banner ' + kind;
}
refresh();
setInterval(refresh, 5000);
</script>
</body>
</html>
"""


@app.get('/', response_class=HTMLResponse)
def dashboard():
    return HTMLResponse(DASHBOARD_HTML)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(description='Alpaca strategy live monitor')
    parser.add_argument('--host', default=os.getenv('MONITOR_HOST', '127.0.0.1'))
    parser.add_argument('--port', type=int, default=int(os.getenv('MONITOR_PORT', '8000')))
    parser.add_argument('--poll', type=float, default=POLL_SECONDS,
                        help='seconds between Alpaca polls')
    parser.add_argument('--once', action='store_true',
                        help='print one snapshot as JSON and exit (no server)')
    args = parser.parse_args()

    service.poll_seconds = args.poll
    if args.once:
        print(json.dumps(service.poll_once(), indent=2, default=str))
        return

    service.start_background()
    if MONITOR_TOKEN:
        logger.info('Monitor token auth REQUIRED (X-Monitor-Token header)')
    logger.info(f"Dashboard: http://{args.host}:{args.port}/  (API: /api/snapshot)")
    uvicorn.run(app, host=args.host, port=args.port, log_level='warning')


if __name__ == '__main__':
    main()