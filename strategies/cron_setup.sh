#!/bin/bash
# =============================================================================
# CRON SETUP FOR OPENBB REVENUE STRATEGIES
# =============================================================================
# Run this script to install the cron jobs:
#   ./cron_setup.sh install
# 
# To remove:
#   ./cron_setup.sh remove
# 
# To view current:
#   ./cron_setup.sh show
# =============================================================================

set -e

PROJECT_DIR="/Users/oluwaferanmi/revenue/strategies"
VENV_ACTIVATE="source $PROJECT_DIR/../.venv/bin/activate"
LOG_DIR="$PROJECT_DIR/logs"
CRON_COMMENT="# OPENBB_REVENUE_STRATEGIES"

# Ensure log directory exists
mkdir -p "$LOG_DIR"

# =============================================================================
# CRON JOB DEFINITIONS
# =============================================================================

# -----------------------------------------------------------------------------
# FINANCE BLOG PUBLISHING (data-driven posts: pre_market 08:30, market_open
# 09:35, midday 12:00, post_market 16:15 Mon-Fri; weekly_review Sat 09:00 ET)
# Each run writes docs/blog/posts/<date>-<slot>.html and rebuilds index/rss
# -----------------------------------------------------------------------------
read -r -d '' CRON_JOBS_BLOG <<'EOF' || true
TZ=America/New_York

30 8 * * 1-5 cd PROJECT_DIR && source $VENV_ACTIVATE && python blog_publisher.py post --slot pre_market >> LOG_DIR/blog_premarket_$(date +\%Y\%m\%d).log 2>&1
35 9 * * 1-5 cd PROJECT_DIR && source $VENV_ACTIVATE && python blog_publisher.py post --slot market_open >> LOG_DIR/blog_open_$(date +\%Y\%m\%d).log 2>&1
0 12 * * 1-5 cd PROJECT_DIR && source $VENV_ACTIVATE && python blog_publisher.py post --slot midday >> LOG_DIR/blog_midday_$(date +\%Y\%m\%d).log 2>&1
15 16 * * 1-5 cd PROJECT_DIR && source $VENV_ACTIVATE && python blog_publisher.py post --slot post_market >> LOG_DIR/blog_eod_$(date +\%Y\%m\%d).log 2>&1
0 9 * * 6 cd PROJECT_DIR && source $VENV_ACTIVATE && python blog_publisher.py post --slot weekly_review >> LOG_DIR/blog_weekly_$(date +\%Y\%m\%d).log 2>&1
EOF
CRON_JOBS_BLOG="${CRON_JOBS_BLOG//PROJECT_DIR/$PROJECT_DIR}"
CRON_JOBS_BLOG="${CRON_JOBS_BLOG//LOG_DIR/$LOG_DIR}"
CRON_JOBS_BLOG="${CRON_JOBS_BLOG//\$VENV_ACTIVATE/$VENV_ACTIVATE}"

# =============================================================================
# OPENBB REVENUE STRATEGIES - AUTOMATED TRADING SCHEDULE
# All times in ET (Eastern Time) - adjust TZ if needed
# =============================================================================

# Set timezone to Eastern Time
TZ=America/New_York

# -----------------------------------------------------------------------------
# DAILY PRE-MARKET (6:30 AM ET) - Prepare signals before market open
# -----------------------------------------------------------------------------
30 6 * * 1-5 $VENV_ACTIVATE && cd $PROJECT_DIR && python cli.py strategy run --strategy all >> $LOG_DIR/premarket_$(date +\%Y\%m\%d).log 2>&1

# -----------------------------------------------------------------------------
# DAILY REBALANCE (9:35 AM ET) - Execute rebalance 5 min after market open
# Uses limit orders to avoid open auction volatility
# -----------------------------------------------------------------------------
# INTRADAY TACTICAL SCAN (Every 5 min during market hours) - Scan for trade signals
# -----------------------------------------------------------------------------
*/5 9-15 * * 1-5 $VENV_ACTIVATE && cd $PROJECT_DIR && python intraday_tactical.py --scan-once >> $LOG_DIR/intraday_tactical_$(date +\%Y\%m\%d).log 2>&1

# INTRADAY MONITORING (Every 30 min during market hours) - Check positions
# -----------------------------------------------------------------------------
0,30 9-15 * * 1-5 $VENV_ACTIVATE && cd $PROJECT_DIR && python cli.py account status >> $LOG_DIR/monitor_$(date +\%Y\%m\%d).log 2>&1

# -----------------------------------------------------------------------------
# DAILY POST-MARKET (4:15 PM ET) - Record end-of-day positions
# -----------------------------------------------------------------------------
15 16 * * 1-5 $VENV_ACTIVATE && cd $PROJECT_DIR && python cli.py account status >> $LOG_DIR/eod_$(date +\%Y\%m\%d).log 2>&1

# -----------------------------------------------------------------------------
# WEEKLY DEEP ANALYSIS (Saturday 8:00 AM ET) - Full strategy review
# -----------------------------------------------------------------------------
0 8 * * 6 $VENV_ACTIVATE && cd $PROJECT_DIR && python cli.py strategy run --strategy all --save >> $LOG_DIR/weekly_$(date +\%Y\%m\%d).log 2>&1

# -----------------------------------------------------------------------------
# WEEKLY BACKTEST UPDATE (Sunday 8:00 AM ET) - Refresh backtest data
# -----------------------------------------------------------------------------
0 8 * * 0 $VENV_ACTIVATE && cd $PROJECT_DIR && python cli.py strategy run --strategy all --save >> $LOG_DIR/backtest_$(date +\%Y\%m\%d).log 2>&1

# -----------------------------------------------------------------------------
# MONTHLY RISK REVIEW (1st of month 7:00 AM ET) - Portfolio risk metrics
# -----------------------------------------------------------------------------
0 7 1 * * $VENV_ACTIVATE && cd $PROJECT_DIR && python cli.py account status >> $LOG_DIR/monthly_$(date +\%Y\%m\%d).log 2>&1

# -----------------------------------------------------------------------------
# DAILY LOG CLEANUP (3:00 AM ET) - Remove logs older than 90 days
# -----------------------------------------------------------------------------
0 3 * * * find $LOG_DIR -name "*.log" -mtime +90 -delete 2>/dev/null; find $LOG_DIR -name "*.json" -mtime +90 -delete 2>/dev/null

# -----------------------------------------------------------------------------
# HEALTH CHECK (Every hour) - Verify system is responsive
# -----------------------------------------------------------------------------
0 * * * * $VENV_ACTIVATE && cd $PROJECT_DIR && python cli.py test >> $LOG_DIR/health_$(date +\%Y\%m\%d).log 2>&1

EOF

# =============================================================================
# ALTERNATIVE: SIMPLIFIED SCHEDULE (Less Frequent)
# =============================================================================

read -r -d '' CRON_JOBS_SIMPLE <<'EOF' || true
# =============================================================================
# SIMPLIFIED SCHEDULE - Lower Frequency
# =============================================================================

TZ=America/New_York

# Daily at 7:00 AM - Generate signals
0 7 * * 1-5 $VENV_ACTIVATE && cd $PROJECT_DIR && python cli.py strategy run --strategy all >> $LOG_DIR/daily_$(date +\%Y\%m\%d).log 2>&1

# Daily at 9:35 AM - Rebalance (after market open) — non-interactive (no prompt)
35 9 * * 1-5 $VENV_ACTIVATE && cd $PROJECT_DIR && python cli.py position rebalance --no-dry-run >> $LOG_DIR/rebalance_$(date +\%Y\%m\%d).log 2>&1

# Daily at 4:15 PM - End of day snapshot
15 16 * * 1-5 $VENV_ACTIVATE && cd $PROJECT_DIR && python cli.py account status >> $LOG_DIR/eod_$(date +\%Y\%m\%d).log 2>&1

# Weekly Saturday 9:00 AM - Full review
0 9 * * 6 $VENV_ACTIVATE && cd $PROJECT_DIR && python cli.py strategy run --strategy all --save >> $LOG_DIR/weekly_$(date +\%Y\%m\%d).log 2>&1

# Monthly 1st at 7:00 AM - Risk review
0 7 1 * * $VENV_ACTIVATE && cd $PROJECT_DIR && python cli.py account status >> $LOG_DIR/monthly_$(date +\%Y\%m\%d).log 2>&1

# Daily log cleanup at 3 AM
0 3 * * * find $LOG_DIR -name "*.log" -mtime +90 -delete; find $LOG_DIR -name "*.json" -mtime +90 -delete

EOF

# =============================================================================
# FUNCTIONS
# =============================================================================

install_cron() {
    local schedule="${1:-full}"
    local jobs=""
    local blog_jobs="$CRON_JOBS_BLOG"

    if [[ "${2:-}" == "noblog" ]]; then
        blog_jobs=""
    fi

    if [[ "$schedule" == "simple" ]]; then
        jobs="$CRON_JOBS_SIMPLE"
    else
        jobs="$CRON_JOBS"
    fi

    jobs="$blog_jobs$jobs"
    
    # Create temporary cron file
    local temp_cron=$(mktemp)
    
    # Get existing crontab (excluding ALL our project-related lines)
    crontab -l 2>/dev/null | grep -v -E "(revenue/strategies|premarket_|rebalance_|eod_|weekly_|backtest_|monthly_|monitor_|health_|daily_|strategy run|position rebalance|account status|cli.py)" > "$temp_cron" || true
    
    # Add our jobs
    echo "$CRON_COMMENT" >> "$temp_cron"
    echo "$jobs" >> "$temp_cron"
    
    # Install
    crontab "$temp_cron"
    rm "$temp_cron"
    
    echo "✅ Cron jobs installed ($schedule schedule)"
    echo ""
    echo "View with: crontab -l"
}

remove_cron() {
    local temp_cron=$(mktemp)
    # Remove ALL lines related to our project
    crontab -l 2>/dev/null | grep -v -E "(OPENBB_REVENUE_STRATEGIES|SIMPLIFIED_SCHEDULE|OPENBB REVENUE STRATEGIES|All times in ET|revenue/strategies|premarket_|rebalance_|eod_|weekly_|backtest_|monthly_|monitor_|health_|daily_|strategy run|position rebalance|account status|cli.py)" > "$temp_cron" || true
    crontab "$temp_cron"
    rm "$temp_cron"
    echo "✅ Cron jobs removed"
}

show_cron() {
    echo "Current cron jobs for OpenBB Revenue Strategies:"
    echo "=================================================="
    crontab -l 2>/dev/null | grep -A 100 "$CRON_COMMENT" || echo "No jobs found"
}

test_run() {
    echo "Testing command execution..."
    cd "$PROJECT_DIR"
    $VENV_ACTIVATE && python cli.py test
}

# =============================================================================
# MAIN
# =============================================================================

case "${1:-help}" in
    install)
        install_cron "${2:-full}"
        ;;
    install-simple)
        install_cron "simple"
        ;;
    remove)
        remove_cron
        ;;
    show)
        show_cron
        ;;
    test)
        test_run
        ;;
    logs)
        echo "Recent logs:"
        ls -la "$LOG_DIR"/*.log 2>/dev/null | tail -20
        ;;
    *)
        echo "Usage: $0 {install|install-simple|remove|show|test|logs}"
        echo ""
        echo "  install         - Install full schedule (pre-market, intraday, post-market)"
        echo "  install-simple  - Install simplified schedule (daily + weekly)"
        echo "  remove          - Remove all OpenBB cron jobs"
        echo "  show            - Show current cron jobs"
        echo "  test            - Test system connectivity"
        echo "  logs            - Show recent log files"
        echo ""
        echo "Schedules run in Eastern Time (TZ=America/New_York)"
        echo "Logs saved to: $LOG_DIR/"
        ;;
esac