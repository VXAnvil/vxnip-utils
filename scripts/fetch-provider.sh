#!/bin/bash
# Copy the provider files this repo needs from the pinned provider commit.
# Usage: scripts/fetch-provider.sh [--check]
#   VXNIP_PROVIDER_ROOT  use this provider checkout (HEAD must be the pin) instead of .provider
set -euo pipefail
[[ $# == 0 || ( $# == 1 && $1 == --check ) ]] || { echo 'Usage: scripts/fetch-provider.sh [--check]' >&2; exit 2; }
repo=$(cd "$(dirname "$0")/.." && pwd)
stamp=$repo/.provider-files.stamp
fix='run scripts/fetch-provider.sh'
export GIT_TERMINAL_PROMPT=0

read -r url commit < <(python3 -c '
import json, sys
pin = json.load(open(sys.argv[1]))
print(pin["repository"], pin["commit"])' "$repo/config/provider-pin.json")
[[ $commit =~ ^[0-9a-f]{40}$ ]] || { echo 'config/provider-pin.json: commit must be a full 40-character SHA.' >&2; exit 1; }

files=()
while IFS= read -r file || [[ -n $file ]]; do
    [[ -z $file || $file == \#* ]] && continue
    [[ $file != /* && $file != */ && "/$file/" != *"/../"* && "/$file/" != *"/./"* ]] || {
        echo "config/provider-files.txt: invalid path: $file" >&2; exit 1; }
    files+=("$file")
done <"$repo/config/provider-files.txt"

sha256() {
    if command -v sha256sum >/dev/null; then sha256sum "$1"; else shasum -a 256 "$1"; fi | cut -d' ' -f1
}

if [[ ${1:-} == --check ]]; then
    fail() { echo "fetch-provider: $1; $fix" >&2; exit 1; }
    [[ -s $stamp ]] || fail 'provider files have not been fetched'
    expected=("commit $commit")
    for file in "${files[@]}"; do expected+=("$file"); done
    i=0
    while IFS= read -r line || [[ -n $line ]]; do
        if (( i == 0 )); then
            [[ $line == "${expected[0]}" ]] || fail 'fetched files are from a different provider commit'
        else
            read -r sum mode path <<<"$line"
            [[ $path == "${expected[i]:-}" ]] || fail 'config/provider-files.txt changed since the last fetch'
            [[ -f $repo/$path && ! -L $repo/$path ]] || fail "$path is missing"
            [[ $(sha256 "$repo/$path") == "$sum" ]] || fail "$path differs from the pinned commit"
            # find -perm reads the mode bits; [[ -x ]] is always true for root.
            if [[ -n $(find "$repo/$path" -perm -0100) ]]; then actual=755; else actual=644; fi
            [[ $actual == "$mode" ]] || fail "$path has the wrong mode"
        fi
        i=$((i + 1))
    done <"$stamp"
    (( i == ${#expected[@]} )) || fail 'config/provider-files.txt changed since the last fetch'
    exit 0
fi

if [[ -n ${VXNIP_PROVIDER_ROOT:-} ]]; then
    source=$VXNIP_PROVIDER_ROOT
    [[ $(git -C "$source" rev-parse HEAD) == "$commit" ]] || {
        echo "VXNIP_PROVIDER_ROOT is not checked out at the pinned commit $commit." >&2; exit 1; }
else
    # A cache checkout, reused across runs; only the pinned commit is fetched.
    source=$repo/.provider
    if [[ ! -d $source/.git ]]; then
        git init -q "$source"
        git -C "$source" remote add origin "$url"
    else
        git -C "$source" remote set-url origin "$url"
    fi
    git -C "$source" cat-file -e "$commit^{commit}" 2>/dev/null ||
        git -C "$source" -c core.hooksPath=/dev/null fetch -q --depth 1 origin "$commit"
    git -C "$source" -c core.hooksPath=/dev/null -c advice.detachedHead=false checkout -q --detach "$commit"
    [[ $(git -C "$source" rev-parse HEAD) == "$commit" ]]
fi

# Invalidate the stamp first so an interrupted run fails --check.
: >"$stamp"
if [[ -e $repo/.git ]]; then
    tracked=$(git -C "$repo" ls-files -- "${files[@]}")
    [[ -z $tracked ]] || { echo "Listed provider files are tracked in this repository: $tracked" >&2; exit 1; }
fi
# Content and mode come from the commit itself, not the source worktree.
tree=$(git -C "$source" ls-tree "$commit" -- "${files[@]}")
lines=("commit $commit")
for file in "${files[@]}"; do
    mode=$(awk -F '\t' -v f="$file" '$2 == f && $1 ~ / blob / { split($1, a, " "); print a[1] }' <<<"$tree")
    [[ $mode == 100644 || $mode == 100755 ]] || {
        echo "$file is not a regular file at provider commit $commit." >&2; exit 1; }
    mkdir -p "$(dirname "$repo/$file")"
    git -C "$source" cat-file blob "$commit:$file" >"$repo/$file.fetch"
    chmod "${mode#100}" "$repo/$file.fetch"
    mv -f "$repo/$file.fetch" "$repo/$file"
    lines+=("$(sha256 "$repo/$file") ${mode#100} $file")
done
printf '%s\n' "${lines[@]}" >"$stamp"
echo "Fetched ${#files[@]} provider files at $commit."
