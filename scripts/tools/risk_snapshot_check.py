"""
risk_snapshot_check.py
Build one real risk snapshot from the paper account and noctis_dev and print it; writes nothing

Shows what risk would see this cycle: the capped equity, today's change, every halt, each strategy's budgets
and states, and the events record_risk_events would save. Doesn't need the market open.

Run from the repo root with the venv active:
    python scripts/tools/risk_snapshot_check.py
"""

#Standard Library
from datetime import datetime, timezone

#Local Imports
from paper_helpers import connect_paper
from execution import AlpacaBroker
from risk import build_context
from storage.connections import get_connection

def describe(context):
    """Return the snapshot as readable lines"""
    lines = [f"Risk snapshot at {context.as_of:%Y-%m-%d %H:%M:%S} UTC",
             f"  equity used (capped): ${context.equity:,.2f}   start of day (capped): ${context.start_equity:,.2f}",
             f"  today's change at Alpaca: ${context.account_daily_change:+,.2f}   buying power: ${context.buying_power:,.2f}",
             f"  kill switch: {'ON' if context.kill_switch else 'off'}   live budgets scaled to: {context.scale_down:.0%}",
             f"  open positions: {len(context.open_positions)}   exits today: {len(context.recent_exits)}   "
             f"Alpaca holds: {dict((b.ticker, b.shares) for b in context.broker_positions) or 'nothing'}",
             "", "  Strategies:"]
    for state in context.strategies:
        halts = [name for name, on in (("drawdown pause", state.drawdown_paused),) if on]
        halts += [f"daily halt ({holding_type})" for holding_type in sorted(state.halted_holding_types)]
        lines.append(f"    {state.name or state.strategy_id} [{state.mode}]: budget ${state.budget:,.2f}, "
                     f"effective ${state.effective_budget:,.2f}, trading ${state.trading_budget:,.2f}, "
                     f"today {state.daily_pnl or '{}'}, drawdown ${state.drawdown:,.2f}"
                     + (f", {', '.join(halts)}" if halts else ""))
    lines += ["", "  Events record_risk_events would save:" if context.events else "  No new events this cycle."]
    lines += [f"    [{event.channel}] {event.event_type}: {event.message}" for event in context.events]
    return lines

def main():
    trading_client, _ = connect_paper()
    conn = get_connection()
    try:
        context = build_context(conn, AlpacaBroker(trading_client), datetime.now(timezone.utc), "PAPER",
                                failed_writes=frozenset())
    finally:
        conn.close()
    print("\n".join(describe(context)))
    print("\nNothing was written: no bot_events rows, no alerts.")

if __name__ == "__main__":
    main()
