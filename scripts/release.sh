#!/usr/bin/env bash
# scripts/release.sh — cut a library or full-stack release
#
# Usage:
#   ./scripts/release.sh lib  v0.1.0   # SDK-only gates (fast)
#   ./scripts/release.sh full v0.1.0   # Full gates: make check (UI + CFN + all tests)
#
# Both modes bump all three version files (pyproject.toml, polyris/__init__.py,
# ui/package.json) so check-versions stays green, and turn CHANGELOG.md's
# "## Unreleased" into "## vX.Y.Z - <today>" (scripts/changelog_release.py).
# The difference is gates only.
#
# The script commits, tags and pushes. The GitHub Release itself (notes,
# platform archive, install.sh) is created and published by
# .github/workflows/release.yml on the tag push.
set -euo pipefail

MODE="${1:?usage: release.sh lib|full vX.Y.Z}"
VERSION="${2:?usage: release.sh lib|full vX.Y.Z}"

if [[ "$MODE" != "lib" && "$MODE" != "full" ]]; then
  echo "❌ unknown mode: $MODE (expected lib or full)" >&2; exit 1
fi

if [[ ! "$VERSION" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
  echo "❌ version must be vX.Y.Z (got: $VERSION)" >&2; exit 1
fi

BARE="${VERSION#v}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

# ── Preflight ──────────────────────────────────────────────────────────────────

BRANCH="$(git rev-parse --abbrev-ref HEAD)"
if [[ "$BRANCH" != "main" ]]; then
  echo "❌ must be on main (currently on $BRANCH)" >&2; exit 1
fi

if [[ -n "$(git status --porcelain)" ]]; then
  echo "❌ working tree is dirty — commit or stash changes first" >&2; exit 1
fi

if git rev-parse "$VERSION" >/dev/null 2>&1; then
  echo "❌ tag $VERSION already exists" >&2; exit 1
fi

python3 scripts/changelog_release.py check "$VERSION"
python3 scripts/telemetry_release_check.py

echo "→ mode: $MODE   version: $VERSION"

# ── Gates ──────────────────────────────────────────────────────────────────────
# Run gates first — a failing gate must never leave version files modified.

if [[ "$MODE" == "lib" ]]; then
  echo "→ running library gates (sdk tests + mypy + ruff)"
  make test-sdk
  mypy polyris/ --ignore-missing-imports
  ruff check polyris/
else
  echo "→ running full gates (make check)"
  make check
fi

# ── Bump versions ──────────────────────────────────────────────────────────────

echo "→ bumping pyproject.toml"
sed -i "s/^version = \".*\"/version = \"$BARE\"/" pyproject.toml

echo "→ bumping polyris/__init__.py"
sed -i "s/__version__ = \".*\"/__version__ = \"$BARE\"/" polyris/__init__.py

echo "→ bumping ui/package.json"
node -e "
  const fs = require('fs');
  const p = JSON.parse(fs.readFileSync('ui/package.json', 'utf8'));
  p.version = '$BARE';
  fs.writeFileSync('ui/package.json', JSON.stringify(p, null, 2) + '\n');
"

echo "→ bumping the polyris pin of the console and coordination Lambdas"
sed -i "s|polyris @ git+https://github.com/Polyris/polyris@v[0-9]*\.[0-9]*\.[0-9]*|polyris @ git+https://github.com/Polyris/polyris@$VERSION|" \
  sam/lambdas/console_api/requirements.txt sam/lambdas/coordination/requirements.txt

echo "→ bumping the polyris version the docs and examples install"
DOC_PIN_LIST="$(python3 scripts/docs_version.py files)"   # an assignment: set -e stops on its failure
DOC_PIN_FILES=()
while IFS= read -r f; do DOC_PIN_FILES+=("$f"); done <<< "$DOC_PIN_LIST"
python3 scripts/docs_version.py set "$VERSION"

make check-versions

echo "→ CHANGELOG.md: Unreleased → $VERSION - $(date +%F)"
python3 scripts/changelog_release.py cut "$VERSION" "$(date +%F)"

# ── Commit + tag ───────────────────────────────────────────────────────────────

RELEASE_FILES=(pyproject.toml polyris/__init__.py ui/package.json CHANGELOG.md
               sam/lambdas/console_api/requirements.txt sam/lambdas/coordination/requirements.txt
               "${DOC_PIN_FILES[@]}")
# The tree was clean at the start: put back what this run bumped and cut, so a re-run starts clean.
restore_release_files() { git restore --staged --worktree "${RELEASE_FILES[@]}"; }

git add "${RELEASE_FILES[@]}"

COMMITTED=0
if git diff --cached --quiet; then
  # A re-run after a failed push: the release commit is HEAD already.
  echo "→ $VERSION is already committed — tagging HEAD"
elif git commit -m "chore: release $VERSION"; then
  COMMITTED=1
else
  restore_release_files
  echo "❌ git commit failed (e.g. GPG could not sign) — the bumped files are put back; fix it and re-run" >&2
  exit 1
fi

git tag "$VERSION"

echo ""
echo "✅ commit + tag $VERSION ready"
echo ""
read -r -p "Push to origin? [y/N] " confirm
if [[ "$confirm" =~ ^[Yy]$ ]]; then
  git push origin main "$VERSION"
  echo "✅ $VERSION pushed"
else
  git tag -d "$VERSION"
  if [[ "$COMMITTED" == 1 ]]; then
    git reset --soft HEAD~1
    restore_release_files
  fi
  echo "ℹ️  rolled back — fix anything and re-run: ./scripts/release.sh $MODE $VERSION"
  exit 0
fi

# ── GitHub Release ─────────────────────────────────────────────────────────────
# Published by CI, not here (.github/workflows/release.yml, ADR #131): the tag
# push starts a workflow that builds the platform archive, creates the release
# as a DRAFT with `--generate-notes` (PR titles + commit subjects from git
# history), attaches the archive, its .sha256 and install.sh, and only then
# publishes it. A release is never public without its assets, and with
# "Immutable releases" enabled its files can't be swapped afterwards — they are
# what polyris-up deploys into users' AWS accounts.

echo ""
echo "ℹ️  GitHub Actions now builds and publishes the $VERSION release (5–10 minutes):"
echo "    gh run watch \$(gh run list --workflow release.yml --limit 1 --json databaseId -q '.[0].databaseId')"
echo "    gh release view $VERSION        # once the run is green"
