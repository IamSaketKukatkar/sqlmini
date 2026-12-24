import pytest

from sqlmini import nodes as n
from sqlmini.errors import ParseError
from sqlmini.fuzzgen import QueryGen, Rng, make_schema
from sqlmini.lexer import EOF, IDENT, INT, KW, OP, REAL, STR, tokenize
from sqlmini.parser import parse_expression, parse_script


def kinds(text):
    return [(t.kind, t.value) for t in tokenize(text)]


def test_tokens_basic():
    assert kinds("SELECT a1, 'x' FROM t;") == [
        (KW, "SELECT"),
        (IDENT, "a1"),
        (OP, ","),
        (STR, "x"),
        (KW, "FROM"),
        (IDENT, "t"),
        (OP, ";"),
        (EOF, None),
    ]


def test_keywords_are_case_insensitive_identifiers_keep_case():
    assert kinds("select Foo")[:2] == [(KW, "SELECT"), (IDENT, "Foo")]


def test_numbers():
    assert kinds("1 2.5 .5 5. 1e3 1E-2")[:-1] == [
        (INT, 1),
        (REAL, 2.5),
        (REAL, 0.5),
        (REAL, 5.0),
        (REAL, 1000.0),
        (REAL, 0.01),
    ]
    # "7e" is not a complete exponent, so the lexer refuses it rather than guess
    with pytest.raises(ParseError, match="bad number"):
        tokenize("7e")
    with pytest.raises(ParseError, match="bad number"):
        tokenize("12abc")


def test_integer_too_big_for_64_bits_becomes_real():
    (tok, _) = tokenize("9223372036854775808")
    assert tok.kind == REAL and tok.value == 9223372036854775808.0
    assert tokenize("9223372036854775807")[0].kind == INT


def test_string_escapes_unicode_and_newlines():
    assert tokenize("'it''s'")[0].value == "it's"
    assert tokenize("'日本 😀 é'")[0].value == "日本 😀 é"
    assert tokenize("'a\nb'")[0].value == "a\nb"
    assert tokenize("''")[0].value == ""


def test_comments_and_crlf():
    text = "SELECT 1 -- trailing\r\n/* block\r\n comment */ + 2\r\n"
    assert [t.value for t in tokenize(text)][:-1] == ["SELECT", 1, "+", 2]


def test_error_positions_are_one_based_line_and_column():
    with pytest.raises(ParseError) as info:
        tokenize("SELECT 1\n  FROM t WHERE a ? 2")
    assert info.value.line == 2 and info.value.col == 18
    assert "line 2, column 18" in str(info.value)


@pytest.mark.parametrize(
    "text, fragment",
    [
        ("'abc", "never closed"),
        ("/* abc", "never closed"),
        ('"abc', "never closed"),
        ("SELECT #", "unexpected character"),
        ("\x00", "unexpected character"),
    ],
)
def test_lexer_errors(text, fragment):
    with pytest.raises(ParseError, match=fragment):
        tokenize(text)


def test_bom_at_start_is_ignored():
    assert tokenize("﻿SELECT 1")[0].value == "SELECT"


def test_quoted_identifier():
    stmt = parse_script('SELECT "my col" FROM "T 1"')[0]
    assert stmt.items[0].expr == n.Name(None, "my col")
    assert stmt.source.name == "T 1"


# ---------------------------------------------------------------- precedence


@pytest.mark.parametrize(
    "text, expected",
    [
        ("1 + 2 * 3", "1 + (2 * 3)"),
        ("1 - 2 - 3", "(1 - 2) - 3"),
        ("8 / 4 / 2", "(8 / 4) / 2"),
        ("- 2 * 3", "(-2) * 3"),
        ("NOT a = b", "NOT (a = b)"),
        ("NOT a AND b", "(NOT a) AND b"),
        ("a OR b AND c", "a OR (b AND c)"),
        ("a = b < c", "a = (b < c)"),
        ("a < b = c", "(a < b) = c"),
        ("a + 1 > b * 2", "(a + 1) > (b * 2)"),
        ("a IS NULL OR b IS NOT NULL", "(a IS NULL) OR (b IS NOT NULL)"),
        ("a BETWEEN 1 AND 2 AND b", "(a BETWEEN 1 AND 2) AND b"),
        ("a NOT BETWEEN 1 + 1 AND 5", "a NOT BETWEEN (1 + 1) AND 5"),
        ("a IN (1, 2) AND b NOT IN (3)", "(a IN (1, 2)) AND (b NOT IN (3))"),
        ("a LIKE 'x%' OR a NOT LIKE '_'", "(a LIKE 'x%') OR (a NOT LIKE '_')"),
        ("NOT a IS NULL", "NOT (a IS NULL)"),
        ("a == b", "a = b"),
        ("a <> b", "a != b"),
        ("(a + b) * c", "(a + b) * c"),
        ("- - a", "-(-a)"),
        ("t.a + +t.b", "t.a + (+t.b)"),
    ],
)
def test_precedence(text, expected):
    assert n.to_sql(parse_expression(text)) == expected


def test_true_false_are_integers():
    assert parse_expression("TRUE") == n.Literal(1)
    assert parse_expression("false") == n.Literal(0)


def test_literal_equality_distinguishes_integer_from_real():
    assert n.Literal(1) != n.Literal(1.0)
    assert n.Literal(1) == n.Literal(1)
    assert len({n.Literal(1), n.Literal(1.0), n.Literal("1")}) == 3


def test_to_sql_round_trips_for_random_expressions():
    """parse(print(tree)) == tree, for both the fully parenthesized printer and
    the minimal one. 300 random predicates from the fuzzer's own generator."""
    rng = Rng(12345)
    gen = QueryGen(rng, make_schema(rng))
    scope = [("x0", gen.tables[0])]
    for _ in range(300):
        expr = gen.pred(scope, 3)
        normal = _normalise(expr)
        assert _normalise(parse_expression(n.to_sql(expr))) == normal
        assert _normalise(parse_expression(n.to_sql_minimal(expr))) == normal


def _normalise(expr):
    """Negative literals print as "-5", which parses as minus applied to 5."""
    if isinstance(expr, n.Literal) and type(expr.value) in (int, float) and expr.value < 0:
        return n.Unary("-", n.Literal(-expr.value))
    if isinstance(expr, n.Literal) and type(expr.value) is float and str(expr.value) == "-0.0":
        return n.Unary("-", n.Literal(0.0))
    return n.rebuild(expr, _normalise)


# ---------------------------------------------------------------- statements


def test_select_full_shape():
    stmt = parse_script(
        "SELECT DISTINCT a AS x, COUNT(*) n FROM t AS u LEFT OUTER JOIN v ON u.a = v.a "
        "WHERE a > 1 GROUP BY a HAVING COUNT(*) > 1 ORDER BY x DESC, 2 LIMIT 5 OFFSET 2"
    )[0]
    assert stmt.distinct and stmt.limit == 5 and stmt.offset == 2
    assert [i.alias for i in stmt.items] == ["x", "n"]
    assert stmt.source.kind == "LEFT" and stmt.source.right == n.TableRef("v", None)
    assert stmt.order_by[0].desc and not stmt.order_by[1].desc
    assert stmt.items[1].expr == n.Agg("COUNT", None)


def test_script_with_several_statements_and_empty_ones():
    statements = parse_script(
        ";;CREATE TABLE t (a INT);\n\nINSERT INTO t VALUES (1),(2);;SELECT * FROM t;"
    )
    assert [type(s).__name__ for s in statements] == ["CreateTable", "Insert", "Select"]
    assert parse_script("") == [] and parse_script("  -- nothing\n") == []


def test_type_names_map_to_three_types():
    stmt = parse_script("CREATE TABLE t (a INT, b integer, c FLOAT, d double, e Text, f REAL)")[0]
    assert [t for _, t in stmt.columns] == ["INTEGER", "INTEGER", "REAL", "REAL", "TEXT", "REAL"]


@pytest.mark.parametrize(
    "sql, fragment",
    [
        ("SELECT", "expected a value or column"),
        ("SELECT 1 FROM", "expected a table name"),
        ("SELECT 1 1", "expected ';' or end of input"),
        ("SELECT (1", r"expected '\)'"),
        ("SELECT a FROM t WHERE", "expected a value or column"),
        ("SELECT a FROM (SELECT 1)", "subqueries are not supported"),
        ("SELECT a FROM t WHERE a IN (SELECT 1)", "subqueries are not supported"),
        ("SELECT (SELECT 1)", "subqueries are not supported"),
        ("SELECT abs(1)", "unknown function 'abs'"),
        ("SELECT SUM(*) FROM t", r"SUM\(\*\) is not allowed"),
        ("SELECT COUNT(a, b) FROM t", "exactly one argument"),
        ("SELECT a FROM t RIGHT JOIN u ON 1", "RIGHT JOIN is not supported"),
        ("SELECT a FROM t LIMIT -1", "LIMIT needs a whole number"),
        ("SELECT a FROM t LIMIT 1, 2", "write LIMIT b OFFSET a"),
        ("SELECT a FROM t LIMIT 'x'", "LIMIT needs a whole number"),
        ("SELECT a IN () FROM t", "at least one value"),
        ("SELECT a LIKE 'x' ESCAPE '!' FROM t", "ESCAPE is not supported"),
        ("SELECT a IS 1 FROM t", "only IS NULL and IS NOT NULL"),
        ("CREATE TABLE t (a INTEGER PRIMARY KEY)", "column constraints are not supported"),
        ("CREATE TABLE t (a BLOB)", "expected a column type"),
        ("CREATE TABLE t (a INT, A TEXT)", "listed twice"),
        ("CREATE TABLE t ()", "expected a column name"),
        ("CREATE INDEX i ON t (a, b)", "exactly one column"),
        ("CREATE VIEW v", "expected TABLE or INDEX"),
        ("DROP TABLE t", "expected SELECT, INSERT"),
        ("UPDATE t SET a = 1", "expected SELECT, INSERT"),
        ("EXPLAIN INSERT INTO t VALUES (1)", "EXPLAIN only works on SELECT"),
        ("INSERT INTO t VALUES", r"expected '\('"),
        ("SELECT * FROM t CROSS JOIN u ON 1", "CROSS JOIN does not take ON"),
    ],
)
def test_parse_errors_are_plain_english(sql, fragment):
    with pytest.raises(ParseError, match=fragment):
        parse_script(sql)


def test_deep_nesting_is_refused_not_a_crash():
    with pytest.raises(ParseError, match="nested more than"):
        parse_script("SELECT " + "(" * 500 + "1" + ")" * 500)
    with pytest.raises(ParseError, match="nested more than"):
        parse_script("SELECT " + "NOT " * 500 + "1")
    with pytest.raises(ParseError, match="nested more than"):
        parse_script("SELECT " + "- " * 500 + "1")


def test_nesting_just_under_the_limit_is_fine():
    assert parse_script("SELECT " + "(" * 40 + "1" + ")" * 40)
