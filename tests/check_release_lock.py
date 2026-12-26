"""Check that a tagged release preparation refuses a stale MODULE.bazel.lock.

The archive ships the committed lock, and every run that produces a published
archive passes the tag, so this refusal is what keeps a lock that disagrees
with MODULE.bazel out of a release. Ordinary CI takes the warning branch and
would not notice the refusal turning into a warning; this case runs the real
preparation, with real Bazel, on a committed copy of HEAD whose lock is
missing one registry file hash.
"""

import argparse
import io
import json
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bazel", default="bazel")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    with tempfile.TemporaryDirectory(prefix="bun-release-lock-") as temporary:
        tree = Path(temporary)
        source = subprocess.check_output(["git", "archive", "HEAD"], cwd=root)
        with tarfile.open(fileobj=io.BytesIO(source)) as archive:
            archive.extractall(tree, filter="tar")
        lock_path = tree / "MODULE.bazel.lock"
        lock = json.loads(lock_path.read_text())
        dropped = min(lock["registryFileHashes"])
        del lock["registryFileHashes"][dropped]
        lock_path.write_text(json.dumps(lock, indent=2) + "\n")
        git = [
            "git",
            "-c",
            "user.name=check",
            "-c",
            "user.email=check@invalid",
        ]
        subprocess.run(["git", "init", "-q"], cwd=tree, check=True)
        subprocess.run([*git, "add", "-A"], cwd=tree, check=True)
        subprocess.run([*git, "commit", "-q", "-m", "stale lock"], cwd=tree, check=True)
        command = [args.bazel, "--ignore_all_rc_files"]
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
                    args.bazel,
                ],
                cwd=tree,
                capture_output=True,
                text=True,
                check=False,
            )
        finally:
            subprocess.run([*command, "shutdown"], cwd=tree, check=True)
        archive_path = tree / "dist" / f"rules_bun-{version}.tar.gz"
        if (
            result.returncode == 0
            or "does not match MODULE.bazel" not in result.stderr
            or archive_path.exists()
        ):
            raise SystemExit(
                f"tagged preparation accepted a lock missing {dropped}: "
                f"exit {result.returncode}, archive written: {archive_path.exists()}\n"
                f"{result.stderr}"
            )
        print(f"Tagged preparation refused a lock missing {dropped}")


if __name__ == "__main__":
    main()
