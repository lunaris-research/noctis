"""
test_watchlist_screener.py
Unit tests for watchlist.screen and relative volume
"""

#Standard Library
from datetime import date, datetime, timedelta
import json
import logging
import threading
import time

#Third Party Libraries
import pandas as pd
import pytest
import requests

#Local Imports
from watchlist import Candidate, ScreenerUnavailable, screen
from watchlist import screener as screener_module

FILTERS = {"price_min": 2, "price_max": 20, "change_min": 10, "relative_volume_min": 5,
           "float_min": 1_000_000, "float_max": 10_000_000}

def gainer(symbol, price=5.0, change=20.0):
    """One entry of FMP's biggest-gainers answer"""
    return {"symbol": symbol, "price": price, "changesPercentage": change}

class FakeClock:
    """A steady clock that moves only when told; sleeping moves it too"""

    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds

class RealClock:
    """The steady clock itself, with real sleeps, for tests that need real waiting"""

    def __call__(self):
        return time.monotonic()

    def sleep(self, seconds):
        time.sleep(seconds)

class Lookups:
    """Stands in for FMP and yfinance by symbol, relative volume for all at once; each lookup moves the clock on"""

    def __init__(self, gainers, volumes=None, floats=None, clock=None, seconds=(0, 0, 0), volumes_error=None):
        self.answer = gainers
        self.volumes = volumes or {}
        self.volumes_error = volumes_error
        self.volume_calls = []
        self.floats = floats or {}
        self.clock = clock or FakeClock()
        self.gainers_seconds, self.volume_seconds, self.float_seconds = seconds
        self.asked = []
        self.floats_asked = []
        self.limits = []

    def gainers(self, max_seconds):
        self.limits.append(max_seconds)
        self.clock.sleep(self.gainers_seconds)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer

    def relative_volume(self, symbols):
        self.volume_calls.append(list(symbols))
        self.asked.extend(symbols)
        self.clock.sleep(self.volume_seconds)
        if self.volumes_error:
            raise self.volumes_error
        return {symbol: self.volumes.get(symbol, 10.0) for symbol in symbols}

    def float_shares(self, symbol):
        self.floats_asked.append(symbol)
        self.clock.sleep(self.float_seconds)
        return self._read(self.floats, symbol, 5_000_000)

    @staticmethod
    def _read(values, symbol, default):
        value = values.get(symbol, default)
        if isinstance(value, Exception):
            raise value
        return value

def run(lookups, max_seconds=30, float_workers=1):
    """Screen with the fake lookups and their clock, one float lookup at a time unless told"""
    return screen(FILTERS, max_seconds, float_workers, gainers=lookups.gainers,
                  relative_volume=lookups.relative_volume, float_shares=lookups.float_shares, clock=lookups.clock)

def test_hits_pass_every_filter_in_fmps_order():
    """Keep the gainers inside every filter, in the order FMP gave them"""
    lookups = Lookups([gainer("BBB"), gainer("CHEAP", price=1), gainer("SLOW", change=5), gainer("AAA"),
                       gainer("QUIET"), gainer("HUGE")],
                      volumes={"QUIET": 2.0}, floats={"HUGE": 50_000_000})

    assert run(lookups).hits == ("BBB", "AAA")

def test_each_candidate_keeps_its_values_and_the_filter_that_removed_it():
    """Keep every readable gainer in FMP's order with the values known when it was judged and the filter that removed it"""
    lookups = Lookups([gainer("HIT"), gainer("CHEAP", price=1, change=5), gainer("SLOW", change=5), gainer("QUIET"),
                       gainer("NEW"), gainer("HUGE"), gainer("NOFLOAT"), gainer("DOWN"), gainer("BUG")],
                      volumes={"QUIET": 2.0, "NEW": None, "DOWN": ConnectionError("down"), "BUG": RuntimeError("bug")},
                      floats={"HUGE": 50_000_000, "NOFLOAT": None})

    assert run(lookups).candidates == (
        Candidate("HIT", 5.0, 20.0, 10.0, 5_000_000, None),
        Candidate("CHEAP", 1, 5, None, None, "price"),
        Candidate("SLOW", 5.0, 5, None, None, "change"),
        Candidate("QUIET", 5.0, 20.0, 2.0, None, "relative_volume"),
        Candidate("NEW", 5.0, 20.0, None, None, "no_ratio"),
        Candidate("HUGE", 5.0, 20.0, 10.0, 50_000_000, "float"),
        Candidate("NOFLOAT", 5.0, 20.0, 10.0, None, "float"),
        Candidate("DOWN", 5.0, 20.0, None, None, "lookup_failed"),
        Candidate("BUG", 5.0, 20.0, None, None, "lookup_failed"),
    )

@pytest.mark.parametrize("shares", [float("nan"), float("inf")])
def test_a_float_that_isnt_finite_is_kept_as_none(shares):
    """Reject a candidate whose float isn't finite on the float filter and keep no float, so its row saves"""
    lookups = Lookups([gainer("AAA"), gainer("BBB")], floats={"AAA": shares})

    assert run(lookups).candidates[0] == Candidate("AAA", 5.0, 20.0, 10.0, None, "float")

@pytest.mark.parametrize("shares", ["5000000", True])
def test_a_float_of_the_wrong_type_is_a_failed_lookup(shares):
    """Count a float that isn't a number as a failed yfinance read, so a format change isn't mistaken for a quiet day"""
    lookups = Lookups([gainer("AAA"), gainer("BBB")], floats={"AAA": shares})

    screened = run(lookups)

    assert (screened.candidates[0], screened.skipped) == (Candidate("AAA", 5.0, 20.0, 10.0, None, "lookup_failed"),
                                                          {"yfinance": 1})

def test_a_failed_float_lookup_keeps_the_relative_volume_read_before_it():
    """Keep the relative volume already read when the float lookup then fails"""
    lookups = Lookups([gainer("AAA"), gainer("BBB")], floats={"AAA": ConnectionError("down")})

    assert run(lookups).candidates[0] == Candidate("AAA", 5.0, 20.0, 10.0, None, "lookup_failed")

def test_a_repeat_that_passes_replaces_one_that_failed():
    """Screen a symbol FMP lists twice when either entry passes price and change, judged on the passing entry"""
    lookups = Lookups([gainer("AAA", price=1), gainer("AAA"), gainer("BBB", change=5), gainer("BBB", price=1)])

    screened = run(lookups)

    assert (screened.hits, screened.candidates) == (("AAA",), (Candidate("AAA", 5.0, 20.0, 10.0, 5_000_000, None),
                                                               Candidate("BBB", 5.0, 5, None, None, "change")))

def test_candidates_left_at_the_time_limit_are_out_of_time():
    """Mark candidates whose float lookup the time limit left unstarted out_of_time, keeping their relative volume"""
    lookups = Lookups([gainer("AAA"), gainer("BBB"), gainer("CCC")], seconds=(0, 0, 20))

    assert run(lookups, max_seconds=30).candidates == (
        Candidate("AAA", 5.0, 20.0, 10.0, 5_000_000, None),
        Candidate("BBB", 5.0, 20.0, 10.0, 5_000_000, None),
        Candidate("CCC", 5.0, 20.0, 10.0, None, "out_of_time"),
    )

def test_fmp_outage_raises():
    """Raise ScreenerUnavailable when FMP doesn't answer, so the run is retried instead of looking like a quiet day"""
    lookups = Lookups(ScreenerUnavailable("FMP didn't answer"))

    with pytest.raises(ScreenerUnavailable, match="FMP didn't answer"):
        run(lookups)

def test_no_gainers_is_an_empty_screen():
    """Return no hits, without raising, when FMP answers with an empty list"""
    assert run(Lookups([])).hits == ()

def test_bad_entry_is_skipped_and_the_rest_go_on():
    """Skip and count an entry with a bad price or symbol, or a symbol too long for the ticker column"""
    lookups = Lookups([gainer("AAA", price="n/a"), {"price": 5}, gainer("TOOLONGSYMBOL"), "junk",
                       gainer("NAN", price=float("nan")), gainer("BOOL", change=True), gainer(""), gainer(5),
                       gainer("BBB")])

    screened = run(lookups)

    assert (screened.hits, screened.skipped) == (("BBB",), {"unreadable": 8})

def test_yfinance_error_skips_that_candidate_only():
    """Skip and count a candidate whose yfinance read raised, and keep screening the others"""
    lookups = Lookups([gainer("AAA"), gainer("BBB"), gainer("CCC")],
                      volumes={"AAA": ConnectionError("down")}, floats={"BBB": ValueError("bad")})

    screened = run(lookups)

    assert (screened.hits, screened.skipped) == (("CCC",), {"yfinance": 2})

def test_yfinance_failing_for_every_candidate_raises():
    """Raise ScreenerUnavailable when every candidate's yfinance read failed: an outage, not a quiet day"""
    lookups = Lookups([gainer("AAA"), gainer("BBB")],
                      volumes={"AAA": ConnectionError("down"), "BBB": ConnectionError("down")})

    with pytest.raises(ScreenerUnavailable, match="yfinance"):
        run(lookups)

def test_every_entry_unreadable_raises():
    """Raise ScreenerUnavailable when FMP answered but no entry could be read: its format changed, not a quiet day"""
    lookups = Lookups([gainer("AAA", price="n/a"), "junk"])

    with pytest.raises(ScreenerUnavailable, match="unreadable"):
        run(lookups)

def test_a_lone_failed_candidate_is_skipped_not_an_outage():
    """Skip a single candidate whose yfinance read failed (a new listing), without calling it an outage"""
    lookups = Lookups([gainer("NEW")], volumes={"NEW": ConnectionError("down")})

    screened = run(lookups)

    assert (screened.hits, screened.skipped) == ((), {"yfinance": 1})

def test_an_empty_yfinance_answer_counts_as_yfinance():
    """Count a candidate yfinance answered empty for under yfinance, not as a bug"""
    lookups = Lookups([gainer("AAA"), gainer("BBB")], volumes={"AAA": screener_module.YFinanceEmpty("no history")})

    screened = run(lookups)

    assert (screened.hits, screened.skipped) == (("BBB",), {"yfinance": 1})

def test_screen_counts_the_candidates_it_checked():
    """Count every candidate whose lookups ran, failed ones included, but not the ones filtered on price"""
    lookups = Lookups([gainer("AAA"), gainer("BBB"), gainer("CHEAP", price=1)], volumes={"AAA": ConnectionError("x")})

    assert run(lookups).checked == 2

def test_an_unexpected_error_is_skipped_under_its_own_cause():
    """Skip a candidate whose read raised an error no lookup should raise (a bug), counted apart from yfinance"""
    lookups = Lookups([gainer("AAA"), gainer("BBB")], volumes={"AAA": RuntimeError("bug")})

    screened = run(lookups)

    assert (screened.hits, screened.skipped) == (("BBB",), {"error": 1})

def test_a_gainer_listed_twice_is_checked_once():
    """Check and keep a symbol FMP lists twice only once"""
    lookups = Lookups([gainer("AAA"), gainer("AAA")])

    screened = run(lookups)

    assert (screened.hits, lookups.asked) == (("AAA",), ["AAA"])

@pytest.mark.parametrize("entry, volume, shares, kept", [
    (gainer("AAA", price=2), 10.0, 5_000_000, True),
    (gainer("AAA", price=20), 10.0, 5_000_000, True),
    (gainer("AAA", change=10), 10.0, 5_000_000, False),
    (gainer("AAA"), 5.0, 5_000_000, False),
    (gainer("AAA"), 10.0, 1_000_000, True),
    (gainer("AAA"), 10.0, 10_000_000, True),
])
def test_filters_at_their_edges(entry, volume, shares, kept):
    """Keep a price or float equal to its bounds; reject a change or relative volume equal to its minimum"""
    lookups = Lookups([entry], volumes={"AAA": volume}, floats={"AAA": shares})

    assert (run(lookups).hits == ("AAA",)) is kept

def test_no_ratio_is_counted_apart_from_failures():
    """Count a candidate whose relative volume can't be worked out as no_ratio, checked but not failed"""
    lookups = Lookups([gainer("NEW"), gainer("HIT"), gainer("QUIET")], volumes={"NEW": None, "QUIET": 2.0})

    screened = run(lookups)

    assert (screened.hits, screened.skipped, screened.failed, screened.checked) == (("HIT",), {"no_ratio": 1}, 0, 3)

def test_no_ratio_names_the_ticker_in_the_log(caplog):
    """Log each candidate with no relative volume by name, so a stale-data day can be traced"""
    with caplog.at_level(logging.INFO, logger="health"):
        run(Lookups([gainer("NEW"), gainer("HIT")], volumes={"NEW": None}))

    assert any("NEW" in record.getMessage() and "no relative volume" in record.getMessage()
               for record in caplog.records)

def test_missing_float_is_filtered_not_failed():
    """Leave out a candidate yfinance has no float for, without counting it as a failure"""
    lookups = Lookups([gainer("NOFLOAT")], floats={"NOFLOAT": None})

    screened = run(lookups)

    assert (screened.hits, screened.skipped) == ((), {})

def test_failures_among_the_comparable_candidates_raise_even_with_no_ratio():
    """Raise ScreenerUnavailable when every candidate that had a ratio to compare failed, whatever no_ratio adds"""
    lookups = Lookups([gainer("NEW1"), gainer("NEW2"), gainer("AAA"), gainer("BBB")],
                      volumes={"NEW1": None, "NEW2": None, "AAA": ConnectionError("down"),
                               "BBB": ConnectionError("down")})

    with pytest.raises(ScreenerUnavailable, match="yfinance"):
        run(lookups)

def test_open_run_with_no_ratio_for_anyone_is_a_quiet_screen_not_an_outage():
    """Return a screen with no hits, not ScreenerUnavailable, when no candidate has a ratio yet (the 09:30 run)"""
    lookups = Lookups([gainer("AAA"), gainer("BBB"), gainer("CCC")], volumes=dict.fromkeys(("AAA", "BBB", "CCC")))

    screened = run(lookups)

    assert (screened.hits, screened.skipped, lookups.floats_asked) == ((), {"no_ratio": 3}, [])

def test_screen_stops_at_its_time_limit():
    """Start no float lookup once max_seconds have passed; the candidates left are skipped and counted"""
    lookups = Lookups([gainer("AAA"), gainer("BBB"), gainer("CCC")], seconds=(0, 16, 16))

    screened = run(lookups, max_seconds=30)

    assert (screened.hits, screened.skipped, lookups.floats_asked) == (("AAA",), {"out_of_time": 2}, ["AAA"])

def test_no_float_lookup_starts_when_the_relative_volume_lookup_used_up_the_time():
    """Skip every float lookup (they have no timeout of their own) once the relative volume lookup used up the time"""
    lookups = Lookups([gainer("QUIET"), gainer("AAA"), gainer("BBB")], volumes={"QUIET": 2.0}, seconds=(0, 31, 0))

    screened = run(lookups, max_seconds=30)

    assert (screened.hits, screened.skipped, screened.checked, lookups.floats_asked) == (
        (), {"out_of_time": 2}, 1, [])

def test_relative_volume_is_looked_up_once_for_every_candidate_in_fmps_order():
    """Ask for every candidate's relative volume in one lookup, leaving out those filtered on price or change"""
    lookups = Lookups([gainer("BBB"), gainer("CHEAP", price=1), gainer("AAA")])

    run(lookups)

    assert lookups.volume_calls == [["BBB", "AAA"]]

def test_a_failed_relative_volume_lookup_fails_every_candidate():
    """Count every candidate as a failed yfinance read when the one relative volume lookup raised: an outage"""
    lookups = Lookups([gainer("AAA"), gainer("BBB")], volumes_error=ConnectionError("down"))

    with pytest.raises(ScreenerUnavailable, match="every one of 2 candidates failed"):
        run(lookups)

def test_a_failed_relative_volume_lookup_with_one_candidate_skips_it():
    """Skip a lone candidate when the relative volume lookup raised, without calling it an outage"""
    lookups = Lookups([gainer("AAA")], volumes_error=ConnectionError("down"))

    screened = run(lookups)

    assert (screened.hits, screened.skipped, screened.candidates[0].rejected_by) == (
        (), {"yfinance": 1}, "lookup_failed")

def test_a_candidate_left_out_of_the_relative_volume_answer_is_a_failed_read():
    """Count a candidate the relative volume lookup gave nothing back for as a failed yfinance read, not out of time"""
    lookups = Lookups([gainer("AAA"), gainer("BBB")])
    lookups.relative_volume = lambda symbols: {"BBB": 10.0}

    screened = run(lookups)

    assert (screened.hits, screened.skipped, screened.candidates[0].rejected_by) == (
        ("BBB",), {"yfinance": 1}, "lookup_failed")

def test_a_rate_limited_lookup_is_a_failed_yfinance_read():
    """Count a candidate whose lookup Yahoo refused for too many requests as a failed yfinance read"""
    lookups = Lookups([gainer("AAA"), gainer("BBB")], floats={"AAA": screener_module.yf.exceptions.YFRateLimitError()})

    screened = run(lookups)

    assert (screened.hits, screened.skipped) == (("BBB",), {"yfinance": 1})

def test_float_lookups_run_side_by_side_up_to_the_workers():
    """Run as many float lookups at once as float_workers allows"""
    both_running = threading.Barrier(2, timeout=5)
    lookups = Lookups([gainer("AAA"), gainer("BBB")])

    def float_shares(symbol):
        both_running.wait()
        return 5_000_000

    lookups.float_shares = float_shares
    screened = run(lookups, float_workers=2)

    assert screened.hits == ("AAA", "BBB")

def test_a_float_lookup_still_running_at_the_time_limit_is_out_of_time():
    """Stop waiting for a float lookup still running when the time limit passes and mark its candidate out_of_time"""
    release = threading.Event()
    lookups = Lookups([gainer("SLOW"), gainer("FAST"), gainer("NEXT")], clock=RealClock())

    def float_shares(symbol):
        if symbol == "SLOW":
            release.wait(5)
        return 5_000_000

    lookups.float_shares = float_shares
    try:
        screened = run(lookups, max_seconds=1, float_workers=2)
    finally:
        release.set()

    assert (screened.hits, screened.skipped, [candidate.rejected_by for candidate in screened.candidates]) == (
        ("FAST", "NEXT"), {"out_of_time": 1}, ["out_of_time", None, None])

def test_float_lookups_never_run_more_at_once_than_the_workers():
    """Run at most float_workers float lookups at the same time, however many candidates wait"""
    lock, running, peak = threading.Lock(), [0], [0]
    lookups = Lookups([gainer(symbol) for symbol in ("AAA", "BBB", "CCC", "DDD", "EEE")])

    def float_shares(symbol):
        with lock:
            running[0] += 1
            peak[0] = max(peak[0], running[0])
        time.sleep(0.05)
        with lock:
            running[0] -= 1
        return 5_000_000

    lookups.float_shares = float_shares
    screened = run(lookups, float_workers=2)

    assert (peak[0], len(screened.hits)) == (2, 5)

def test_hits_keep_fmps_order_when_float_lookups_finish_out_of_order():
    """Keep the hits and candidates in FMP's order even when a later float lookup finishes first"""
    second_done = threading.Event()
    lookups = Lookups([gainer("AAA"), gainer("BBB")])

    def float_shares(symbol):
        if symbol == "AAA":
            second_done.wait(5)
        else:
            second_done.set()
        return 5_000_000

    lookups.float_shares = float_shares
    screened = run(lookups, float_workers=2)

    assert (screened.hits, [candidate.symbol for candidate in screened.candidates]) == (("AAA", "BBB"),
                                                                                          ["AAA", "BBB"])

def test_every_float_lookup_running_past_the_limit_with_nothing_checked_raises():
    """Raise ScreenerUnavailable when every candidate waited on a float lookup that outlasted the time limit"""
    release = threading.Event()
    lookups = Lookups([gainer("AAA"), gainer("BBB")], clock=RealClock())
    lookups.float_shares = lambda symbol: release.wait(5) and 5_000_000

    try:
        with pytest.raises(ScreenerUnavailable, match="time limit"):
            run(lookups, max_seconds=0.5, float_workers=2)
    finally:
        release.set()

def test_an_unexpected_error_in_a_float_lookup_is_skipped_with_its_traceback(caplog):
    """Skip a candidate whose float lookup raised a bug under error, log its traceback, and keep the others"""
    lookups = Lookups([gainer("AAA"), gainer("BUG"), gainer("BBB")], floats={"BUG": RuntimeError("bug")})

    screened = run(lookups, float_workers=2)

    errors = [record for record in caplog.records if record.levelname == "ERROR"]
    assert (screened.hits, screened.skipped, screened.candidates[1].rejected_by) == (
        ("AAA", "BBB"), {"error": 1}, "lookup_failed")
    assert len(errors) == 1 and errors[0].exc_info[0] is RuntimeError

def test_a_failed_relative_volume_lookup_is_logged_once(caplog):
    """Log a relative volume lookup that raised once for the run, not once per candidate"""
    lookups = Lookups([gainer("AAA"), gainer("BBB"), gainer("CCC")], volumes_error=RuntimeError("bug"))

    with pytest.raises(ScreenerUnavailable):
        run(lookups)

    assert [record.levelname for record in caplog.records if "Screener skipped" in record.getMessage()] == ["ERROR"]

def test_screen_out_of_time_before_checking_any_candidate_raises():
    """Raise ScreenerUnavailable when FMP's answer used up the time limit: a run that checked nothing isn't done"""
    lookups = Lookups([gainer("AAA"), gainer("BBB")], seconds=(31, 0, 0))

    with pytest.raises(ScreenerUnavailable, match="time limit"):
        run(lookups, max_seconds=30)

def test_screen_gives_fmp_its_time_limit():
    """Pass the screen's time limit to the FMP lookup, so its retries stop inside it"""
    lookups = Lookups([])

    run(lookups, max_seconds=30)

    assert lookups.limits == [30]

class TimedOutGet:
    """Stands in for requests.get: keeps each call's timeout and times out, moving a fake clock on by it"""

    def __init__(self, clock):
        self.clock = clock
        self.timeouts = []

    def __call__(self, url, params=None, headers=None, timeout=None, stream=False):
        self.timeouts.append(timeout)
        self.clock.now += timeout
        raise requests.exceptions.Timeout("slow")

class FmpAnswer:
    """Stands in for one streamed FMP response; each piece read moves the clock on by read_seconds and is counted"""

    def __init__(self, status=200, body=None, raw=None, chunks=None, clock=None, read_seconds=0, error=None,
                 blocker=None):
        self.status_code = status
        self.chunks = chunks if chunks is not None else [raw if raw is not None else json.dumps(body).encode()]
        self.clock, self.read_seconds, self.error, self.blocker = clock, read_seconds, error, blocker
        self.chunks_read, self.closed = 0, False

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        self.closed = True

    def iter_content(self, chunk_size=1):
        if self.blocker:
            self.blocker.wait()
        for chunk in self.chunks:
            for at in range(0, len(chunk), chunk_size):
                if self.clock:
                    self.clock.now += self.read_seconds
                self.chunks_read += 1
                yield chunk[at:at + chunk_size]
        if self.error:
            raise self.error

class QueuedGet:
    """Stands in for requests.get: gives the queued answers in order, counts the calls and keeps whether each streamed"""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls = 0
        self.streamed = []
        self.headers = []

    def __call__(self, url, params=None, headers=None, timeout=None, stream=False):
        self.calls += 1
        self.streamed.append(stream)
        self.headers.append(headers)
        return self.answers.pop(0)

def fmp(monkeypatch, use_secrets, get, clock):
    """Point the screener's FMP calls at get, with a fake key and a sleep that moves clock"""
    use_secrets({"FMP_API_KEY": "fake-fmp-key"})
    monkeypatch.setattr(screener_module.requests, "get", get)
    monkeypatch.setattr(screener_module.time, "sleep", clock.sleep)

def test_fmp_refusing_the_key_isnt_retried(monkeypatch, use_secrets):
    """Give up after one try when FMP answers 401: retrying won't fix a bad key"""
    get, clock = QueuedGet(FmpAnswer(401)), FakeClock()
    fmp(monkeypatch, use_secrets, get, clock)

    with pytest.raises(ScreenerUnavailable, match="biggest-gainers"):
        screener_module.get_gainers(30, clock=clock)

    assert get.calls == 1

def test_fmp_rate_limit_is_retried_until_it_answers(monkeypatch, use_secrets):
    """Try again after a 429 and return the gainers FMP then gives"""
    get, clock = QueuedGet(FmpAnswer(429), FmpAnswer(200, [gainer("AAA")])), FakeClock()
    fmp(monkeypatch, use_secrets, get, clock)

    gainers = screener_module.get_gainers(30, clock=clock)

    assert (gainers, get.calls) == ([gainer("AAA")], 2)

def test_fmp_answer_that_isnt_json_isnt_retried(monkeypatch, use_secrets):
    """Give up after one try when FMP's answer isn't JSON"""
    get, clock = QueuedGet(FmpAnswer(200, raw=b"not json")), FakeClock()
    fmp(monkeypatch, use_secrets, get, clock)

    with pytest.raises(ScreenerUnavailable, match="biggest-gainers"):
        screener_module.get_gainers(30, clock=clock)

    assert get.calls == 1

def test_fmp_retries_stop_at_the_time_limit(monkeypatch, use_secrets):
    """Shorten FMP's last try to the time left and never wait past the limit: 10 s, wait 2, 10 s, wait 4, 4 s"""
    use_secrets({"FMP_API_KEY": "fake-fmp-key"})
    clock = FakeClock()
    get = TimedOutGet(clock)
    monkeypatch.setattr(screener_module.requests, "get", get)
    monkeypatch.setattr(screener_module.time, "sleep", clock.sleep)

    with pytest.raises(ScreenerUnavailable, match="biggest-gainers"):
        screener_module.get_gainers(30, clock=clock)

    assert (get.timeouts, clock.now) == ([10, 10, 4], 30)

def test_fmp_isnt_retried_when_the_wait_would_pass_the_limit(monkeypatch, use_secrets):
    """Stop after a try when the backoff wait wouldn't leave any time for another"""
    use_secrets({"FMP_API_KEY": "fake-fmp-key"})
    clock = FakeClock()
    get = TimedOutGet(clock)
    monkeypatch.setattr(screener_module.requests, "get", get)
    monkeypatch.setattr(screener_module.time, "sleep", clock.sleep)

    with pytest.raises(ScreenerUnavailable, match="biggest-gainers"):
        screener_module.get_gainers(11, clock=clock)

    assert get.timeouts == [10]

def test_fmp_answer_still_arriving_at_the_time_limit_is_dropped(monkeypatch, use_secrets):
    """Stop reading an answer sent a little at a time once the time limit passes, close it and don't retry"""
    clock = FakeClock()
    answer = FmpAnswer(chunks=[b"["] * 100, clock=clock, read_seconds=9)
    get = QueuedGet(answer)
    fmp(monkeypatch, use_secrets, get, clock)

    with pytest.raises(ScreenerUnavailable, match="biggest-gainers"):
        screener_module.get_gainers(30, clock=clock)

    assert (answer.chunks_read, answer.closed, get.calls, get.streamed) == (4, True, 1, [True])

def test_fmp_answer_over_the_size_limit_is_dropped(monkeypatch, use_secrets):
    """Stop reading an answer once it passes FMP_MAX_BYTES, close it and don't retry"""
    monkeypatch.setattr(screener_module, "FMP_MAX_BYTES", 10)
    answer = FmpAnswer(chunks=[b"[1,2,"] * 100)
    get, clock = QueuedGet(answer), FakeClock()
    fmp(monkeypatch, use_secrets, get, clock)

    with pytest.raises(ScreenerUnavailable, match="biggest-gainers"):
        screener_module.get_gainers(30, clock=clock)

    assert (answer.chunks_read, answer.closed, get.calls) == (11, True, 1)

def test_fmp_answer_in_several_reads_is_joined(monkeypatch, use_secrets):
    """Join an answer that arrives in several reads within the limits"""
    get, clock = QueuedGet(FmpAnswer(chunks=[b'[{"symbol": "AA', b'A"}]'])), FakeClock()
    fmp(monkeypatch, use_secrets, get, clock)

    assert screener_module.get_gainers(30, clock=clock) == [{"symbol": "AAA"}]

def test_fmp_error_text_is_logged_on_one_line(monkeypatch, use_secrets, caplog):
    """Log FMP's error text with its line breaks escaped, so it can't add a line of its own to the log"""
    get, clock = QueuedGet(FmpAnswer(400, raw=b"bad request\n2026-01-02 INFO trades fake line")), FakeClock()
    fmp(monkeypatch, use_secrets, get, clock)

    with caplog.at_level(logging.ERROR), pytest.raises(ScreenerUnavailable):
        screener_module.get_gainers(30, clock=clock)

    message = next(record.getMessage() for record in caplog.records if "status 400" in record.getMessage())
    assert "\n" not in message and "bad request\\n2026-01-02" in message

def test_gainers_past_the_cap_are_skipped_and_counted(monkeypatch):
    """Judge only FMP's first SCREENER_MAX_GAINERS entries and count the rest as too_many, so the run's record shows it"""
    monkeypatch.setattr(screener_module, "SCREENER_MAX_GAINERS", 2)
    lookups = Lookups([gainer(symbol) for symbol in ("AAA", "BBB", "CCC", "DDD", "EEE")])

    screened = run(lookups)

    assert (screened.hits, screened.skipped) == (("AAA", "BBB"), {"too_many": 3})

def test_gainers_at_the_cap_skip_nothing(monkeypatch):
    """Skip nothing when FMP gives exactly SCREENER_MAX_GAINERS entries"""
    monkeypatch.setattr(screener_module, "SCREENER_MAX_GAINERS", 2)

    assert run(Lookups([gainer("AAA"), gainer("BBB")])).skipped == {}

def test_fmp_answer_that_blocks_mid_read_is_dropped_at_the_time_limit(monkeypatch, use_secrets):
    """Give up at the time limit while a read is still waiting for data: a slow sender can't hold the tick"""
    blocker = threading.Event()
    get = QueuedGet(FmpAnswer(blocker=blocker))
    fmp(monkeypatch, use_secrets, get, RealClock())
    threading.Timer(3, blocker.set).start()
    try:
        started = time.monotonic()
        with pytest.raises(ScreenerUnavailable, match="biggest-gainers"):
            screener_module.get_gainers(0.3)
        assert time.monotonic() - started < 2
    finally:
        blocker.set()

def test_fmp_answer_cut_off_mid_read_is_retried(monkeypatch, use_secrets):
    """Try again when the connection breaks while the answer is read, and return the next answer's gainers"""
    broken = FmpAnswer(raw=b"[{", error=requests.exceptions.ChunkedEncodingError("cut"))
    get, clock = QueuedGet(broken, FmpAnswer(200, [gainer("AAA")])), FakeClock()
    fmp(monkeypatch, use_secrets, get, clock)

    assert (screener_module.get_gainers(30, clock=clock), get.calls, broken.closed) == ([gainer("AAA")], 2, True)

def test_fmp_server_error_is_retried_until_it_answers(monkeypatch, use_secrets):
    """Try again after a 503 and return the gainers FMP then gives"""
    get, clock = QueuedGet(FmpAnswer(503), FmpAnswer(200, [gainer("AAA")])), FakeClock()
    fmp(monkeypatch, use_secrets, get, clock)

    assert (screener_module.get_gainers(30, clock=clock), get.calls) == ([gainer("AAA")], 2)

def test_fmp_error_text_is_cut_to_its_start(monkeypatch, use_secrets, caplog):
    """Log only the first ERROR_TEXT_BYTES of FMP's error text"""
    get, clock = QueuedGet(FmpAnswer(400, raw=b"x" * 1000)), FakeClock()
    fmp(monkeypatch, use_secrets, get, clock)

    with caplog.at_level(logging.ERROR), pytest.raises(ScreenerUnavailable):
        screener_module.get_gainers(30, clock=clock)

    message = next(record.getMessage() for record in caplog.records if "status 400" in record.getMessage())
    assert "x" * 300 in message and "x" * 301 not in message

def test_fmp_error_with_no_text_isnt_retried(monkeypatch, use_secrets):
    """Give up after one try on a 401 with an empty body"""
    get, clock = QueuedGet(FmpAnswer(401, chunks=[])), FakeClock()
    fmp(monkeypatch, use_secrets, get, clock)

    with pytest.raises(ScreenerUnavailable, match="biggest-gainers"):
        screener_module.get_gainers(30, clock=clock)

    assert get.calls == 1

def test_fmp_error_whose_text_cant_be_read_isnt_retried(monkeypatch, use_secrets, caplog):
    """Log the status and give up after one try when a 401's text breaks off: it's still a refused key"""
    broken = FmpAnswer(401, raw=b"", error=requests.exceptions.ChunkedEncodingError("cut"))
    get, clock = QueuedGet(broken), FakeClock()
    fmp(monkeypatch, use_secrets, get, clock)

    with caplog.at_level(logging.ERROR), pytest.raises(ScreenerUnavailable):
        screener_module.get_gainers(30, clock=clock)

    assert get.calls == 1
    assert any("status 401" in record.getMessage() for record in caplog.records)

def test_fmp_answer_at_the_size_limit_is_read(monkeypatch, use_secrets):
    """Read an answer of exactly FMP_MAX_BYTES"""
    monkeypatch.setattr(screener_module, "FMP_MAX_BYTES", 4)
    get, clock = QueuedGet(FmpAnswer(raw=b"[12]")), FakeClock()
    fmp(monkeypatch, use_secrets, get, clock)

    assert screener_module.get_gainers(30, clock=clock) == [12]

def test_fmp_answer_nested_too_deep_is_unreadable(monkeypatch, use_secrets):
    """Give up after one try on JSON nested too deep to parse, the same as JSON that can't be read"""
    get, clock = QueuedGet(FmpAnswer(raw=b"[" * 200_000)), FakeClock()
    fmp(monkeypatch, use_secrets, get, clock)

    with pytest.raises(ScreenerUnavailable, match="biggest-gainers"):
        screener_module.get_gainers(30, clock=clock)

    assert get.calls == 1

def test_fmp_answer_with_no_body_logs_its_status(monkeypatch, use_secrets, caplog):
    """Name the status when an answer below 400 has nothing to read, so a 204 isn't taken for bad JSON alone"""
    get, clock = QueuedGet(FmpAnswer(204, raw=b"")), FakeClock()
    fmp(monkeypatch, use_secrets, get, clock)

    with caplog.at_level(logging.ERROR), pytest.raises(ScreenerUnavailable):
        screener_module.get_gainers(30, clock=clock)

    assert any("status 204" in record.getMessage() for record in caplog.records)

def test_fmp_is_asked_for_an_uncompressed_answer(monkeypatch, use_secrets):
    """Ask FMP not to compress its answer, so FMP_MAX_BYTES limits the bytes held, not just the bytes sent"""
    get, clock = QueuedGet(FmpAnswer(200, [])), FakeClock()
    fmp(monkeypatch, use_secrets, get, clock)

    screener_module.get_gainers(30, clock=clock)

    assert get.headers[0]["Accept-Encoding"] == "identity"

def test_fmp_failure_in_the_request_raises(monkeypatch):
    """Raise ScreenerUnavailable when FMP's request fails, instead of an empty list"""
    monkeypatch.setattr(screener_module, "_get", lambda endpoint, max_seconds, clock: None)

    with pytest.raises(ScreenerUnavailable, match="biggest-gainers"):
        screener_module.get_gainers(30)

def test_fmp_answer_that_isnt_a_list_raises(monkeypatch):
    """Raise ScreenerUnavailable when FMP answers with something other than a list"""
    monkeypatch.setattr(screener_module, "_get", lambda endpoint, max_seconds, clock: {"Error Message": "limit"})

    with pytest.raises(ScreenerUnavailable, match="biggest-gainers"):
        screener_module.get_gainers(30)

def test_empty_yfinance_history_is_a_failed_read(monkeypatch):
    """Give back YFinanceEmpty for every ticker when yfinance answers with no history: it swallows its own errors"""
    monkeypatch.setattr(screener_module.yf, "download", lambda *args, **kwargs: pd.DataFrame())

    volumes = screener_module.get_relative_volumes(["AAA", "BBB"])

    assert {symbol: type(value) for symbol, value in volumes.items()} == {"AAA": screener_module.YFinanceEmpty,
                                                                         "BBB": screener_module.YFinanceEmpty}

def test_relative_volumes_come_from_one_download_split_by_ticker(monkeypatch):
    """Download every ticker at once and read each one's bars; a ticker with no bars or left out is YFinanceEmpty"""
    history = bars(10, ["09:00", "09:30", "09:35"], today_volume=500)
    gone = history.copy()
    gone["Volume"] = float("nan")
    calls = []

    def download(symbols, **kwargs):
        calls.append((symbols, kwargs["group_by"], kwargs["threads"]))
        return pd.concat({"AAA": history, "GONE": gone}, axis="columns", sort=False)

    monkeypatch.setattr(screener_module.yf, "download", download)
    monkeypatch.setattr(screener_module, "_today_in_new_york", lambda: TODAY)

    volumes = screener_module.get_relative_volumes(["AAA", "GONE", "LEFT"])

    assert calls == [(["AAA", "GONE", "LEFT"], "ticker", 3)]
    assert volumes["AAA"] == pytest.approx(5.0)
    assert (type(volumes["GONE"]), type(volumes["LEFT"])) == (screener_module.YFinanceEmpty,
                                                              screener_module.YFinanceEmpty)

TODAY = date(2026, 12, 8)

def bars(days, times, volume=100, today_volume=None):
    """Return 5-minute bars at times on TODAY and the days before it, today's with today_volume if given"""
    stamps, volumes = [], []
    for back in range(days, -1, -1):
        day = TODAY - timedelta(days=back)
        for clock_time in times:
            stamps.append(datetime.combine(day, datetime.strptime(clock_time, "%H:%M").time()))
            volumes.append(volume if back or today_volume is None else today_volume)
    index = pd.DatetimeIndex(stamps).tz_localize("America/New_York")
    return pd.DataFrame({"Volume": volumes}, index=index)

def without(history, day, clock_time):
    """The bars without the one on `day` at `clock_time` (HH:MM)"""
    return history[~((history.index.date == day) & (history.index.strftime("%H:%M") == clock_time))]

def test_relative_volume_compares_the_same_time_of_day():
    """Compare today's volume so far with earlier days' volume up to the same time, not their whole day"""
    history = bars(10, ["09:00", "09:30", "09:35", "15:00"], today_volume=500)
    history = without(history, TODAY, "15:00")

    ratio = screener_module.relative_volume_from(history, TODAY, lookback_days=10)

    assert ratio == pytest.approx(5.0)

def test_todays_last_bar_is_left_out_while_it_fills():
    """Leave out today's last bar (still filling) and the same slot on earlier days"""
    history = bars(10, ["09:00", "09:05"], today_volume=500)
    history.iloc[-1, 0] = 1

    ratio = screener_module.relative_volume_from(history, TODAY, lookback_days=10)

    assert ratio == pytest.approx(5.0)

def test_a_day_with_no_bars_by_that_time_counts_as_zero():
    """Count an earlier day with no trades by that time as zero volume, not leave it out"""
    history = bars(10, ["09:00", "09:05"], volume=100, today_volume=100)
    history = without(history, TODAY - timedelta(days=1), "09:00")

    ratio = screener_module.relative_volume_from(history, TODAY, lookback_days=10)

    assert ratio == pytest.approx(1 / 0.9)

@pytest.mark.parametrize("history", [
    bars(5, ["09:00", "09:05"]),
    bars(10, ["09:00", "09:05"], volume=0),
    bars(10, ["09:05"]),
    bars(10, ["09:00", "09:05"], volume=float("nan")),
], ids=["short history", "no earlier volume", "nothing closed today", "unreadable volume"])
def test_no_relative_volume_without_enough_to_compare(history):
    """Return None for too few earlier days, no earlier volume, no closed bar today or a volume that isn't a number"""
    assert screener_module.relative_volume_from(history, TODAY, lookback_days=10) is None

def test_a_ticker_padded_by_the_list_download_gets_its_own_relative_volume(monkeypatch):
    """Read a ticker with fewer bars than the others like its own download: the padding rows aren't zero volume"""
    full = bars(10, ["09:00", "09:30", "09:35", "09:40"], today_volume=500)
    sparse = without(without(bars(10, ["09:00", "09:30", "09:35", "09:40"], volume=50, today_volume=300),
                             TODAY - timedelta(days=2), "09:30"), TODAY - timedelta(days=4), "09:00")
    monkeypatch.setattr(screener_module.yf, "download",
                        lambda symbols, **kwargs: pd.concat({"FULL": full, "SPARSE": sparse}, axis="columns", sort=True))
    monkeypatch.setattr(screener_module, "_today_in_new_york", lambda: TODAY)

    volumes = screener_module.get_relative_volumes(["FULL", "SPARSE"])

    assert volumes["SPARSE"] == pytest.approx(screener_module.relative_volume_from(sparse, TODAY, lookback_days=10))
