# sqlmini

**A small SQL database engine written from scratch in Python, checked against
SQLite on more than a million random queries.**

sqlmini reads SQL text and runs it: a hand-written lexer and parser, a
planner, a rule-based query optimizer, a B+tree index, and a Volcano-style
executor. It also ships the thing that makes it trustworthy: a fuzzer that
invents random tables and random queries, runs every query on sqlmini and on
SQLite, and compares the answers. About 5,100 lines of Python, **no runtime
dependencies** (standard library only).

[![CI](https://github.com/IamSaketKukatkar/sqlmini/actions/workflows/ci.yml/badge.svg)](https://github.com/IamSaketKukatkar/sqlmini/actions/workflows/ci.yml)

## Why this exists

A query engine is easy to get *almost* right. `SELECT name FROM t WHERE
city = 'Pune'` works on the first try. Then someone has a NULL in `city`, or
writes `NOT IN` with a NULL in the list, or filters on the right-hand table
of a LEFT JOIN, and the engine quietly returns the wrong rows. No crash, no
error, just a wrong answer. The same is true of query optimizers: a rewrite
that is "obviously" equivalent often is not, once NULLs are involved.

Hand-written tests do not find these, because the person writing the test
has the same blind spots as the person who wrote the code. So this project
has two halves:

1. **Build it**: lexer, parser, planner, optimizer, index, executor.
2. **Try to break it**: generate queries nobody would think to write, run
   them on a database everyone trusts (SQLite), and compare. To prove the
   comparison is not just saying "fine" to everything, the project ships
   four deliberate bugs and shows the fuzzer catching each one.

## Quick start

```bash
pip install -e .                      # Python 3.11+, nothing else needed

sqlmini run examples/demo.sql         # run a script
sqlmini repl                          # interactive prompt
sqlmini explain "SELECT 1 + 2"        # show the plan for a query

# Compare 1,000 seeds of random queries against SQLite (about 27,000 queries)
sqlmini fuzz --seeds 1000 --workers 4

# Load a CSV (types are worked out from the data) and query it
sqlmini load-csv people.csv --table people -q "SELECT COUNT(*) FROM people"
```

## Real results

All numbers below come from runs on **24 Dec 2026**, on a **MacBook with an
Apple M5 (10 cores, 16 GB), macOS 26.6, Python 3.12.16, SQLite 3.55.0**. The
raw output of every run is in [`docs/results/`](docs/results/), and
[`scripts/reproduce.sh`](scripts/reproduce.sh) re-runs all of it (about an
hour here; most of that is the three "optimizer off" joins). The machine
was busy with other work during these runs, so wall-clock times are on the
slow side; the benchmark section uses CPU time for that reason.

### 1. Differential fuzzing against SQLite

Each "seed" is one complete experiment: 1 to 3 random tables with random
rows and indexes, then 25 random queries (plus a full dump of each table).
Every query runs three times: on SQLite, on sqlmini with the optimizer on,
and on sqlmini with the optimizer off. All three must return the same rows.

```
$ sqlmini fuzz --seeds 40000 --workers 8 --verbose
seeds 0..39999, 25 random queries per seed
reference: SQLite 3.55.0 (Python's built-in sqlite3 module)
queries compared:           1078596
  returned at least one row: 674445
  refused by both engines:   1147 (not counted above)
  1-vs-1.0 ties accepted:    17
mismatches:                 0
seeds with a mismatch:      0
time:                       549.7 s
query features: aggregate 287710, cross join 62558, distinct 149054, group by 201345,
  having 80583, inner join 311802, left join 249128, limit 192071,
  minimal parentheses 316254, no FROM 39969, order by 498933, order by hidden 31333,
  table dump 79743
plan operators: Distinct 149054, Filter 172199, HashAggregate 287710, HashJoin 311514,
  IndexScan 59913, Limit 192071, NestedLoopJoin 237763, OneRow 39969, Project 1078596,
  SeqScan 1012599, Sort 529119
```

**1,078,596 queries, each checked with the optimizer on and off, 0
mismatches.** Reading the other lines honestly:

* 674,445 of them (63%) returned at least one row. A fuzzer whose queries
  mostly return nothing proves little, so the tool reports this.
* The "plan operators" line counts how many queries used each operator in
  the optimized plan. Every operator is exercised tens of thousands of
  times, including the index scan (59,913 plans).
* 1,147 queries were refused by both engines. Every one I looked at (91 of
  91 in the first 3,000 seeds) is the same case: an `ORDER BY` with a column
  position that is out of range, which both engines reject.
* 17 queries were accepted as "ties". That is explained in the log below
  (items 2 and 4); they are counted, not hidden.

How results are compared:

* As a **multiset** of rows: order does not matter unless the query says so,
  but duplicates and types do (`1` and `1.0` are different, NULL and `''`
  are different).
* With `ORDER BY`, the sort-key columns must also appear in the same order.
* `LIMIT` is only generated together with an `ORDER BY` over every output
  column. Otherwise SQL does not say which rows survive, and two correct
  engines may disagree.
* Any Python exception that is not a clean SQL error counts as a mismatch.

Seeds replay exactly. The generator only uses `random.random()`, which Python
guarantees to be reproducible, and the same 1,500 seeds gave the same 40,389
queries and 0 mismatches under Python 3.11.18, 3.13.18 and 3.15.1 (the last
one with SQLite 3.53.4). I also re-ran the SQL of the first 3,000 seeds on
SQLite 3.51.0: all 80,941 results were identical to 3.55.0.

#### The planted bugs

A fuzzer that reports "0 mismatches" might be broken itself. So four
deliberate bugs sit behind a hidden flag (`--bug`, not shown in `--help`).
2,000 seeds each (53,876 queries):

| planted bug | what it breaks | seeds that caught it | mismatching queries | first seed |
|---|---|---|---|---|
| `null-compare` | `a < NULL` gives FALSE instead of NULL | 1,606 of 2,000 (80%) | 3,499 | 0 |
| `floor-div` | `-7 / 2` gives -4 (floor) instead of -3 (truncate) | 804 (40%) | 1,085 | 0 |
| `leftjoin-pushdown` | optimizer pushes a WHERE filter under the NULL side of a LEFT JOIN | 1,038 (52%) | 1,505 | 1 |
| `index-bound` | index range scan treats `<` as `<=` | 105 (5%) | 113 | 4 |

The two optimizer bugs are reported as "optimized" only: the unoptimized
engine still agrees with SQLite, which points straight at the optimizer. A
caught bug looks like this (real output):

```
$ sqlmini fuzz --seeds 2000 --workers 8 --show 1 --bug index-bound
...
mismatches:                 113
seeds with a mismatch:      105

MISMATCH seed 4, query 17 (rows, optimized)
  SELECT x0.c0 AS o0, x0.c0 AS o1, (x0.c0 - x0.c1) / x0.c1 AS o2, '10' LIKE '_b%' AS o3 FROM t0 AS x0 WHERE x0.c0 < 6
  sqlite : [(-1, -1, -1, 0), (3, 3, -2, 0)]
  sqlmini: [(-1, -1, -1, 0), (3, 3, -2, 0), (6, 6, 0, 0)]

replay one with: sqlmini fuzz --replay 4
```

`sqlmini fuzz --replay 4` prints that seed as a plain SQL script (the CREATE
TABLE, INSERT and CREATE INDEX statements and all the queries) with the
verdict after each query, so it can be pasted into the `sqlite3` shell.

#### What the fuzzer found while I was building this (honest log)

The very first run (200 seeds, 5,388 queries) had exactly one mismatch. That
is fewer than I expected, and the reason is not that I am careful: before
writing the value code I read SQLite's
[datatype](https://www.sqlite.org/datatype3.html) and
[NULL handling](https://www.sqlite.org/nulls.html) pages and copied the rules
listed further down, so the usual traps were already closed. What the fuzzer
found were the things I had *not* read about:

1. **`ORDER BY -3` is a column position, not a constant.** I treated only a
   bare integer as a position. SQLite also treats `-3`, `+8` and `+(-1)` as
   positions (and then rejects them as out of range), while sqlmini sorted by
   the constant and returned rows. 1 mismatch in the first 5,388 queries, 4
   more in the next 161,737 with the unary-plus forms. Fixed in
   `planner.resolve_order`.
2. **Which of `0` and `0.0` does `DISTINCT` keep?** `SELECT DISTINCT` and
   `GROUP BY` treat the integer 0 and the real 0.0 as the same value, and SQL
   does not say which one is returned. SQLite and sqlmini sometimes picked
   differently. 3 in 161,737 queries. Neither engine is wrong, so the fix is
   in the comparison: for queries that use DISTINCT, GROUP BY, MIN, MAX or
   LIMIT, results that differ only in INTEGER-versus-REAL on equal numbers
   are accepted and counted (the "ties" line: 17 in the final run). Every
   other query is still compared type-strictly.
3. **`SUM` of text that looks like an integer.** SQLite's
   [documentation](https://www.sqlite.org/lang_aggfunc.html) says that if any
   input to `sum()` is neither an integer nor NULL the result is a
   floating-point value. In practice SQLite 3.55 returns the integer 800 for
   `SUM('10')` over 80 rows; only text that is not a whole number makes the
   result REAL. I only found this after widening the generator to put any
   kind of column inside SUM and AVG (6 mismatches in 161,708 queries).
   sqlmini now matches the behaviour, not the documentation.
4. **`0` versus `-0.0` under `LIMIT`.** An `ORDER BY` over every column is
   still not a total order when one row has `0` and another `-0.0`: they
   compare equal, so `LIMIT` may keep either. 1 in 161,708 queries. Same
   resolution as item 2.

After those four, the 1,078,596-query run above was clean. Three more bugs
were found by ordinary tests, not by the fuzzer: the constant folder crashed
on an expression it should have left alone, `sqlmini run -` crashed on input
that was not UTF-8, and a script file with Windows line endings silently lost
the `\r` inside multi-line string literals.

### 2. Performance on real data

Data: the [OpenFlights](https://openflights.org/data.php) airport, airline
and route files (from <https://github.com/jpatokal/openflights>, Open
Database License 1.0): **7,698 airports, 6,162 airlines, 67,663 routes**,
3.9 MB of CSV. The files are not in this repository;
`scripts/fetch_openflights.py` downloads them. Loading all three takes
0.72 s, building the four indexes 0.12 s.

Each query is timed with all optimizer rules on, with one rule switched off
at a time, and with the optimizer off. Times are CPU milliseconds, best of 7
runs (configurations slower than 2 s are run once). Every configuration's
result is also compared with SQLite's: **all of them returned exactly the
same rows as SQLite.**

| query | rows | all rules | no index | no pushdown | no hash join | no pruning | optimizer off |
|---|---|---|---|---|---|---|---|
| Q1 point lookup (`airline_id = 24`) | 2,354 | **1.21** | 31.5 | = | = | 1.06 | 38.3 |
| Q2 range (`altitude BETWEEN 5000 AND 5200`) | 28 | **0.15** | 4.94 | = | = | 0.13 | 5.75 |
| Q3 join + filter (routes, airports in India) | 1,433 | **72.1** | 78.7 | 117 | 4,800 | 72.9 | 334,000 |
| Q4 three-table join + GROUP BY | 10 | **47.1** | 50.0 | 159 | 4,300 | 38.1 | 571,000 |
| Q5 GROUP BY over one table | 10 | **8.09** | = | = | = | 7.95 | same as no pruning |
| Q6 join of all routes with airports, COUNT | 1 | **127** | = | 147 | 268,000 | 148 | 298,000 |

`=` means that rule does not apply to the query, so the plan (and the time)
is the same as "all rules". The exact SQL is in `scripts/bench.py` and in
`docs/results/bench.json`.

The same queries on SQLite 3.55.0 (through Python's `sqlite3`, in memory),
in CPU milliseconds:

| query | sqlmini, all rules | SQLite, same 4 indexes | SQLite, no indexes | SQLite, tuned | SQLite at its best is |
|---|---|---|---|---|---|
| Q1 | 1.21 | 1.33 | 3.68 | 1.23 | 1.0x faster |
| Q2 | 0.15 | 0.02 | 0.56 | 0.02 | 7.0x faster |
| Q3 | 72.1 | 796 | 55.1 | 1.01 | 72x faster |
| Q4 | 47.1 | 2.88 | 47.6 | 0.66 | 71x faster |
| Q5 | 8.09 | 1.93 | 3.01 | 1.83 | 4.4x faster |
| Q6 | 127 | 19.2 | 19.3 | 13.3 | 9.5x faster |

"Tuned" means SQLite also gets indexes on the join keys (`airports.id`,
`airlines.id`, `routes.src_id`, `routes.dst_id`) and an `ANALYZE`. sqlmini
could not use those: it has no index join and no statistics.

What the numbers say, good and bad:

* **The index works.** A lookup through the B+tree is 26 times faster than
  scanning 67,663 routes (Q1), and a range scan 32 times faster (Q2).
* **Hash join is the rule that matters most.** Without it, the join of all
  routes with all airports (Q6) takes 268 seconds instead of 0.127: about
  2,100 times slower. That is the difference between looking at 521 million
  row pairs and building one hash table.
* **Pushdown helps less, but it compounds.** On its own it is worth 1.2x to
  3.4x here (Q3, Q4, Q6). Its bigger job is to shrink a nested loop when
  there is no hash join: Q3 without hash join is 4.8 s because pushdown
  already cut the airports down to India; with the whole optimizer off it is
  334 s.
* **Optimizer off is 2,300 to 12,000 times slower on the three join
  queries.** Those runs take five to ten minutes each and were measured
  once.
* **Projection pruning does not pay off.** I expected building narrower rows
  to help. Measured, it is within noise on Q3, 14% faster on Q6, and *slower*
  on Q1, Q2 and Q4 (Q4: 47.1 ms with it, 38.1 ms without). Picking columns
  out of a stored tuple costs about as much as passing the tuple along
  whole. It stays in because it makes plans easier to read and would matter
  for wide tables, but on this data it is not a win, and I am not going to
  claim one.
* **SQLite is faster, as it should be.** At its best it is 1.0x (Q1, where
  most of the time goes into handing 2,354 rows to Python) to 72x (Q3)
  faster. The big gaps are the joins, where tuned SQLite walks an index on
  the join key and sqlmini hashes a whole table in Python.
* **One row goes the other way, and it needs a caveat.** With only the four
  shared indexes and no `ANALYZE`, SQLite takes 796 ms on Q3 against
  sqlmini's 72 ms; it is faster with no indexes at all (55 ms). That is
  SQLite's planner working without statistics, not a sign that sqlmini is
  fast: give SQLite an index on the join key and it answers in 1 ms.
* These are six queries on one small dataset on one machine. They show which
  rules matter; they are not a general benchmark.

## A real example run

`examples/demo.sql` is a tiny made-up shop (4 customers, 6 orders). Real
output, 24 Dec 2026:

```
$ sqlmini run examples/demo.sql
name   paid_orders  total
-----  -----------  -----
Asha   2            290.5
Chen   1            10.0
Bilal  0            NULL
Divya  0            NULL
(4 rows)
name
----
Asha
Chen
(2 rows)
name
-----
Bilal
(1 row)
name
-----
Divya
(1 row)
Project [c.name, o.amount]
  HashJoin INNER ON o.customer_id = c.id
    IndexScan orders AS o USING orders_customer (o.customer_id IN (1, 3)) cols=[customer_id, amount] FILTER o.amount > 20
    SeqScan customers AS c cols=[id, name]
```

The second, third and fourth results are the NULL lesson in three lines:
Divya's city is NULL, so she is in neither `city = 'Pune'` nor
`NOT (city = 'Pune')`; only `city IS NULL` finds her.

The last block is `EXPLAIN`. Read it bottom-up: scan `customers` keeping two
columns; look up `orders` through the index for customer 1 and 3, keep rows
with `amount > 20`; hash-join the two; output two columns. The same query
with `--no-optimize` shows what the planner produced before any rule ran:

```
$ sqlmini explain "SELECT c.name, o.amount FROM orders o JOIN customers c ON o.customer_id = c.id WHERE o.customer_id IN (1, 3) AND o.amount > 20" --init examples/demo.sql --no-optimize
Project [c.name, o.amount]
  Filter (o.customer_id IN (1, 3)) AND (o.amount > 20)
    NestedLoopJoin INNER ON o.customer_id = c.id
      SeqScan orders AS o
      SeqScan customers AS c
```

## What SQL is supported

```sql
CREATE TABLE [IF NOT EXISTS] t (col INTEGER | REAL | TEXT, ...)
CREATE INDEX [IF NOT EXISTS] name ON t (col)
INSERT INTO t [(col, ...)] VALUES (expr, ...), (...)
SELECT [DISTINCT] expr [AS name], ... | * | t.*
  FROM t [AS a] [, t2 | [INNER] JOIN t2 ON cond | LEFT [OUTER] JOIN t2 ON cond | CROSS JOIN t2] ...
  WHERE cond
  GROUP BY expr, ...   HAVING cond
  ORDER BY expr | position | output_name [ASC | DESC], ...
  LIMIT n [OFFSET m]
EXPLAIN [ANALYZE] SELECT ...
```

Expressions: `+ - * / %`, `= == != <> < <= > >=`, `AND OR NOT`,
`IS [NOT] NULL`, `[NOT] IN (list)`, `[NOT] BETWEEN a AND b`, `[NOT] LIKE`,
`COUNT(*)`, `COUNT / SUM / AVG / MIN / MAX ([DISTINCT] expr)`, `TRUE`,
`FALSE`, `NULL`, numbers, `'strings'`, `"quoted names"`, `--` and `/* */`
comments.

### SQLite behaviours matched on purpose

SQL leaves many details to the implementation. Wherever it does, sqlmini
does what SQLite does, because that is the reference it is tested against.

| behaviour | example |
|---|---|
| Integer division truncates toward zero | `7 / 2` is 3, `-7 / 2` is -3 |
| Division or modulo by zero is NULL, not an error | `1 / 0` is NULL |
| `%` takes the sign of the left operand | `-7 % 3` is -1 |
| Integer overflow in `+ - *` becomes a REAL | `9223372036854775807 + 1` is 9.22e18 |
| Integer overflow in `SUM` is an error | "integer overflow in SUM" |
| Column type affinity on INSERT | `'12'` into an INTEGER column is stored as 12; `7` into a REAL column as 7.0; `7` into a TEXT column as `'7'`; `'abc'` into an INTEGER column stays text |
| Affinity before a comparison | with `i` an INTEGER column, `i = '5'` is true for 5; with `s` a TEXT column, `s = 5` compares with the text `'5'` |
| `a IN (x, y)` uses only `a`'s affinity | as if written `a = +x OR a = +y` |
| Any number sorts before any text; NULL sorts first | `ORDER BY` puts NULLs first ascending, last descending |
| Text compares byte by byte | `'B' < 'a'` |
| Arithmetic on text uses its numeric prefix | `'7up' * 2` is 14, `'abc' + 1` is 1 |
| A value is "true" if it is a non-zero number | `WHERE 'abc'` keeps nothing |
| `LIKE` ignores case for ASCII letters only | `'a' LIKE 'A'` is true, `'é' LIKE 'É'` is false |
| `SUM` of integer-looking text stays an integer | see log item 3 |
| `ORDER BY 2`, `ORDER BY +2`, `ORDER BY -2` are column positions | see log item 1 |
| `AVG` is always REAL; `SUM` of nothing is NULL; `COUNT` of nothing is 0 | |

### Deliberately different from SQLite

* **A column that is neither grouped nor aggregated is an error.**
  `SELECT name, COUNT(*) FROM t` returns an arbitrary `name` in SQLite. That
  is almost always a mistake, so sqlmini refuses it, as standard SQL does.
* **Output-column aliases are only visible in `ORDER BY`.** SQLite also lets
  `WHERE` and `GROUP BY` use them.
* **`GROUP BY 1` is refused.** SQLite reads it as "the first output column".
* **`SELECT DISTINCT ... ORDER BY x` needs `x` in the SELECT list.**
* **`HAVING` needs `GROUP BY` or an aggregate.**

### Not supported

Subqueries, `UNION`, `RIGHT` / `FULL` join, `USING`, `CASE`, `CAST`, scalar
functions (`ABS`, `LENGTH`, ...), `||`, `LIKE ... ESCAPE`, `IS` with anything
but NULL, `UPDATE`, `DELETE`, `DROP`, `ALTER`, transactions, `PRIMARY KEY` /
`UNIQUE` / `NOT NULL` / `DEFAULT`, the BLOB type, multi-column indexes,
`NULLS FIRST/LAST`, `LIMIT a, b`, window functions. All of them are refused with a
one-line error. The common ones (subqueries, scalar functions, RIGHT / FULL
join, constraints, `ESCAPE`, `LIMIT a, b`) are named in the message; the rest
get a plain "expected ... but found ..." with line and column. Nothing is
written to disk.

## How it works, step by step

Take `SELECT c.name FROM orders o JOIN customers c ON o.customer_id = c.id
WHERE o.amount > 20`.

1. **Lexer** (`lexer.py`). The text becomes tokens: keyword `SELECT`, name
   `c`, `.`, name `name`, keyword `FROM`, ... One pass, character by
   character, remembering line and column for error messages.
2. **Parser** (`parser.py`). A recursive-descent parser: one small function
   per grammar rule. The chain of functions for expressions (`or_expr` calls
   `and_expr` calls `not_expr` ...) is what gives `1 + 2 * 3` and
   `NOT a = b` their meaning. The result is a tree of small immutable objects.
3. **Planner** (`planner.py`). Looks up every name in the catalog and
   replaces it with a column id. Builds the first plan in the order SQL
   defines: join the tables, filter with WHERE, group, filter with HAVING,
   compute the SELECT list, DISTINCT, sort, limit. This plan is correct but
   naive: the filter sits on top of a nested-loop join.
4. **Optimizer** (`optimizer.py`). Five rules rewrite the plan:
   constants are computed once; `o.amount > 20` moves down onto `orders`; the
   join becomes a hash join because its condition is an equality; a filter on
   an indexed column becomes an index lookup; scans stop producing columns
   nobody reads.
5. **Executor** (`executor.py`). Each plan node becomes an iterator with
   `open()`, `next()` and `close()`. Asking the top iterator for a row makes
   it ask its input, and so on down to the table scans. Rows flow up one at a
   time, which is why `LIMIT 10` stops the scan after ten rows.
6. **Values** (`values.py`, `evaluator.py`). Each expression was compiled
   into a Python function when the executor was built. These functions carry
   the NULL rules: a comparison with NULL is NULL, and WHERE keeps a row only
   when its condition is TRUE.

[`docs/WALKTHROUGH.md`](docs/WALKTHROUGH.md) goes through every file and the
key functions.

## What this follows, and where it falls short

* **Volcano iterators.** Goetz Graefe, "Volcano: An Extensible and Parallel
  Query Evaluation System", IEEE Transactions on Knowledge and Data
  Engineering 6(1), 1994, pages 120-135
  (<https://doi.org/10.1109/69.273032>; I read the scanned copy at
  <https://paperhub.s3.amazonaws.com/dace52a42c07f7f8348b08dc2b186061.pdf>,
  the DOI link itself returned an empty page to my script). The paper's rule
  is that "all algebra operators are implemented as iterators", each with
  open, next and close. sqlmini's executor is that model, including the
  detail that a hash-based operator does its build phase inside `open`.
  **What I left out:** the other half of the paper's title. Volcano's
  *exchange* operator runs parts of a plan in parallel; sqlmini is
  single-threaded. Volcano also has a buffer manager and files on disk;
  sqlmini keeps everything in Python lists.
* **Finding logic bugs in databases.** Manuel Rigger and Zhendong Su built
  SQLancer (<https://github.com/sqlancer/sqlancer>) around three ideas:
  Pivoted Query Synthesis (<https://arxiv.org/abs/2001.04174>), Non-Optimizing
  Reference Engine Construction, NoREC (<https://arxiv.org/abs/2007.08292>),
  and Ternary Logic Partitioning (<https://doi.org/10.1145/3428279>; that
  page returned 403 to my script, so I read the abstract through
  <https://api.crossref.org/works/10.1145/3428279> and could not read the
  full text). The PQS abstract explains why they needed something new:
  differential testing "is ineffective for DBMS, because each DBMS typically
  supports its own SQL dialect."
  **How sqlmini relates:** it uses plain differential testing, the older and
  simpler technique, and gets away with it for exactly the reason that
  sentence gives: I control the dialect. sqlmini was written to match
  SQLite's semantics on a small subset, so the two can be compared directly.
  Comparing the optimized engine with the unoptimized one is the same idea
  as NoREC, but far easier here, because I can simply switch my optimizer
  off; NoREC's contribution is doing it for engines where you cannot.
  **What I did not build:** PQS and TLP need no reference database at all.
  Mine does, so it can never test a feature SQLite lacks, and it inherits
  SQLite's own choices as "the truth". SQLancer also reduces a failing case
  to a minimal one; sqlmini only replays the seed.
* **SQLite's documentation** for the semantics:
  [NULL handling](https://www.sqlite.org/nulls.html),
  [datatypes, affinity and comparison](https://www.sqlite.org/datatype3.html),
  [expressions and operator precedence](https://www.sqlite.org/lang_expr.html),
  [SELECT and ORDER BY](https://www.sqlite.org/lang_select.html),
  [aggregate functions](https://www.sqlite.org/lang_aggfunc.html).
* **Compared with a real engine**, the optimizer is the weakest part. It has
  no statistics and no cost model, so it never reorders joins, always builds
  the hash table on the right-hand input even when the left is smaller, and
  uses an index whenever one matches even if a scan would be cheaper. There
  is no index join, no sort-merge join, and a sort or hash table that does
  not fit in memory simply fails. PostgreSQL and SQLite both do all of this.

## Design decisions and trade-offs

* **The naive plan is runnable.** The planner's output is executed as-is
  when the optimizer is off. This costs nothing and gives the fuzzer a second
  opinion on every single query.
* **Columns are ids, not positions.** Expressions refer to columns by a
  unique id until the last moment. Moving a filter or dropping a column then
  needs no rewriting of expressions, which removes a whole class of
  optimizer bugs.
* **Expressions are compiled to closures.** Faster than walking the tree per
  row, and all NULL logic sits in one file.
* **One ordering everywhere.** `values.sort_key` is used by ORDER BY, by
  MIN/MAX and by the B+tree, so an index range scan cannot disagree with the
  comparison it replaces.
* **Matching SQLite instead of the SQL standard.** It makes exact comparison
  possible. The price is some unusual behaviour (`'abc' + 1` is 1).
* **Rule-based, not cost-based.** Simple to explain and to test rule by
  rule; see above for what it costs.
* **`LIKE` without regular expressions.** Patterns come from the user; a
  regex translation can take exponential time. The matcher here is at worst
  O(length of text × length of pattern).

## Command reference and exit codes

| command | what it does |
|---|---|
| `sqlmini repl` | interactive prompt; `.help`, `.tables`, `.schema`, `.optimizer on\|off`, `.quit` |
| `sqlmini run FILE` | run a script (`-` reads standard input); `--json` for machine-readable output |
| `sqlmini explain "SQL"` | print the plan; `--analyze` also runs it and shows rows per operator |
| `sqlmini fuzz` | `--seeds N`, `--start S`, `--queries Q`, `--workers W`, `--replay SEED`, `--json`, `--verbose` |
| `sqlmini load-csv FILE --table T` | `--columns "a INTEGER, b TEXT"`, `--no-header`, `--null TEXT`, `--delimiter C`, `-q SQL`, `--repl`, `--json` |

`repl`, `run`, `explain` and `load-csv` also take `--csv NAME=PATH` (load a
CSV with a header row first), `--init FILE` (run a script first) and
`--no-optimize`.

| exit code | meaning |
|---|---|
| 0 | success |
| 1 | a SQL statement failed, or the fuzzer found a mismatch |
| 2 | bad usage: unknown flag, invalid value, file missing or unreadable |
| 130 | interrupted with Ctrl-C |

Errors are one plain line on standard error, for example
`error in statement 2: no such table: nowhere`. Never a traceback.

## Limitations

* It is an in-memory teaching engine. Nothing is saved, there are no
  transactions, and one query runs at a time.
* The SQL subset is small (see "Not supported"). There is no way to change
  or delete a row.
* "0 mismatches" covers what the generator produces and nothing else: tables
  of at most 30 rows, at most 3 tables per query, expressions at most a few
  levels deep, and values from small pools. It says nothing about large
  inputs, and the reference is one database (SQLite 3.55.0, spot-checked on
  3.51.0 and 3.53.4).
* The fuzzer does not shrink a failing query to a minimal one.
* It is slow. See the benchmark: Python, one row at a time.
* A query that needs more memory than the machine has (a huge cross join, a
  sort of a huge table) will exhaust memory; there are no resource limits.
* CI runs on Linux, macOS and Windows, but I have only run the code on
  macOS myself.

## Project layout

```
sqlmini/
  lexer.py       text -> tokens
  nodes.py       syntax tree, SQL printer
  parser.py      recursive-descent parser
  values.py      NULL, types, affinity, comparison, arithmetic, LIKE
  btree.py       B+tree index
  catalog.py     tables and indexes
  plan.py        plan nodes, EXPLAIN printer
  planner.py     name lookup, first plan
  evaluator.py   expressions -> Python functions (three-valued logic)
  optimizer.py   the five rules
  executor.py    Volcano iterators
  engine.py      Database: execute, explain
  fuzzgen.py     random schemas, data and queries
  fuzz.py        differential runner, comparison, replay
  csvload.py     CSV loader with type inference
  cli.py         command line
scripts/
  reproduce.sh         re-run every number in this README
  bench.py             the benchmark
  fetch_openflights.py download the benchmark data
examples/demo.sql
docs/WALKTHROUGH.md    every file explained, plus interview questions
docs/results/          raw output of the runs quoted above
tests/                 498 tests
```

## Running tests

```bash
python -m venv .venv && .venv/bin/pip install -e ".[dev]"
.venv/bin/pytest -q                 # 498 tests, about 10 s
.venv/bin/ruff check . && .venv/bin/ruff format --check .
.venv/bin/bandit -r sqlmini -ll
.venv/bin/pip-audit
```

The suite never touches the network. About 100 of the tests run a query on
both sqlmini and SQLite and compare; the B+tree is checked against a sorted
list after random inserts; each optimizer rule is tested alone and in every
combination with the others; and a 60-seed fuzz run plus all four planted
bugs are part of the suite.
