"""
paper_helpers.py
Shared helpers for the paper checks: connect to the paper account and noctis_dev, report PASS / FAIL, wait on Alpaca
and the database, flatten SPY, and run the fill stream (in this process or as the real process). Not a check itself.
"""

#Standard Library
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_DIR / "src"))

#Third Party Libraries
from alpaca.trading.enums import QueryOrderStatus, TimeInForce
from alpaca.trading.requests import GetOrdersRequest, MarketOrderRequest
import psutil

#Local Imports
import credentials
from alpaca_client import create_alpaca_shd_client, create_alpaca_trading_client
from app import IdentityError, check_app_settings, configured, load_dev
from config.constants import MARKET_DATA_PLAN, MARKET_DATA_PROFILES
from config.settings import get_market_data_profile
from data import PriceUnavailable, get_latest_trades
from execution import AlpacaBroker
from execution.broker import BrokerError
from fills.stream import FillStream

TICKER = "SPY"
STRATEGY = "paper_check"
FILL_WAIT_SECONDS = 30
RECORD_WAIT_SECONDS = 75
STREAM_CONNECT_SECONDS = 8
NOT_TESTED = 3
OUTPUT_DIR = REPO_DIR / "scripts" / "reports"

class Report:
    """Collects PASS / FAIL lines, prints them as they happen and saves them at the end"""

    def __init__(self, name="paper_check"):
        self.name = name
        self.lines = []
        self.failures = 0

    def note(self, text):
        print(text)
        self.lines.append(text)

    def check(self, test, name, passed, detail=""):
        self.failures += not passed
        self.note(f"{'PASS' if passed else 'FAIL'}  {test}  {name}" + (f"  ({detail})" if detail else ""))

    def save(self):
        OUTPUT_DIR.mkdir(exist_ok=True)
        path = OUTPUT_DIR / f"{self.name}_{datetime.now():%Y%m%d_%H%M%S}.txt"
        path.write_text("\n".join(self.lines) + "\n", encoding="utf-8")
        print(f"\nSaved to {path}")

def bot_is_running() -> bool:
    """Return whether this repository's bot (src/main.py) is running on this computer; one it can't read is ignored"""
    bot = REPO_DIR / "src" / "main.py"
    for process in psutil.process_iter():
        try:
            scripts = [argument for argument in process.cmdline() if Path(argument).name == bot.name]
            if any((Path(process.cwd()) / script).resolve() == bot for script in scripts):
                return True
        except (psutil.Error, OSError, ValueError):
            continue
    return False

def connect_paper():
    """Load the dev environment (.env.dev + the noctis-dev keyring) and build the paper clients

    Exits unless the bot is off (it trades the same paper account), the dev environment loads (paper, a dev database
    server) and the database is noctis_dev.
    """
    if bot_is_running():
        sys.exit("The bot is running on this computer and trades the same paper account. Stop it first.")
    try:
        load_dev()
    except IdentityError as error:
        sys.exit(f"The dev environment didn't load: {error}")
    try:
        api_key = credentials.require("ALPACA_API_KEY_PAPER")
        secret_key = credentials.require("ALPACA_SECRET_KEY_PAPER")
    except credentials.MissingSecret as error:
        sys.exit(str(error))
    settings, _ = check_app_settings(configured(), environment="dev")
    return (create_alpaca_trading_client(api_key=api_key, secret_key=secret_key, paper=True,
                                         max_calls=settings.trading_max_calls("bot", "paper")),
            create_alpaca_shd_client(api_key=api_key, secret_key=secret_key, max_calls=settings.data_max_calls))

def latest_price(data_client, ticker: str) -> Decimal:
    """Return the ticker's latest trade price from the market data plan's price feed

    Raises:
        PriceUnavailable if Alpaca can't be asked or has no trade for the ticker
    """
    feed = get_market_data_profile(MARKET_DATA_PLAN, MARKET_DATA_PROFILES)["price_feed"]
    trades = get_latest_trades(data_client, [ticker], feed)
    if ticker not in trades:
        raise PriceUnavailable(f"Alpaca has no latest {feed} trade for {ticker}")
    return trades[ticker].price

def seconds_to_close(trading_client):
    """Return the seconds until the close, 0 if the market is closed"""
    clock = trading_client.get_clock()
    return (clock.next_close - clock.timestamp).total_seconds() if clock.is_open else 0

def open_spy_orders(trading_client):
    """Return every open SPY order on the account"""
    return trading_client.get_orders(GetOrdersRequest(status=QueryOrderStatus.OPEN, symbols=[TICKER], nested=False))

def spy_shares(trading_client):
    """Return how many SPY shares the account holds (0 if none)"""
    positions = {p.symbol: p for p in trading_client.get_all_positions()}
    return int(Decimal(positions[TICKER].qty)) if TICKER in positions else 0

def strategy_id(conn):
    """Return the paper_check strategy's id, creating it in mode off the first time"""
    row = conn.execute("SELECT strategy_id FROM strategies WHERE strategy = ?", STRATEGY).fetchone()
    if row is None:
        row = conn.execute("INSERT INTO strategies (strategy, time_frame, default_holding_type, budget, mode) "
                           "OUTPUT INSERTED.strategy_id VALUES (?, 'none', 'day', 0, 'off')", STRATEGY).fetchone()
        conn.commit()
    return row[0]

def manual_order(trading_client, side):
    """Buy or sell 1 SPY at market straight at Alpaca, outside the bot, like a trade made by hand; return its id"""
    order = trading_client.submit_order(MarketOrderRequest(symbol=TICKER, qty=1, side=side,
                                                           time_in_force=TimeInForce.DAY))
    return str(order.id)

def wait_for_fill(broker, client_order_id):
    """Look the order up every 2 seconds until it fills or FILL_WAIT_SECONDS pass; return the last answer"""
    deadline = time.monotonic() + FILL_WAIT_SECONDS
    found = broker.find_order(client_order_id)
    while found is not None and found.status != "filled" and time.monotonic() < deadline:
        time.sleep(2)
        found = broker.find_order(client_order_id)
    return found

def wait_until(condition):
    """Check condition every second until it's true or FILL_WAIT_SECONDS pass"""
    deadline = time.monotonic() + FILL_WAIT_SECONDS
    while not condition() and time.monotonic() < deadline:
        time.sleep(1)

def wait_rows(conn, query, params, seconds=RECORD_WAIT_SECONDS, count=1):
    """Wait until a query returns at least count rows (the process writes them); return the rows"""
    rows = []
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        conn.commit()
        rows = conn.execute(query, params).fetchall()
        if len(rows) >= count:
            break
        time.sleep(1)
    return rows

def wait_for_rows(conn, query, params, count):
    """Wait up to FILL_WAIT_SECONDS until a query returns at least count rows; return the rows"""
    return wait_rows(conn, query, params, FILL_WAIT_SECONDS, count)

def start_listener(broker):
    """Start a FillStream's listener in a background thread in this process; return it once connected"""
    listener = FillStream(broker, credentials.require("ALPACA_API_KEY_PAPER"),
                          credentials.require("ALPACA_SECRET_KEY_PAPER"), process="fill_stream")
    listener.thread = threading.Thread(target=listener.stream.run, daemon=True)
    listener.thread.start()
    wait_until(lambda: listener.stream._running)
    return listener

def cancel_spy_orders(trading_client, broker, report):
    """Cancel every open SPY order (the bracket legs reserve the shares, so a sell needs them gone)"""
    for order in open_spy_orders(trading_client):
        try:
            broker.cancel_order(str(order.id))
        except BrokerError as error:
            report.note(f"      cancel of {order.id} refused: {error}")
    wait_until(lambda: not open_spy_orders(trading_client))

def flatten(trading_client, broker, report):
    """Cancel every open SPY order and close any SPY position; return (shares, open orders) left"""
    cancel_spy_orders(trading_client, broker, report)
    if spy_shares(trading_client):
        trading_client.close_position(TICKER)
        wait_until(lambda: not spy_shares(trading_client))
    return spy_shares(trading_client), len(open_spy_orders(trading_client))

def exit_after_cleanup(trading_client):
    """Cancel every open SPY order, sell any SPY held, print what's left and exit: 1 when anything is, else 0"""
    shares, orders = flatten(trading_client, AlpacaBroker(trading_client), Report())
    left = shares or orders
    print(f"{TICKER} shares {shares}, open orders {orders}" + ("" if left else ": account flat"))
    sys.exit(1 if left else 0)

def exit_with(failures: int, not_tested=()):
    """Exit the way the scheduler reads: 1 when a check failed, NOT_TESTED when none did but a part asked for wasn't
    tested, else 0"""
    sys.exit(1 if failures else NOT_TESTED if not_tested else 0)

class Process:
    """The real fill stream process, started the way systemd will, with noctis_dev's settings"""

    def __init__(self, conn, report, output_path):
        self.conn = conn
        self.report = report
        self.output_path = output_path
        self.process = None

    def start(self, part):
        since = datetime.now(timezone.utc).replace(tzinfo=None)
        with open(self.output_path, "a", encoding="utf-8") as output:
            self.process = subprocess.Popen([sys.executable, str(REPO_DIR / "src" / "fill_stream.py"), "--env", "dev"],
                                            cwd=REPO_DIR, env=os.environ.copy(), stdout=output,
                                            stderr=subprocess.STDOUT)
        started = wait_rows(self.conn, "SELECT 1 FROM bot_events WHERE event_type = 'bot_started' "
                                       "AND details LIKE 'fill_stream started%' AND occurred_at >= ?", since, 30)
        time.sleep(STREAM_CONNECT_SECONDS)
        self.report.check(part, "python src/fill_stream.py started and stayed up", bool(started) and self.alive())

    def alive(self):
        return self.process is not None and self.process.poll() is None

    def kill(self):
        """End the process with no warning, like a crash"""
        if self.alive():
            self.process.kill()
            self.process.wait()
