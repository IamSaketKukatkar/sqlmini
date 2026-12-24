# Walkthrough

How sqlmini works, file by file, in the order a query flows through it,
followed by likely interview questions with honest answers.

## The big picture

```
"SELECT ..."
    │  lexer.py        text  -> tokens
    │  parser.py       tokens -> syntax tree            (nodes.py)
    │  planner.py      syntax tree -> naive plan        (plan.py)
    │  optimizer.py    naive plan -> better plan
    │  executor.py     plan -> tree of iterators -> rows
    ▼
  rows

values.py     how one value behaves (NULL, types, comparison, arithmetic, LIKE)
evaluator.py  turns an expression into a Python function row -> value
catalog.py    tables and indexes          btree.py   the B+tree behind an index
engine.py     the Database class that ties it together
fuzzgen.py    random tables and queries   fuzz.py    run them here and on SQLite, compare
csvload.py    CSV -> table                cli.py     the command line
```

The most important design choice: **the planner's first plan is already
correct, just slow.** The optimizer only rewrites it. So the engine can run
every query twice, optimizer on and optimizer off, and the two must agree
with each other and with SQLite. Every optimizer rule is therefore checked by
the fuzzer on every query, not only by hand-written tests.

## 1. `lexer.py`: text to tokens

`tokenize(text)` walks the text one character at a time and returns a list of
`Token(kind, value, line, col)`.

* Kinds: keyword, identifier, integer, real, string, operator, end.
* Keywords are matched without regard to case. Identifiers keep their
  spelling; names are compared case-insensitively later.
* Strings use single quotes, with `''` for a quote inside. Double quotes make
  an identifier (`"my column"`).
* Only ASCII digits count as digits. Python's `str.isdigit()` also accepts
  things like `٣` and `²`, which would then crash `int()`.
* An integer literal too big for 64 bits becomes a REAL, as in SQLite.
* `--` and `/* */` comments are skipped. Every error carries the line and
  column where it happened.

No regular expressions: one loop, linear time, exact positions.

## 2. `nodes.py`: the syntax tree

Frozen dataclasses: `Literal`, `Name` (a column as written), `ColRef` (a
column after lookup), `Unary`, `Binary`, `IsNull`, `InList`, `Between`,
`Like`, `Agg`, and the statements `Select`, `Insert`, `CreateTable`,
`CreateIndex`, `Explain`.

* Because they are frozen dataclasses, two expressions written the same way
  compare equal. The planner uses that to see that `GROUP BY a + 1` and
  `SELECT a + 1` are the same thing.
* `Literal` overrides equality so that `1` and `1.0` are **different**
  (Python thinks `1 == 1.0`). Without that, `GROUP BY a + 1` would match
  `SELECT a + 1.0` and return the wrong type.
* `to_sql(expr)` prints an expression with every sub-expression in
  parentheses. `to_sql_minimal(expr)` prints it with only the parentheses the
  grammar needs. The fuzzer uses both: the first tests evaluation, the second
  also tests that my operator precedence matches SQLite's.
* `children`, `rebuild`, `walk`, `columns_used` are the small helpers every
  later stage uses to move around a tree.

## 3. `parser.py`: tokens to tree

A recursive-descent parser: one method per grammar rule, each method calls
the method for the next-tighter rule.

```
expr -> or_expr -> and_expr -> not_expr -> equality -> relational
     -> additive -> multiplicative -> unary -> primary
```

That chain *is* the precedence table. `NOT a = b` parses as `NOT (a = b)`
because `not_expr` calls `equality` for its operand. `a = b < c` parses as
`a = (b < c)` because `equality` asks `relational` for each side.

* `equality()` also handles the postfix forms: `IS [NOT] NULL`,
  `[NOT] IN (...)`, `[NOT] LIKE`, `[NOT] BETWEEN x AND y`.
* `source()` reads the FROM clause into a left-deep chain of `Join` nodes:
  `a JOIN b ON ... LEFT JOIN c ON ...` is `((a ⋈ b) ⟕ c)`.
* Things outside the subset (subqueries, `RIGHT JOIN`, scalar functions,
  `PRIMARY KEY`, `LIMIT a, b`) are refused with a message that names the
  feature, not a generic "syntax error".
* Nesting is capped at 50 levels so that `((((...))))` gives an error instead
  of a Python stack overflow.

## 4. `values.py`: how one value behaves

Values are `None`, `int`, `float` or `str`. This file holds every rule about
a single value, and wherever SQL leaves a choice it copies SQLite:

* `numeric_affinity(v)`: text that is *entirely* a number becomes that number
  (`'12'` → 12, `'3.0e+5'` → 300000, `'12abc'` stays text).
* `to_number(v)`: what arithmetic does to text. It takes the longest numeric
  prefix and never fails (`'7up'` → 7, `'abc'` → 0).
* `column_affinity(v, type)`: the conversion applied when a value is stored
  in an INTEGER, REAL or TEXT column.
* `comparison_coercions(left_affinity, right_affinity)`: SQLite's rule for
  converting operands before a comparison. A numeric column against anything
  else converts the other side to a number if it can; a TEXT column against a
  computed value converts that value to text.
* `compare(a, b)` and `sort_key(v)`: one total order used everywhere (ORDER
  BY, MIN/MAX, the B+tree): NULL, then numbers by value, then text.
* `arith(op, a, b)`: integer division truncates toward zero, division by zero
  is NULL, `%` takes the sign of the left side, integer overflow turns into a
  REAL, NaN turns into NULL.
* `like(value, pattern)`: a two-pointer wildcard matcher that remembers one
  backtrack point. It cannot blow up the way a regex built from user input
  can, and it folds case for ASCII letters only, as SQLite does.

## 5. `btree.py`: the index

A B+tree written from scratch.

* Internal nodes hold separator keys and children. Leaves hold the keys and,
  for each key, the list of row numbers with that value. Leaves are chained
  left to right.
* `insert(key, row)`: walk down, insert into the leaf, and if the leaf now
  has more than `order` keys split it in half and hand the first key of the
  right half up to the parent. The parent may split too; if the root splits
  the tree grows by one level. That is why all leaves are always at the same
  depth.
* `search(key)`: walk down, binary-search the leaf.
* `range(low, high, low_inclusive, high_inclusive)`: find the leaf where
  `low` belongs, then follow the leaf chain until a key passes `high`.
* `check()`: verifies every structural rule (keys sorted, node sizes, every
  key inside the range its parent allows, equal depth, leaf chain complete,
  entry count). The tests call it after random inserts.

Keys are `sort_key` tuples, so the index order is exactly the comparison
order. NULLs are not stored: `=` and `<` are never true for NULL.

## 6. `catalog.py`: tables and indexes

`Table` is a list of row tuples plus column names and types. `Table.insert`
applies `column_affinity` to each value and adds the row to every index.
`Catalog` maps names to tables and indexes and reports "no such table" and
"already exists".

## 7. `plan.py`: plan nodes

`Scan`, `Filter`, `Join`, `Aggregate`, `Project`, `Distinct`, `Sort`,
`Limit`, `OneRow` (for `SELECT 1` without FROM).

The key idea: **columns are tracked by id, not by position.** Every column a
scan or an aggregate produces gets a unique id. Expressions say "column 17",
never "the third field of the row". Each node can list the ids it outputs.
Positions are only worked out when the executor is built.

Why it matters: the optimizer can move a filter below a join, or drop a
column from a scan, without rewriting a single expression.

`describe(node)` and `explain_lines(plan)` produce the EXPLAIN text.

## 8. `planner.py`: tree to naive plan

`Planner.plan_select` builds the plan in the order SQL defines:

```
FROM/JOIN -> WHERE -> GROUP BY + aggregates -> HAVING -> SELECT list
          -> DISTINCT -> ORDER BY -> LIMIT
```

* `bind` replaces every `Name` with a `ColRef`, reporting unknown and
  ambiguous names. It refuses aggregates in WHERE, ON and GROUP BY.
* `plan_aggregate` creates the `Aggregate` node and returns a `rewrite`
  function. `rewrite` walks the SELECT list, HAVING and ORDER BY: a
  sub-expression equal to a GROUP BY expression becomes a reference to that
  group column; an aggregate call becomes a reference to its result; any
  other raw column is an error ("must appear in GROUP BY").
* `resolve_order` handles the three kinds of ORDER BY term: a position
  (`ORDER BY 2`), an output alias, or any expression. An expression that is
  not in the SELECT list rides along as a hidden column and is removed by a
  last `Project` after the sort.

The plan it produces is naive on purpose: the WHERE filter sits above all
joins, every join is a nested loop, every scan reads the whole table.

## 9. `evaluator.py`: expressions to functions

`compile_expr(expr, slots)` turns a tree into nested Python closures once, so
that running it per row is a few function calls instead of a tree walk.
`slots` maps column id to position in the row.

All three-valued logic is here:

* a comparison returns `None` if either side is NULL;
* `AND` returns 0 as soon as one side is false, else NULL if either side is
  NULL, else 1; `OR` is the mirror image;
* `x IN (list)` is 1 if found, else NULL if the list had a NULL, else 0;
* `compile_predicate` wraps an expression so that only TRUE keeps a row.

Comparisons call `comparison_coercions` once at compile time, so type
affinity costs nothing per row when no conversion is needed.

## 10. `optimizer.py`: five rules

`optimize(plan, rules, bugs)` applies, in order:

1. `fold`: evaluate constant sub-expressions once (`2 * 3` → `6`), and
   short-circuit `x AND 0` → `0`, `x OR 1` → `1`. It does **not** turn
   `x AND 1` into `x`: the value of `x AND 1` is 0/1/NULL, not `x`.
2. `push_down`: split conditions at `AND` and push each piece down.
   * Inner join: a piece that reads only one side goes to that side; a piece
     that reads both becomes part of the join condition.
   * Left join: a WHERE piece on the left side goes down the left. A WHERE
     piece that reads the right side **stays above the join**, because it has
     to see the NULLs the join adds. An ON piece that reads only the right
     side can filter the right input early.
3. `choose_join_algorithms`: a join condition containing `left_expr =
   right_expr` becomes a hash join on those keys; the rest of the condition
   becomes a "residual" check on each match.
4. `choose_indexes`: a filter directly on a scan, with a piece of the form
   `indexed_column op constant`, becomes an index lookup. Preference:
   equality, then IN-list, then range (all the bounds on one column are
   merged into one range). The constant is converted the same way the
   comparison would convert it, so `int_col = '5'` looks up the number 5.
5. `prune`: scans only build the columns that something above them reads,
   and a filter directly on a scan is folded into the scan.

No cost model, no statistics, no join reordering.

## 11. `executor.py`: Volcano iterators

Every operator has `open()`, `next()` (one row or `None`), `close()`.

* `SeqScan`, `IndexScan`: produce stored rows, optionally filtered and cut
  down to the needed columns.
* `FilterOp`, `ProjectOp`: one row in, zero or one row out.
* `NestedLoopJoin`: reads the right input into a list in `open()`, then for
  each left row tries every right row. For LEFT joins it remembers whether
  the current left row matched and, if not, outputs it padded with NULLs.
* `HashJoin`: `open()` builds a dict from the right input keyed by the join
  key; `next()` probes it with each left row. Rows with a NULL key are
  skipped on both sides.
* `HashAggregate`: `open()` groups everything into a dict; one small state
  object per aggregate per group (`_Count`, `_Sum`, `_MinMax`, and
  `_DistinctAgg` wrapping any of them).
* `SortOp`: sorts by the last key first; Python's sort is stable, so earlier
  keys win, and each key can be ascending or descending.
* `LimitOp`: stops calling `next()` on its input once it has enough rows, so
  the operators below do no more work.
* `DistinctOp`: a set of rows already seen.
* `Counted`: wraps an operator and counts rows, for EXPLAIN ANALYZE.

`build(plan)` turns plan nodes into operators and column ids into positions.

## 12. `engine.py`: the Database class

`Database.execute(sql)` parses, then dispatches: SELECT goes through planner,
optimizer and executor; INSERT evaluates its constant expressions and checks
every row before storing any (all or nothing); CREATE goes to the catalog.
`Database(optimize=False)` runs the naive plan; `rules=` picks individual
rules; `bugs=` switches on a planted bug. A `RecursionError` from a huge
expression is turned into a normal `SqlError`.

## 13. `fuzzgen.py` and `fuzz.py`: the proof

`fuzzgen.py` generates, from one seed:

* 1 to 3 tables with INTEGER / REAL / TEXT columns, 0 to 30 rows, about 13%
  NULLs, values from small pools so that joins match and groups repeat, text
  that includes numbers-as-text, case variants, `%` and `_`, non-ASCII and
  emoji; sometimes values of the "wrong" type for the column; random indexes;
* queries built as syntax trees: joins (inner, left, cross, self-joins) with
  equality, inequality and arbitrary ON conditions, WHERE predicates up to
  three levels deep, aggregates with GROUP BY and HAVING, DISTINCT, ORDER BY,
  LIMIT/OFFSET, and SELECTs with no FROM.

`Rng` only ever calls `random.random()`, the one function Python promises is
reproducible across versions, so a seed means the same thing everywhere.

`fuzz.py` loads the tables into SQLite, into sqlmini with the optimizer on,
and into sqlmini with it off; runs each query on all three; and compares:

* as a multiset of rows, with INTEGER and REAL kept apart;
* if the query has ORDER BY, the sort-key columns must be in the same order;
* a query both engines refuse is counted separately;
* a crash (any exception that is not a `SqlError`) is always a mismatch.

`run_seed` does one seed, `run_fuzz` many (optionally in parallel processes),
`replay` prints one seed as a runnable SQL script with the verdict after each
query.

## 14. `csvload.py` and `cli.py`

`load_csv` reads with Python's `csv` module, infers INTEGER / REAL / TEXT per
column when no types are given, and reports ragged rows with the line number.
`cli.py` is argparse with five subcommands; every numeric flag is validated,
every expected failure is one line on stderr, and exit codes are 0 / 1 / 2 /
130.

## Interview questions

**1. Why does `WHERE x = NULL` return nothing, and how did you get NULL right?**

In SQL, NULL means "unknown", so `x = NULL` is not true or false, it is
unknown, and WHERE only keeps rows where the condition is true. I represent
NULL as Python `None` and make every operator handle it explicitly in
`evaluator.py`: comparisons return `None` if either side is `None`; AND and
OR follow the three-valued truth tables (`FALSE AND NULL` is false,
`TRUE AND NULL` is NULL). The tricky ones were `IN` (`2 IN (1, NULL)` is
NULL, not false, so `NOT IN` with a NULL in the list never returns true) and
joins (a NULL key must never match in a hash join, even another NULL). I did
not trust myself on this: one of the planted bugs makes a comparison with
NULL return false instead of NULL, and the fuzzer catches it in 4 of every 5
seeds, mostly through `NOT (a < b)`.

**2. Why is pushing a filter below a LEFT JOIN dangerous?**

`SELECT ... FROM a LEFT JOIN b ON a.k = b.k WHERE b.x IS NULL` asks for the
rows of `a` that have no match. If I push `b.x IS NULL` down into `b`, I
filter `b` first, the join then finds no match for more rows of `a`, pads
them with NULLs, and returns rows that should not be there. The WHERE runs
*after* the join has added its NULLs, so a condition on the nullable side
must stay above it. A condition on the preserved side (`a`) is safe to push.
An ON condition on `b` alone is also safe to push into `b`, because it only
decides which `b` rows can match. I planted exactly this bug; the fuzzer
finds it in about half the seeds, and only in the optimized engine, which
points straight at the optimizer.

**3. Hash join or nested loop: how do you choose, and what is the cost?**

By rule, not by cost: if the join condition contains at least one
`left_expression = right_expression`, I use a hash join on those keys and
check the rest of the condition on each match. Otherwise nested loop, which
works for any condition. Hash join is O(n + m) instead of O(n × m). On the
OpenFlights data, joining 67,663 routes with 7,698 airports takes 0.13 s as
a hash join and 268 s as a nested loop.
What I do not do: pick the smaller side to build on (I always build on the
right), reorder joins, or use an index for the inner side. A real optimizer
does all three using statistics. Mine has none.

**4. How do you know the engine is correct?**

Three layers. Unit tests for each stage (about 500). A list of ~100 queries
that are run on sqlmini and on SQLite inside the test suite. And the fuzzer:
random tables and queries, run on SQLite and on sqlmini with and without the
optimizer, results compared as multisets. The README has the real count. To
show the fuzzer is not just saying "fine", four deliberate bugs sit behind a
hidden flag and each is caught. What this does *not* prove: anything outside
what the generator produces. Tables are small (30 rows at most), there are no
subqueries, and I match one specific reference (SQLite), including some of
its unusual choices.

**5. What did the fuzzer actually find?**

Fewer bugs than I expected in evaluation, because I had read SQLite's
datatype documentation before writing `values.py`. What it did find were
things I had not thought about: `ORDER BY -1` and `ORDER BY +2` are column
positions in SQLite, not constants; `SUM` over text that looks like an
integer returns an integer, although the documentation says it returns a
float; and two cases where SQL simply does not define the answer (which of
`0` and `0.0` a `DISTINCT` or a `LIMIT` keeps), where I had to change the
comparison rather than the engine. Each one is in the README log.

**6. Why is SQLite so much faster, and what would you do about it?**

SQLite is C, compiles each query to bytecode for a tight virtual machine, and
has a real planner that uses indexes for joins. sqlmini is Python: every row
is a tuple object, every operator call is a Python function call, and every
expression is a chain of closures. On my benchmark the gap is between about
1x (a query that just returns 2,354 rows through an index) and about 72x
(joins where SQLite uses an index on the join key). The next steps would be
an index nested-loop join, choosing the build side by row count, and
processing rows in batches instead of one `next()` call per row.
