"""The syntax tree: what the parser produces and the planner consumes.

Every node is a frozen dataclass, so two expressions that were written the
same way compare equal. The planner relies on that to match ``GROUP BY a + 1``
with ``SELECT a + 1``.
"""

from __future__ import annotations

from dataclasses import dataclass

# ---------------------------------------------------------------- expressions


@dataclass(frozen=True, slots=True, eq=False)
class Literal:
    value: object  # None, int, float or str

    # Python says 1 == 1.0, but as SQL literals they are different (INTEGER vs
    # REAL), so equality also compares the type.
    def __eq__(self, other: object) -> bool:
        return (
            isinstance(other, Literal)
            and type(self.value) is type(other.value)
            and self.value == other.value
        )

    def __hash__(self) -> int:
        return hash((type(self.value).__name__, self.value))


@dataclass(frozen=True, slots=True)
class Name:
    """A column name as written, not yet looked up: ``price`` or ``t.price``."""

    table: str | None
    column: str


@dataclass(frozen=True, slots=True)
class ColRef:
    """A column after lookup. ``cid`` is unique within one query plan.

    ``affinity`` is the declared type of the underlying table column
    ("INTEGER", "REAL", "TEXT") or None for anything computed. SQLite uses it
    to decide how to convert values before a comparison, and so do we.
    """

    cid: int
    label: str
    affinity: str | None = None


@dataclass(frozen=True, slots=True)
class Unary:
    op: str  # "-", "+" or "NOT"
    operand: object


@dataclass(frozen=True, slots=True)
class Binary:
    op: str  # + - * / %  = != < <= > >=  AND OR
    left: object
    right: object


@dataclass(frozen=True, slots=True)
class IsNull:
    operand: object
    negated: bool = False


@dataclass(frozen=True, slots=True)
class InList:
    operand: object
    items: tuple
    negated: bool = False


@dataclass(frozen=True, slots=True)
class Between:
    operand: object
    low: object
    high: object
    negated: bool = False


@dataclass(frozen=True, slots=True)
class Like:
    operand: object
    pattern: object
    negated: bool = False


@dataclass(frozen=True, slots=True)
class Agg:
    """An aggregate call: COUNT(*), COUNT(x), SUM(DISTINCT x), ..."""

    func: str  # COUNT SUM AVG MIN MAX
    arg: object | None  # None means COUNT(*)
    distinct: bool = False


ARITH_OPS = frozenset("+-*/%")
COMPARE_OPS = frozenset(("=", "!=", "<", "<=", ">", ">="))
AGG_FUNCS = frozenset(("COUNT", "SUM", "AVG", "MIN", "MAX"))


def children(expr: object) -> tuple:
    """The direct sub-expressions of ``expr``."""
    if isinstance(expr, Unary):
        return (expr.operand,)
    if isinstance(expr, Binary):
        return (expr.left, expr.right)
    if isinstance(expr, IsNull):
        return (expr.operand,)
    if isinstance(expr, InList):
        return (expr.operand, *expr.items)
    if isinstance(expr, Between):
        return (expr.operand, expr.low, expr.high)
    if isinstance(expr, Like):
        return (expr.operand, expr.pattern)
    if isinstance(expr, Agg):
        return () if expr.arg is None else (expr.arg,)
    return ()


def rebuild(expr: object, fn) -> object:
    """Return a copy of ``expr`` with ``fn`` applied to each direct child."""
    if isinstance(expr, Unary):
        return Unary(expr.op, fn(expr.operand))
    if isinstance(expr, Binary):
        return Binary(expr.op, fn(expr.left), fn(expr.right))
    if isinstance(expr, IsNull):
        return IsNull(fn(expr.operand), expr.negated)
    if isinstance(expr, InList):
        return InList(fn(expr.operand), tuple(fn(i) for i in expr.items), expr.negated)
    if isinstance(expr, Between):
        return Between(fn(expr.operand), fn(expr.low), fn(expr.high), expr.negated)
    if isinstance(expr, Like):
        return Like(fn(expr.operand), fn(expr.pattern), expr.negated)
    if isinstance(expr, Agg):
        return Agg(expr.func, None if expr.arg is None else fn(expr.arg), expr.distinct)
    return expr


def walk(expr: object):
    """Yield ``expr`` and every expression below it."""
    stack = [expr]
    while stack:
        node = stack.pop()
        yield node
        stack.extend(children(node))


def columns_used(expr: object) -> set[int]:
    """The ids of every column an (already looked-up) expression reads."""
    return {n.cid for n in walk(expr) if isinstance(n, ColRef)}


def contains_agg(expr: object) -> bool:
    return any(isinstance(n, Agg) for n in walk(expr))


def _quote(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def literal_sql(value: object) -> str:
    """Render a value as a SQL literal that parses back to the same value."""
    if value is None:
        return "NULL"
    if isinstance(value, str):
        return _quote(value)
    if isinstance(value, float):
        text = repr(value)
        if "e" in text and "." not in text:
            mantissa, exponent = text.split("e")
            text = f"{mantissa}.0e{exponent}"
        return text
    return str(value)


def to_sql(expr: object) -> str:
    """Render an expression as SQL with every sub-expression in parentheses.

    Full parentheses mean the text means the same thing to any SQL engine,
    whatever its operator precedence. EXPLAIN and the fuzzer both use this.
    """
    if isinstance(expr, Literal):
        return literal_sql(expr.value)
    if isinstance(expr, Name):
        return f"{expr.table}.{expr.column}" if expr.table else expr.column
    if isinstance(expr, ColRef):
        return expr.label
    if isinstance(expr, Unary):
        inner = _wrap(expr.operand)
        return f"NOT {inner}" if expr.op == "NOT" else f"{expr.op}{inner}"
    if isinstance(expr, Binary):
        return f"{_wrap(expr.left)} {expr.op} {_wrap(expr.right)}"
    if isinstance(expr, IsNull):
        return f"{_wrap(expr.operand)} IS {'NOT ' if expr.negated else ''}NULL"
    if isinstance(expr, InList):
        items = ", ".join(to_sql(i) for i in expr.items)
        return f"{_wrap(expr.operand)} {'NOT ' if expr.negated else ''}IN ({items})"
    if isinstance(expr, Between):
        word = "NOT BETWEEN" if expr.negated else "BETWEEN"
        return f"{_wrap(expr.operand)} {word} {_wrap(expr.low)} AND {_wrap(expr.high)}"
    if isinstance(expr, Like):
        word = "NOT LIKE" if expr.negated else "LIKE"
        return f"{_wrap(expr.operand)} {word} {_wrap(expr.pattern)}"
    if isinstance(expr, Agg):
        if expr.arg is None:
            return f"{expr.func}(*)"
        return f"{expr.func}({'DISTINCT ' if expr.distinct else ''}{to_sql(expr.arg)})"
    raise TypeError(f"not an expression: {expr!r}")


def _wrap(expr: object) -> str:
    text = to_sql(expr)
    if isinstance(expr, Literal):
        # A bare negative number after an operator would read as "a - -1": legal,
        # but parentheses are clearer.
        return f"({text})" if text.startswith("-") else text
    if isinstance(expr, Name | ColRef | Agg):
        return text
    return f"({text})"


# Binding strength of each kind of expression, weakest first. This is the same
# table the parser implements; to_sql_minimal uses it to leave out parentheses.
_PREC_OR, _PREC_AND, _PREC_NOT, _PREC_EQ, _PREC_REL, _PREC_ADD, _PREC_MUL, _PREC_UNARY = range(1, 9)
_PREC_ATOM = 9


def precedence(expr: object) -> int:
    if isinstance(expr, Binary):
        if expr.op == "OR":
            return _PREC_OR
        if expr.op == "AND":
            return _PREC_AND
        if expr.op in ("=", "!="):
            return _PREC_EQ
        if expr.op in COMPARE_OPS:
            return _PREC_REL
        return _PREC_ADD if expr.op in "+-" else _PREC_MUL
    if isinstance(expr, Unary):
        return _PREC_NOT if expr.op == "NOT" else _PREC_UNARY
    if isinstance(expr, IsNull | InList | Between | Like):
        return _PREC_EQ
    if isinstance(expr, Literal) and type(expr.value) in (int, float) and expr.value < 0:
        return _PREC_UNARY  # "-5" is read back as unary minus applied to 5
    return _PREC_ATOM


def to_sql_minimal(expr: object) -> str:
    """Render an expression with only the parentheses the grammar requires.

    ``parse(to_sql_minimal(e))`` gives back ``e``. The fuzzer sends some
    queries in this form so that operator precedence itself is compared
    against SQLite, not just evaluation.
    """

    def sub(child: object, minimum: int) -> str:
        text = to_sql_minimal(child)
        return text if precedence(child) >= minimum else f"({text})"

    if isinstance(expr, Unary):
        if expr.op == "NOT":
            return f"NOT {sub(expr.operand, _PREC_NOT)}"
        inner = sub(expr.operand, _PREC_UNARY)
        # "--" starts a comment, so never put two signs side by side
        return f"{expr.op} {inner}" if inner[0] in "+-" else f"{expr.op}{inner}"
    if isinstance(expr, Binary):
        own = precedence(expr)
        return f"{sub(expr.left, own)} {expr.op} {sub(expr.right, own + 1)}"
    if isinstance(expr, IsNull):
        return f"{sub(expr.operand, _PREC_EQ)} IS {'NOT ' if expr.negated else ''}NULL"
    if isinstance(expr, InList):
        items = ", ".join(to_sql_minimal(i) for i in expr.items)
        return f"{sub(expr.operand, _PREC_EQ)} {'NOT ' if expr.negated else ''}IN ({items})"
    if isinstance(expr, Between):
        word = "NOT BETWEEN" if expr.negated else "BETWEEN"
        low, high = sub(expr.low, _PREC_ADD), sub(expr.high, _PREC_ADD)
        return f"{sub(expr.operand, _PREC_EQ)} {word} {low} AND {high}"
    if isinstance(expr, Like):
        word = "NOT LIKE" if expr.negated else "LIKE"
        return f"{sub(expr.operand, _PREC_EQ)} {word} {sub(expr.pattern, _PREC_REL)}"
    if isinstance(expr, Agg) and expr.arg is not None:
        return f"{expr.func}({'DISTINCT ' if expr.distinct else ''}{to_sql_minimal(expr.arg)})"
    return to_sql(expr)


# ----------------------------------------------------------------- statements


@dataclass(frozen=True, slots=True)
class SelectItem:
    expr: object | None  # None means "*" or "t.*"
    alias: str | None = None
    star_table: str | None = None  # set for "t.*"


@dataclass(frozen=True, slots=True)
class TableRef:
    name: str
    alias: str | None = None


@dataclass(frozen=True, slots=True)
class Join:
    kind: str  # "INNER" or "LEFT"
    left: object
    right: object
    on: object | None = None


@dataclass(frozen=True, slots=True)
class OrderItem:
    expr: object
    desc: bool = False


@dataclass(frozen=True, slots=True)
class Select:
    items: tuple
    source: object | None = None  # TableRef, Join, or None for "SELECT 1"
    where: object | None = None
    group_by: tuple = ()
    having: object | None = None
    order_by: tuple = ()
    limit: int | None = None
    offset: int = 0
    distinct: bool = False


@dataclass(frozen=True, slots=True)
class CreateTable:
    name: str
    columns: tuple  # of (name, type)
    if_not_exists: bool = False


@dataclass(frozen=True, slots=True)
class CreateIndex:
    name: str
    table: str
    column: str
    if_not_exists: bool = False


@dataclass(frozen=True, slots=True)
class Insert:
    table: str
    columns: tuple | None
    rows: tuple  # of tuples of expressions


@dataclass(frozen=True, slots=True)
class Explain:
    select: Select
    analyze: bool = False
