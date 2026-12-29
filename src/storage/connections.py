"""
connections.py
Connect to the database, plus the helpers every storage file shares
"""

#Standard Library
import os

#Third Party Libraries
import pandas as pd
import pyodbc

#Local Imports
import credentials
from logger import db_log

DATABASE_SETTINGS = ("DB_SERVER", "DB_NAME", "DB_USER", "DB_TRUST_SERVER_CERT")
TRUST_SERVER_CERT_VALUES = ("yes", "no")

class DatabaseNotConfigured(Exception):
    """Raised by get_connection when a database setting is missing, blank or not a value it can use"""

CONNECT_ERRORS = (pyodbc.Error, credentials.MissingSecret, DatabaseNotConfigured)
MS_PER_SECOND = 1000

_lock_wait_seconds = None
"""DB_LOCK_WAIT_SECONDS once a process start set it; None gives connections no limit"""

def set_lock_wait(seconds: int):
    """Give every connection get_connection opens from now on this lock wait

    Parameters:
        seconds (int): DB_LOCK_WAIT_SECONDS, already checked
    """
    global _lock_wait_seconds
    _lock_wait_seconds = seconds

def apply_lock_wait(conn, seconds: int):
    """Make a statement on conn that waits longer than seconds for a lock fail with error 1222 instead

    Parameters:
        conn (Connection): An open database connection
        seconds (int): How long a statement may wait for another connection's lock
    """
    conn.execute(f"SET LOCK_TIMEOUT {int(seconds) * MS_PER_SECOND}")

def _limit_lock_wait(conn):
    """Apply the lock wait set_lock_wait set; a connection that can't take it is closed, then its error raised"""
    if _lock_wait_seconds is None:
        return
    try:
        apply_lock_wait(conn, _lock_wait_seconds)
    except pyodbc.Error:
        try:
            conn.close()
        except pyodbc.Error as error:
            db_log.warning(f"Couldn't close a connection that didn't take the lock wait: {error}")
        raise

def row_versioning_on(conn) -> bool | None:
    """Check whether the database reads with row versioning (READ_COMMITTED_SNAPSHOT)

    Parameters:
        conn (Connection): An open database connection

    Returns:
        True or False, or None when the database's row can't be seen
    """
    row = conn.cursor().execute("SELECT is_read_committed_snapshot_on FROM sys.databases "
                                "WHERE database_id = DB_ID()").fetchone()
    return None if row is None else bool(row[0])

def is_connection_error(e) -> bool:
    """Check whether a database error means the connection is gone or unusable (link failure, timeout, driver)

    Errors about the data itself (too long, a CHECK, a duplicate) return False.

    Parameters:
        e (pyodbc.Error): The caught database error

    Returns:
        True if the connection failed
    """
    return isinstance(e, (pyodbc.OperationalError, pyodbc.InterfaceError))

def is_lock_timeout(error: Exception) -> bool:
    """Check whether a caught error is SQL Server's lock timeout (1222): a statement waited past the lock wait

    Parameters:
        error (Exception): The caught error, of any kind

    Returns:
        True only for a pyodbc.Error numbered 1222
    """
    return isinstance(error, pyodbc.Error) and "(1222)" in str(error)

def is_duplicate_error(e):
    """Check whether a database error is a UNIQUE violation

    Foreign key, CHECK and NULL errors return False.

    Parameters:
        e (pyodbc.Error): The caught database error

    Returns:
        True if the error is a duplicate
    """
    error_message = str(e)
    ssms_error_numbers = ["(2627)", "(2601)"]
    if any(number in error_message for number in ssms_error_numbers):
        return True
    return False

def is_lost_connection(error: Exception) -> bool:
    """Check whether any caught error is a database error that means the connection is gone

    Parameters:
        error (Exception): The caught error, of any kind

    Returns:
        True only for a pyodbc.Error that is_connection_error calls a connection error
    """
    return isinstance(error, pyodbc.Error) and is_connection_error(error)

def rollback_quietly(conn, what: str) -> bool:
    """Undo an unfinished transaction, logging (never raising) when the connection is already gone

    Parameters:
        conn (Connection): The connection the transaction was on
        what (str): What was being saved, for the log line, e.g. "a signal save"

    Returns:
        False if the rollback failed, which means the connection is gone
    """
    try:
        conn.rollback()
    except pyodbc.Error as error:
        db_log.warning(f"Couldn't roll back {what}: {error}")
        return False
    return True

def to_db_time(value):
    """Return a timestamp as naive UTC for a DATETIME2 column

    Parameters:
        value (datetime | Timestamp | None): A timezone-aware time

    Returns:
        A naive UTC datetime, or None if value is None

    Raises:
        TypeError if value has no timezone (it can't be converted safely)
    """
    if value is None:
        return None
    return pd.Timestamp(value).tz_convert("UTC").tz_localize(None).to_pydatetime()

def _brace(value: str) -> str:
    """Wrap an ODBC value in braces so ; and } inside it stay part of the value"""
    return "{" + value.replace("}", "}}") + "}"

def _setting(environ, name: str) -> str:
    """Return one setting trimmed, empty when it's missing"""
    return (environ.get(name) or "").strip()

def database_setting_problems(environ=os.environ) -> list:
    """Return what's wrong with the DB_* settings

    Parameters:
        environ (dict): The environment variables

    Returns:
        One readable problem per missing or blank setting, then one for a DB_TRUST_SERVER_CERT that isn't yes / no
        (any case); empty when the database can be reached as far as the settings go
    """
    problems = [f"{name} is missing or blank in the settings file; the database can't be reached until it's set"
                for name in DATABASE_SETTINGS if not _setting(environ, name)]
    trust = _setting(environ, "DB_TRUST_SERVER_CERT")
    if trust and trust.lower() not in TRUST_SERVER_CERT_VALUES:
        problems.append(f"DB_TRUST_SERVER_CERT {trust!r} isn't one of {list(TRUST_SERVER_CERT_VALUES)}; the database "
                        "can't be reached until it's fixed")
    return problems

def get_connection(*, login_seconds: int | None = None, log_failure: bool = True):
    """Open a database connection from the DB_* settings in the settings file and DB_PASSWORD from credentials

    Every value but DB_TRUST_SERVER_CERT is braced, so a ; or } inside one can't add connection keywords. It gets the
    lock wait set_lock_wait set. The caller closes it.

    Parameters:
        login_seconds (int | None): How long the login may take; None leaves the driver's default
        log_failure (bool): False for a caller that logs a failed connect itself

    Returns:
        An open pyodbc connection (autocommit off)

    Raises:
        credentials.MissingSecret if DB_PASSWORD isn't in the secret store (nothing is tried)
        DatabaseNotConfigured if a DB_* setting is missing, blank or unusable (nothing is tried)
        pyodbc.Error if the connection fails (logged first unless log_failure is False)
    """
    password = credentials.require("DB_PASSWORD")
    problems = database_setting_problems()
    if problems:
        raise DatabaseNotConfigured(problems[0])
    server, database = _setting(os.environ, "DB_SERVER"), _setting(os.environ, "DB_NAME")

    try:
        conn = pyodbc.connect(
            "DRIVER={ODBC Driver 18 for SQL Server};"
            f"SERVER={_brace(server)};"
            f"DATABASE={_brace(database)};"
            f"UID={_brace(_setting(os.environ, 'DB_USER'))};"
            f"PWD={_brace(password)};"
            "Encrypt=yes;"
            f"TrustServerCertificate={_setting(os.environ, 'DB_TRUST_SERVER_CERT').lower()};",
            timeout=login_seconds or 0,
        )
        _limit_lock_wait(conn)
        db_log.debug(f"Connected to {database} on {server}")
    except pyodbc.Error as e:
        if log_failure:
            db_log.error(f"Failure to connect or set the lock wait on {database} on {server}. Message: {e}")
        raise
    return conn
