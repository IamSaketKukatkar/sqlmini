import math

import pytest

from sqlmini import values as v


@pytest.mark.parametrize(
    "text, expected",
    [
        ("12", 12),
        (" 12 ", 12),
        ("-7", -7),
        ("+7", 7),
        ("3.0", 3),
        ("3.5", 3.5),
        ("3.0e+5", 300000),
        ("1e2", 100),
        (".5", 0.5),
        ("5.", 5),
        ("12abc", "12abc"),
        ("abc", "abc"),
        ("", ""),
        ("0x10", "0x10"),
        ("1e", "1e"),
        ("٣", "٣"),  # Arabic-Indic digit: not a number to SQL
        ("99999999999999999999", 1e20),
    ],
)
def test_numeric_affinity(text, expected):
    got = v.numeric_affinity(text)
    assert got == expected and type(got) is type(expected)


@pytest.mark.parametrize(
    "text, expected",
    [
        ("12", 12),
        ("7up", 7),
        ("abc", 0),
        ("", 0),
        ("3.0", 3.0),
        ("1e2", 100.0),
        ("1e", 1),
        (" 12 ", 12),
        ("-", 0),
        ("-2.5x", -2.5),
        ("0x10", 0),
    ],
)
def test_to_number_uses_the_numeric_prefix(text, expected):
    got = v.to_number(text)
    assert got == expected and type(got) is type(expected)


def test_column_affinity_per_declared_type():
    assert v.column_affinity("12", "INTEGER") == 12
    assert v.column_affinity(3.0, "INTEGER") == 3 and type(v.column_affinity(3.0, "INTEGER")) is int
    assert v.column_affinity(2.5, "INTEGER") == 2.5
    assert v.column_affinity("abc", "INTEGER") == "abc"
    got = v.column_affinity(7, "REAL")
    assert got == 7.0 and type(got) is float
    assert v.column_affinity("7", "REAL") == 7.0
    assert v.column_affinity(7, "TEXT") == "7"
    assert v.column_affinity(2.5, "TEXT") == "2.5"
    assert v.column_affinity(2.0, "TEXT") == "2.0"
    for kind in ("INTEGER", "REAL", "TEXT"):
        assert v.column_affinity(None, kind) is None


@pytest.mark.parametrize(
    "x, expected",
    [
        (1.0, "1.0"),
        (2.5, "2.5"),
        (-0.5, "-0.5"),
        (1e20, "1.0e+20"),
        (1.5e-7, "1.5e-07"),
        (0.1 + 0.2, "0.3"),
        (float("inf"), "Inf"),
        (float("-inf"), "-Inf"),
        (123456789012345.0, "123456789012345.0"),
    ],
)
def test_format_real(x, expected):
    assert v.format_real(x) == expected


def test_compare_orders_numbers_before_text():
    assert v.compare(1, 2) == -1 and v.compare(2, 1) == 1 and v.compare(2, 2.0) == 0
    assert v.compare(10**18, "0") == -1 and v.compare("0", -5.5) == 1
    assert v.compare("B", "a") == -1  # binary order: capitals first
    assert v.compare("é", "z") == 1
    assert v.compare(2**53 + 1, float(2**53)) == 1  # exact, no rounding to float


def test_sort_key_total_order():
    values = ["b", None, 2.5, "A", 1, None, -3, "", 2]
    assert sorted(values, key=v.sort_key) == [None, None, -3, 1, 2, 2.5, "", "A", "b"]


def test_truth():
    assert v.truth(None) is None
    assert v.truth(0) is False and v.truth(0.0) is False and v.truth(-1) is True
    assert v.truth("abc") is False and v.truth("1abc") is True and v.truth("0.0") is False


@pytest.mark.parametrize(
    "op, a, b, expected",
    [
        ("+", 1, 2, 3),
        ("+", 1, 2.5, 3.5),
        ("-", 1, None, None),
        ("*", None, 2, None),
        ("/", 7, 2, 3),
        ("/", -7, 2, -3),  # truncates toward zero, unlike Python's //
        ("/", 7, -2, -3),
        ("/", -7, -2, 3),
        ("/", 7, 2.0, 3.5),
        ("/", 7, 0, None),
        ("/", 7.0, 0.0, None),
        ("/", 0, 5, 0),
        ("%", 7, 3, 1),
        ("%", -7, 3, -1),  # sign follows the left operand
        ("%", 7, -3, 1),
        ("%", 7, 0, None),
        ("%", 7.9, 3, 1.0),
        ("%", 7, 0.5, None),  # 0.5 truncates to 0
        ("+", "3", "4", 7),
        ("+", "3.0", 1, 4.0),
        ("*", "abc", 5, 0),
        ("-", "7up", 2, 5),
    ],
)
def test_arith(op, a, b, expected):
    got = v.arith(op, a, b)
    assert got == expected and type(got) is type(expected)


def test_integer_overflow_switches_to_real():
    big = v.INT64_MAX
    assert v.arith("+", big, 1) == float(big) + 1.0
    assert type(v.arith("*", big, 2)) is float
    assert type(v.arith("-", v.INT64_MIN, 1)) is float
    assert type(v.negate(v.INT64_MIN)) is float
    assert type(v.arith("/", v.INT64_MIN, -1)) is float
    assert v.arith("+", big - 1, 1) == big


def test_nan_becomes_null():
    inf = float("inf")
    assert v.arith("-", inf, inf) is None
    assert v.arith("*", inf, 0.0) is None
    assert v.arith("%", inf, 2) is None
    assert math.isinf(v.arith("+", inf, 1))


def test_negate():
    assert v.negate(None) is None and v.negate(5) == -5 and v.negate("3") == -3
    assert v.negate("abc") == 0 and v.negate(2.5) == -2.5


@pytest.mark.parametrize(
    "value, pattern, expected",
    [
        ("abc", "abc", 1),
        ("abc", "ABC", 1),
        ("abc", "a%", 1),
        ("abc", "%c", 1),
        ("abc", "%b%", 1),
        ("abc", "a_c", 1),
        ("abc", "a_", 0),
        ("abc", "", 0),
        ("", "", 1),
        ("", "%", 1),
        ("", "_", 0),
        ("abc", "%%%", 1),
        ("abc", "_%_%_", 1),
        ("ab", "_%_%_", 0),
        ("aXbXc", "a%b%c", 1),
        ("abab", "%ab", 1),
        ("abac", "%ab", 0),
        ("É", "é", 0),  # only ASCII letters fold case
        ("😀x", "_x", 1),  # one emoji is one character
        ("日本語", "日%", 1),
        (125, "12%", 1),  # numbers are matched as their text form
        (1.5, "1._", 1),
        ("50%", "50%", 1),
        (None, "a", None),
        ("a", None, None),
    ],
)
def test_like(value, pattern, expected):
    assert v.like(value, pattern) == expected


def test_like_does_not_blow_up_on_adversarial_patterns():
    # A backtracking regex would take exponential time here.
    assert v.like("a" * 5000, "%a" * 40 + "b") == 0
    assert v.like("a" * 5000 + "b", "%a" * 40 + "%b") == 1


def test_comparison_coercions_follow_the_sqlite_rule():
    num, text = v.numeric_affinity, v._text_affinity
    assert v.comparison_coercions("INTEGER", None) == (None, num)
    assert v.comparison_coercions(None, "REAL") == (num, None)
    assert v.comparison_coercions("INTEGER", "TEXT") == (None, num)
    assert v.comparison_coercions("TEXT", None) == (None, text)
    assert v.comparison_coercions(None, "TEXT") == (text, None)
    assert v.comparison_coercions("TEXT", "TEXT") == (None, None)
    assert v.comparison_coercions("INTEGER", "REAL") == (None, None)
    assert v.comparison_coercions(None, None) == (None, None)
