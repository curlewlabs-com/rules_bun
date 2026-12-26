"""Verify an independent module against a source archive, then remove its producer."""

import argparse
import ast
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


def release_version(module_source: bytes) -> str:
    # Only the literal in the packaged root module names this registry entry.
    # Bazel validates the module and its dependencies when it reads the archive.
    modules = [
        statement.value
        for statement in ast.parse(module_source).body
        if isinstance(statement, ast.Expr)
        and isinstance(statement.value, ast.Call)
        and isinstance(statement.value.func, ast.Name)
        and statement.value.func.id == "module"
    ]
    if len(modules) == 1:
        for keyword in modules[0].keywords:
            value = keyword.value
            if (
                keyword.arg == "version"
                and isinstance(value, ast.Constant)
                and isinstance(value.value, str)
                and re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", value.value)
            ):
                return value.value
    raise ValueError(
        "Source archive must declare one literal MAJOR.MINOR.PATCH module version"
    )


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
        with tarfile.open(archive) as packaged:
            member = "/".join(filter(None, [args.strip_prefix, "MODULE.bazel"]))
            module_file = packaged.extractfile(member)
            if module_file is None:
                raise RuntimeError("Source archive lacks MODULE.bazel")
            module_source = module_file.read()
        candidate_version = release_version(module_source)
        registry = producer / "registry"
        module = registry / "modules/curlewlabs_rules_bun" / candidate_version
        module.mkdir(parents=True)
        # The published example stays pinned to downloadable bytes. Only its
        # staged copy selects the version served by this test registry.
        candidate_dep = f'bazel_dep(name = "curlewlabs_rules_bun", version = "{candidate_version}")\n'
        (consumer / "rules_bun_version.MODULE.bazel").write_text(
            candidate_dep, encoding="utf-8"
        )
        (module / "MODULE.bazel").write_bytes(module_source)
        (module / "source.json").write_text(
            json.dumps(
                {
                    "url": archive.as_uri(),
                    "integrity": integrity,
                    "strip_prefix": args.strip_prefix,
                }
            )
        )
        register(args.bazel, root, registry, ARCHIVE_STORE)
        npm_consumer = producer / "npm_consumer"
        shutil.copytree(
            root / "tests/npm_consumer",
            npm_consumer,
            ignore=shutil.ignore_patterns("bazel-*", "MODULE.bazel.lock"),
        )
        (npm_consumer / "rules_bun_version.MODULE.bazel").write_text(
            candidate_dep, encoding="utf-8"
        )
        output = producer / "bazel"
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
