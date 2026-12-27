"""Move the stardoc renderer's Maven jars between Bazel's repository cache and
a directory CI caches, so a warm CI job builds the API documents without
asking Maven Central.

    python3 tools/stardoc_jar_cache.py restore DIR   # DIR into the cache
    python3 tools/stardoc_jar_cache.py collect DIR   # the jars out to a new DIR

The jars are documentation tooling, not an acquisition this ruleset tests, so
caching them leaves the cold Bun and npm acquisitions the evidence they were.
Each repository-cache entry is the directory Bazel keeps under its SHA-256:
the file and the marker naming the request it answered, which Bazel needs to
reuse the entry. Bazel checks a reused file against that digest, so a stale
or altered entry is refused and fetched again rather than built with.
"""

import argparse
import json
import shutil
import subprocess
from pathlib import Path


def bazel_info(bazel: str, key: str) -> Path:
    return Path(
        subprocess.check_output(
            [bazel, "--ignore_all_rc_files", "info", key], text=True
        ).strip()
    )


def entries(bazel: str) -> Path:
    return bazel_info(bazel, "repository_cache") / "content_addressable" / "sha256"


def stardoc_digests(bazel: str) -> set[str]:
    """Every jar digest stardoc's own Maven lock names; it is read after a
    documentation build has fetched stardoc."""
    lock = bazel_info(bazel, "output_base") / "external/stardoc+/maven_install.json"
    artifacts = json.loads(lock.read_text())["artifacts"]
    return {
        digest
        for artifact in artifacts.values()
        for digest in artifact.get("shasums", {}).values()
        if digest
    }


def copy_entries(source: Path, destination: Path, digests: set[str]) -> int:
    copied = 0
    for digest in sorted(digests):
        entry = source / digest
        if entry.is_dir() and not (destination / digest).exists():
            shutil.copytree(entry, destination / digest)
            copied += 1
    return copied


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["restore", "collect"])
    parser.add_argument("directory", type=Path)
    parser.add_argument("--bazel", default="bazel")
    args = parser.parse_args()
    cache = entries(args.bazel)
    if args.action == "restore":
        cache.mkdir(parents=True, exist_ok=True)
        digests = {entry.name for entry in args.directory.iterdir()}
        copied = copy_entries(args.directory, cache, digests)
        print(f"stardoc jars: {copied} entries restored into {cache}", flush=True)
        return
    digests = stardoc_digests(args.bazel)
    # Saved afresh from the entries the build left, never on top of a
    # restore: an entry whose download URL changed keeps its digest but gains
    # the marker Bazel now looks for, and a jar stardoc dropped goes. So the
    # directory must be new, and the caller clears any restore first.
    args.directory.mkdir(parents=True)
    copied = copy_entries(cache, args.directory, digests)
    # None means the documentation build did not run first, or Bazel stopped
    # keeping these entries where this reads them.
    if copied == 0:
        raise SystemExit(f"stardoc jars: none of {len(digests)} found in {cache}")
    print(f"stardoc jars: {copied} of {len(digests)} collected", flush=True)


if __name__ == "__main__":
    main()
