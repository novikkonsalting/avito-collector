#!/usr/bin/env bash
# Delete the service branch review-pr<N> (cleanup job of review-branch.yml).
# Only "the branch is not there" is fine: HTTP 404, or 422 "Reference does not exist".
# Any other failure (403, 5xx, rate limit, network) makes the step fail.
set -euo pipefail
: "${GITHUB_REPOSITORY:?GITHUB_REPOSITORY is not set}"
: "${BRANCH:?BRANCH is not set}"
if out="$(gh api --method DELETE "repos/${GITHUB_REPOSITORY}/git/refs/heads/${BRANCH}" 2>&1)"; then
  echo "Deleted ${BRANCH}"
elif printf '%s' "$out" | grep -Eq '\(HTTP 404\)|Reference does not exist \(HTTP 422\)'; then
  echo "No ${BRANCH} to delete (${out})"
else
  echo "::error::Failed to delete ${BRANCH}: ${out}"
  exit 1
fi
