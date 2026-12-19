"""
tests
The test suite: unit tests run alone, integration tests need SQL Server; runs before conftest and every test module,
so NOCTIS_LOG_DIR points the logs (child processes' too) at a temporary folder before the logger opens them
"""

#Standard Library
import os
from pathlib import Path
import tempfile

#Local Imports
from config.constants import LOG_DIR_VARIABLE

os.environ[LOG_DIR_VARIABLE] = str(Path(tempfile.gettempdir()) / "noctis_test_logs")
