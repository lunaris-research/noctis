"""
messages.py
The end-of-day audit's text: each run's result for the audit channel, the critical pointer, and the numbers for the log
"""

#Standard Library
from collections import Counter
from datetime import date, datetime, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

#Local Imports
from audit.matching import NOT_BLOCKING_KINDS, TICKER_LENGTH, Failure
from data import NEW_YORK
from errors import UNREADABLE_ERRORS
from logger import audit_log
from notifications import and_list, counted, et_day

ASSET_CLASS = "stock"
QUANTITY_UNITS = {"stock": "shares"}
PROBLEMS = {"missing_in_db": "a fill at Alpaca is missing in the database",
            "missing_at_alpaca": "a fill in the database isn't at Alpaca",
            "price_mismatch": "a fill's price doesn't match Alpaca",
            "quantity_mismatch": "a fill's share count doesn't match Alpaca",
            "order_fill_mismatch": "an order's shares don't match its trades",
            "share_mismatch": "shares don't match Alpaca",
            "cash": "the cash doesn't match Alpaca",
            "unreadable_activity": "a record from Alpaca couldn't be read",
            "untracked_symbol": "a fill the bot can't record (an option)",
            "eod_position_open": "still open after the close"}
"""What each failure kind means, as the messages say it"""
MAX_PROBLEMS = 3
"""How many problems one message lists; the log has them all"""
CENTS = Decimal("0.01")

def _amount(text) -> str:
    """Return a price or cash amount with two decimal places, or more when it has them"""
    value = Decimal(str(text))
    return f"{value:.2f}" if value == value.quantize(CENTS) else f"{value.normalize():f}"

def _quantity(text) -> str:
    """Return a quantity without trailing zeros"""
    return f"{Decimal(str(text)).normalize():f}"

def _fill(side_details: dict) -> str:
    """Return one side's fill as "buy 10 @ 5.00\""""
    return f"{side_details['side']} {_quantity(side_details['quantity'])} @ {_amount(side_details['price'])}"

def _opened(text: str, audit_date: date) -> str:
    """Return when a position opened in New York time, with its date when it isn't the audited day"""
    moment = datetime.strptime(text, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).astimezone(ZoneInfo(NEW_YORK))
    return f"{moment:%H:%M} ET" if moment.date() == audit_date else f"{moment:%Y-%m-%d %H:%M} ET"

def _detail(failure: Failure, audit_date: date) -> str:
    """Return the numbers behind one problem"""
    details = failure.details
    if failure.kind == "missing_in_db":
        return f"Alpaca {_fill(details['alpaca'])}, not in the database"
    if failure.kind == "missing_at_alpaca":
        return f"database {_fill(details['database'])}, not at Alpaca"
    if failure.kind == "price_mismatch":
        return f"Alpaca {_amount(details['alpaca']['price'])}, database {_amount(details['database']['price'])}"
    if failure.kind == "quantity_mismatch":
        return (f"Alpaca {_quantity(details['alpaca']['quantity'])}, database "
                f"{_quantity(details['database']['quantity'])}")
    if failure.kind == "order_fill_mismatch":
        return (f"order {details['client_order_id']} filled {_quantity(details['filled_quantity'])}, its trades hold "
                f"{_quantity(details['quantity_in_trades'])}")
    if failure.kind == "share_mismatch":
        return (f"Alpaca {_quantity(details['alpaca'])} {QUANTITY_UNITS[ASSET_CLASS]}, database "
                f"{_quantity(details['database'])}")
    if failure.kind == "cash":
        moved = ", ".join(f"{item['type']} {_amount(item['net_amount'])}" for item in details["activities"]) or "none"
        return (f"Alpaca {_amount(details['alpaca_cash'])}, expected {_amount(details['expected_cash'])} (difference "
                f"{_amount(details['difference'])}); other activities that day: {moved}")
    if failure.kind == "unreadable_activity":
        return details["error"]
    if failure.kind == "untracked_symbol":
        return (f"{details['symbol']} can't be recorded (the symbol is longer than {TICKER_LENGTH} characters, e.g. "
                "an option); check it by hand")
    if failure.kind == "eod_position_open":
        return (f"{details['holding_type']} position {details['position_id']}, {_quantity(details['quantity'])} "
                f"{QUANTITY_UNITS[ASSET_CLASS]}, opened {_opened(details['opened_at'], audit_date)}, still open after "
                "the close")
    raise NotImplementedError(f"No message format for failure kind {failure.kind!r}")

def key_line(key: tuple) -> str:
    """Return a problem key as text

    Parameters:
        key (tuple): (kind, ticker or None, alpaca_fill_id or None, position_id or None)

    Returns:
        e.g. "price_mismatch on AAPL fill exec-1", "eod_position_open on AAPL position 12", "cash"
    """
    kind, ticker, fill_id, position_id = key
    noun = " id" if kind == "unreadable_activity" else " fill"
    return (kind + (f" on {ticker}" if ticker else "") + (f"{noun} {fill_id}" if fill_id else "")
            + (f" position {position_id}" if position_id else ""))

def _problem_line(failure: Failure, audit_date: date) -> str:
    """Return one bullet line: the problem and its numbers; a carried problem has none, and broken ones are flagged"""
    line = "- " + key_line((failure.kind, failure.ticker, failure.fill_id, None))
    if "carried_from" in failure.details:
        return line
    try:
        return f"{line}: {_detail(failure, audit_date)}"
    except UNREADABLE_ERRORS as error:
        audit_log.warning(f"Audit message shows {failure.kind} without its numbers; its details can't be read: "
                          f"{type(error).__name__}: {error}")
        return f"{line} (its numbers couldn't be read)"

def blocked_tickers(failures: list) -> list:
    """Return the tickers whose buys these problems block

    Parameters:
        failures (list): Failures

    Returns:
        The tickers, sorted
    """
    return sorted({failure.ticker for failure in failures if failure.kind not in NOT_BLOCKING_KINDS and failure.ticker})

def problem_list(audit_date: date, failures: list) -> str:
    """Return the log's list of a run's new problems, one per line with both sides' numbers

    Parameters:
        audit_date (date): The audited New York day
        failures (list): The run's new Failures

    Returns:
        The message
    """
    return f"Audit of {audit_date} problems:\n" + "\n".join(_problem_line(failure, audit_date) for failure in failures)

def problem_texts(keys: list) -> list:
    """Return problems in plain words, the same one on the same ticker once with its count, at most MAX_PROBLEMS

    Parameters:
        keys (list): Problem keys: (kind, ticker or None, alpaca_fill_id or None, position_id or None)

    Returns:
        e.g. ["F: a fill at Alpaca is missing in the database (2)", "2 more in the log"]
    """
    texts = []
    counts = Counter((kind, ticker) for kind, ticker, _, _ in keys)
    for (kind, ticker), count in list(counts.items())[:MAX_PROBLEMS]:
        what = PROBLEMS[kind]
        text = f"{ticker}: {what}" if ticker else what[0].upper() + what[1:]
        texts.append(text + (f" ({count})" if count > 1 else ""))
    left_out = sum(list(counts.values())[MAX_PROBLEMS:])
    return texts + ([f"{left_out} more in the log"] if left_out else [])

def pointer(audit_date: date, failures: list) -> str:
    """Return the critical channel's one-line pointer to a run's new problems

    Parameters:
        audit_date (date): The audited New York day
        failures (list): The run's new Failures

    Returns:
        The message
    """
    blocked = blocked_tickers(failures)
    fixed = "it's" if len(failures) == 1 else "they're"
    stopped = f" Buys of {and_list(blocked)} are stopped until {fixed} fixed." if blocked else ""
    return (f"The {et_day(audit_date)} audit found {counted(len(failures), 'problem')}.{stopped} Details are in the "
            "audit channel.")

def result_line(audit_date: date, failures: list, counts: dict, *, shares_checked: bool, cash_checked: bool,
                checked_on: date | None = None) -> str:
    """Return the audit channel's result of a saved run: passed in one line, or failed with its problems listed

    Parameters:
        audit_date (date): The audited New York day
        failures (list): Every Failure the run saved, carried ones included
        counts (dict): The run's audit_log counts (fills_at_alpaca is used)
        shares_checked (bool): The run compared shares and open end-of-day positions
        cash_checked (bool): The run compared cash
        checked_on (date | None): Without the now checks, the later day of the batch they're left to

    Returns:
        The message
    """
    if shares_checked:
        unchecked = "" if cash_checked else "Cash wasn't checked."
    else:
        unchecked = ("Shares, cash and positions " + (f"are checked with the {et_day(checked_on)} audit." if checked_on
                                                      else "weren't checked."))
    if not failures:
        fills = counts["fills_at_alpaca"]
        matched = "no fills" if not fills else "the 1 fill matches" if fills == 1 else f"all {fills} fills match"
        return f"{et_day(audit_date)} passed: {matched}" + (f". {unchecked}" if unchecked else "")
    lines = [f"{et_day(audit_date)} failed: {counted(len(failures), 'problem')}"]
    lines += [f"- {text}" for text in problem_texts([failure.key for failure in failures])]
    blocked = blocked_tickers(failures)
    if blocked:
        lines.append(f"Buys of {and_list(blocked)} are stopped until this is fixed.")
    return "\n".join(lines + ([unchecked] if unchecked else []))

def not_run_line(audit_date: date, why: str) -> str:
    """Return the message for a run that got nothing to check from Alpaca

    Parameters:
        audit_date (date): The audited New York day
        why (str): "Alpaca didn't answer" or "Alpaca's answer couldn't be read"

    Returns:
        The message
    """
    return f"The {et_day(audit_date)} audit couldn't run: {why}. The bot tries again on its own."
