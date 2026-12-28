#!/usr/bin/env bash
# Merge an upstream release into a new update/<tag> branch.
# usage: fork/update.sh [tag]    (default: newest stable release)
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"

upstream_url=https://github.com/blakeblackshear/frigate.git
dockerfile=fork/Dockerfile

if [[ -n $(git status --porcelain) ]]; then
    echo "Commit or stash your changes first" >&2
    exit 1
fi

git remote get-url upstream >/dev/null 2>&1 || git remote add upstream "$upstream_url"
git fetch --quiet --tags upstream

tag=${1:-$(git tag --list 'v*' --sort=-v:refname | grep -E '^v[0-9]+\.[0-9]+\.[0-9]+$' | head -n 1)}
git rev-parse --quiet --verify "refs/tags/$tag" >/dev/null || {
    echo "Unknown release: $tag" >&2
    exit 1
}

if git merge-base --is-ancestor "$tag" HEAD; then
    echo "Already up to date with $tag"
    exit 0
fi

git switch --quiet --create "update/$tag"
merged=true
git merge --no-ff --no-commit "$tag" || merged=false
sed -i "s/^ARG FRIGATE_VERSION=.*/ARG FRIGATE_VERSION=${tag#v}/" "$dockerfile"
git add "$dockerfile"

if [[ $merged == false ]]; then
    echo
    echo "Conflicts in:"
    git diff --name-only --diff-filter=U
    echo "Resolve them, git add the files, then run: git commit"
    exit 1
fi

git commit --quiet --message "Merge upstream $tag"
echo "Merged $tag into update/$tag. Push it and open a pull request to run the checks."
