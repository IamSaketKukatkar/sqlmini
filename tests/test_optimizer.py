"""Each optimizer rule: what it does to the plan, and that results do not change."""

from __future__ import annotations

import itertools

import pytest

from sqlmini import Database
from sqlmini import nodes as n
from sqlmini.optimizer import ALL_RULES, fold, split_and
from sqlmini.parser import parse_expression

from .conftest import canon, load


def plan_of(db: Database, sql: str) -> str:
    return db.explain(sql)


def only(rule: str) -> Database:
    return load(Database(rules=frozenset([rule])))


# ----------------------------------------------------------- constant folding


@pytest.mark.parametrize(
    "text, expected",
    [
        ("1 + 2 * 3", "7"),
        ("7 / 2", "3"),
        ("1 / 0", "NULL"),
        ("a + (2 * 3)", "a + 6"),
        ("a AND 0", "0"),
        ("0 AND a", "0"),
        ("a OR 1", "1"),
        ("a OR 'x'", "a OR 'x'"),  # 'x' is false as a number, so nothing is decided
        ("a AND 1", "a AND 1"),  # cannot drop: the value of "a AND 1" is 0/1/NULL, not a
        ("a AND NULL", "a AND NULL"),  # NULL AND a is NULL or FALSE, depends on a
        ("NOT (1 = 1)", "0"),
        ("2 IN (1, 2, NULL)", "1"),
        ("3 IN (1, 2, NULL)", "NULL"),
        ("5 BETWEEN 1 AND 10", "1"),
        ("'abc' LIKE 'A%'", "1"),
        ("NULL IS NULL", "1"),
        ("a IN (1 + 1, 2 * 2)", "a IN (2, 4)"),
        ("-(-3)", "3"),
    ],
)
def test_fold(text, expected):
    assert n.to_sql(fold(parse_expression(text))) == expected


def test_fold_shows_in_the_plan(db):
    assert "Filter" not in plan_of(db, "SELECT id FROM emp WHERE 1 = 1")
    assert "emp.id > 6" in plan_of(db, "SELECT id FROM emp WHERE id > 2 * 3")
    unfolded = load(Database(optimize=False))
    assert "emp.id > (2 * 3)" in plan_of(unfolded, "SELECT id FROM emp WHERE id > 2 * 3")


def test_split_and():
    parts = split_and(parse_expression("a = 1 AND (b = 2 AND c = 3) AND (d OR e)"))
    assert [n.to_sql(p) for p in parts] == ["a = 1", "b = 2", "c = 3", "d OR e"]
    assert split_and(None) == []


# ---------------------------------------------------------- predicate pushdown


def test_pushdown_moves_single_table_conditions_below_the_join():
    db = only("pushdown")
    plan = plan_of(
        db,
        "SELECT e.id FROM emp e JOIN dept d ON e.dept = d.id WHERE e.salary > 90 AND d.floor = 1",
    )
    lines = [line.strip() for line in plan.splitlines()]
    assert lines == [
        "Project [e.id]",
        "NestedLoopJoin INNER ON e.dept = d.id",
        "Filter e.salary > 90",
        "SeqScan emp AS e",
        "Filter d.floor = 1",
        "SeqScan dept AS d",
    ]


def test_pushdown_turns_where_into_a_join_condition_for_comma_joins():
    db = only("pushdown")
    plan = plan_of(db, "SELECT e.id FROM emp e, dept d WHERE e.dept = d.id")
    assert "NestedLoopJoin INNER ON e.dept = d.id" in plan and "Filter" not in plan


def test_pushdown_never_moves_a_where_condition_under_the_null_side_of_a_left_join():
    db = only("pushdown")
    sql = "SELECT e.id FROM emp e LEFT JOIN dept d ON e.dept = d.id WHERE d.floor IS NULL AND e.id > 1"
    lines = [line.strip() for line in plan_of(db, sql).splitlines()]
    assert lines == [
        "Project [e.id]",
        "Filter d.floor IS NULL",  # stays above the join
        "NestedLoopJoin LEFT ON e.dept = d.id",
        "Filter e.id > 1",  # the left side is safe
        "SeqScan emp AS e",
        "SeqScan dept AS d",
    ]


def test_pushdown_of_on_conditions_in_a_left_join():
    db = only("pushdown")
    sql = (
        "SELECT e.id FROM emp e LEFT JOIN dept d ON e.dept = d.id AND d.floor = 1 AND e.salary > 90"
    )
    lines = [line.strip() for line in plan_of(db, sql).splitlines()]
    assert lines == [
        "Project [e.id]",
        # the left-side condition must stay in ON: failing it keeps the row, with NULLs
        "NestedLoopJoin LEFT ON (e.dept = d.id) AND (e.salary > 90)",
        "SeqScan emp AS e",
        "Filter d.floor = 1",  # right-side condition filters the right input
        "SeqScan dept AS d",
    ]


def test_having_is_not_pushed_below_the_aggregate(db):
    plan = plan_of(db, "SELECT dept FROM emp GROUP BY dept HAVING COUNT(*) > 1")
    lines = [line.strip() for line in plan.splitlines()]
    assert lines.index("Filter COUNT(*) > 1") < lines.index(
        "HashAggregate GROUP BY [emp.dept] COMPUTE [COUNT(*)]"
    )


def test_the_planted_bug_really_changes_the_plan():
    buggy = load(Database(bugs=frozenset(["leftjoin-pushdown"])))
    sql = "SELECT e.id FROM emp e LEFT JOIN dept d ON e.dept = d.id WHERE d.floor IS NULL"
    assert "FILTER d.floor IS NULL" in plan_of(buggy, sql)  # wrongly under the join
    good = load(Database())
    assert canon(buggy.execute(sql).rows) != canon(good.execute(sql).rows)


# -------------------------------------------------------------- join algorithm


def test_equi_join_becomes_hash_join_and_others_stay_nested_loop(db):
    assert "HashJoin INNER ON e.dept = d.id" in plan_of(
        db, "SELECT e.id FROM emp e JOIN dept d ON e.dept = d.id"
    )
    assert "HashJoin LEFT ON e.dept = d.id RESIDUAL e.salary > d.floor" in plan_of(
        db, "SELECT e.id FROM emp e LEFT JOIN dept d ON e.dept = d.id AND e.salary > d.floor"
    )
    assert "NestedLoopJoin INNER ON e.dept < d.id" in plan_of(
        db, "SELECT e.id FROM emp e JOIN dept d ON e.dept < d.id"
    )
    assert "NestedLoopJoin INNER ON (e.dept = d.id) OR (e.id = 1)" in plan_of(
        db, "SELECT e.id FROM emp e JOIN dept d ON e.dept = d.id OR e.id = 1"
    )
    assert "NestedLoopJoin INNER (no condition)" in plan_of(db, "SELECT e.id FROM emp e, dept d")


def test_hash_join_keys_can_be_written_either_way_round_and_be_expressions(db):
    assert "HashJoin INNER ON e.dept = d.id" in plan_of(
        db, "SELECT e.id FROM emp e JOIN dept d ON d.id = e.dept"
    )
    assert "HashJoin INNER ON e.dept + 10 = d.id" in plan_of(
        db, "SELECT e.id FROM emp e JOIN dept d ON e.dept + 10 = d.id"
    )


def test_hash_join_does_not_match_null_keys(db, lite):
    sql = "SELECT e.id, d.title FROM emp e JOIN dept d ON e.dept = d.id"
    assert "HashJoin" in plan_of(db, sql)
    rows = db.execute(sql).rows
    assert all(title != "Ghost" for _, title in rows)  # dept.id NULL never joins
    assert canon(rows) == canon(lite.execute(sql).fetchall())


def test_hash_join_applies_type_affinity_to_keys(lite):
    """emp.name is TEXT and holds '10'; dept.id is INTEGER 10. SQLite says they
    are equal in a comparison (the text is converted), so the hash join must too."""
    db = load(Database())
    sql = "SELECT e.id, d.title FROM emp e JOIN dept d ON e.name = d.id"
    assert "HashJoin" in plan_of(db, sql)
    assert db.execute(sql).rows == [(8, "Build")] == lite.execute(sql).fetchall()


# ------------------------------------------------------------- index selection


@pytest.mark.parametrize(
    "where, access",
    [
        ("dept = 10", "IndexScan emp USING emp_dept (emp.dept = 10)"),
        ("10 = dept", "IndexScan emp USING emp_dept (10 = emp.dept)"),
        ("dept IN (10, 30)", "IndexScan emp USING emp_dept (emp.dept IN (10, 30))"),
        ("dept > 10", "IndexScan emp USING emp_dept (emp.dept > 10)"),
        ("dept BETWEEN 10 AND 20", "IndexScan emp USING emp_dept (emp.dept BETWEEN 10 AND 20)"),
        (
            "dept >= 10 AND dept < 30",
            "IndexScan emp USING emp_dept ((emp.dept >= 10) AND (emp.dept < 30))",
        ),
        ("name = 'bo'", "IndexScan emp USING emp_name (emp.name = 'bo')"),
        ("salary < 80.5", "IndexScan emp USING emp_salary (emp.salary < 80.5)"),
        # equality wins over a range when both are possible
        ("salary > 1 AND dept = 10", "IndexScan emp USING emp_dept (emp.dept = 10)"),
    ],
)
def test_index_is_chosen(where, access, db, lite):
    sql = f"SELECT id FROM emp WHERE {where}"
    assert access in plan_of(db, sql)
    assert canon(db.execute(sql).rows) == canon(lite.execute(sql).fetchall())


@pytest.mark.parametrize(
    "where",
    [
        "id = 1",  # no index on id
        "dept + 0 = 10",  # not a bare column
        "dept != 10",
        "dept = boss",  # not a constant
        "dept = NULL",
        "dept NOT IN (10)",
        "dept = 10 OR dept = 20",  # OR is not split
        "dept NOT BETWEEN 1 AND 2",
        "name LIKE 'a%'",
    ],
)
def test_index_is_not_chosen(where, db, lite):
    sql = f"SELECT id FROM emp WHERE {where}"
    assert "IndexScan" not in plan_of(db, sql)
    assert canon(db.execute(sql).rows) == canon(lite.execute(sql).fetchall())


def test_index_keeps_the_rest_of_the_condition_as_a_filter(db):
    plan = plan_of(db, "SELECT id FROM emp WHERE dept = 10 AND salary > 50 AND name IS NOT NULL")
    assert "IndexScan emp USING emp_dept (emp.dept = 10)" in plan
    assert "FILTER (emp.salary > 50) AND (emp.name IS NOT NULL)" in plan


@pytest.mark.parametrize(
    "where",
    [
        "dept = '10'",  # text constant against an INTEGER column
        "dept IN ('10', 20.0, 'x', NULL)",
        "dept > '15'",
        "dept < 'abc'",  # every number is below every text value
        "dept > 'abc'",
        "name = 10",  # number against a TEXT column: compared as the text '10'
        "name > 5",
        "name IN (10, 'bo')",
        "salary = '80'",
        "salary BETWEEN '0' AND 90",
        "dept IN (10, 10.0, '10')",  # one key, must not return rows three times
        "dept > 10 AND dept > 20 AND dept <= 30 AND dept < 31",
        "dept >= 20 AND dept > 20",
        "dept <= 20 AND dept < 20",
        "dept > 30 AND dept < 10",
        "dept BETWEEN 20 AND 10",
        "dept >= 9223372036854775807",
        "salary >= -5 AND salary <= -5.0",
    ],
)
def test_index_scan_agrees_with_full_scan_and_sqlite(where, db, plain, lite):
    sql = f"SELECT id FROM emp WHERE {where}"
    assert "IndexScan" in plan_of(db, sql)
    expected = canon(lite.execute(sql).fetchall())
    assert canon(db.execute(sql).rows) == expected
    assert canon(plain.execute(sql).rows) == expected


def test_index_stays_correct_as_rows_are_added():
    db = Database(index_order=3)
    db.execute("CREATE TABLE t (k INTEGER, v TEXT)")
    db.execute("CREATE INDEX t_k ON t (k)")
    for i in range(200):
        db.execute(f"INSERT INTO t VALUES ({i % 17}, 'v{i}')")
        if i % 40 == 0:
            db.catalog.indexes["t_k"].tree.check()
    db.catalog.indexes["t_k"].tree.check()
    assert db.execute("SELECT COUNT(*) FROM t WHERE k = 5").rows == [(12,)]
    assert db.execute("SELECT COUNT(*) FROM t WHERE k BETWEEN 3 AND 4").rows == [(24,)]
    assert "IndexScan" in db.explain("SELECT COUNT(*) FROM t WHERE k = 5")


def test_nulls_are_not_in_the_index():
    db = Database()
    db.execute("CREATE TABLE t (k INTEGER)")
    db.execute("INSERT INTO t VALUES (NULL), (1), (NULL), (2)")
    db.execute("CREATE INDEX t_k ON t (k)")
    assert len(db.catalog.indexes["t_k"].tree) == 2
    assert db.execute("SELECT k FROM t WHERE k < 100 ORDER BY k").rows == [(1,), (2,)]


# ---------------------------------------------------------- projection pruning


def test_pruning_narrows_scans_and_folds_the_filter_in(db):
    plan = plan_of(db, "SELECT e.name FROM emp e JOIN dept d ON e.dept = d.id WHERE d.floor > 0")
    assert "SeqScan emp AS e cols=[name, dept]" in plan
    assert "SeqScan dept AS d cols=[id] FILTER d.floor > 0" in plan
    assert "cols=[]" in plan_of(db, "SELECT COUNT(*) FROM emp")
    assert "cols=" not in plan_of(db, "SELECT * FROM emp")


# -------------------------------------------------- every combination of rules

QUERIES = [
    "SELECT e.id, d.title FROM emp e LEFT JOIN dept d ON e.dept = d.id AND d.floor > 1 WHERE e.salary > 0",
    "SELECT d.title, COUNT(e.id) FROM dept d LEFT JOIN emp e ON e.dept = d.id GROUP BY d.title HAVING COUNT(*) > 0",
    "SELECT e.id FROM emp e JOIN emp b ON e.boss = b.id WHERE b.dept = 10 AND e.salary BETWEEN 0 AND 100",
    "SELECT DISTINCT e.dept FROM emp e, dept d WHERE e.dept = d.id AND 1 = 1 AND d.floor IN (1, 2)",
    "SELECT name FROM emp WHERE dept IN (10, 20) AND name > 'B' ORDER BY name LIMIT 3",
    "SELECT e.id, d.id, x.a FROM emp e LEFT JOIN dept d ON e.dept = d.id LEFT JOIN empty x ON x.a = d.id WHERE x.a IS NULL",
]


@pytest.mark.parametrize("sql", QUERIES)
def test_every_subset_of_rules_gives_the_same_rows(sql, lite):
    expected = canon(lite.execute(sql).fetchall())
    rules = sorted(ALL_RULES)
    for size in range(len(rules) + 1):
        for subset in itertools.combinations(rules, size):
            db = load(Database(rules=frozenset(subset)))
            assert canon(db.execute(sql).rows) == expected, subset
