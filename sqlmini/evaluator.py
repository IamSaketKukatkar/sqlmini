"""Turns an expression tree into a plain Python function ``row -> value``.

Compiling once and then calling the function per row is much faster than
walking the tree for every row. All of SQL's three-valued logic lives here:

* A comparison or arithmetic with NULL gives NULL.
* ``AND`` / ``OR`` follow the truth tables with "unknown": ``FALSE AND NULL``
  is FALSE, ``TRUE AND NULL`` is NULL, ``TRUE OR NULL`` is TRUE.
* ``x IN (1, NULL)`` is TRUE if x is 1, otherwise NULL (never FALSE).
* A WHERE / ON / HAVING condition keeps a row only when it is TRUE; NULL
  drops the row just like FALSE does.
"""

from __future__ import annotations

from collections.abc import Callable
from operator import itemgetter

from . import nodes as n
from .errors import PlanError
from .values import arith, compare, comparison_coercions, like, negate, sort_key, truth

RowFn = Callable[[tuple], object]

# For each comparison operator: which results of compare() make it true.
_ACCEPT = {
    "=": (0,),
    "!=": (-1, 1),
    "<": (-1,),
    "<=": (-1, 0),
    ">": (1,),
    ">=": (0, 1),
}


def affinity_of(expr: object) -> str | None:
    """Only a bare column has an affinity; anything computed has none."""
    return expr.affinity if isinstance(expr, n.ColRef) else None


def compile_expr(expr: object, slots: dict[int, int], bugs: frozenset = frozenset()) -> RowFn:
    """Compile ``expr``. ``slots`` maps a column id to its position in the row."""
    if isinstance(expr, n.Literal):
        value = expr.value
        return lambda row: value
    if isinstance(expr, n.ColRef):
        return itemgetter(slots[expr.cid])
    if isinstance(expr, n.Unary):
        f = compile_expr(expr.operand, slots, bugs)
        if expr.op == "+":
            return f
        if expr.op == "-":
            return lambda row: negate(f(row))

        def not_(row: tuple) -> object:
            t = truth(f(row))
            return None if t is None else 0 if t else 1

        return not_
    if isinstance(expr, n.Binary):
        if expr.op in _ACCEPT:
            return _compile_compare(expr, slots, bugs)
        f = compile_expr(expr.left, slots, bugs)
        g = compile_expr(expr.right, slots, bugs)
        if expr.op == "AND":

            def and_(row: tuple) -> object:
                left = truth(f(row))
                if left is False:
                    return 0
                right = truth(g(row))
                if right is False:
                    return 0
                return None if left is None or right is None else 1

            return and_
        if expr.op == "OR":

            def or_(row: tuple) -> object:
                left = truth(f(row))
                if left is True:
                    return 1
                right = truth(g(row))
                if right is True:
                    return 1
                return None if left is None or right is None else 0

            return or_
        op = expr.op
        floor_bug = "floor-div" in bugs
        return lambda row: arith(op, f(row), g(row), floor_bug)
    if isinstance(expr, n.IsNull):
        f = compile_expr(expr.operand, slots, bugs)
        if expr.negated:
            return lambda row: 0 if f(row) is None else 1
        return lambda row: 1 if f(row) is None else 0
    if isinstance(expr, n.Between):
        # a BETWEEN x AND y  is exactly  a >= x AND a <= y
        both = n.Binary(
            "AND",
            n.Binary(">=", expr.operand, expr.low),
            n.Binary("<=", expr.operand, expr.high),
        )
        return compile_expr(n.Unary("NOT", both) if expr.negated else both, slots, bugs)
    if isinstance(expr, n.InList):
        return _compile_in(expr, slots, bugs)
    if isinstance(expr, n.Like):
        f = compile_expr(expr.operand, slots, bugs)
        g = compile_expr(expr.pattern, slots, bugs)
        if expr.negated:

            def not_like(row: tuple) -> object:
                r = like(f(row), g(row))
                return None if r is None else 1 - r

            return not_like
        return lambda row: like(f(row), g(row))
    if isinstance(expr, n.Agg):
        raise PlanError(f"{expr.func}() cannot be used here")
    if isinstance(expr, n.Name):
        raise PlanError(f"column {n.to_sql(expr)} was never looked up")
    raise TypeError(f"not an expression: {expr!r}")


def _compile_compare(expr: n.Binary, slots: dict[int, int], bugs: frozenset) -> RowFn:
    f = compile_expr(expr.left, slots, bugs)
    g = compile_expr(expr.right, slots, bugs)
    convert_left, convert_right = comparison_coercions(
        affinity_of(expr.left), affinity_of(expr.right)
    )
    accept = _ACCEPT[expr.op]
    null_result = 0 if "null-compare" in bugs else None

    def cmp_(row: tuple) -> object:
        a = f(row)
        b = g(row)
        if a is None or b is None:
            return null_result
        if convert_left is not None:
            a = convert_left(a)
        if convert_right is not None:
            b = convert_right(b)
        return 1 if compare(a, b) in accept else 0

    return cmp_


def _compile_in(expr: n.InList, slots: dict[int, int], bugs: frozenset) -> RowFn:
    f = compile_expr(expr.operand, slots, bugs)
    # "a IN (x, y)" means "a = +x OR a = +y": only a's affinity matters.
    _, convert_item = comparison_coercions(affinity_of(expr.operand), None)
    negated = expr.negated

    def finish(found: bool, saw_null: bool) -> object:
        if found:
            return 0 if negated else 1
        if saw_null:
            return None
        return 1 if negated else 0

    if all(isinstance(i, n.Literal) for i in expr.items):
        # Constant list: convert once and probe a set.
        keys = set()
        list_has_null = False
        for item in expr.items:
            v = item.value
            if v is None:
                list_has_null = True
                continue
            keys.add(sort_key(convert_item(v) if convert_item else v))

        def in_const(row: tuple) -> object:
            a = f(row)
            if a is None:
                return None
            return finish(sort_key(a) in keys, list_has_null)

        return in_const

    item_fns = [compile_expr(i, slots, bugs) for i in expr.items]

    def in_(row: tuple) -> object:
        a = f(row)
        if a is None:
            return None
        saw_null = False
        for fn in item_fns:
            b = fn(row)
            if b is None:
                saw_null = True
                continue
            if convert_item is not None:
                b = convert_item(b)
            if compare(a, b) == 0:
                return finish(True, saw_null)
        return finish(False, saw_null)

    return in_


def compile_predicate(expr: object, slots: dict[int, int], bugs: frozenset = frozenset()):
    """Like compile_expr, but returns a plain bool: True only if the condition is TRUE."""
    f = compile_expr(expr, slots, bugs)
    return lambda row: truth(f(row)) is True


def constant_value(expr: object) -> object:
    """Evaluate an expression that reads no columns."""
    return compile_expr(expr, {})(())
