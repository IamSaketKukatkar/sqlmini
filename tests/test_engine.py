"""End-to-end behaviour of the engine, mostly checked against SQLite itself."""

from __future__ import annotations

import pytest

from sqlmini import Database, SqlError
from sqlmini.errors import ExecError, PlanError

from .conftest import canon

# Each query is run on sqlmini (optimizer on and off) and on SQLite; all three
# must return the same multiset of rows with the same types.
SAME_AS_SQLITE = [
    # three-valued logic
    "SELECT NULL AND 0, NULL AND 1, NULL OR 1, NULL OR 0, NOT NULL, NULL = NULL, NULL != 1",
    "SELECT 1 AND 1, 1 AND 0, 0 OR 0, NOT 0, NOT 5, 2 AND 'x', 'x' OR 0",
    "SELECT NULL IS NULL, NULL IS NOT NULL, 0 IS NULL, '' IS NULL",
    "SELECT 1 IN (1, NULL), 2 IN (1, NULL), NULL IN (1, 2), 2 NOT IN (1, NULL), 2 NOT IN (1, 3)",
    "SELECT NULL BETWEEN 1 AND 2, 1 BETWEEN NULL AND 2, 3 BETWEEN NULL AND 2, 1 NOT BETWEEN 2 AND NULL",
    "SELECT NULL LIKE 'a', 'a' LIKE NULL, 'a' NOT LIKE NULL",
    "SELECT id FROM emp WHERE salary > 90",
    "SELECT id FROM emp WHERE NOT (salary > 90)",
    "SELECT id FROM emp WHERE salary > 90 OR salary <= 90",
    "SELECT id FROM emp WHERE salary IS NULL OR name IS NULL",
    "SELECT id FROM emp WHERE dept NOT IN (10, NULL)",
    "SELECT id FROM emp WHERE dept IN (10, NULL)",
    "SELECT id, salary > 90, dept = 10 AND salary > 90, dept = 10 OR salary > 90 FROM emp",
    # arithmetic
    "SELECT 7 / 2, -7 / 2, 7 / -2, 7 % 3, -7 % 3, 7 / 0, 7 % 0, 7.0 / 2, 1 / 3.0",
    "SELECT 1 + 2 * 3, (1 + 2) * 3, 10 - 4 - 3, 2 * 3 % 4, - 3 + 5, -(3 + 5)",
    "SELECT '3' + 4, '3.0' + 4, 'abc' + 4, '7up' * 2, -'5', +'5', 1 + NULL",
    "SELECT 9223372036854775807 + 1, 9223372036854775807 * 3, -9223372036854775807 - 2",
    "SELECT id, salary * 2, salary / 0, id / 2, id % 3, salary - salary FROM emp",
    # comparison and type affinity
    "SELECT 1 < 2, 2 < 1, 1 = 1.0, 'a' < 'b', 'B' < 'a', 1 < 'a', 'a' < 1, '10' < '9', 10 < 9",
    "SELECT id FROM emp WHERE id = '3'",
    "SELECT id FROM emp WHERE id IN ('1', '2', 'x', 3.0)",
    "SELECT id FROM emp WHERE name = 10",
    "SELECT id FROM emp WHERE name > 5",
    "SELECT id FROM emp WHERE +id = '3'",
    "SELECT id FROM emp WHERE id BETWEEN '2' AND '4'",
    "SELECT id FROM emp WHERE salary = 80",
    "SELECT id FROM emp WHERE salary = '80.0'",
    "SELECT e.id, d.id FROM emp e JOIN dept d ON e.name = d.id",
    "SELECT name FROM emp WHERE name LIKE 'a%'",
    "SELECT name FROM emp WHERE name LIKE '%😀'",
    "SELECT name FROM emp WHERE name NOT LIKE '%a%'",
    "SELECT name FROM emp WHERE name LIKE '__'",
    "SELECT id FROM emp WHERE id LIKE '1'",
    # projection, DISTINCT, ORDER BY, LIMIT
    "SELECT * FROM emp",
    "SELECT e.*, d.title FROM emp e JOIN dept d ON e.dept = d.id",
    "SELECT DISTINCT dept FROM emp",
    "SELECT DISTINCT dept, salary FROM emp",
    "SELECT DISTINCT salary > 90 FROM emp",
    "SELECT name FROM emp ORDER BY name LIMIT 3",
    "SELECT id FROM emp ORDER BY salary DESC, id LIMIT 4 OFFSET 2",
    "SELECT id FROM emp ORDER BY id LIMIT 0",
    "SELECT id FROM emp ORDER BY id LIMIT 100 OFFSET 7",
    "SELECT id FROM emp ORDER BY id LIMIT 5 OFFSET 100",
    "SELECT 1",
    "SELECT 1 WHERE 0",
    "SELECT 'x' AS a, 2 AS b WHERE 1",
    # joins
    "SELECT e.id, d.title FROM emp e INNER JOIN dept d ON e.dept = d.id",
    "SELECT e.id, d.title FROM emp e LEFT JOIN dept d ON e.dept = d.id",
    "SELECT e.id, d.title FROM emp e LEFT JOIN dept d ON e.dept = d.id WHERE d.title IS NULL",
    "SELECT e.id, d.title FROM emp e LEFT JOIN dept d ON e.dept = d.id AND d.floor > 1",
    "SELECT e.id, d.title FROM emp e LEFT JOIN dept d ON e.dept = d.id AND e.salary > 90",
    "SELECT e.id, d.title FROM emp e LEFT JOIN dept d ON e.dept = d.id WHERE d.floor = 2",
    "SELECT e.id, d.title FROM emp e LEFT JOIN dept d ON e.dept = d.id WHERE e.salary > 90",
    "SELECT e.id, d.title FROM emp e LEFT JOIN dept d ON 1 = 0",
    "SELECT d.title, e.id FROM dept d LEFT JOIN emp e ON e.dept = d.id",
    "SELECT e.id, d.id FROM emp e, dept d WHERE e.dept = d.id",
    "SELECT e.id, d.id FROM emp e CROSS JOIN dept d",
    "SELECT e.id, d.id FROM emp e JOIN dept d ON e.dept < d.id",
    "SELECT e.id, d.id FROM emp e JOIN dept d ON e.dept = d.id OR d.id IS NULL",
    "SELECT e.id, b.name FROM emp e JOIN emp b ON e.boss = b.id",
    "SELECT e.id, b.name, bb.name FROM emp e LEFT JOIN emp b ON e.boss = b.id LEFT JOIN emp bb ON b.boss = bb.id",
    "SELECT e.id, d.title, b.name FROM emp e JOIN dept d ON e.dept = d.id LEFT JOIN emp b ON e.boss = b.id WHERE d.floor >= 1",
    "SELECT e.id FROM emp e JOIN dept d ON e.dept + 10 = d.id",
    "SELECT e.id FROM emp e JOIN empty x ON e.id = x.a",
    "SELECT e.id, x.b FROM emp e LEFT JOIN empty x ON e.id = x.a",
    "SELECT x.a FROM empty x LEFT JOIN emp e ON e.id = x.a",
    # aggregates
    "SELECT COUNT(*), COUNT(name), COUNT(salary), COUNT(DISTINCT dept) FROM emp",
    "SELECT SUM(salary), AVG(salary), MIN(salary), MAX(salary) FROM emp",
    "SELECT SUM(id), AVG(id), MIN(name), MAX(name) FROM emp",
    "SELECT SUM(DISTINCT salary), AVG(DISTINCT salary), COUNT(DISTINCT salary) FROM emp",
    "SELECT COUNT(*), SUM(a), AVG(a), MIN(a), MAX(a), COUNT(a) FROM empty",
    "SELECT COUNT(*) FROM emp WHERE 0",
    "SELECT SUM(name), AVG(name) FROM emp",
    "SELECT dept, COUNT(*), SUM(salary) FROM emp GROUP BY dept",
    "SELECT dept, COUNT(*) FROM emp GROUP BY dept HAVING COUNT(*) > 2",
    "SELECT dept, AVG(salary) FROM emp GROUP BY dept HAVING AVG(salary) IS NOT NULL AND dept > 10",
    "SELECT dept FROM emp GROUP BY dept HAVING MAX(salary) > 100",
    "SELECT dept % 20, COUNT(*) FROM emp GROUP BY dept % 20",
    "SELECT dept, salary > 90, COUNT(*) FROM emp GROUP BY dept, salary > 90",
    "SELECT COUNT(*) + 1, SUM(id) * 2 - MIN(id) FROM emp",
    "SELECT dept + 1, COUNT(*) FROM emp GROUP BY dept",
    "SELECT COUNT(*) FROM emp GROUP BY dept",
    "SELECT a, COUNT(*) FROM empty GROUP BY a",
    "SELECT d.title, COUNT(e.id), SUM(e.salary) FROM dept d LEFT JOIN emp e ON e.dept = d.id GROUP BY d.title",
    "SELECT DISTINCT COUNT(*) FROM emp GROUP BY dept",
    "SELECT dept, COUNT(*) AS c FROM emp GROUP BY dept ORDER BY c DESC, dept LIMIT 2",
    "SELECT dept FROM emp GROUP BY dept ORDER BY SUM(salary) DESC, dept LIMIT 2",
    "SELECT MAX(salary) FROM emp WHERE dept = 10",
]


@pytest.mark.parametrize("sql", SAME_AS_SQLITE)
def test_same_rows_as_sqlite(sql, db, plain, lite):
    expected = canon(lite.execute(sql).fetchall())
    assert canon(db.execute(sql).rows) == expected
    assert canon(plain.execute(sql).rows) == expected


ORDERED = [
    "SELECT id, name FROM emp ORDER BY name, id",
    "SELECT id, name FROM emp ORDER BY name DESC, id DESC",
    "SELECT id, salary FROM emp ORDER BY salary, id",
    "SELECT id, salary FROM emp ORDER BY 2 DESC, 1",
    "SELECT id AS k, dept AS d FROM emp ORDER BY d DESC, k",
    "SELECT id FROM emp ORDER BY dept * -1, id DESC",
    "SELECT name, dept FROM emp ORDER BY dept IS NULL, dept, id",
    "SELECT dept, COUNT(*) FROM emp GROUP BY dept ORDER BY COUNT(*) DESC, dept",
    "SELECT e.id, d.title FROM emp e LEFT JOIN dept d ON e.dept = d.id ORDER BY d.title, e.id",
    "SELECT id, dept FROM emp ORDER BY +2, id",
    "SELECT DISTINCT dept FROM emp ORDER BY dept DESC",
]


@pytest.mark.parametrize("sql", ORDERED)
def test_same_order_as_sqlite(sql, db, plain, lite):
    expected = lite.execute(sql).fetchall()
    assert db.execute(sql).rows == expected
    assert plain.execute(sql).rows == expected


def test_nulls_sort_first_ascending_and_last_descending(db):
    assert [r[0] for r in db.execute("SELECT dept FROM emp ORDER BY dept").rows][0] is None
    assert [r[0] for r in db.execute("SELECT dept FROM emp ORDER BY dept DESC").rows][-1] is None


def test_column_names(db):
    result = db.execute(
        "SELECT id, e.name, salary * 2, salary AS pay, COUNT(*) FROM emp e GROUP BY id, e.name, salary"
    )
    assert result.columns == ["id", "name", "salary * 2", "pay", "COUNT(*)"]
    assert db.execute("SELECT * FROM dept").columns == ["id", "title", "floor"]


def test_identifiers_are_case_insensitive(db):
    assert db.execute("select ID from EMP where Emp.Id = 1").rows == [(1,)]


def test_limit_stops_pulling_rows_early(db):
    """The Volcano model: LIMIT 2 means the scan below only produces 2 rows."""
    plan = db.explain("SELECT id FROM emp LIMIT 2", analyze=True)
    assert "Limit 2  (rows=2)" in plan
    assert "SeqScan emp cols=[id]  (rows=2)" in plan


def test_insert_column_list_and_expressions():
    db = Database()
    db.execute("CREATE TABLE t (a INTEGER, b TEXT, c REAL)")
    assert (
        db.execute("INSERT INTO t (c, a) VALUES (1 + 1, 2 * 3), (NULL, -1)").message
        == "2 rows inserted"
    )
    assert db.execute("INSERT INTO t VALUES ('12', 34, '5')").message == "1 row inserted"
    assert db.execute("SELECT * FROM t").rows == [(6, None, 2.0), (-1, None, None), (12, "34", 5.0)]


def test_insert_is_all_or_nothing():
    db = Database()
    db.execute("CREATE TABLE t (a INTEGER, b INTEGER)")
    with pytest.raises(PlanError, match=r"expects 2 value\(s\) per row but a row has 1"):
        db.execute("INSERT INTO t VALUES (1, 2), (3)")
    assert db.execute("SELECT COUNT(*) FROM t").rows == [(0,)]


@pytest.mark.parametrize(
    "sql, fragment",
    [
        ("SELECT * FROM nope", "no such table: nope"),
        ("SELECT nope FROM emp", "no such column: nope"),
        ("SELECT x.id FROM emp", "no such table in this query: x"),
        ("SELECT id FROM emp, dept", "ambiguous column name: id"),
        ("SELECT * FROM emp, emp", "used twice"),
        ("SELECT *", "needs a FROM clause"),
        ("SELECT x.* FROM emp", "no such table in this query: x"),
        ("SELECT id FROM emp WHERE COUNT(*) > 1", r"COUNT\(\) is not allowed in WHERE"),
        ("SELECT id FROM emp GROUP BY COUNT(*)", "not allowed in GROUP BY"),
        ("SELECT SUM(COUNT(*)) FROM emp", "argument of another aggregate"),
        ("SELECT e.id FROM emp e JOIN dept d ON COUNT(*) = 1", "not allowed in an ON condition"),
        ("SELECT id, COUNT(*) FROM emp", "must appear in GROUP BY"),
        ("SELECT name FROM emp GROUP BY dept", "must appear in GROUP BY"),
        ("SELECT dept FROM emp GROUP BY dept HAVING name = 'x'", "must appear in GROUP BY"),
        ("SELECT id FROM emp HAVING id > 1", "HAVING needs GROUP BY or an aggregate"),
        ("SELECT id FROM emp GROUP BY 1", "not a constant"),
        ("SELECT id FROM emp ORDER BY 2", "ORDER BY position 2 is out of range"),
        ("SELECT id FROM emp ORDER BY 0", "out of range"),
        ("SELECT id FROM emp ORDER BY -1", "out of range"),
        ("SELECT DISTINCT id FROM emp ORDER BY salary", "can only use selected columns"),
        ("INSERT INTO nope VALUES (1)", "no such table"),
        ("INSERT INTO emp (nope) VALUES (1)", "has no column 'nope'"),
        ("INSERT INTO dept (id, id) VALUES (1, 2)", "listed twice"),
        ("INSERT INTO dept VALUES (id, 'x', 1)", "must be constants"),
        ("INSERT INTO dept VALUES (COUNT(*), 'x', 1)", "must be constants"),
        ("CREATE TABLE emp (a INTEGER)", "already exists"),
        ("CREATE INDEX emp_dept ON emp (id)", "already exists"),
        ("CREATE INDEX i ON nope (a)", "no such table"),
        ("CREATE INDEX i ON emp (nope)", "has no column"),
        ("CREATE INDEX emp ON emp (id)", "already a table named"),
        ("CREATE TABLE emp_dept (a INTEGER)", "already an index named"),
    ],
)
def test_errors(sql, fragment, db):
    with pytest.raises(SqlError, match=fragment):
        db.execute(sql)


def test_if_not_exists(db):
    db.execute("CREATE TABLE IF NOT EXISTS emp (zzz INTEGER)")
    db.execute("CREATE INDEX IF NOT EXISTS emp_dept ON emp (id)")
    assert db.execute("SELECT COUNT(*) FROM emp").rows == [(8,)]


def test_execute_wants_exactly_one_statement(db):
    with pytest.raises(SqlError, match="exactly one statement, got 2"):
        db.execute("SELECT 1; SELECT 2")
    with pytest.raises(SqlError, match="exactly one statement, got 0"):
        db.execute("  ")
    assert [r.rows for r in db.execute_script("SELECT 1; SELECT 2;")] == [[(1,)], [(2,)]]


def test_sum_overflow_is_an_error_like_sqlite():
    db = Database()
    db.execute("CREATE TABLE t (a INTEGER)")
    db.execute("INSERT INTO t VALUES (9223372036854775807), (1)")
    with pytest.raises(ExecError, match="integer overflow"):
        db.execute("SELECT SUM(a) FROM t")
    assert db.execute("SELECT AVG(a) FROM t").rows == [(4.611686018427388e18,)]


def test_very_long_flat_expression_is_an_error_not_a_crash(db):
    sql = "SELECT " + " + ".join(["1"] * 20000)
    with pytest.raises(SqlError, match="too long or too deeply nested"):
        db.execute(sql)
    assert db.execute("SELECT " + " + ".join(["1"] * 100)).rows == [(100,)]


def test_large_table_group_and_join():
    db = Database()
    db.execute("CREATE TABLE big (k INTEGER, v INTEGER)")
    db.insert_rows("big", ((i % 100, i) for i in range(50_000)))
    db.execute("CREATE INDEX big_k ON big (k)")
    assert db.execute("SELECT COUNT(*), SUM(v) FROM big WHERE k = 7").rows == [(500, 12478500)]
    rows = db.execute("SELECT k, COUNT(*) FROM big GROUP BY k ORDER BY k LIMIT 2").rows
    assert rows == [(0, 500), (1, 500)]
    joined = db.execute(
        "SELECT COUNT(*) FROM big a JOIN big b ON a.v = b.v WHERE a.k = 3 AND b.k = 3"
    ).rows
    assert joined == [(500,)]


def test_unicode_and_emoji_round_trip():
    db = Database()
    db.execute('CREATE TABLE "naïve" ("größe" TEXT)')
    db.execute("INSERT INTO \"naïve\" VALUES ('日本語'), ('😀🎉'), ('é')")
    rows = db.execute('SELECT "größe" FROM "naïve" WHERE "größe" LIKE \'_🎉\'').rows
    assert rows == [("😀🎉",)]
    assert db.execute('SELECT COUNT(DISTINCT "größe") FROM "naïve"').rows == [(3,)]


def test_explain_statement_returns_plan_rows(db):
    result = db.execute("EXPLAIN SELECT id FROM emp WHERE dept = 10")
    assert result.columns == ["plan"]
    assert result.rows[-1][0].strip().startswith("IndexScan emp USING emp_dept")
    analyzed = db.execute("EXPLAIN ANALYZE SELECT id FROM emp WHERE dept = 10")
    assert "(rows=3)" in analyzed.rows[0][0]


def test_database_rejects_unknown_rules_and_bugs():
    with pytest.raises(ValueError, match="unknown bug"):
        Database(bugs=frozenset(["nope"]))
    with pytest.raises(ValueError, match="unknown rule"):
        Database(rules=frozenset(["nope"]))
