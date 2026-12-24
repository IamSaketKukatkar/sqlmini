"""Benchmark sqlmini on the OpenFlights data, rule by rule, and against SQLite.

    python scripts/fetch_openflights.py data/openflights
    python scripts/bench.py data/openflights --out docs/results/bench.json

For each query it measures:

* sqlmini with every optimizer rule on (and indexes available),
* sqlmini with one rule switched off at a time,
* sqlmini with the optimizer off entirely,
* SQLite on the same rows three ways: with the same indexes, with no indexes,
  and "tuned" (extra indexes on the join keys plus ANALYZE).

Every sqlmini result is also compared with SQLite's (as a multiset of rows),
so the benchmark doubles as a correctness check on real data.

Timing: CPU time of this process, best of several runs; a run that takes
longer than a couple of seconds is only done once. ``--skip-slow`` leaves out
configurations that an earlier, cheaper configuration suggests would take
minutes (the unoptimized joins).
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import sqlite3
import sys
import time

from sqlmini import Database, __version__
from sqlmini.csvload import load_csv, parse_column_spec, read_csv
from sqlmini.fuzz import canonical_rows
from sqlmini.optimizer import ALL_RULES

TABLES = {
    "airports": (
        "airports.dat",
        "id INTEGER, name TEXT, city TEXT, country TEXT, iata TEXT, icao TEXT, "
        "lat REAL, lon REAL, altitude INTEGER, tz_offset REAL, dst TEXT, tz TEXT, "
        "type TEXT, source TEXT",
    ),
    "airlines": (
        "airlines.dat",
        "id INTEGER, name TEXT, alias TEXT, iata TEXT, icao TEXT, callsign TEXT, "
        "country TEXT, active TEXT",
    ),
    "routes": (
        "routes.dat",
        "airline TEXT, airline_id INTEGER, src TEXT, src_id INTEGER, dst TEXT, "
        "dst_id INTEGER, codeshare TEXT, stops INTEGER, equipment TEXT",
    ),
}

INDEXES = [
    "CREATE INDEX ix_routes_airline ON routes (airline_id)",
    "CREATE INDEX ix_airports_altitude ON airports (altitude)",
    "CREATE INDEX ix_airports_country ON airports (country)",
    "CREATE INDEX ix_airlines_name ON airlines (name)",
]

# What a SQLite user would normally add: indexes on the join keys, plus
# ANALYZE so its planner has statistics. sqlmini cannot use these (it has no
# index join and no statistics), so they are only given to SQLite.
SQLITE_TUNING = [
    "CREATE INDEX ix_airports_id ON airports (id)",
    "CREATE INDEX ix_airlines_id ON airlines (id)",
    "CREATE INDEX ix_routes_src ON routes (src_id)",
    "CREATE INDEX ix_routes_dst ON routes (dst_id)",
    "ANALYZE",
]

QUERIES = [
    (
        "Q1 point lookup",
        "SELECT src, dst FROM routes WHERE airline_id = 24",
    ),
    (
        "Q2 range",
        "SELECT name, altitude FROM airports WHERE altitude BETWEEN 5000 AND 5200",
    ),
    (
        "Q3 join + filter",
        "SELECT a.name, r.dst FROM routes r JOIN airports a ON r.src_id = a.id "
        "WHERE a.country = 'India' AND r.stops = 0",
    ),
    (
        "Q4 three-table join + group",
        "SELECT d.country, COUNT(*) AS n FROM routes r "
        "JOIN airlines al ON r.airline_id = al.id "
        "JOIN airports d ON r.dst_id = d.id "
        "WHERE al.name = 'Lufthansa' GROUP BY d.country ORDER BY n DESC, d.country LIMIT 10",
    ),
    (
        "Q5 group whole table",
        "SELECT country, COUNT(*) AS n, AVG(altitude) AS avg_alt FROM airports "
        "GROUP BY country ORDER BY n DESC, country LIMIT 10",
    ),
    (
        "Q6 big join, count",
        "SELECT COUNT(*) FROM routes r JOIN airports a ON r.src_id = a.id "
        "WHERE 1 = 1 AND r.stops >= 0",
    ),
]

CONFIGS = [
    ("all rules", ALL_RULES),
    ("no index", ALL_RULES - {"index"}),
    ("no pushdown", ALL_RULES - {"pushdown"}),
    ("no hash join", ALL_RULES - {"hashjoin"}),
    ("no pruning", ALL_RULES - {"prune"}),
    ("optimizer off", frozenset()),
]

REPEATS = 7
SLOW_SECONDS = 2.0


def timed(fn) -> tuple[float, object, int]:
    """Best CPU time of up to REPEATS runs, the result, and how many runs.

    CPU time of this process (``time.process_time``) rather than wall-clock
    time, so that other programs running on the machine do not distort the
    comparison. Both engines run inside this one process and thread.
    """
    best = float("inf")
    result = None
    runs = 0
    for _ in range(REPEATS):
        start = time.process_time()
        result = fn()
        elapsed = time.process_time() - start
        runs += 1
        best = min(best, elapsed)
        if elapsed > SLOW_SECONDS:
            break
    return best, result, runs


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("data", help="folder with airports.dat, airlines.dat and routes.dat")
    parser.add_argument("--out", help="write the full results here as JSON")
    parser.add_argument(
        "--skip-slow",
        action="store_true",
        help="skip configurations expected to take minutes (unoptimized joins)",
    )
    args = parser.parse_args(argv)

    db = Database()
    lite_indexed = sqlite3.connect(":memory:")
    lite_plain = sqlite3.connect(":memory:")
    lite_tuned = sqlite3.connect(":memory:")
    load = {}
    for table, (filename, spec) in TABLES.items():
        path = os.path.join(args.data, filename)
        if not os.path.isfile(path):
            print(f"missing {path}; run scripts/fetch_openflights.py first", file=sys.stderr)
            return 2
        start = time.perf_counter()
        loaded = load_csv(
            db, path, table, columns=parse_column_spec(spec), header=False, null_values=("\\N",)
        )
        seconds = time.perf_counter() - start
        load[table] = {
            "rows": loaded.rows,
            "bytes": os.path.getsize(path),
            "load_seconds": round(seconds, 3),
        }
        _, rows = read_csv(path, header=False, null_values=("\\N",))
        marks = ", ".join("?" for _ in loaded.columns)
        for lite in (lite_indexed, lite_plain, lite_tuned):
            lite.execute(f"CREATE TABLE {table} ({spec})")
            lite.executemany(f"INSERT INTO {table} VALUES ({marks})", rows)  # noqa: S608
    index_seconds = {}
    for statement in INDEXES:
        start = time.perf_counter()
        db.execute(statement)
        index_seconds[statement.split()[2]] = round(time.perf_counter() - start, 3)
        lite_indexed.execute(statement)
        lite_tuned.execute(statement)
    for statement in SQLITE_TUNING:
        lite_tuned.execute(statement)

    machine = {
        "date": time.strftime("%Y-%m-%d"),
        "platform": platform.platform(),
        "processor": platform.processor() or platform.machine(),
        "python": platform.python_version(),
        "sqlite": sqlite3.sqlite_version,
        "sqlmini": __version__,
    }
    print(json.dumps(machine))
    print(json.dumps(load))
    print(json.dumps({"index_build_seconds": index_seconds}))

    results = []
    all_agree = True
    for name, sql in QUERIES:
        print(f"\n{name}\n  {sql}")
        lite_time, lite_rows, _ = timed(lambda sql=sql: lite_indexed.execute(sql).fetchall())
        plain_time, _, _ = timed(lambda sql=sql: lite_plain.execute(sql).fetchall())
        tuned_time, _, _ = timed(lambda sql=sql: lite_tuned.execute(sql).fetchall())
        # A coarse clock (Windows ticks about every 15 ms) can time a fast query as 0.
        best_lite = max(min(lite_time, plain_time, tuned_time), 1e-9)
        want = sorted(canonical_rows(lite_rows))
        entry = {
            "name": name,
            "sql": sql,
            "rows": len(lite_rows),
            "sqlite_ms": round(lite_time * 1000, 3),
            "sqlite_no_index_ms": round(plain_time * 1000, 3),
            "sqlite_tuned_ms": round(tuned_time * 1000, 3),
            "configs": {},
            "plans": {},
        }
        full_time = None
        seen_plans: dict[str, str] = {}
        for label, rules in CONFIGS:
            db.rules = rules
            plan = db.explain(sql)
            entry["plans"][label] = plan
            if plan in seen_plans:
                # Same plan as an earlier configuration: this rule does not apply here.
                entry["configs"][label] = {"same_plan_as": seen_plans[plan]}
                print(f"  {label:14s} same plan as '{seen_plans[plan]}'")
                continue
            seen_plans[plan] = label
            if args.skip_slow and "NestedLoopJoin" in plan and _pairs(db, plan) > 50_000_000:
                entry["configs"][label] = {"skipped": "nested loop over more than 50M row pairs"}
                print(f"  {label:14s} skipped (nested loop over more than 50M row pairs)")
                continue
            seconds, result, runs = timed(lambda sql=sql: db.execute(sql).rows)
            agree = sorted(canonical_rows(result)) == want
            all_agree = all_agree and agree
            if label == "all rules":
                full_time = seconds
            entry["configs"][label] = {
                "ms": round(seconds * 1000, 3),
                "runs": runs,
                "matches_sqlite": agree,
                "slowdown_vs_all_rules": round(seconds / full_time, 1) if full_time else None,
            }
            print(
                f"  {label:14s} {seconds * 1000:12.2f} ms  ({runs} run{'s' if runs > 1 else ''})"
                f"  {'same rows as SQLite' if agree else 'DIFFERENT FROM SQLITE'}"
            )
        db.rules = ALL_RULES
        entry["sqlite_best_times_faster"] = round(full_time / best_lite, 1)
        print(
            f"  SQLite: same indexes {lite_time * 1000:.2f} ms, no indexes "
            f"{plain_time * 1000:.2f} ms, tuned {tuned_time * 1000:.2f} ms"
        )
        print(
            f"  SQLite at its best is {full_time / best_lite:.1f}x faster "
            "than sqlmini with all rules"
        )
        results.append(entry)

    if args.out:
        payload = {"machine": machine, "load": load, "index_build_seconds": index_seconds,
                   "queries": results}  # fmt: skip
        temp = args.out + ".tmp"
        with open(temp, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2)
            handle.write("\n")
        os.replace(temp, args.out)
    return 0 if all_agree else 1


def _pairs(db: Database, plan: str) -> int:
    """Rough upper bound on row pairs a nested-loop plan would examine."""
    sizes = [len(t.rows) for t in db.catalog.tables.values() if f" {t.name}" in plan]
    sizes.sort(reverse=True)
    return sizes[0] * sizes[1] if len(sizes) > 1 else 0


if __name__ == "__main__":
    sys.exit(main())
