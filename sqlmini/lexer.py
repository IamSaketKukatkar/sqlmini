"""Hand-written lexer: SQL text in, a list of tokens out.

No regular expressions and no parser generator. The lexer walks the text one
character at a time, which keeps error positions exact and the cost linear.
"""

from __future__ import annotations

from dataclasses import dataclass

from .errors import ParseError

KEYWORDS = frozenset(
    """
    SELECT FROM WHERE GROUP BY HAVING ORDER LIMIT OFFSET DISTINCT ALL AS
    AND OR NOT IN BETWEEN LIKE IS NULL
    JOIN INNER LEFT OUTER CROSS ON
    CREATE TABLE INDEX INSERT INTO VALUES IF EXISTS
    ASC DESC EXPLAIN ANALYZE TRUE FALSE
    """.split()
)

# Token kinds
KW = "KW"  # keyword, value is upper case
IDENT = "IDENT"  # identifier, value keeps the user's spelling
INT = "INT"
REAL = "REAL"
STR = "STR"
OP = "OP"  # operator or punctuation
EOF = "EOF"

_TWO_CHAR_OPS = ("<=", ">=", "<>", "!=", "==")
_ONE_CHAR_OPS = "+-*/%=<>(),.;"

INT64_MAX = 2**63 - 1


@dataclass(frozen=True, slots=True)
class Token:
    kind: str
    value: object
    line: int
    col: int

    def describe(self) -> str:
        if self.kind == EOF:
            return "end of input"
        if self.kind == STR:
            return f"string '{self.value}'"
        return f"'{self.value}'"


def _is_ident_start(ch: str) -> bool:
    return ch == "_" or ch.isalpha()


def _is_ident_part(ch: str) -> bool:
    return ch == "_" or ch.isalnum()


def _is_digit(ch: str) -> bool:
    return "0" <= ch <= "9"  # ASCII digits only; str.isdigit accepts far more


def tokenize(text: str) -> list[Token]:
    """Turn SQL text into tokens. The last token is always EOF."""
    tokens: list[Token] = []
    i = 0
    n = len(text)
    line = 1
    line_start = 0

    def error(message: str, at: int) -> ParseError:
        return ParseError(message, line, at - line_start + 1)

    while i < n:
        ch = text[i]
        if ch == "\n":
            line += 1
            line_start = i + 1
            i += 1
            continue
        if ch in " \t\r\f\v﻿":
            i += 1
            continue
        # -- comment to end of line
        if ch == "-" and text.startswith("--", i):
            end = text.find("\n", i)
            i = n if end == -1 else end
            continue
        # /* block comment */
        if ch == "/" and text.startswith("/*", i):
            end = text.find("*/", i + 2)
            if end == -1:
                raise error("comment opened with /* is never closed", i)
            for j in range(i, end):
                if text[j] == "\n":
                    line += 1
                    line_start = j + 1
            i = end + 2
            continue
        col = i - line_start + 1
        if _is_ident_start(ch):
            j = i + 1
            while j < n and _is_ident_part(text[j]):
                j += 1
            word = text[i:j]
            upper = word.upper()
            if upper in KEYWORDS:
                tokens.append(Token(KW, upper, line, col))
            else:
                tokens.append(Token(IDENT, word, line, col))
            i = j
            continue
        if _is_digit(ch) or (ch == "." and i + 1 < n and _is_digit(text[i + 1])):
            j = i
            is_real = False
            while j < n and _is_digit(text[j]):
                j += 1
            if j < n and text[j] == ".":
                is_real = True
                j += 1
                while j < n and _is_digit(text[j]):
                    j += 1
            if j < n and text[j] in "eE":
                k = j + 1
                if k < n and text[k] in "+-":
                    k += 1
                if k < n and _is_digit(text[k]):
                    is_real = True
                    while k < n and _is_digit(text[k]):
                        k += 1
                    j = k
            if j < n and _is_ident_part(text[j]):
                raise error(f"bad number '{text[i : j + 1]}'", i)
            literal = text[i:j]
            if is_real:
                tokens.append(Token(REAL, float(literal), line, col))
            else:
                value = int(literal)
                if value > INT64_MAX:
                    # Like SQLite: an integer literal too big for 64 bits becomes a REAL.
                    tokens.append(Token(REAL, float(literal), line, col))
                else:
                    tokens.append(Token(INT, value, line, col))
            i = j
            continue
        if ch == "'":
            parts: list[str] = []
            j = i + 1
            start_line, start_col = line, col
            while True:
                if j >= n:
                    raise ParseError("string opened with ' is never closed", start_line, start_col)
                c = text[j]
                if c == "'":
                    if j + 1 < n and text[j + 1] == "'":  # '' is an escaped quote
                        parts.append("'")
                        j += 2
                        continue
                    break
                if c == "\n":
                    line += 1
                    line_start = j + 1
                parts.append(c)
                j += 1
            tokens.append(Token(STR, "".join(parts), start_line, start_col))
            i = j + 1
            continue
        if ch == '"':
            end = text.find('"', i + 1)
            if end == -1:
                raise error('identifier opened with " is never closed', i)
            name = text[i + 1 : end]
            if not name or "\n" in name:
                raise error("bad quoted identifier", i)
            tokens.append(Token(IDENT, name, line, col))
            i = end + 1
            continue
        two = text[i : i + 2]
        if two in _TWO_CHAR_OPS:
            tokens.append(Token(OP, two, line, col))
            i += 2
            continue
        if ch in _ONE_CHAR_OPS:
            tokens.append(Token(OP, ch, line, col))
            i += 1
            continue
        raise error(f"unexpected character {ch!r}", i)
    tokens.append(Token(EOF, None, line, n - line_start + 1))
    return tokens
