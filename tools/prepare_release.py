"""Prepare and exercise a source-only release candidate; print release notes."""

import argparse
import base64
import gzip
import hashlib
import io
import json
import re
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path
from typing import Any

# The archive ships HEAD's MODULE.bazel.lock, and a dependency update merges
# without refreshing it, so the preparation owns the refresh. It compares what
# is the same on every host: module resolution, the facts extensions record (a
# Node pin moves the Node extension's), and the digests that tie every
# extension result, for any host, to the module's usages and the extension's
# code (a Bun pin moves those of the per-host Bun results). A host with no
# results recorded is fine, and the inputs an extension recorded from its host
# are not compared; Bazel rewrites the host's own results on its next run.
# Bazel's --lockfile_mode=error cannot stand in for this: it fails a current
# lock on any host whose own extension entries it lacks (this lock records two
# hosts, CI runs three), and it passes a lock whose facts are stale.
SECTIONS = ("registryFileHashes", "selectedYankedVersions", "facts", "factsVersions")
DIGESTS = ("bzlTransitiveDigest", "usagesDigest")
# A registry file hash no resolution uses, which Bazel drops whenever it writes
# the lock. Bazel logs a failed lockfile write without failing the command, so
# the marker still being there afterwards is how a failed refresh shows.
MARKER = "https://release-check.invalid/MODULE.bazel"


def digests(result: dict[str, Any]) -> list[Any]:
    return [result.get(digest) for digest in DIGESTS]


def current_digests(evaluated: dict[str, Any]) -> dict[str, list[Any]]:
    """Each extension's digests in a lock holding only what this run evaluated,
    where every result of one extension carries the same ones."""
    return {
        extension: digests(next(iter(results.values())))
        for extension, results in evaluated["moduleExtensions"].items()
        if results
    }


def obsolete(
    committed: dict[str, Any], current: dict[str, list[Any]]
) -> set[tuple[str, str]]:
    return {
        (extension, key)
        for extension, results in committed["moduleExtensions"].items()
        for key, result in results.items()
        if current.get(extension) != digests(result)
    }


def stale_sections(committed: dict[str, Any], evaluated: dict[str, Any]) -> list[str]:
    # Another format renames or drops sections, so nothing else is comparable.
    if committed["lockFileVersion"] != evaluated["lockFileVersion"]:
        return ["lockFileVersion"]
    stale = [key for key in SECTIONS if committed.get(key) != evaluated.get(key)]
    # `mod deps` evaluates every extension, so the host-independent results it
    # writes are the complete set on any host.
    general = {
        name
        for lock in (committed, evaluated)
        for name, results in lock["moduleExtensions"].items()
        if "general" in results
    }
    if obsolete(committed, current_digests(evaluated)) or any(
        "general" not in lock["moduleExtensions"].get(name, {})
        for lock in (committed, evaluated)
        for name in general
    ):
        stale.append("moduleExtensions")
    return stale


def run_refresh(
    command: list[str], root: Path, revision: str, lock: dict[str, Any]
) -> str:
    """The lock Bazel writes for an extraction of the candidate commit, the
    tree the archive holds, starting from `lock` with the marker added."""
    staged_lock = json.loads(json.dumps(lock))
    staged_lock.setdefault("registryFileHashes", {})[MARKER] = "0" * 64
    with tempfile.TemporaryDirectory(prefix="rules_bun-lock-") as temporary:
        staged = Path(temporary)
        source = subprocess.check_output(["git", "archive", revision], cwd=root)
        with tarfile.open(fileobj=io.BytesIO(source)) as archive:
            archive.extractall(staged, filter="tar")
        (staged / "MODULE.bazel.lock").write_text(
            json.dumps(staged_lock, indent=2) + "\n"
        )
        try:
            subprocess.run(
                [*command, "mod", "deps", "--lockfile_mode=update"],
                cwd=staged,
                check=True,
                stdout=subprocess.DEVNULL,
            )
            written = (staged / "MODULE.bazel.lock").read_text()
        finally:
            # The extraction's output base lives outside it, keyed by its path.
            subprocess.run(
                [*command, "clean", "--expunge"],
                cwd=staged,
                check=True,
                stdout=subprocess.DEVNULL,
            )
    # A lock in another format than the one staged was written by Bazel; in
    # the same format, the marker shows whether it was.
    result = json.loads(written)
    if result["lockFileVersion"] == lock.get("lockFileVersion") and MARKER in (
        result.get("registryFileHashes", {})
    ):
        raise SystemExit(
            "Bazel did not rewrite MODULE.bazel.lock (its log above says why), "
            "so the lock could not be checked"
        )
    return written


def refresh_lock(command: list[str], root: Path, revision: str, release: bool) -> None:
    committed = json.loads(
        subprocess.check_output(
            ["git", "show", f"{revision}:MODULE.bazel.lock"], cwd=root, text=True
        )
    )
    # Without the per-host results, the refresh evaluates this host's afresh,
    # so the lock it writes holds only current results to judge the rest by.
    bare = json.loads(json.dumps(committed))
    for results in bare.get("moduleExtensions", {}).values():
        for key in [key for key in results if key != "general"]:
            del results[key]
    evaluated = json.loads(run_refresh(command, root, revision, bare))
    # Bazel checks registry files against a lock in its own format, but reads
    # a lock in another format as empty, so there a file whose bytes changed
    # at a pinned URL would pass as part of the format change.
    pinned = committed.get("registryFileHashes", {})
    resolved = evaluated.get("registryFileHashes", {})
    changed = sorted(
        url for url in pinned.keys() & resolved if pinned[url] != resolved[url]
    )
    if changed:
        raise SystemExit(
            "registry files changed at URLs MODULE.bazel.lock pins, so the "
            "refreshed lock was not written: " + ", ".join(changed)
        )
    stale = stale_sections(committed, evaluated)
    if not stale:
        return
    # The repair keeps every other host's results that are still current,
    # and Bazel writes it, so it is in Bazel's own form.
    keep = json.loads(json.dumps(committed))
    if committed["lockFileVersion"] == evaluated["lockFileVersion"]:
        for extension, key in obsolete(committed, current_digests(evaluated)):
            del keep["moduleExtensions"][extension][key]
    (root / "MODULE.bazel.lock").write_text(run_refresh(command, root, revision, keep))
    message = (
        f"MODULE.bazel.lock ({', '.join(stale)}) does not match MODULE.bazel; "
        "the working tree now holds the refreshed lock: commit it with the "
        "release preparation"
    )
    # An untagged run is ordinary CI, where a dependency update is allowed to
    # leave the lock behind until the next release.
    if release:
        raise SystemExit(message)
    print(f"warning: {message}", file=sys.stderr, flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tag", nargs="?", help="Optional vMAJOR.MINOR.PATCH to verify")
    parser.add_argument("--bazel", default="bazel")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    # One commit for the lock check, the archive and source.json, whatever
    # happens to HEAD while Bazel runs.
    revision = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=root, text=True
    ).strip()
    # Bazel refreshes platform-specific lock entries; the archive uses the
    # commit's lock.
    clean = [
        "git",
        "diff",
        "--exit-code",
        revision,
        "--",
        ".",
        ":(top,exclude)MODULE.bazel.lock",
    ]
    subprocess.run(clean, cwd=root, check=True, stdout=sys.stderr)
    command = [args.bazel, "--ignore_all_rc_files"]
    # Root metadata, which `mod graph` reads without evaluating extensions.
    # It keeps development dependencies, since ignoring them also ignores the
    # overrides through which rules_archive_store, outside the Bazel Central
    # Registry, resolves.
    module = json.loads(
        subprocess.check_output(
            [
                *command,
                "mod",
                "graph",
                "--output=json",
                "--depth=1",
                "--lockfile_mode=off",
            ],
            cwd=root,
            text=True,
        )
    )
    version = module["version"]
    tag = args.tag or f"v{version}"
    if (
        module["name"] != "curlewlabs_rules_bun"
        or not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", tag)
        or tag != f"v{version}"
    ):
        raise ValueError(
            f"Release tag {tag!r} does not match the module: {module['name']}@{version}"
        )
    refresh_lock(command, root, revision, bool(args.tag))
    # Each generated API document, by its target, at its path in the archive.
    documents = {"//docs:api": "docs/api.md", "//docs:npm_api": "docs/npm-api.md"}
    subprocess.run(
        [*command, "build", *documents], cwd=root, check=True, stdout=sys.stderr
    )
    execution = Path(
        subprocess.check_output(
            [*command, "info", "execution_root"], cwd=root, text=True
        ).strip()
    )
    documentation = {
        path: (
            execution
            / subprocess.check_output(
                [*command, "cquery", target, "--output=files"], cwd=root, text=True
            ).strip()
        ).read_bytes()
        for target, path in documents.items()
    }
    # The version and documents came from the checkout, the archive comes from
    # the commit. This catches a local run whose HEAD moved or tree got dirty
    # by now, a branch switch or a stray edit; it says nothing about every
    # instant in between, and need not: the run that ships an archive is the
    # release workflow, on a fresh checkout of the tag that nothing edits.
    head = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=root, text=True
    ).strip()
    if head != revision:
        raise SystemExit(f"HEAD moved from {revision} to {head} during preparation")
    subprocess.run(clean, cwd=root, check=True, stdout=sys.stderr)
    prefix = f"rules_bun-{version}"
    output = root / "dist"
    output.mkdir(exist_ok=True)
    archive = output / f"{prefix}.tar.gz"
    source = subprocess.check_output(
        ["git", "archive", "--format=tar", f"--prefix={prefix}/", revision],
        cwd=root,
    )
    # Normalize Git's commit timestamp and PAX comment, keeping tracked file modes.
    with (
        tarfile.open(fileobj=io.BytesIO(source)) as committed,
        archive.open("wb") as raw,
        gzip.GzipFile(fileobj=raw, mode="wb", filename="", mtime=0) as compressed,
        tarfile.open(fileobj=compressed, mode="w") as packaged,
    ):
        for member in committed.getmembers():
            if member.name.removeprefix(f"{prefix}/") in documentation:
                raise ValueError("Generated API documentation must not be tracked")
            member.mtime = 0
            member.uid = member.gid = 0
            member.uname = member.gname = ""
            member.pax_headers = {}
            packaged.addfile(
                member,
                committed.extractfile(member) if member.isfile() else None,
            )
        for path, content in documentation.items():
            api = tarfile.TarInfo(f"{prefix}/{path}")
            api.size = len(content)
            api.mode = 0o644
            packaged.addfile(api, io.BytesIO(content))
    digest = hashlib.sha256(archive.read_bytes()).digest()
    integrity = "sha256-" + base64.b64encode(digest).decode()
    (output / "SHA256SUMS").write_text(f"{digest.hex()}  {archive.name}\n")
    (output / "source.json").write_text(
        json.dumps(
            {
                "module": module["name"],
                "version": version,
                "commit": revision,
                "archive": archive.name,
                "integrity": integrity,
                "strip_prefix": prefix,
            },
            indent=2,
        )
        + "\n"
    )
    print(
        f"Prepared {archive.name}: {archive.stat().st_size} bytes; {integrity}",
        file=sys.stderr,
        flush=True,
    )
    subprocess.run(
        [
            sys.executable,
            str(root / "tests/check_consumer.py"),
            "--bazel",
            args.bazel,
            "--archive",
            str(archive),
            "--strip-prefix",
            prefix,
        ],
        cwd=root,
        check=True,
        stdout=sys.stderr,
    )
    print(f"""Source commit: `{revision}`

Install the verified source archive using Bzlmod:

```starlark
bazel_dep(name = "curlewlabs_rules_bun", version = "{version}")
archive_override(
    module_name = "curlewlabs_rules_bun",
    urls = ["https://github.com/curlewlabs-com/rules_bun/releases/download/{tag}/{archive.name}"],
    integrity = "{integrity}",
    strip_prefix = "{prefix}",
)
```

The npm rules depend on `curlewlabs_rules_archive_store`, which is not a BCR
entry either, so a module using them also overrides that module
(`docs/npm.md`, "Setup").

The archive includes generated API documentation at `docs/api.md` and
`docs/npm-api.md`, the runnable independent consumer, and license notices. Runtimes and npm packages are
separate downloads with their own licenses. Acquisition is unsandboxed;
consumers supply their own execution isolation. This release is not a BCR entry.
""")


if __name__ == "__main__":
    main()
