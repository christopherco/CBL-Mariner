#!/usr/bin/env bash
# Check out a commit of a pull request.
#   checkout.sh REPOSITORY COMMIT DIRECTORY
# The checkout action would print the subject of the commit, and the runner would obey
# commands in it. At the end of the job, the action would also run git there once more, with
# a configuration that the build could have changed.
set -euo pipefail

# Git complains about mistakes in .gitattributes, and quotes them.
. "$(dirname -- "${BASH_SOURCE[0]}")/stop-commands.sh"

# Files in Git LFS would come from a server that the pull request names.
export GIT_LFS_SKIP_SMUDGE=1
git init --quiet "$3"
git -C "$3" remote add origin "https://github.com/$1"
git -C "$3" fetch --quiet --no-tags --depth=100000 origin "$2"
git -C "$3" checkout --quiet --detach FETCH_HEAD
