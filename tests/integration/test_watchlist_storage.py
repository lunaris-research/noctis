"""
test_watchlist_storage.py
Integration tests for saving tickers and watchlist hits
"""

#Standard Library
from datetime import date
from decimal import Decimal

#Third Party Libraries
import pyodbc
import pytest

#Local Imports
from storage.watchlist import POPULAR, REJECTED, SCREENER, get_or_create_ticker, insert_watchlist_hit

DAY_1 = date(2026, 10, 5)
DAY_2 = date(2026, 10, 6)
VERSION = "1.0.0"
RUN_0 = {"run_minute": 0, "screener_version": VERSION}

def fetch_ticker(conn, ticker):
    """Return a ticker's saved row"""
    return conn.execute("SELECT ticker_id, first_seen, is_active FROM tickers WHERE ticker = ?",
                        (ticker,)).fetchone()

def count_hits(conn, ticker):
    """Return how many watchlist hits a ticker has"""
    return conn.execute("SELECT COUNT(*) FROM watchlist_history wh "
                        "JOIN tickers t ON t.ticker_id = wh.ticker_id WHERE t.ticker = ?",
                        (ticker,)).fetchone()[0]

def test_new_ticker_is_created(bot_conn):
    """Create a new ticker, active, first seen today"""
    ticker_id = get_or_create_ticker(bot_conn, "NVDA", DAY_1)
    row = fetch_ticker(bot_conn, "NVDA")
    assert row.ticker_id == ticker_id
    assert row.first_seen == DAY_1
    assert row.is_active

def test_existing_ticker_keeps_id_and_first_seen(bot_conn):
    """Keep an existing ticker's id and first_seen"""
    first_id = get_or_create_ticker(bot_conn, "NVDA", DAY_1)
    second_id = get_or_create_ticker(bot_conn, "NVDA", DAY_2)
    assert first_id == second_id
    assert fetch_ticker(bot_conn, "NVDA").first_seen == DAY_1

def test_hit_is_saved(bot_conn):
    """Save a watchlist hit"""
    assert insert_watchlist_hit(bot_conn, "NVDA", DAY_1, SCREENER, True, **RUN_0)
    row = bot_conn.execute("SELECT [date], [source], selected FROM watchlist_history").fetchone()
    assert row.date == DAY_1
    assert row.source == SCREENER
    assert row.selected

def test_duplicate_hit_returns_false(bot_conn):
    """Return False for a duplicate hit and save it once"""
    assert insert_watchlist_hit(bot_conn, "NVDA", DAY_1, SCREENER, True, **RUN_0)
    assert not insert_watchlist_hit(bot_conn, "NVDA", DAY_1, SCREENER, False, **RUN_0)
    assert count_hits(bot_conn, "NVDA") == 1

def test_same_ticker_other_source_or_day_is_saved(bot_conn):
    """Save the same ticker from another source or day"""
    assert insert_watchlist_hit(bot_conn, "NVDA", DAY_1, SCREENER, True, **RUN_0)
    assert insert_watchlist_hit(bot_conn, "NVDA", DAY_1, POPULAR, True, run_minute=0, screener_version=VERSION)
    assert insert_watchlist_hit(bot_conn, "NVDA", DAY_2, SCREENER, True, **RUN_0)
    assert count_hits(bot_conn, "NVDA") == 3

def test_other_integrity_errors_are_raised(bot_conn):
    """Raise other integrity errors"""
    with pytest.raises(pyodbc.IntegrityError):
        insert_watchlist_hit(bot_conn, "NVDA", DAY_1, None, True, run_minute=0, screener_version=VERSION)

def test_same_ticker_in_a_later_run_is_saved(bot_conn):
    """Save a ticker again when a later run of the same screen finds it"""
    insert_watchlist_hit(bot_conn, "NVDA", DAY_1, SCREENER, True, run_minute=0, screener_version=VERSION)

    saved = insert_watchlist_hit(bot_conn, "NVDA", DAY_1, SCREENER, True, run_minute=15,
                                 screener_version=VERSION)

    assert saved
    assert count_hits(bot_conn, "NVDA") == 2

def test_same_run_twice_is_a_duplicate(bot_conn):
    """Skip a repeat of the same ticker in the same run"""
    insert_watchlist_hit(bot_conn, "NVDA", DAY_1, SCREENER, True, run_minute=15, screener_version=VERSION)

    saved = insert_watchlist_hit(bot_conn, "NVDA", DAY_1, SCREENER, False, run_minute=15,
                                 screener_version=VERSION)

    assert not saved
    assert count_hits(bot_conn, "NVDA") == 1

def test_hit_saves_its_run_and_screener_version(bot_conn):
    """Save which run found the hit and the screener version that picked it"""
    insert_watchlist_hit(bot_conn, "NVDA", DAY_1, SCREENER, True, run_minute=15, screener_version="2.1.0")

    row = bot_conn.execute("SELECT run_minute, screener_version FROM watchlist_history").fetchone()

    assert (row.run_minute, row.screener_version) == (15, "2.1.0")

def saved_values(conn):
    """(source, price, gain_pct, relative_volume, float_shares, rejected_by) of the only saved row"""
    row = conn.execute("SELECT [source], price, gain_pct, relative_volume, float_shares, rejected_by "
                       "FROM watchlist_history").fetchone()
    return (row.source, row.price, row.gain_pct, row.relative_volume, row.float_shares, row.rejected_by)

def test_hit_saves_the_screeners_values(bot_conn):
    """Save the price, gain %, relative volume and float the screener judged a hit on"""
    insert_watchlist_hit(bot_conn, "NVDA", DAY_1, SCREENER, True, price=4.25, gain_pct=37.5, relative_volume=8.125,
                         float_shares=3_500_000.0, **RUN_0)

    assert saved_values(bot_conn) == (SCREENER, Decimal("4.2500"), Decimal("37.5000"), Decimal("8.1250"), 3_500_000,
                                      None)

def test_rejected_candidate_saves_the_filter_that_removed_it(bot_conn):
    """Save a rejected candidate with the values known and the filter that removed it"""
    insert_watchlist_hit(bot_conn, "NVDA", DAY_1, REJECTED, False, price=1.5, gain_pct=12.0, rejected_by="price",
                         **RUN_0)

    assert saved_values(bot_conn) == (REJECTED, Decimal("1.5000"), Decimal("12.0000"), None, None, "price")

def test_popular_fill_saves_no_screener_values(bot_conn):
    """Save a popular fill with its run and no screener values"""
    insert_watchlist_hit(bot_conn, "NVDA", DAY_1, POPULAR, True, **RUN_0)

    assert saved_values(bot_conn) == (POPULAR, None, None, None, None, None)

def test_a_value_too_big_for_its_column_is_saved_as_empty(bot_conn, caplog):
    """Save a value too big for its column as empty, logged, so one candidate's odd value can't fail the run's save"""
    caplog.set_level("WARNING", logger="db")

    insert_watchlist_hit(bot_conn, "NVDA", DAY_1, REJECTED, False, price=1e15, gain_pct=-1e16, relative_volume=1e20,
                         float_shares=1e19, rejected_by="float", **RUN_0)

    assert saved_values(bot_conn) == (REJECTED, None, None, None, None, "float")
    assert "NVDA" in caplog.text

def test_values_just_inside_their_columns_are_kept(bot_conn):
    """Keep the largest values the columns hold"""
    insert_watchlist_hit(bot_conn, "NVDA", DAY_1, SCREENER, True, price=99_999_999_999_999.0,
                         float_shares=2 ** 62, **RUN_0)

    assert saved_values(bot_conn)[1::3] == (Decimal("99999999999999.0000"), 2 ** 62)

@pytest.mark.parametrize("source, rejected_by", [
    ("gainers", None),
    (REJECTED, None),
    (SCREENER, "price"),
    (POPULAR, "float"),
    (REJECTED, "volume"),
], ids=["unknown source", "rejected without a filter", "hit with a filter", "popular with a filter",
        "unknown filter"])
def test_source_and_filter_must_agree(bot_conn, source, rejected_by):
    """Refuse a source other than screener, popular or rejected, and a filter on anything but a rejected row"""
    with pytest.raises(pyodbc.IntegrityError):
        insert_watchlist_hit(bot_conn, "NVDA", DAY_1, source, False, rejected_by=rejected_by, **RUN_0)

def test_an_older_row_defaults_to_the_first_run(bot_conn):
    """Read a row saved before 019 as the open's run, with no screener version"""
    ticker_id = get_or_create_ticker(bot_conn, "NVDA", DAY_1)
    bot_conn.execute("INSERT INTO watchlist_history ([date], [source], selected, ticker_id) VALUES (?, 'screener', 1, ?)",
                     (DAY_1, ticker_id))

    row = bot_conn.execute("SELECT run_minute, screener_version FROM watchlist_history").fetchone()

    assert (row.run_minute, row.screener_version) == (0, None)
