#!/usr/bin/env python3
"""
Technical finance blog publisher - data-driven, scheduled, factual.

Turns real data from the running system into dated blog posts:
  - pre_market     (08:30 ET) prior-session recap, pre-market quotes, today's plan
  - market_open    (09:35 ET) opening gaps, gate alignment of the book, overnight fills
  - midday         (12:00 ET) intraday movers, portfolio day P&L, alert digest
  - post_market    (16:15 ET) full daily analytics: P&L, winners/losers, exposure,
                             fills, entry-gate outcome, reliability events
  - weekly_review  (Sat 09:00 ET) week's performance + strategy review tables

Output is a static site in docs/blog/ (GitHub Pages ready):
  posts/<slug>.html + posts/<slug>.md, index.html, rss.xml, style.css, posts.json

Every number in a post comes from Alpaca (bars, quotes, account, orders), the
execution logs (entry gate), the alert log, or the backtest review JSON. No
narrative numbers are invented. Portfolio disclosure is controlled by
BLOG_PORTFOLIO_MODE:
  aggregate (default) - counts, percentages, weights and per-position P&L;
                        no absolute account balances (equity/cash/buying power)
  full                - everything, including absolute account figures
  market              - market data only, no portfolio section

Usage:
    cd strategies
    python blog_publisher.py post --slot post_market     # write one post
    python blog_publisher.py post --slot post_market --dry-run   # print, write nothing
    python blog_publisher.py --all                        # rebuild index + rss
    python blog_publisher.py --cron                       # print schedule lines
"""

import argparse
import glob
import html
import json
import logging
import os
import sys
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from dotenv import load_dotenv

load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '.env'))

from alpaca_client import AlpacaExecutionClient
from alpaca.data.timeframe import TimeFrame, TimeFrameUnit

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.join(_HERE, '..')
LOG_DIRS = [os.path.join(_ROOT, 'logs'), os.path.join(_HERE, 'logs')]

BLOG_DIR = os.path.abspath(os.getenv('BLOG_DIR', os.path.join(_ROOT, 'docs', 'blog')))
BLOG_TITLE = os.getenv('BLOG_TITLE', 'Alpha Ledger — Systematic Finance Journal')
BLOG_AUTHOR = os.getenv('BLOG_AUTHOR', 'Alpha Ledger')
BLOG_BASE_URL = os.getenv('BLOG_BASE_URL', '').rstrip('/')
PORTFOLIO_MODE = os.getenv('BLOG_PORTFOLIO_MODE', 'aggregate').lower()
UNIVERSE = [s.strip().upper() for s in os.getenv(
    'BLOG_UNIVERSE', 'SPY,QLD,TLT,GLD,QQQ,IWM,EEM,EFA,XLU,XLE,XLF').split(',') if s.strip()]
WATCHLIST_SIZE = int(os.getenv('BLOG_WATCHLIST_SIZE', '10'))

SLOTS = {
    'pre_market':  ('Pre-Market Brief',  '08:30'),
    'market_open': ('Market Open',        '09:35'),
    'midday':      ('Midday Check',       '12:00'),
    'post_market': ('End of Day Report',  '16:15'),
    'weekly_review': ('Weekly Strategy Review', 'Sat 09:00'),
}

logging.basicConfig(level=logging.INFO,
                    format='%(asctime)s | %(levelname)-8s | %(message)s',
                    handlers=[logging.StreamHandler()], force=True)
logger = logging.getLogger(__name__)


def e(value: Any) -> str:
    """HTML-escape any value for safe interpolation."""
    return html.escape(str(value))


def money(v: Optional[float], dp: int = 2) -> str:
    if v is None:
        return 'n/a'
    sign = '-' if v < 0 else ''
    return f"{sign}${abs(v):,.{dp}f}"


def pct(v: Optional[float], dp: int = 2) -> str:
    if v is None:
        return 'n/a'
    return f"{v:+.{dp}f}%"


# ---------------------------------------------------------------------------
# Data layer - all facts come from here
# ---------------------------------------------------------------------------

class BlogData:
    """Loads every fact the posts use. Each loader degrades to None on failure."""

    QUOTE_SANITY_PCT = 15.0  # ignore quotes implausibly far from the prior close

    def __init__(self):
        self.client = AlpacaExecutionClient()
        self._daily: Dict[str, List[Dict[str, Any]]] = {}
        self._quotes: Dict[str, Dict[str, Any]] = {}
        self._intraday: Dict[str, List[Dict[str, Any]]] = {}
        self._portfolio: Optional[Dict[str, Any]] = None
        self._names: Dict[str, str] = {}
        self._load_portfolio()
        self._load_all()
        self._load_names()

    def _load_names(self) -> None:
        """Asset display names for every symbol the posts may mention."""
        try:
            names = self.client.get_asset_names(self._bar_symbols())
            self._names.update({k.upper(): v for k, v in names.items()})
        except Exception as ex:
            logger.warning(f"asset names unavailable: {ex}")

    def name(self, symbol: str) -> str:
        """'Alphabet Inc. (GOOGL)' - falls back to the bare ticker."""
        symbol = str(symbol).upper()
        if symbol not in self._names:
            try:
                self._names.update(
                    {k.upper(): v for k, v in
                     self.client.get_asset_names([symbol]).items()})
            except Exception:
                pass
        name = self._names.get(symbol)
        return f"{name} ({symbol})" if name else symbol

    def _bar_symbols(self) -> List[str]:
        """Universe plus the largest holdings - the gate table needs those bars."""
        held = [p['symbol'] for p in self._portfolio.get('positions', [])[:WATCHLIST_SIZE]] \
            if self._portfolio else []
        seen, out = set(), []
        for s in list(UNIVERSE) + held:
            if s not in seen:
                seen.add(s)
                out.append(s)
        return out

    # -- market data --------------------------------------------------------

    def _load_all(self) -> None:
        # per-symbol fetch with retry: multi-symbol requests intermittently
        # drop symbols on this data plan, and one bad symbol must not blank
        # the whole post
        start = (date.today() - timedelta(days=45)).isoformat()
        end = date.today().isoformat()
        failed = []
        for sym in self._bar_symbols():
            rows = []
            for attempt in (1, 2):
                try:
                    raw = self.client.get_bars([sym], TimeFrame.Day,
                                               start=start, end=end, limit=120)
                    df = (raw or {}).get(sym.upper())
                    if hasattr(df, 'iterrows'):
                        rows = [{'t': str(i)[:10], 'o': float(r.get('open', 0)),
                                 'h': float(r.get('high', 0)), 'l': float(r.get('low', 0)),
                                 'c': float(r.get('close', 0)), 'v': float(r.get('volume', 0))}
                                for i, r in df.iterrows()]
                    if rows:
                        break
                except Exception:
                    pass
            if rows:
                self._daily[sym.upper()] = sorted(rows, key=lambda x: x['t'])
            else:
                failed.append(sym)
        if failed:
            logger.warning(f"daily bars unavailable for: {', '.join(failed)}")

        try:
            self._quotes = self.client.get_latest_quote(self._bar_symbols()) or {}
        except Exception as ex:
            logger.warning(f"quotes unavailable: {ex}")

        try:
            tf = TimeFrame(15, TimeFrameUnit.Minute)
            raw = self.client.get_bars(
                self._bar_symbols(), tf,
                start=date.today().isoformat(),
                end=(date.today() + timedelta(days=1)).isoformat(), limit=200)
            for sym, df in (raw or {}).items():
                if hasattr(df, 'iterrows'):
                    rows = [{'t': str(i), 'o': float(r.get('open', 0)),
                             'h': float(r.get('high', 0)), 'l': float(r.get('low', 0)),
                             'c': float(r.get('close', 0)), 'v': float(r.get('volume', 0))}
                            for i, r in df.iterrows()]
                    self._intraday[sym.upper()] = sorted(rows, key=lambda x: x['t'])
        except Exception as ex:
            logger.warning(f"intraday bars unavailable: {ex}")

    # -- portfolio ----------------------------------------------------------

    def _load_portfolio(self) -> None:
        try:
            account = self.client.get_account()
            positions = self.client.get_positions()
            pos_list = [
                {'symbol': s, 'qty': float(p.qty), 'side': p.side,
                 'entry': float(p.avg_entry_price), 'current': float(p.current_price),
                 'mv': float(p.market_value), 'upnl': float(p.unrealized_pl),
                 'upnl_pct': float(p.unrealized_plpc) * 100.0}
                for s, p in positions.items()]
            pos_list.sort(key=lambda x: abs(x['mv']), reverse=True)
            equity = float(account.equity)
            self._portfolio = {
                'equity': equity, 'cash': float(account.cash),
                'buying_power': float(account.buying_power),
                'portfolio_value': float(account.portfolio_value),
                'maintenance_margin': float(account.maintenance_margin),
                'margin_level_pct': (equity / float(account.maintenance_margin) * 100.0
                                     if float(account.maintenance_margin) else None),
                'positions': pos_list,
                'gross': sum(p['mv'] for p in pos_list),
                'upnl': sum(p['upnl'] for p in pos_list),
                'winners': sum(1 for p in pos_list if p['upnl'] > 0),
                'losers': sum(1 for p in pos_list if p['upnl'] < 0),
            }
        except Exception as ex:
            logger.warning(f"portfolio unavailable: {ex}")

    # -- system events ------------------------------------------------------

    @staticmethod
    def _latest_record(pattern: str) -> Optional[Dict[str, Any]]:
        paths: List[str] = []
        for log_dir in LOG_DIRS:
            paths.extend(glob.glob(os.path.join(log_dir, pattern)))
        for path in sorted(set(paths), reverse=True):
            try:
                with open(path) as f:
                    records = json.load(f)
                for rec in reversed(records):
                    if rec.get('entry_gate'):
                        return rec
            except Exception:
                continue
        return None

    def gate_summary(self) -> Optional[Dict[str, Any]]:
        return self._latest_record('execution_log_*.json')

    def alert_digest(self) -> List[str]:
        """ALERT lines from today's daemon log (facts, verbatim)."""
        path = os.path.join(LOG_DIRS[0], f"monitor_alerts_{date.today().strftime('%Y%m%d')}.log")
        if not os.path.exists(path):
            path = os.path.join(LOG_DIRS[1], f"monitor_alerts_{date.today().strftime('%Y%m%d')}.log")
        lines: List[str] = []
        try:
            with open(path) as f:
                for line in f:
                    if ' ALERT ' in line:
                        lines.append(line.split(' ALERT ', 1)[1].strip())
        except OSError:
            return []
        return lines[-15:]

    def day_start_equity(self) -> Optional[float]:
        """Today's baseline equity from the alert daemon's persisted state."""
        for log_dir in LOG_DIRS:
            try:
                with open(os.path.join(log_dir, 'monitor_alerts_state.json')) as f:
                    state = json.load(f)
                if state.get('day') == date.today().isoformat():
                    return float(state.get('day_start_equity'))
            except Exception:
                continue
        return None

    def equity_history(self) -> List[Dict[str, Any]]:
        points: List[Dict[str, Any]] = []
        for log_dir in LOG_DIRS:
            try:
                with open(os.path.join(log_dir, 'monitor_equity_history.jsonl')) as f:
                    for line in f:
                        line = line.strip()
                        if line:
                            pt = json.loads(line)
                            points.append({'t': str(pt.get('t', ''))[:19],
                                           'equity': float(pt.get('equity', 0))})
            except Exception:
                pass
        for log_dir in LOG_DIRS:
            for path in glob.glob(os.path.join(log_dir, 'eod_*.log')):
                try:
                    with open(path) as f:
                        d = json.load(f)
                    points.append({'t': str(d.get('timestamp', ''))[:19],
                                   'equity': float(d.get('equity', 0))})
                except Exception:
                    continue
        points.sort(key=lambda p: p['t'])
        return points

    def latest_review(self) -> Optional[Dict[str, Any]]:
        paths: List[str] = []
        for log_dir in LOG_DIRS:
            paths.extend(glob.glob(os.path.join(log_dir, 'momentum_trend_review_*.json')))
        for path in sorted(set(paths), reverse=True):
            try:
                with open(path) as f:
                    return json.load(f)
            except Exception:
                continue
        return None

    # -- derived -------------------------------------------------------------

    def daily(self, symbol: str) -> List[Dict[str, Any]]:
        return self._daily.get(symbol, [])

    def quote_mid(self, symbol: str) -> Optional[float]:
        """Validated quote mid: bid/ask must be positive and plausible vs the
        last completed close, or the quote is treated as unusable."""
        q = self._quotes.get(symbol)
        if not q:
            return None
        try:
            bid, ask = float(q.get('bid') or 0), float(q.get('ask') or 0)
        except (TypeError, ValueError):
            return None
        if bid <= 0 or ask <= 0:
            return None
        mid = (bid + ask) / 2.0
        bars = self.daily(symbol)
        if len(bars) >= 1:
            prior_close = bars[-1]['c']
            if prior_close > 0 and abs(mid / prior_close - 1) * 100 > self.QUOTE_SANITY_PCT:
                logger.warning(f"quote for {symbol} failed sanity check "
                               f"(mid {mid:.2f} vs close {prior_close:.2f}) - ignored")
                return None
        return mid

    def portfolio(self) -> Dict[str, Any]:
        if self._portfolio is None:
            self._load_portfolio()
        return self._portfolio or {}

    def intraday_day_change(self) -> List[Dict[str, Any]]:
        """Today's % move per symbol from 15m bars vs prior daily close."""
        out = []
        for sym in UNIVERSE:
            bars = self._intraday.get(sym, [])
            today = [b for b in bars if b['t'][:10] == date.today().isoformat()]
            if not today:
                continue
            daily = self.daily(sym)
            prior = daily[-2]['c'] if len(daily) >= 2 else None
            if not prior:
                continue
            last = today[-1]['c']
            out.append({'symbol': sym, 'last': last, 'change_pct': (last / prior - 1) * 100.0,
                        'bars': len(today)})
        out.sort(key=lambda x: x['change_pct'], reverse=True)
        return out

    def gate_alignment(self) -> List[Dict[str, Any]]:
        """Factual: does each top holding pass the momentum gate rule today?
        Rows without enough history are marked no-data and excluded from counts."""
        rows = []
        for p in self.portfolio().get('positions', [])[:WATCHLIST_SIZE]:
            daily = self.daily(p['symbol'])
            if len(daily) < 21:
                rows.append({'symbol': p['symbol'], 'no_data': True})
                continue
            closes = [b['c'] for b in daily]
            sma20 = sum(closes[-21:-1]) / 20
            last = closes[-1]
            rows.append({
                'symbol': p['symbol'],
                'close': last, 'sma20': sma20,
                'vs_sma20_pct': (last / sma20 - 1) * 100.0,
                'pass': last > sma20 * 1.02,
                'upnl_pct': p['upnl_pct'],
                'no_data': False,
            })
        return rows


# ---------------------------------------------------------------------------
# HTML helpers
# ---------------------------------------------------------------------------

def table(headers: List[str], rows: List[List[Any]], right_cols: Optional[set] = None) -> str:
    right_cols = right_cols or set()
    out = ['<table><thead><tr>']
    for i, h in enumerate(headers):
        cls = ' class="num"' if i in right_cols else ''
        out.append(f'<th{cls}>{e(h)}</th>')
    out.append('</tr></thead><tbody>')
    for row in rows:
        out.append('<tr>')
        for i, cell in enumerate(row):
            cls = ' class="num"' if i in right_cols else ''
            raw = str(cell)
            css = cls
            if 'pos-num' in raw:
                raw = raw.replace('pos-num', '').strip()
                css = ' class="num pos"'
            elif 'neg-num' in raw:
                raw = raw.replace('neg-num', '').strip()
                css = ' class="num neg"'
            out.append(f'<td{css}>{e(raw)}</td>')
        out.append('</tr>')
    out.append('</tbody></table>')
    return ''.join(out)


def kpi_grid(items: List[Tuple[str, str]]) -> str:
    cards = []
    for k, v in items:
        raw = str(v)
        css = ''
        if 'pos-num' in raw:
            raw = raw.replace('pos-num', '').strip()
            css = ' pos'
        elif 'neg-num' in raw:
            raw = raw.replace('neg-num', '').strip()
            css = ' neg'
        cards.append(f'<div class="kpi"><div class="k">{e(k)}</div>'
                     f'<div class="v{css}">{e(raw)}</div></div>')
    return f'<div class="kpis">{"".join(cards)}</div>'


DISCLAIMER = ('<p class="disclaimer">Educational/research content only — not '
              'investment advice. All figures are factual snapshots of a live '
              'systematic trading system and public market data.</p>')


# ---------------------------------------------------------------------------
# Post builders
# ---------------------------------------------------------------------------

def _signed(v: float, dp: int = 2) -> str:
    """Value wrapped with a sign class the table renderer colours."""
    tag = 'pos-num' if v >= 0 else 'neg-num'
    return f"{tag} {v:+.{dp}f}"


def build_pre_market(d: BlogData) -> Dict[str, Any]:
    today = date.today()
    sections = []

    prior = [b for b in d.daily('SPY')]
    spy_note = ''
    if len(prior) >= 2:
        spy = prior[-1]
        spy_prev = prior[-2]
        spy_note = (f"{d.name('SPY')} closed {money(spy['c'])} "
                    f"({pct((spy['c']/spy_prev['c']-1)*100)}) "
                    f"on volume {spy['v']:,.0f}.")

    rows = []
    for sym in UNIVERSE:
        bars = d.daily(sym)
        if len(bars) < 2:
            continue
        last, prev = bars[-1], bars[-2]
        rows.append([d.name(sym), money(last['c']), _signed((last['c'] / prev['c'] - 1) * 100),
                     f"{last['v']:,.0f}"])
    sections.append(('Prior Session — Universe Recap', table(
        ['Symbol', 'Close', 'Change %', 'Volume'], rows, right_cols={1, 2, 3})))

    q_rows = []
    bad_quotes = []
    for sym in UNIVERSE:
        mid = d.quote_mid(sym)
        bars = d.daily(sym)
        if mid is None or len(bars) < 1:
            bad_quotes.append(sym)
            continue
        prior_close = bars[-1]['c']
        q_rows.append([d.name(sym), money(mid), _signed((mid / prior_close - 1) * 100)])
    quote_note = (f"<p class=\"dim\">Ignored {len(bad_quotes)} quote(s) that failed "
                  f"validation ({', '.join(bad_quotes)}).</p>" if bad_quotes else '')
    sections.append(('Pre-Market Quotes vs Prior Close', table(
        ['Symbol', 'Mid', 'Gap %'], q_rows, right_cols={1, 2}) + quote_note))

    if PORTFOLIO_MODE in ('aggregate', 'full'):
        pf = d.portfolio()
        pos = pf.get('positions', [])
        gross_pct = pf['gross'] / pf['equity'] * 100 if pf.get('equity') else None
        upnl_pct_gross = (pf['upnl'] / pf['gross'] * 100) if pf.get('gross') else None
        items = [('Positions', str(len(pos))),
                 ('Gross Exposure', pct(gross_pct))]
        if PORTFOLIO_MODE == 'full':
            items = [('Equity', money(pf.get('equity'))),
                     ('Unrealized P&L', _signed(pf.get('upnl', 0)))] + items
        detail = (f"{len(pos)} positions; {pf.get('winners', 0)} winners / "
                  f"{pf.get('losers', 0)} losers; unrealized "
                  + (money(pf['upnl']) if PORTFOLIO_MODE == 'full'
                     else pct(upnl_pct_gross) + ' of market value')
                  + ".") if pos else 'No open positions.'
        sections.append(('Book Snapshot (as of prior close)',
                         kpi_grid(items) + f"<p>{detail}</p>"))

    gate = d.gate_summary()
    plan = ('<ul>'
            '<li>09:35 ET — scheduled rebalance run (entry gate active: '
            'momentum rule, close > SMA20 × 1.02)</li>'
            '<li>Rebalance is executed in batches (sells first) with pre-flight '
            'API checks and post-fill verification</li>'
            '</ul>')
    if gate:
        g = gate['entry_gate']
        plan += (f"<p>Last completed run blocked {len(g.get('blocked', []))} of "
                 f"{g.get('n_long_targets', '?')} long targets ({g.get('rule')} rule).</p>")
    sections.append(('Today\'s Plan', plan))

    body = (f"<p>{e(spy_note)} Pre-market brief for {today.strftime('%A, %B %d, %Y')}. "
            f"All figures sourced from Alpaca market data before the session.</p>")
    return {'slot': 'pre_market', 'date': today.isoformat(),
            'title': f"Pre-Market Brief — {today.strftime('%a %b %d, %Y')}",
            'summary': 'Universe recap, pre-market gaps, book snapshot, and the day\'s plan.',
            'tags': ['pre-market', 'market-data'], 'lead': body, 'sections': sections}


def build_market_open(d: BlogData) -> Dict[str, Any]:
    today = date.today()
    sections = []

    rows = []
    for sym in UNIVERSE:
        bars = d.daily(sym)
        if len(bars) < 2:
            continue
        last, prev = bars[-1], bars[-2]
        same_day = last['t'] == today.isoformat()
        if not same_day:
            continue
        rows.append([d.name(sym), money(prev['c']), money(last['o']),
                     _signed((last['o'] / prev['c'] - 1) * 100),
                     _signed((last['c'] / last['o'] - 1) * 100),
                     f"{last['v']:,.0f}"])
    if rows:
        sections.append(('Opening Prices vs Prior Close', table(
            ['Symbol', 'Prior Close', 'Open', 'Gap %', 'From Open %', 'Volume'],
            rows, right_cols={1, 2, 3, 4, 5})))
    else:
        # data plan gives no same-session daily bars yet: fall back to quotes
        q_rows, skipped = [], []
        for sym in UNIVERSE:
            mid = d.quote_mid(sym)
            bars = d.daily(sym)
            if mid is None or len(bars) < 1:
                skipped.append(sym)
                continue
            q_rows.append([d.name(sym), money(bars[-1]['c']), money(mid),
                           _signed((mid / bars[-1]['c'] - 1) * 100)])
        note = ('<p class="dim">Same-session daily bars are not yet available on '
                'this data plan; showing latest quotes vs the last completed close.'
                + (f" {len(skipped)} quote(s) failed validation." if skipped else '')
                + '</p>')
        sections.append(('Early Session — Quotes vs Last Close', table(
            ['Symbol', 'Last Close', 'Quote Mid', 'Change %'], q_rows,
            right_cols={1, 2, 3}) + note))

    align = d.gate_alignment()
    if align:
        rows = []
        for a in align:
            if a.get('no_data'):
                rows.append([d.name(a['symbol']), '—', '—', 'NO DATA', '—'])
            else:
                rows.append([d.name(a['symbol']), money(a['close']),
                             _signed(a['vs_sma20_pct']),
                             'PASS' if a.get('pass') else 'BLOCK',
                             _signed(a.get('upnl_pct', 0))])
        evaluable = [a for a in align if not a.get('no_data')]
        passing = sum(1 for a in evaluable if a.get('pass'))
        sections.append(('Entry-Gate Alignment — Top Holdings (factual check)',
                         table(['Symbol', 'Close', 'vs SMA20 %', 'Gate', 'Position %'],
                               rows, right_cols={1, 2, 4}) +
                         f"<p>{passing} of {len(evaluable)} evaluable holdings "
                         f"clear the momentum gate on the last completed close "
                         f"(rule: close > SMA20 x 1.02).</p>"))

    if PORTFOLIO_MODE in ('aggregate', 'full'):
        pf = d.portfolio()
        upnl_pct_gross = (pf['upnl'] / pf['gross'] * 100) if pf.get('gross') else None
        kpis = [('Positions', str(len(pf.get('positions', [])))),
                ('Unrealized', _signed(pf.get('upnl', 0)) if PORTFOLIO_MODE == 'full'
                 else pct(upnl_pct_gross) + ' of MV'),
                ('Margin Level', pct(pf.get('margin_level_pct'), 0)),
                ('Winners / Losers', f"{pf.get('winners', 0)} / {pf.get('losers', 0)}")]
        if PORTFOLIO_MODE == 'full':
            kpis.insert(0, ('Equity', money(pf.get('equity'))))
        sections.append(('Opening Book Status', kpi_grid(kpis)))

    gate = d.gate_summary()
    if gate:
        res = gate.get('result', {})
        orders = res.get('orders', []) if isinstance(res, dict) else []
        buys = sum(1 for o in orders if o.get('side') == 'buy')
        sells = sum(1 for o in orders if o.get('side') == 'sell')
        g = gate['entry_gate']
        sections.append(('Last Rebalance Run', kpi_grid([
            ('Run Time', str(gate.get('timestamp', ''))[:19]),
            ('Mode', 'DRY RUN' if gate.get('dry_run') else 'LIVE'),
            ('Gate Blocked', f"{len(g.get('blocked', []))} / {g.get('n_long_targets', '?')}"),
            ('Orders', f"{len(orders)} ({buys}B / {sells}S)"),
            ('Stale Cancelled', str(len(res.get('cancelled_stale', [])))),
            ('Unfilled > Verify', str(res.get('still_open_after_verify', 0))),
        ])))

    body = (f"<p>Opening report for {today.strftime('%A, %B %d, %Y')}. "
            f"Gaps and volumes are the session's first prints from Alpaca; "
            f"the gate table is a factual alignment check, not a recommendation.</p>")
    return {'slot': 'market_open', 'date': today.isoformat(),
            'title': f"Market Open — {today.strftime('%a %b %d, %Y')}",
            'summary': 'Opening gaps, entry-gate alignment of the largest holdings, last rebalance outcome.',
            'tags': ['market-open', 'entry-gate'], 'lead': body, 'sections': sections}


def build_midday(d: BlogData) -> Dict[str, Any]:
    today = date.today()
    sections = []

    movers = d.intraday_day_change()
    if movers:
        rows = [[d.name(m['symbol']), money(m['last']), _signed(m['change_pct']),
                 str(m['bars'])] for m in movers]
        sections.append(('Intraday Movers (15-minute bars)', table(
            ['Symbol', 'Last', 'Day %', 'Bars'], rows, right_cols={1, 2, 3})))
    else:
        # intraday bars unavailable on this data plan - use validated quotes
        q_rows, skipped = [], []
        for sym in UNIVERSE:
            mid = d.quote_mid(sym)
            bars = d.daily(sym)
            if mid is None or len(bars) < 1:
                skipped.append(sym)
                continue
            q_rows.append([d.name(sym), money(mid),
                          _signed((mid / bars[-1]['c'] - 1) * 100)])
        q_rows.sort(key=lambda r: float(str(r[2]).split()[-1].rstrip('%')), reverse=True)
        note = ('<p class="dim">Intraday bars are not available on this data plan; '
                'showing latest quotes vs the last completed close.'
                + (f" {len(skipped)} quote(s) failed validation." if skipped else '')
                + '</p>')
        sections.append(('Movers — Quotes vs Last Close', table(
            ['Symbol', 'Quote Mid', 'Change %'], q_rows, right_cols={1, 2}) + note))

    if PORTFOLIO_MODE in ('aggregate', 'full'):
        pf = d.portfolio()
        pos = pf.get('positions', [])
        top_moved = sorted(pos, key=lambda p: abs(p['upnl_pct']), reverse=True)[:8]
        rows = [[d.name(p['symbol']), money(p['current']), _signed(p['upnl_pct']),
                 _signed(p['upnl'])] for p in top_moved]
        hist = d.equity_history()
        today_pts = [h for h in hist if h['t'][:10] == today.isoformat()]
        day_move, day_move_pct, day_move_val = None, None, None
        if len(today_pts) > 1:
            day_move_val = today_pts[-1]['equity'] - today_pts[0]['equity']
            day_move_pct = day_move_val / today_pts[0]['equity'] * 100
            day_move = _signed(day_move_val)
        else:
            baseline = d.day_start_equity()
            if baseline is not None:
                day_move_val = pf['equity'] - baseline
                day_move_pct = day_move_val / baseline * 100
                day_move = _signed(day_move_val)
        upnl_pct_gross = (pf['upnl'] / pf['gross'] * 100) if pf.get('gross') else None
        if PORTFOLIO_MODE == 'full':
            kpis = [('Equity', money(pf.get('equity'))),
                    ('Day Move', day_move or 'n/a'),
                    ('Unrealized', _signed(pf.get('upnl', 0))),
                    ('Positions', str(len(pos)))]
        else:
            kpis = [('Day Move', pct(day_move_pct) if day_move_pct is not None else 'n/a'),
                    ('Unrealized', pct(upnl_pct_gross) + ' of MV'),
                    ('Positions', str(len(pos)))]
        sections.append(('Portfolio — Day Progress', kpi_grid(kpis) + table(
            ['Symbol', 'Last', 'Position %', 'Unrealized $'],
            rows, right_cols={1, 2, 3})))

    alerts = d.alert_digest()
    if alerts:
        items = ''.join(f'<li>{e(a)}</li>' for a in alerts)
        sections.append(('System Alert Digest (verbatim, today)', f'<ul class="alerts">{items}</ul>'))
    else:
        sections.append(('System Alert Digest', '<p class="dim">No alerts raised today.</p>'))

    body = (f"<p>Midday check for {today.strftime('%A, %B %d, %Y')}. "
            f"Snapshot taken from live 15-minute bars and the account state.</p>")
    return {'slot': 'midday', 'date': today.isoformat(),
            'title': f"Midday Check — {today.strftime('%a %b %d, %Y')}",
            'summary': 'Intraday movers, portfolio day progress, and the system alert digest.',
            'tags': ['midday', 'alerts'], 'lead': body, 'sections': sections}


def build_post_market(d: BlogData) -> Dict[str, Any]:
    today = date.today()
    sections = []
    pf = d.portfolio()
    pos = pf.get('positions', [])

    kpis = [('Positions', str(len(pos))),
            ('Unrealized P&L', _signed(pf.get('upnl', 0))),
            ('Winners / Losers', f"{pf.get('winners', 0)} / {pf.get('losers', 0)}"),
            ('Gross Exposure', pct(pf['gross'] / pf['equity'] * 100 if pf.get('equity') else None, 1)),
            ('Margin Level', pct(pf.get('margin_level_pct'), 0))]
    if PORTFOLIO_MODE == 'full':
        kpis = [('Equity', money(pf.get('equity'))),
                ('Cash', money(pf.get('cash'))),
                ('Buying Power', money(pf.get('buying_power')))] + kpis
    sections.append(('Account & Exposure', kpi_grid(kpis)))

    if pos:
        top = sorted(pos, key=lambda p: p['upnl'], reverse=True)
        rows = [[d.name(p['symbol']), money(p['entry']), money(p['current']),
                 money(p['mv']), _signed(p['upnl']), _signed(p['upnl_pct'])]
                for p in top[:5] + top[-5:]]
        sections.append(('Best and Worst Performers (unrealized)', table(
            ['Symbol', 'Entry', 'Last', 'Value', 'Unrealized $', 'Unrealized %'],
            rows, right_cols={1, 2, 3, 4, 5})))

    universe_rows = []
    for sym in UNIVERSE:
        bars = d.daily(sym)
        if len(bars) < 2:
            continue
        last, prev = bars[-1], bars[-2]
        universe_rows.append([d.name(sym), money(prev['c']), money(last['c']),
                              _signed((last['c'] / prev['c'] - 1) * 100),
                              f"{last['v']:,.0f}",
                              f"{(last['h'] - last['l']) / last['l'] * 100:.1f}%"])
    sections.append(('Universe — Latest Daily Close', table(
        ['Symbol', 'Prior Close', 'Close', 'Change %', 'Volume', 'Range %'],
        universe_rows, right_cols={1, 2, 3, 4, 5})))

    gate = d.gate_summary()
    if gate:
        g = gate['entry_gate']
        res = gate.get('result', {})
        orders = res.get('orders', []) if isinstance(res, dict) else []
        blocked = g.get('blocked', [])
        sections.append(('Entry Gate & Execution (factual)', kpi_grid([
            ('Mode', 'DRY RUN' if gate.get('dry_run') else 'LIVE'),
            ('Long Targets', str(g.get('n_long_targets', '?'))),
            ('Blocked', str(len(blocked))),
            ('Passed', str(len(g.get('passed', [])))),
            ('Orders', str(len(orders))),
            ('Stale Cancelled', str(len(res.get('cancelled_stale', [])))),
            ('Unfilled > Verify', str(res.get('still_open_after_verify', 0))),
        ]) + (f"<p>Blocked names (sample): {e(', '.join(d.name(b['symbol']) for b in blocked[:12]))}"
              f"{'…' if len(blocked) > 12 else ''}.</p>" if blocked else '')))

    if pos:
        top10_mv = sum(p['mv'] for p in pos[:10])
        conc = top10_mv / pf['gross'] * 100 if pf.get('gross') else None
        upnl_pct_gross = (pf['upnl'] / pf['gross'] * 100) if pf.get('gross') else None
        if PORTFOLIO_MODE == 'full':
            structure_rows = [['Positions', str(len(pos))],
                              ['Top-10 market value share', pct(conc, 1)],
                              ['Long value', money(pf['gross'])],
                              ['Short value', money(0.0)],
                              ['Unrealized P&L', money(pf.get('upnl'))]]
        else:
            structure_rows = [['Positions', str(len(pos))],
                              ['Top-10 market value share', pct(conc, 1)],
                              ['Unrealized P&L', pct(upnl_pct_gross) + ' of MV']]
        sections.append(('Book Structure', table(
            ['Metric', 'Value'], structure_rows, right_cols={1})))

    sections.append(('Notes', '<ul>'
                     '<li>Gate rule: momentum (close > SMA20 × 1.02); a blocked '
                     'name holds its current weight — no new buying, no forced exits.</li>'
                     '<li>Rebalances submit in batches (sells first) and verify fills '
                     'afterwards; anything unfilled past verification is cancelled.</li>'
                     '</ul>'))

    body = (f"<p>End-of-day report for {today.strftime('%A, %B %d, %Y')}. "
            f"All figures are the session's closing state from Alpaca.</p>")
    return {'slot': 'post_market', 'date': today.isoformat(),
            'title': f"End of Day Report — {today.strftime('%a %b %d, %Y')}",
            'summary': 'Closing P&L, winners/losers, exposure, fills and the entry-gate outcome.',
            'tags': ['eod', 'analytics'], 'lead': body, 'sections': sections}


def build_weekly_review(d: BlogData) -> Dict[str, Any]:
    today = date.today()
    sections = []

    hist = d.equity_history()
    week_start = (today - timedelta(days=today.weekday() or 7)).isoformat()
    week_pts = [h for h in hist if h['t'][:10] >= (today - timedelta(days=7)).isoformat()]
    if len(week_pts) > 1:
        change = (week_pts[-1]['equity'] - week_pts[0]['equity']) / week_pts[0]['equity'] * 100
        if PORTFOLIO_MODE == 'full':
            kpis = [('Start Equity', money(week_pts[0]['equity'])),
                    ('Latest Equity', money(week_pts[-1]['equity'])),
                    ('7-Day Change', _signed(change)),
                    ('Data Points', str(len(week_pts)))]
        else:
            kpis = [('7-Day Change', pct(change)),
                    ('Data Points', str(len(week_pts)))]
        sections.append(('Portfolio — Last 7 Days', kpi_grid(kpis)))

    rows = []
    for sym in UNIVERSE:
        bars = d.daily(sym)
        if len(bars) < 6:
            continue
        week = bars[-6:]
        chg = (week[-1]['c'] / week[0]['c'] - 1) * 100
        vol = sum(b['v'] for b in week)
        rows.append([d.name(sym), money(week[-1]['c']), _signed(chg), f"{vol:,.0f}"])
    if rows:
        sections.append(('Universe — Weekly Performance', table(
            ['Symbol', 'Close', 'Week %', 'Volume (6d)'], rows, right_cols={1, 2, 3})))

    review = d.latest_review()
    if review and review.get('summaries'):
        rows = []
        for s in review['summaries']:
            lo, hi = s.get('ci', [None, None])
            rows.append([s['label'],
                         _signed(s.get('mean_net', 0)),
                         f"{s.get('positive_cells', 0)}/{s.get('n_cells', 0)}",
                         _signed(s.get('mean_excess', 0)),
                         f"p={s.get('sign_p', 1):.3f}",
                         str(s.get('trades', 0))])
        sections.append(('Strategy Review — Momentum vs Trend (2019–2026, net of 5bps)', table(
            ['Variant', 'Mean Annual %', 'Cells +', 'Excess vs Null', 'Sign Test', 'Trades'],
            rows, right_cols={1, 2, 3, 5}) +
            '<p>Excess is measured against a randomized, exposure-matched baseline; '
            'a positive sign test is the only evidence that timing — not exposure — '
            'adds value. Source: momentum_trend_review.py.</p>'))

    sections.append(('Method Notes', '<ul>'
                     '<li>Windows: 8 independent calendar-year blocks per symbol; '
                     'significance via exact sign tests and 90% bootstrap CIs.</li>'
                     '<li>Selecting a variant from these results is data snooping — '
                     'this table evaluates fixed rules, it does not rank them.</li>'
                     '</ul>'))

    body = (f"<p>Weekly review for the week beginning {week_start}. "
            f"Seven-day portfolio change, universe performance, and the standing "
            f"strategy evaluation.</p>")
    return {'slot': 'weekly_review', 'date': today.isoformat(),
            'title': f"Weekly Strategy Review — {today.strftime('%b %d, %Y')}",
            'summary': 'Seven-day performance, universe weekly moves, and the momentum-vs-trend evaluation.',
            'tags': ['weekly', 'strategy-review'], 'lead': body, 'sections': sections}


BUILDERS = {
    'pre_market': build_pre_market,
    'market_open': build_market_open,
    'midday': build_midday,
    'post_market': build_post_market,
    'weekly_review': build_weekly_review,
}


# ---------------------------------------------------------------------------
# Static site rendering
# ---------------------------------------------------------------------------

STYLE = """
:root{--bg:#0d1117;--panel:#161b22;--border:#30363d;--text:#e6edf3;--dim:#8b949e;
--green:#3fb950;--red:#f85149;--accent:#58a6ff}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);
font:15px/1.6 -apple-system,BlinkMacSystemFont,"Segoe UI",Helvetica,Arial,sans-serif}
a{color:var(--accent);text-decoration:none}a:hover{text-decoration:underline}
.wrap{max-width:880px;margin:0 auto;padding:24px 16px 60px}
header.site{border-bottom:1px solid var(--border);margin-bottom:24px;padding-bottom:12px}
header.site h1{font-size:20px;margin:0}
header.site .meta{color:var(--dim);font-size:13px;margin-top:4px}
article h1{font-size:24px;line-height:1.3;margin:0 0 4px}
article .meta{color:var(--dim);font-size:13px;margin-bottom:20px}
h2{font-size:15px;text-transform:uppercase;letter-spacing:.06em;color:var(--dim);
border-bottom:1px solid var(--border);padding-bottom:6px;margin:28px 0 12px}
table{width:100%;border-collapse:collapse;font-size:14px;margin:8px 0}
th{text-align:left;color:var(--dim);font-size:11px;text-transform:uppercase;
letter-spacing:.06em;border-bottom:1px solid var(--border);padding:6px 8px}
td{padding:6px 8px;border-bottom:1px solid #21262d}
.num{text-align:right;font-variant-numeric:tabular-nums}
.pos{color:var(--green)}.neg{color:var(--red)}
.kpis{display:grid;gap:10px;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));margin:10px 0}
.kpi{background:var(--panel);border:1px solid var(--border);border-radius:8px;padding:10px 12px}
.kpi .k{color:var(--dim);font-size:11px;text-transform:uppercase;letter-spacing:.06em}
.kpi .v{font-size:17px;font-weight:600;margin-top:2px}
ul.alerts{list-style:none;padding:0;font-size:13px}
ul.alerts li{background:var(--panel);border:1px solid var(--border);border-radius:6px;
padding:8px 10px;margin-bottom:6px;color:var(--dim)}
.disclaimer{color:var(--dim);font-size:12px;border-top:1px solid var(--border);
margin-top:36px;padding-top:14px}
.dim{color:var(--dim)}
.postlist{list-style:none;padding:0}
.postlist li{background:var(--panel);border:1px solid var(--border);border-radius:8px;
padding:14px 16px;margin-bottom:10px}
.postlist .t{font-weight:600;font-size:16px}.postlist .d{color:var(--dim);font-size:12px}
.postlist .s{color:var(--dim);font-size:13px;margin-top:4px}
.tag{display:inline-block;background:#21262d;border:1px solid var(--border);border-radius:20px;
padding:1px 9px;font-size:11px;color:var(--dim);margin-right:5px}
footer{margin-top:40px;color:var(--dim);font-size:12px;text-align:center}
"""


def page_shell(title: str, body: str, home_href: str = 'index.html') -> str:
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{e(title)}</title>
<style>{STYLE}</style></head>
<body><div class="wrap">
<header class="site"><h1><a href="{e(home_href)}" style="color:inherit">{e(BLOG_TITLE)}</a></h1>
<div class="meta">Systematic finance journal — every figure sourced from live data</div></header>
{body}
<footer>Generated {datetime.now().strftime('%Y-%m-%d %H:%M')} local time · data: Alpaca market + account APIs</footer>
</div></body></html>"""


def post_to_markdown(post: Dict[str, Any]) -> str:
    """Markdown twin of each post (source of record / future static generators)."""
    lines = ['---',
             f"title: {post['title']}", f"date: {post['date']}",
             f"tags: [{', '.join(post['tags'])}]",
             f"summary: {post['summary']}", '---', '', post['lead'], '']
    for heading, body_html in post['sections']:
        lines.append(f"## {heading}")
        lines.append('')
        lines.append('<!-- rendered table/section — see the HTML twin -->')
        lines.append('')
    lines.append(DISCLAIMER.replace('<p class="disclaimer">', '').replace('</p>', ''))
    return '\n'.join(lines)


def post_to_html(post: Dict[str, Any]) -> str:
    parts = [f'<article><h1>{e(post["title"])}</h1>',
             f'<div class="meta">{e(post["date"])} · '
             + ''.join(f'<span class="tag">{e(t)}</span>' for t in post['tags'])
             + f'</div>{post["lead"]}']
    for heading, body_html in post['sections']:
        parts.append(f'<h2>{e(heading)}</h2>{body_html}')
    parts.append(DISCLAIMER)
    parts.append('</article>')
    return page_shell(post['title'], ''.join(parts), home_href='../index.html')


def render_index(posts: List[Dict[str, Any]]) -> str:
    items = ''.join(
        f'<li><div class="t"><a href="posts/{e(p["slug"])}.html">{e(p["title"])}</a></div>'
        f'<div class="d">{e(p["date"])} · {e(p["slot"])}</div>'
        f'<div class="s">{e(p["summary"])}</div></li>'
        for p in posts)
    body = (f'<h2>Latest Posts</h2><ul class="postlist">{items}</ul>'
            if items else '<p class="dim">No posts yet.</p>')
    return page_shell(BLOG_TITLE, body)


def render_rss(posts: List[Dict[str, Any]]) -> str:
    base = BLOG_BASE_URL or ''
    items = []
    for p in posts[:20]:
        link = f"{base}/posts/{p['slug']}.html" if base else f"posts/{p['slug']}.html"
        items.append(
            f"<item><title>{e(p['title'])}</title>"
            f"<link>{e(link)}</link><guid isPermaLink=\"false\">{e(p['slug'])}</guid>"
            f"<pubDate>{e(p['date'])}</pubDate>"
            f"<description>{e(p['summary'])}</description></item>")
    return ("<?xml version=\"1.0\" encoding=\"UTF-8\"?>"
            "<rss version=\"2.0\"><channel>"
            f"<title>{e(BLOG_TITLE)}</title><link>{e(base or '/')}</link>"
            f"<description>Data-driven systematic finance journal</description>"
            f"{''.join(items)}</channel></rss>")


def manifest_path() -> str:
    return os.path.join(BLOG_DIR, 'posts.json')


def load_manifest() -> List[Dict[str, Any]]:
    try:
        with open(manifest_path()) as f:
            return json.load(f)
    except Exception:
        return []


def save_manifest(posts: List[Dict[str, Any]]) -> None:
    with open(manifest_path(), 'w') as f:
        json.dump(posts, f, indent=2)


def slugify(post: Dict[str, Any]) -> str:
    return f"{post['date']}-{post['slot']}"


def write_post(post: Dict[str, Any]) -> List[str]:
    """Write one post (HTML + Markdown) and rebuild index/RSS."""
    os.makedirs(os.path.join(BLOG_DIR, 'posts'), exist_ok=True)
    post['slug'] = slugify(post)
    html_path = os.path.join(BLOG_DIR, 'posts', f"{post['slug']}.html")
    md_path = os.path.join(BLOG_DIR, 'posts', f"{post['slug']}.md")
    with open(html_path, 'w') as f:
        f.write(post_to_html(post))
    with open(md_path, 'w') as f:
        f.write(post_to_markdown(post))

    posts = [p for p in load_manifest() if p.get('slug') != post['slug']]
    posts.insert(0, {'slug': post['slug'], 'date': post['date'], 'slot': post['slot'],
                     'title': post['title'], 'summary': post['summary'],
                     'tags': post['tags']})
    posts.sort(key=lambda p: (p['date'], p['slot']), reverse=True)
    save_manifest(posts)

    with open(os.path.join(BLOG_DIR, 'index.html'), 'w') as f:
        f.write(render_index(posts))
    with open(os.path.join(BLOG_DIR, 'rss.xml'), 'w') as f:
        f.write(render_rss(posts))

    logger.info(f"Published {post['slug']} -> {html_path}")
    return [html_path, md_path]


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(description='Data-driven finance blog publisher')
    sub = parser.add_subparsers(dest='command')

    post_cmd = sub.add_parser('post', help='publish one post')
    post_cmd.add_argument('--slot', required=True, choices=sorted(BUILDERS))
    post_cmd.add_argument('--dry-run', action='store_true',
                          help='print the post, write nothing')

    sub.add_parser('all', help='rebuild index and RSS from the manifest')
    sub.add_parser('cron', help='print the cron schedule for all slots')

    args = parser.parse_args()
    os.makedirs(BLOG_DIR, exist_ok=True)

    if args.command == 'cron':
        lines = [
            f"# Blog publishing (add to crontab; TZ=America/New_York)",
            f"30 8 * * 1-5 cd {_HERE} && {'../.venv/bin/python' if os.path.exists('../.venv/bin/python') else 'python'} blog_publisher.py post --slot pre_market",
            f"35 9 * * 1-5 cd {_HERE} && {'../.venv/bin/python' if os.path.exists('../.venv/bin/python') else 'python'} blog_publisher.py post --slot market_open",
            f"0 12 * * 1-5 cd {_HERE} && {'../.venv/bin/python' if os.path.exists('../.venv/bin/python') else 'python'} blog_publisher.py post --slot midday",
            f"15 16 * * 1-5 cd {_HERE} && {'../.venv/bin/python' if os.path.exists('../.venv/bin/python') else 'python'} blog_publisher.py post --slot post_market",
            f"0 9 * * 6 cd {_HERE} && {'../.venv/bin/python' if os.path.exists('../.venv/bin/python') else 'python'} blog_publisher.py post --slot weekly_review",
        ]
        print('\n'.join(lines))
        return

    if args.command == 'all':
        posts = load_manifest()
        with open(os.path.join(BLOG_DIR, 'index.html'), 'w') as f:
            f.write(render_index(posts))
        with open(os.path.join(BLOG_DIR, 'rss.xml'), 'w') as f:
            f.write(render_rss(posts))
        logger.info(f"Rebuilt index/RSS over {len(posts)} posts")
        return

    if args.command != 'post':
        parser.print_help()
        return

    data = BlogData()
    post = BUILDERS[args.slot](data)
    post['slug'] = slugify(post)

    if args.dry_run:
        print(f"# {post['title']}\n")
        print(post['lead'])
        for heading, body_html in post['sections']:
            print(f"\n## {heading}")
            text = (body_html.replace('<p>', '\n').replace('</p>', '')
                    .replace('<li>', ' - ').replace('</li>', '')
                    .replace('<ul>', '').replace('</ul>', '')
                    .replace('<div', '\n<div').replace('</div>', '\n'))
            import re
            text = re.sub(r'<[^>]+>', ' ', text)
            print(re.sub(r'\s+', ' ', text).strip()[:600])
        print(f"\n[DRY RUN] would write {BLOG_DIR}/posts/{post['slug']}.html")
        return

    paths = write_post(post)
    print(f"Published: {paths[0]}")


if __name__ == '__main__':
    main()