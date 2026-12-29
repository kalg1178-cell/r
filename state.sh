#!/usr/bin/env bash
# Keeps state.json (it holds buyers' names) encrypted, as ONE commit on the branch "state".
#   state.sh load   state branch -> state.json    state.sh save   state.json -> state branch, only if it changed
# Needs STATE_KEY. If loading fails the run stops, so an empty state can never replace the real one.
set -euo pipefail
: "${STATE_KEY:?STATE_KEY is missing}"
case "$1" in
load)
  git fetch --quiet --depth=1 origin state
  git show FETCH_HEAD:state.enc | openssl enc -d -aes-256-cbc -pbkdf2 -pass env:STATE_KEY | gzip -dc > state.json
  python3 -c 'import json; assert json.load(open("state.json", encoding="utf-8"))["groups"]'
  sha256sum state.json > .state.sum ;;
save)
  [ -f .state.sum ] || { echo "nothing was loaded, nothing is saved"; exit 1; }
  if sha256sum --check --status .state.sum; then echo "state unchanged"; exit 0; fi
  python3 -c 'import json; assert json.load(open("state.json", encoding="utf-8"))["groups"]'
  gzip -c state.json | openssl enc -aes-256-cbc -pbkdf2 -salt -pass env:STATE_KEY > state.enc
  export GIT_AUTHOR_NAME=sales-bot GIT_AUTHOR_EMAIL=sales-bot@users.noreply.github.com
  export GIT_COMMITTER_NAME=$GIT_AUTHOR_NAME GIT_COMMITTER_EMAIL=$GIT_AUTHOR_EMAIL
  blob=$(git hash-object -w state.enc)
  tree=$(printf '100644 blob %s\tstate.enc\n' "$blob" | git mktree)
  commit=$(git commit-tree "$tree" -m "sales state")
  for try in 1 2 3; do git push --quiet --force origin "$commit:refs/heads/state" && exit 0; sleep 5; done
  echo "state was not saved"; exit 1 ;;
esac
