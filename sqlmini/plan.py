"""Query plan nodes and the EXPLAIN printer.

The planner builds a tree of these nodes straight from the syntax tree. The
optimizer then rewrites the tree and fills in the *physical* choices: which
join algorithm (``Join.algo``) and whether a scan goes through an index
(``Scan.access``). The executor turns the finished tree into iterators.

Columns are tracked by id, not by position. Each node can say which column
ids it outputs, in order; expressions refer to ids. Positions are only worked
out at the very end, which is what makes it safe for the optimizer to move
filters around and drop unused columns.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .catalog import Index, Table
from .nodes import Agg, to_sql


@dataclass(frozen=True, slots=True)
class Col:
    """One output column of a plan node."""

    cid: int
    name: str  # column name shown to the user
    label: str  # name used in EXPLAIN, for example "r.airline_id"
    affinity: str | None = None
    position: int = -1  # for scan columns: position in the stored row


@dataclass(slots=True)
class IndexAccess:
    """How a scan uses an index: one of equality, IN-list, or a range."""

    index: Index
    kind: str  # "eq", "in" or "range"
    keys: list = field(default_factory=list)  # values for "eq" / "in"
    low: object = None
    high: object = None
    low_inclusive: bool = True
    high_inclusive: bool = True
    text: str = ""  # the condition as shown by EXPLAIN


@dataclass(slots=True)
class OneRow:
    """Source for a SELECT without FROM: exactly one row with no columns."""

    stats: object = None

    def output(self) -> list[Col]:
        return []

    def inputs(self) -> list:
        return []


@dataclass(slots=True)
class Scan:
    table: Table
    alias: str
    cols: list[Col]  # the columns this scan outputs (the optimizer may shorten it)
    all_cols: list[Col] = field(default_factory=list)  # every column of the table
    access: IndexAccess | None = None
    filter: object | None = None  # condition checked on the stored row, before output
    stats: object = None

    def output(self) -> list[Col]:
        return self.cols

    def inputs(self) -> list:
        return []


@dataclass(slots=True)
class Filter:
    child: object
    pred: object
    stats: object = None

    def output(self) -> list[Col]:
        return self.child.output()

    def inputs(self) -> list:
        return [self.child]


@dataclass(slots=True)
class Join:
    kind: str  # "INNER" or "LEFT"
    left: object
    right: object
    cond: object | None
    algo: str = "nested"  # "nested" or "hash"
    left_keys: list = field(default_factory=list)  # hash join: key expressions per side
    right_keys: list = field(default_factory=list)
    residual: object | None = None  # hash join: extra condition checked on each match
    stats: object = None

    def output(self) -> list[Col]:
        return self.left.output() + self.right.output()

    def inputs(self) -> list:
        return [self.left, self.right]


@dataclass(slots=True)
class Aggregate:
    child: object
    groups: list  # of (Col, expression)
    aggs: list  # of (Col, Agg)
    stats: object = None

    def output(self) -> list[Col]:
        return [c for c, _ in self.groups] + [c for c, _ in self.aggs]

    def inputs(self) -> list:
        return [self.child]


@dataclass(slots=True)
class Project:
    child: object
    items: list  # of (Col, expression)
    stats: object = None

    def output(self) -> list[Col]:
        return [c for c, _ in self.items]

    def inputs(self) -> list:
        return [self.child]


@dataclass(slots=True)
class Distinct:
    child: object
    stats: object = None

    def output(self) -> list[Col]:
        return self.child.output()

    def inputs(self) -> list:
        return [self.child]


@dataclass(slots=True)
class Sort:
    child: object
    keys: list  # of (expression, descending)
    stats: object = None

    def output(self) -> list[Col]:
        return self.child.output()

    def inputs(self) -> list:
        return [self.child]


@dataclass(slots=True)
class Limit:
    child: object
    limit: int | None
    offset: int = 0
    stats: object = None

    def output(self) -> list[Col]:
        return self.child.output()

    def inputs(self) -> list:
        return [self.child]


def describe(node: object) -> str:
    """One line of EXPLAIN output for a node."""
    if isinstance(node, OneRow):
        return "OneRow"
    if isinstance(node, Scan):
        name = node.table.name
        if node.alias.lower() != name.lower():
            name += f" AS {node.alias}"
        if node.access is not None:
            head = f"IndexScan {name} USING {node.access.index.name} ({node.access.text})"
        else:
            head = f"SeqScan {name}"
        if len(node.cols) < len(node.table.columns):
            head += " cols=[" + ", ".join(c.name for c in node.cols) + "]"
        if node.filter is not None:
            head += f" FILTER {to_sql(node.filter)}"
        return head
    if isinstance(node, Filter):
        return f"Filter {to_sql(node.pred)}"
    if isinstance(node, Join):
        if node.algo == "hash":
            pairs = " AND ".join(
                f"{to_sql(a)} = {to_sql(b)}"
                for a, b in zip(node.left_keys, node.right_keys, strict=True)
            )
            text = f"HashJoin {node.kind} ON {pairs}"
            if node.residual is not None:
                text += f" RESIDUAL {to_sql(node.residual)}"
            return text
        if node.cond is None:
            return f"NestedLoopJoin {node.kind} (no condition)"
        return f"NestedLoopJoin {node.kind} ON {to_sql(node.cond)}"
    if isinstance(node, Aggregate):
        parts = []
        if node.groups:
            parts.append("GROUP BY [" + ", ".join(to_sql(e) for _, e in node.groups) + "]")
        if node.aggs:
            parts.append("COMPUTE [" + ", ".join(to_sql(a) for _, a in node.aggs) + "]")
        return "HashAggregate " + " ".join(parts) if parts else "HashAggregate"
    if isinstance(node, Project):
        return "Project [" + ", ".join(to_sql(e) for _, e in node.items) + "]"
    if isinstance(node, Distinct):
        return "Distinct"
    if isinstance(node, Sort):
        keys = ", ".join(to_sql(e) + (" DESC" if desc else "") for e, desc in node.keys)
        return f"Sort [{keys}]"
    if isinstance(node, Limit):
        text = "Limit " + ("ALL" if node.limit is None else str(node.limit))
        return text + (f" OFFSET {node.offset}" if node.offset else "")
    raise TypeError(f"not a plan node: {node!r}")


def explain_lines(node: object, analyze: bool = False, depth: int = 0) -> list[str]:
    """The plan as indented text, root first; children are indented under parents."""
    line = "  " * depth + describe(node)
    if analyze and node.stats is not None:
        line += f"  (rows={node.stats.rows_out})"
    lines = [line]
    for child in node.inputs():
        lines.extend(explain_lines(child, analyze, depth + 1))
    return lines


__all__ = [
    "Agg",
    "Aggregate",
    "Col",
    "Distinct",
    "Filter",
    "IndexAccess",
    "Join",
    "Limit",
    "OneRow",
    "Project",
    "Scan",
    "Sort",
    "describe",
    "explain_lines",
]
