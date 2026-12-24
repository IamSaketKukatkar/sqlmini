#!/usr/bin/env bash
# Re-runs everything behind the numbers in the README and writes the raw
# output to docs/results/. The run quoted in the README took about an hour on
# a busy laptop; most of that is the "optimizer off" joins in the benchmark.
#
#   pip install -e ".[dev]"
#   bash scripts/reproduce.sh
#
# Environment variables:
#   WORKERS   parallel processes for the fuzzer (default 8)
#   DATA      folder for the OpenFlights files (default data/openflights)
set -euo pipefail
cd "$(dirname "$0")/.."

WORKERS="${WORKERS:-8}"
DATA="${DATA:-data/openflights}"
OUT=docs/results
mkdir -p "$OUT"

echo "== 1. differential fuzzing against SQLite: 40,000 seeds"
sqlmini fuzz --seeds 40000 --workers "$WORKERS" --verbose | tee "$OUT/fuzz_clean.txt"

echo "== 2. the four planted bugs, 2,000 seeds each (each run is expected to FAIL)"
for bug in null-compare floor-div leftjoin-pushdown index-bound; do
  sqlmini fuzz --seeds 2000 --workers "$WORKERS" --show 1 --bug "$bug" \
    | tee "$OUT/fuzz_bug_${bug}.txt" || true
done

echo "== 3. benchmark on the OpenFlights data"
if [ ! -f "$DATA/routes.dat" ]; then
  python scripts/fetch_openflights.py "$DATA"
fi
python -u scripts/bench.py "$DATA" --out "$OUT/bench.json" | tee "$OUT/bench.txt"
