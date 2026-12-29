# Source this before a script prints text that a pull request controls, such as the log of
# its build. GitHub's runner obeys commands in it, as `##[add-mask]..` even in the middle of a
# line. That one could suppress the outputs of the job, for example. This turns commands off
# until the script ends. All output has to go through one pipe, because the runner reads
# stdout and stderr independently and could mix up what comes first.
exec 2>&1
mark="$(openssl rand -hex 16)"
echo "::stop-commands::$mark"
trap 'echo "::$mark::"' EXIT
