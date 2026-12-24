"""Random schemas, data and queries for the differential fuzzer.

Everything is driven by one seeded random number generator, so a seed always
produces the same tables and the same queries. Queries are built as syntax
trees and then printed as SQL with every sub-expression in parentheses, so
sqlmini and SQLite are guaranteed to read the text the same way.

The generator stays inside the SQL that both engines define the same way.
Where SQL leaves the answer open (for example which rows LIMIT keeps when
there is no ORDER BY), the generator avoids producing that query at all; the
README lists each such rule.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field

from . import nodes as n

INT_POOL = [-3, -2, -1, 0, 1, 2, 3, 4, 5, 6, 7, 8]
BIG_INTS = [1000000, -77, 99, 12345]
# Reals are multiples of 0.25, so sums and products are exact in binary and the
# order rows are added in cannot change a result.
REAL_POOL = [-2.0, -0.5, 0.0, 0.5, 1.0, 1.5, 2.0, 2.5, 3.0, 4.25, 6.0]
TEXT_POOL = [
    "a", "b", "B", "abc", "Abc", "ABC", "ab%c", "a_c", "", " ", "x y", "zeta",
    "ünï", "日本", "\U0001f600", "10", "9", "2.50", "-1", "1e2", "7up",
    "it's", "NULL", " 6 ",
]  # fmt: skip
LIKE_POOL = [
    "a%", "%b%", "_b%", "%", "A_C", "%c", "", "_", "ab%c", "1%", "%日%", "\U0001f600",
    "ü%", "%%a", "a_%_", "__", "%.%",
]  # fmt: skip
COMPARE_OPS = ["=", "!=", "<", "<=", ">", ">="]


class Rng:
    """A tiny wrapper that only ever calls ``random.random()``.

    Python guarantees that ``random.random()`` gives the same sequence for the
    same seed on every version and platform. It makes no such promise for
    helpers like ``choice`` or ``shuffle``, so we build ours on top.
    """

    def __init__(self, seed: int) -> None:
        # Seeded on purpose so runs replay; this is test data, not security.
        self._r = random.Random(seed)  # noqa: S311  # nosec B311

    def below(self, limit: int) -> int:
        return int(self._r.random() * limit)

    def chance(self, p: float) -> bool:
        return self._r.random() < p

    def pick(self, seq):
        return seq[self.below(len(seq))]

    def between(self, low: int, high: int) -> int:
        return low + self.below(high - low + 1)

    def weighted(self, pairs: list[tuple[object, int]]):
        total = sum(w for _, w in pairs)
        x = self.below(total)
        for item, w in pairs:
            if x < w:
                return item
            x -= w
        return pairs[-1][0]

    def shuffled(self, seq: list) -> list:
        out = list(seq)
        for i in range(len(out) - 1, 0, -1):
            j = self.below(i + 1)
            out[i], out[j] = out[j], out[i]
        return out


@dataclass(slots=True)
class TableDef:
    name: str
    columns: list[tuple[str, str]]  # (name, type)
    rows: list[tuple]
    indexes: list[tuple[str, str]]  # (index name, column name)
    index_first: bool  # create the indexes before the rows are inserted?


@dataclass(slots=True)
class Query:
    sql: str
    order_keys: list[int] = field(default_factory=list)  # output positions the result is sorted by
    fully_ordered: bool = False  # ORDER BY covers every output column
    tags: list[str] = field(default_factory=list)  # features used, for coverage counts
    # True if the query uses DISTINCT, GROUP BY, MIN, MAX or LIMIT. Those treat
    # 1 and 1.0 as the same value, and SQL does not say which of the two is kept.
    int_real_ties: bool = False


# ------------------------------------------------------------------ schema


def make_schema(rng: Rng) -> list[TableDef]:
    tables = []
    for t in range(rng.weighted([(1, 3), (2, 4), (3, 3)])):
        name = f"t{t}"
        columns = [
            (f"c{c}", rng.weighted([("INTEGER", 5), ("REAL", 2), ("TEXT", 3)]))
            for c in range(rng.between(2, 4))
        ]
        dirty = rng.chance(0.12)  # sometimes put the "wrong" type of value in a column
        row_count = rng.weighted([(0, 1), (1, 1), (3, 3), (6, 4), (10, 4), (16, 2), (30, 1)])
        rows = [tuple(_cell(rng, kind, dirty) for _, kind in columns) for _ in range(row_count)]
        indexes = [(f"ix_{name}_{col}", col) for col, _ in columns if rng.chance(0.35)]
        tables.append(TableDef(name, columns, rows, indexes, rng.chance(0.5)))
    return tables


def _cell(rng: Rng, kind: str, dirty: bool) -> object:
    if rng.chance(0.13):
        return None
    if dirty and rng.chance(0.3):
        return rng.pick([2.5, 2.0, "4", " 6 ", "abc", 7, "1e2", "3.0", -1.5, ""])
    if kind == "INTEGER":
        return rng.pick(BIG_INTS) if rng.chance(0.05) else rng.pick(INT_POOL)
    if kind == "REAL":
        return rng.pick(INT_POOL) if rng.chance(0.1) else rng.pick(REAL_POOL)
    return rng.pick(TEXT_POOL)


def setup_sql(tables: list[TableDef]) -> list[str]:
    """The statements that create and fill the tables, in order."""
    out = []
    for table in tables:
        cols = ", ".join(f"{name} {kind}" for name, kind in table.columns)
        out.append(f"CREATE TABLE {table.name} ({cols})")
        index_sql = [
            f"CREATE INDEX {index} ON {table.name} ({col})" for index, col in table.indexes
        ]
        if table.index_first:
            out.extend(index_sql)
        # Several small INSERTs rather than one, to exercise multi-row and single-row forms.
        for start in range(0, len(table.rows), 4):
            chunk = table.rows[start : start + 4]
            values = ", ".join(
                "(" + ", ".join(n.literal_sql(v) for v in row) + ")" for row in chunk
            )
            # nosec B608: test SQL for a throwaway in-memory database the fuzzer made itself
            out.append(f"INSERT INTO {table.name} VALUES {values}")  # nosec B608
        if not table.index_first:
            out.extend(index_sql)
    return out


# ----------------------------------------------------------------- queries


class QueryGen:
    def __init__(self, rng: Rng, tables: list[TableDef]) -> None:
        self.rng = rng
        self.tables = tables
        self.tie_sensitive = False
        self.render = n.to_sql

    # ---- columns and literals

    def columns(self, scope: list, kind: str) -> list[n.Name]:
        wanted = {
            "num": ("INTEGER", "REAL"),
            "int": ("INTEGER",),
            "text": ("TEXT",),
            "any": ("INTEGER", "REAL", "TEXT"),
        }[kind]
        return [
            n.Name(alias, col)
            for alias, table in scope
            for col, col_kind in table.columns
            if col_kind in wanted
        ]

    def literal(self, kind: str) -> n.Literal:
        rng = self.rng
        if rng.chance(0.06):
            return n.Literal(None)
        if kind == "any":
            kind = rng.pick(["int", "num", "text"])
        if kind == "int":
            return n.Literal(rng.pick(INT_POOL))
        if kind == "num":
            return n.Literal(rng.pick(REAL_POOL) if rng.chance(0.3) else rng.pick(INT_POOL))
        return n.Literal(rng.pick(TEXT_POOL))

    def column_or_literal(self, scope: list, kind: str, column_bias: float = 0.8):
        cols = self.columns(scope, kind)
        if cols and self.rng.chance(column_bias):
            return self.rng.pick(cols)
        return self.literal(kind)

    # ---- values

    def value(self, scope: list, kind: str, depth: int, exact: bool = False):
        """A random expression of roughly the given kind.

        ``exact`` leaves out division, whose results are not exact in binary;
        it is used inside SUM and AVG so that the order rows are added in
        cannot change the answer.
        """
        rng = self.rng
        if kind in ("text", "any") or depth <= 0 or rng.chance(0.45):
            return self.column_or_literal(scope, kind)
        if rng.chance(0.1):
            return n.Unary(rng.pick(["-", "-", "+"]), self.value(scope, kind, depth - 1, exact))
        if kind == "int":
            op = rng.pick(["+", "-", "*"] if exact else ["+", "-", "*", "/", "%"])
            return n.Binary(
                op,
                self.value(scope, "int", depth - 1, exact),
                self.value(scope, "int", depth - 1, exact),
            )
        op = rng.pick(["+", "-", "*"] if exact else ["+", "-", "*", "/"])
        left_kind = "text" if not exact and rng.chance(0.06) else rng.pick(["num", "int"])
        return n.Binary(
            op,
            self.value(scope, left_kind, depth - 1, exact),
            self.value(scope, rng.pick(["num", "int"]), depth - 1, exact),
        )

    # ---- predicates

    def pred(self, scope: list, depth: int):
        rng = self.rng
        if depth > 0 and rng.chance(0.4):
            shape = rng.pick(["AND", "AND", "OR", "OR", "NOT"])
            if shape == "NOT":
                return n.Unary("NOT", self.pred(scope, depth - 1))
            return n.Binary(shape, self.pred(scope, depth - 1), self.pred(scope, depth - 1))
        return self.leaf(scope)

    def leaf(self, scope: list):
        rng = self.rng
        shape = rng.weighted(
            [("compare", 40), ("null", 10), ("in", 13), ("between", 10), ("like", 10), ("bare", 3)]
        )
        has_text = bool(self.columns(scope, "text"))
        kind = "text" if has_text and rng.chance(0.3) else rng.pick(["num", "int"])
        if shape == "compare":
            op = rng.pick(COMPARE_OPS)
            if rng.chance(0.12):  # deliberately compare across types
                return n.Binary(
                    op,
                    self.column_or_literal(scope, "any", 0.9),
                    self.column_or_literal(scope, "any", 0.4),
                )
            if rng.chance(0.4):  # column against a constant: the shape an index can serve
                pair = [self.column_or_literal(scope, kind, 1.0), self.literal(kind)]
                if rng.chance(0.25):
                    pair.reverse()
                return n.Binary(op, pair[0], pair[1])
            return n.Binary(op, self.value(scope, kind, 2), self.value(scope, kind, 1))
        if shape == "null":
            return n.IsNull(
                self.value(scope, "any" if rng.chance(0.6) else "num", 1), rng.chance(0.5)
            )
        if shape == "in":
            left = (
                self.column_or_literal(scope, kind, 1.0)
                if rng.chance(0.7)
                else self.value(scope, kind, 1)
            )
            items = []
            for _ in range(rng.between(1, 4)):
                if rng.chance(0.8):
                    items.append(self.literal("any" if rng.chance(0.1) else kind))
                else:
                    items.append(self.value(scope, kind, 1))
            return n.InList(left, tuple(items), rng.chance(0.3))
        if shape == "between":
            left = (
                self.column_or_literal(scope, kind, 1.0)
                if rng.chance(0.6)
                else self.value(scope, kind, 1)
            )
            if rng.chance(0.7):
                low, high = self.literal(kind), self.literal(kind)
            else:
                low, high = self.value(scope, kind, 1), self.value(scope, kind, 1)
            return n.Between(left, low, high, rng.chance(0.25))
        if shape == "like":
            left = self.column_or_literal(scope, "text" if rng.chance(0.9) else "any", 0.9)
            pattern = (
                self.column_or_literal(scope, "text", 1.0)
                if rng.chance(0.05)
                else n.Literal(rng.pick(LIKE_POOL))
            )
            return n.Like(left, pattern, rng.chance(0.25))
        return self.value(scope, "any" if rng.chance(0.3) else "num", 1)

    # ---- FROM

    def source(self):
        rng = self.rng
        count = rng.weighted([(1, 50), (2, 35), (3, 15)])
        scope: list = []
        tree = None
        tags = []
        for i in range(count):
            table = rng.pick(self.tables)
            alias = f"x{i}"
            ref = n.TableRef(table.name, alias)
            if tree is None:
                tree = ref
                scope.append((alias, table))
                continue
            right_scope = [(alias, table)]
            both = scope + right_scope
            kind = rng.weighted([("INNER", 5), ("LEFT", 4), ("CROSS", 1)])
            if kind == "CROSS":
                tree = n.Join("INNER", tree, ref, None)
                tags.append("cross join")
            else:
                tree = n.Join(kind, tree, ref, self.on(scope, right_scope, both))
                tags.append("left join" if kind == "LEFT" else "inner join")
            scope = both
        return tree, scope, tags

    def on(self, left: list, right: list, both: list):
        rng = self.rng
        shape = rng.weighted([("equi", 65), ("nonequi", 15), ("any", 20)])
        if shape == "any":
            return self.pred(both, 1)
        left_col = rng.pick(self.columns(left, "any"))
        right_cols = self.columns(right, "any")
        same_kind = [c for c in right_cols if self.kind_of(both, c) == self.kind_of(both, left_col)]
        right_col = rng.pick(same_kind) if same_kind and rng.chance(0.8) else rng.pick(right_cols)
        if shape == "nonequi":
            return n.Binary(rng.pick(["<", "<=", ">", ">=", "!="]), left_col, right_col)
        left_side: object = left_col
        if rng.chance(0.1):
            left_side = n.Binary("+", left_col, n.Literal(1))
        sides = [left_side, right_col]
        if rng.chance(0.3):
            sides.reverse()
        cond: object = n.Binary("=", sides[0], sides[1])
        if rng.chance(0.3):  # an extra condition on one side, or both
            extra = self.pred(rng.pick([left, right, both]), 0)
            cond = n.Binary("AND", cond, extra) if rng.chance(0.7) else n.Binary("AND", extra, cond)
        return cond

    @staticmethod
    def kind_of(scope: list, name: n.Name) -> str:
        for alias, table in scope:
            if alias == name.table:
                return dict(table.columns)[name.column]
        raise KeyError(name)

    # ---- SELECT

    def query(self) -> Query:
        rng = self.rng
        self.tie_sensitive = False
        # One query in three is printed with as few parentheses as the grammar
        # allows, so that operator precedence is tested too.
        minimal = rng.chance(0.33)
        self.render = n.to_sql_minimal if minimal else n.to_sql
        if rng.chance(0.04):
            return self.constant_query()
        source, scope, tags = self.source()
        if minimal:
            tags.append("minimal parentheses")
        where = self.pred(scope, 2) if rng.chance(0.7) else None
        group_by: list = []
        having = None
        distinct = False
        star = False
        hidden_order = None
        if rng.chance(0.3):
            tags.append("aggregate")
            items, group_by, having, hidden_order = self.aggregate_items(scope)
            distinct = rng.chance(0.05)
            if distinct:
                hidden_order = None
        else:
            distinct = rng.chance(0.2)
            if rng.chance(0.15):
                star = True
                items = []
            else:
                items = [
                    self.pred(scope, 1)
                    if rng.chance(0.15)
                    else self.value(scope, "any", 2)
                    if rng.chance(0.5)
                    else self.value(scope, "num", 2)
                    for _ in range(rng.between(1, 4))
                ]
            if not distinct and rng.chance(0.08):
                hidden_order = self.value(scope, "num", 1)
        if group_by:
            tags.append("group by")
        if having is not None:
            tags.append("having")
        if distinct:
            tags.append("distinct")

        if star:
            width = sum(len(t.columns) for _, t in scope)
            select_list = "*"
            if len(scope) > 1 and rng.chance(0.3):
                alias, table = rng.pick(scope)
                select_list = f"{alias}.*"
                width = len(table.columns)
        else:
            width = len(items)
            select_list = ", ".join(f"{self.render(e)} AS o{i}" for i, e in enumerate(items))

        # ORDER BY / LIMIT. A LIMIT is only generated together with an ORDER BY
        # over every output column; otherwise SQL does not say which rows survive.
        order_sql = ""
        order_keys: list[int] = []
        fully_ordered = False
        limit_sql = ""
        want_limit = rng.chance(0.2)
        if want_limit or rng.chance(0.4):
            positions = rng.shuffled(list(range(width)))
            if not want_limit:
                positions = positions[: rng.between(1, width)]
            terms = []
            for pos in positions:
                by_alias = not star and rng.chance(0.4)
                term = f"o{pos}" if by_alias else str(pos + 1)
                terms.append(term + rng.pick(["", "", " ASC", " DESC"]))
            order_sql = " ORDER BY " + ", ".join(terms)
            order_keys = positions
            fully_ordered = len(positions) == width
            tags.append("order by")
            if want_limit:
                limit_sql = f" LIMIT {rng.pick([0, 1, 2, 3, 5, 10])}"
                if rng.chance(0.4):
                    limit_sql += f" OFFSET {rng.pick([0, 1, 2, 4])}"
                tags.append("limit")
        elif hidden_order is not None:
            # Sorted by something that is not in the output; only the set of rows
            # can be compared, but it still runs the hidden-sort-column path.
            order_sql = f" ORDER BY {self.render(hidden_order)}" + rng.pick(["", " DESC"])
            tags.append("order by hidden")

        # nosec B608 below: generating random SQL text is this module's purpose; it
        # only runs on throwaway in-memory databases the fuzzer created itself.
        head = "SELECT DISTINCT" if distinct else "SELECT"
        sql = f"{head} {select_list} FROM {self.source_sql(source)}"  # nosec B608
        if where is not None:
            sql += f" WHERE {self.render(where)}"
        if group_by:
            sql += " GROUP BY " + ", ".join(self.render(g) for g in group_by)
        if having is not None:
            sql += f" HAVING {self.render(having)}"
        sql += order_sql + limit_sql
        ties = self.tie_sensitive or distinct or bool(group_by) or bool(limit_sql)
        return Query(sql, order_keys, fully_ordered, tags, ties)

    def constant_query(self) -> Query:
        """A SELECT with no FROM: pure expression evaluation on constants."""
        rng = self.rng
        items = [
            self.pred([], 2) if rng.chance(0.5) else self.value([], "num", 3)
            for _ in range(rng.between(1, 4))
        ]
        select_list = ", ".join(f"{self.render(e)} AS o{i}" for i, e in enumerate(items))
        return Query(f"SELECT {select_list}", tags=["no FROM"])

    def source_sql(self, source) -> str:
        if isinstance(source, n.TableRef):
            return f"{source.name} AS {source.alias}"
        left = self.source_sql(source.left)
        right = self.source_sql(source.right)
        if source.on is None:
            return f"{left}, {right}" if self.rng.chance(0.5) else f"{left} CROSS JOIN {right}"
        word = "LEFT JOIN" if source.kind == "LEFT" else self.rng.pick(["JOIN", "INNER JOIN"])
        return f"{left} {word} {right} ON {self.render(source.on)}"

    def aggregate_items(self, scope: list):
        rng = self.rng
        group_by: list = []
        for _ in range(rng.weighted([(0, 3), (1, 5), (2, 2)])):
            col = rng.pick(self.columns(scope, "any"))
            g: object = col
            if rng.chance(0.15) and self.kind_of(scope, col) != "TEXT":
                ops = ["+", "*", "%"] if self.kind_of(scope, col) == "INTEGER" else ["+", "*"]
                g = n.Binary(rng.pick(ops), col, n.Literal(rng.pick([2, 3])))
            if g not in group_by:
                group_by.append(g)
        items: list = []
        for g in group_by:
            if rng.chance(0.8):
                items.append(n.Binary("+", g, n.Literal(1)) if rng.chance(0.1) else g)
        for _ in range(rng.between(1, 3)):
            items.append(self.agg_expr(scope))
        items = rng.shuffled(items)
        having = None
        if group_by and rng.chance(0.4):
            having = self.having_leaf(scope, group_by)
            if rng.chance(0.3):
                having = n.Binary(
                    rng.pick(["AND", "OR"]), having, self.having_leaf(scope, group_by)
                )
        hidden_order = self.agg(scope) if rng.chance(0.08) else None
        return items, group_by, having, hidden_order

    def agg(self, scope: list) -> n.Agg:
        rng = self.rng
        func = rng.pick(["COUNT", "COUNT", "SUM", "AVG", "MIN", "MAX"])
        if func == "COUNT" and rng.chance(0.5):
            return n.Agg("COUNT", None)
        if func in ("SUM", "AVG"):
            kind = "any" if rng.chance(0.15) else rng.pick(["num", "int"])
            arg = self.value(scope, kind, 1, exact=True)
        else:
            arg = self.value(scope, rng.pick(["any", "num"]), 1)
            if func != "COUNT":
                self.tie_sensitive = True
        return n.Agg(func, arg, rng.chance(0.15))

    def agg_expr(self, scope: list):
        rng = self.rng
        agg = self.agg(scope)
        if rng.chance(0.8):
            return agg
        if rng.chance(0.5):
            return n.Binary(rng.pick(["+", "-", "*"]), agg, n.Literal(rng.pick([1, 2, 10])))
        return n.Binary(rng.pick(COMPARE_OPS), agg, n.Literal(rng.pick([0, 1, 2, 3])))

    def having_leaf(self, scope: list, group_by: list):
        rng = self.rng
        shape = rng.pick(["agg", "agg", "group", "null"])
        if shape == "agg":
            return n.Binary(rng.pick(COMPARE_OPS), self.agg(scope), self.literal("num"))
        if shape == "group":
            return n.Binary(rng.pick(COMPARE_OPS), rng.pick(group_by), self.literal("any"))
        return n.IsNull(self.agg(scope), rng.chance(0.5))


def make_queries(rng: Rng, tables: list[TableDef], count: int) -> list[Query]:
    """The queries for one seed: first every table in full, then random ones."""
    # nosec B608: table names come from make_schema above ("t0", "t1", ...)
    queries = [Query(f"SELECT * FROM {t.name}", tags=["table dump"]) for t in tables]  # nosec B608
    gen = QueryGen(rng, tables)
    queries.extend(gen.query() for _ in range(count))
    return queries
