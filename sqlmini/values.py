"""How single values behave: types, conversions, arithmetic, comparison, LIKE.

A value is one of four Python types: ``None`` (SQL NULL), ``int`` (INTEGER),
``float`` (REAL) or ``str`` (TEXT). There is no separate boolean type; like
SQLite, true is the integer 1 and false is 0.

Wherever SQL leaves behaviour open, this module copies SQLite, because SQLite
is the reference the fuzzer compares against. Each such choice is listed in
the README under "SQLite behaviours matched on purpose".
"""

from __future__ import annotations

import re

INT64_MIN = -(2**63)
INT64_MAX = 2**63 - 1

# A whole string that is a number: optional spaces, sign, digits, fraction, exponent.
_NUMBER_BODY = r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?"
_WHOLE_NUMBER = re.compile(rf"[ \t\n\r\f]*({_NUMBER_BODY})[ \t\n\r\f]*", re.ASCII)
_NUMBER_PREFIX = re.compile(rf"[ \t\n\r\f]*({_NUMBER_BODY})", re.ASCII)


def format_real(x: float) -> str:
    """Turn a REAL into text the way SQLite does: 15 significant digits, always a '.'."""
    if x != x:
        return "NaN"
    if x in (float("inf"), float("-inf")):
        return "Inf" if x > 0 else "-Inf"
    text = f"{x:.15g}"
    if "e" in text:
        mantissa, exponent = text.split("e")
        if "." not in mantissa:
            mantissa += ".0"
        return f"{mantissa}e{exponent}"
    return text if "." in text else text + ".0"


def to_text(v: object) -> str:
    """Convert a non-NULL value to TEXT."""
    if type(v) is str:
        return v
    if type(v) is float:
        return format_real(v)
    return str(v)


def _float_to_int_if_exact(f: float) -> int | float:
    if f == f and abs(f) < 9.2e18 and f == int(f):
        return int(f)
    return f


def numeric_affinity(v: object) -> object:
    """Apply NUMERIC affinity: text that is *entirely* a number becomes that number.

    ``'12'`` becomes 12, ``'3.0e+5'`` becomes 300000, ``'12abc'`` stays text.
    Numbers and NULL pass through untouched.
    """
    if type(v) is not str:
        return v
    m = _WHOLE_NUMBER.fullmatch(v)
    if m is None:
        return v
    body = m.group(1)
    if body.lstrip("+-").isdigit():
        i = int(body)
        return i if INT64_MIN <= i <= INT64_MAX else float(body)
    return _float_to_int_if_exact(float(body))


def to_number(v: object) -> int | float:
    """What arithmetic does to a non-NULL operand: lossy conversion to a number.

    Text uses its longest numeric prefix (``'7up'`` is 7, ``'abc'`` is 0). Text
    that looks like a real (``'3.0'``) stays REAL even with no fraction.
    """
    if type(v) is not str:
        return v
    m = _NUMBER_PREFIX.match(v)
    if m is None:
        return 0
    body = m.group(1)
    if body.lstrip("+-").isdigit():
        i = int(body)
        return i if INT64_MIN <= i <= INT64_MAX else float(body)
    return float(body)


def integer_text(v: str) -> object:
    """Return the integer if ``v`` is entirely an integer literal, else ``v`` unchanged."""
    m = _WHOLE_NUMBER.fullmatch(v)
    if m is not None and m.group(1).lstrip("+-").isdigit():
        i = int(m.group(1))
        if INT64_MIN <= i <= INT64_MAX:
            return i
    return v


def column_affinity(v: object, affinity: str) -> object:
    """Convert a value on its way into a table column of the given declared type."""
    if v is None:
        return None
    if affinity == "TEXT":
        return to_text(v)
    v = numeric_affinity(v)
    if affinity == "INTEGER":
        return _float_to_int_if_exact(v) if type(v) is float else v
    # REAL: whole numbers are stored as floats
    return float(v) if type(v) is int else v


def comparison_coercions(left_aff: str | None, right_aff: str | None) -> tuple:
    """SQLite's rule for converting operands before a comparison.

    Returns two conversion functions (or None for "leave alone"), one per side.
    """
    left_numeric = left_aff in ("INTEGER", "REAL")
    right_numeric = right_aff in ("INTEGER", "REAL")
    if left_numeric and not right_numeric:
        return None, numeric_affinity
    if right_numeric and not left_numeric:
        return numeric_affinity, None
    if left_aff == "TEXT" and right_aff is None:
        return None, _text_affinity
    if right_aff == "TEXT" and left_aff is None:
        return _text_affinity, None
    return None, None


def _text_affinity(v: object) -> object:
    return v if v is None else to_text(v)


def compare(a: object, b: object) -> int:
    """Order two non-NULL values: -1, 0 or 1. Any number sorts before any text."""
    a_text = type(a) is str
    b_text = type(b) is str
    if a_text == b_text:
        return (a > b) - (a < b)
    return 1 if a_text else -1


def sort_key(v: object) -> tuple:
    """A key that sorts values the SQLite way: NULL, then numbers, then text."""
    if v is None:
        return (0,)
    if type(v) is str:
        return (2, v)
    return (1, v)


def truth(v: object) -> bool | None:
    """Three-valued truth of a value: True, False, or None for NULL (unknown)."""
    if v is None:
        return None
    if type(v) is str:
        v = to_number(v)
    return v != 0


def _wrap_int(i: int, as_float) -> int | float:
    # SQLite switches to REAL when integer +, -, * overflows 64 bits.
    return i if INT64_MIN <= i <= INT64_MAX else as_float()


def _clean(f: float) -> float | None:
    return None if f != f else f  # NaN (for example inf - inf) becomes NULL


def arith(op: str, a: object, b: object, floor_div_bug: bool = False) -> object:
    """``a op b`` for + - * / % with SQL rules."""
    if a is None or b is None:
        return None
    if type(a) is str:
        a = to_number(a)
    if type(b) is str:
        b = to_number(b)
    both_int = type(a) is int and type(b) is int
    if op == "+":
        return _wrap_int(a + b, lambda: float(a) + float(b)) if both_int else _clean(a + b)
    if op == "-":
        return _wrap_int(a - b, lambda: float(a) - float(b)) if both_int else _clean(a - b)
    if op == "*":
        return _wrap_int(a * b, lambda: float(a) * float(b)) if both_int else _clean(a * b)
    if op == "/":
        if b == 0:
            return None  # division by zero is NULL, not an error
        if both_int:
            if floor_div_bug:
                return a // b
            q = abs(a) // abs(b)  # integer division truncates toward zero
            q = q if (a >= 0) == (b >= 0) else -q
            return _wrap_int(q, lambda: float(a) / float(b))
        return _clean(a / b)
    if op == "%":
        try:
            ia, ib = int(a), int(b)
        except (OverflowError, ValueError):
            return None
        if ib == 0:
            return None
        r = abs(ia) % abs(ib)  # the sign of the result follows the left operand
        r = -r if ia < 0 else r
        return r if both_int else float(r)
    raise ValueError(f"unknown operator {op}")


def negate(a: object) -> object:
    if a is None:
        return None
    if type(a) is str:
        a = to_number(a)
    if type(a) is int:
        return _wrap_int(-a, lambda: -float(a))
    return -a


def _fold(ch: str) -> str:
    return ch.lower() if "A" <= ch <= "Z" else ch


def like(value: object, pattern: object) -> int | None:
    """SQL LIKE: ``%`` matches any run of characters, ``_`` matches exactly one.

    Case-insensitive for the 26 ASCII letters only, as in SQLite. The matcher is
    a two-pointer loop with one remembered backtrack point, so it runs in
    O(len(value) * len(pattern)) at worst and cannot blow up like a regex can.
    """
    if value is None or pattern is None:
        return None
    s = to_text(value)
    p = to_text(pattern)
    si = pi = 0
    star_p = -1
    star_s = 0
    ls, lp = len(s), len(p)
    while si < ls:
        if pi < lp and p[pi] == "%":
            star_p = pi
            star_s = si
            pi += 1
        elif pi < lp and (p[pi] == "_" or _fold(p[pi]) == _fold(s[si])):
            pi += 1
            si += 1
        elif star_p != -1:
            pi = star_p + 1
            star_s += 1
            si = star_s
        else:
            return 0
    while pi < lp and p[pi] == "%":
        pi += 1
    return 1 if pi == lp else 0
