"""Tables, indexes and the catalog that holds them. Everything lives in memory.

A table is a list of rows; a row is a tuple with one value per column. A
row's position in the list is its row number, which is what indexes store.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .btree import DEFAULT_ORDER, BPlusTree
from .errors import PlanError
from .values import column_affinity, sort_key


@dataclass(slots=True)
class Index:
    name: str
    table: str
    column: str
    position: int  # which column of the table
    tree: BPlusTree = field(default_factory=BPlusTree)

    def add(self, value: object, row_number: int) -> None:
        if value is not None:  # NULLs are not indexed; no lookup can match them
            self.tree.insert(sort_key(value), row_number)


@dataclass(slots=True)
class Table:
    name: str
    columns: list[str]
    types: list[str]  # "INTEGER", "REAL" or "TEXT" per column
    rows: list[tuple] = field(default_factory=list)
    indexes: list[Index] = field(default_factory=list)

    def column_position(self, column: str) -> int:
        wanted = column.lower()
        for i, name in enumerate(self.columns):
            if name.lower() == wanted:
                return i
        raise PlanError(f"table '{self.name}' has no column '{column}'")

    def insert(self, values: tuple) -> None:
        """Store one row, converting each value to its column's declared type."""
        row = tuple(column_affinity(v, t) for v, t in zip(values, self.types, strict=True))
        row_number = len(self.rows)
        self.rows.append(row)
        for index in self.indexes:
            index.add(row[index.position], row_number)

    def index_on(self, position: int) -> Index | None:
        for index in self.indexes:
            if index.position == position:
                return index
        return None


class Catalog:
    def __init__(self, index_order: int = DEFAULT_ORDER) -> None:
        self.tables: dict[str, Table] = {}
        self.indexes: dict[str, Index] = {}
        self.index_order = index_order  # max keys per B+tree node

    def table(self, name: str) -> Table:
        table = self.tables.get(name.lower())
        if table is None:
            raise PlanError(f"no such table: {name}")
        return table

    def create_table(self, name: str, columns: list[tuple[str, str]], if_not_exists: bool) -> None:
        key = name.lower()
        if key in self.tables:
            if if_not_exists:
                return
            raise PlanError(f"table '{name}' already exists")
        if key in self.indexes:
            raise PlanError(f"there is already an index named '{name}'")
        self.tables[key] = Table(name, [c for c, _ in columns], [t for _, t in columns])

    def create_index(self, name: str, table_name: str, column: str, if_not_exists: bool) -> None:
        key = name.lower()
        if key in self.indexes:
            if if_not_exists:
                return
            raise PlanError(f"index '{name}' already exists")
        if key in self.tables:
            raise PlanError(f"there is already a table named '{name}'")
        table = self.table(table_name)
        position = table.column_position(column)
        tree = BPlusTree(self.index_order)
        index = Index(name, table.name, table.columns[position], position, tree)
        for row_number, row in enumerate(table.rows):
            index.add(row[position], row_number)
        table.indexes.append(index)
        self.indexes[key] = index
