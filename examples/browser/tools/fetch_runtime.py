"""Download Pyodide's files that build.py needs into runtime/pyodide-0.29.0/, each checked by its SHA-256.

    python examples/browser/tools/fetch_runtime.py [--runtime DIR]

From https://cdn.jsdelivr.net/pyodide/v0.29.0/full/: first Pyodide's five core files (their SHA-256 are
pinned in build.PYODIDE_CORE), then every package archive build.py ships - the packages in build.PACKAGES
and everything they depend on, named and hashed by the lock file just checked.  A file already present
with the right SHA-256 is not downloaded again; a file with another SHA-256 is replaced.  A download
whose SHA-256 is not the expected one is not kept, and the script stops with exit status 1.

Only the standard library is used (urllib, which honours the proxy variables in the environment; the
certificate authorities come from Python's defaults, which honour SSL_CERT_FILE).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import build  # noqa: E402

BASE = f"https://cdn.jsdelivr.net/pyodide/v{build.PYODIDE_VERSION}/full/"
TIMEOUT_S = 120


class FetchError(Exception):
    """A file could not be downloaded, or is not the file expected."""


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def fetch_one(runtime: Path, name: str, sha256: str) -> str:
    """Make ``runtime/name`` the file with this SHA-256; returns what was done ("kept" or "downloaded")."""
    target = runtime / name
    if target.is_file() and _sha256(target.read_bytes()) == sha256:
        return "kept"
    url = BASE + name
    try:
        with urllib.request.urlopen(url, timeout=TIMEOUT_S) as response:
            data = response.read()
    except (urllib.error.URLError, OSError) as exc:
        raise FetchError(f"could not download {url}: {exc}") from exc
    found = _sha256(data)
    if found != sha256:
        raise FetchError(
            f"{url} is not the file expected (SHA-256 {found}, expected {sha256}); nothing was kept"
        )
    partial = target.with_name(target.name + ".part")
    partial.write_bytes(data)
    partial.replace(target)
    return "downloaded"


def fetch(runtime: Path) -> list[tuple[str, str]]:
    """Every file build.py needs, in order; returns (name, what was done) for each."""
    runtime.mkdir(parents=True, exist_ok=True)
    done = [(name, fetch_one(runtime, name, sha256)) for name, sha256 in build.PYODIDE_CORE.items()]
    lock = json.loads((runtime / "pyodide-lock.json").read_text(encoding="utf-8"))
    for entry in build.needed_packages(lock).values():
        done.append((entry["file_name"], fetch_one(runtime, entry["file_name"], entry["sha256"])))
    return done


def main() -> int:
    """The command line: fetch, then list what was done."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--runtime", type=Path, default=build.RUNTIME, help="where to put Pyodide's files")
    ns = parser.parse_args()
    try:
        done = fetch(ns.runtime)
    except FetchError as exc:
        print(f"fetch failed: {exc}", file=sys.stderr)
        return 1
    for name, what in done:
        print(f"{what:>10}  {name}")
    print(f"{len(done)} files in {ns.runtime}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
