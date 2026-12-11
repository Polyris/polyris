# Release process

How a polyris version is cut and what each release publishes. Read this before tagging.

## Cut a release

```bash
./scripts/release.sh full v1.2.0     # all gates (make check), or `lib` for SDK-only gates
```

`release.sh` refuses to start while `## Unreleased` in `CHANGELOG.md` is empty, or while the telemetry receiver built into the release is not on the project's domain (`scripts/telemetry_release_check.py`; the release workflow checks it again before it builds). It runs the gates, bumps the version in `pyproject.toml`, `polyris/__init__.py`, `ui/package.json` and the `polyris @ …@vX.Y.Z` pins in `sam/lambdas/console_api/requirements.txt` and `sam/lambdas/coordination/requirements.txt`, sets the version that the README, the docs and the examples install (`scripts/docs_version.py`), turns `## Unreleased` into `## vX.Y.Z - <today>` with a new, empty `## Unreleased` above it, commits, tags and pushes. It doesn't create the GitHub Release: CI does that from the tag (below).

If the commit fails (for example, GPG cannot sign), or you decline the push, the script puts the bumped files back: fix the cause and run it again. If the push itself fails, delete the local tag (`git tag -d vX.Y.Z`) and run it again: it finds the release commit and tags it.

Before tagging, smoke-test current `main` on a dev account (root `CLAUDE.md` Principle #15).

Between releases a branch may carry a pre-release version in the three version files, such as `1.3.0rc1`. `polyris-up` orders it as PEP 440 does, after `1.2.3` and before `1.3.0`, so an archive built from the branch upgrades a released platform and is itself upgraded by the release. A pre-release has no tag, so the pins stay on the last release until `release.sh` moves them; `release.sh` cuts `vX.Y.Z` only.

## What the tag publishes

Pushing the `v*` tag starts [`.github/workflows/release.yml`](../../.github/workflows/release.yml). It builds the platform archive, creates the GitHub Release as a **draft** (notes generated from PR titles and commits), attaches every asset, and only then **publishes** it — 5–10 minutes after the push. Watch it with `gh run list --workflow release.yml`.

| Asset | Contents |
|---|---|
| `polyris-platform-vX.Y.Z.zip` | `manifest.json`, the template as JSON, one zip per Lambda (built by `sam build`), the Step Functions definitions, the static UI (`ui/out`) |
| `polyris-platform-vX.Y.Z.zip.sha256` | Checksum `polyris-up` verifies after download |
| `install.sh` | The CLI installer from this tag |

`polyris-up` downloads the archive whose version equals the installed polyris version, so **every `v*` tag must carry one**. Because the release stays a draft until its assets are attached, a published release is never missing them. If the workflow fails, the release stays a draft (invisible to users): fix the cause and re-run it for the existing tag — Actions → *Release artifacts* → *Run workflow* → tag `v1.2.0`.

**Repository settings.** Keep **Settings → General → Releases → Immutable releases** enabled. Once published, a release's files and tag can't be changed. Nobody, not even someone with write access, can then swap the archive `polyris-up` deploys into users' AWS accounts; its `.sha256` sits in the same release and would be swapped with it. The draft-then-publish order is what makes this work. The workflow also needs to write releases; it requests `contents: write` itself.

The workflow refuses to build when the tag doesn't match the version in `pyproject.toml`.

Every pull request runs the same build as a trial (CI job *Platform archive (trial build)*): `sam build`, the archive script, and `cfn-lint` on the template exactly as `polyris-up` would deploy it. Nothing is published; a change that would break the release fails in the PR instead of on tag day.

Archive layout and the `polyris-up` side of the contract: [ADR #131](../decisions/adr-131-polyris-up.md), `polyris/platform.py` and `scripts/build_platform_release.py`.

## Build the archive locally

To test an unreleased build end to end:

```bash
(cd sam && sam build --build-dir ../build/sam)
(cd ui && npm ci && npm run build)
python scripts/build_platform_release.py --version 0.0.0-dev --sam-build-dir build/sam --ui-dir ui/out --out dist
polyris-up --archive dist/polyris-platform-v0.0.0-dev.zip --namespace mydev
```
