"""
watch.py
Remember between cycles which positions are being closed and which alerts already went out
"""

#Standard Library
from dataclasses import dataclass, field
from datetime import datetime, timedelta

#Local Imports
from logger import ChangeLog, trades_log

@dataclass
class Closing:
    """One position the bot is closing, and everything remembered about that close

    Why, since when (naive UTC, the stuck-close clock), the signal that asked for it (None for exits), when that
    signal handed it over (naive UTC), whether the close started cancelling its orders (touched: its stop and target
    may be gone) and whether those cancels aren't all final and saved yet, whether its start is saved and with which
    signal, since when (naive UTC) Alpaca has had no record of each of its orders, and the ticker and strategy as the
    alerts say them (set when its start can't be saved).
    """
    exit_reason: str
    since: datetime
    signal_id: int | None = None
    handed_at: datetime | None = None
    touched: bool = False
    cancels_unsaved: bool = False
    start_saved: bool = False
    saved_signal_id: int | None = None
    missing: dict = field(default_factory=dict)
    name: str | None = None

class ExitWatch:
    """What the exits remember between cycles

    After a restart, a close that started cancelling comes back from its saved start (restore). Lost: a signal sell
    handed to the sweep that never touched anything (the strategy signals again, or a day position closes at the end
    of the day), a start that couldn't be saved (alerted when it failed), and which alerts went out.
    """

    def __init__(self):
        self.closing = {}
        """{position_id: Closing}"""
        self.failing_closes = set()
        self.unsaved_starts = ChangeLog(trades_log)
        """The positions whose close started but couldn't be saved as started, so a restart would forget it"""
        self._sent = set()

    @property
    def unsaved_cancels(self) -> set:
        """Return the positions whose cancels started and aren't all final and saved yet

        Returns:
            Their position_ids
        """
        return {position_id for position_id, closing in self.closing.items() if closing.cancels_unsaved}

    def start(self, position_id: int, exit_reason: str, now: datetime, signal_id: int | None = None):
        """Start the clock on a close

        One already running keeps its first reason and time, and takes a newer signal with its handoff time.

        Parameters:
            position_id (int): The position being closed
            exit_reason (str): Why, e.g. "end_of_day" or "signal"
            now (datetime): The time now, naive UTC
            signal_id (int | None): The signal that asked for the sell; None for exits and the sweep's retries
        """
        closing = self.closing.get(position_id)
        if closing is None:
            self.closing[position_id] = Closing(exit_reason, now, signal_id, handed_at=now)
        elif signal_id is not None:
            closing.signal_id, closing.handed_at = signal_id, now

    def restore(self, position_id: int, exit_reason: str, since: datetime, signal_id: int | None):
        """Put back a close whose saved start the watch doesn't know, as one that already touched its orders

        Parameters:
            position_id (int): The position being closed
            exit_reason (str): Why the close started
            since (datetime): When it started, naive UTC
            signal_id (int | None): The signal that asked for it; None for exits
        """
        if position_id not in self.closing:
            self.closing[position_id] = Closing(exit_reason, since, signal_id, handed_at=since, touched=True,
                                                start_saved=True, saved_signal_id=signal_id)

    def mark_saved(self, position_id: int, signal_id: int | None):
        """Record that a running close's start is saved, with the signal saved on it

        Parameters:
            position_id (int): The position being closed
            signal_id (int | None): The signal saved with the start; None for exits
        """
        closing = self.closing[position_id]
        closing.start_saved, closing.saved_signal_id = True, signal_id

    def touch(self, position_id: int):
        """Record that a running close starts cancelling its orders

        From then on it's never dropped as untouched, and buys wait until cancels_saved says every cancel is final and
        saved.

        Parameters:
            position_id (int): The position being closed
        """
        closing = self.closing.get(position_id)
        if closing is not None:
            closing.touched = closing.cancels_unsaved = True

    def cancels_saved(self, position_id: int):
        """Record that every cancel of a running close is final and saved, so it no longer holds buys back

        Parameters:
            position_id (int): The position being closed
        """
        closing = self.closing.get(position_id)
        if closing is not None:
            closing.cancels_unsaved = False

    def signal_id(self, position_id: int) -> int | None:
        """Return the signal a running close was asked for by, or None (an exit, or not being closed)

        Parameters:
            position_id (int): The position

        Returns:
            The signal_id, or None
        """
        closing = self.closing.get(position_id)
        return closing.signal_id if closing else None

    def reason(self, position_id: int) -> str | None:
        """Return the exit reason a running close started with, or None if the position isn't being closed

        Parameters:
            position_id (int): The position

        Returns:
            The exit reason, or None
        """
        closing = self.closing.get(position_id)
        return closing.exit_reason if closing else None

    def forget(self, position_id: int):
        """Stop tracking a position that's closed; a failing close or an unsaved start of it ends without an alert

        Parameters:
            position_id (int): The position
        """
        self.closing.pop(position_id, None)
        self.failing_closes.discard(position_id)
        self.unsaved_starts.forget(position_id)

    def still_missing(self, position_id: int, alpaca_order_ids: list, now: datetime) -> dict:
        """Record which of a running close's orders Alpaca has no record of now; one left out starts over

        Parameters:
            position_id (int): The position being closed
            alpaca_order_ids (list): The orders Alpaca just said it doesn't have
            now (datetime): The time now, naive UTC

        Returns:
            {alpaca_order_id: since when, without a break, Alpaca has had no record of it}
        """
        closing = self.closing[position_id]
        closing.missing = {order_id: closing.missing.get(order_id, now) for order_id in alpaca_order_ids}
        return closing.missing

    def reset_missing(self, position_id: int):
        """Start every missing order of a running close over, for when Alpaca didn't answer

        Parameters:
            position_id (int): The position being closed
        """
        closing = self.closing.get(position_id)
        if closing is not None:
            closing.missing = {}

    def close_failed(self, position_id: int) -> bool:
        """Record that a position's close failed (a bug or a database error); return True when it starts failing

        Parameters:
            position_id (int): The position

        Returns:
            True only on the first failure since it last worked
        """
        if position_id in self.failing_closes:
            return False
        self.failing_closes.add(position_id)
        return True

    def close_worked(self, position_id: int) -> bool:
        """Record that a position's close ran without failing; return True when that ends a failure

        Parameters:
            position_id (int): The position

        Returns:
            True only when the position's close was failing
        """
        if position_id not in self.failing_closes:
            return False
        self.failing_closes.discard(position_id)
        return True

    def first_time(self, key: tuple) -> bool:
        """Return True the first time a key is seen, so each alert goes out once

        Parameters:
            key (tuple): What the alert is about, e.g. ("leftover", 42)

        Returns:
            True if the key is new
        """
        if key in self._sent:
            return False
        self._sent.add(key)
        return True

    def stuck(self, position_id: int, now: datetime, minutes: int) -> bool:
        """Return True once when a close has been running for at least minutes

        Parameters:
            position_id (int): The position
            now (datetime): The time now, naive UTC
            minutes (int): How long a close may run before it counts as stuck

        Returns:
            True only on the first check past the limit
        """
        closing = self.closing.get(position_id)
        if closing is None or now - closing.since < timedelta(minutes=minutes):
            return False
        return self.first_time(("stuck", position_id, closing.since))
