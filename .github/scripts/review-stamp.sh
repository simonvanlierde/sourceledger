#!/usr/bin/env bash
# Print a hash of every file at REV but .github/release-review, which holds this hash for
# the commit the release review last covered. tag-release.sh tags only a main whose hash
# matches, so a fix merged after the review needs its own review first.
# Usage: review-stamp.sh [REV]
set -euo pipefail

# quotePath set here, so a path outside ASCII hashes the same whatever the reviewer's git config says
git -c core.quotePath=true ls-tree -r --full-tree "${1:-HEAD}" | awk -F '\t' '$2 != ".github/release-review"' | git hash-object --stdin
