from __future__ import annotations

import os
import sys

import pytest

from sqlmini import Database
from sqlmini.csvload import CsvError, load_csv, parse_column_spec


def write(tmp_path, name: str, data: bytes) -> str:
    path = tmp_path / name
    path.write_bytes(data)
    return str(path)


def test_types_are_inferred(tmp_path):
    path = write(tmp_path, "p.csv", b"id,name,score,note\n1,Ann,3.5,x\n2,Bob,4,\n3,Cy,,7\n")
    db = Database()
    loaded = load_csv(db, path, "people")
    assert loaded.rows == 3
    assert loaded.columns == [
        ("id", "INTEGER"),
        ("name", "TEXT"),
        ("score", "REAL"),
        ("note", "TEXT"),
    ]
    assert db.execute("SELECT * FROM people").rows == [
        (1, "Ann", 3.5, "x"),
        (2, "Bob", 4.0, None),
        (3, "Cy", None, "7"),
    ]


def test_crlf_bom_quotes_and_embedded_newlines(tmp_path):
    data = '\ufeffid,text\r\n1,"a, b"\r\n2,"line one\r\nline two"\r\n3,"say ""hi"""\r\n'.encode()
    db = Database()
    load_csv(db, write(tmp_path, "w.csv", data), "t")
    assert db.execute("SELECT * FROM t").columns == ["id", "text"]
    assert db.execute("SELECT text FROM t ORDER BY id").rows == [
        ("a, b",),
        ("line one\r\nline two",),
        ('say "hi"',),
    ]


def test_unicode_and_emoji(tmp_path):
    data = "città,note\nMünchen,😀\n東京,naïve\n".encode()
    db = Database()
    loaded = load_csv(db, write(tmp_path, "u.csv", data), "places")
    assert [c for c, _ in loaded.columns] == ["città", "note"]
    assert db.execute("SELECT note FROM places WHERE città = '東京'").rows == [("naïve",)]


def test_header_names_are_cleaned_and_made_unique(tmp_path):
    data = b"First Name,first name,2nd,,a-b\n1,2,3,4,5\n"
    loaded = load_csv(Database(), write(tmp_path, "h.csv", data), "t")
    assert [c for c, _ in loaded.columns] == ["First_Name", "first_name_2", "c_2nd", "col4", "a_b"]


def test_no_header_and_explicit_columns_and_null_marker(tmp_path):
    data = b'1,"x",\\N\n2,\\N,2.5\n'
    db = Database()
    loaded = load_csv(
        db,
        write(tmp_path, "n.dat", data),
        "t",
        columns=parse_column_spec("id INTEGER, tag TEXT, v REAL"),
        header=False,
        null_values=("\\N",),
    )
    assert loaded.rows == 2
    assert db.execute("SELECT * FROM t").rows == [(1, "x", None), (2, None, 2.5)]


def test_no_header_without_columns_gets_generated_names(tmp_path):
    loaded = load_csv(Database(), write(tmp_path, "g.csv", b"1,a\n2,b\n"), "t", header=False)
    assert loaded.columns == [("c1", "INTEGER"), ("c2", "TEXT")]


def test_explicit_types_follow_column_affinity(tmp_path):
    db = Database()
    path = write(tmp_path, "a.csv", b"n\n12\nabc\n3.0\n")
    load_csv(db, path, "t", columns=[("n", "INTEGER")])
    assert db.execute("SELECT n FROM t").rows == [(12,), ("abc",), (3,)]


def test_big_integers_and_exponents_are_not_integer_columns(tmp_path):
    data = b"a,b,c\n99999999999999999999,1e3,007\n1,2,3\n"
    loaded = load_csv(Database(), write(tmp_path, "b.csv", data), "t")
    assert [t for _, t in loaded.columns] == ["REAL", "REAL", "INTEGER"]


def test_tab_delimiter(tmp_path):
    db = Database()
    load_csv(db, write(tmp_path, "t.tsv", b"a\tb\n1\tx y\n"), "t", delimiter="\t")
    assert db.execute("SELECT * FROM t").rows == [(1, "x y")]


def test_header_only_file_makes_an_empty_text_table(tmp_path):
    db = Database()
    loaded = load_csv(db, write(tmp_path, "e.csv", b"a,b\n"), "t")
    assert loaded.rows == 0 and loaded.columns == [("a", "TEXT"), ("b", "TEXT")]
    assert db.execute("SELECT COUNT(*) FROM t").rows == [(0,)]


def test_ten_thousand_rows(tmp_path):
    lines = ["id,group,value"] + [f"{i},{i % 7},{i * 0.5}" for i in range(10_000)]
    db = Database()
    loaded = load_csv(db, write(tmp_path, "big.csv", "\n".join(lines).encode()), "big")
    assert loaded.rows == 10_000
    assert db.execute('SELECT COUNT(*), SUM(value) FROM big WHERE "group" = 3').rows == [
        (1429, 3573214.5)
    ]


@pytest.mark.parametrize(
    "data, kwargs, fragment",
    [
        (b"", {}, "is empty"),
        (b"\n\n", {}, "is empty"),
        (b"a,b\n1,2\n3\n", {}, r"line 3 has 1 field\(s\), expected 2"),
        (b"a,b\n1,2,3\n", {}, r"line 2 has 3 field\(s\), expected 2"),
        (b"a\n\xff\xfe\n", {}, "not valid UTF-8"),
        (b"a,b\n1,2\n", {"delimiter": "::"}, "exactly one character"),
        (b"a\n1\n2\n3\n", {"max_rows": 2}, "more than 2 rows"),
        (b"a,b\n1,2\n", {"columns": [("x", "INTEGER")]}, r"has 2 column\(s\) but 1 were declared"),
    ],
)
def test_bad_files(tmp_path, data, kwargs, fragment):
    with pytest.raises(CsvError, match=fragment):
        load_csv(Database(), write(tmp_path, "bad.csv", data), "t", **kwargs)


def test_missing_file_and_folder(tmp_path):
    with pytest.raises(CsvError, match="no such file"):
        load_csv(Database(), str(tmp_path / "nope.csv"), "t")
    with pytest.raises(CsvError, match="is a folder"):
        load_csv(Database(), str(tmp_path), "t")


def test_windows_style_path(tmp_path):
    """A path with backslashes and spaces must be passed through untouched."""
    folder = tmp_path / "my data"
    folder.mkdir()
    path = write(folder, "f.csv", b"a\n1\n")
    if os.sep == "\\":
        assert "\\" in path
    assert load_csv(Database(), path, "t").rows == 1
    with pytest.raises(CsvError, match="no such file"):
        load_csv(Database(), r"C:\no\such\folder\f.csv", "t2")


@pytest.mark.skipif(
    sys.platform == "win32", reason="chmod cannot make a file unreadable on Windows"
)
def test_unreadable_file(tmp_path):
    path = write(tmp_path, "secret.csv", b"a\n1\n")
    os.chmod(path, 0)
    try:
        if os.access(path, os.R_OK):
            pytest.skip("running as a user who can read everything")
        with pytest.raises(CsvError, match="permission denied"):
            load_csv(Database(), path, "t")
    finally:
        os.chmod(path, 0o600)


def test_table_must_not_exist_already(tmp_path):
    db = Database()
    path = write(tmp_path, "a.csv", b"a\n1\n")
    load_csv(db, path, "t")
    with pytest.raises(Exception, match="already exists"):
        load_csv(db, path, "t")


def test_parse_column_spec_errors():
    with pytest.raises(Exception, match="expected a column type"):
        parse_column_spec("a, b")
    assert parse_column_spec("a int, b TEXT") == [("a", "INTEGER"), ("b", "TEXT")]
