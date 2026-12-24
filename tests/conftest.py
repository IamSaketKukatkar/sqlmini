"""Shared fixtures: a small hand-made database loaded into sqlmini and SQLite."""

from __future__ import annotations

import sqlite3

import pytest

from sqlmini import Database

# Clearly synthetic test data, written by hand to cover NULLs, duplicates,
# negative numbers, mixed case, non-ASCII text and numbers stored as text.
SETUP = [
    "CREATE TABLE emp (id INTEGER, name TEXT, dept INTEGER, salary REAL, boss INTEGER)",
    "INSERT INTO emp VALUES (1, 'Asha', 10, 120.5, NULL), (2, 'bo', 10, 80.0, 1)",
    "INSERT INTO emp VALUES (3, 'Chen', 20, NULL, 1), (4, 'Dév', 20, 95.25, 3)",
    "INSERT INTO emp VALUES (5, NULL, NULL, 70.0, 3), (6, 'asha', 30, 120.5, 1)",
    "INSERT INTO emp VALUES (7, 'Emoji 😀', 30, -5.0, 6), (8, '10', 10, 0.0, 2)",
    "CREATE TABLE dept (id INTEGER, title TEXT, floor INTEGER)",
    "INSERT INTO dept VALUES (10, 'Build', 1), (20, 'Test', 2), (40, 'Empty', NULL), (NULL, 'Ghost', 3)",
    "CREATE TABLE empty (a INTEGER, b TEXT)",
    "CREATE INDEX emp_dept ON emp (dept)",
    "CREATE INDEX emp_name ON emp (name)",
    "CREATE INDEX emp_salary ON emp (salary)",
]


def load(db: Database) -> Database:
    for statement in SETUP:
        db.execute(statement)
    return db


@pytest.fixture
def db() -> Database:
    return load(Database())


@pytest.fixture
def plain() -> Database:
    return load(Database(optimize=False))


@pytest.fixture
def lite():
    conn = sqlite3.connect(":memory:")
    for statement in SETUP:
        conn.execute(statement)
    yield conn
    conn.close()


def canon(rows) -> list:
    """Rows in a canonical order, with INTEGER and REAL kept apart."""

    def key(value):
        if value is None:
            return (0, 0, "")
        if isinstance(value, str):
            return (2, 0, value)
        return (1, value, type(value).__name__)

    return sorted(tuple(key(v) for v in row) for row in rows)
