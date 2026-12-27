# Release preparation and publication

A release is a source-only archive produced from a reviewed commit, with
rendered API documentation added. The archive includes the committed module
metadata and licenses; it does not include Git metadata, untracked files,
downloaded runtimes, installed packages, or local build caches.

## Which releases need approval

A patch or minor release needs no approval: whoever cuts it follows the steps
below in order, on a `main` commit whose required checks have passed. A major
version, a 1.0, or a minor before 1.0 that changes an interface consumers use
needs the maintainer's explicit approval before its tag is pushed.

## Prepare a candidate

Commit the candidate and run from a clean tracked worktree, naming the version
it prepares (local Bazel lockfile refreshes are allowed and excluded from the
archive):

```sh
python3 tools/prepare_release.py vX.Y.Z > /tmp/rules_bun-release-notes.md
```

The helper obtains the module name/version from Bazel, generates API Markdown
with Stardoc, packages committed source, and verifies the exact archive using
the independent consumer with development dependencies disabled. The consumer
also runs after its producer state is deleted. Generated files go under `dist/`:
the versioned archive, `SHA256SUMS`, and `source.json` with the source commit,
archive digest/integrity, and strip prefix. Release notes on stdout include a
copyable `bazel_dep` plus `archive_override` for the intended release URL.
That URL becomes usable only after publication; it is not a BCR declaration.
Preparation logs go to stderr.

The version argument, such as `v0.1.0`, must match Bazel's module version. The
helper packages committed source even when Bazel updates its local lockfile;
review and commit dependency changes before preparing the final candidate.

The archive ships the committed `MODULE.bazel.lock`, and dependency updates
merge without refreshing it, so the lock on `main` can trail `MODULE.bazel`
between releases; no build reads it there with `--lockfile_mode=error`, and a
consumer never reads a dependency's lock. The preparation brings it back: it
runs `bazel mod deps` on an extraction of HEAD, without the committed per-host
extension results so that Bazel writes only current ones, and compares the
committed lock with what it wrote: the lockfile format, module resolution
(registry file hashes and selected yanked versions), the facts extensions
record, which a Node pin update moves, and the usage and code digests of every
extension result, for any host, which a Bun pin update moves. A host with no
results recorded is not a difference, and the host inputs an extension recorded
are not compared. With a version argument a difference writes the refreshed
lock, with obsolete results dropped and current ones for other hosts kept, to
the working tree and stops the preparation before anything is packaged; amend it
into the commit that sets the version, so the candidate stays one commit, and
run again; without one, as in ordinary CI, it is a warning. The release workflow
passes the tag, so a lock that disagrees with `MODULE.bazel` cannot be
published. A registry file the refresh fetches with a checksum other than the
one the committed lock pins for its URL is different: the preparation stops on
every run and writes nothing, since bytes that moved under a pin are for a
person to investigate, not a refresh to commit.
Bazel may serve a pinned file from its own cache instead, so a warm host can
pass where a cold one stops.

Tar ownership/timestamps and gzip metadata are normalized so a candidate's
archive bytes do not depend on the preparing host or commit timestamp.
`source.json` records the actual commit separately. The checked-in example
keeps its published pin during preparation. Archive verification sets the
candidate version in the example's staged copy.

Normal CI verifies the prepared archive on its native platform matrix. Review
the candidate contents, integrity, license notices, generated API reference,
release notes, and platform logs before pushing a version tag. Security and
repository settings must still match the documented release policy. A green
candidate is evidence for review, not permission to publish.

## Create the draft

Create a fixed `vMAJOR.MINOR.PATCH` tag at the reviewed commit on `main` and
push that tag, with approval first where the release needs it. Never move or
replace a fixed tag. The tag is annotated, with the version as its message, so
it records who cut the release and when:

```sh
git tag -a vX.Y.Z -m vX.Y.Z <commit>
git push origin vX.Y.Z
```

The [release workflow](../.github/workflows/release.yaml) checks main-branch
ancestry, runs the normal CI workflow, and invokes the pinned
[rules-template reusable release workflow](https://github.com/bazel-contrib/.github/blob/v7.7.0/.github/workflows/release_ruleset.yaml).
It prepares the archive again, verifies it, adds provenance attestations, and
uploads the release files to a draft. A failed workflow is investigated against
that exact tag; do not repair source by moving the tag.

This adapts the template's release stage without its BCR publish/finalize
stages. The fixed entrypoint `.github/workflows/release_prep.sh` is only an
exec wrapper for the Python helper. The template's ordinary Bazel test command
is replaced by API generation because acquisition tests run outside the Bazel
test sandbox; the helper and CI exercise the actual archive.

## Publish after review

Inspect the draft assets and provenance, verify the downloaded archive against
`SHA256SUMS` and the reviewed candidate, and confirm the installation snippet's
URL, integrity, strip prefix, and module version match the asset. Verify the
archive's provenance against the signing workflow and the release tag:

```sh
gh attestation verify rules_bun-X.Y.Z.tar.gz -R curlewlabs-com/rules_bun \
  --signer-workflow bazel-contrib/.github/.github/workflows/release_ruleset.yaml \
  --source-ref refs/tags/vX.Y.Z
```

The reusable workflow signs the attestation, so verifying with only `-R` fails
even for a genuine archive. Then publish the draft. Immutable releases and
fixed-tag protection prevent rewriting published bytes. Fix a published defect
with a new version.

Verify the published asset through the independent consumer and update its
example pin to the release URL/integrity in a follow-up reviewed change. Link
the release, source commit, platform CI, and independent-consumer evidence to
the readiness issue. BCR preparation/submission remains in
[issue #4](https://github.com/curlewlabs-com/rules_bun/issues/4).

## CI cost and storage

CI uses standard GitHub-hosted runners for this public repository, with Bazel
cache uploads disabled: the Bun and npm acquisitions run cold because they are
the evidence. The one exception is the stardoc renderer's Maven jars, which the
API documents need and Maven Central rate-limits; CI on `main` saves them to an
Actions cache that every job restores into Bazel's repository cache
([`tools/stardoc_jar_cache.py`](../tools/stardoc_jar_cache.py)), so a warm job
asks Maven Central for nothing. The reusable workflow's draft stage is not ours
to change and still fetches them twice per release: its build appends its own
repository cache, and the preparation then reads Bazel's default one. Normal
pull-request verification uploads no artifacts.
The reusable release workflow uploads only the small source/documentation
archive, metadata, notes, and attestations; downloaded runtime packages and
build caches are not release assets. Review the measured candidate size before
each release, and reassess storage and metered runner use before changing that
scope. Release preparation does not require a hosted documentation site.
