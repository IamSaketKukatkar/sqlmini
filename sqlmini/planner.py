"""The planner: checks a SELECT against the catalog and builds the first plan.

Two jobs:

1. **Name lookup.** Every ``Name`` in the syntax tree is replaced by a
   ``ColRef`` with a unique column id. Unknown and ambiguous names are
   reported here.
2. **Plan shape.** The plan is built bottom-up in the order SQL defines:

       FROM / JOIN  ->  WHERE  ->  GROUP BY + aggregates  ->  HAVING
                    ->  SELECT list  ->  DISTINCT  ->  ORDER BY  ->  LIMIT

The plan produced here is deliberately naive (filter on top of joins, every
join a nested loop, every scan a full scan). It is correct as it stands and
can be run directly; making it fast is the optimizer's job.
"""

from __future__ import annotations

from . import nodes as n
from . import plan as p
from .catalog import Catalog
from .errors import PlanError


class Planner:
    def __init__(self, catalog: Catalog) -> None:
        self.catalog = catalog
        self._next_cid = 0

    def new_cid(self) -> int:
        self._next_cid += 1
        return self._next_cid

    # ------------------------------------------------------------ FROM

    def plan_source(self, source: object, scope: list) -> object:
        """Build the scan/join tree and fill ``scope`` with (alias, columns) entries."""
        if isinstance(source, n.TableRef):
            table = self.catalog.table(source.name)
            alias = source.alias or table.name
            if any(a.lower() == alias.lower() for a, _ in scope):
                raise PlanError(f"table name '{alias}' is used twice; give one of them an alias")
            cols = [
                p.Col(self.new_cid(), name, f"{alias}.{name}", table.types[i], i)
                for i, name in enumerate(table.columns)
            ]
            scope.append((alias, cols))
            return p.Scan(table, alias, cols, list(cols))
        left = self.plan_source(source.left, scope)
        right = self.plan_source(source.right, scope)
        cond = None
        if source.on is not None:
            cond = self.bind(source.on, scope, allow_agg=False, where="an ON condition")
        return p.Join(source.kind, left, right, cond)

    # ------------------------------------------------------- name lookup

    def bind(self, expr: object, scope: list, allow_agg: bool, where: str) -> object:
        """Replace every Name in ``expr`` with the ColRef it refers to."""
        if isinstance(expr, n.Name):
            return self.lookup(expr, scope)
        if isinstance(expr, n.Agg):
            if not allow_agg:
                raise PlanError(f"{expr.func}() is not allowed in {where}")
            if expr.arg is None:
                return expr
            arg = self.bind(
                expr.arg, scope, allow_agg=False, where="the argument of another aggregate"
            )
            return n.Agg(expr.func, arg, expr.distinct)
        return n.rebuild(expr, lambda e: self.bind(e, scope, allow_agg, where))

    def lookup(self, name: n.Name, scope: list) -> n.ColRef:
        wanted = name.column.lower()
        found = []
        table_seen = False
        for alias, cols in scope:
            if name.table is not None and alias.lower() != name.table.lower():
                continue
            table_seen = True
            found.extend(c for c in cols if c.name.lower() == wanted)
        shown = f"{name.table}.{name.column}" if name.table else name.column
        if name.table is not None and not table_seen:
            raise PlanError(f"no such table in this query: {name.table}")
        if not found:
            raise PlanError(f"no such column: {shown}")
        if len(found) > 1:
            raise PlanError(f"ambiguous column name: {shown}")
        col = found[0]
        return n.ColRef(col.cid, col.label, col.affinity)

    # ------------------------------------------------------------ SELECT

    def plan_select(self, sel: n.Select) -> tuple[object, list[str]]:
        """Return (plan, output column names)."""
        scope: list = []
        plan: object = p.OneRow() if sel.source is None else self.plan_source(sel.source, scope)

        if sel.where is not None:
            plan = p.Filter(plan, self.bind(sel.where, scope, False, "WHERE"))

        # SELECT list, with * expanded
        items: list[tuple[str, object]] = []  # (output name, expression)
        aliases: list[str | None] = []
        for item in sel.items:
            if item.expr is None:
                cols = self.star_columns(item.star_table, scope)
                for col in cols:
                    items.append((col.name, n.ColRef(col.cid, col.label, col.affinity)))
                    aliases.append(None)
                continue
            bound = self.bind(item.expr, scope, True, "SELECT")
            if item.alias:
                name = item.alias
            elif isinstance(item.expr, n.Name):
                name = item.expr.column
            else:
                name = n.to_sql(item.expr)
            items.append((name, bound))
            aliases.append(item.alias)

        # ORDER BY terms: a position, an output alias, or any expression
        order: list[tuple[object, bool]] = []  # (int position | expression, desc)
        for term in sel.order_by:
            order.append((self.resolve_order(term.expr, items, aliases, scope), term.desc))

        having = None
        if sel.having is not None:
            having = self.bind(sel.having, scope, True, "HAVING")

        is_agg = (
            bool(sel.group_by)
            or any(n.contains_agg(e) for _, e in items)
            or (having is not None and n.contains_agg(having))
            or any(not isinstance(e, int) and n.contains_agg(e) for e, _ in order)
        )
        if having is not None and not is_agg:
            raise PlanError("HAVING needs GROUP BY or an aggregate in the query")

        if is_agg:
            plan, rewrite = self.plan_aggregate(plan, sel, scope)
            items = [(name, rewrite(e)) for name, e in items]
            order = [(e if isinstance(e, int) else rewrite(e), d) for e, d in order]
            if having is not None:
                plan = p.Filter(plan, rewrite(having))

        # Projection. ORDER BY expressions that are not in the SELECT list ride
        # along as hidden columns and are stripped again after the sort.
        proj: list[tuple[p.Col, object]] = [
            (p.Col(self.new_cid(), name, name), e) for name, e in items
        ]
        visible = len(proj)
        sort_keys: list[tuple[object, bool]] = []
        for term, desc in order:
            if isinstance(term, int):
                col = proj[term][0]
            else:
                match = next((c for c, e in proj if e == term), None)
                if match is None:
                    if sel.distinct:
                        raise PlanError(
                            "with SELECT DISTINCT, ORDER BY can only use selected columns"
                        )
                    match = p.Col(self.new_cid(), n.to_sql(term), n.to_sql(term))
                    proj.append((match, term))
                col = match
            sort_keys.append((n.ColRef(col.cid, col.label), desc))
        plan = p.Project(plan, proj)
        if sel.distinct:
            plan = p.Distinct(plan)
        if sort_keys:
            plan = p.Sort(plan, sort_keys)
        if sel.limit is not None or sel.offset:
            plan = p.Limit(plan, sel.limit, sel.offset)
        if len(proj) > visible:
            strip = [
                (p.Col(self.new_cid(), c.name, c.label), n.ColRef(c.cid, c.label))
                for c, _ in proj[:visible]
            ]
            plan = p.Project(plan, strip)
        return plan, [name for name, _ in items]

    def star_columns(self, table: str | None, scope: list) -> list[p.Col]:
        if not scope:
            raise PlanError("SELECT * needs a FROM clause")
        if table is None:
            return [c for _, cols in scope for c in cols]
        for alias, cols in scope:
            if alias.lower() == table.lower():
                return cols
        raise PlanError(f"no such table in this query: {table}")

    def resolve_order(self, expr: object, items: list, aliases: list, scope: list) -> object:
        # SQLite reads any integer constant here as a column position, even with
        # a sign in front: "ORDER BY -1" and "ORDER BY +2" are positions too.
        position = expr
        sign = 1
        while isinstance(position, n.Unary) and position.op in "+-":
            sign = -sign if position.op == "-" else sign
            position = position.operand
        if isinstance(position, n.Literal) and type(position.value) is int:
            position = n.Literal(sign * position.value)
        if isinstance(position, n.Literal) and type(position.value) is int:
            if not 1 <= position.value <= len(items):
                raise PlanError(
                    f"ORDER BY position {position.value} is out of range "
                    f"(the query has {len(items)} column(s))"
                )
            return position.value - 1
        if isinstance(expr, n.Name) and expr.table is None:
            for i, alias in enumerate(aliases):
                if alias is not None and alias.lower() == expr.column.lower():
                    return i
        return self.bind(expr, scope, True, "ORDER BY")

    # --------------------------------------------------------- GROUP BY

    def plan_aggregate(self, plan: object, sel: n.Select, scope: list):
        """Add the Aggregate node; return it with a function that rewrites
        expressions above it to read the aggregate's output columns."""
        groups: list[tuple[p.Col, object]] = []
        for g in sel.group_by:
            if isinstance(g, n.Literal):
                raise PlanError("GROUP BY needs a column or expression, not a constant")
            bound = self.bind(g, scope, False, "GROUP BY")
            if any(e == bound for _, e in groups):
                continue
            label = n.to_sql(bound)
            affinity = bound.affinity if isinstance(bound, n.ColRef) else None
            groups.append((p.Col(self.new_cid(), label, label, affinity), bound))
        aggs: list[tuple[p.Col, n.Agg]] = []

        def rewrite(expr: object) -> object:
            for col, g in groups:
                if g == expr:
                    return n.ColRef(col.cid, col.label, col.affinity)
            if isinstance(expr, n.Agg):
                for col, a in aggs:
                    if a == expr:
                        return n.ColRef(col.cid, col.label)
                label = n.to_sql(expr)
                col = p.Col(self.new_cid(), label, label)
                aggs.append((col, expr))
                return n.ColRef(col.cid, col.label)
            if isinstance(expr, n.ColRef):
                raise PlanError(
                    f"column {expr.label} must appear in GROUP BY or inside an aggregate"
                )
            return n.rebuild(expr, rewrite)

        node = p.Aggregate(plan, groups, aggs)
        return node, rewrite
