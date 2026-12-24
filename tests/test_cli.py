from __future__ import annotations

import io
import json
import os
import subprocess
import sys

import pytest

from sqlmini import __version__
from sqlmini.cli import _statement_complete, format_table, main, repl
from sqlmini.engine import Database, Result

SCRIPT = """\
CREATE TABLE t (a INTEGER, b TEXT);
INSERT INTO t VALUES (1, 'héllo 😀'), (2, NULL), (3, 'x');
CREATE INDEX t_a ON t (a);
SELECT a, b FROM t ORDER BY a;
"""


@pytest.fixture
def script(tmp_path) -> str:
    path = tmp_path / "setup.sql"
    path.write_text(SCRIPT, encoding="utf-8")
    return str(path)


def run(capsys, *argv) -> tuple[int, str, str]:
    code = main(list(argv))
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_version(capsys):
    code, out, _ = run(capsys, "--version")
    assert code == 0 and out.strip() == f"sqlmini {__version__}"


def test_no_command_prints_help_and_exits_2(capsys):
    code, _, err = run(capsys)
    assert code == 2 and "COMMAND" in err


def test_unknown_command_and_flag_exit_2(capsys):
    assert run(capsys, "frobnicate")[0] == 2
    assert run(capsys, "run", "x.sql", "--nope")[0] == 2


def test_run_prints_a_table(capsys, script):
    code, out, err = run(capsys, "run", script)
    assert code == 0 and err == ""
    assert out.splitlines() == [
        "a  b",
        "-  -------",
        "1  héllo 😀",
        "2  NULL",
        "3  x",
        "(3 rows)",
    ]


def test_run_json(capsys, script):
    code, out, _ = run(capsys, "run", script, "--json")
    data = json.loads(out)
    assert code == 0
    assert data[0] == {"message": "table t created"}
    assert data[-1] == {"columns": ["a", "b"], "rows": [[1, "héllo 😀"], [2, None], [3, "x"]]}


def test_run_crlf_script(capsys, tmp_path):
    path = tmp_path / "win.sql"
    path.write_bytes(b"\xef\xbb\xbfSELECT 1 AS one;\r\nSELECT 'a\r\nb' AS two;\r\n")
    code, out, _ = run(capsys, "run", str(path))
    assert code == 0 and "one" in out and "a\\r\\nb" in out


def test_run_stops_at_the_first_failing_statement(capsys, tmp_path):
    path = tmp_path / "bad.sql"
    path.write_text("SELECT 1; SELECT nope FROM nowhere; SELECT 2;", encoding="utf-8")
    code, out, err = run(capsys, "run", str(path))
    assert code == 1
    assert err.strip() == "error in statement 2: no such table: nowhere"
    assert "Traceback" not in err and "2\n" not in out.split("(1 row)")[-1]


def test_run_syntax_error_is_one_line_with_position(capsys, tmp_path):
    path = tmp_path / "syntax.sql"
    path.write_text("SELECT 1;\nSELEC 2;", encoding="utf-8")
    code, out, err = run(capsys, "run", str(path))
    assert code == 1 and out == ""
    assert err.strip().startswith("error: expected SELECT, INSERT")
    assert "(line 2, column 1)" in err and err.count("\n") == 1


def test_run_empty_file_is_fine(capsys, tmp_path):
    path = tmp_path / "empty.sql"
    path.write_text("", encoding="utf-8")
    assert run(capsys, "run", str(path)) == (0, "", "")


@pytest.mark.parametrize("kind", ["missing", "folder", "binary"])
def test_run_unreadable_input_is_a_usage_error(capsys, tmp_path, kind):
    if kind == "missing":
        target = str(tmp_path / "nope.sql")
    elif kind == "folder":
        target = str(tmp_path)
    else:
        target = str(tmp_path / "bin.sql")
        with open(target, "wb") as handle:
            handle.write(b"\xff\xfe\x00SELECT")
    code, out, err = run(capsys, "run", target)
    assert code == 2 and out == ""
    assert err.startswith("sqlmini: ") and err.count("\n") == 1 and "Traceback" not in err


def test_run_standard_input_that_is_not_utf8(capsys, monkeypatch):
    raw = io.TextIOWrapper(io.BytesIO(b"SELECT '\xff';"), encoding="utf-8")
    monkeypatch.setattr(sys, "stdin", raw)
    code, _, err = run(capsys, "run", "-")
    assert code == 2 and err.strip() == "sqlmini: standard input is not valid UTF-8 text"


def test_run_reads_standard_input(capsys, monkeypatch):
    monkeypatch.setattr(sys, "stdin", io.StringIO("SELECT 40 + 2 AS answer;"))
    code, out, _ = run(capsys, "run", "-")
    assert code == 0 and "42" in out


def test_run_large_script(capsys, tmp_path):
    path = tmp_path / "large.sql"
    rows = ",".join(f"({i}, 'r{i}')" for i in range(20_000))
    path.write_text(
        f"CREATE TABLE big (a INTEGER, b TEXT); INSERT INTO big VALUES {rows}; "
        "SELECT COUNT(*), MAX(a) FROM big;",
        encoding="utf-8",
    )
    code, out, _ = run(capsys, "run", str(path))
    assert code == 0 and "20000     19999" in out


def test_explain_uses_init_and_shows_the_index(capsys, script):
    code, out, _ = run(capsys, "explain", "SELECT b FROM t WHERE a = 2", "--init", script)
    assert code == 0
    assert out.splitlines() == ["Project [t.b]", "  IndexScan t USING t_a (t.a = 2) cols=[b]"]


def test_explain_no_optimize_and_analyze(capsys, script):
    code, out, _ = run(
        capsys,
        "explain",
        "SELECT b FROM t WHERE a = 2",
        "--init",
        script,
        "--no-optimize",
        "--analyze",
    )
    assert code == 0
    assert out.splitlines() == [
        "Project [t.b]  (rows=1)",
        "  Filter t.a = 2  (rows=1)",
        "    SeqScan t  (rows=3)",
    ]


def test_explain_errors(capsys, script):
    code, _, err = run(capsys, "explain", "INSERT INTO t VALUES (1, 'x')", "--init", script)
    assert code == 1 and err.strip() == "error: EXPLAIN only works on SELECT"
    code, _, err = run(capsys, "explain", "SELECT * FROM missing")
    assert code == 1 and err.strip() == "error: no such table: missing"


def test_csv_option_and_load_csv_command(capsys, tmp_path):
    path = tmp_path / "people.csv"
    path.write_text("id,name\n1,Ann\n2,Zoë\n", encoding="utf-8")
    code, out, _ = run(
        capsys, "explain", "SELECT name FROM p WHERE id = 1", "--csv", f"p={path}", "--no-optimize"
    )
    assert code == 0 and "SeqScan p" in out
    code, out, _ = run(
        capsys, "load-csv", str(path), "--table", "p", "-q", "SELECT name FROM p ORDER BY id DESC"
    )
    assert code == 0
    assert out.splitlines()[0] == "loaded 2 rows into p (id INTEGER, name TEXT)"
    assert out.splitlines()[3:5] == ["Zoë", "Ann"]


def test_load_csv_json_and_options(capsys, tmp_path):
    path = tmp_path / "raw.dat"
    path.write_text("1;\\N\n2;x\n", encoding="utf-8")
    code, out, _ = run(
        capsys, "load-csv", str(path), "--table", "t", "--no-header", "--delimiter", ";",
        "--null", "\\N", "--columns", "k INTEGER, v TEXT", "--json", "-q", "SELECT COUNT(v) FROM t",
    )  # fmt: skip
    data = json.loads(out)
    assert code == 0 and data["rows"] == 2 and data["columns"] == [["k", "INTEGER"], ["v", "TEXT"]]
    assert data["results"] == [{"columns": ["COUNT(v)"], "rows": [[1]]}]


@pytest.mark.parametrize(
    "argv, fragment",
    [
        (["load-csv", "nope.csv", "--table", "t"], "no such file"),
        (["run", "x.sql", "--csv", "justaname"], "--csv expects NAME=PATH"),
    ],
)
def test_bad_inputs_are_one_line(capsys, argv, fragment):
    code, _, err = run(capsys, *argv)
    assert code in (1, 2) and fragment in err and err.count("\n") == 1


@pytest.mark.parametrize(
    "argv",
    [
        ["fuzz", "--seeds", "0"],
        ["fuzz", "--seeds", "-5"],
        ["fuzz", "--seeds", "many"],
        ["fuzz", "--queries", "0"],
        ["fuzz", "--workers", "0"],
        ["fuzz", "--workers", "1000"],
        ["fuzz", "--start", "-1"],
        ["fuzz", "--replay", "-3"],
        ["fuzz", "--bug", "no-such-bug"],
        ["load-csv", "x.csv"],
        ["load-csv", "x.csv", "--table", "t", "--max-rows", "0"],
        ["explain"],
    ],
)
def test_invalid_cli_values_exit_2(capsys, argv):
    code, _, err = run(capsys, *argv)
    assert code == 2 and "Traceback" not in err


def test_fuzz_clean_run(capsys):
    code, out, _ = run(capsys, "fuzz", "--seeds", "5", "--queries", "8", "--verbose")
    assert code == 0
    assert "mismatches:                 0" in out and "plan operators:" in out


def test_fuzz_json(capsys):
    code, out, _ = run(capsys, "fuzz", "--seeds", "4", "--queries", "5", "--json")
    data = json.loads(out)
    assert code == 0 and data["seeds"] == 4 and data["mismatches"] == 0
    assert data["queries_compared"] > 20


def test_fuzz_with_hidden_bug_flag_fails_and_says_how_to_replay(capsys):
    code, out, _ = run(capsys, "fuzz", "--seeds", "25", "--bug", "null-compare")
    assert code == 1
    assert "MISMATCH seed" in out and "replay one with: sqlmini fuzz --replay" in out


def test_bug_flag_is_hidden_from_help(capsys):
    code, out, _ = run(capsys, "fuzz", "--help")
    assert code == 0 and "--bug" not in out and "--seeds" in out


def test_fuzz_replay(capsys):
    code, out, _ = run(capsys, "fuzz", "--replay", "3", "--queries", "4")
    assert code == 0
    assert out.startswith("-- sqlmini fuzz, seed 3") and "-- agree:" in out


# ---------------------------------------------------------------------- REPL


def repl_session(text: str, capsys) -> tuple[str, str]:
    db = Database()
    out = io.StringIO()
    assert repl(db, io.StringIO(text), out) == 0
    return out.getvalue(), capsys.readouterr().err


def test_repl_runs_multi_line_statements_and_dot_commands(capsys):
    out, err = repl_session(
        "CREATE TABLE t (a INTEGER);\n"
        "INSERT INTO t\n  VALUES (1),\n  (2);\n"
        ".tables\n.schema\n.schema t\n"
        "SELECT a FROM t\nWHERE a > 1;\n"
        ".quit\nSELECT 99;\n",
        capsys,
    )
    assert err == ""
    assert "t  (2 rows)" in out and out.count("CREATE TABLE t (a INTEGER);") == 2
    assert "2 rows inserted" in out and "(1 row)" in out and "99" not in out


def test_repl_keeps_going_after_errors(capsys):
    out, err = repl_session("SELECT nope;\n.bogus\n.schema zzz\nSELECT 1 + 1;\n", capsys)
    assert err.splitlines() == [
        "error: no such column: nope",
        "error: unknown command .bogus (try .help)",
        "error: no such table: zzz",
    ]
    assert "2" in out


def test_repl_semicolon_inside_a_string_does_not_end_the_statement(capsys):
    out, err = repl_session("SELECT 'a;\nb' AS s;\n", capsys)
    assert err == "" and "a;\\nb" in out


def test_repl_runs_a_final_statement_without_semicolon(capsys):
    out, _ = repl_session("SELECT 7", capsys)
    assert "7" in out


def test_repl_optimizer_switch(capsys):
    out, _ = repl_session(
        "CREATE TABLE t (a INTEGER);\nCREATE INDEX i ON t (a);\n"
        ".optimizer off\nEXPLAIN SELECT a FROM t WHERE a = 1;\n"
        ".optimizer on\nEXPLAIN SELECT a FROM t WHERE a = 1;\n.help\n",
        capsys,
    )
    assert "Filter t.a = 1" in out and "IndexScan t USING i" in out and ".tables" in out


def test_repl_interactive_mode_prompts_and_survives_ctrl_c(monkeypatch, capsys):
    class FakeTerminal(io.StringIO):
        def isatty(self) -> bool:
            return True

    script = iter(["SELECT 1 +", KeyboardInterrupt, "SELECT 5 * 5;", EOFError])
    prompts = []

    def fake_input(prompt=""):
        prompts.append(prompt)
        item = next(script)
        if isinstance(item, type):
            raise item
        return item

    monkeypatch.setattr("builtins.input", fake_input)
    out = io.StringIO()
    assert repl(Database(), FakeTerminal(), out) == 0
    assert prompts == ["sqlmini> ", "    ...> ", "sqlmini> ", "sqlmini> "]
    text = out.getvalue()
    assert text.startswith("sqlmini ") and "25" in text
    assert capsys.readouterr().err == ""  # the half-typed statement was dropped, not run


def test_statement_complete():
    assert _statement_complete("SELECT 1;")
    assert _statement_complete("SELECT 1; -- done\n")
    assert not _statement_complete("SELECT 1")
    assert not _statement_complete("SELECT ';")
    assert not _statement_complete("SELECT 1 /* ; ")
    assert _statement_complete("SELECT ?;")  # lexer error: run it so the user sees the message


def test_format_table_handles_empty_results_and_reals():
    assert format_table(Result(["a", "bb"], [])) == "a  bb\n-  --\n(0 rows)"
    text = format_table(Result(["x"], [(1.0,), (None,), (2.5e-7,)]))
    assert text.splitlines()[2:5] == ["1.0", "NULL", "2.5e-07"]


def test_python_dash_m_entry_point_and_utf8_output():
    """Runs the real program in a child process, the way a user would."""
    env = dict(os.environ, PYTHONIOENCODING="ascii")  # a hostile console encoding
    result = subprocess.run(  # noqa: S603  fixed argv, our own module
        [sys.executable, "-m", "sqlmini", "run", "-"],
        input="SELECT 'naïve 😀' AS s;".encode(),
        capture_output=True,
        env=env,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "naïve 😀" in result.stdout.decode("utf-8")
