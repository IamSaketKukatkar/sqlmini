"""Download the three OpenFlights data files used by scripts/bench.py.

    python scripts/fetch_openflights.py data/openflights

Source:  https://github.com/jpatokal/openflights (data/ folder), documented at
         https://openflights.org/data.php
Licence: Open Database License (ODbL) 1.0. The files are not part of this
         repository; this script fetches them on request.
"""

from __future__ import annotations

import hashlib
import os
import sys
import urllib.error
import urllib.request

HOST = "raw.githubusercontent.com"
BASE = f"https://{HOST}/jpatokal/openflights/master/data/"
FILES = ("airports.dat", "airlines.dat", "routes.dat")
MAX_BYTES = 20 * 1024 * 1024
TIMEOUT_SECONDS = 30


def fetch(name: str) -> bytes:
    url = BASE + name
    if not url.startswith(f"https://{HOST}/"):
        raise ValueError("refusing to fetch from an unexpected host")
    request = urllib.request.Request(url, headers={"User-Agent": "sqlmini/0.1.0"})  # noqa: S310
    with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:  # noqa: S310  # nosec B310 - https URL built from a fixed host
        data = response.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError(f"{name} is larger than {MAX_BYTES} bytes")
    return data


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: fetch_openflights.py TARGET_FOLDER", file=sys.stderr)
        return 2
    target = argv[1]
    os.makedirs(target, exist_ok=True)
    for name in FILES:
        try:
            data = fetch(name)
        except (urllib.error.URLError, TimeoutError, ValueError) as exc:
            print(f"could not download {name}: {exc}", file=sys.stderr)
            return 1
        temp = os.path.join(target, name + ".tmp")
        with open(temp, "wb") as handle:
            handle.write(data)
        os.replace(temp, os.path.join(target, name))
        print(f"{name}: {len(data)} bytes, sha256 {hashlib.sha256(data).hexdigest()}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
