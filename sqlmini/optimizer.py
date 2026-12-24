"""The rule-based optimizer. Five rules, applied in this order:

1. **Constant folding** ("fold"): ``2 * 3`` becomes ``6`` once, not once per row.
2. **Predicate pushdown** ("pushdown"): each AND-ed piece of a WHERE / ON
   condition moves as close to the table it talks about as is safe.
3. **Join algorithm** ("hashjoin"): a join with at least one ``left = right``
   condition becomes a hash join; everything else stays a nested loop.
4. **Index selection** ("index"): a filter directly on a table that compares
   an indexed column with a constant becomes an index lookup or range scan.
5. **Projection pruning** ("prune"): scans only produce the columns someone
   reads, and a filter directly on a scan is folded into the scan.

There is no cost model and no table statistics. Each rule fires whenever its
pattern matches. The README is honest about what that leaves on the table.

``bugs`` exists for one purpose: proving the fuzzer works. With
"leftjoin-pushdown" set, rule 2 makes a classic mistake on purpose.
"""

from __future__ import annotations

from . import nodes as n
from . import plan as p
from .evaluator import affinity_of, constant_value
from .values import comparison_coercions, sort_key, truth

ALL_RULES = frozenset(("fold", "pushdown", "prune", "hashjoin", "index"))


def optimize(plan: object, rules: frozenset = ALL_RULES, bugs: frozenset = frozenset()) -> object:
    if "fold" in rules:
        plan = fold_plan(plan)
    if "pushdown" in rules:
        plan = push_down(plan, [], bugs)
    if "hashjoin" in rules:
        choose_join_algorithms(plan)
    if "index" in rules:
        plan = choose_indexes(plan, bugs)
    if "prune" in rules:
        plan = prune(plan, {c.cid for c in plan.output()})
    return plan


# ------------------------------------------------------- 1. constant folding


def fold(expr: object) -> object:
    """Fold constant sub-expressions, bottom-up."""
    if isinstance(expr, n.Literal | n.ColRef | n.Name):
        return expr
    expr = n.rebuild(expr, fold)
    if isinstance(expr, n.Agg):
        return expr
    kids = n.children(expr)
    if all(isinstance(k, n.Literal) for k in kids):
        return n.Literal(constant_value(expr))
    if isinstance(expr, n.Binary) and expr.op in ("AND", "OR"):
        # FALSE AND x is FALSE and TRUE OR x is TRUE whatever x is, even NULL.
        decided = expr.op == "OR"
        for side in (expr.left, expr.right):
            if isinstance(side, n.Literal) and truth(side.value) is decided:
                return n.Literal(1 if decided else 0)
    return expr


def fold_plan(node: object) -> object:
    if isinstance(node, p.Filter):
        node.child = fold_plan(node.child)
        node.pred = fold(node.pred)
        return node
    if isinstance(node, p.Join):
        node.left = fold_plan(node.left)
        node.right = fold_plan(node.right)
        if node.cond is not None:
            node.cond = fold(node.cond)
        return node
    if isinstance(node, p.Aggregate):
        node.child = fold_plan(node.child)
        node.aggs[:] = [(c, fold(a)) for c, a in node.aggs]
        return node
    if isinstance(node, p.Project):
        node.child = fold_plan(node.child)
        node.items = [(c, fold(e)) for c, e in node.items]
        return node
    if isinstance(node, p.Distinct | p.Sort | p.Limit):
        node.child = fold_plan(node.child)
    return node


# ------------------------------------------------------ 2. predicate pushdown


def split_and(expr: object | None) -> list:
    """``a AND b AND c`` as the list [a, b, c]."""
    if expr is None:
        return []
    if isinstance(expr, n.Binary) and expr.op == "AND":
        return split_and(expr.left) + split_and(expr.right)
    return [expr]


def join_and(preds: list) -> object | None:
    result = None
    for pred in preds:
        result = pred if result is None else n.Binary("AND", result, pred)
    return result


def _is_true(expr: object) -> bool:
    return isinstance(expr, n.Literal) and truth(expr.value) is True


def push_down(node: object, preds: list, bugs: frozenset) -> object:
    """Push the conditions in ``preds`` (all must hold) into ``node`` as deep as is safe."""
    if isinstance(node, p.Filter):
        return push_down(node.child, preds + split_and(node.pred), bugs)

    if isinstance(node, p.Join):
        left_ids = {c.cid for c in node.left.output()}
        right_ids = {c.cid for c in node.right.output()}
        to_left: list = []
        to_right: list = []
        stay_above: list = []
        on: list = []
        if node.kind == "INNER":
            # For an inner join, WHERE and ON conditions are interchangeable.
            for pred in preds + split_and(node.cond):
                used = n.columns_used(pred)
                if used and used <= left_ids:
                    to_left.append(pred)
                elif used and used <= right_ids:
                    to_right.append(pred)
                else:
                    on.append(pred)
        else:
            # LEFT JOIN keeps every left row. A WHERE condition on the left side
            # can go down the left. A WHERE condition that reads the right side
            # must stay above the join: it has to see the NULLs the join adds.
            for pred in preds:
                used = n.columns_used(pred)
                if used and used <= left_ids:
                    to_left.append(pred)
                elif "leftjoin-pushdown" in bugs and used and used <= right_ids:
                    to_right.append(pred)  # deliberate bug, see module docstring
                else:
                    stay_above.append(pred)
            # An ON condition that only reads the right side just decides which
            # right rows can match, so it can filter the right input early. One
            # that reads the left side must stay in ON (a left row that fails it
            # is still output, with NULLs).
            for pred in split_and(node.cond):
                used = n.columns_used(pred)
                if used and used <= right_ids:
                    to_right.append(pred)
                else:
                    on.append(pred)
        node.left = push_down(node.left, to_left, bugs)
        node.right = push_down(node.right, to_right, bugs)
        node.cond = join_and([c for c in on if not _is_true(c)])
        return _filter(node, stay_above)

    # Everything else is a barrier: conditions stop here.
    if not isinstance(node, p.Scan | p.OneRow):
        node.child = push_down(node.child, [], bugs)
    return _filter(node, preds)


def _filter(node: object, preds: list) -> object:
    preds = [c for c in preds if not _is_true(c)]
    return p.Filter(node, join_and(preds)) if preds else node


# ----------------------------------------------------- 5. projection pruning


def prune(node: object, needed: set[int]) -> object:
    """Make every scan produce only the columns that are read above it.

    A filter sitting directly on a scan is folded into the scan itself: the
    scan checks the condition on the stored row and only then builds the
    (narrower) output row. Without that, a column used only by the filter
    would have to be carried out of the scan just to be thrown away.
    """
    if isinstance(node, p.Scan):
        node.cols = [c for c in node.cols if c.cid in needed]
    elif isinstance(node, p.Filter):
        if isinstance(node.child, p.Scan) and node.child.filter is None:
            scan = node.child
            scan.filter = node.pred
            scan.cols = [c for c in scan.cols if c.cid in needed]
            return scan
        node.child = prune(node.child, needed | n.columns_used(node.pred))
    elif isinstance(node, p.Join):
        if node.cond is not None:
            needed = needed | n.columns_used(node.cond)
        node.left = prune(node.left, needed)
        node.right = prune(node.right, needed)
    elif isinstance(node, p.Aggregate):
        used: set[int] = set()
        for _, e in node.groups:
            used |= n.columns_used(e)
        for _, a in node.aggs:
            used |= n.columns_used(a)
        node.child = prune(node.child, used)
    elif isinstance(node, p.Project):
        used = set()
        for _, e in node.items:
            used |= n.columns_used(e)
        node.child = prune(node.child, used)
    elif isinstance(node, p.Sort):
        used = set(needed)
        for e, _ in node.keys:
            used |= n.columns_used(e)
        node.child = prune(node.child, used)
    elif isinstance(node, p.Distinct | p.Limit):
        node.child = prune(node.child, needed)
    return node


# ------------------------------------------------------- 3. join algorithm


def choose_join_algorithms(node: object) -> None:
    for child in node.inputs():
        choose_join_algorithms(child)
    if not isinstance(node, p.Join) or node.cond is None:
        return
    left_ids = {c.cid for c in node.left.output()}
    right_ids = {c.cid for c in node.right.output()}
    left_keys, right_keys, rest = [], [], []
    for pred in split_and(node.cond):
        if isinstance(pred, n.Binary) and pred.op == "=":
            a_used = n.columns_used(pred.left)
            b_used = n.columns_used(pred.right)
            if a_used and b_used:
                if a_used <= left_ids and b_used <= right_ids:
                    left_keys.append(pred.left)
                    right_keys.append(pred.right)
                    continue
                if a_used <= right_ids and b_used <= left_ids:
                    left_keys.append(pred.right)
                    right_keys.append(pred.left)
                    continue
        rest.append(pred)
    if left_keys:
        node.algo = "hash"
        node.left_keys = left_keys
        node.right_keys = right_keys
        node.residual = join_and(rest)


# -------------------------------------------------------- 4. index selection


def choose_indexes(node: object, bugs: frozenset) -> object:
    if isinstance(node, p.Filter) and isinstance(node.child, p.Scan):
        return _index_filter(node, bugs)
    if isinstance(node, p.Join):
        node.left = choose_indexes(node.left, bugs)
        node.right = choose_indexes(node.right, bugs)
    elif not isinstance(node, p.Scan | p.OneRow):
        node.child = choose_indexes(node.child, bugs)
    return node


def _column_vs_constant(pred: object, scan: p.Scan):
    """If ``pred`` is ``indexed_column op constant``, return (index, op, value)."""
    if not (isinstance(pred, n.Binary) and pred.op in ("=", "<", "<=", ">", ">=")):
        return None
    flipped = {"=": "=", "<": ">", "<=": ">=", ">": "<", ">=": "<="}
    for col, lit, op in (
        (pred.left, pred.right, pred.op),
        (pred.right, pred.left, flipped[pred.op]),
    ):
        if isinstance(col, n.ColRef) and isinstance(lit, n.Literal) and lit.value is not None:
            index = _index_for(scan, col)
            if index is not None:
                return index, op, _coerce(col, lit.value)
    return None


def _index_for(scan: p.Scan, col: n.ColRef):
    for c in scan.cols:
        if c.cid == col.cid:
            return scan.table.index_on(c.position)
    return None


def _coerce(col: n.ColRef, value: object) -> object:
    """Convert a constant the same way the comparison itself would."""
    _, convert = comparison_coercions(affinity_of(col), None)
    return convert(value) if convert else value


def _index_filter(node: p.Filter, bugs: frozenset) -> object:
    """Try to answer part of a filter with an index. Preference: = then IN then range."""
    scan: p.Scan = node.child
    preds = split_and(node.pred)
    access = None
    used: list = []

    # equality
    for pred in preds:
        hit = _column_vs_constant(pred, scan)
        if hit and hit[1] == "=":
            access = p.IndexAccess(hit[0], "eq", keys=[hit[2]], text=n.to_sql(pred))
            used = [pred]
            break

    # IN (constant list)
    if access is None:
        for pred in preds:
            if (
                isinstance(pred, n.InList)
                and not pred.negated
                and isinstance(pred.operand, n.ColRef)
                and all(isinstance(i, n.Literal) for i in pred.items)
            ):
                index = _index_for(scan, pred.operand)
                if index is None:
                    continue
                keys: dict = {}
                for item in pred.items:
                    if item.value is not None:  # x = NULL never matches
                        v = _coerce(pred.operand, item.value)
                        keys.setdefault(sort_key(v), v)  # 1 and 1.0 are one key
                access = p.IndexAccess(index, "in", keys=list(keys.values()), text=n.to_sql(pred))
                used = [pred]
                break

    # range: gather every bound on the first indexed column that has one
    if access is None:
        bounds: list = []  # (pred, index, op, value)
        for pred in preds:
            if isinstance(pred, n.Between) and not pred.negated:
                lo = _column_vs_constant(n.Binary(">=", pred.operand, pred.low), scan)
                hi = _column_vs_constant(n.Binary("<=", pred.operand, pred.high), scan)
                if lo and hi and isinstance(pred.operand, n.ColRef):
                    bounds.append((pred, lo[0], ">=", lo[2]))
                    bounds.append((pred, hi[0], "<=", hi[2]))
                continue
            hit = _column_vs_constant(pred, scan)
            if hit:
                bounds.append((pred, *hit))
        if bounds:
            index = bounds[0][1]
            access = p.IndexAccess(index, "range")
            for pred, idx, op, value in bounds:
                if idx is not index:
                    continue
                key = sort_key(value)
                if op in (">", ">="):
                    inclusive = op == ">="
                    if access.low is None or (key, not inclusive) > (
                        sort_key(access.low),
                        not access.low_inclusive,
                    ):
                        access.low, access.low_inclusive = value, inclusive
                else:
                    inclusive = op == "<="
                    if access.high is None or (key, inclusive) < (
                        sort_key(access.high),
                        access.high_inclusive,
                    ):
                        access.high, access.high_inclusive = value, inclusive
                if pred not in used:
                    used.append(pred)
            access.text = n.to_sql(join_and(used))
            if "index-bound" in bugs:
                access.low_inclusive = access.high_inclusive = True  # deliberate bug

    if access is None:
        return node
    scan.access = access
    rest = [pred for pred in preds if not any(pred is u for u in used)]
    return p.Filter(scan, join_and(rest)) if rest else scan
