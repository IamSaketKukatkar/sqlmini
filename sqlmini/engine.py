"""The public face of sqlmini: a ``Database`` you send SQL to.

    db = Database()
    db.execute("CREATE TABLE t (a INTEGER, b TEXT)")
    db.execute("INSERT INTO t VALUES (1, 'x'), (2, 'y')")
    result = db.execute("SELECT b FROM t WHERE a > 1")
    result.columns   # ['b']
    result.rows      # [('y',)]

A SELECT goes through the whole pipeline:

    text -> lexer -> parser -> planner -> optimizer -> executor -> rows
"""

from __future__ import annotations

from dataclasses import dataclass, field

from . import nodes as n
from .btree import DEFAULT_ORDER
from .catalog import Catalog
from .errors import PlanError, SqlError
from .evaluator import constant_value
from .executor import build
from .optimizer import ALL_RULES, optimize
from .parser import parse_script
from .plan import explain_lines
from .planner import Planner

KNOWN_BUGS = frozenset(("null-compare", "floor-div", "leftjoin-pushdown", "index-bound"))


@dataclass(slots=True)
class Result:
    """What one statement returned."""

    columns: list[str] = field(default_factory=list)
    rows: list[tuple] = field(default_factory=list)
    message: str = ""  # for statements that return no rows, e.g. "3 rows inserted"

    @property
    def is_query(self) -> bool:
        return bool(self.columns)


class Database:
    """An in-memory database.

    ``optimize=False`` runs the planner's naive plan as it is. ``rules`` picks
    individual optimizer rules (see ``optimizer.ALL_RULES``). ``bugs`` turns on
    deliberate mistakes and exists only so tests can prove the fuzzer notices.
    ``index_order`` is the maximum number of keys in one B+tree node.
    """

    def __init__(
        self,
        optimize: bool = True,
        rules: frozenset | None = None,
        bugs: frozenset = frozenset(),
        index_order: int = DEFAULT_ORDER,
    ) -> None:
        unknown = set(bugs) - KNOWN_BUGS
        if unknown:
            raise ValueError(f"unknown bug name(s): {', '.join(sorted(unknown))}")
        if rules is not None and set(rules) - ALL_RULES:
            raise ValueError(f"unknown rule name(s): {', '.join(sorted(set(rules) - ALL_RULES))}")
        self.catalog = Catalog(index_order)
        self.rules = (ALL_RULES if rules is None else frozenset(rules)) if optimize else frozenset()
        self.bugs = frozenset(bugs)

    # ----------------------------------------------------------- running

    def execute(self, sql: str) -> Result:
        """Run exactly one statement."""
        statements = self.parse(sql)
        if len(statements) != 1:
            raise SqlError(f"expected exactly one statement, got {len(statements)}")
        return self.run_statement(statements[0])

    def execute_script(self, sql: str) -> list[Result]:
        """Run every statement in ``sql`` (separated by semicolons), in order."""
        return [self.run_statement(s) for s in self.parse(sql)]

    @staticmethod
    def parse(sql: str) -> list:
        """Parse a script into statements (without running anything)."""
        try:
            return parse_script(sql)
        except RecursionError:
            raise SqlError("statement is too deeply nested") from None

    def run_statement(self, stmt: object) -> Result:
        try:
            return self._run(stmt)
        except RecursionError:
            raise SqlError("expression is too long or too deeply nested") from None

    def _run(self, stmt: object) -> Result:
        if isinstance(stmt, n.Select):
            plan, names = self.plan(stmt)
            return Result(names, list(build(plan, self.bugs)))
        if isinstance(stmt, n.Explain):
            plan, _ = self.plan(stmt.select)
            if stmt.analyze:
                for _ in build(plan, self.bugs, analyze=True):
                    pass
            return Result(["plan"], [(line,) for line in explain_lines(plan, stmt.analyze)])
        if isinstance(stmt, n.CreateTable):
            self.catalog.create_table(stmt.name, list(stmt.columns), stmt.if_not_exists)
            return Result(message=f"table {stmt.name} created")
        if isinstance(stmt, n.CreateIndex):
            self.catalog.create_index(stmt.name, stmt.table, stmt.column, stmt.if_not_exists)
            return Result(message=f"index {stmt.name} created")
        if isinstance(stmt, n.Insert):
            count = self._insert(stmt)
            return Result(message=f"{count} row{'s' if count != 1 else ''} inserted")
        raise TypeError(f"not a statement: {stmt!r}")

    def plan(self, select: n.Select) -> tuple[object, list[str]]:
        """Plan and optimize a SELECT. Returns (plan tree, output column names)."""
        plan, names = Planner(self.catalog).plan_select(select)
        if self.rules or self.bugs:
            plan = optimize(plan, self.rules, self.bugs)
        return plan, names

    def explain(self, sql: str, analyze: bool = False) -> str:
        """The plan for one SELECT, as indented text."""
        statements = self.parse(sql)
        if len(statements) != 1:
            raise SqlError(f"expected exactly one statement, got {len(statements)}")
        stmt = statements[0]
        if isinstance(stmt, n.Explain):
            stmt, analyze = stmt.select, analyze or stmt.analyze
        if not isinstance(stmt, n.Select):
            raise SqlError("EXPLAIN only works on SELECT")
        result = self.run_statement(n.Explain(stmt, analyze))
        return "\n".join(row[0] for row in result.rows)

    # --------------------------------------------------------- inserting

    def _insert(self, stmt: n.Insert) -> int:
        table = self.catalog.table(stmt.table)
        width = len(table.columns)
        if stmt.columns is None:
            positions = list(range(width))
        else:
            positions = [table.column_position(c) for c in stmt.columns]
            if len(set(positions)) != len(positions):
                raise PlanError("a column is listed twice in INSERT")
        rows = []
        for exprs in stmt.rows:
            if len(exprs) != len(positions):
                raise PlanError(
                    f"table {table.name} expects {len(positions)} value(s) per row "
                    f"but a row has {len(exprs)}"
                )
            row: list = [None] * width
            for position, expr in zip(positions, exprs, strict=True):
                for node in n.walk(expr):
                    if isinstance(node, n.Name):
                        raise PlanError(
                            f"INSERT values must be constants, found column {n.to_sql(node)}"
                        )
                    if isinstance(node, n.Agg):
                        raise PlanError("INSERT values must be constants, found an aggregate")
                row[position] = constant_value(expr)
            rows.append(tuple(row))
        # Only touch the table once every row has been checked: all or nothing.
        for row in rows:
            table.insert(row)
        return len(rows)

    def insert_rows(self, table_name: str, rows) -> int:
        """Bulk-load already-parsed rows (used by the CSV loader)."""
        table = self.catalog.table(table_name)
        width = len(table.columns)
        count = 0
        for row in rows:
            if len(row) != width:
                raise PlanError(
                    f"table {table.name} expects {width} value(s) per row but a row has {len(row)}"
                )
            table.insert(tuple(row))
            count += 1
        return count
