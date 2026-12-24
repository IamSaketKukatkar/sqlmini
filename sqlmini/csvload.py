"""Load a CSV file into a new table.

Column types are either given by the caller or worked out from the data:
a column is INTEGER if every non-empty field is a whole number, REAL if every
non-empty field is a number, otherwise TEXT. Fields equal to one of the
"null" markers (by default the empty string) become NULL.
"""

from __future__ import annotations

import csv
import os
import re
from dataclasses import dataclass

from .engine import Database
from .errors import SqlError
from .parser import parse_script
from .values import INT64_MAX, INT64_MIN

_INT = re.compile(r"[+-]?\d+", re.ASCII)
_REAL = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?", re.ASCII)
_NAME_JUNK = re.compile(r"\W+")

DEFAULT_MAX_ROWS = 5_000_000


class CsvError(SqlError):
    """The CSV file could not be loaded."""


@dataclass(slots=True)
class LoadResult:
    table: str
    columns: list[tuple[str, str]]
    rows: int


def parse_column_spec(spec: str) -> list[tuple[str, str]]:
    """Parse ``"id INTEGER, name TEXT"`` with the real SQL parser."""
    statement = parse_script(f"CREATE TABLE t ({spec})")[0]
    return list(statement.columns)


def _clean_names(header: list[str]) -> list[str]:
    """Turn header cells into usable, unique column names."""
    names: list[str] = []
    seen: set[str] = set()
    for i, cell in enumerate(header, 1):
        name = _NAME_JUNK.sub("_", cell.strip()).strip("_") or f"col{i}"
        if name[0].isdigit():
            name = f"c_{name}"
        base = name
        k = 2
        while name.lower() in seen:
            name = f"{base}_{k}"
            k += 1
        seen.add(name.lower())
        names.append(name)
    return names


def _infer(values: list[str | None]) -> str:
    kind = "INTEGER"
    saw_value = False
    for v in values:
        if v is None:
            continue
        saw_value = True
        if kind == "INTEGER":
            if _INT.fullmatch(v) and INT64_MIN <= int(v) <= INT64_MAX:
                continue
            kind = "REAL"
        if not _REAL.fullmatch(v):
            return "TEXT"
    return kind if saw_value else "TEXT"


def read_csv(
    path: str,
    header: bool = True,
    null_values: tuple[str, ...] = ("",),
    delimiter: str = ",",
    max_rows: int = DEFAULT_MAX_ROWS,
) -> tuple[list[str] | None, list[list[str | None]]]:
    """Read a CSV file. Returns (header cells or None, rows with NULLs as None)."""
    if len(delimiter) != 1:
        raise CsvError("the delimiter must be exactly one character")
    if os.path.isdir(path):
        raise CsvError(f"{path} is a folder, not a CSV file")
    names: list[str] | None = None
    rows: list[list[str | None]] = []
    width: int | None = None
    try:
        with open(path, encoding="utf-8-sig", newline="") as handle:
            reader = csv.reader(handle, delimiter=delimiter)
            for record in reader:
                if not record:
                    continue  # blank line
                if header and names is None:
                    names = record
                    width = len(record)
                    continue
                if width is None:
                    width = len(record)
                if len(record) != width:
                    raise CsvError(
                        f"{path}: line {reader.line_num} has {len(record)} field(s), "
                        f"expected {width}"
                    )
                if len(rows) >= max_rows:
                    raise CsvError(f"{path}: more than {max_rows} rows (raise --max-rows)")
                rows.append([None if cell in null_values else cell for cell in record])
    except FileNotFoundError:
        raise CsvError(f"no such file: {path}") from None
    except PermissionError:
        raise CsvError(f"cannot read {path}: permission denied") from None
    except UnicodeDecodeError:
        raise CsvError(f"{path} is not valid UTF-8 text") from None
    except csv.Error as exc:
        raise CsvError(f"{path}: bad CSV ({exc})") from None
    except OSError as exc:
        raise CsvError(f"cannot read {path}: {exc.strerror or exc}") from None
    return names, rows


def load_csv(
    db: Database,
    path: str,
    table: str,
    columns: list[tuple[str, str]] | None = None,
    header: bool = True,
    null_values: tuple[str, ...] = ("",),
    delimiter: str = ",",
    max_rows: int = DEFAULT_MAX_ROWS,
) -> LoadResult:
    """Create ``table`` from the CSV at ``path`` and fill it."""
    names, rows = read_csv(path, header, null_values, delimiter, max_rows)
    width = len(names) if names is not None else (len(rows[0]) if rows else 0)
    if columns is not None:
        if width and len(columns) != width:
            raise CsvError(
                f"{path} has {width} column(s) but {len(columns)} were declared with --columns"
            )
        schema = list(columns)
    else:
        if width == 0:
            raise CsvError(f"{path} is empty, so there are no columns to create")
        col_names = (
            _clean_names(names) if names is not None else [f"c{i}" for i in range(1, width + 1)]
        )
        schema = [(name, _infer([row[i] for row in rows])) for i, name in enumerate(col_names)]
    db.catalog.create_table(table, schema, if_not_exists=False)
    # Values go in as text; the table's column types convert them, exactly as
    # they would for INSERT INTO t VALUES ('12', '3.5', 'x').
    db.insert_rows(table, rows)
    return LoadResult(table, schema, len(rows))
