#!/usr/bin/env bash
# Decide which CI jobs a change needs. Prints `tests=` and `install=` lines.
#
# Usage: ci_changes.sh [BASE]
# Compares BASE with HEAD. With no BASE, or one that is not in the clone, every
# job runs, so a failure to work out the change never skips a check.
set -euo pipefail

base="${1:-}"

if [ -z "$base" ] || ! git rev-parse --verify --quiet "${base}^{commit}" >/dev/null; then
  printf 'tests=true\ninstall=true\n'
  exit 0
fi

# --no-renames lists both sides of a move, so moving code into docs/ still counts.
changed="$(git diff --name-only --no-renames "$base" HEAD)"

tests=false
install=false
while IFS= read -r path; do
  # Tests skip only for documentation: an unknown kind of file still runs them.
  case "$path" in
    '' | *.md | docs/*) ;;
    *) tests=true ;;
  esac
  # Install check runs for whatever can change the built package or the check.
  case "$path" in
    src/* | pyproject.toml | README.md | LICENSE | scripts/ci_changes.sh | .github/workflows/ci.yml)
      install=true
      ;;
  esac
done <<<"$changed"

printf 'tests=%s\ninstall=%s\n' "$tests" "$install"
