#!/usr/bin/env bash
set -euo pipefail
range="${1:?expected commit range}"
while IFS= read -r commit; do
  author=$(git show -s --format='%an <%ae>' "$commit")
  committer=$(git show -s --format='%cn <%ce>' "$commit")
  [[ "$author" == 'DumbPlay contributors <dumbplay-contributors@users.noreply.github.com>' ]] || exit 1
  [[ "$committer" == "$author" || "$committer" == 'GitHub <noreply@github.com>' ]] || exit 1
  if git show -s --format=%B "$commit" | grep -Eiq '^(Co-authored-by|Signed-off-by):'; then exit 1; fi
done < <(git rev-list "$range")
