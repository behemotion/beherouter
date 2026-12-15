#!/usr/bin/env bash
# Move the chart pin of the first-party deployment to a newer chart version.
#
# Usage: scripts/bump-deploy-pin.sh <chart-version> [kustomization.yaml]
#
# deploy/kustomization.yaml on main IS the deployment: ArgoCD syncs whatever
# chart version it names. release.yml runs this after the chart is published
# and commits the result, so a release deploys itself. By hand it is the same
# edit DEPLOY.md describes.
#
# It only ever moves the pin forward. An older version (a hotfix tag on an old
# line) is skipped with exit 0: a release must not downgrade what runs.
# Rolling back is a `git revert` of the bump commit, never this script.
#
# Exit 0: bumped, unchanged or skipped (the first word of the output says
# which). Exit 2: a version that is not plain X.Y.Z, or a file that does not
# hold exactly one pin -- nothing is written.
set -euo pipefail

new="${1-}"
file="${2:-$(cd "$(dirname "$0")/.." && pwd)/deploy/kustomization.yaml}"

die() { echo "bump-deploy-pin: $*" >&2; exit 2; }

# The value is written into YAML that a cluster acts on; accept only the one
# shape a chart packaging version has here.
[[ "$new" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || die "chart version must be X.Y.Z, got '${new}'"
[ -f "$file" ] || die "no such file: ${file}"

# A pin is an indented `version: "X.Y.Z"` line; a comment that quotes one
# starts with `#` and does not match.
pin='^([[:space:]]+version: ")([0-9]+\.[0-9]+\.[0-9]+)("[[:space:]]*)$'
count="$(grep -Ec "$pin" "$file" || true)"
[ "$count" = "1" ] || die "expected exactly one chart pin in ${file}, found ${count}"
old="$(sed -En "s/${pin}/\2/p" "$file")"

if [ "$old" = "$new" ]; then
  echo "unchanged ${old}"
  exit 0
fi
if [ "$(printf '%s\n%s\n' "$old" "$new" | sort -V | tail -1)" != "$new" ]; then
  echo "skipped: ${new} is older than the deployed ${old}"
  exit 0
fi

tmp="$(mktemp)"
trap 'rm -f "$tmp"' EXIT
sed -E "s/${pin}/\1${new}\3/" "$file" > "$tmp"
cat "$tmp" > "$file"   # keep the file's own mode
echo "bumped ${old} -> ${new}"
