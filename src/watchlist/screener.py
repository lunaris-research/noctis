"""
screener.py
Screen for momentum tickers: Financial Modeling Prep (FMP) for today's gainers, yfinance for relative volume and float
"""

#Standard Library
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from zoneinfo import ZoneInfo
import json
import math
import time

#Third Party Libraries
import pandas as pd
import requests
import yfinance as yf

#Local Imports
import credentials
from config.constants import (FMP_MAX_BYTES, FMP_TIMEOUT_SECONDS, MAX_RETRIES, RELATIVE_VOLUME_INTERVAL,
                              RELATIVE_VOLUME_LOOKBACK_DAYS, RETRY_BACKOFF_SECONDS, SCREENER_MAX_GAINERS,
                              YFINANCE_TIMEOUT_SECONDS)
from data import NEW_YORK
from logger import health_log, routine_log
from storage.fills import fits_ticker

BASE_URL = "https://financialmodelingprep.com/stable"
GAINERS_ENDPOINT = "biggest-gainers"
READ_ERRORS = (KeyError, TypeError, ValueError, ArithmeticError, AttributeError)
UNREADABLE = "unreadable"
YFINANCE = "yfinance"
UNEXPECTED = "error"
OUT_OF_TIME = "out_of_time"
NO_RATIO = "no_ratio"
PRICE = "price"
CHANGE = "change"
RELATIVE_VOLUME = "relative_volume"
FLOAT = "float"
LOOKUP_FAILED = "lookup_failed"
TOO_MANY = "too_many"
MIN_FAILED_FOR_OUTAGE = 2
READ_CHUNK_BYTES = 1
ERROR_TEXT_BYTES = 300

class ScreenerUnavailable(Exception):
    """FMP or yfinance didn't answer, so the screen can't tell a quiet day from an outage; the run is tried again"""

class YFinanceEmpty(Exception):
    """yfinance gave back no history at all for a ticker: it swallows its own errors and answers empty"""

LOOKUP_ERRORS = (YFinanceEmpty, requests.exceptions.RequestException, yf.exceptions.YFException,
                 OSError) + READ_ERRORS

@dataclass(frozen=True)
class Candidate:
    """One readable FMP gainer: the values known when it was judged, and the filter that removed it (None for a hit)

    rejected_by: price, change, relative_volume, float, lookup_failed, out_of_time or no_ratio.
    """
    symbol: str
    price: float
    gain_pct: float
    relative_volume: float | None = None
    float_shares: float | None = None
    rejected_by: str | None = None

@dataclass(frozen=True)
class Screened:
    """One screen's hits in FMP's order, the candidates skipped by cause, how many lookups ran, and every candidate

    Skip causes: unreadable, yfinance, error, out_of_time, too_many (FMP entries past SCREENER_MAX_GAINERS, never
    judged), no_ratio (a relative volume that can't be worked out yet, saved as its own rejection, never counted as
    failed). Failed lookups count as run.
    """
    hits: tuple = ()
    skipped: dict = field(default_factory=dict)
    checked: int = 0
    candidates: tuple = ()

    @property
    def failed(self) -> int:
        """Return the candidates checked whose lookups failed (yfinance or an unexpected error)"""
        return self.skipped.get(YFINANCE, 0) + self.skipped.get(UNEXPECTED, 0)

    @property
    def no_ratio(self) -> int:
        """Return the candidates checked that had no relative volume to compare yet"""
        return self.skipped.get(NO_RATIO, 0)

    @property
    def late(self) -> int:
        """Return the candidates left unchecked at the time limit"""
        return self.skipped.get(OUT_OF_TIME, 0)

def _read_json(response, endpoint: str, deadline: float, clock) -> object:
    """Return a streamed answer's JSON, or None (logged) past FMP_MAX_BYTES or the deadline, or when it isn't JSON"""
    body = bytearray()
    for piece in response.iter_content(chunk_size=READ_CHUNK_BYTES):
        body += piece
        if len(body) > FMP_MAX_BYTES:
            health_log.error(f"FMP '{endpoint}' answered with more than {FMP_MAX_BYTES} bytes")
            return None
        if clock() > deadline:
            health_log.error(f"FMP '{endpoint}' was still answering at its time limit")
            return None
    try:
        return json.loads(body)
    except (ValueError, RecursionError):
        health_log.error(f"FMP '{endpoint}' answered status {response.status_code} with invalid JSON")
        return None

def _error_text(response, deadline: float, clock) -> str:
    """Return the start of a failed answer's text, up to ERROR_TEXT_BYTES or the deadline, or why it can't be read"""
    text = bytearray()
    try:
        for piece in response.iter_content(chunk_size=READ_CHUNK_BYTES):
            text += piece
            if len(text) >= ERROR_TEXT_BYTES or clock() > deadline:
                break
    except requests.exceptions.RequestException as error:
        return f"(unreadable: {type(error).__name__})"
    return text.decode(errors="replace")

def _get(endpoint: str, max_seconds: float, clock) -> object:
    """Return FMP's parsed JSON from an endpoint, or None when it didn't answer within max_seconds, retries included"""
    fmp_api_key = credentials.require("FMP_API_KEY")
    pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="screener-fmp")
    try:
        asked = pool.submit(_ask, endpoint, fmp_api_key, max_seconds, clock)
        done, _ = wait([asked], timeout=max_seconds)
        if done:
            return asked.result()
        health_log.error(f"FMP '{endpoint}' was still answering at its {max_seconds}s limit")
        return None
    finally:
        pool.shutdown(wait=False)

def _ask(endpoint: str, fmp_api_key: str, max_seconds: float, clock) -> object:
    """Return FMP's parsed JSON from an endpoint, or None (logged) when it gave none within max_seconds, retries included"""
    url = f"{BASE_URL}/{endpoint}"
    headers = {"apikey": fmp_api_key, "Accept-Encoding": "identity"}
    deadline = clock() + max_seconds
    for attempt in range(1, MAX_RETRIES + 1):
        timeout = min(FMP_TIMEOUT_SECONDS, deadline - clock())
        if timeout <= 0:
            health_log.error(f"FMP '{endpoint}' had no time left of its {max_seconds}s limit")
            return None
        try:
            with requests.get(url, headers=headers, timeout=timeout, stream=True) as response:
                status = response.status_code
                if status < 400:
                    return _read_json(response, endpoint, deadline, clock)
                if status != 429 and status < 500:
                    health_log.error(f"FMP '{endpoint}' failed with status {status}: "
                                     f"{_error_text(response, deadline, clock)!r}")
                    return None
                failure = f"returned {status}"
        except requests.exceptions.RequestException as error:
            failure = f"failed ({error})"
        wait = RETRY_BACKOFF_SECONDS * attempt
        if attempt == MAX_RETRIES or clock() + wait >= deadline:
            health_log.error(f"FMP '{endpoint}' {failure} on try {attempt}/{MAX_RETRIES}; giving up within the "
                             f"{max_seconds}s limit")
            return None
        health_log.warning(f"FMP '{endpoint}' {failure}, retrying in {wait}s (try {attempt}/{MAX_RETRIES})")
        time.sleep(wait)
    return None

def get_gainers(max_seconds: float, clock=time.monotonic) -> list:
    """Return today's biggest percentage gainers market-wide, FMP's entries as given

    Parameters:
        max_seconds (float): The time limit for FMP's answer, retries included
        clock (callable): Seconds on a steady clock

    Returns:
        A list of FMP's entries ({"symbol", "price", "changesPercentage", ...}); empty on a day with none

    Raises:
        ScreenerUnavailable when FMP didn't answer or answered with something other than a list
    """
    data = _get(GAINERS_ENDPOINT, max_seconds, clock)
    if not isinstance(data, list):
        raise ScreenerUnavailable(f"FMP's '{GAINERS_ENDPOINT}' gave no list of gainers ({type(data).__name__})")
    return data

def relative_volume_from(history: pd.DataFrame, today: date, lookback_days: int) -> float | None:
    """Return today's volume so far over the average of the earlier days' volume up to the same time of day

    Pre-market bars count. Today's last bar is still filling, so it and the same slot on earlier days are left out.
    An earlier day with no bars by that time counts as zero.

    Parameters:
        history (DataFrame): Intraday bars with a Volume column and a timezone-aware time index
        today (date): The New York trading date
        lookback_days (int): Earlier trading days to average (RELATIVE_VOLUME_LOOKBACK_DAYS)

    Returns:
        The ratio, or None when there are fewer than lookback_days earlier days, no closed bar today, no earlier
        volume, or a volume that isn't a number
    """
    volumes = history["Volume"]
    if isinstance(volumes, pd.DataFrame):
        volumes = volumes.squeeze(axis="columns")
    stamps = volumes.index.tz_convert(NEW_YORK)
    dates, clock_times = stamps.date, stamps.time
    closed_today = volumes[dates == today].iloc[:-1]
    earlier_days = sorted({day for day in dates if day < today})[-lookback_days:]
    if closed_today.empty or len(earlier_days) < lookback_days:
        return None
    cut = closed_today.index.tz_convert(NEW_YORK)[-1].time()
    in_window = volumes[(dates >= earlier_days[0]) & (dates < today) & (clock_times <= cut)]
    by_day = in_window.groupby(in_window.index.tz_convert(NEW_YORK).date).sum()
    average = sum(by_day.get(day, 0) for day in earlier_days) / lookback_days
    ratio = float(closed_today.sum()) / average if average else None
    return ratio if ratio is not None and math.isfinite(ratio) else None

def _today_in_new_york() -> date:
    """Return today's New York date"""
    return datetime.now(ZoneInfo(NEW_YORK)).date()

def get_relative_volumes(symbols: list) -> dict:
    """Return each ticker's relative volume at this time of day, from one yfinance download of intraday bars

    Parameters:
        symbols (list): The ticker symbols

    Returns:
        {symbol: the ratio, None when there's too little to compare (a new listing), or the exception its read raised
        (YFinanceEmpty when yfinance gave back no bars for it: it swallows its own errors and answers empty)}
    """
    history = yf.download(list(symbols), period=f"{RELATIVE_VOLUME_LOOKBACK_DAYS + 5}d",
                          interval=RELATIVE_VOLUME_INTERVAL, prepost=True, progress=False,
                          timeout=YFINANCE_TIMEOUT_SECONDS, group_by="ticker", multi_level_index=True,
                          threads=len(symbols))
    found = set() if history is None or history.empty else set(history.columns.get_level_values(0))
    today = _today_in_new_york()
    volumes = {}
    for symbol in symbols:
        try:
            bars = history[symbol].dropna(how="all") if symbol in found else None
            if bars is None or bars.empty:
                raise YFinanceEmpty(f"yfinance gave no history for {symbol}")
            volumes[symbol] = relative_volume_from(bars, today, RELATIVE_VOLUME_LOOKBACK_DAYS)
        except Exception as error:
            volumes[symbol] = error
    return volumes

def get_float_shares(symbol: str) -> float | None:
    """Return the ticker's floating share count from yfinance, or None when yfinance doesn't have one

    Parameters:
        symbol (str): The ticker symbol

    Returns:
        The float, or None
    """
    return yf.Ticker(symbol).get_info().get("floatShares")

def _is_number(value) -> bool:
    """Return True for a finite int or float that isn't a bool"""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)

def _candidate(entry, filters: dict) -> Candidate:
    """Return one FMP entry judged on the price and change filters; raise one of READ_ERRORS if unreadable"""
    symbol, price, change = entry["symbol"], entry["price"], entry["changesPercentage"]
    if not isinstance(symbol, str) or not symbol or not fits_ticker(symbol):
        raise ValueError(f"symbol {symbol!r}")
    if not _is_number(price) or not _is_number(change):
        raise ValueError(f"{symbol}: price {price!r}, change {change!r}")
    rejected_by = (PRICE if not filters["price_min"] <= price <= filters["price_max"]
                   else CHANGE if change <= filters["change_min"] else None)
    return Candidate(symbol, price, change, rejected_by=rejected_by)

def _failure(symbol: str, error: Exception) -> str:
    """Return the skip cause for a failed lookup (yfinance, or error for a bug), logged"""
    if isinstance(error, LOOKUP_ERRORS):
        health_log.warning(f"Screener skipped {symbol}: yfinance failed: {type(error).__name__}: {error}")
        return YFINANCE
    health_log.error(f"Screener skipped {symbol}: an unexpected error", exc_info=error)
    return UNEXPECTED

def _floats(float_shares, symbols: list, workers: int, late, seconds_left) -> dict:
    """Return {symbol: float or error} of lookups started in order, workers at once, until late; unfinished dropped"""
    floats, running, waiting = {}, {}, list(symbols)
    pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="screener-float")
    try:
        while True:
            while waiting and len(running) < workers and not late():
                symbol = waiting.pop(0)
                running[pool.submit(float_shares, symbol)] = symbol
            if not running:
                return floats
            done, _ = wait(running, timeout=seconds_left(), return_when=FIRST_COMPLETED)
            if not done:
                return floats
            for future in done:
                symbol = running.pop(future)
                try:
                    floats[symbol] = future.result()
                except Exception as error:
                    floats[symbol] = error
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

def _judge_float(records: dict, symbol: str, shares, filters: dict) -> str | None:
    """Return what removed a candidate on its float, or None, keeping a usable float; raise for one of the wrong type"""
    if shares is None or (isinstance(shares, float) and not math.isfinite(shares)):
        return FLOAT
    if not _is_number(shares):
        raise ValueError(f"float {shares!r} isn't a number")
    records[symbol] = replace(records[symbol], float_shares=shares)
    return None if filters["float_min"] <= shares <= filters["float_max"] else FLOAT

def screen(filters: dict, max_seconds: float, float_workers: int, *, gainers=get_gainers,
           relative_volume=get_relative_volumes, float_shares=get_float_shares, clock=time.monotonic) -> Screened:
    """Screen today's gainers down to the tickers inside every filter

    One bad candidate is skipped and counted and the rest go on. FMP gets max_seconds for its answer; then one
    relative volume lookup covers every candidate, and float lookups run up to float_workers at once. Candidates whose
    lookups weren't started within max_seconds, or whose float lookup was still running at it, are skipped and counted.

    Parameters:
        filters (dict): price_min, price_max, change_min, relative_volume_min, float_min, float_max
            (DEFAULT_FILTERS)
        max_seconds (float): SCREENER_MAX_SECONDS
        float_workers (int): SCREENER_FLOAT_WORKERS, the float lookups run at once
        gainers (callable): FMP's gainers lookup
        relative_volume (callable): yfinance's relative volume lookup for a list of symbols
        float_shares (callable): yfinance's float lookup
        clock (callable): Seconds on a steady clock

    Returns:
        A Screened with the hits in FMP's order

    Raises:
        ScreenerUnavailable when FMP didn't answer, no entry of its answer could be read, the time limit passed before
        any candidate was checked, or every candidate checked that wasn't no_ratio (at least MIN_FAILED_FOR_OUTAGE)
        failed
    """
    started = clock()
    skipped = {}
    skip = lambda cause, count=1: skipped.__setitem__(cause, skipped.get(cause, 0) + count)
    entries = gainers(max_seconds)
    if len(entries) > SCREENER_MAX_GAINERS:
        health_log.warning(f"Screener judges only the first {SCREENER_MAX_GAINERS} of FMP's {len(entries)} gainers")
        skip(TOO_MANY, len(entries) - SCREENER_MAX_GAINERS)
        entries = entries[:SCREENER_MAX_GAINERS]
    records = {}
    for entry in entries:
        try:
            candidate = _candidate(entry, filters)
        except READ_ERRORS as error:
            health_log.warning(f"Screener skipped an unreadable FMP entry: {type(error).__name__}: {error}")
            skip(UNREADABLE)
            continue
        known = records.get(candidate.symbol)
        if known is None or (known.rejected_by is not None and candidate.rejected_by is None):
            records[candidate.symbol] = candidate
    if entries and skipped.get(UNREADABLE) == len(entries):
        raise ScreenerUnavailable(f"none of FMP's {len(entries)} entries could be read (unreadable)")
    candidates = [symbol for symbol, candidate in records.items() if candidate.rejected_by is None]
    late = lambda: clock() - started > max_seconds
    seconds_left = lambda: max(0.0, started + max_seconds - clock())
    outcomes, need_float, volumes = {}, [], {}
    looked_up = candidates if candidates and not late() else []
    if looked_up:
        try:
            volumes = relative_volume(looked_up)
        except Exception as error:
            outcomes = dict.fromkeys(looked_up, (None, _failure(f"all {len(looked_up)} candidates", error)))
            looked_up = []
    for symbol in looked_up:
        volume = volumes.get(symbol, YFinanceEmpty(f"no relative volume came back for {symbol}"))
        if isinstance(volume, Exception):
            outcomes[symbol] = (None, _failure(symbol, volume))
            continue
        if volume is None:
            health_log.info(f"Screener: {symbol} has no relative volume to compare yet")
            outcomes[symbol] = (NO_RATIO, NO_RATIO)
            continue
        records[symbol] = replace(records[symbol], relative_volume=volume)
        if volume <= filters["relative_volume_min"]:
            outcomes[symbol] = (RELATIVE_VOLUME, None)
        else:
            need_float.append(symbol)
    floats = _floats(float_shares, need_float, float_workers, late, seconds_left) if need_float else {}
    for symbol, shares in floats.items():
        if isinstance(shares, Exception):
            outcomes[symbol] = (None, _failure(symbol, shares))
            continue
        try:
            outcomes[symbol] = (_judge_float(records, symbol, shares, filters), None)
        except ValueError as error:
            outcomes[symbol] = (None, _failure(symbol, error))
    hits, checked = [], 0
    for symbol in candidates:
        if symbol not in outcomes:
            skip(OUT_OF_TIME)
            records[symbol] = replace(records[symbol], rejected_by=OUT_OF_TIME)
            continue
        rejected_by, failure = outcomes[symbol]
        records[symbol] = replace(records[symbol], rejected_by=rejected_by or (LOOKUP_FAILED if failure else None))
        checked += 1
        if failure:
            skip(failure)
        elif rejected_by is None:
            hits.append(symbol)
    if candidates and not checked:
        raise ScreenerUnavailable(f"the {max_seconds}s time limit passed before any of {len(candidates)} candidates "
                                  "was checked")
    failed, compared = skipped.get(YFINANCE, 0) + skipped.get(UNEXPECTED, 0), checked - skipped.get(NO_RATIO, 0)
    if compared >= MIN_FAILED_FOR_OUTAGE and failed == compared:
        raise ScreenerUnavailable(f"every one of {compared} candidates failed (yfinance {skipped.get(YFINANCE, 0)}, "
                                  f"error {skipped.get(UNEXPECTED, 0)})")
    routine_log.info(f"Screener: {len(hits)} hits from {len(candidates)} candidates, skipped {skipped or 'none'}: "
                     f"{hits}")
    return Screened(tuple(hits), skipped, checked, tuple(records.values()))
