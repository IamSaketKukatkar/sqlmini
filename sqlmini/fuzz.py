"""Differential fuzzing: run the same random queries on sqlmini and on SQLite.

For each seed:

1. Generate random tables, rows and indexes (``fuzzgen``).
2. Load them into three databases: SQLite (the reference), sqlmini with the
   optimizer on, and sqlmini with the optimizer off.
3. Run each random query on all three and compare the results.

Results are compared as multisets (bags) of rows, because without ORDER BY a
database may return rows in any order. When the query has an ORDER BY, the
sort-key columns must also come out in the same sequence, and when the ORDER
BY covers every output column the two row lists must be identical.

A run is fully determined by (seed, queries per seed), so any reported
mismatch can be replayed with ``sqlmini fuzz --replay SEED``.
"""

from __future__ import annotations

import sqlite3
import time
from collections import Counter
from dataclasses import dataclass, field

from .engine import Database
from .errors import SqlError
from .fuzzgen import Query, Rng, make_queries, make_schema, setup_sql
from .parser import parse_script
from .plan import explain_lines

DEFAULT_QUERIES_PER_SEED = 25
FUZZ_INDEX_ORDER = 3


@dataclass(slots=True)
class Mismatch:
    seed: int
    query_index: int
    sql: str
    kind: str  # "rows", "order", "error", "crash", "should-fail"
    engine: str  # "optimized", "unoptimized" or "both"
    expected: str  # what SQLite returned
    got: str  # what sqlmini returned

    def to_dict(self) -> dict:
        return {
            "seed": self.seed,
            "query_index": self.query_index,
            "sql": self.sql,
            "kind": self.kind,
            "engine": self.engine,
            "sqlite": self.expected,
            "sqlmini": self.got,
        }


@dataclass(slots=True)
class SeedReport:
    seed: int
    queries: int = 0  # queries where SQLite gave an answer and results were compared
    both_failed: int = 0  # queries both engines refused (for example integer overflow)
    nonempty: int = 0  # compared queries that returned at least one row
    int_real_ties: int = 0  # agreed except 1 vs 1.0 where SQL allows either (see README)
    mismatches: list[Mismatch] = field(default_factory=list)
    tags: Counter = field(default_factory=Counter)
    operators: Counter = field(default_factory=Counter)


@dataclass(slots=True)
class FuzzReport:
    seeds: int = 0
    queries: int = 0
    both_failed: int = 0
    nonempty: int = 0
    int_real_ties: int = 0
    failed_seeds: list[int] = field(default_factory=list)
    mismatches: list[Mismatch] = field(default_factory=list)
    tags: Counter = field(default_factory=Counter)
    operators: Counter = field(default_factory=Counter)
    seconds: float = 0.0
    sqlite_version: str = sqlite3.sqlite_version

    def add(self, report: SeedReport) -> None:
        self.seeds += 1
        self.queries += report.queries
        self.both_failed += report.both_failed
        self.nonempty += report.nonempty
        self.int_real_ties += report.int_real_ties
        self.tags.update(report.tags)
        self.operators.update(report.operators)
        if report.mismatches:
            self.failed_seeds.append(report.seed)
            self.mismatches.extend(report.mismatches)

    def to_dict(self) -> dict:
        return {
            "seeds": self.seeds,
            "queries_compared": self.queries,
            "queries_both_engines_refused": self.both_failed,
            "queries_with_rows": self.nonempty,
            "int_real_ties_accepted": self.int_real_ties,
            "mismatches": len(self.mismatches),
            "failed_seeds": self.failed_seeds,
            "mismatch_kinds": dict(Counter(m.kind for m in self.mismatches)),
            "features": dict(sorted(self.tags.items())),
            "plan_operators": dict(sorted(self.operators.items())),
            "seconds": round(self.seconds, 2),
            "sqlite_version": self.sqlite_version,
            "first_mismatches": [m.to_dict() for m in self.mismatches[:20]],
        }


# -------------------------------------------------------------- comparing


def _canonical(value: object) -> tuple:
    """A sortable form of a value that also remembers INTEGER vs REAL."""
    if value is None:
        return (0, 0, "")
    if isinstance(value, str):
        return (2, 0, value)
    if isinstance(value, bytes):
        return (3, 0, value.hex())
    return (1, value, "r" if isinstance(value, float) else "i")


def canonical_rows(rows: list) -> list[tuple]:
    return [tuple(_canonical(v) for v in row) for row in rows]


def compare_results(query: Query, expected: list, got: list) -> str | None:
    """Return None if the two results agree, else "rows" or "order".

    Also returns "tie" when the results agree except for INTEGER-versus-REAL
    on equal numbers (1 against 1.0) in a query where SQL lets either be
    returned; the caller counts those separately and does not treat them as
    mismatches.
    """
    want = canonical_rows(expected)
    have = canonical_rows(got)
    verdict = None
    if sorted(want) != sorted(have):
        if not query.int_real_ties:
            return "rows"
        if sorted(_untyped(want)) != sorted(_untyped(have)):
            return "rows"
        verdict = "tie"
    if query.order_keys:
        # Compare the sort-key columns by value only: 1 and 1.0 tie in a sort,
        # so either may come first.
        keys = query.order_keys
        if [[r[k][:2] for k in keys] for r in want] != [[r[k][:2] for k in keys] for r in have]:
            return "order"
    return verdict


def _untyped(rows: list[tuple]) -> list[tuple]:
    return [tuple(v[:2] + ("",) if v[0] == 1 else v for v in row) for row in rows]


def _show(rows: list, limit: int = 12) -> str:
    text = repr(rows[:limit])
    if len(rows) > limit:
        text += f" ... ({len(rows)} rows)"
    return text


# ------------------------------------------------------------ one seed


def _run_sqlmini(db: Database, sql: str) -> tuple[str, object]:
    """Returns ("ok", rows), ("error", message) or ("crash", message)."""
    try:
        return "ok", db.execute(sql).rows
    except SqlError as exc:
        return "error", str(exc)
    except Exception as exc:  # noqa: BLE001  a crash is itself a finding to report
        return "crash", f"{type(exc).__name__}: {exc}"


def run_seed(
    seed: int,
    queries_per_seed: int = DEFAULT_QUERIES_PER_SEED,
    bugs: frozenset = frozenset(),
    transcript: list[str] | None = None,
) -> SeedReport:
    """Generate and check everything for one seed.

    If ``transcript`` is a list, a human-readable replay is appended to it.
    """
    rng = Rng(seed)
    tables = make_schema(rng)
    queries = make_queries(rng, tables, queries_per_seed)
    report = SeedReport(seed)

    reference = sqlite3.connect(":memory:")
    # A tiny B+tree node size, so that even a 10-row table gives a tree with
    # several levels and the split and leaf-chain code is exercised.
    optimized = Database(bugs=bugs, index_order=FUZZ_INDEX_ORDER)
    plain = Database(optimize=False, bugs=bugs)
    try:
        for statement in setup_sql(tables):
            reference.execute(statement)
            optimized.execute(statement)
            plain.execute(statement)
            if transcript is not None:
                transcript.append(statement + ";")

        for index, query in enumerate(queries):
            try:
                expected = reference.execute(query.sql).fetchall()
                sqlite_error = None
            except sqlite3.Error as exc:
                expected = []
                sqlite_error = str(exc)
            outcomes = {
                "optimized": _run_sqlmini(optimized, query.sql),
                "unoptimized": _run_sqlmini(plain, query.sql),
            }
            verdicts: dict[str, tuple[str, str] | None] = {}
            tie = False
            for engine, (status, payload) in outcomes.items():
                if status == "crash":
                    verdicts[engine] = ("crash", str(payload))
                elif sqlite_error is not None:
                    verdicts[engine] = (
                        None if status == "error" else ("should-fail", _show(payload))
                    )
                elif status == "error":
                    verdicts[engine] = ("error", str(payload))
                else:
                    kind = compare_results(query, expected, payload)
                    if kind == "tie":
                        tie = True
                        kind = None
                    verdicts[engine] = None if kind is None else (kind, _show(payload))
            if sqlite_error is not None and not any(verdicts.values()):
                report.both_failed += 1
            else:
                report.queries += 1
                report.nonempty += bool(expected)
                report.int_real_ties += tie
            report.tags.update(query.tags)
            _count_operators(optimized, query.sql, report.operators)

            bad = {e: v for e, v in verdicts.items() if v is not None}
            if bad:
                engine = "both" if len(bad) == 2 else next(iter(bad))
                kind, got = next(iter(bad.values()))
                want = f"error: {sqlite_error}" if sqlite_error is not None else _show(expected)
                report.mismatches.append(Mismatch(seed, index, query.sql, kind, engine, want, got))
            if transcript is not None:
                transcript.append("")
                transcript.append(f"-- query {index}")
                transcript.append(query.sql + ";")
                if bad:
                    transcript.append(f"-- MISMATCH ({kind}, {engine})")
                    transcript.append(f"--   sqlite : {want}")
                    transcript.append(f"--   sqlmini: {got}")
                elif sqlite_error is not None:
                    transcript.append(f"-- both engines refuse this: {sqlite_error}")
                else:
                    transcript.append(f"-- agree: {len(expected)} row(s)")
    finally:
        reference.close()
    return report


def _count_operators(db: Database, sql: str, counter: Counter) -> None:
    """Record which plan operators the optimizer chose for this query."""
    try:
        plan, _ = db.plan(parse_script(sql)[0])
    except (SqlError, RecursionError):
        return
    seen = {line.split()[0] for line in explain_lines(plan)}
    counter.update(seen)


def _seed_job(args: tuple) -> SeedReport:
    seed, queries_per_seed, bugs = args
    return run_seed(seed, queries_per_seed, bugs)


def run_fuzz(
    seeds: int,
    start: int = 0,
    queries_per_seed: int = DEFAULT_QUERIES_PER_SEED,
    bugs: frozenset = frozenset(),
    workers: int = 1,
    progress=None,
) -> FuzzReport:
    """Run seeds ``start`` .. ``start + seeds - 1`` and add everything up."""
    report = FuzzReport()
    began = time.perf_counter()
    jobs = [(seed, queries_per_seed, bugs) for seed in range(start, start + seeds)]
    if workers > 1 and seeds > 1:
        import multiprocessing

        with multiprocessing.get_context("spawn").Pool(workers) as pool:
            # imap keeps seed order, so the report is the same for any worker count
            for done, seed_report in enumerate(pool.imap(_seed_job, jobs, chunksize=8), 1):
                report.add(seed_report)
                if progress:
                    progress(done, seeds)
    else:
        for done, job in enumerate(jobs, 1):
            report.add(_seed_job(job))
            if progress:
                progress(done, seeds)
    report.seconds = time.perf_counter() - began
    return report


def replay(seed: int, queries_per_seed: int = DEFAULT_QUERIES_PER_SEED, bugs=frozenset()) -> tuple:
    """Re-run one seed and return (report, transcript text)."""
    lines: list[str] = [f"-- sqlmini fuzz, seed {seed}, {queries_per_seed} queries per seed"]
    report = run_seed(seed, queries_per_seed, bugs, lines)
    return report, "\n".join(lines)
