"""Check that a tagged release preparation refuses a stale MODULE.bazel.lock.

The archive ships the committed lock, and every run that produces a published
archive passes the tag, so this refusal is what keeps a lock that disagrees
with MODULE.bazel out of a release. Ordinary CI takes the warning branch and
would not notice the refusal turning into a warning. Each case runs the real
preparation, with real Bazel, on a committed copy of HEAD made stale the way a
dependency update leaves it: a module bump moves the registry file hashes, a
host-independent extension result goes missing, and a Node pin update moves
only the Node extension's facts.
"""

import argparse
import io
import json
import re
import subprocess
import sys
import tarfile
import tempfile
from collections.abc import Callable
from pathlib import Path

# A published Node release other than the pin; the case refuses to run if the
# pin ever lands on it, rather than passing on an unchanged module.
OTHER_NODE = "24.22.3"
NODE_PIN = re.compile(r'node\.toolchain\(node_version = "([^"]+)"\)')


def drop_registry_hash(tree: Path) -> None:
    path = tree / "MODULE.bazel.lock"
    lock = json.loads(path.read_text())
    del lock["registryFileHashes"][min(lock["registryFileHashes"])]
    path.write_text(json.dumps(lock, indent=2) + "\n")


def drop_general_result(tree: Path) -> None:
    path = tree / "MODULE.bazel.lock"
    lock = json.loads(path.read_text())
    extensions = lock["moduleExtensions"]
    del extensions[min(name for name in extensions if "general" in extensions[name])]
    path.write_text(json.dumps(lock, indent=2) + "\n")


def move_node_pin(tree: Path) -> None:
    path = tree / "MODULE.bazel"
    module = path.read_text()
    pin = NODE_PIN.search(module)
    if pin is None or pin.group(1) == OTHER_NODE:
        raise SystemExit(f"cannot move the Node pin in {path} to {OTHER_NODE}")
    path.write_text(module[: pin.start(1)] + OTHER_NODE + module[pin.end(1) :])


def refusal(root: Path, bazel: str, stale: Callable[[Path], None]) -> list[str]:
    """The lock sections a tagged preparation names when refusing the copy."""
    with tempfile.TemporaryDirectory(prefix="bun-release-lock-") as temporary:
        tree = Path(temporary)
        source = subprocess.check_output(["git", "archive", "HEAD"], cwd=root)
        with tarfile.open(fileobj=io.BytesIO(source)) as archive:
            archive.extractall(tree, filter="tar")
        stale(tree)
        git = ["git", "-c", "user.name=check", "-c", "user.email=check@invalid"]
        subprocess.run(["git", "init", "-q"], cwd=tree, check=True)
        subprocess.run([*git, "add", "-A"], cwd=tree, check=True)
        subprocess.run([*git, "commit", "-q", "-m", "stale"], cwd=tree, check=True)
        command = [bazel, "--ignore_all_rc_files"]
        try:
            version = json.loads(
                subprocess.check_output(
                    [
                        *command,
                        "mod",
                        "graph",
                        "--output=json",
                        "--depth=1",
                        "--lockfile_mode=off",
                    ],
                    cwd=tree,
                    text=True,
                )
            )["version"]
            result = subprocess.run(
                [
                    sys.executable,
                    str(tree / "tools/prepare_release.py"),
                    f"v{version}",
                    "--bazel",
                    bazel,
                ],
                cwd=tree,
                capture_output=True,
                text=True,
                check=False,
            )
        finally:
            # The output base is keyed by this temporary workspace and lives
            # outside it, so it goes with the workspace.
            subprocess.run([*command, "clean", "--expunge"], cwd=tree, check=True)
        archive_path = tree / "dist" / f"rules_bun-{version}.tar.gz"
        # Anchored at a line start, so the untagged warning, which carries the
        # same words after "warning: ", never counts as a refusal.
        named = re.search(
            r"^MODULE\.bazel\.lock \(([^)]*)\) does not match MODULE\.bazel",
            result.stderr,
            re.MULTILINE,
        )
        if result.returncode == 0 or named is None or archive_path.exists():
            raise SystemExit(
                f"tagged preparation after {stale.__name__} did not refuse: "
                f"exit {result.returncode}, archive written: {archive_path.exists()}\n"
                f"{result.stderr}"
            )
        return named.group(1).split(", ")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bazel", default="bazel")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    for stale, section in (
        (drop_registry_hash, "registryFileHashes"),
        (drop_general_result, "moduleExtensions"),
        (move_node_pin, "facts"),
    ):
        sections = refusal(root, args.bazel, stale)
        if section not in sections:
            raise SystemExit(
                f"tagged preparation after {stale.__name__} named {sections}, "
                f"not {section}"
            )
        print(f"Tagged preparation refused after {stale.__name__}: {sections}")


if __name__ == "__main__":
    main()
