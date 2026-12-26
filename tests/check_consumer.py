"""Verify an independent module against a source archive, then remove its producer."""

import argparse
import base64
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

from archive_store_pin import ARCHIVE_STORE, register


def remove_tree(path: Path) -> None:
    """Remove `path`, whose Bazel outputs include read-only directories, the
    npm rules' per-file units among them."""
    for directory in [
        path,
        *(
            entry
            for entry in path.rglob("*")
            if entry.is_dir() and not entry.is_symlink()
        ),
    ]:
        directory.chmod(directory.stat().st_mode | 0o700)
    shutil.rmtree(path)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bazel", default="bazel")
    parser.add_argument("--archive", type=Path, help="Test a supplied source archive")
    parser.add_argument("--strip-prefix", default="")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    with tempfile.TemporaryDirectory(prefix="bun-archive-consumer-") as temporary:
        staging = Path(temporary).resolve()
        producer = staging / "producer"
        producer.mkdir()
        archive = producer / "rules_bun.tar.gz"
        if args.archive:
            shutil.copyfile(args.archive, archive)
        else:
            # git archive excludes caches and uncommitted files from the candidate.
            subprocess.run(
                ["git", "archive", "--format=tar.gz", f"--output={archive}", "HEAD"],
                cwd=root,
                check=True,
            )
        integrity = (
            "sha256-"
            + base64.b64encode(hashlib.sha256(archive.read_bytes()).digest()).decode()
        )
        print(f"Testing source archive: {integrity}", flush=True)
        consumer = producer / "consumer"
        shutil.copytree(
            root / "examples/consumer",
            consumer,
            ignore=shutil.ignore_patterns(
                "bazel-*", "node_modules", "MODULE.bazel.lock", "__pycache__"
            ),
        )
        # Bazel ignores archive_override with --ignore_dev_dependency, so serve the
        # exact archive through a local registry without requiring BCR publication.
        registry = producer / "registry"
        register(args.bazel, root, registry, ARCHIVE_STORE)
        output = producer / "bazel"
        source = producer / "source"
        with tarfile.open(archive) as packaged:
            packaged.extractall(source, filter="data")
        candidate = (source / args.strip_prefix).resolve()
        if not candidate.is_relative_to(source):
            raise ValueError(
                "The archive strip prefix must name a directory in the archive"
            )
        identity = json.loads(
            subprocess.check_output(
                [
                    args.bazel,
                    "--ignore_all_rc_files",
                    "--batch",
                    f"--output_user_root={output}",
                    "mod",
                    "graph",
                    "--output=json",
                    "--depth=1",
                    "--lockfile_mode=off",
                    "--ignore_dev_dependency",
                    f"--registry={registry.as_uri()}",
                    "--registry=https://bcr.bazel.build",
                ],
                cwd=candidate,
                text=True,
            )
        )
        candidate_version = identity.get("version")
        if (
            identity.get("name") != "curlewlabs_rules_bun"
            or not isinstance(candidate_version, str)
            or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", candidate_version)
        ):
            raise ValueError("Expected a rules_bun release module in the archive")
        module = registry / "modules/curlewlabs_rules_bun" / candidate_version
        module.mkdir(parents=True)
        # The published example stays pinned to downloadable bytes. Only its
        # staged copy selects the version served by this test registry.
        candidate_dep = f'bazel_dep(name = "curlewlabs_rules_bun", version = "{candidate_version}")\n'
        (consumer / "rules_bun_version.MODULE.bazel").write_text(
            candidate_dep, encoding="utf-8"
        )
        shutil.copyfile(candidate / "MODULE.bazel", module / "MODULE.bazel")
        (module / "source.json").write_text(
            json.dumps(
                {
                    "url": archive.as_uri(),
                    "integrity": integrity,
                    "strip_prefix": args.strip_prefix,
                }
            )
        )
        npm_consumer = producer / "npm_consumer"
        shutil.copytree(
            root / "tests/npm_consumer",
            npm_consumer,
            ignore=shutil.ignore_patterns("bazel-*", "MODULE.bazel.lock"),
        )
        (npm_consumer / "rules_bun_version.MODULE.bazel").write_text(
            candidate_dep, encoding="utf-8"
        )
        exported = staging / "exported"
        try:
            # The npm rules as a dependency rather than the root module: their
            # labels, the hub they generate, and rules_archive_store resolved
            # from the registry.
            subprocess.run(
                [
                    args.bazel,
                    "--ignore_all_rc_files",
                    f"--output_user_root={output}",
                    "test",
                    "//...",
                    "--ignore_dev_dependency",
                    f"--registry={registry.as_uri()}",
                    "--registry=https://bcr.bazel.build",
                    "--@curlewlabs_rules_bun//npm:bun=//:bun",
                    "--test_output=errors",
                ],
                cwd=npm_consumer,
                check=True,
            )
            subprocess.run(
                [
                    sys.executable,
                    str(consumer / "run.py"),
                    "--bazel",
                    args.bazel,
                    "--registry",
                    registry.as_uri(),
                    "--output-user-root",
                    str(output),
                    "--export",
                    str(exported),
                ],
                check=True,
            )
        finally:
            for module_root in (npm_consumer, consumer):
                subprocess.run(
                    [
                        args.bazel,
                        "--ignore_all_rc_files",
                        f"--output_user_root={output}",
                        "shutdown",
                    ],
                    cwd=module_root,
                    check=True,
                )
        remove_tree(producer)
        print(
            "Removed source archive, consumer module, and Bazel acquisition state.",
            flush=True,
        )
        command = [str(exported / "node"), str(exported / "demo.mjs")]
        subprocess.run(command, cwd=exported, check=True)

        # The consumer must reject damaged exported bytes before running packages.
        payload = exported / "workspace/lifecycle.json"
        original = payload.read_bytes()
        payload.chmod(0o644)
        payload.write_bytes(b"corrupt payload")
        for diagnostic in ["Payload digest mismatch: lifecycle.json", "ENOENT"]:
            result = subprocess.run(
                command, cwd=exported, text=True, capture_output=True, check=False
            )
            if result.returncode == 0 or diagnostic not in result.stderr:
                raise RuntimeError(
                    f"Expected {diagnostic}: {result.stdout}{result.stderr}"
                )
            print(f"Verified damaged payload rejection: {diagnostic}", flush=True)
            if payload.exists():
                payload.unlink()
        payload.write_bytes(original)
        subprocess.run(command, cwd=exported, check=True)


if __name__ == "__main__":
    main()
