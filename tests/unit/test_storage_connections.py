"""
test_storage_connections.py
Unit tests for database connections and error checks
"""

#Third Party Libraries
import pyodbc
import pytest

#Local Imports
from credentials import MissingSecret
from storage.connections import (CONNECT_ERRORS, DatabaseNotConfigured, database_setting_problems, get_connection,
                                 is_connection_error, is_duplicate_error, is_lock_timeout, is_lost_connection,
                                 rollback_quietly, set_lock_wait)

DB_SETTINGS = {"DB_SERVER": "localhost\\SQLEXPRESS", "DB_NAME": "noctis_dev", "DB_USER": "noctis_bot",
               "DB_TRUST_SERVER_CERT": "yes"}

class FakeConnect:
    """Stands in for pyodbc.connect: keeps each connection string and returns a marker"""

    def __init__(self):
        self.strings = []
        self.timeouts = []
        self.error = None
        self.connection = "connection"

    def __call__(self, text, timeout=0):
        self.strings.append(text)
        self.timeouts.append(timeout)
        if self.error is not None:
            raise self.error
        return self.connection

class FakeConnection:
    """An open connection that keeps each statement it's given, and raises error on execute when set"""

    def __init__(self, error=None, close_error=None):
        self.statements = []
        self.error = error
        self.close_error = close_error
        self.closed = False

    def execute(self, statement):
        self.statements.append(statement)
        if self.error is not None:
            raise self.error

    def close(self):
        self.closed = True
        if self.close_error is not None:
            raise self.close_error

LOCK_TIMEOUT = pyodbc.ProgrammingError("42000", "[42000] [Microsoft][ODBC Driver 18 for SQL Server][SQL Server]Lock "
                                                "request time out period exceeded. (1222) (SQLExecDirectW)")

def database_settings(monkeypatch):
    """Set the non-secret database settings the way the settings file does, and fake pyodbc.connect"""
    for name, value in DB_SETTINGS.items():
        monkeypatch.setenv(name, value)
    connect = FakeConnect()
    monkeypatch.setattr(pyodbc, "connect", connect)
    return connect

def make_error(message):
    """Return a pyodbc IntegrityError with a SQL Server message"""
    return pyodbc.IntegrityError("23000", f"[23000] [Microsoft][ODBC Driver 18 for SQL Server][SQL Server]{message}")

def test_unique_constraint_is_duplicate():
    """Treat a unique constraint violation as a duplicate"""
    e = make_error("Violation of UNIQUE KEY constraint 'uq_tickers_ticker'. (2627) (SQLExecDirectW)")
    assert is_duplicate_error(e)

def test_unique_index_is_duplicate():
    """Treat a unique index violation as a duplicate"""
    e = make_error("Cannot insert duplicate key row in object 'dbo.x' with unique index 'ix_x'. (2601) (SQLExecDirectW)")
    assert is_duplicate_error(e)

def test_foreign_key_is_not_duplicate():
    """Never treat a foreign key violation as a duplicate"""
    e = make_error("The INSERT statement conflicted with the FOREIGN KEY constraint. (547) (SQLExecDirectW)")
    assert not is_duplicate_error(e)

def test_number_in_values_is_not_duplicate():
    """Never treat an error number inside the values as a duplicate"""
    e = make_error("Cannot insert the value NULL into column 'x', ticker_id 2627. (515) (SQLExecDirectW)")
    assert not is_duplicate_error(e)

def test_to_db_time_converts_to_naive_utc():
    """Convert an aware time to naive UTC, and None to None"""
    import pandas as pd
    from storage.connections import to_db_time
    ny_time = pd.Timestamp("2026-11-24 10:00", tz="America/New_York")
    assert to_db_time(ny_time) == pd.Timestamp("2026-11-24 15:00").to_pydatetime()
    assert to_db_time(None) is None

def test_to_db_time_rejects_naive():
    """Refuse a naive time"""
    import pandas as pd
    import pytest
    from storage.connections import to_db_time
    with pytest.raises(TypeError):
        to_db_time(pd.Timestamp("2026-11-24 10:00"))

@pytest.mark.parametrize("error, lost", [(pyodbc.OperationalError("08S01", "link failure"), True),
                                         (pyodbc.InterfaceError("IM002", "driver"), True),
                                         (pyodbc.ProgrammingError("42000", "truncated"), False),
                                         (pyodbc.DataError("22001", "too long"), False),
                                         (pyodbc.IntegrityError("23000", "duplicate"), False),
                                         (pyodbc.Error("HY000", "general"), False),
                                         (pyodbc.ProgrammingError("42000", "[SQL Server]Lock request time out period "
                                                                           "exceeded. (1222)"), False)])
def test_connection_errors_are_told_apart_from_data_errors(error, lost):
    """Call only a lost or unusable connection a connection error; errors about the data are not"""
    assert is_connection_error(error) is lost

@pytest.mark.parametrize("error, lost", [(pyodbc.OperationalError("08S01", "link failure"), True),
                                         (pyodbc.ProgrammingError("42000", "denied"), False),
                                         (RuntimeError("08S01 link failure"), False),
                                         (LookupError("no row"), False)])
def test_only_a_database_error_about_the_link_is_a_lost_connection(error, lost):
    """Call any error a lost connection only when it's a database error about the connection"""
    assert is_lost_connection(error) is lost

@pytest.mark.parametrize("error, timed_out", [(LOCK_TIMEOUT, True),
                                              (pyodbc.OperationalError("08S01", "link failure"), False),
                                              (pyodbc.ProgrammingError("42000", "denied"), False),
                                              (RuntimeError("(1222)"), False)])
def test_lock_timeout_is_a_database_error_numbered_1222(error, timed_out):
    """Call only a database error with SQL Server's number 1222 a lock timeout"""
    assert is_lock_timeout(error) is timed_out

class DeadConnection:
    """A connection whose rollback fails, as it does once the link is gone"""

    def rollback(self):
        raise pyodbc.OperationalError("08S01", "Communication link failure")

def test_rollback_quietly_logs_a_rollback_that_fails_instead_of_raising(caplog):
    """Log a rollback the dead connection refused, naming what was being undone, and carry on"""

    rollback_quietly(DeadConnection(), "a signal save")

    assert "Couldn't roll back a signal save" in caplog.text

def test_connection_logs_in_with_the_password_from_the_secret_store(monkeypatch, use_secrets):
    """Use DB_PASSWORD from the secret store and the other settings from the settings file"""
    connect = database_settings(monkeypatch)
    use_secrets({"DB_PASSWORD": "fake-db-password"})

    conn = get_connection()

    assert conn == "connection"
    assert "UID={noctis_bot};PWD={fake-db-password};" in connect.strings[0]

def test_connection_values_are_braced_so_a_semicolon_cannot_add_keywords(monkeypatch, use_secrets):
    """Keep a value holding ; or } in one piece, so it can't add connection keywords after the checked server"""
    connect = database_settings(monkeypatch)
    monkeypatch.setenv("DB_NAME", "noctis_dev;SERVER=prod")
    use_secrets({"DB_PASSWORD": "fake}db;password"})

    get_connection()

    assert "DATABASE={noctis_dev;SERVER=prod};" in connect.strings[0]
    assert "PWD={fake}}db;password};" in connect.strings[0]

def test_login_seconds_become_the_drivers_login_timeout(monkeypatch, use_secrets):
    """Hand login_seconds to the driver as its login timeout, and the driver's own default (0) when none is given"""
    connect = database_settings(monkeypatch)
    use_secrets({"DB_PASSWORD": "fake-db-password"})

    get_connection(login_seconds=7)
    get_connection()

    assert connect.timeouts == [7, 0]

def test_connection_gets_no_lock_wait_until_one_is_set(monkeypatch, use_secrets):
    """Send nothing after connecting while no lock wait is set (a script that never starts a process)"""
    connect = database_settings(monkeypatch)
    connect.connection = FakeConnection()
    use_secrets({"DB_PASSWORD": "fake-db-password"})

    get_connection()

    assert connect.connection.statements == []

def test_set_lock_wait_is_sent_on_every_new_connection_in_milliseconds(monkeypatch, use_secrets):
    """Limit how long each new connection waits for a lock, so a blocked statement fails instead of hanging"""
    connect = database_settings(monkeypatch)
    connect.connection = FakeConnection()
    use_secrets({"DB_PASSWORD": "fake-db-password"})
    set_lock_wait(30)

    conn = get_connection()
    get_connection()

    assert conn is connect.connection
    assert connect.connection.statements == ["SET LOCK_TIMEOUT 30000"] * 2

def test_connection_that_cant_take_the_lock_wait_is_closed_and_raises(monkeypatch, use_secrets):
    """Close a connection whose lock wait couldn't be set and raise, so no connection runs without its limit"""
    connect = database_settings(monkeypatch)
    connect.connection = FakeConnection(error=pyodbc.OperationalError("08S01", "Communication link failure"))
    use_secrets({"DB_PASSWORD": "fake-db-password"})
    set_lock_wait(30)

    with pytest.raises(pyodbc.OperationalError):
        get_connection()

    assert connect.connection.closed

def test_lock_wait_error_survives_a_close_that_fails_and_is_logged_as_such(monkeypatch, use_secrets, caplog):
    """Raise the lock wait's own error when closing the connection fails too, and log that the lock wait failed"""
    connect = database_settings(monkeypatch)
    connect.connection = FakeConnection(error=pyodbc.ProgrammingError("42000", "set failed"),
                                        close_error=pyodbc.OperationalError("08S01", "Communication link failure"))
    use_secrets({"DB_PASSWORD": "fake-db-password"})
    set_lock_wait(30)

    with pytest.raises(pyodbc.ProgrammingError, match="set failed"):
        get_connection()

    assert "Failure to connect or set the lock wait" in caplog.text

@pytest.mark.parametrize("log_failure, lines", [(True, 1), (False, 0)])
def test_failed_connect_is_logged_unless_the_caller_logs_it_itself(monkeypatch, use_secrets, caplog, log_failure,
                                                                     lines):
    """Log a failed connect by default, not when the caller says it logs its own, and raise it either way"""
    connect = database_settings(monkeypatch)
    connect.error = pyodbc.OperationalError("HYT00", "Login timeout expired")
    use_secrets({"DB_PASSWORD": "fake-db-password"})

    with pytest.raises(pyodbc.OperationalError):
        get_connection(log_failure=log_failure)

    assert caplog.text.count("Failure to connect") == lines

@pytest.mark.parametrize("setting", ["DB_SERVER", "DB_NAME", "DB_USER", "DB_TRUST_SERVER_CERT"])
def test_missing_database_setting_raises_before_connecting(monkeypatch, use_secrets, setting):
    """Raise DatabaseNotConfigured naming the setting, without trying to connect, when it's missing"""
    connect = database_settings(monkeypatch)
    monkeypatch.delenv(setting)
    use_secrets({"DB_PASSWORD": "fake-db-password"})

    with pytest.raises(DatabaseNotConfigured, match=f"{setting} is missing or blank in the settings file"):
        get_connection()
    assert connect.strings == []

def test_blank_database_setting_raises_before_connecting(monkeypatch, use_secrets):
    """Treat a blank database setting like a missing one"""
    database_settings(monkeypatch)
    monkeypatch.setenv("DB_NAME", "  ")
    use_secrets({"DB_PASSWORD": "fake-db-password"})

    with pytest.raises(DatabaseNotConfigured, match="DB_NAME is missing or blank in the settings file"):
        get_connection()

def test_trust_server_cert_must_be_yes_or_no(monkeypatch, use_secrets):
    """Refuse a DB_TRUST_SERVER_CERT that isn't yes or no (it goes into the connection string unbraced)"""
    database_settings(monkeypatch)
    monkeypatch.setenv("DB_TRUST_SERVER_CERT", "yes;SERVER=prod")
    use_secrets({"DB_PASSWORD": "fake-db-password"})

    with pytest.raises(DatabaseNotConfigured, match="DB_TRUST_SERVER_CERT 'yes;SERVER=prod' isn't one of"):
        get_connection()

def test_good_database_settings_have_no_problems():
    """Report nothing when every DB_* setting is there and DB_TRUST_SERVER_CERT is yes or no (any case)"""
    assert database_setting_problems({**DB_SETTINGS, "DB_TRUST_SERVER_CERT": " No "}) == []

def test_database_setting_problems_name_each_missing_one_and_a_bad_trust_value():
    """Report every missing or blank setting, then a DB_TRUST_SERVER_CERT that isn't yes or no, each once"""
    environ = {"DB_SERVER": "localhost", "DB_NAME": " ", "DB_TRUST_SERVER_CERT": "true"}

    problems = database_setting_problems(environ)

    assert problems == ["DB_NAME is missing or blank in the settings file; the database can't be reached until it's "
                        "set",
                        "DB_USER is missing or blank in the settings file; the database can't be reached until it's "
                        "set",
                        "DB_TRUST_SERVER_CERT 'true' isn't one of ['yes', 'no']; the database can't be reached until "
                        "it's fixed"]

def test_connect_errors_cover_a_missing_password_and_setting():
    """List every error get_connection raises for a database that can't be reached, for callers to catch"""
    assert {pyodbc.Error, MissingSecret, DatabaseNotConfigured} <= set(CONNECT_ERRORS)

def test_missing_password_raises_before_connecting(monkeypatch, use_secrets):
    """Raise MissingSecret without trying to connect when DB_PASSWORD isn't in the secret store"""
    connect = database_settings(monkeypatch)
    use_secrets({})

    with pytest.raises(MissingSecret, match="DB_PASSWORD isn't in"):
        get_connection()
    assert connect.strings == []

def test_password_in_an_environment_variable_is_not_used(monkeypatch, use_secrets):
    """Ignore a DB_PASSWORD environment variable: the password comes only from the secret store"""
    database_settings(monkeypatch)
    monkeypatch.setenv("DB_PASSWORD", "fake-db-password")
    use_secrets({})

    with pytest.raises(MissingSecret, match="DB_PASSWORD isn't in"):
        get_connection()
