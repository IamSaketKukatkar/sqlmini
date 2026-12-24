"""Recursive-descent parser: tokens in, syntax tree out.

One method per grammar rule. Operator precedence follows SQLite, lowest first:

    OR
    AND
    NOT
    =  ==  !=  <>  IS NULL  IN  LIKE  BETWEEN
    <  <=  >  >=
    +  -
    *  /  %
    unary -  +

So ``NOT a = b`` means ``NOT (a = b)`` and ``a = b < c`` means ``a = (b < c)``.
"""

from __future__ import annotations

from . import nodes as n
from .errors import ParseError
from .lexer import EOF, IDENT, INT, KW, OP, REAL, STR, Token, tokenize

MAX_NESTING = 50  # parentheses / NOT / unary minus nested deeper than this are refused

_TYPE_NAMES = {
    "INTEGER": "INTEGER",
    "INT": "INTEGER",
    "REAL": "REAL",
    "FLOAT": "REAL",
    "DOUBLE": "REAL",
    "TEXT": "TEXT",
}


class Parser:
    def __init__(self, text: str) -> None:
        self.tokens = tokenize(text)
        self.pos = 0
        self.depth = 0

    # ------------------------------------------------------------- helpers

    @property
    def tok(self) -> Token:
        return self.tokens[self.pos]

    def error(self, message: str, tok: Token | None = None) -> ParseError:
        tok = tok or self.tok
        return ParseError(message, tok.line, tok.col)

    def advance(self) -> Token:
        tok = self.tok
        if tok.kind != EOF:
            self.pos += 1
        return tok

    def at_kw(self, *words: str) -> bool:
        return self.tok.kind == KW and self.tok.value in words

    def at_op(self, *ops: str) -> bool:
        return self.tok.kind == OP and self.tok.value in ops

    def accept_kw(self, word: str) -> bool:
        if self.at_kw(word):
            self.pos += 1
            return True
        return False

    def accept_op(self, op: str) -> bool:
        if self.at_op(op):
            self.pos += 1
            return True
        return False

    def expect_kw(self, word: str) -> None:
        if not self.accept_kw(word):
            raise self.error(f"expected {word} but found {self.tok.describe()}")

    def expect_op(self, op: str) -> None:
        if not self.accept_op(op):
            raise self.error(f"expected '{op}' but found {self.tok.describe()}")

    def identifier(self, what: str) -> str:
        if self.tok.kind != IDENT:
            raise self.error(f"expected {what} but found {self.tok.describe()}")
        return self.advance().value

    # ---------------------------------------------------------- statements

    def script(self) -> list:
        statements = []
        while True:
            while self.accept_op(";"):
                pass
            if self.tok.kind == EOF:
                return statements
            statements.append(self.statement())
            if self.tok.kind != EOF and not self.at_op(";"):
                raise self.error(f"expected ';' or end of input but found {self.tok.describe()}")

    def statement(self):
        if self.accept_kw("EXPLAIN"):
            analyze = self.accept_kw("ANALYZE")
            if not self.at_kw("SELECT"):
                raise self.error("EXPLAIN only works on SELECT")
            return n.Explain(self.select(), analyze)
        if self.at_kw("SELECT"):
            return self.select()
        if self.accept_kw("CREATE"):
            if self.accept_kw("TABLE"):
                return self.create_table()
            if self.accept_kw("INDEX"):
                return self.create_index()
            raise self.error(
                f"expected TABLE or INDEX after CREATE but found {self.tok.describe()}"
            )
        if self.accept_kw("INSERT"):
            return self.insert()
        raise self.error(
            "expected SELECT, INSERT, CREATE TABLE, CREATE INDEX or EXPLAIN "
            f"but found {self.tok.describe()}"
        )

    def if_not_exists(self) -> bool:
        if self.accept_kw("IF"):
            self.expect_kw("NOT")
            self.expect_kw("EXISTS")
            return True
        return False

    def create_table(self) -> n.CreateTable:
        if_not_exists = self.if_not_exists()
        name = self.identifier("a table name")
        self.expect_op("(")
        columns = []
        seen = set()
        while True:
            col_tok = self.tok
            col = self.identifier("a column name")
            if col.lower() in seen:
                raise self.error(f"column '{col}' is listed twice", col_tok)
            seen.add(col.lower())
            type_tok = self.tok
            if type_tok.kind != IDENT or type_tok.value.upper() not in _TYPE_NAMES:
                raise self.error(
                    "expected a column type (INTEGER, REAL or TEXT) "
                    f"but found {type_tok.describe()}"
                )
            self.advance()
            columns.append((col, _TYPE_NAMES[type_tok.value.upper()]))
            if self.accept_op(","):
                continue
            if self.at_op(")"):
                break
            raise self.error(
                f"column constraints are not supported; expected ',' or ')' "
                f"but found {self.tok.describe()}"
            )
        self.expect_op(")")
        return n.CreateTable(name, tuple(columns), if_not_exists)

    def create_index(self) -> n.CreateIndex:
        if_not_exists = self.if_not_exists()
        name = self.identifier("an index name")
        self.expect_kw("ON")
        table = self.identifier("a table name")
        self.expect_op("(")
        column = self.identifier("a column name")
        if self.at_op(","):
            raise self.error("an index covers exactly one column")
        self.expect_op(")")
        return n.CreateIndex(name, table, column, if_not_exists)

    def insert(self) -> n.Insert:
        self.expect_kw("INTO")
        table = self.identifier("a table name")
        columns = None
        if self.accept_op("("):
            cols = [self.identifier("a column name")]
            while self.accept_op(","):
                cols.append(self.identifier("a column name"))
            self.expect_op(")")
            columns = tuple(cols)
        self.expect_kw("VALUES")
        rows = []
        while True:
            self.expect_op("(")
            row = [self.expr()]
            while self.accept_op(","):
                row.append(self.expr())
            self.expect_op(")")
            rows.append(tuple(row))
            if not self.accept_op(","):
                break
        return n.Insert(table, columns, tuple(rows))

    def select(self) -> n.Select:
        self.expect_kw("SELECT")
        distinct = False
        if self.accept_kw("DISTINCT"):
            distinct = True
        else:
            self.accept_kw("ALL")
        items = [self.select_item()]
        while self.accept_op(","):
            items.append(self.select_item())
        source = None
        if self.accept_kw("FROM"):
            source = self.source()
        where = self.expr() if self.accept_kw("WHERE") else None
        group_by: list = []
        if self.accept_kw("GROUP"):
            self.expect_kw("BY")
            group_by.append(self.expr())
            while self.accept_op(","):
                group_by.append(self.expr())
        having = self.expr() if self.accept_kw("HAVING") else None
        order_by: list = []
        if self.accept_kw("ORDER"):
            self.expect_kw("BY")
            while True:
                expr = self.expr()
                desc = False
                if self.accept_kw("DESC"):
                    desc = True
                else:
                    self.accept_kw("ASC")
                order_by.append(n.OrderItem(expr, desc))
                if not self.accept_op(","):
                    break
        limit = None
        offset = 0
        if self.accept_kw("LIMIT"):
            limit = self.count("LIMIT")
            if self.accept_kw("OFFSET"):
                offset = self.count("OFFSET")
            elif self.at_op(","):
                raise self.error("'LIMIT a, b' is not supported; write LIMIT b OFFSET a")
        return n.Select(
            tuple(items),
            source,
            where,
            tuple(group_by),
            having,
            tuple(order_by),
            limit,
            offset,
            distinct,
        )

    def count(self, what: str) -> int:
        if self.tok.kind != INT:
            raise self.error(f"{what} needs a whole number, 0 or more")
        return self.advance().value

    def select_item(self) -> n.SelectItem:
        if self.accept_op("*"):
            return n.SelectItem(None)
        if (
            self.tok.kind == IDENT
            and self.tokens[self.pos + 1].kind == OP
            and self.tokens[self.pos + 1].value == "."
            and self.tokens[self.pos + 2].kind == OP
            and self.tokens[self.pos + 2].value == "*"
        ):
            table = self.advance().value
            self.pos += 2
            return n.SelectItem(None, None, table)
        expr = self.expr()
        alias = None
        if self.accept_kw("AS"):
            alias = self.identifier("a name after AS")
        elif self.tok.kind == IDENT:
            alias = self.advance().value
        return n.SelectItem(expr, alias)

    def source(self):
        left = self.table_ref()
        while True:
            if self.accept_op(","):
                left = n.Join("INNER", left, self.table_ref(), None)
                continue
            if self.at_kw("JOIN", "INNER", "CROSS", "LEFT"):
                kind = "INNER"
                word = self.advance().value
                if word == "LEFT":
                    kind = "LEFT"
                    self.accept_kw("OUTER")
                if word != "JOIN":
                    self.expect_kw("JOIN")
                right = self.table_ref()
                on = self.expr() if self.accept_kw("ON") else None
                if word == "CROSS" and on is not None:
                    raise self.error("CROSS JOIN does not take ON")
                left = n.Join(kind, left, right, on)
                continue
            if self.tok.kind == IDENT and self.tok.value.upper() in ("RIGHT", "FULL", "NATURAL"):
                raise self.error(f"{self.tok.value.upper()} JOIN is not supported")
            return left

    def table_ref(self) -> n.TableRef:
        if self.at_op("("):
            raise self.error("subqueries are not supported")
        name = self.identifier("a table name")
        alias = None
        if self.accept_kw("AS"):
            alias = self.identifier("a name after AS")
        elif self.tok.kind == IDENT and self.tok.value.upper() not in ("RIGHT", "FULL", "NATURAL"):
            alias = self.advance().value
        return n.TableRef(name, alias)

    # --------------------------------------------------------- expressions

    def nest(self) -> None:
        self.depth += 1
        if self.depth > MAX_NESTING:
            raise self.error(f"expression is nested more than {MAX_NESTING} levels deep")

    def expr(self):
        return self.or_expr()

    def or_expr(self):
        left = self.and_expr()
        while self.accept_kw("OR"):
            left = n.Binary("OR", left, self.and_expr())
        return left

    def and_expr(self):
        left = self.not_expr()
        while self.accept_kw("AND"):
            left = n.Binary("AND", left, self.not_expr())
        return left

    def not_expr(self):
        if self.accept_kw("NOT"):
            self.nest()
            operand = self.not_expr()
            self.depth -= 1
            return n.Unary("NOT", operand)
        return self.equality()

    def equality(self):
        left = self.relational()
        while True:
            if self.at_op("=", "==", "!=", "<>"):
                op = self.advance().value
                op = "=" if op == "==" else "!=" if op == "<>" else op
                left = n.Binary(op, left, self.relational())
            elif self.accept_kw("IS"):
                negated = self.accept_kw("NOT")
                if not self.accept_kw("NULL"):
                    raise self.error("only IS NULL and IS NOT NULL are supported")
                left = n.IsNull(left, negated)
            elif self.at_kw("NOT") and self._next_is_kw("IN", "LIKE", "BETWEEN"):
                self.advance()
                left = self.postfix(left, True)
            elif self.at_kw("IN", "LIKE", "BETWEEN"):
                left = self.postfix(left, False)
            else:
                return left

    def _next_is_kw(self, *words: str) -> bool:
        nxt = self.tokens[self.pos + 1]
        return nxt.kind == KW and nxt.value in words

    def postfix(self, left, negated: bool):
        word = self.advance().value
        if word == "IN":
            self.expect_op("(")
            if self.at_kw("SELECT"):
                raise self.error("subqueries are not supported")
            if self.at_op(")"):
                raise self.error("IN needs at least one value")
            items = [self.expr()]
            while self.accept_op(","):
                items.append(self.expr())
            self.expect_op(")")
            return n.InList(left, tuple(items), negated)
        if word == "LIKE":
            pattern = self.relational()
            if self.tok.kind == IDENT and self.tok.value.upper() == "ESCAPE":
                raise self.error("LIKE ... ESCAPE is not supported")
            return n.Like(left, pattern, negated)
        low = self.additive()
        self.expect_kw("AND")
        high = self.additive()
        return n.Between(left, low, high, negated)

    def relational(self):
        left = self.additive()
        while self.at_op("<", "<=", ">", ">="):
            op = self.advance().value
            left = n.Binary(op, left, self.additive())
        return left

    def additive(self):
        left = self.multiplicative()
        while self.at_op("+", "-"):
            op = self.advance().value
            left = n.Binary(op, left, self.multiplicative())
        return left

    def multiplicative(self):
        left = self.unary()
        while self.at_op("*", "/", "%"):
            op = self.advance().value
            left = n.Binary(op, left, self.unary())
        return left

    def unary(self):
        if self.at_op("-", "+"):
            op = self.advance().value
            self.nest()
            operand = self.unary()
            self.depth -= 1
            return n.Unary(op, operand)
        return self.primary()

    def primary(self):
        tok = self.tok
        if tok.kind in (INT, REAL, STR):
            self.advance()
            return n.Literal(tok.value)
        if tok.kind == KW:
            if tok.value == "NULL":
                self.advance()
                return n.Literal(None)
            if tok.value in ("TRUE", "FALSE"):
                self.advance()
                return n.Literal(1 if tok.value == "TRUE" else 0)
            if tok.value == "SELECT":
                raise self.error("subqueries are not supported")
        if self.accept_op("("):
            if self.at_kw("SELECT"):
                raise self.error("subqueries are not supported")
            self.nest()
            inner = self.expr()
            self.depth -= 1
            self.expect_op(")")
            return inner
        if tok.kind == IDENT:
            self.advance()
            if self.at_op("("):
                return self.call(tok)
            if self.accept_op("."):
                return n.Name(tok.value, self.identifier("a column name after '.'"))
            return n.Name(None, tok.value)
        raise self.error(f"expected a value or column but found {tok.describe()}")

    def call(self, name_tok: Token):
        func = name_tok.value.upper()
        if func not in n.AGG_FUNCS:
            raise self.error(
                f"unknown function '{name_tok.value}' (only COUNT, SUM, AVG, MIN, MAX exist)",
                name_tok,
            )
        self.expect_op("(")
        if self.accept_op("*"):
            if func != "COUNT":
                raise self.error(f"{func}(*) is not allowed; only COUNT(*)", name_tok)
            self.expect_op(")")
            return n.Agg("COUNT", None)
        distinct = self.accept_kw("DISTINCT")
        if not distinct:
            self.accept_kw("ALL")
        self.nest()
        arg = self.expr()
        self.depth -= 1
        if self.at_op(","):
            raise self.error(f"{func} takes exactly one argument", name_tok)
        self.expect_op(")")
        return n.Agg(func, arg, distinct)


def parse_script(text: str) -> list:
    """Parse zero or more statements separated by semicolons."""
    return Parser(text).script()


def parse_expression(text: str):
    """Parse one stand-alone expression (used by tests)."""
    parser = Parser(text)
    expr = parser.expr()
    if parser.tok.kind != EOF:
        raise parser.error(f"unexpected {parser.tok.describe()} after expression")
    return expr
