"""The fuzzer itself: it must be repeatable, clean on the real engine, and it
must catch every deliberately planted bug."""

from __future__ import annotations

import sqlite3

import pytest

from sqlmini.fuzz import compare_results, replay, run_fuzz, run_seed
from sqlmini.fuzzgen import Query, Rng, make_queries, make_schema, setup_sql


def generated(seed: int) -> list[str]:
    rng = Rng(seed)
    tables = make_schema(rng)
    return setup_sql(tables) + [q.sql for q in make_queries(rng, tables, 15)]


def test_same_seed_gives_exactly_the_same_sql():
    assert generated(42) == generated(42)
    assert generated(42) != generated(43)


def test_seed_zero_is_pinned():
    """Pins the generator: if this changes, old seeds no longer replay."""
    statements = generated(0)
    assert statements[0] == "CREATE TABLE t0 (c0 INTEGER, c1 INTEGER, c2 REAL, c3 INTEGER)"
    assert statements[-1] == (
        "SELECT DISTINCT COUNT(*) AS o0, x0.c3 AS o1, COUNT(*) AS o2, MAX(DISTINCT 6.0) AS o3 "
        "FROM t0 AS x0 WHERE x0.c0 NOT BETWEEN (-3) AND (x0.c1 - x0.c1) "
        "GROUP BY x0.c2, x0.c3 ORDER BY o0, 2"
    )


def test_rng_helpers_stay_in_range():
    rng = Rng(1)
    assert all(0 <= rng.below(7) < 7 for _ in range(500))
    assert all(3 <= rng.between(3, 5) <= 5 for _ in range(500))
    assert sorted(rng.shuffled(list(range(20)))) == list(range(20))
    assert {rng.weighted([("a", 1), ("b", 3)]) for _ in range(200)} == {"a", "b"}


def test_generated_sql_is_valid_for_sqlite():
    """Every generated statement must be accepted by the reference engine,
    apart from the few that both engines refuse on purpose (bad ORDER BY position)."""
    refused = 0
    total = 0
    for seed in range(30):
        rng = Rng(seed)
        tables = make_schema(rng)
        conn = sqlite3.connect(":memory:")
        for statement in setup_sql(tables):
            conn.execute(statement)
        for query in make_queries(rng, tables, 15):
            total += 1
            try:
                conn.execute(query.sql).fetchall()
            except sqlite3.Error:
                refused += 1
        conn.close()
    assert total > 450 and refused < total * 0.01


def test_real_engine_has_no_mismatches_on_60_seeds():
    """A smoke test. The README run and the CI job use far more seeds."""
    report = run_fuzz(60)
    assert report.mismatches == [], report.mismatches[0].to_dict()
    assert report.queries > 1400
    assert report.nonempty > report.queries * 0.4  # most queries return rows, not nothing
    for operator in (
        "HashJoin",
        "NestedLoopJoin",
        "IndexScan",
        "HashAggregate",
        "Sort",
        "Limit",
        "Distinct",
    ):
        assert report.operators[operator] > 20, operator


@pytest.mark.parametrize(
    "bug, seeds",
    [("null-compare", 15), ("floor-div", 15), ("leftjoin-pushdown", 15), ("index-bound", 60)],
)
def test_each_planted_bug_is_caught(bug, seeds):
    report = run_fuzz(seeds, bugs=frozenset([bug]))
    assert report.mismatches, f"the fuzzer missed the planted bug {bug}"
    assert all(m.kind in ("rows", "order") for m in report.mismatches)


def test_optimizer_only_bugs_are_blamed_on_the_optimized_engine():
    report = run_fuzz(15, bugs=frozenset(["leftjoin-pushdown"]))
    assert {m.engine for m in report.mismatches} == {"optimized"}


def test_replay_reproduces_a_failure_exactly():
    first = run_fuzz(5, bugs=frozenset(["null-compare"])).mismatches[0]
    report, transcript = replay(first.seed, bugs=frozenset(["null-compare"]))
    again = report.mismatches[0]
    assert (again.query_index, again.sql, again.expected, again.got) == (
        first.query_index,
        first.sql,
        first.expected,
        first.got,
    )
    assert "-- MISMATCH" in transcript and first.sql in transcript
    assert transcript.startswith(f"-- sqlmini fuzz, seed {first.seed}")


def test_replay_transcript_is_runnable_sql():
    _, transcript = replay(3)
    conn = sqlite3.connect(":memory:")
    conn.executescript(transcript)  # comments and all
    conn.close()


def test_parallel_run_gives_the_same_report_as_serial():
    serial = run_fuzz(12, queries_per_seed=6)
    parallel = run_fuzz(12, queries_per_seed=6, workers=2)
    a, b = serial.to_dict(), parallel.to_dict()
    a.pop("seconds"), b.pop("seconds")
    assert a == b


def test_start_offset_selects_the_same_seeds():
    whole = run_fuzz(6, queries_per_seed=5)
    tail = run_fuzz(3, start=3, queries_per_seed=5)
    assert tail.queries == sum(run_seed(s, 5).queries for s in (3, 4, 5))
    assert whole.queries > tail.queries


# ------------------------------------------------------------ the comparator


def q(order_keys=(), ties=False) -> Query:
    return Query("", list(order_keys), False, [], ties)


def test_compare_ignores_row_order_without_order_by():
    assert compare_results(q(), [(1,), (2,)], [(2,), (1,)]) is None


def test_compare_counts_duplicates():
    assert compare_results(q(), [(1,), (1,), (2,)], [(1,), (2,), (2,)]) == "rows"
    assert compare_results(q(), [(1,)], [(1,), (1,)]) == "rows"
    assert compare_results(q(), [], [(None,)]) == "rows"


def test_compare_tells_integer_from_real_and_null_from_empty():
    assert compare_results(q(), [(1,)], [(1.0,)]) == "rows"
    assert compare_results(q(), [(None,)], [("",)]) == "rows"
    assert compare_results(q(), [(0,)], [(None,)]) == "rows"
    assert compare_results(q(), [("1",)], [(1,)]) == "rows"


def test_compare_checks_sort_key_sequence():
    assert compare_results(q([0]), [(1, "a"), (2, "b")], [(2, "b"), (1, "a")]) == "order"
    # rows tied on the sort key may come in either order
    assert compare_results(q([0]), [(1, "a"), (1, "b")], [(1, "b"), (1, "a")]) is None
    assert compare_results(q([1, 0]), [(2, "a"), (1, "b")], [(2, "a"), (1, "b")]) is None


def test_compare_accepts_int_real_ties_only_where_sql_allows_them():
    assert compare_results(q(ties=True), [(1,)], [(1.0,)]) == "tie"
    assert compare_results(q(ties=True), [(1,)], [(2.0,)]) == "rows"
    assert compare_results(q(ties=False), [(1,)], [(1.0,)]) == "rows"
