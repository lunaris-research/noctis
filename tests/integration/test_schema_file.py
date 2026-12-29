"""
test_schema_file.py
Integration tests that sql/schema.sql, the one-file build in the README, has every table and column the migrations
build, and reads with row versioning like them
"""

#Standard Library
import re
from pathlib import Path

SCHEMA = Path(__file__).resolve().parents[2] / "sql" / "schema.sql"
TABLE = re.compile(r"CREATE TABLE (\w+)\s*\((.*?)\n\);", re.S)
COLUMN = re.compile(r"^\s+\[?(\w+)\]?\s+[A-Z]", re.M)

def schema_file_columns() -> set:
    """Return (table, column) for each column sql/schema.sql creates"""
    found = set()
    for table, body in TABLE.findall(SCHEMA.read_text(encoding="utf-8")):
        found |= {(table, column) for column in COLUMN.findall(body) if column.upper() != "CONSTRAINT"}
    return found

def test_schema_file_has_every_column_the_migrations_build(admin_conn):
    """Keep sql/schema.sql in step with the migrations, column for column"""
    cursor = admin_conn.cursor()
    cursor.execute("SELECT c.TABLE_NAME, c.COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS c "
                   "JOIN INFORMATION_SCHEMA.TABLES t "
                   "ON t.TABLE_NAME = c.TABLE_NAME AND t.TABLE_SCHEMA = c.TABLE_SCHEMA "
                   "WHERE t.TABLE_TYPE = 'BASE TABLE' AND c.TABLE_SCHEMA = 'dbo'")
    built = {(table, column) for table, column in cursor.fetchall()}

    assert sorted(built - schema_file_columns()) == []

def test_schema_file_turns_row_versioning_on():
    """Build a new database that reads with row versioning, as migration 027 sets and Azure SQL has by default"""
    assert "SET READ_COMMITTED_SNAPSHOT ON" in SCHEMA.read_text(encoding="utf-8")

def test_row_versioning_migration_fails_instead_of_waiting_for_other_connections():
    """Stop the row-versioning migration with an error when another connection is open, never hang on it"""
    migration = SCHEMA.parent / "migrations" / "027_read_committed_snapshot.sql"

    assert "SET READ_COMMITTED_SNAPSHOT ON WITH NO_WAIT" in migration.read_text(encoding="utf-8")
