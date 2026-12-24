# Changelog

## 0.1.0 - 2026-12-24

First release.

- Hand-written lexer and recursive-descent parser for a SQL subset:
  CREATE TABLE, CREATE INDEX, INSERT, SELECT with WHERE, INNER / LEFT / CROSS
  JOIN, GROUP BY, HAVING, ORDER BY, LIMIT / OFFSET, DISTINCT, the aggregates
  COUNT / SUM / AVG / MIN / MAX (with DISTINCT), arithmetic, comparisons,
  AND / OR / NOT, IN, BETWEEN, LIKE, IS NULL, and EXPLAIN [ANALYZE].
- Types INTEGER, REAL, TEXT and NULL with three-valued logic and SQLite's
  type-affinity and comparison rules.
- Planner, plus a rule-based optimizer: constant folding, predicate pushdown,
  hash join selection, index selection, projection pruning.
- Volcano-style executor (open / next / close): sequential scan, index scan,
  filter, project, nested-loop join, hash join, hash aggregate, sort, limit,
  distinct.
- B+tree index written from scratch, for equality, IN-list and range lookups.
- Differential fuzzer against SQLite (`sqlmini fuzz`) with exact seed replay,
  and four deliberately planted bugs to prove the fuzzer catches real mistakes.
- CSV loader with type inference.
- `sqlmini repl | run | explain | fuzz | load-csv`.
