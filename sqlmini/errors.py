"""Errors that sqlmini reports to the user.

Every expected failure (bad SQL, unknown table, wrong number of values) is a
``SqlError``. The CLI prints its message as one line and never a traceback.
"""

from __future__ import annotations


class SqlError(Exception):
    """Base class for every error caused by the SQL the user gave us."""


class ParseError(SqlError):
    """The text is not valid SQL in the subset sqlmini understands."""

    def __init__(self, message: str, line: int = 0, col: int = 0) -> None:
        where = f" (line {line}, column {col})" if line else ""
        super().__init__(f"{message}{where}")
        self.line = line
        self.col = col


class PlanError(SqlError):
    """The SQL parsed, but refers to something that does not exist or is not allowed."""


class ExecError(SqlError):
    """The statement failed while running (for example integer overflow in SUM)."""
