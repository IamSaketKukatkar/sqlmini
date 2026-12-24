"""sqlmini: a small in-memory SQL query engine, checked against SQLite."""

from .engine import Database, Result
from .errors import SqlError

__version__ = "0.1.0"

__all__ = ["Database", "Result", "SqlError", "__version__"]
