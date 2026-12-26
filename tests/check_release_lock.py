"""Check that a tagged release preparation refuses a stale MODULE.bazel.lock.

The archive ships the committed lock, and every run that produces a published
archive passes the tag, so this refusal is what keeps a lock that disagrees
with MODULE.bazel out of a release. Ordinary CI takes the warning branch and
would not notice the refusal turning into a warning. Each case runs the real
preparation, with real Bazel, on a committed copy of HEAD made stale the way a
dependency update leaves it: a module bump moves the registry file hashes, a
host-independent extension result goes missing, a Node pin update moves only
the Node extension's facts, and a Bazel update changes the lock format. One
more case pins a registry file to bytes the registry does not serve, in an
older format Bazel reads as empty, and requires the refreshed lock to be
withheld rather than offered for commit.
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
# The preparation's lock check alone, tagged or not; the rest of the
# preparation is not under test.
LOCK_CHECK = (
    "import sys; from pathlib import Path; sys.path.insert(0, 'tools'); "
    "import prepare_release; "
    "prepare_release.refresh_lock(sys.argv[2:], Path.cwd(), 'HEAD', "
    "sys.argv[1] == 'tagged')"
)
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


def older_lock_format(tree: Path) -> None:
    path = tree / "MODULE.bazel.lock"
    lock = json.loads(path.read_text())
    lock["lockFileVersion"] -= 1
    del lock["registryFileHashes"]
    path.write_text(json.dumps(lock, indent=2) + "\n")


def conflicting_pin(tree: Path) -> None:
    """An older format, which Bazel reads as empty, still pinning a registry
    file to bytes other than the ones the registry now serves."""
    path = tree / "MODULE.bazel.lock"
    lock = json.loads(path.read_text())
    lock["lockFileVersion"] -= 1
    lock["registryFileHashes"][min(lock["registryFileHashes"])] = "0" * 64
    path.write_text(json.dumps(lock, indent=2) + "\n")


def move_node_pin(tree: Path) -> None:
    path = tree / "MODULE.bazel"
    module = path.read_text()
    pin = NODE_PIN.search(module)
    if pin is None or pin.group(1) == OTHER_NODE:
        raise SystemExit(f"cannot move the Node pin in {path} to {OTHER_NODE}")
    path.write_text(module[: pin.start(1)] + OTHER_NODE + module[pin.end(1) :])


# Each anchored at a line start, so the untagged warning, which carries the
# same words after "warning: ", never counts as a refusal.
STALE = re.compile(
    r"^MODULE\.bazel\.lock \(([^)]*)\) does not match MODULE\.bazel", re.MULTILINE
)
STALE_WARNING = re.compile(
    r"^warning: MODULE\.bazel\.lock \([^)]*\) does not match MODULE\.bazel",
    re.MULTILINE,
)
CHANGED = re.compile(
    r"^registry files changed at URLs MODULE\.bazel\.lock pins, so the refreshed "
    r"lock was not written: (.*)$",
    re.MULTILINE,
)


def lock_check(
    tree: Path, command: list[str], tagged: bool
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            "-c",
            LOCK_CHECK,
            "tagged" if tagged else "untagged",
            *command,
        ],
        cwd=tree,
        capture_output=True,
        text=True,
        check=False,
    )


def lock_changed(tree: Path) -> bool:
    return (
        subprocess.run(
            ["git", "diff", "--quiet", "HEAD", "--", "MODULE.bazel.lock"],
            cwd=tree,
            check=False,
        ).returncode
        != 0
    )


def refusal(
    root: Path, bazel: str, stale: Callable[[Path], None], repairable: bool
) -> list[str]:
    """What a tagged preparation names when refusing the copy. A repairable
    staleness must only warn without a tag, and the refusal must leave a lock
    that passes a tagged retry once committed; any other refusal must happen
    with or without a tag and leave the working tree's lock as committed."""
    with tempfile.TemporaryDirectory(prefix="bun-release-lock-") as temporary:
        tree = Path(temporary)
        source = subprocess.check_output(["git", "archive", "HEAD"], cwd=root)
        with tarfile.open(fileobj=io.BytesIO(source)) as archive:
            archive.extractall(tree, filter="tar")
        git = ["git", "-c", "user.name=check", "-c", "user.email=check@invalid"]
        command = [bazel, "--ignore_all_rc_files"]
        try:
            # The pinned Bazel's own lock first, so a Bazel update that changes
            # the lock format still leaves exactly one staleness per case.
            subprocess.run(
                [*command, "mod", "deps", "--lockfile_mode=update"],
                cwd=tree,
                check=True,
                stdout=subprocess.DEVNULL,
            )
            stale(tree)
            subprocess.run(["git", "init", "-q"], cwd=tree, check=True)
            subprocess.run([*git, "add", "-A"], cwd=tree, check=True)
            subprocess.run([*git, "commit", "-q", "-m", "stale"], cwd=tree, check=True)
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
            archive_path = tree / "dist" / f"rules_bun-{version}.tar.gz"
            lock_path = tree / "MODULE.bazel.lock"
            reformatted: str | None = None
            names: list[str] = []
            if repairable:
                # Ordinary CI first: it warns, passes and refreshes the working
                # tree's lock, as CI's earlier Bazel steps also do, so the
                # tagged run below must judge the committed lock, not that one.
                ordinary = lock_check(tree, command, tagged=False)
                if (
                    ordinary.returncode != 0
                    or STALE_WARNING.search(ordinary.stderr) is None
                    or not lock_changed(tree)
                ):
                    raise SystemExit(
                        f"untagged lock check after {stale.__name__} did not warn "
                        f"and refresh the lock: exit {ordinary.returncode}\n"
                        f"{ordinary.stderr}"
                    )
                # The same fresh lock in bytes Bazel never writes, so the
                # tagged run can be seen replacing it with its own repair.
                reformatted = json.dumps(json.loads(lock_path.read_text()), indent=4)
                lock_path.write_text(reformatted)
            # A changed pin is refused on every run, so ordinary CI is
            # checked too; staleness alone only warns there.
            for tag in [f"v{version}"] if repairable else [f"v{version}", ""]:
                result = subprocess.run(
                    [
                        sys.executable,
                        str(tree / "tools/prepare_release.py"),
                        tag,
                        "--bazel",
                        bazel,
                    ],
                    cwd=tree,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                named = (STALE if repairable else CHANGED).search(result.stderr)
                if result.returncode == 0 or named is None or archive_path.exists():
                    raise SystemExit(
                        f"preparation {tag or 'without a tag'} after "
                        f"{stale.__name__} did not refuse: exit {result.returncode}, "
                        f"archive written: {archive_path.exists()}\n{result.stderr}"
                    )
                names = named.group(1).split(", ")
                if reformatted is not None and lock_path.read_text() == reformatted:
                    raise SystemExit(
                        f"tagged preparation after {stale.__name__} refused "
                        "without writing the refreshed lock"
                    )
                if not repairable and lock_changed(tree):
                    raise SystemExit(
                        f"preparation {tag or 'without a tag'} after "
                        f"{stale.__name__} refused but rewrote the working "
                        "tree's lock"
                    )
            if not repairable:
                return names
            subprocess.run(
                [*git, "commit", "-q", "-am", "refreshed"], cwd=tree, check=True
            )
            retry = lock_check(tree, command, tagged=True)
            if retry.returncode != 0:
                raise SystemExit(
                    f"after {stale.__name__}, the lock the preparation wrote "
                    f"did not pass a tagged retry:\n{retry.stderr}"
                )
        finally:
            # The output base is keyed by this temporary workspace and lives
            # outside it, so it goes with the workspace.
            subprocess.run([*command, "clean", "--expunge"], cwd=tree, check=True)
        return names


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bazel", default="bazel")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    for stale, section in (
        (drop_registry_hash, "registryFileHashes"),
        (drop_general_result, "moduleExtensions"),
        (move_node_pin, "facts"),
        (older_lock_format, "lockFileVersion"),
    ):
        sections = refusal(root, args.bazel, stale, repairable=True)
        if section not in sections:
            raise SystemExit(
                f"tagged preparation after {stale.__name__} named {sections}, "
                f"not {section}"
            )
        print(
            f"Tagged preparation refused after {stale.__name__}: {sections}; "
            "the lock it wrote passed a tagged retry"
        )
    urls = refusal(root, args.bazel, conflicting_pin, repairable=False)
    print(
        f"Preparation, tagged and not, refused after conflicting_pin: {urls}; "
        "the working tree's lock was left as committed"
    )


if __name__ == "__main__":
    main()
