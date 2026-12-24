"""The executor: Volcano-style iterators.

Every operator has the same three methods, as in Graefe's Volcano paper:

    open()   get ready (and open the inputs)
    next()   return the next row, or None when there are no more
    close()  release whatever open() set up

A query is a tree of operators. The caller pulls rows from the root with
next(); the root pulls from its inputs, and so on down to the scans. Rows
flow up one at a time, so a LIMIT 10 on top of a big scan stops the scan
after ten rows. Operators that must see all their input before producing
anything (sort, hash aggregate, the build side of a hash join) do that work
in open().

``build`` converts a plan tree into an operator tree. This is also where
column ids are finally turned into row positions.
"""

from __future__ import annotations

from operator import itemgetter

from . import nodes as n
from . import plan as p
from .errors import ExecError
from .evaluator import affinity_of, compile_expr, compile_predicate
from .values import (
    INT64_MAX,
    INT64_MIN,
    compare,
    comparison_coercions,
    integer_text,
    sort_key,
    to_number,
)


class Operator:
    def open(self) -> None:
        raise NotImplementedError

    def next(self) -> tuple | None:
        raise NotImplementedError

    def close(self) -> None:
        pass

    def __iter__(self):
        """Convenience: open, yield every row, close."""
        self.open()
        try:
            while (row := self.next()) is not None:
                yield row
        finally:
            self.close()


class OneRowOp(Operator):
    def open(self) -> None:
        self.done = False

    def next(self) -> tuple | None:
        if self.done:
            return None
        self.done = True
        return ()


def _picker(positions: list[int], width: int):
    """A function that cuts a stored row down to the wanted columns (None = keep as is)."""
    if positions == list(range(width)):
        return None
    if not positions:
        return lambda row: ()
    if len(positions) == 1:
        only = positions[0]
        return lambda row: (row[only],)
    return itemgetter(*positions)


class SeqScan(Operator):
    """Read every row of a table, in insertion order.

    ``pred`` (optional) is checked against the stored row; ``pick`` then cuts
    the row down to the columns the rest of the plan reads.
    """

    def __init__(self, rows: list[tuple], positions: list[int], width: int, pred=None) -> None:
        self.rows = rows
        self.pick = _picker(positions, width)
        self.pred = pred

    def open(self) -> None:
        self.it = iter(self.rows)

    def next(self) -> tuple | None:
        pred = self.pred
        if pred is None:
            row = next(self.it, None)
        else:
            for row in self.it:
                if pred(row):
                    break
            else:
                return None
        if row is None or self.pick is None:
            return row
        return self.pick(row)


class IndexScan(Operator):
    """Read only the rows an index says match, in index order."""

    def __init__(
        self, rows: list[tuple], access: p.IndexAccess, positions: list[int], width: int, pred=None
    ) -> None:
        self.rows = rows
        self.access = access
        self.pick = _picker(positions, width)
        self.pred = pred

    def open(self) -> None:
        self.it = self._row_numbers()

    def _row_numbers(self):
        access = self.access
        tree = access.index.tree
        if access.kind == "range":
            low = None if access.low is None else sort_key(access.low)
            high = None if access.high is None else sort_key(access.high)
            yield from tree.range(low, high, access.low_inclusive, access.high_inclusive)
        else:
            for key in access.keys:
                yield from tree.search(sort_key(key))

    def next(self) -> tuple | None:
        rows = self.rows
        pred = self.pred
        for number in self.it:
            row = rows[number]
            if pred is None or pred(row):
                return row if self.pick is None else self.pick(row)
        return None


class FilterOp(Operator):
    def __init__(self, child: Operator, pred) -> None:
        self.child = child
        self.pred = pred

    def open(self) -> None:
        self.child.open()

    def next(self) -> tuple | None:
        child_next = self.child.next
        pred = self.pred
        while (row := child_next()) is not None:
            if pred(row):
                return row
        return None

    def close(self) -> None:
        self.child.close()


class ProjectOp(Operator):
    def __init__(self, child: Operator, fns: list) -> None:
        self.child = child
        self.fns = fns

    def open(self) -> None:
        self.child.open()

    def next(self) -> tuple | None:
        row = self.child.next()
        if row is None:
            return None
        return tuple([fn(row) for fn in self.fns])

    def close(self) -> None:
        self.child.close()


class NestedLoopJoin(Operator):
    """For each left row, try every right row. Works for any condition.

    The right input is read once in open() and kept in a list, so it is not
    re-executed for every left row.
    """

    def __init__(self, kind: str, left: Operator, right: Operator, pred, right_width: int):
        self.kind = kind
        self.left = left
        self.right = right
        self.pred = pred  # None means every pair matches
        self.nulls = (None,) * right_width

    def open(self) -> None:
        self.right_rows = list(self.right)
        self.left.open()
        self.left_row: tuple | None = None
        self.i = 0
        self.matched = False

    def next(self) -> tuple | None:
        right_rows = self.right_rows
        pred = self.pred
        while True:
            if self.left_row is None:
                self.left_row = self.left.next()
                if self.left_row is None:
                    return None
                self.i = 0
                self.matched = False
            left_row = self.left_row
            while self.i < len(right_rows):
                row = left_row + right_rows[self.i]
                self.i += 1
                if pred is None or pred(row):
                    self.matched = True
                    return row
            self.left_row = None
            if self.kind == "LEFT" and not self.matched:
                return left_row + self.nulls

    def close(self) -> None:
        self.left.close()
        self.right_rows = []


class HashJoin(Operator):
    """Equi-join: build a hash table on the right input, probe it with left rows.

    A NULL key never matches anything (NULL = NULL is not true), so rows with a
    NULL key are left out of the table and skipped when probing.
    """

    def __init__(
        self,
        kind: str,
        left: Operator,
        right: Operator,
        left_key,
        right_key,
        residual,
        right_width: int,
    ) -> None:
        self.kind = kind
        self.left = left
        self.right = right
        self.left_key = left_key
        self.right_key = right_key
        self.residual = residual
        self.nulls = (None,) * right_width

    def open(self) -> None:
        table: dict = {}
        right_key = self.right_key
        for row in self.right:
            key = right_key(row)
            if key is not None:
                table.setdefault(key, []).append(row)
        self.table = table
        self.left.open()
        self.left_row: tuple | None = None
        self.bucket: list = []
        self.i = 0
        self.matched = False

    def next(self) -> tuple | None:
        residual = self.residual
        while True:
            if self.left_row is None:
                self.left_row = self.left.next()
                if self.left_row is None:
                    return None
                key = self.left_key(self.left_row)
                self.bucket = self.table.get(key, ()) if key is not None else ()
                self.i = 0
                self.matched = False
            left_row = self.left_row
            bucket = self.bucket
            while self.i < len(bucket):
                row = left_row + bucket[self.i]
                self.i += 1
                if residual is None or residual(row):
                    self.matched = True
                    return row
            self.left_row = None
            if self.kind == "LEFT" and not self.matched:
                return left_row + self.nulls

    def close(self) -> None:
        self.left.close()
        self.table = {}


# ------------------------------------------------------------- aggregates


class _CountStar:
    def __init__(self) -> None:
        self.count = 0

    def step(self, v: object) -> None:
        self.count += 1

    def final(self) -> object:
        return self.count


class _Count(_CountStar):
    def step(self, v: object) -> None:
        if v is not None:
            self.count += 1


class _Sum:
    """SUM and AVG. Integers are added exactly; one REAL (or TEXT) input makes
    the result a REAL, as in SQLite."""

    def __init__(self, average: bool) -> None:
        self.average = average
        self.count = 0
        self.int_sum = 0
        self.real_sum = 0.0
        self.approximate = False

    def step(self, v: object) -> None:
        if v is None:
            return
        self.count += 1
        if type(v) is str:
            # Text that is entirely an integer ('10') counts as an integer;
            # any other text is converted to a REAL, lossily ('7up' is 7.0).
            v = integer_text(v)
        if type(v) is int:
            self.int_sum += v
        else:
            self.approximate = True
            self.real_sum += float(to_number(v))

    def final(self) -> object:
        if self.count == 0:
            return None
        if self.average:
            return (self.int_sum + self.real_sum) / self.count
        if self.approximate:
            return self.int_sum + self.real_sum
        if not INT64_MIN <= self.int_sum <= INT64_MAX:
            raise ExecError("integer overflow in SUM")
        return self.int_sum


class _MinMax:
    def __init__(self, want: int) -> None:
        self.want = want  # -1 keeps the smallest, 1 the largest
        self.best: object = None

    def step(self, v: object) -> None:
        if v is None:
            return
        if self.best is None or compare(v, self.best) == self.want:
            self.best = v

    def final(self) -> object:
        return self.best


class _DistinctAgg:
    """Wraps another aggregate so it only sees each distinct value once."""

    def __init__(self, inner) -> None:
        self.inner = inner
        self.seen: set = set()

    def step(self, v: object) -> None:
        if v is None:
            return
        key = sort_key(v)
        if key not in self.seen:
            self.seen.add(key)
            self.inner.step(v)

    def final(self) -> object:
        return self.inner.final()


def _make_agg(agg: n.Agg):
    if agg.arg is None:
        return _CountStar()
    if agg.func == "COUNT":
        inner = _Count()
    elif agg.func in ("SUM", "AVG"):
        inner = _Sum(agg.func == "AVG")
    else:
        inner = _MinMax(-1 if agg.func == "MIN" else 1)
    return _DistinctAgg(inner) if agg.distinct else inner


class HashAggregate(Operator):
    """Group rows with a hash table keyed by the GROUP BY values.

    Output row = group values followed by aggregate results. With no GROUP BY
    there is exactly one group, and it is produced even for empty input
    (that is why ``SELECT COUNT(*) FROM empty`` returns one row with 0).
    """

    def __init__(self, child: Operator, group_fns: list, aggs: list, arg_fns: list) -> None:
        self.child = child
        self.group_fns = group_fns
        self.aggs = aggs
        self.arg_fns = arg_fns  # None for COUNT(*)

    def open(self) -> None:
        groups: dict = {}
        group_fns = self.group_fns
        arg_fns = self.arg_fns
        aggs = self.aggs
        if not group_fns:
            groups[()] = ((), [_make_agg(a) for a in aggs])
        for row in self.child:
            key = tuple([fn(row) for fn in group_fns])
            entry = groups.get(key)
            if entry is None:
                entry = groups[key] = (key, [_make_agg(a) for a in aggs])
            for state, fn in zip(entry[1], arg_fns, strict=True):
                state.step(None if fn is None else fn(row))
        self.it = iter(groups.values())

    def next(self) -> tuple | None:
        entry = next(self.it, None)
        if entry is None:
            return None
        key, states = entry
        return key + tuple([s.final() for s in states])


class SortOp(Operator):
    def __init__(self, child: Operator, key_fns: list, descending: list[bool]) -> None:
        self.child = child
        self.key_fns = key_fns
        self.descending = descending

    def open(self) -> None:
        rows = list(self.child)
        # Sort by the last key first. Python's sort is stable, so earlier keys
        # end up taking priority, and each key can have its own direction.
        for fn, desc in reversed(list(zip(self.key_fns, self.descending, strict=True))):
            rows.sort(key=lambda row, fn=fn: sort_key(fn(row)), reverse=desc)
        self.it = iter(rows)

    def next(self) -> tuple | None:
        return next(self.it, None)


class LimitOp(Operator):
    def __init__(self, child: Operator, limit: int | None, offset: int) -> None:
        self.child = child
        self.limit = limit
        self.offset = offset

    def open(self) -> None:
        self.child.open()
        self.skipped = 0
        self.sent = 0

    def next(self) -> tuple | None:
        if self.limit is not None and self.sent >= self.limit:
            return None  # stop pulling: the inputs do no more work
        while self.skipped < self.offset:
            if self.child.next() is None:
                return None
            self.skipped += 1
        row = self.child.next()
        if row is not None:
            self.sent += 1
        return row

    def close(self) -> None:
        self.child.close()


class DistinctOp(Operator):
    def __init__(self, child: Operator) -> None:
        self.child = child

    def open(self) -> None:
        self.child.open()
        self.seen: set = set()

    def next(self) -> tuple | None:
        seen = self.seen
        while (row := self.child.next()) is not None:
            if row not in seen:
                seen.add(row)
                return row
        return None

    def close(self) -> None:
        self.child.close()
        self.seen = set()


class Counted(Operator):
    """Wraps an operator and counts the rows it produces (for EXPLAIN ANALYZE)."""

    def __init__(self, inner: Operator) -> None:
        self.inner = inner
        self.rows_out = 0

    def open(self) -> None:
        self.inner.open()

    def next(self) -> tuple | None:
        row = self.inner.next()
        if row is not None:
            self.rows_out += 1
        return row

    def close(self) -> None:
        self.inner.close()


# ------------------------------------------------------------------ build


def _slots(cols: list[p.Col]) -> dict[int, int]:
    return {c.cid: i for i, c in enumerate(cols)}


def _key_fn(exprs: list, others: list, slots: dict[int, int], bugs: frozenset):
    """Hash-join key for one side: converted like the ``=`` it replaces, NULL-aware.

    Returns a function row -> key, where the key is None if any part is NULL.
    """
    parts = []
    for expr, other in zip(exprs, others, strict=True):
        fn = compile_expr(expr, slots, bugs)
        convert, _ = comparison_coercions(affinity_of(expr), affinity_of(other))
        parts.append((fn, convert))

    def key(row: tuple) -> tuple | None:
        out = []
        for fn, convert in parts:
            v = fn(row)
            if v is None:
                return None
            out.append(convert(v) if convert else v)
        return tuple(out)

    return key


def build(node: object, bugs: frozenset = frozenset(), analyze: bool = False) -> Operator:
    """Turn a plan tree into a tree of operators ready to open()."""

    def finish(op: Operator) -> Operator:
        if analyze:
            op = Counted(op)
            node.stats = op
        return op

    if isinstance(node, p.OneRow):
        return finish(OneRowOp())
    if isinstance(node, p.Scan):
        positions = [c.position for c in node.cols]
        width = len(node.table.columns)
        pred = None
        if node.filter is not None:
            stored = {c.cid: c.position for c in node.all_cols}
            pred = compile_predicate(node.filter, stored, bugs)
        if node.access is not None:
            return finish(IndexScan(node.table.rows, node.access, positions, width, pred))
        return finish(SeqScan(node.table.rows, positions, width, pred))
    if isinstance(node, p.Filter):
        child = build(node.child, bugs, analyze)
        pred = compile_predicate(node.pred, _slots(node.output()), bugs)
        return finish(FilterOp(child, pred))
    if isinstance(node, p.Project):
        child = build(node.child, bugs, analyze)
        slots = _slots(node.child.output())
        return finish(ProjectOp(child, [compile_expr(e, slots, bugs) for _, e in node.items]))
    if isinstance(node, p.Join):
        left = build(node.left, bugs, analyze)
        right = build(node.right, bugs, analyze)
        slots = _slots(node.output())
        right_width = len(node.right.output())
        if node.algo == "hash":
            left_key = _key_fn(node.left_keys, node.right_keys, _slots(node.left.output()), bugs)
            right_key = _key_fn(node.right_keys, node.left_keys, _slots(node.right.output()), bugs)
            residual = (
                None if node.residual is None else compile_predicate(node.residual, slots, bugs)
            )
            return finish(
                HashJoin(node.kind, left, right, left_key, right_key, residual, right_width)
            )
        pred = None if node.cond is None else compile_predicate(node.cond, slots, bugs)
        return finish(NestedLoopJoin(node.kind, left, right, pred, right_width))
    if isinstance(node, p.Aggregate):
        child = build(node.child, bugs, analyze)
        slots = _slots(node.child.output())
        group_fns = [compile_expr(e, slots, bugs) for _, e in node.groups]
        aggs = [a for _, a in node.aggs]
        arg_fns = [None if a.arg is None else compile_expr(a.arg, slots, bugs) for a in aggs]
        return finish(HashAggregate(child, group_fns, aggs, arg_fns))
    if isinstance(node, p.Sort):
        child = build(node.child, bugs, analyze)
        slots = _slots(node.output())
        fns = [compile_expr(e, slots, bugs) for e, _ in node.keys]
        return finish(SortOp(child, fns, [d for _, d in node.keys]))
    if isinstance(node, p.Limit):
        return finish(LimitOp(build(node.child, bugs, analyze), node.limit, node.offset))
    if isinstance(node, p.Distinct):
        return finish(DistinctOp(build(node.child, bugs, analyze)))
    raise TypeError(f"not a plan node: {node!r}")
