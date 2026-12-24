"""The helper scripts must keep working: run the benchmark on a tiny synthetic
dataset, and the downloader against a fake network."""

from __future__ import annotations

import importlib.util
import io
import json
import pathlib
import urllib.error

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent


def load_script(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# Synthetic rows in the OpenFlights file layout (no header, \N for NULL).
AIRPORTS = (
    '1,"Alpha Field","Pune","India","AAA","VAAA",18.5,73.9,5100,5.5,"N","Asia/Kolkata","airport","Test"\n'
    '2,"Beta Strip","Delhi","India","BBB","VBBB",28.6,77.2,700,5.5,"N","Asia/Kolkata","airport","Test"\n'
    '3,"Gamma Port","Oslo","Norway","CCC",\\N,59.9,10.7,\\N,1,"E","Europe/Oslo","airport","Test"\n'
)
AIRLINES = (
    '24,"Lufthansa",\\N,"LH","DLH","LUFTHANSA","Germany","Y"\n7,"Tiny Air",\\N,"",\\N,\\N,\\N,"N"\n'
)
ROUTES = (
    "LH,24,AAA,1,CCC,3,,0,320\n"
    "LH,24,BBB,2,CCC,3,,0,320\n"
    "TA,7,CCC,3,AAA,1,Y,1,AT7\n"
    "ZZ,\\N,AAA,1,BBB,\\N,,0,\\N\n"
)


def test_bench_runs_end_to_end_on_synthetic_data(tmp_path, capsys):
    bench = load_script("bench")
    for name, text in (("airports", AIRPORTS), ("airlines", AIRLINES), ("routes", ROUTES)):
        (tmp_path / f"{name}.dat").write_text(text, encoding="utf-8")
    out = tmp_path / "bench.json"
    assert bench.main([str(tmp_path), "--out", str(out)]) == 0
    data = json.loads(out.read_text(encoding="utf-8"))
    assert [q["name"][:2] for q in data["queries"]] == ["Q1", "Q2", "Q3", "Q4", "Q5", "Q6"]
    assert data["load"]["routes"]["rows"] == 4
    for query in data["queries"]:
        for config in query["configs"].values():
            assert config.get("matches_sqlite", True) is True
    assert "same rows as SQLite" in capsys.readouterr().out


def test_bench_reports_missing_data(tmp_path, capsys):
    bench = load_script("bench")
    assert bench.main([str(tmp_path)]) == 2
    assert "run scripts/fetch_openflights.py first" in capsys.readouterr().err


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_fetch_writes_files_without_touching_the_network(tmp_path, monkeypatch, capsys):
    fetch = load_script("fetch_openflights")
    seen = []

    def fake_urlopen(request, timeout):
        seen.append((request.full_url, timeout, request.get_header("User-agent")))
        return FakeResponse(b"1,2,3\n")

    monkeypatch.setattr(fetch.urllib.request, "urlopen", fake_urlopen)
    assert fetch.main(["fetch", str(tmp_path / "data")]) == 0
    assert sorted(p.name for p in (tmp_path / "data").iterdir()) == sorted(fetch.FILES)
    assert all(url.startswith("https://raw.githubusercontent.com/") for url, _, _ in seen)
    assert all(
        timeout == fetch.TIMEOUT_SECONDS and agent == "sqlmini/0.1.0" for _, timeout, agent in seen
    )
    assert "sha256" in capsys.readouterr().out


@pytest.mark.parametrize("failure", ["offline", "timeout", "too-big"])
def test_fetch_failures_are_one_line_and_exit_1(tmp_path, monkeypatch, capsys, failure):
    fetch = load_script("fetch_openflights")

    def fake_urlopen(request, timeout):
        if failure == "offline":
            raise urllib.error.URLError("no route to host")
        if failure == "timeout":
            raise TimeoutError("timed out")
        return FakeResponse(b"x" * (fetch.MAX_BYTES + 1))

    monkeypatch.setattr(fetch.urllib.request, "urlopen", fake_urlopen)
    assert fetch.main(["fetch", str(tmp_path / "data")]) == 1
    err = capsys.readouterr().err
    assert err.startswith("could not download airports.dat") and err.count("\n") == 1
    assert not any((tmp_path / "data").glob("*.dat"))


def test_fetch_usage_error(capsys):
    fetch = load_script("fetch_openflights")
    assert fetch.main(["fetch"]) == 2
