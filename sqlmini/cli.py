"""Command line interface.

    sqlmini repl                      interactive prompt
    sqlmini run FILE                  run a .sql script ("-" reads standard input)
    sqlmini explain "SELECT ..."      show the plan the optimizer chose
    sqlmini fuzz --seeds N            compare random queries against SQLite
    sqlmini load-csv FILE --table T   load a CSV, then run queries on it

Exit codes: 0 success, 1 a statement failed or the fuzzer found a mismatch,
2 bad usage (unknown flag, bad value, unreadable file), 130 interrupted.
"""

from __future__ import annotations

import argparse
import json
import os
import sys

from . import __version__
from .csvload import DEFAULT_MAX_ROWS, load_csv, parse_column_spec
from .engine import KNOWN_BUGS, Database, Result
from .errors import ParseError, SqlError
from .lexer import EOF, OP, tokenize
from .values import format_real

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2
EXIT_INTERRUPTED = 130

MAX_SCRIPT_BYTES = 64 * 1024 * 1024


class UsageError(Exception):
    """Bad command-line input; reported as one line with exit code 2."""


# ----------------------------------------------------------------- output


def _cell(value: object) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, float):
        return format_real(value)
    return str(value)


def format_table(result: Result) -> str:
    """A result as an aligned text table."""
    cells = [
        [_cell(v).replace("\n", "\\n").replace("\r", "\\r") for v in row] for row in result.rows
    ]
    widths = [len(c) for c in result.columns]
    for row in cells:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(cell))
    lines = [
        "  ".join(name.ljust(w) for name, w in zip(result.columns, widths, strict=True)).rstrip(),
        "  ".join("-" * w for w in widths),
    ]
    for row in cells:
        lines.append("  ".join(c.ljust(w) for c, w in zip(row, widths, strict=True)).rstrip())
    count = len(result.rows)
    lines.append(f"({count} row{'s' if count != 1 else ''})")
    return "\n".join(lines)


def _print_result(result: Result, out) -> None:
    if result.is_query:
        if result.columns == ["plan"]:
            print("\n".join(row[0] for row in result.rows), file=out)
        else:
            print(format_table(result), file=out)
    elif result.message:
        print(result.message, file=out)


def _result_json(result: Result) -> dict:
    if result.is_query:
        return {"columns": result.columns, "rows": [list(r) for r in result.rows]}
    return {"message": result.message}


# ------------------------------------------------------------------ setup


def _read_text(path: str) -> str:
    if path == "-":
        try:
            return sys.stdin.read()
        except UnicodeDecodeError:
            raise UsageError("standard input is not valid UTF-8 text") from None
    if os.path.isdir(path):
        raise UsageError(f"{path} is a folder, not a file")
    try:
        if os.path.getsize(path) > MAX_SCRIPT_BYTES:
            raise UsageError(f"{path} is larger than {MAX_SCRIPT_BYTES // (1024 * 1024)} MB")
        # newline="" keeps CRLF inside multi-line string literals exactly as written
        with open(path, encoding="utf-8-sig", newline="") as handle:
            return handle.read()
    except FileNotFoundError:
        raise UsageError(f"no such file: {path}") from None
    except PermissionError:
        raise UsageError(f"cannot read {path}: permission denied") from None
    except UnicodeDecodeError:
        raise UsageError(f"{path} is not valid UTF-8 text") from None
    except OSError as exc:
        raise UsageError(f"cannot read {path}: {exc.strerror or exc}") from None


def _make_db(args: argparse.Namespace) -> Database:
    """Create the database and apply --csv and --init."""
    db = Database(optimize=not getattr(args, "no_optimize", False))
    for item in getattr(args, "csv", None) or []:
        name, sep, path = item.partition("=")
        if not sep or not name or not path:
            raise UsageError(f"--csv expects NAME=PATH, got '{item}'")
        load_csv(db, path, name)
    init = getattr(args, "init", None)
    if init:
        db.execute_script(_read_text(init))
    return db


def _add_db_options(parser: argparse.ArgumentParser, init: bool = True) -> None:
    parser.add_argument(
        "--csv",
        action="append",
        metavar="NAME=PATH",
        help="load a CSV file (with a header row) as table NAME first; repeatable",
    )
    if init:
        parser.add_argument("--init", metavar="FILE", help="run this .sql file first")
    parser.add_argument(
        "--no-optimize",
        action="store_true",
        help="run the naive plan, with every optimizer rule off",
    )


# --------------------------------------------------------------- commands


def cmd_run(args: argparse.Namespace) -> int:
    db = _make_db(args)
    text = _read_text(args.file)
    results = []
    status = EXIT_OK
    try:
        statements = db.parse(text)
    except SqlError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_FAILED
    for number, statement in enumerate(statements, 1):
        try:
            result = db.run_statement(statement)
        except SqlError as exc:
            print(f"error in statement {number}: {exc}", file=sys.stderr)
            status = EXIT_FAILED
            break
        if args.json:
            results.append(_result_json(result))
        elif result.is_query:
            _print_result(result, sys.stdout)
    if args.json:
        print(json.dumps(results, ensure_ascii=False))
    return status


def cmd_explain(args: argparse.Namespace) -> int:
    db = _make_db(args)
    print(db.explain(args.sql, analyze=args.analyze))
    return EXIT_OK


REPL_HELP = """\
Type SQL ending with ';'. Statements may span several lines.
  .help              this text
  .tables            list tables
  .schema [TABLE]    show columns and indexes
  .optimizer on|off  turn the optimizer on or off
  .quit              leave (Ctrl-D also works)"""


def _statement_complete(buffer: str) -> bool:
    """True once the text typed so far ends with a ';' outside any string or comment."""
    try:
        tokens = tokenize(buffer)
    except ParseError:
        # An unclosed string or comment means "keep reading"; any other lexer
        # error will be reported when the statement runs.
        return ";" in buffer and not _unclosed(buffer)
    real = [t for t in tokens if t.kind != EOF]
    return bool(real) and real[-1].kind == OP and real[-1].value == ";"


def _unclosed(buffer: str) -> bool:
    try:
        tokenize(buffer)
    except ParseError as exc:
        return "never closed" in str(exc)
    return False


def _dot_command(db: Database, line: str, out) -> bool:
    """Run a REPL dot-command. Returns False when the REPL should exit."""
    parts = line.split()
    command = parts[0].lower()
    if command in (".quit", ".exit"):
        return False
    if command == ".help":
        print(REPL_HELP, file=out)
    elif command == ".tables":
        for table in db.catalog.tables.values():
            print(f"{table.name}  ({len(table.rows)} rows)", file=out)
    elif command == ".schema":
        wanted = parts[1].lower() if len(parts) > 1 else None
        shown = False
        for key, table in db.catalog.tables.items():
            if wanted is not None and key != wanted:
                continue
            shown = True
            cols = ", ".join(f"{c} {t}" for c, t in zip(table.columns, table.types, strict=True))
            print(f"CREATE TABLE {table.name} ({cols});", file=out)
            for index in table.indexes:
                print(f"CREATE INDEX {index.name} ON {table.name} ({index.column});", file=out)
        if wanted is not None and not shown:
            print(f"error: no such table: {parts[1]}", file=sys.stderr)
    elif command == ".optimizer" and len(parts) == 2 and parts[1].lower() in ("on", "off"):
        from .optimizer import ALL_RULES

        db.rules = ALL_RULES if parts[1].lower() == "on" else frozenset()
        print(f"optimizer {parts[1].lower()}", file=out)
    else:
        print(f"error: unknown command {parts[0]} (try .help)", file=sys.stderr)
    return True


def repl(db: Database, stdin=None, out=None) -> int:
    stdin = stdin or sys.stdin
    out = out or sys.stdout
    interactive = stdin.isatty()
    if interactive:
        try:
            import readline  # noqa: F401  (gives input() arrow keys and history)
        except ImportError:
            pass  # not available on Windows; plain input still works
        print(f"sqlmini {__version__}  (.help for help, .quit to leave)", file=out)
    buffer = ""
    while True:
        try:
            if interactive:
                try:
                    line = input("sqlmini> " if not buffer else "    ...> ") + "\n"
                except EOFError:
                    line = ""
            else:
                line = stdin.readline()
        except KeyboardInterrupt:
            buffer = ""  # Ctrl-C throws away the statement being typed
            print(file=out)
            continue
        if not line:
            break
        if not buffer and line.strip().startswith("."):
            if not _dot_command(db, line.strip(), out):
                break
            continue
        buffer += line
        if not buffer.strip():
            buffer = ""
            continue
        if not _statement_complete(buffer):
            continue
        text, buffer = buffer, ""
        try:
            for result in db.execute_script(text):
                _print_result(result, out)
        except SqlError as exc:
            print(f"error: {exc}", file=sys.stderr)
    if buffer.strip():
        try:
            for result in db.execute_script(buffer):
                _print_result(result, out)
        except SqlError as exc:
            print(f"error: {exc}", file=sys.stderr)
    return EXIT_OK


def cmd_repl(args: argparse.Namespace) -> int:
    return repl(_make_db(args))


def cmd_load_csv(args: argparse.Namespace) -> int:
    db = _make_db(args)
    columns = parse_column_spec(args.columns) if args.columns else None
    null_values = tuple(args.null) if args.null else ("",)
    loaded = load_csv(
        db,
        args.file,
        args.table,
        columns=columns,
        header=not args.no_header,
        null_values=null_values,
        delimiter=args.delimiter,
        max_rows=args.max_rows,
    )
    schema = ", ".join(f"{c} {t}" for c, t in loaded.columns)
    results = []
    if not args.json:
        print(f"loaded {loaded.rows} rows into {loaded.table} ({schema})")
    for sql in args.query or []:
        for result in db.execute_script(sql):
            if args.json:
                results.append(_result_json(result))
            else:
                _print_result(result, sys.stdout)
    if args.json:
        print(
            json.dumps(
                {
                    "table": loaded.table,
                    "columns": [list(c) for c in loaded.columns],
                    "rows": loaded.rows,
                    "results": results,
                },
                ensure_ascii=False,
            )
        )
    if args.repl:
        return repl(db)
    return EXIT_OK


def cmd_fuzz(args: argparse.Namespace) -> int:
    from .fuzz import replay, run_fuzz

    bugs = frozenset(args.bug or [])
    if args.replay is not None:
        report, transcript = replay(args.replay, args.queries, bugs)
        print(transcript)
        print()
        print(
            f"-- seed {args.replay}: {report.queries} queries compared, "
            f"{len(report.mismatches)} mismatch(es)"
        )
        return EXIT_FAILED if report.mismatches else EXIT_OK

    show_progress = sys.stderr.isatty() and not args.json

    def progress(done: int, total: int) -> None:
        if show_progress and (done % 50 == 0 or done == total):
            print(f"\r{done}/{total} seeds", end="", file=sys.stderr, flush=True)

    report = run_fuzz(args.seeds, args.start, args.queries, bugs, args.workers, progress)
    if show_progress:
        print(file=sys.stderr)
    if args.json:
        print(json.dumps(report.to_dict(), ensure_ascii=False))
    else:
        last = args.start + args.seeds - 1
        print(f"seeds {args.start}..{last}, {args.queries} random queries per seed")
        print(f"reference: SQLite {report.sqlite_version} (Python's built-in sqlite3 module)")
        print(f"queries compared:           {report.queries}")
        print(f"  returned at least one row: {report.nonempty}")
        print(f"  refused by both engines:   {report.both_failed} (not counted above)")
        print(f"  1-vs-1.0 ties accepted:    {report.int_real_ties}")
        print(f"mismatches:                 {len(report.mismatches)}")
        print(f"seeds with a mismatch:      {len(report.failed_seeds)}")
        print(f"time:                       {report.seconds:.1f} s")
        if args.verbose:
            print(
                "query features: " + ", ".join(f"{k} {v}" for k, v in sorted(report.tags.items()))
            )
            print(
                "plan operators: "
                + ", ".join(f"{k} {v}" for k, v in sorted(report.operators.items()))
            )
        for m in report.mismatches[: args.show]:
            print()
            print(f"MISMATCH seed {m.seed}, query {m.query_index} ({m.kind}, {m.engine})")
            print(f"  {m.sql}")
            print(f"  sqlite : {m.expected}")
            print(f"  sqlmini: {m.got}")
        if report.failed_seeds:
            print()
            print(f"replay one with: sqlmini fuzz --replay {report.failed_seeds[0]}")
    return EXIT_FAILED if report.mismatches else EXIT_OK


# ------------------------------------------------------------------- main


def _positive(text: str) -> int:
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"'{text}' is not a whole number") from None
    if value < 1:
        raise argparse.ArgumentTypeError("must be 1 or more")
    return value


def _non_negative(text: str) -> int:
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"'{text}' is not a whole number") from None
    if value < 0:
        raise argparse.ArgumentTypeError("must be 0 or more")
    return value


def _workers(text: str) -> int:
    value = _positive(text)
    if value > 64:
        raise argparse.ArgumentTypeError("must be 64 or less")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sqlmini",
        description="A small in-memory SQL engine, checked against SQLite by differential fuzzing.",
    )
    parser.add_argument("--version", action="version", version=f"sqlmini {__version__}")
    sub = parser.add_subparsers(dest="command", metavar="COMMAND")

    p = sub.add_parser("repl", help="interactive SQL prompt")
    _add_db_options(p)
    p.set_defaults(func=cmd_repl)

    p = sub.add_parser("run", help="run a .sql script")
    p.add_argument("file", help="path to a .sql file, or - for standard input")
    p.add_argument("--json", action="store_true", help="print results as JSON")
    _add_db_options(p)
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("explain", help="print the plan chosen for a SELECT")
    p.add_argument("sql", help="the SELECT statement, in quotes")
    p.add_argument(
        "--analyze", action="store_true", help="also run it and show rows produced per operator"
    )
    _add_db_options(p)
    p.set_defaults(func=cmd_explain)

    p = sub.add_parser("fuzz", help="compare random queries against SQLite")
    p.add_argument(
        "--seeds", type=_positive, default=100, help="how many seeds to run (default 100)"
    )
    p.add_argument("--start", type=_non_negative, default=0, help="first seed (default 0)")
    p.add_argument(
        "--queries", type=_positive, default=25, help="random queries per seed (default 25)"
    )
    p.add_argument("--workers", type=_workers, default=1, help="parallel processes (default 1)")
    p.add_argument(
        "--replay", type=_non_negative, metavar="SEED", help="re-run one seed and print it"
    )
    p.add_argument("--show", type=_non_negative, default=5, help="mismatches to print (default 5)")
    p.add_argument("--verbose", action="store_true", help="also print feature and operator counts")
    p.add_argument("--json", action="store_true", help="print the report as JSON")
    # Hidden on purpose: switches on a deliberate bug to prove the fuzzer catches it.
    p.add_argument("--bug", action="append", choices=sorted(KNOWN_BUGS), help=argparse.SUPPRESS)
    p.set_defaults(func=cmd_fuzz)

    p = sub.add_parser("load-csv", help="load a CSV file into a table, then run queries")
    p.add_argument("file", help="path to the CSV file")
    p.add_argument("--table", required=True, help="name of the table to create")
    p.add_argument(
        "--columns", metavar="SPEC", help='column names and types, e.g. "id INTEGER, name TEXT"'
    )
    p.add_argument("--no-header", action="store_true", help="the first line is data, not names")
    p.add_argument(
        "--null",
        action="append",
        metavar="TEXT",
        help="field value that means NULL (default: empty field); repeatable",
    )
    p.add_argument("--delimiter", default=",", help="field separator (default ,)")
    p.add_argument(
        "--max-rows", type=_positive, default=DEFAULT_MAX_ROWS, help="refuse files with more rows"
    )
    p.add_argument("-q", "--query", action="append", metavar="SQL", help="SQL to run after loading")
    p.add_argument("--repl", action="store_true", help="open the interactive prompt after loading")
    p.add_argument("--json", action="store_true", help="print results as JSON")
    _add_db_options(p)
    p.set_defaults(func=cmd_load_csv)
    return parser


def main(argv: list[str] | None = None) -> int:
    # Windows consoles default to a legacy code page; SQL text and results are Unicode.
    for stream, errors in ((sys.stdout, "replace"), (sys.stderr, "replace"), (sys.stdin, "strict")):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors=errors)
            except (ValueError, OSError):
                pass
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else EXIT_USAGE
    if not getattr(args, "func", None):
        parser.print_help(sys.stderr)
        return EXIT_USAGE
    try:
        return args.func(args)
    except UsageError as exc:
        print(f"sqlmini: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except SqlError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_FAILED
    except BrokenPipeError:
        # Output was piped into something like "head" that stopped reading.
        try:
            sys.stdout.close()
        except OSError:
            pass
        return EXIT_OK
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return EXIT_INTERRUPTED
